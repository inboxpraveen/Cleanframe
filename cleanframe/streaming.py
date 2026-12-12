"""Out-of-core replay: stream a recipe over a file too large to fit in memory.

Streaming applies ONLY to recipe *replay* (not planning — profiling/detection are
whole-frame). It is correct only for **row-independent** recipes: every op and
validation must produce the same result on a chunk as on the whole frame. That
subset streams with byte-identical output; anything else is a **hard, named
refusal**, never a silent divergence — because a misclassified global op would
silently corrupt output, the exact failure the library exists to prevent.

Refused (need the whole column / cross-row state): ``dedup``; ``fill_na`` with a
mean/median/mode/ffill/bfill strategy; ``cast`` to ``category``/``datetime``/``date``;
``parse_date`` *without* explicit formats (format inference is order-dependent);
the ``unique`` validator; and any op/validator not on the streamable allow-list
(default-DENY, so an unknown custom op is refused until proven row-independent).

Row-ids in the (bounded) diff summary are global — offset by the chunk's start.
"""

from __future__ import annotations

import logging
import os
import re
import warnings
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from ._util import check_output_target, sanitize_dataframe_for_csv, temporary_sibling
from .dataio import _check_csv_header, _check_row_widths, _refuse_empty_slice, _refuse_nul_bytes
from .drift import DriftReport
from .errors import CleanFrameError, CleanFrameWarning, OutputError
from .executor import execute
from .gates import QualityGate
from .recipe import Recipe
from .types import Mode

logger = logging.getLogger(__name__)

# Column/frame ops that are provably row-independent (allow-list; default-DENY).
_STREAMABLE_OPS = frozenset(
    {
        "strip_whitespace", "collapse_whitespace", "lowercase", "uppercase", "title_case",
        "capitalize", "remove_symbols", "replace", "to_na", "normalize_email",
        "normalize_phone", "parse_number", "round", "normalize_values", "extract_currency",
        "normalize_unit", "drop_columns",
    }
)
_CMP_RE = re.compile(r"^(>=|<=|==|!=|>|<)\s*-?\d+(?:\.\d+)?$")
_CSV_STREAM_SUFFIXES = {".csv", ".txt", ".tsv", ""}


def is_op_streamable(op) -> bool:
    """True if applying ``op`` chunk-by-chunk equals applying it to the whole frame."""
    if op.name == "cast":
        return str(op.params.get("to", "")).lower() not in ("category", "datetime", "date")
    if op.name == "parse_date":
        # A raw datetime column's CSV spelling depends on all its timestamps:
        # a midnight alone prints as a date, or with a time if another row has one.
        raw = str(op.params.get("output", "")).lower() in ("datetime", "raw", "none")
        return bool(op.params.get("formats")) and not raw
    if op.name == "fill_na":
        return op.params.get("strategy") in (None, "zero", "empty")  # constant fill only
    if op.name in _STREAMABLE_OPS:
        return True
    from .ops import OP_REGISTRY

    spec = OP_REGISTRY.get(op.name)
    return bool(spec and spec.streamable)  # a plugin op must opt in explicitly


def is_validation_streamable(rule) -> bool:
    """True for row-local checks; ``unique`` (and unknown custom checks) are not."""
    check = rule.check.strip()
    if check == "unique":
        return False
    if check in ("not_null", "valid_email", "valid_url", "valid_phone"):
        return True
    if _CMP_RE.match(check):
        return True
    # Mirror validate.pass_mask membership / regex prefixes (not bare startswith("in")).
    if check == "in" or check.startswith("in ") or check.startswith("in["):
        return True
    if check.startswith("matches") or check.startswith("regex"):
        return True
    return False  # unknown custom validator -> refuse (default-DENY)


def check_streamable(recipe: Recipe) -> None:
    """Raise :class:`~cleanframe.errors.CleanFrameError` naming the first op/validation
    that cannot stream. Returns ``None`` if the whole recipe is streamable."""
    for col in recipe.columns:
        for op in col.ops:
            if not is_op_streamable(op):
                if op.name == "parse_date":
                    raise CleanFrameError(
                        f"Recipe is not streamable: parse_date on {col.source!r} requires "
                        "explicit input formats and a text output format (e.g. %Y-%m-%d). "
                        "Use apply_recipe() for inferred formats or raw datetime output."
                    )
                raise CleanFrameError(
                    f"Recipe is not streamable: op {op.name!r} on column {col.source!r} needs the "
                    "whole column (global state). Run it whole-frame with apply_recipe(), or split "
                    "the recipe so the streaming part is row-independent."
                )
    for op in recipe.frame_ops:
        if not is_op_streamable(op):
            raise CleanFrameError(
                f"Recipe is not streamable: frame op {op.name!r} needs all rows. "
                "Run it whole-frame with apply_recipe()."
            )
    for rule in recipe.validations:
        if not is_validation_streamable(rule):
            raise CleanFrameError(
                f"Recipe is not streamable: validation {rule.column}:{rule.check} needs all rows "
                "(e.g. 'unique'). Run it whole-frame with apply_recipe()."
            )


#: dtype names a chunked scan can merge. Anything else (uint64, datetimes, ...) has no
#: chunk-independent whole-frame equivalent, so it is refused rather than guessed.
_MERGEABLE = frozenset({"int64", "float64", "bool", "object", "str", "string"})


def _merge_dtype(column: str, seen: set[str]) -> str:
    """Whole-file dtype pandas would infer, from the per-chunk inferred dtypes.

    ``int64`` + ``float64`` (or an int column with a blank somewhere) is ``float64``;
    text anywhere makes the column text; booleans only stay booleans if every chunk is.
    """
    names = {"object" if n in ("str", "string") else n for n in seen}
    unsupported = names - {"int64", "float64", "bool", "object"}
    if unsupported:
        raise CleanFrameError(
            f"Cannot stream: column {column!r} is read as {sorted(unsupported)[0]} in some "
            "chunk, which has no chunk-independent whole-frame equivalent. Run it "
            "whole-frame with apply_recipe()."
        )
    if "bool" in names and len(names) > 1:
        raise CleanFrameError(
            f"Cannot stream: column {column!r} mixes booleans with other values or blanks "
            "across chunks, so a chunked read cannot reproduce the whole-frame result. "
            "Run it whole-frame with apply_recipe()."
        )
    if names == {"bool"}:
        return "bool"
    if "object" in names:
        return "object"
    if "float64" in names:
        return "float64"
    return "int64"


def _pin_for(merged: str) -> Any:
    return str if merged == "object" else merged


def _iter_chunks(reader: Any, path: Path, chunksize: int):
    """Yield chunks, turning any pandas read failure into a CleanFrameError."""
    n = 0
    while True:
        try:
            chunk = next(reader)
        except StopIteration:
            return
        except Exception as exc:  # noqa: BLE001 - IO/parse boundary
            raise CleanFrameError(
                f"Could not read {path.name} near data row {n * chunksize + 1:,} "
                f"(chunk {n + 1}): {exc}."
            ) from exc
        yield chunk
        n += 1


@dataclass
class _Scan:
    dtypes: dict[str, str]
    rows: int
    #: per parse_date source column: the values its formats did not parse, every chunk
    unparsed: dict
    currencies: dict[str, set[str]]


def _scan(recipe: Recipe, in_path: Path, chunksize: int, kwargs: dict, *, formats: bool) -> _Scan:
    """Pass 1: one bounded-memory read to learn what a whole-frame read would infer.

    Streaming used to trust the dtypes recorded in the recipe fingerprint; a later chunk
    that did not fit crashed with a raw pandas error, and a blank beyond the drift head
    made the output differ from ``apply_recipe`` (``2`` vs ``2.0``). Scanning first
    fixes both: dtypes are the ones the whole file infers, and drift covers every row.
    """
    from .drift import UnparsedDates, _date_ops, unparsed_dates
    from .ops import observed_currencies

    seen: dict[str, set[str]] = {}
    rows = 0
    date_ops = list(_date_ops(recipe)) if formats else []
    currencies: dict[str, set[str]] = {c.source: set() for c in recipe.columns if formats and c.currency}
    unparsed: dict[str, UnparsedDates] = {}
    _check_row_widths(in_path, kwargs, chunked=True)
    scan_kwargs = {k: v for k, v in kwargs.items() if k != "dtype"}
    if kwargs.get("dtype") is str:  # text=True reads everything as text
        scan_kwargs["dtype"] = str
    try:
        reader = pd.read_csv(in_path, chunksize=chunksize, **scan_kwargs)
    except Exception as exc:  # noqa: BLE001
        raise CleanFrameError(f"Could not open {in_path.name} for streaming: {exc}.") from exc
    with reader:
        for chunk in _iter_chunks(reader, in_path, chunksize):
            rows += len(chunk)
            for col in chunk.columns:
                seen.setdefault(str(col), set()).add(str(chunk[col].dtype))
            for src, op in date_ops:
                if src in chunk.columns:
                    unparsed.setdefault(str(src), UnparsedDates()).add(unparsed_dates(chunk[src], op))
            for src, codes in currencies.items():
                if src in chunk.columns:
                    codes.update(observed_currencies(chunk[src]))
    if not rows:
        _refuse_empty_slice(in_path, pd.DataFrame(), kwargs.get("nrows"), (recipe.read or {}).get("skiprows"))
    dtypes = {col: _merge_dtype(col, names) for col, names in seen.items()}
    return _Scan(dtypes=dtypes, rows=rows, unparsed=unparsed, currencies=currencies)


def _whole_file_drift(head_report: Any, scan: _Scan, recipe: Recipe, source: str) -> Any:
    """Head-sample drift, with dtype / row-count / format findings widened to every row."""
    from ._util import canonicalize_dtype
    from .drift import (
        DriftFinding,
        DriftReport,
        _learned_shapes,
        currency_drift_finding,
        format_drift_finding,
    )
    from .types import Severity

    widened = {"dtype_change", "format_drift", "number_format_drift", "row_count_change", "currency_change"}
    report = DriftReport(
        findings=[f for f in head_report.findings if f.kind not in widened], source=source
    )
    fp = recipe.source_fingerprint or {}
    expected = {str(k): str(v) for k, v in (fp.get("dtypes") or {}).items()}
    for col, now in scan.dtypes.items():
        was = expected.get(col)
        if was is None or canonicalize_dtype(was) == canonicalize_dtype(now):
            continue
        report.findings.append(
            DriftFinding(
                kind="dtype_change",
                message=f'Column "{col}" changed dtype ({was} → {now})',
                severity=Severity.WARNING,
                column=col,
                suggestion="Re-plan or update casts if ops assume the old dtype.",
                evidence={"was": was, "now": now},
            )
        )
    for col, seen in scan.unparsed.items():
        finding = format_drift_finding(col, seen, _learned_shapes(recipe, col))
        if finding is not None:
            report.findings.append(finding)
    for column in recipe.columns:
        if column.currency:
            finding = currency_drift_finding(column.source, column.currency, scan.currencies[column.source])
            if finding is not None:
                report.findings.append(finding)
    expected_rows = fp.get("row_count")
    try:
        if expected_rows is not None and int(expected_rows) != scan.rows:
            report.findings.append(
                DriftFinding(
                    kind="row_count_change",
                    message=f"Row count changed ({expected_rows} → {scan.rows})",
                    severity=Severity.INFO,
                    evidence={"was": int(expected_rows), "now": scan.rows},
                )
            )
    except (TypeError, ValueError):
        pass
    return report


def _number_findings(recipe: Recipe, path: Path, scan: _Scan, kwargs: dict, chunksize: int):
    from .drift import NumberFormatSample

    # With inferred types a numeric-looking chunk can belong to a text column.
    # Use the final, pinned dtype so the check sees the same strings as replay.
    samples = [
        NumberFormatSample(col.source, op.params)
        for col in recipe.columns if scan.dtypes.get(col.source) == "object"
        for op in col.ops if op.name == "parse_number"
    ]
    if not samples:
        return []
    columns = list(dict.fromkeys(s.column for s in samples))
    read = {**kwargs, "dtype": str, "usecols": columns}
    with pd.read_csv(path, chunksize=chunksize, **read) as reader:
        for chunk in _iter_chunks(reader, path, chunksize):
            for sample in samples:
                if sample.remaining:
                    sample.observe(chunk[sample.column])
            if not any(sample.remaining for sample in samples):
                break
    return [finding for s in samples if (finding := s.finding()) is not None]


def _header_offset(recipe: Recipe) -> int:
    read = recipe.read or {}
    offset = read.get("header_row")
    if offset is None:
        offset = read.get("blank_lines", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise CleanFrameError(f"header_row must be a non-negative integer, got {offset!r}.")
    return offset


def _stream_read_kwargs(recipe: Recipe, path: Path) -> dict:
    """Build pandas ``read_csv`` kwargs from ``recipe.read``, matching ``apply_recipe``."""
    from .dataio import _csv_skiprows, _text_kwargs

    read = dict(recipe.read or {})
    if read.get("sheet") is not None:
        raise CleanFrameError(
            "Streaming does not support Excel sheet selection (recipe.read.sheet). "
            "Use apply_recipe() / cleanframe apply without --chunksize for workbooks."
        )
    kwargs: dict = {
        "encoding": read.get("encoding") or "utf-8-sig",
        "index_col": False,
    }
    if read.get("sep") is not None:
        kwargs["sep"] = read["sep"]
    elif path.suffix.lower() == ".tsv":
        kwargs["sep"] = "\t"
    _refuse_nul_bytes(path, kwargs["encoding"])
    offset = _check_csv_header(path, kwargs["encoding"], kwargs.get("sep"), _header_offset(recipe))
    if read.get("columns") is not None:
        kwargs["usecols"] = list(read["columns"])
    skiprows = _csv_skiprows(path, kwargs, read.get("skiprows"), offset)
    if skiprows is not None:
        kwargs["skiprows"] = skiprows
    nrows = read.get("nrows")
    if nrows is not None:
        if isinstance(nrows, bool) or not isinstance(nrows, int) or nrows < 0:
            raise CleanFrameError(f"nrows must be 0 or more, got {nrows!r}.")
        kwargs["nrows"] = nrows
    if read.get("text"):
        kwargs.update(_text_kwargs())
    return kwargs


@dataclass
class StreamSummary:
    """Counts from a streamed replay (no full cell-level diff is kept)."""

    out_path: Path | None
    rows_in: int = 0
    rows_out: int = 0
    changed_cells: int = 0
    rows_dropped: int = 0
    rows_quarantined: int = 0
    chunks: int = 0
    quarantine_path: Path | None = None
    #: Per source column: values an op could not parse and turned into missing values.
    parse_losses: dict[str, int] = field(default_factory=dict)
    changes_by_column: dict[str, int] = field(default_factory=dict)
    drift: DriftReport | None = None

    def replay_counts(self) -> dict:
        """Batch totals in the same format as CleanResult.replay_counts()."""
        return {
            "rows_in": self.rows_in,
            "rows_out": self.rows_out,
            "rows_dropped": self.rows_dropped,
            "rows_quarantined": self.rows_quarantined,
            "changed_cells": self.changed_cells,
            "changes_by_column": dict(self.changes_by_column),
            "parse_losses": dict(self.parse_losses),
        }

    def render(self) -> str:
        base = (
            f"Streamed {self.rows_in:,} → {self.rows_out:,} rows in {self.chunks} chunk(s); "
            f"{self.changed_cells:,} cell(s) changed, {self.rows_dropped:,} dropped."
        )
        if self.rows_quarantined:
            where = f" → {self.quarantine_path}" if self.quarantine_path else " (not saved)"
            base += f" {self.rows_quarantined:,} quarantined{where}."
        if self.parse_losses:
            base += f" {sum(self.parse_losses.values()):,} value(s) could not be parsed."
        return base


def stream_apply(
    recipe: Recipe | str | Path | dict,
    in_path: str | Path,
    out_path: str | Path | None,
    *,
    chunksize: int = 100_000,
    mode: Mode | str = Mode.REVIEW,
    quarantine_path: str | Path | None = None,
    check_drift: bool = True,
    on_drift: str = "error",
    overwrite: bool = False,
    gate: QualityGate | None = None,
) -> StreamSummary:
    """Replay ``recipe`` over ``in_path`` (CSV) in chunks, writing cleaned CSV to
    ``out_path`` without ever holding the whole file in memory.

    Refuses (raises) if the recipe contains any non-row-independent op/validation, so
    the streamed output is byte-identical to a whole-frame replay. The file is read
    twice: a first bounded-memory pass infers the column types a whole-frame read would
    (so ``2`` renders as ``2.0`` when a blank appears later) and checks drift over every
    row; the second pass cleans and writes. Quarantined rows are written only when
    ``quarantine_path`` is given (otherwise counted and warned about, like ``apply``).

    ``recipe.read`` selection (``columns`` / ``sep`` / ``encoding`` / ``skiprows`` /
    ``nrows``) is applied the same way as :func:`apply_recipe`. Output is written to a
    temporary sibling file and atomically replaced onto ``out_path`` when the stream
    completes successfully and passes any configured ``gate``. Pass ``out_path=None``
    for a full dry run with no data or quarantine files.

    Like :func:`apply_recipe`, schema drift is checked first (over every row) and, by default, refuses (``on_drift="error"``) so a drifted file is never silently
    streamed with a stale recipe.
    """
    if not isinstance(recipe, Recipe):
        from .api import _resolve_recipe

        recipe = _resolve_recipe(recipe)
    check_streamable(recipe)

    if isinstance(chunksize, bool) or not isinstance(chunksize, int) or chunksize < 1:
        raise CleanFrameError(
            f"chunksize must be a positive number of rows, got {chunksize!r}."
        )
    in_path = Path(in_path)
    if not in_path.exists():
        raise CleanFrameError(f"Input file not found: {in_path}")
    if not in_path.is_file():
        raise CleanFrameError(f"Input path is not a file (is it a directory?): {in_path}")
    if out_path is None and quarantine_path is not None:
        raise CleanFrameError("A dry run (out_path=None) cannot write quarantine_path.")
    if out_path is not None:
        out_path = check_output_target(out_path, in_path, overwrite=overwrite)
    q_path = (
        check_output_target(quarantine_path, in_path, overwrite=overwrite)
        if quarantine_path is not None else None
    )
    if q_path is not None and out_path is not None and q_path.resolve() == out_path.resolve():
        raise CleanFrameError("Cleaned output and quarantine must have different paths.")
    for target in (out_path, q_path):
        if target is not None and target.suffix.lower() not in _CSV_STREAM_SUFFIXES:
            raise CleanFrameError(
                f"Streaming writes CSV or TSV output, not {target.suffix!r}: {target}."
            )
    suffix = in_path.suffix.lower()
    if suffix not in _CSV_STREAM_SUFFIXES:
        raise CleanFrameError(
            f"Streaming (--chunksize) only supports CSV-family files, not {suffix or 'this file'}. "
            "Use apply_recipe() for Excel/Parquet/JSON."
        )
    mode = Mode.coerce(mode)
    if on_drift not in ("error", "warn", "ignore"):
        raise CleanFrameError(
            f"on_drift must be one of ['error', 'warn', 'ignore'], got {on_drift!r}."
        )
    read_kwargs = _stream_read_kwargs(recipe, in_path)
    has_fp = bool(recipe.source_fingerprint)
    if check_drift and not has_fp:
        warnings.warn(
            "CleanFrame: recipe has no source_fingerprint — drift check skipped. "
            "Re-plan or stamp a fingerprint for production replay.",
            CleanFrameWarning,
            stacklevel=2,
        )
    do_drift = check_drift and has_fp

    # Pass 1: learn the whole-file dtypes and (if checking) drift over EVERY row, before
    # any output exists — so a drifted file leaves nothing behind.
    scan = _scan(recipe, in_path, chunksize, read_kwargs, formats=do_drift)
    if not read_kwargs.get("dtype"):
        read_kwargs["dtype"] = {col: _pin_for(m) for col, m in scan.dtypes.items()}

    drift = None
    if do_drift:
        from .drift import detect_drift
        from .errors import DriftError
        from .fingerprint import DEFAULT_SAMPLE_ROWS

        # Fingerprint what will actually be replayed. Inference on the head
        # alone loses leading zeros and misses types inferred from later rows.
        head_kwargs = dict(read_kwargs)
        head_kwargs["nrows"] = min(DEFAULT_SAMPLE_ROWS, read_kwargs.get("nrows", DEFAULT_SAMPLE_ROWS))
        try:
            head = pd.read_csv(in_path, **head_kwargs)
        except Exception as exc:  # noqa: BLE001 - IO boundary
            raise CleanFrameError(
                f"Could not read {in_path.name} to check for drift: {exc}."
            ) from exc
        drift = _whole_file_drift(
            detect_drift(head, recipe, source=str(in_path)), scan, recipe, str(in_path)
        )
        drift.findings.extend(_number_findings(recipe, in_path, scan, read_kwargs, chunksize))
        if drift.has_drift and (on_drift == "error" or mode is Mode.STRICT):
            raise DriftError(drift.render(), report=drift)
        if drift.has_drift and on_drift == "warn":
            warnings.warn("CleanFrame: " + drift.render(), CleanFrameWarning, stacklevel=2)

    logger.info("streaming %s -> %s in chunks of %d row(s)", in_path, out_path, chunksize)
    summary = StreamSummary(out_path=out_path, drift=drift)
    chunk_warnings: dict[tuple[type, str], None] = {}
    try:
        reader = pd.read_csv(in_path, chunksize=chunksize, **read_kwargs)
    except Exception as exc:  # noqa: BLE001
        raise CleanFrameError(f"Could not open {in_path.name} for streaming: {exc}.") from exc

    try:
        with ExitStack() as staging, reader:
            tmp_out = staging.enter_context(temporary_sibling(out_path)) if out_path else None
            q_tmp = None
            for chunk in _iter_chunks(reader, in_path, chunksize):
                # Only the totals are needed. Emit repeated warnings once per file.
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    warnings.filterwarnings("ignore", message="CleanFrame: diff detail truncated")
                    warnings.filterwarnings("ignore", message="CleanFrame: values became missing")
                    result = execute(recipe, chunk, mode=mode, max_diff_changes=0)
                for w in caught:
                    chunk_warnings.setdefault((w.category, str(w.message)), None)
                for col, n in result.parse_losses.items():
                    summary.parse_losses[col] = summary.parse_losses.get(col, 0) + n
                for col, n in result.diff.change_counts.items():
                    summary.changes_by_column[col] = summary.changes_by_column.get(col, 0) + n
                if tmp_out is not None:
                    _write_chunk(result.dataframe, tmp_out, first=summary.chunks == 0)
                if result.has_quarantine and q_path is not None:
                    if q_tmp is None:
                        q_tmp = staging.enter_context(temporary_sibling(q_path))
                    _write_chunk(result.quarantine, q_tmp, first=summary.rows_quarantined == 0)
                summary.rows_in += len(chunk)
                summary.rows_out += len(result.dataframe)
                summary.changed_cells += result.diff.changed_cells
                summary.rows_dropped += len(result.diff.dropped_rows)
                summary.rows_quarantined += len(result.quarantine)
                summary.chunks += 1
                logger.debug("chunk %d done (%d row(s) in so far)", summary.chunks, summary.rows_in)

            if not summary.chunks:
                # nrows=0 can produce no chunks. Still apply renames, drops and
                # required-column checks to the empty schema.
                empty = pd.read_csv(in_path, **{**read_kwargs, "nrows": 0})
                result = execute(recipe, empty, mode=mode, max_diff_changes=0)
                if tmp_out is not None:
                    _write_chunk(result.dataframe, tmp_out, first=True)

            if gate is not None:
                gate.check(summary)
            # A caller may treat advisories as exceptions. Raise these before
            # replacing a previously successful output.
            for category, message in chunk_warnings:
                warnings.warn(message, category, stacklevel=2)
            if summary.parse_losses:
                detail = ", ".join(f"{col} ({n:,})" for col, n in sorted(summary.parse_losses.items()))
                warnings.warn(
                    f"CleanFrame: values became missing because an op could not parse them: {detail}",
                    CleanFrameWarning,
                    stacklevel=2,
                )
            if summary.rows_quarantined and q_path is None and out_path is not None:
                warnings.warn(
                    f"CleanFrame: {summary.rows_quarantined:,} row(s) quarantined by validation "
                    "and not saved. Pass quarantine_path (CLI --quarantine FILE) to keep them.",
                    CleanFrameWarning,
                    stacklevel=2,
                )

            reader.close()  # Release the input before an explicit in-place write on Windows.
            if q_tmp is not None and q_path is not None:
                os.replace(q_tmp, q_path)
                summary.quarantine_path = q_path
            if tmp_out is not None and out_path is not None:
                os.replace(tmp_out, out_path)
    except OSError as exc:
        raise OutputError(f"Could not write streamed output: {exc}.") from exc
    return summary


def _write_chunk(frame: pd.DataFrame, path: Path, *, first: bool) -> None:
    sanitize_dataframe_for_csv(frame).to_csv(
        path, mode="w" if first else "a", header=first, index=False,
        encoding="utf-8", lineterminator="\n",
        sep="\t" if path.suffix.lower() == ".tsv" else ",",
    )


__all__ = [
    "stream_apply",
    "check_streamable",
    "is_op_streamable",
    "is_validation_streamable",
    "StreamSummary",
]
