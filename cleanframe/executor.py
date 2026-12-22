"""The executor: replay a recipe on a dataframe, deterministically.

This is the "Pandas executes" half of the promise. It runs a recipe in fixed
phases — column ops → renames → frame ops → validation — tracking column lineage
and a stable row id throughout so a complete :class:`~cleanframe.diff.CellDiff`
can be computed at the end. No AI, no network, no randomness: the same recipe and
the same frame always produce the same output, the same diff, and the same
quarantine.
"""

from __future__ import annotations

import logging
import warnings
from dataclasses import dataclass, field
from functools import partial

import pandas as pd

from . import _chunk_state
from ._util import DEFAULT_MAX_DIFF_CHANGES
from .diff import CellDiff, compute_diff
from .errors import CleanFrameWarning, ExecutionError
from .ops import (
    ColumnOpResult,
    _keep_text_dtype,
    apply_column_op,
    apply_frame_op,
    check_column_currency,
)
from .recipe import Recipe
from .types import Mode, Op
from .validate import ValidationResult, apply_validations

logger = logging.getLogger(__name__)


@dataclass
class ExecutionResult:
    """Everything replaying a recipe produced."""

    dataframe: pd.DataFrame
    diff: CellDiff
    quarantine: pd.DataFrame = field(default_factory=pd.DataFrame)
    validation_results: list[ValidationResult] = field(default_factory=list)
    lineage: dict[str, str | None] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)
    #: Per source column: values an op could not parse and turned into missing values.
    parse_losses: dict[str, int] = field(default_factory=dict)

    @property
    def has_quarantine(self) -> bool:
        return not self.quarantine.empty


def _run_op(op: Op, series: pd.Series) -> pd.Series:
    return apply_column_op(op, series).series


def execute(
    recipe: Recipe,
    df: pd.DataFrame,
    *,
    mode: Mode | str = Mode.REVIEW,
    max_diff_changes: int | None = DEFAULT_MAX_DIFF_CHANGES,
) -> ExecutionResult:
    """Apply ``recipe`` to ``df`` and return the cleaned frame plus full lineage.

    Parameters
    ----------
    max_diff_changes:
        Cap on stored cell-level diff entries (default 100_000). Pass ``None`` to
        store every change. Counts remain exact when truncated.

    Memory model
    ------------
    Peak extra allocation is roughly ``input + (op-touched columns snapshot) +
    (up to max_diff_changes CellChange records)``. Only the columns an op can change
    are snapshotted for the diff; pass-through columns are read back from the final
    frame. So the peak is the frame plus the touched columns -
    roughly 2x when most columns are cleaned (measured), much less when few are,
    and the diff detail is bounded by ``max_diff_changes`` regardless of frame size.
    """
    from ._util import ensure_string_columns

    mode = Mode.coerce(mode)
    # Stable positional row id (survives renames and row drops for the diff).
    work = ensure_string_columns(df).reset_index(drop=True)
    n_rows_before = int(len(work))
    original_columns = [str(c) for c in work.columns]
    # Snapshot ONLY the columns whose *values* an op can change (column-op sources +
    # validation targets), not the whole frame. Pass-through columns are read back
    # from the final frame in the diff, which roughly halves peak memory on wide or
    # large inputs. This set is complete: the only value-mutating paths are column
    # ops (need a ColumnRecipe with ops) and the ``null`` validation policy.
    rename_reverse = {c.rename_to: c.source for c in recipe.columns if c.rename_to}
    snapshot_sources = {c.source for c in recipe.columns if c.ops}
    for v in recipe.validations:
        snapshot_sources.add(rename_reverse.get(v.column, v.column))
    snapshot_cols = [c for c in original_columns if c in snapshot_sources]
    original = work[snapshot_cols].copy()
    log: list[str] = []
    dropped_rows: list[tuple[int, str]] = []
    nulled: dict[str, int] = {}

    #: Set while this frame is one chunk of a streamed file.
    stream = _chunk_state.current()

    # source_of[current_column] -> original source column, or None if derived.
    source_of: dict[str, str | None] = {str(c): str(c) for c in work.columns}

    # -- Phase 1: column ops --------------------------------------------
    for col_recipe in recipe.columns:
        src = col_recipe.source
        if src not in work.columns:
            msg = f"recipe references column {src!r}, which is not in the data"
            if mode is Mode.STRICT:
                raise ExecutionError(msg + " (strict mode)")
            log.append("skipped: " + msg)
            warnings.warn(
                f"CleanFrame: skipped recipe column {src!r} — not present in the data. "
                "Use mode='strict' to fail instead, or re-plan / suggest_update for drift.",
                CleanFrameWarning,
                stacklevel=2,
            )
            continue

        series = work[src]
        if col_recipe.currency:
            check_column_currency(series, col_recipe.currency)
        emitted: dict[str, pd.Series] = {}
        # Count a failed cell once even if a later fill masks the loss or the
        # same cell fails twice. A net change in null count misses both cases.
        missing = series.isna()
        lost = None
        for at, op in enumerate(col_recipe.ops):
            before = series
            if stream is not None and (src, at) in stream.pins:
                pin = stream.pins[src, at]
                result = ColumnOpResult(_chunk_state.run_pinned(op, series, pin, partial(_run_op, op)))
            else:
                result = apply_column_op(op, series)
            series = result.series
            if series.name != src:
                series = series.rename(src)  # an op may return a fresh, unnamed Series
            if stream is not None:
                stream.record(src, at, op.name, before, series)
            now_missing = series.isna()
            new_nulls = now_missing & ~missing
            if op.name == "to_na":
                made = int(new_nulls.sum())
                if made > 0:
                    log.append(f"{src}: to_na marked {made} value(s) as missing")
            elif new_nulls.any():
                lost = new_nulls if lost is None else lost | new_nulls
            missing = now_missing
            for name, extra in result.emit.items():
                if name in emitted:
                    raise ExecutionError(
                        f"Column {src!r} emits {name!r} more than once; rename one target."
                    )
                emitted[name] = extra
        work[src] = _keep_text_dtype(series, work[src].dtype)
        if lost is not None:
            nulled[src] = int(lost.sum())
        for name, extra in emitted.items():
            if name in source_of and source_of[name] is None:
                # Another op this run already emitted this derived column — two ops
                # writing the same output name would silently clobber each other
                # (the rename phase already guards this class of collision).
                raise ExecutionError(
                    f"Two ops emit the same derived column {name!r}; rename one target."
                )
            # If this emit overwrites a pre-existing column that wasn't in the partial
            # snapshot, capture its still-original value now (before the overwrite) so
            # the clobber is tracked in the diff — robust to any emit op.
            if name in original_columns and name not in original.columns:
                original[name] = work[name].copy()
            if name in work.columns:
                warnings.warn(
                    f"CleanFrame: {src!r} emits {name!r}, which overwrites the existing "
                    f"column {name!r} (recorded in the diff). Give the op a different "
                    "target name to keep both.",
                    CleanFrameWarning,
                    stacklevel=2,
                )
            work[name] = extra.reindex(work.index)
            if name not in source_of:
                source_of[name] = None  # brand-new derived column, no "before"
            # else: `name` is an existing source column being overwritten — keep its
            # lineage so every clobbered cell is tracked in the diff, and an
            # idempotent re-emit of identical values registers as no change.
            log.append(f"{src}: emitted derived column {name!r}")

    if nulled:
        detail = ", ".join(f"{col} ({n})" for col, n in sorted(nulled.items()))
        msg = f"values became missing because an op could not parse them: {detail}"
        log.append(msg)
        warnings.warn("CleanFrame: " + msg, CleanFrameWarning, stacklevel=2)

    # -- Phase 2: renames -----------------------------------------------
    rename_map = {
        c.source: c.rename_to
        for c in recipe.columns
        if c.rename_to and c.source in work.columns
    }
    if rename_map:
        targets = list(rename_map.values())
        survivors = [str(c) for c in work.columns if c not in rename_map]
        clash = (set(targets) & set(survivors)) | {t for t in targets if targets.count(t) > 1}
        if clash:
            raise ExecutionError(f"Recipe renames collide on output name(s): {sorted(clash)}")
        work = work.rename(columns=rename_map)
        # pandas renames simultaneously. Updating in place loses the second
        # source in a swap or a chain such as A -> B -> C.
        source_of = {rename_map.get(name, name): src for name, src in source_of.items()}

    # Post-transform values of rows that later get dropped, so a value rewrite on a
    # row that dedup/validation removes is still tracked in the diff (invariant #5).
    # Only the dropped rows are snapshotted, not the whole frame.
    dropped_snaps: list[pd.DataFrame] = []

    # -- Phase 3: frame ops (dedup, drop_columns, …) --------------------
    for op in recipe.frame_ops:
        prev = work
        work = apply_frame_op(op, prev)
        dropped = set(prev.index) - set(work.index)
        if dropped:
            ids = sorted(dropped)
            for rid in ids:
                dropped_rows.append((int(rid), op.name))
            dropped_snaps.append(prev.loc[ids])
            log.append(f"{op.name}: dropped {len(dropped)} row(s)")
        # a frame op can also remove columns (drop_columns); keep lineage tidy
        for name in list(source_of):
            if name not in work.columns:
                source_of.pop(name, None)

    # -- Phase 4: validation --------------------------------------------
    pre_validation = work
    outcome = apply_validations(work, recipe.validations, mode)
    work = outcome.dataframe
    if outcome.removed_rows:
        present = [rid for rid, _ in outcome.removed_rows if rid in pre_validation.index]
        if present:
            dropped_snaps.append(pre_validation.loc[present])
    if stream is not None:
        for col in {r.column for r in recipe.validations if r.on_fail == "null"} & set(work.columns):
            at = _chunk_state.AFTER_VALIDATION
            if (col, at) in stream.pins:
                work[col] = work[col].astype(stream.pins[col, at])
            stream.record(col, at, "null", pre_validation[col], work[col])
    dropped_rows.extend(outcome.removed_rows)
    log.extend(outcome.log)

    dropped_after = pd.concat(dropped_snaps) if dropped_snaps else None

    # -- Diff -----------------------------------------------------------
    diff = compute_diff(
        original,
        work,
        source_of,
        dropped_rows=dropped_rows,
        dropped_after=dropped_after,
        original_columns=original_columns,
        n_rows_before=n_rows_before,
        max_changes=max_diff_changes,
    )
    if diff.truncated:
        msg = (
            f"diff detail truncated to {len(diff.changes)} of {diff.changed_cells} "
            "changed cells (raise max_diff_changes or pass None for a full lineage)"
        )
        log.append(msg)
        warnings.warn("CleanFrame: " + msg, CleanFrameWarning, stacklevel=2)

    logger.info(
        "executed recipe: %d -> %d rows, %d cell(s) changed, %d row(s) quarantined",
        n_rows_before, len(work), diff.changed_cells, len(outcome.quarantine),
    )
    for line in log:
        logger.info("%s", line)
    return ExecutionResult(
        dataframe=work,
        diff=diff,
        quarantine=outcome.quarantine,
        validation_results=outcome.results,
        lineage=source_of,
        log=log,
        parse_losses=dict(nulled),
    )


__all__ = ["execute", "ExecutionResult"]
