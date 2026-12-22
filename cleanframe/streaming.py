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

import contextlib
import logging
import os
import warnings
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from . import _chunk_state
from ._formats import (
    CSV_SUFFIXES,
    JSON_SUFFIXES,
    check_compression,
    is_empty,
    pandas_source,
    split_suffix,
)
from ._stream_io import (
    TYPED_STREAM_SUFFIXES,
    CannotStream,
    ChunkWriter,
    TypedSource,
    check_stream_output,
    open_chunk_writer,
)
from ._util import canonicalize_dtype, check_output_target, temporary_sibling
from .checks import _CMP_RE
from .dataio import (
    FloatLiterals,
    _check_csv_header,
    _check_row_widths,
    _refuse_empty_slice,
    _refuse_nul_bytes,
    float_needs_literals,
    header_width,
    parser_options,
    text_to_int64,
)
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
_CSV_STREAM_SUFFIXES = set(CSV_SUFFIXES)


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
        raise CannotStream(
            f"Cannot stream: column {column!r} is read as {sorted(unsupported)[0]} in some "
            "chunk, which has no chunk-independent whole-frame equivalent. Run it "
            "whole-frame with apply_recipe()."
        )
    if "bool" in names and len(names) > 1:
        raise CannotStream(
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
    # Int64 goes through text: some pandas versions parse a nullable integer via float.
    return str if merged in ("object", "Int64") else merged


#: pandas' default boolean tokens (``read_csv`` true_values / false_values).
_BOOL_TOKENS = {"True": True, "TRUE": True, "true": True, "False": False, "FALSE": False, "false": False}


def _bool_state(series: pd.Series) -> str:
    """How one chunk of a column reads: ``"blank"``, ``"bool"`` (booleans, maybe with
    blanks) or ``"other"``."""
    if series.isna().all():
        return "blank"
    if series.dtype == bool:
        return "bool"
    if series.dtype == object:
        inferred = pd.api.types.infer_dtype(series, skipna=True)
        if inferred == "boolean":
            return "bool"
        if inferred == "integer":
            return "bigint"  # integers past 64 bits, read as Python ints
    return "other"


def _restore(chunk: pd.DataFrame, bools: frozenset[str], ints: frozenset[str]) -> pd.DataFrame:
    """Turn boolean tokens and large whole numbers read as text into what a whole-file read gives."""
    for name in bools:
        if name in chunk.columns:
            chunk[name] = chunk[name].map(lambda v: _BOOL_TOKENS.get(v, v), na_action="ignore").astype(object)
    for name in ints:
        if name in chunk.columns:
            chunk[name] = text_to_int64(chunk[name])
    return chunk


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
    #: Columns of booleans with blanks: a whole-file read holds True/False/NaN objects.
    bool_objects: frozenset[str] = frozenset()
    #: Columns of whole numbers with blanks, some too large for a float64 (read as Int64).
    exact_ints: frozenset[str] = frozenset()
    #: Columns planned as ``Int64`` that hold a fraction in this file.
    fractional: set[str] = field(default_factory=set)
    #: Per column, the kinds of non-missing values in the whole file (see value_kinds),
    #: when asked for; ``None`` when the file's own schema fixes the types.
    kinds: dict[str, frozenset[str]] | None = None
    #: Blank cells per column, every chunk.
    blanks: dict[str, int] = field(default_factory=dict)
    #: Distinct text of the columns the recipe maps categories in, every chunk.
    spellings: dict[str, set[str]] = field(default_factory=dict)


def value_kinds(series: pd.Series) -> set[str]:
    """Kinds of the non-missing values: ``int`` (whole numbers), ``float``, ``bool``, ``text``."""
    values = series.dropna()
    if values.empty:
        return set()
    dtype = values.dtype
    if pd.api.types.is_bool_dtype(dtype):
        return {"bool"}
    if pd.api.types.is_integer_dtype(dtype):
        return {"int"}
    if pd.api.types.is_float_dtype(dtype):
        return {"int"} if bool((values % 1 == 0).all()) else {"float"}
    inferred = pd.api.types.infer_dtype(values, skipna=True)
    if inferred == "boolean":
        return {"bool"}
    if inferred == "integer":
        return {"int"}
    if inferred in ("floating", "mixed-integer-float"):
        numbers = pd.to_numeric(values, errors="coerce")
        return {"int"} if bool((numbers % 1 == 0).all()) else {"float"}
    return {"text"}


def _scan(
    recipe: Recipe, in_path: Path, chunksize: int, kwargs: dict, *, formats: bool, kinds: bool = False
) -> _Scan:
    """Pass 1: one bounded-memory read to learn what a whole-frame read would infer.

    Streaming used to trust the dtypes recorded in the recipe fingerprint; a later chunk
    that did not fit crashed with a raw pandas error, and a blank beyond the drift head
    made the output differ from ``apply_recipe`` (``2`` vs ``2.0``). Scanning first
    fixes both: dtypes are the ones the whole file infers, and drift covers every row.
    """
    from .drift import UnparsedDates, _date_ops, category_columns, has_fraction, planned_int64

    seen: dict[str, set[str]] = {}
    blanks: dict[str, int] = {}
    spellings: dict[str, set[str]] = {}
    mapped = category_columns(recipe) if formats else []
    rows = 0
    date_ops = list(_date_ops(recipe)) if formats else []
    currencies: dict[str, set[str]] = {c.source: set() for c in recipe.columns if formats and c.currency}
    unparsed: dict[str, UnparsedDates] = {}
    if _check_row_widths(in_path, kwargs, chunked=True) and "usecols" not in kwargs:
        # pandas 3.1's chunked reader refuses the padding a whole-file read gets past.
        kwargs["usecols"] = range(header_width(in_path, kwargs))
    scan_kwargs = {k: v for k, v in kwargs.items() if k != "dtype"}
    if kwargs.get("dtype") is str:  # text=True reads everything as text
        scan_kwargs["dtype"] = str
    states: dict[str, set[str]] = {}
    found: dict[str, set[str]] = {}
    extremes: dict[str, tuple[float, float]] = {}
    fractional: set[str] = set()
    planned = planned_int64(recipe) if formats else set()
    with _csv_chunks(in_path, chunksize, scan_kwargs) as chunks:
        for chunk in chunks:
            rows += len(chunk)
            for col in chunk.columns:
                seen.setdefault(str(col), set()).add(str(chunk[col].dtype))
                state = _bool_state(chunk[col])
                if state == "bigint":
                    raise CannotStream(
                        f"Cannot stream: column {col!r} holds integers too large for 64 bits. "
                        "Chunks cannot pin it to one type that reproduces a whole-file read. "
                        "Replay it whole with apply_recipe() (CLI: drop --chunksize), or plan "
                        "with text=True so every value stays text."
                    )
                states.setdefault(str(col), set()).add(state)
                if chunk[col].dtype in ("int64", "float64") and state != "blank":
                    low, high = chunk[col].min(), chunk[col].max()
                    was = extremes.get(str(col), (low, high))
                    extremes[str(col)] = (min(low, was[0]), max(high, was[1]))
                    if col in planned and str(col) not in fractional and has_fraction(chunk[col]):
                        fractional.add(str(col))
                if kinds:
                    found.setdefault(str(col), set()).update(value_kinds(chunk[col]))
            _scan_values(chunk, date_ops, unparsed, currencies)
            _count_blanks(chunk, blanks)
            _scan_spellings(chunk, mapped, spellings)
    if not rows:
        _refuse_empty_slice(in_path, pd.DataFrame(), kwargs.get("nrows"), (recipe.read or {}).get("skiprows"))
    # A boolean column with a blank somewhere is read whole as True/False/NaN objects.
    # Chunks without the blank read as bool, so read it as text and map the tokens back.
    bool_objects = frozenset(
        col for col, found in states.items()
        if "bool" in found and "other" not in found and seen[col] != {"bool"}
    )
    dtypes = {
        col: "object" if col in bool_objects else _merge_dtype(col, names)
        for col, names in seen.items()
    }
    dtypes.update(_float_literals(in_path, chunksize, scan_kwargs, [
        col for col, dtype in dtypes.items()
        if dtype == "float64" and col in extremes
        and float_needs_literals(*extremes[col], blanks=blanks[col] > 0)
    ]))
    for col, dtype in dtypes.items():
        if dtype == "object" and states[col] <= {"other", "blank"} and "object" not in seen[col]:
            found[col] = {"text"}
    return _Scan(
        dtypes=dtypes, rows=rows, unparsed=unparsed, currencies=currencies,
        bool_objects=bool_objects,
        exact_ints=frozenset(col for col, dtype in dtypes.items() if dtype == "Int64"),
        fractional=fractional,
        kinds={c: frozenset(k) for c, k in found.items()} if kinds else None,
        blanks=blanks, spellings=spellings,
    )


def _float_literals(path: Path, chunksize: int, kwargs: dict, columns: list[str]) -> dict[str, str]:
    """The types a whole-file read settles on for float columns it reads again as text."""
    if not columns:
        return {}
    literals = {col: FloatLiterals() for col in columns}
    with _csv_chunks(path, chunksize, {**kwargs, "dtype": str, "usecols": columns}) as chunks:
        for chunk in chunks:
            for col, seen in literals.items():
                seen.add(chunk[col])
    return {col: seen.dtype for col, seen in literals.items()}


def _count_blanks(chunk: pd.DataFrame, blanks: dict[str, int]) -> None:
    from .fingerprint import blank_count

    for col in chunk.columns:
        blanks[str(col)] = blanks.get(str(col), 0) + blank_count(chunk[col])


def _scan_spellings(chunk: pd.DataFrame, columns: list[str], seen: dict[str, set[str]]) -> None:
    from .drift import _MAX_SPELLINGS, distinct_text

    for col in columns:
        found = seen.setdefault(col, set())
        # Past the cap the column is skipped, so there is no need to keep collecting.
        if col in chunk.columns and len(found) <= _MAX_SPELLINGS:
            found |= distinct_text(chunk[col])


def _scan_values(chunk: pd.DataFrame, date_ops, unparsed: dict, currencies: dict) -> None:
    """Collect what drift checks need from one chunk: unparsed dates and currencies."""
    from .drift import UnparsedDates, unparsed_dates
    from .ops import observed_currencies

    for src, op in date_ops:
        if src in chunk.columns:
            unparsed.setdefault(str(src), UnparsedDates()).add(unparsed_dates(chunk[src], op))
    for src, codes in currencies.items():
        if src in chunk.columns:
            codes.update(observed_currencies(chunk[src]))


@contextmanager
def _csv_chunks(path: Path, chunksize: int, kwargs: dict) -> Iterator[Iterator[pd.DataFrame]]:
    """Chunks of a (possibly compressed) CSV, with read failures as CleanFrameError."""
    with pandas_source(path) as src:
        try:
            reader = pd.read_csv(src, chunksize=chunksize, **kwargs, **parser_options(kwargs))
        except Exception as exc:  # noqa: BLE001
            raise CleanFrameError(f"Could not open {path.name} for streaming: {exc}.") from exc
        with reader:
            yield _iter_chunks(reader, path, chunksize)


def _whole_file_drift(head_report: Any, scan: _Scan, recipe: Recipe, source: str) -> Any:
    """Head-sample drift, with dtype / row-count / format findings widened to every row."""
    from .drift import (
        DriftFinding,
        DriftReport,
        _learned_shapes,
        add_shape_findings,
        add_spelling_findings,
        currency_drift_finding,
        format_drift_finding,
    )
    from .types import Severity

    widened = {
        "dtype_change", "blank_column", "null_rate_change", "unmapped_spelling", "format_drift",
        "number_format_drift", "row_count_change", "currency_change",
    }
    report = DriftReport(
        findings=[f for f in head_report.findings if f.kind not in widened], source=source
    )
    fp = recipe.source_fingerprint or {}
    expected = {str(k): str(v) for k, v in (fp.get("dtypes") or {}).items()}
    add_shape_findings(report, fp, expected, scan.dtypes, scan.blanks, scan.rows, scan.fractional)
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
    add_spelling_findings(report, recipe, scan.spellings)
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
    with _csv_chunks(path, chunksize, read) as chunks:
        return _observe_numbers(samples, chunks)


def _observe_numbers(samples: list, chunks: Iterator[pd.DataFrame]) -> list:
    for chunk in chunks:
        for sample in samples:
            if sample.remaining and sample.column in chunk.columns:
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
        raise CannotStream(
            "Streaming does not support Excel sheet selection (recipe.read.sheet). "
            "Use apply_recipe() / cleanframe apply without --chunksize for workbooks."
        )
    kwargs: dict = {
        "encoding": read.get("encoding") or "utf-8-sig",
        "index_col": False,
    }
    if read.get("sep") is not None:
        kwargs["sep"] = read["sep"]
    elif split_suffix(path)[0] == ".tsv":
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


class _CsvStream:
    """CSV-family input: pandas' chunked reader with whole-file dtypes pinned."""

    def __init__(self, recipe: Recipe, path: Path, chunksize: int) -> None:
        self.recipe = recipe
        self.path = path
        self.chunksize = chunksize
        self.read_kwargs = _stream_read_kwargs(recipe, path)
        self.bool_objects: frozenset[str] = frozenset()
        self.exact_ints: frozenset[str] = frozenset()

    def scan(self, *, formats: bool, kinds: bool = False) -> _Scan:
        scan = _scan(self.recipe, self.path, self.chunksize, self.read_kwargs, formats=formats, kinds=kinds)
        if not self.read_kwargs.get("dtype"):
            self.read_kwargs["dtype"] = {col: _pin_for(m) for col, m in scan.dtypes.items()}
            self.bool_objects = scan.bool_objects
            self.exact_ints = scan.exact_ints
        return scan

    def head(self, rows: int) -> pd.DataFrame:
        kwargs = dict(self.read_kwargs)
        kwargs["nrows"] = min(rows, self.read_kwargs.get("nrows", rows))
        with pandas_source(self.path) as src:
            return self._typed(pd.read_csv(src, **kwargs, **parser_options(kwargs)))

    def _typed(self, frame: pd.DataFrame) -> pd.DataFrame:
        return _restore(frame, self.bool_objects, self.exact_ints)

    def number_findings(self, scan: _Scan) -> list:
        return _number_findings(self.recipe, self.path, scan, self.read_kwargs, self.chunksize)

    @contextmanager
    def chunks(self) -> Iterator[Iterator[pd.DataFrame]]:
        with _csv_chunks(self.path, self.chunksize, self.read_kwargs) as chunks:
            yield (self._typed(chunk) for chunk in chunks)

    def empty(self) -> pd.DataFrame:
        with pandas_source(self.path) as src:
            return self._typed(
                pd.read_csv(src, **{**self.read_kwargs, "nrows": 0}, **parser_options(self.read_kwargs))
            )


class _TypedStream:
    """Parquet, Arrow IPC (Feather) or JSON Lines input."""

    def __init__(self, recipe: Recipe, path: Path, chunksize: int) -> None:
        self.recipe = recipe
        self.path = path
        self.chunksize = chunksize
        self.source = TypedSource(path, recipe.read or {}, chunksize)

    def scan(self, *, formats: bool, kinds: bool = False) -> _Scan:
        from .drift import _date_ops, category_columns, has_fraction, planned_int64

        planned = planned_int64(self.recipe) if formats else set()
        fractional: set[str] = set()
        date_ops = list(_date_ops(self.recipe)) if formats else []
        mapped = category_columns(self.recipe) if formats else []
        blanks: dict[str, int] = {}
        spellings: dict[str, set[str]] = {}
        currencies: dict[str, set[str]] = {
            c.source: set() for c in self.recipe.columns if formats and c.currency
        }
        unparsed: dict = {}
        rows = 0
        for chunk in self.source.scan():
            rows += len(chunk)
            _scan_values(chunk, date_ops, unparsed, currencies)
            absent = rows - len(chunk)
            for col in chunk.columns:  # a JSON key first seen now is blank in every earlier row
                blanks.setdefault(str(col), absent)
            for col in blanks.keys() - set(map(str, chunk.columns)):
                blanks[col] += len(chunk)
            _count_blanks(chunk, blanks)
            _scan_spellings(chunk, mapped, spellings)
            fractional |= {c for c in planned if c in chunk.columns and has_fraction(chunk[c])}
        self.source.check_columns_json()
        if not rows:
            _refuse_empty_slice(self.path, pd.DataFrame(), self.source.nrows, self.source.skiprows)
        return _Scan(
            dtypes=self.source.dtypes, rows=rows, unparsed=unparsed, currencies=currencies,
            kinds=self.source.value_kinds if kinds else None, fractional=fractional,
            blanks=blanks, spellings=spellings,
        )

    def head(self, rows: int) -> pd.DataFrame:
        parts, have = [], 0
        for frame in self.source.frames():
            parts.append(frame.head(rows - have))
            have += len(parts[-1])
            if have >= rows:
                break
        return pd.concat(parts, ignore_index=True) if parts else self.source.empty()

    def number_findings(self, scan: _Scan) -> list:
        from .drift import NumberFormatSample

        samples = [
            NumberFormatSample(col.source, op.params)
            for col in self.recipe.columns
            if canonicalize_dtype(scan.dtypes.get(col.source)) in ("string", "category")
            for op in col.ops if op.name == "parse_number"
        ]
        if not samples:
            return []
        return _observe_numbers(samples, self.source.frames())

    @contextmanager
    def chunks(self) -> Iterator[Iterator[pd.DataFrame]]:
        # Closed even when a chunk fails: Windows cannot replace a file that is still open.
        with contextlib.closing(self.source.frames()) as frames:
            yield _guard_chunks(frames, self.path, self.chunksize)

    def empty(self) -> pd.DataFrame:
        return self.source.empty()


def _guard_chunks(frames: Iterator[pd.DataFrame], path: Path, chunksize: int) -> Iterator[pd.DataFrame]:
    """Yield chunks, turning an unexpected reader failure into a CleanFrameError."""
    n = 0
    while True:
        try:
            frame = next(frames)
        except StopIteration:
            return
        except CleanFrameError:
            raise
        except Exception as exc:  # noqa: BLE001 - IO/parse boundary
            raise CleanFrameError(
                f"Could not read {path.name} near data row {n * chunksize + 1:,} "
                f"(chunk {n + 1}): {exc}."
            ) from exc
        yield frame
        n += 1


@contextmanager
def _reading(path: Path) -> Iterator[None]:
    """Turn any failure to read ``path`` (a cut archive, a corrupt page) into a CleanFrameError."""
    try:
        yield
    except (CleanFrameError, Warning):  # a caller may have turned advisories into errors
        raise
    except Exception as exc:  # noqa: BLE001 - IO/parse boundary
        detail = str(exc).strip().rstrip(".")
        raise CleanFrameError(f"Could not read {path.name}: {type(exc).__name__}: {detail}.") from exc


def _stream_source(recipe: Recipe, path: Path, chunksize: int) -> _CsvStream | _TypedStream:
    suffix, compression = split_suffix(path)
    check_compression(path, suffix, compression)
    if path.is_file() and is_empty(path):
        raise CleanFrameError(f"Input file is empty (no columns to parse): {path}")
    if suffix in _CSV_STREAM_SUFFIXES:
        return _CsvStream(recipe, path, chunksize)
    if suffix in TYPED_STREAM_SUFFIXES:
        return _TypedStream(recipe, path, chunksize)
    if suffix in JSON_SUFFIXES:
        raise CannotStream(
            f"Streaming reads JSON Lines (.jsonl/.ndjson), not a {suffix} document: a JSON "
            "array must be parsed whole. Replay it with apply_recipe() (CLI: drop "
            "--chunksize), or convert it to .jsonl."
        )
    raise CannotStream(
        f"Streaming (--chunksize) reads CSV/TSV, Parquet, Feather/Arrow and JSON Lines "
        f"files, not {suffix or 'this file'}. Use apply_recipe() for Excel workbooks."
    )


def whole_file_fingerprint(
    recipe: Recipe, path: str | Path, *, chunksize: int = 100_000, head_rows: int | None = None
) -> dict:
    """Column types, row count and leading-row hash of the whole file, read as replay reads it.

    One bounded-memory pass, the same first pass :func:`stream_apply` makes. Used
    after planning on a sample so the recipe's fingerprint describes the file, not
    the sample. ``kinds`` maps each column to the kinds of values it holds (see
    :func:`value_kinds`), or is ``None`` for Parquet/Feather, whose schema fixes them.
    Raises :class:`CleanFrameError` for inputs streaming cannot scan.
    """
    from .fingerprint import (
        DEFAULT_SAMPLE_ROWS,
        NULL_SHARE_KEY,
        fingerprint_dataframe,
        null_shares,
    )

    rows = head_rows or DEFAULT_SAMPLE_ROWS
    with _reading(Path(path)):
        source = _stream_source(recipe, Path(path), chunksize)
        scan = source.scan(formats=False, kinds=True)
        leading = source.head(rows)
    head = fingerprint_dataframe(leading, sample_rows=rows)
    return {
        "dtypes": dict(scan.dtypes), "row_count": scan.rows, "hash_sample": head["hash_sample"],
        NULL_SHARE_KEY: null_shares(scan.blanks, scan.rows),
        "kinds": None if scan.kinds is None else {c: sorted(k) for c, k in scan.kinds.items()},
    }


def _commit(
    out_staged: Path | None, out_path: Path | None, q_staged: Path | None, q_path: Path | None
) -> None:
    """Move the staged quarantine, then the staged output, into place as one step.

    The output goes last, so a new output always comes with its new quarantine. If
    the output cannot be moved (a file locked by another program, say), the previous
    quarantine file is put back, so the pair on disk stays the one from the same run.
    """
    backup: Path | None = None
    if q_staged is not None and q_path is not None:
        if q_path.exists() and out_staged is not None:
            backup = q_path.with_name(f".cf-prev-{os.getpid()}-{q_path.name}")
            os.replace(q_path, backup)
        try:
            os.replace(q_staged, q_path)
        except OSError:
            if backup is not None:
                os.replace(backup, q_path)
            raise
    try:
        if out_staged is not None and out_path is not None:
            os.replace(out_staged, out_path)
    except OSError:
        if q_staged is not None and q_path is not None:
            with contextlib.suppress(OSError):
                if backup is not None:
                    os.replace(backup, q_path)
                    backup = None  # restored
                else:
                    q_path.unlink()
        if backup is not None:  # could not be put back: keep it, and say where
            raise OSError(
                f"could not move the output into place, and the previous quarantine "
                f"is kept as {backup}"
            ) from None
        raise
    if backup is not None:
        with contextlib.suppress(OSError):
            backup.unlink()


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
    """Replay ``recipe`` over ``in_path`` in chunks, writing the cleaned rows to
    ``out_path`` without ever holding the whole file in memory.

    Input may be CSV/TSV (optionally compressed: ``.gz``, ``.bz2``, ``.xz``, ``.zst``,
    ``.zip``), Parquet, Feather/Arrow IPC, or JSON Lines (optionally compressed).
    Output format follows ``out_path``'s extension: CSV/TSV or JSON Lines (either may
    be compressed), Parquet or Feather.

    Refuses (raises) if the recipe contains any non-row-independent op/validation, so
    the streamed output equals a whole-frame replay. The file is read at least twice:
    a first bounded-memory pass learns the column types a whole-file read would give
    (so ``2`` renders as ``2.0`` when a blank appears later) and checks drift over every
    row; the second pass cleans and writes. Quarantined rows are written only when
    ``quarantine_path`` is given (otherwise counted and warned about, like ``apply``).

    ``recipe.read`` selection (``columns`` / ``sep`` / ``encoding`` / ``skiprows`` /
    ``nrows``) is applied the same way as :func:`apply_recipe`. Output is written to a
    temporary sibling file and atomically replaced onto ``out_path`` when the stream
    completes successfully and passes any configured ``gate``. Pass ``out_path=None``
    for a full dry run with no data or quarantine files.

    Like :func:`apply_recipe`, schema drift is checked first (over every row) and, by
    default, refuses (``on_drift="error"``) so a drifted file is never silently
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
        if target is not None:
            check_stream_output(target)
    mode = Mode.coerce(mode)
    if on_drift not in ("error", "warn", "ignore"):
        raise CleanFrameError(
            f"on_drift must be one of ['error', 'warn', 'ignore'], got {on_drift!r}."
        )
    with _reading(in_path):
        source = _stream_source(recipe, in_path, chunksize)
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
    with _reading(in_path):
        scan = source.scan(formats=do_drift)

    drift = None
    if do_drift:
        from .drift import detect_drift
        from .errors import DriftError
        from .fingerprint import DEFAULT_SAMPLE_ROWS

        # Fingerprint what will actually be replayed. Inference on the head
        # alone loses leading zeros and misses types inferred from later rows.
        with _reading(in_path):
            head = source.head(DEFAULT_SAMPLE_ROWS)
        drift = _whole_file_drift(
            detect_drift(head, recipe, source=str(in_path)), scan, recipe, str(in_path)
        )
        with _reading(in_path):
            drift.findings.extend(source.number_findings(scan))
        if drift.has_drift and (on_drift == "error" or mode is Mode.STRICT):
            raise DriftError(drift.render(), report=drift)
        if drift.has_drift and on_drift == "warn":
            warnings.warn("CleanFrame: " + drift.render(), CleanFrameWarning, stacklevel=2)

    state = _chunk_state.StreamState(rows=scan.rows)
    while True:
        logger.info("streaming %s -> %s in chunks of %d row(s)", in_path, out_path, chunksize)
        try:
            with _chunk_state.streaming(state):
                return _replay(
                    recipe, source, in_path, out_path, q_path, state,
                    StreamSummary(out_path=out_path, drift=drift), mode, gate,
                )
        except _TypesSettled:
            logger.info("a result type depends on the whole file; streaming again with it fixed")


class _TypesSettled(Exception):
    """Chunks gave an op different result types. The state now holds the whole file's."""


def _replay(
    recipe: Recipe,
    source: _CsvStream | _TypedStream,
    in_path: Path,
    out_path: Path | None,
    q_path: Path | None,
    state: _chunk_state.StreamState,
    summary: StreamSummary,
    mode: Mode,
    gate: QualityGate | None,
) -> StreamSummary:
    """Clean and write every chunk. Nothing reaches the output paths unless all of it succeeds."""
    chunk_warnings: dict[tuple[type, str], None] = {}
    writers: list[ChunkWriter] = []

    def _open_writer(stack: ExitStack, final: Path) -> ChunkWriter:
        staged = stack.enter_context(temporary_sibling(final))
        writer = open_chunk_writer(staged, final)
        # Registered after the staging file, so it runs first: handles close before unlink.
        stack.callback(writer.abort)
        writers.append(writer)
        return writer

    try:
        with ExitStack() as staging:
            out_writer = _open_writer(staging, out_path) if out_path else None
            q_writer: ChunkWriter | None = None
            with source.chunks() as chunks:
                for chunk in chunks:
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
                    if out_writer is not None:
                        out_writer.write(result.dataframe)
                    if result.has_quarantine and q_path is not None:
                        if q_writer is None:
                            q_writer = _open_writer(staging, q_path)
                        q_writer.write(result.quarantine)
                    summary.rows_in += len(chunk)
                    summary.rows_out += len(result.dataframe)
                    summary.changed_cells += result.diff.changed_cells
                    summary.rows_dropped += len(result.diff.dropped_rows)
                    summary.rows_quarantined += len(result.quarantine)
                    summary.chunks += 1
                    logger.debug("chunk %d done (%d row(s) in so far)", summary.chunks, summary.rows_in)

            again, refusal = state.settle()
            if refusal is not None:
                raise CannotStream(refusal)
            if again:
                raise _TypesSettled

            if not summary.chunks:
                # nrows=0 can produce no chunks. Still apply renames, drops and
                # required-column checks to the empty schema.
                with _reading(in_path):
                    empty = source.empty()
                result = execute(recipe, empty, mode=mode, max_diff_changes=0)
                if out_writer is not None:
                    out_writer.write(result.dataframe)

            if gate is not None:
                gate.check(summary)
            # A caller may treat advisories as exceptions. Raise these before
            # replacing a previously successful output.
            for category, message in chunk_warnings:
                warnings.warn(message, category, stacklevel=3)
            if summary.parse_losses:
                detail = ", ".join(f"{col} ({n:,})" for col, n in sorted(summary.parse_losses.items()))
                warnings.warn(
                    f"CleanFrame: values became missing because an op could not parse them: {detail}",
                    CleanFrameWarning,
                    stacklevel=3,
                )
            if summary.rows_quarantined and q_path is None and out_path is not None:
                warnings.warn(
                    f"CleanFrame: {summary.rows_quarantined:,} row(s) quarantined by validation "
                    "and not saved. Pass quarantine_path (CLI --quarantine FILE) to keep them.",
                    CleanFrameWarning,
                    stacklevel=3,
                )

            # Input handles are closed by now, so an explicit in-place write works on Windows.
            for writer in writers:
                writer.close()
            _commit(
                out_writer.path if out_writer is not None else None,
                out_path,
                q_writer.path if q_writer is not None else None,
                q_path,
            )
            if q_writer is not None:
                summary.quarantine_path = q_path
    except OSError as exc:
        raise OutputError(f"Could not write streamed output: {exc}.") from exc
    return summary


__all__ = [
    "stream_apply",
    "check_streamable",
    "is_op_streamable",
    "is_validation_streamable",
    "StreamSummary",
]
