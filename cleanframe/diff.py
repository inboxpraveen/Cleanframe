"""Cell-level diff: exactly which values changed, and how.

Every transform is tracked. Given the original frame, the cleaned frame, and the
column lineage (which output column came from which source), :func:`compute_diff`
produces a :class:`CellDiff` recording each changed cell (``before → after``), the
columns added/removed/renamed, and the rows dropped and why. This is the lineage
that makes CleanFrame auditable — "Every changed cell is tracked."

Rows are matched by a stable integer id (the original positional index), so cells
line up correctly even after dedup removes rows.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ._util import DEFAULT_MAX_DIFF_CHANGES, holds_large_ints
from .ops import _is_na


def _equal(a: Any, b: Any) -> bool:
    """Value equality that treats NaN==NaN as equal and any NaN/value pair as changed."""
    a_na, b_na = _is_na(a), _is_na(b)
    if a_na and b_na:
        return True
    if a_na or b_na:
        return False
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) and math.isnan(b):
            return True
    # NumPy before 2 compares its own integers with a float as floats.
    a = int(a) if isinstance(a, np.integer) else a
    b = int(b) if isinstance(b, np.integer) else b
    try:
        return bool(a == b)
    except Exception:  # noqa: BLE001 - exotic types compare unequal
        return False


_EXACT_INT = 2**53  # beyond this a float64 cannot represent every integer


def _needs_exact_compare(before: pd.Series, after: pd.Series) -> bool:
    """True when numpy's ``==`` would silently promote and hide a change.

    ``int64 == float64`` promotes to float64, so ``9007199254740993`` compares equal
    to the ``9007199254740992.0`` it was rounded to.
    """
    if holds_large_ints(before) or holds_large_ints(after):
        return True  # to_numpy() makes floats of a nullable column with a blank
    kinds = {before.dtype.kind, after.dtype.kind}
    if kinds != {"i", "f"} and kinds != {"u", "f"}:
        return False
    ints = (before if before.dtype.kind in "iu" else after).dropna()
    if ints.empty:
        return False
    arr = ints.to_numpy()
    return bool(arr.max() > _EXACT_INT or arr.min() < -_EXACT_INT)


def _changed_mask(before: pd.Series, after: pd.Series) -> pd.Series:
    """Vectorised element-wise 'changed?' mask with NaN==NaN treated as unchanged."""
    both_na = before.isna().to_numpy() & after.isna().to_numpy()
    # A dtype flip between bool and anything else is a change even when the values
    # compare equal (``1 == True``), e.g. ``cast: bool`` on a 1/0 column.
    if (before.dtype == bool) != (after.dtype == bool) or (
        str(before.dtype) == "boolean"
    ) != (str(after.dtype) == "boolean"):
        return pd.Series(~both_na, index=before.index)
    try:
        if _needs_exact_compare(before, after):
            raise TypeError("exact per-element comparison required")
        equal = (before.to_numpy() == after.to_numpy())
        if not isinstance(equal, np.ndarray):  # NumPy before 1.25 gives up on a pd.NA
            raise TypeError("exact per-element comparison required")
    except Exception:  # noqa: BLE001 - dtype mismatch -> fall back element-wise
        equal = pd.Series(
            [_equal(b, a) for b, a in zip(before.tolist(), after.tolist(), strict=True)],
            index=before.index,
        ).to_numpy()
    equal = pd.Series(equal, index=before.index).fillna(False).astype(bool).to_numpy()
    return pd.Series(~(equal | both_na), index=before.index)


@dataclass
class CellChange:
    row_id: int
    column: str
    before: Any
    after: Any


@dataclass
class CellDiff:
    """A structured record of everything a recipe changed."""

    changes: list[CellChange] = field(default_factory=list)
    added_columns: list[str] = field(default_factory=list)
    removed_columns: list[str] = field(default_factory=list)
    renamed_columns: dict[str, str] = field(default_factory=dict)  # source -> output
    dropped_rows: list[tuple[int, str]] = field(default_factory=list)  # (row_id, reason)
    n_rows_before: int = 0
    n_rows_after: int = 0
    #: True when ``max_changes`` stopped recording further cell edits (summary still exact).
    truncated: bool = False
    #: Total cells that changed, including those not stored when truncated.
    total_changed_cells: int = 0
    #: Every column with at least one change, including changes beyond the cap.
    changed_column_names: list[str] = field(default_factory=list)
    #: Exact totals by output column, independent of the stored detail limit.
    change_counts: dict[str, int] = field(default_factory=dict)

    # -- summaries -------------------------------------------------------
    @property
    def changed_cells(self) -> int:
        return self.total_changed_cells or len(self.changes)

    @property
    def changed_columns(self) -> list[str]:
        if self.changed_column_names:
            return list(self.changed_column_names)
        seen: list[str] = []
        for c in self.changes:
            if c.column not in seen:
                seen.append(c.column)
        return seen

    def changes_by_column(self) -> dict[str, list[CellChange]]:
        out: dict[str, list[CellChange]] = {}
        for c in self.changes:
            out.setdefault(c.column, []).append(c)
        return out

    def to_frame(self) -> pd.DataFrame:
        """A tidy DataFrame of changes: ``row_id, column, before, after``."""
        return pd.DataFrame(
            [(c.row_id, c.column, c.before, c.after) for c in self.changes],
            columns=["row_id", "column", "before", "after"],
        )

    def summary(self) -> dict[str, Any]:
        return {
            "changed_cells": self.changed_cells,
            "changed_columns": len(self.changed_column_names or self.changed_columns),
            "added_columns": list(self.added_columns),
            "removed_columns": list(self.removed_columns),
            "renamed_columns": dict(self.renamed_columns),
            "rows_dropped": len(self.dropped_rows),
            "rows_before": self.n_rows_before,
            "rows_after": self.n_rows_after,
            "truncated": self.truncated,
            "stored_changes": len(self.changes),
        }

    def is_empty(self) -> bool:
        return not (
            self.changed_cells
            or self.added_columns
            or self.removed_columns
            or self.renamed_columns
            or self.dropped_rows
        )

    # -- rendering -------------------------------------------------------
    def render(
        self, *, max_per_column: int = 8, color: bool | None = None, ascii: bool = False
    ) -> str:
        """Render a git-diff-style textual summary (also used by ``show``).

        Pass ``ascii=True`` to substitute plain ASCII for the ``→``/``∅`` glyphs so
        the text is safe to print on a non-UTF-8 console (e.g. a cp1252 Windows
        terminal). :meth:`show` selects this automatically per output stream.
        """
        return _render_text(self, max_per_column=max_per_column, color=color, ascii=ascii)

    def show(
        self,
        *,
        max_per_column: int = 8,
        color: bool | None = None,
        stream: Any = None,
        ascii: bool | None = None,
    ) -> None:
        """Print the diff, git-diff style. Never crashes on a non-UTF-8 console.

        ``ascii`` defaults to auto: ASCII glyphs are used when the target stream
        cannot encode ``→``/``∅`` (the default Windows cp1252 console), so library
        users get clean output without the CLI's stdout reconfiguration.
        """
        import sys

        out = stream if stream is not None else sys.stdout
        if ascii is None:
            ascii = not _stream_supports_unicode(out)
        text = self.render(max_per_column=max_per_column, color=color, ascii=ascii)
        try:
            print(text, file=out)
        except UnicodeEncodeError:
            # The glyphs are not the only risk: a currency symbol in the *data* is
            # unencodable on a cp1252 console too, so replace whatever is left.
            fallback = self.render(max_per_column=max_per_column, color=color, ascii=True)
            encoding = getattr(out, "encoding", None) or "ascii"
            print(
                fallback.encode(encoding, errors="replace").decode(encoding, errors="replace"),
                file=out,
            )

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        s = self.summary()
        return (
            f"CellDiff(changed_cells={s['changed_cells']}, "
            f"columns={s['changed_columns']}, rows_dropped={s['rows_dropped']})"
        )


def compute_diff(
    original: pd.DataFrame,
    cleaned: pd.DataFrame,
    lineage: dict[str, str | None],
    *,
    dropped_rows: list[tuple[int, str]] | None = None,
    dropped_after: pd.DataFrame | None = None,
    original_columns: list[str] | None = None,
    n_rows_before: int | None = None,
    max_changes: int | None = DEFAULT_MAX_DIFF_CHANGES,
) -> CellDiff:
    """Compute a :class:`CellDiff`.

    Parameters
    ----------
    original:
        The input frame, indexed by stable row id (positional 0..n-1).
    cleaned:
        The output frame, indexed by the surviving row ids.
    lineage:
        ``{output_column: source_column_or_None}``. ``None`` means the column was
        derived/added (no "before" value).
    dropped_rows:
        ``(row_id, reason)`` pairs for rows removed during execution.
    dropped_after:
        Post-transform values (indexed by row id) of rows that were later dropped,
        so a value rewrite applied to a row before it was removed is still tracked
        as a changed cell (invariant #5) rather than vanishing with the row.
    original_columns:
        The full list of input column names. Pass this when ``original`` holds only
        a *subset* of columns (the executor snapshots just the op-touched ones to
        halve peak memory); columns absent from ``original`` are treated as
        value-unchanged pass-throughs. Defaults to ``original.columns``.
    max_changes:
        Cap on stored :class:`CellChange` entries. ``None`` stores every change
        (can OOM on large dirty frames). Counts in :attr:`CellDiff.changed_cells`
        remain exact even when the detail list is truncated.
    """
    diff = CellDiff(
        dropped_rows=list(dropped_rows or []),
        n_rows_before=n_rows_before if n_rows_before is not None else int(len(original)),
        n_rows_after=int(len(cleaned)),
    )

    all_columns = [str(c) for c in (original_columns if original_columns is not None else original.columns)]
    source_cols = set(all_columns)
    snapshot_cols = set(original.columns.astype(str))
    used_sources: set[str] = set()
    total = 0
    store_cap = max_changes  # None = unlimited

    for out_col in cleaned.columns:
        out_col = str(out_col)
        source = lineage.get(out_col, out_col if out_col in source_cols else None)
        if source is None:
            diff.added_columns.append(out_col)
            continue
        used_sources.add(source)
        if source != out_col:
            diff.renamed_columns[source] = out_col

        # A source absent from the (possibly partial) snapshot is a value-unchanged
        # pass-through: record the rename, but there are no cell edits to diff.
        if source not in snapshot_cols:
            continue

        after_series = cleaned[out_col]
        if dropped_after is not None and out_col in dropped_after.columns:
            # Append the post-transform values of dropped rows so their edits are
            # tracked too (the rows still appear separately in dropped_rows).
            after_series = pd.concat([after_series, dropped_after[out_col]])
        before_series = original[source].reindex(after_series.index)
        changed_mask = _changed_mask(before_series, after_series)
        changed_ids = after_series.index[changed_mask.to_numpy()]
        total += int(len(changed_ids))
        if len(changed_ids) and out_col not in diff.changed_column_names:
            diff.changed_column_names.append(out_col)
            diff.change_counts[out_col] = len(changed_ids)

        # Cap-aware bulk extraction: slice to the remaining budget FIRST, then pull
        # before/after in one vectorised call each (avoids per-cell .loc — ~44x).
        if store_cap is not None:
            remaining = store_cap - len(diff.changes)
            if remaining <= 0:
                if len(changed_ids):
                    diff.truncated = True
                continue
            if len(changed_ids) > remaining:
                diff.truncated = True
                changed_ids = changed_ids[:remaining]
        if len(changed_ids) == 0:
            continue
        befores = before_series.loc[changed_ids].tolist()
        afters = after_series.loc[changed_ids].tolist()
        for row_id, before, after in zip(changed_ids, befores, afters, strict=True):
            diff.changes.append(CellChange(int(row_id), out_col, before, after))

    for src in all_columns:
        if src not in used_sources:
            diff.removed_columns.append(src)

    diff.total_changed_cells = total
    return diff


# ---------------------------------------------------------------------------
# text rendering
# ---------------------------------------------------------------------------
def _stream_supports_unicode(stream: Any) -> bool:
    """True if ``stream`` can encode the diff glyphs (``→``/``∅``/``⚠``)."""
    enc = getattr(stream, "encoding", None) or "utf-8"
    try:
        "→∅⚠".encode(enc)
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _fmt(value: Any, ascii: bool = False) -> str:
    if _is_na(value):
        return "<NA>" if ascii else "∅"
    if isinstance(value, str):
        return repr(value)
    return str(value)


def _render_text(
    diff: CellDiff, *, max_per_column: int, color: bool | None, ascii: bool = False
) -> str:
    import os
    import sys

    arrow = "->" if ascii else "→"
    if color is None:
        color = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
    red = "\x1b[31m" if color else ""
    green = "\x1b[32m" if color else ""
    dim = "\x1b[2m" if color else ""
    bold = "\x1b[1m" if color else ""
    reset = "\x1b[0m" if color else ""

    if diff.is_empty():
        return f"{dim}No changes.{reset}"

    lines: list[str] = []
    s = diff.summary()
    lines.append(
        f"{bold}CleanFrame diff{reset}  "
        f"{s['changed_cells']} cell(s) changed in {s['changed_columns']} column(s), "
        f"{s['rows_dropped']} row(s) dropped "
        f"({s['rows_before']} {arrow} {s['rows_after']} rows)"
        + (
            f"  {dim}[detail truncated to {s['stored_changes']}]{reset}"
            if s.get("truncated")
            else ""
        )
    )
    if diff.renamed_columns:
        renames = ", ".join(f"{k} {arrow} {v}" for k, v in diff.renamed_columns.items())
        lines.append(f"  {dim}renamed:{reset} {renames}")
    if diff.added_columns:
        lines.append(f"  {green}added columns:{reset} {', '.join(diff.added_columns)}")
    if diff.removed_columns:
        lines.append(f"  {red}removed columns:{reset} {', '.join(diff.removed_columns)}")

    by_column = diff.changes_by_column()
    for column in diff.changed_columns:
        changes = by_column.get(column, [])
        count = diff.change_counts.get(column, len(changes))
        lines.append("")
        lines.append(f"{bold}{column}{reset}  {dim}({count} changed){reset}")
        for change in changes[:max_per_column]:
            lines.append(
                f"  row {change.row_id}: "
                f"{red}- {_fmt(change.before, ascii)}{reset}  "
                f"{green}+ {_fmt(change.after, ascii)}{reset}"
            )
        shown = min(len(changes), max_per_column)
        if count > shown:
            lines.append(f"  {dim}… and {count - shown} more{reset}")

    if diff.dropped_rows:
        lines.append("")
        reasons: dict[str, int] = {}
        for _, reason in diff.dropped_rows:
            reasons[reason] = reasons.get(reason, 0) + 1
        detail = ", ".join(f"{n} ({r})" for r, n in reasons.items())
        lines.append(f"{red}dropped rows:{reset} {detail}")

    return "\n".join(lines)


__all__ = ["CellDiff", "CellChange", "compute_diff"]
