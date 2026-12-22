"""Chunked readers and writers for streamed replay beyond plain CSV.

Readers yield pandas chunks typed exactly as a whole-file read would type them.
That takes a first pass over the file: a Parquet integer column with a null in
row 9,000,000 is ``float64`` when read whole, so every earlier chunk must be cast
to ``float64`` as well, or the streamed output would print ``2`` where
``apply_recipe`` prints ``2.0``. JSON Lines files repeat the per-column inference
of :func:`cleanframe.dataio._read_json_table` from whole-file statistics.

Writers append chunk by chunk. Parquet and Feather need one schema for the whole
file. A column that is empty in the first chunk has no type yet, so chunks are
first spooled to Arrow IPC segments next to the output and then rewritten under
the unified schema. Memory stays bounded by one chunk.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import IO, Any

import numpy as np
import pandas as pd

from ._formats import (
    ARROW_SUFFIXES,
    CSV_SUFFIXES,
    JSON_LINES_SUFFIXES,
    member_name,
    open_binary_write,
    open_text,
    split_suffix,
)
from ._util import sanitize_dataframe_for_csv
from .errors import CleanFrameError, OutputError


class CannotStream(CleanFrameError):
    """This input or recipe has no chunk-by-chunk equivalent of a whole-file read.

    A deliberate refusal about the file's shape, not a fault in the data: callers
    that only need the whole file's types may read it whole instead.
    """

#: Input formats streamed by :class:`TypedSource`.
TYPED_STREAM_SUFFIXES = (".parquet", *ARROW_SUFFIXES, *JSON_LINES_SUFFIXES)
#: Output formats a stream can write (CSV family and JSON Lines may be compressed).
STREAM_OUTPUT_SUFFIXES = (*CSV_SUFFIXES, *JSON_LINES_SUFFIXES, ".parquet", *ARROW_SUFFIXES)

_NUMERIC_KINDS = ("i", "u", "f")


def _needs_pyarrow(what: str) -> Any:
    try:
        import pyarrow as pa
    except ImportError:
        raise CleanFrameError(
            f"{what} needs pyarrow, which is not installed. "
            'Run `pip install "cleanframe-engine[parquet]"`.'
        ) from None
    return pa


def index_as_columns(df: pd.DataFrame) -> pd.DataFrame:
    """A stored pandas index is data: its named levels become ordinary columns.

    ``df.set_index("order_id").to_parquet(...)`` keeps ``order_id`` as the index;
    dropping it would lose a column without a word. An unnamed default index is
    only row numbers and is dropped.
    """
    named = [name for name in df.index.names if name is not None]
    if named and not any(name in df.columns for name in named):
        return df.reset_index()
    return df.reset_index(drop=True)


def range_indexes(schema: Any) -> list[tuple[str, int, int]]:
    """Named pandas RangeIndexes a file stores as metadata, not as a column.

    ``df.set_index("order_id")`` with consecutive ids is saved as ``start``/``step``
    only. A whole-file read rebuilds it; a batch cannot (its length differs), so
    chunked readers rebuild the values from each batch's row offset.
    """
    raw = (schema.metadata or {}).get(b"pandas")
    if not raw:
        return []
    try:
        info = json.loads(raw)
    except ValueError:
        return []
    return [
        (str(entry["name"]), int(entry.get("start", 0)), int(entry.get("step", 1)))
        for entry in info.get("index_columns", [])
        if isinstance(entry, dict) and entry.get("kind") == "range" and entry.get("name") is not None
    ]


def with_range_indexes(frame: pd.DataFrame, ranges: list[tuple[str, int, int]], offset: int) -> pd.DataFrame:
    """Add a stored RangeIndex's values for rows ``offset`` onwards, first, as a whole read has them."""
    for position, (name, start, step) in enumerate(ranges):
        if name not in frame.columns:
            frame.insert(position, name, start + step * (offset + np.arange(len(frame), dtype=np.int64)))
    return frame


@contextlib.contextmanager
def ipc_batches(path: Path) -> Iterator[tuple[Any, Iterator[Any]] | None]:
    """``(schema, record batches)`` of an Arrow IPC file, in file or stream format.

    The file format (Feather v2) starts with ``ARROW1`` and the stream format (what
    ``pyarrow.ipc.new_stream`` and Arrow Flight write) has no magic. Yields ``None``
    for a Feather v1 file, which has no record batches and is read whole.
    """
    import pyarrow as pa

    with open(path, "rb") as fh:
        magic = fh.read(6)
    if magic[:4] == b"FEA1":
        yield None
        return
    source = pa.memory_map(str(path))
    try:
        try:
            if magic == b"ARROW1":
                reader = pa.ipc.open_file(source)
                batches: Iterator[Any] = (reader.get_batch(i) for i in range(reader.num_record_batches))
            else:
                reader = pa.ipc.open_stream(source)
                batches = iter(reader)
        except pa.ArrowException as exc:
            raise CleanFrameError(
                f"Could not read {path.name}: it is not an Arrow IPC file (file or stream "
                f"format) or a Feather file ({exc})."
            ) from exc
        yield reader.schema, batches
    finally:
        source.close()


def arrow_to_pandas(table: Any) -> pd.DataFrame:
    """Convert like pandas' own Parquet and Feather readers do, keeping a stored index as columns."""
    try:
        from pandas.io._util import arrow_table_to_pandas
    except ImportError:  # pandas < 2.2
        return index_as_columns(table.to_pandas())
    return index_as_columns(arrow_table_to_pandas(table))


def _int_extremes(column: Any) -> tuple[int, int] | None:
    """Lowest and highest value of an Arrow integer column, or ``None`` for any other."""
    import pyarrow as pa
    import pyarrow.compute as pc

    if not pa.types.is_integer(column.type) or column.type.bit_width != 64:
        return None
    found = pc.min_max(column).as_py()
    return None if found["min"] is None else (found["min"], found["max"])


def _needs_exact(low: int, high: int) -> bool:
    """Whether a float64 would round a value here and an ``Int64`` can hold them all."""
    return (high >= 2**53 or low <= -(2**53)) and high < 2**63


def _arrow_int64(column: Any) -> pd.Series:
    import pyarrow as pa
    import pyarrow.compute as pc

    column = column.cast(pa.int64())
    values = pc.fill_null(column, 0).to_numpy()
    return pd.Series(pd.arrays.IntegerArray(np.array(values, dtype="int64"), pc.is_null(column).to_numpy()))


def exact_ints(frame: pd.DataFrame, table: Any) -> pd.DataFrame:
    """``frame`` with the integer columns that a null turned to float, and rounded, as ``Int64``.

    ``table`` holds the same rows before conversion. Columns whose values all fit a
    float64 exactly keep the float64 pandas gives them.
    """
    for name in table.column_names:
        if name in frame.columns and str(frame[name].dtype) == "float64":
            column = table.column(name)
            extremes = _int_extremes(column) if column.null_count else None
            if extremes is not None and _needs_exact(*extremes):
                frame[name] = _arrow_int64(column).set_axis(frame.index)
    return frame


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------
class TypedSource:
    """Chunks of a Parquet, Arrow IPC or JSON Lines file for streamed replay."""

    _READ_KEYS = {"columns", "nrows", "skiprows", "encoding", "text"}

    def __init__(self, path: Path, read: dict, chunksize: int) -> None:
        self.path = path
        self.suffix, self.compression = split_suffix(path)
        self.chunksize = chunksize
        read = dict(read or {})
        if read.get("sheet") is not None:
            raise CleanFrameError(
                f"recipe.read.sheet applies to Excel files only, not {self.suffix}."
            )
        if read.get("header_row") is not None or read.get("blank_lines"):
            raise CannotStream(
                f"header_row= applies to CSV and Excel files only, not {self.suffix}."
            )
        unknown = sorted(k for k, v in read.items() if v is not None and k not in self._READ_KEYS)
        if self.suffix in JSON_LINES_SUFFIXES:
            unknown = [k for k in unknown if k != "lines"]
        if unknown or (read.get("encoding") and self.suffix not in JSON_LINES_SUFFIXES):
            extra = unknown or ["encoding"]
            raise CannotStream(
                f"Streaming {self.suffix} files does not support the recipe's read "
                f"option(s) {extra}. Replay it whole with apply_recipe() (CLI: drop --chunksize)."
            )
        if read.get("lines") is False:
            raise CannotStream(
                "Streaming reads JSON Lines; this recipe reads the file as one JSON document. "
                "Replay it whole with apply_recipe() (CLI: drop --chunksize)."
            )
        self.encoding = read.get("encoding") or "utf-8-sig"
        self.columns = list(read["columns"]) if read.get("columns") is not None else None
        self.nrows = read.get("nrows")
        if self.nrows is not None and (
            isinstance(self.nrows, bool) or not isinstance(self.nrows, int) or self.nrows < 0
        ):
            raise CleanFrameError(f"nrows must be 0 or more, got {self.nrows!r}.")
        self.skiprows = read.get("skiprows")
        if self.skiprows is not None:
            if isinstance(self.skiprows, bool) or not isinstance(self.skiprows, (int, list, tuple)):
                raise CleanFrameError(
                    "skiprows must be a row count or a list of row numbers, got "
                    f"{type(self.skiprows).__name__}."
                )
            if isinstance(self.skiprows, int) and self.skiprows < 0:
                raise CleanFrameError(f"skiprows must be 0 or more, got {self.skiprows}.")
        self.is_json = self.suffix in JSON_LINES_SUFFIXES
        if not self.is_json:
            _needs_pyarrow(f"Streaming {self.suffix}")
        # Filled by the scan.
        self._order: dict[str, None] = {}
        self._stats: dict[str, dict[str, Any]] = {}
        self._dtypes: dict[str, set[str]] = {}
        self._casts: dict[str, Any] = {}
        self._scanned = False
        self._rows_seen = 0
        #: Per 64-bit integer column of a Parquet/Arrow file: lowest and highest value.
        self._ranges: dict[str, tuple[int, int]] = {}

    # -- raw chunks ----------------------------------------------------------
    def _raw_frames(self) -> Iterator[pd.DataFrame]:
        if self.is_json:
            yield from self._json_frames()
        elif self.suffix == ".parquet":
            yield from self._parquet_frames()
        else:
            yield from self._ipc_frames()

    def _check_columns(self, available: list[str]) -> None:
        if self.columns is None:
            return
        missing = [c for c in self.columns if c not in available]
        if missing:
            raise CleanFrameError(
                f"Requested column(s) not found in {self.path.name}: {missing}. "
                f"Available: {available}."
            )

    def _parquet_frames(self) -> Iterator[pd.DataFrame]:
        import pyarrow as pa
        import pyarrow.parquet as pq

        from .dataio import columnar_column_names

        self._check_columns(columnar_column_names(self.path, ".parquet"))
        try:
            parquet = pq.ParquetFile(self.path)
        except Exception as exc:  # noqa: BLE001 - IO boundary
            raise CleanFrameError(f"Could not open {self.path.name} as Parquet: {exc}.") from exc
        with contextlib.closing(parquet):
            if parquet.metadata.num_rows == 0:
                yield arrow_to_pandas(parquet.schema_arrow.empty_table()).pipe(self._select)
                return
            ranges = range_indexes(parquet.schema_arrow)
            offset = 0
            for batch in parquet.iter_batches(
                batch_size=self.chunksize, columns=self.columns, use_pandas_metadata=True
            ):
                frame = with_range_indexes(self._to_pandas(pa.Table.from_batches([batch])), ranges, offset)
                offset += batch.num_rows
                yield self._select(frame)

    def _ipc_frames(self) -> Iterator[pd.DataFrame]:
        import pyarrow as pa

        from .dataio import columnar_column_names

        self._check_columns(columnar_column_names(self.path, self.suffix))
        with ipc_batches(self.path) as ipc:
            if ipc is None:
                raise CannotStream(
                    f"{self.path.name} is a Feather v1 file, which has no record batches to "
                    "read in chunks. Read it whole with apply_recipe() (CLI: drop --chunksize)."
                )
            schema, batches = ipc
            pending: list[Any] = []
            rows = 0
            ranges = range_indexes(schema)
            offset = 0
            seen_batch = False

            def convert(batches: list[Any]) -> pd.DataFrame:
                nonlocal offset
                frame = with_range_indexes(self._to_pandas(pa.Table.from_batches(batches)), ranges, offset)
                offset += sum(b.num_rows for b in batches)
                return self._select(frame)

            for batch in batches:
                seen_batch = True
                if self.columns is not None:
                    batch = batch.select(self.columns)
                start = 0
                while start < batch.num_rows:
                    take = min(self.chunksize - rows, batch.num_rows - start)
                    pending.append(batch.slice(start, take))
                    rows += take
                    start += take
                    if rows == self.chunksize:
                        yield convert(pending)
                        pending, rows = [], 0
            if pending:
                yield convert(pending)
            elif not seen_batch:
                yield self._select(arrow_to_pandas(schema.empty_table()))

    def _to_pandas(self, table: Any) -> pd.DataFrame:
        """Convert one chunk, keeping the integers that a whole-file read keeps exact."""
        frame = arrow_to_pandas(table)
        for name in table.column_names:
            if name not in frame.columns:
                continue
            if not self._scanned:
                found = _int_extremes(table.column(name))
                if found is not None:
                    low, high = self._ranges.get(name, found)
                    self._ranges[name] = (min(low, found[0]), max(high, found[1]))
            elif self._casts.get(name) == "Int64" and str(frame[name].dtype) == "float64":
                frame[name] = _arrow_int64(table.column(name)).set_axis(frame.index)
        return frame

    def _select(self, frame: pd.DataFrame) -> pd.DataFrame:
        frame = frame.reset_index(drop=True)
        if self.columns is not None:
            frame = frame[self.columns]
        return frame

    def _json_frames(self) -> Iterator[pd.DataFrame]:
        rows: list[Any] = []
        try:
            handle = open_text(self.path, self.encoding, newline=None)
        except LookupError as exc:
            raise CleanFrameError(f"Unknown encoding {self.encoding!r}: {exc}.") from exc
        with handle:
            number = 0
            try:
                for number, line in enumerate(handle, start=1):  # noqa: B007
                    if not line.strip():
                        continue
                    try:
                        value = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise CleanFrameError(
                            f"{self.path.name}: line {number:,} is not valid JSON ({exc.msg} at "
                            f"column {exc.colno}). Fix or remove that line; JSON Lines files "
                            "hold one complete object per line."
                        ) from exc
                    if not isinstance(value, dict):
                        raise CleanFrameError(
                            f"{self.path.name}: line {number:,} holds a JSON "
                            f"{type(value).__name__}, not an object. Streaming needs one "
                            "object (one row) per line; replay this file with apply_recipe()."
                        )
                    rows.append(value)
                    if len(rows) == self.chunksize:
                        yield self._json_frame(rows)
                        rows = []
            except UnicodeDecodeError as exc:
                raise CleanFrameError(
                    f"Could not decode {self.path.name} as {self.encoding} near line "
                    f"{number + 1:,} ({exc.reason}). Record the right encoding in the "
                    "recipe's read: section."
                ) from exc
        if rows or not self._scanned:
            yield self._json_frame(rows)

    def _json_frame(self, rows: list[dict]) -> pd.DataFrame:
        frame = pd.DataFrame(rows, dtype=object)
        if self._scanned:
            frame = frame.reindex(columns=list(self._order))
            for name in frame.columns:
                frame[name] = frame[name].astype(object)
        return frame

    # -- pass 1 --------------------------------------------------------------
    def _observe(self, frame: pd.DataFrame) -> None:
        if self.is_json:
            for name in frame.columns:
                if name not in self._order and self._rows_seen:
                    # A key first seen now was missing from every earlier row.
                    self._stats.setdefault(name, {"kinds": set(), "nan": True, "lo": None, "hi": None})
                self._order.setdefault(name, None)
                col = frame[name]
                stat = self._stats.setdefault(name, {"kinds": set(), "nan": False, "lo": None, "hi": None})
                kind = pd.api.types.infer_dtype(col, skipna=True)
                if kind != "empty":
                    stat["kinds"].add(kind)
                if col.hasnans:
                    stat["nan"] = True
                if kind == "integer":
                    values = col.dropna()
                    lo, hi = values.min(), values.max()
                    stat["lo"] = lo if stat["lo"] is None else min(lo, stat["lo"])
                    stat["hi"] = hi if stat["hi"] is None else max(hi, stat["hi"])
            if len(frame) and len(frame.columns) < len(self._order):
                for name in self._order:
                    if name not in frame.columns:
                        self._stats[name]["nan"] = True  # a key missing from a row
            self._rows_seen += len(frame)
        else:
            for name in frame.columns:
                self._order.setdefault(str(name), None)
                self._dtypes.setdefault(str(name), set()).add(str(frame[name].dtype))

    def _json_plan(self) -> None:
        for name, stat in self._stats.items():
            kinds = stat["kinds"]
            kind = next(iter(kinds)) if len(kinds) == 1 else None
            if kind == "integer" and stat["nan"]:
                lo, hi = stat["lo"], stat["hi"]
                if -(2**63) <= lo and hi < 2**63:
                    self._casts[name] = "Int64"
                elif lo >= 0 and hi < 2**64:
                    self._casts[name] = "UInt64"
            elif kind in ("integer", "floating", "boolean"):
                # The whole-file infer_objects() decision depends only on the kind,
                # the range and whether a null appears, so a two-value probe settles it.
                if kind == "integer":
                    probe = [stat["lo"], stat["hi"]]
                elif kind == "floating":
                    probe = [0.5]
                else:
                    probe = [True]
                if stat["nan"]:
                    probe.append(None)
                target = pd.Series(probe, dtype=object).infer_objects().dtype
                if target != np.dtype(object):
                    self._casts[name] = target

    def _columnar_plan(self) -> None:
        for name, seen in self._dtypes.items():
            # An integer column with a null somewhere, holding a value a float rounds.
            if "float64" in seen and name in self._ranges and _needs_exact(*self._ranges[name]):
                self._casts[name] = "Int64"
                continue
            if len(seen) == 1:
                if next(iter(seen)) == "category":
                    self._casts[name] = self._whole_category(name)
                continue
            kinds: set[str] = set()
            for dtype in seen:
                try:
                    kinds.add(np.dtype(dtype).kind)
                except TypeError:
                    kinds.add("?")
            if kinds <= set(_NUMERIC_KINDS) and "f" in kinds:
                self._casts[name] = "float64"  # an integer column with a null somewhere
            elif seen <= {"bool", "object"}:
                self._casts[name] = object  # a boolean column with a null somewhere
            else:
                raise CannotStream(
                    f"Cannot stream {self.path.name}: column {name!r} reads as "
                    f"{' and '.join(sorted(seen))} in different chunks, so a chunked read "
                    "cannot reproduce the whole-file result. Replay it with apply_recipe()."
                )

    def _whole_category(self, name: str) -> Any:
        """The categorical dtype a whole-file read gives one column.

        A whole read joins each row group's (or record batch's) dictionary in order
        of first appearance. The same join runs here one piece at a time, on empty
        slices that keep only the dictionary, so memory follows the number of
        categories, not the number of rows.
        """
        import pyarrow as pa
        import pyarrow.parquet as pq
        from pandas.api.types import union_categoricals

        def pieces() -> Iterator[Any]:
            if self.suffix == ".parquet":
                with contextlib.closing(pq.ParquetFile(self.path)) as parquet:
                    for i in range(parquet.metadata.num_row_groups):
                        yield parquet.read_row_group(i, columns=[name]).column(name)
            else:
                with ipc_batches(self.path) as ipc:
                    for batch in ipc[1] if ipc is not None else ():
                        yield batch.column(name)

        parts: list[pd.Categorical] = []
        ordered = False
        for piece in pieces():
            for chunk in getattr(piece, "chunks", [piece]):
                if not pa.types.is_dictionary(chunk.type):
                    continue
                ordered = ordered or chunk.type.ordered
                empty = arrow_to_pandas(pa.table({name: chunk.slice(0, 0)}))[name]
                parts.append(pd.Categorical(empty, ordered=False))
        if not parts:  # no rows anywhere: read the (empty) column as a whole read does
            from .dataio import _read_columnar

            return _read_columnar(self.path, self.suffix, [name], {})[name].dtype
        joined = union_categoricals(parts, ignore_order=True)
        return pd.CategoricalDtype(joined.categories, ordered=ordered)

    def scan(self) -> Iterator[pd.DataFrame]:
        """Pass 1: yield the selected rows while learning the whole-file types.

        Types come from every row, as a whole-file read infers them before any
        row selection; the frames yielded are the selected rows, unconverted.
        """
        if self._scanned:
            raise RuntimeError("scan() runs once")
        # Types come from every row, so the scan reads to the end even past nrows.
        yield from self._slice(self._observed(self._raw_frames()), drain=True)
        if self.is_json:
            self._json_plan()
        else:
            self._columnar_plan()
        self._scanned = True

    def _observed(self, frames: Iterator[pd.DataFrame]) -> Iterator[pd.DataFrame]:
        for frame in frames:
            self._observe(frame)
            yield frame

    def _convert(self, frame: pd.DataFrame) -> pd.DataFrame:
        for name, target in self._casts.items():
            if name in frame.columns:
                frame[name] = frame[name].astype(target)
        return frame

    def frames(self) -> Generator[pd.DataFrame, None, None]:
        """Pass 2+: the selected rows, typed as a whole-file read types them."""
        if not self._scanned:
            raise RuntimeError("scan() must finish before frames()")
        empty = True
        for frame in self._slice(self._convert(f) for f in self._raw_frames()):
            if len(frame) or empty:
                empty = False
                yield frame

    _KINDS = {"integer": "int", "floating": "float", "mixed-integer-float": "float", "boolean": "bool"}

    @property
    def value_kinds(self) -> dict[str, frozenset[str]] | None:
        """Kinds of values per JSON Lines column; ``None`` for Parquet/Arrow, whose schema fixes them."""
        if not self.is_json:
            return None
        return {
            name: frozenset(self._KINDS.get(kind, "text") for kind in stat["kinds"])
            for name, stat in self._stats.items()
        }

    @property
    def dtypes(self) -> dict[str, str]:
        """Whole-file dtype names, for drift checks."""
        out = {}
        for name in self._order:
            if name in self._casts:
                out[name] = str(pd.Series([], dtype=self._casts[name]).dtype)
            elif self.is_json:
                out[name] = "object"
            else:
                out[name] = next(iter(self._dtypes[name]))
        if self.is_json and self.columns is not None:
            out = {k: out[k] for k in self.columns if k in out}
        return out

    def check_columns_json(self) -> None:
        if self.is_json:
            self._check_columns(list(self._order))

    def empty(self) -> pd.DataFrame:
        """A zero-row frame with the whole-file columns and types."""
        if not self.is_json:
            return self._convert(next(iter(self._raw_frames())).head(0))
        names = list(self.dtypes)
        frame = pd.DataFrame({n: pd.Series([], dtype=object) for n in names})
        return self._convert(frame)

    def _slice(self, frames: Iterator[pd.DataFrame], *, drain: bool = False) -> Iterator[pd.DataFrame]:
        """Apply skiprows / nrows / column selection across chunk boundaries.

        ``drain`` keeps consuming ``frames`` after ``nrows`` is reached, without
        yielding, so a scan still observes every row of the file.
        """
        skip_n = self.skiprows if isinstance(self.skiprows, int) else 0
        skip_set = (
            {int(r) - 1 for r in self.skiprows} if isinstance(self.skiprows, (list, tuple)) else set()
        )
        pos = kept = 0
        first = True
        for frame in frames:
            if self.nrows is not None and kept >= self.nrows and not first:
                continue  # draining: observed by the caller, not selected
            n = len(frame)
            if skip_n or skip_set:
                index = np.arange(pos, pos + n)
                keep = index >= skip_n
                if skip_set:
                    keep &= ~np.isin(index, list(skip_set))
                frame = frame[keep]
            pos += n
            if self.nrows is not None:
                frame = frame.iloc[: max(self.nrows - kept, 0)]
            kept += len(frame)
            if self.is_json and self.columns is not None and self._scanned:
                frame = frame[self.columns]
            if len(frame) or first:
                first = False
                yield frame.reset_index(drop=True)
            if self.nrows is not None and kept >= self.nrows and not drain:
                return


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------
class ChunkWriter:
    """Append chunks to a staging file; :meth:`close` finishes the file."""

    def __init__(self, path: Path, final: Path) -> None:
        self.path = path
        self.final = final
        self.rows = 0
        self.chunks = 0

    def write(self, frame: pd.DataFrame) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self.close()


class _TextWriter(ChunkWriter):
    def __init__(self, path: Path, final: Path, suffix: str, compression: str | None) -> None:
        super().__init__(path, final)
        self.suffix = suffix
        self._raw: IO[bytes] = open_binary_write(path, compression, member=member_name(final))
        self._text = io.TextIOWrapper(self._raw, encoding="utf-8", newline="")
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._text.close()


def _naive_temporal(frame: pd.DataFrame) -> list[int]:
    """Positions of naive datetime64 and timedelta64 columns."""
    return [
        i for i, dtype in enumerate(frame.dtypes)
        if pd.api.types.is_datetime64_dtype(dtype) or pd.api.types.is_timedelta64_dtype(dtype)
    ]


_UNIT_TICKS = {"s": 1, "ms": 10**3, "us": 10**6, "ns": 10**9}


def _format_codes(series: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Per value, the features that decide how pandas writes the whole column as text.

    pandas writes a datetime column as bare dates only if no value has a time, and
    with fractional seconds if any value has them; a timedelta column likewise. One
    exemplar value per feature combination reproduces those whole-column choices.
    """
    unit = np.datetime_data(series.dtype)[0]
    per_second = _UNIT_TICKS.get(unit, 10**9)
    ticks = series.to_numpy().view("i8")
    present = series.notna().to_numpy()
    codes = np.zeros(len(ticks), dtype=np.int64)
    divisors = [86_400 * per_second, 60 * per_second, per_second]
    divisors += [per_second // d for d in (10**3, 10**6) if per_second // d > 1]
    for bit, divisor in enumerate(divisors):
        codes |= (ticks % divisor != 0).astype(np.int64) << bit
    codes |= (ticks < 0).astype(np.int64) << len(divisors)
    return codes, present


def _format_like_whole(series: pd.Series, exemplars: pd.Series) -> pd.Series:
    """``series`` as text, formatted as pandas formats it beside ``exemplars``."""
    combined = pd.concat([exemplars, series], ignore_index=True)
    # A second column keeps an empty (NaT) cell from being quoted as "".
    text = pd.DataFrame({"v": combined, "z": 0}).to_csv(index=False, header=False, lineterminator="\n")
    lines = text.split("\n")[len(exemplars) : len(exemplars) + len(series)]
    values = pd.Series([line[:-2] for line in lines], index=series.index, dtype=object)
    return values.where(series.notna().to_numpy(), None)


class CsvChunkWriter(_TextWriter):
    """CSV/TSV output.

    pandas chooses how to write a naive datetime or timedelta column from all of its
    values (bare dates, or times with fractional seconds). A chunk does not see the
    others, so such output is staged chunk by chunk (pickled beside the output) while
    the features that decide the format are collected, then written in :meth:`close`.
    """

    def __init__(self, path: Path, final: Path, suffix: str, compression: str | None) -> None:
        super().__init__(path, final, suffix, compression)
        self._temporal: list[int] = []
        self._staged: list[Path] | None = None
        self._exemplars: dict[int, dict[int, Any]] = {}
        self._dtypes: dict[int, Any] = {}

    def write(self, frame: pd.DataFrame) -> None:
        if self.chunks == 0:
            self._temporal = _naive_temporal(frame)
            if self._temporal:
                self._staged = []
        if self._staged is None:
            self._emit(frame, header=self.chunks == 0, exemplars=None)
        else:
            for i in self._temporal:
                series = frame.iloc[:, i]
                self._dtypes.setdefault(i, series.dtype)
                codes, present = _format_codes(series)
                seen = self._exemplars.setdefault(i, {})
                values = series.to_numpy()[present]
                uniques, firsts = np.unique(codes[present], return_index=True)
                for code, first in zip(uniques, firsts, strict=True):
                    seen.setdefault(int(code), values[first])
            fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".cf-seg-", suffix=".pkl")
            os.close(fd)
            self._staged.append(Path(name))
            frame.to_pickle(name)
        self.chunks += 1
        self.rows += len(frame)

    def _emit(self, frame: pd.DataFrame, *, header: bool, exemplars: dict[int, pd.Series] | None) -> None:
        out = sanitize_dataframe_for_csv(frame)
        for i, examples in (exemplars or {}).items():
            out.isetitem(i, _format_like_whole(frame.iloc[:, i], examples))
        out.to_csv(
            self._text, header=header, index=False, lineterminator="\n",
            sep="\t" if self.suffix == ".tsv" else ",",
        )

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self._staged is not None:
                exemplars = {
                    i: pd.Series(list(found.values()), dtype=self._dtypes[i])
                    for i, found in self._exemplars.items()
                }
                for n, seg in enumerate(self._staged):
                    self._emit(pd.read_pickle(seg), header=n == 0, exemplars=exemplars)
        finally:
            self._drop_staged()
            super().close()

    def abort(self) -> None:
        self._drop_staged()
        with contextlib.suppress(Exception):
            super().close()

    def _drop_staged(self) -> None:
        for seg in self._staged or []:
            with contextlib.suppress(OSError):
                seg.unlink()
        if self._staged is not None:
            self._staged = []


class JsonLinesChunkWriter(_TextWriter):
    def __init__(self, path: Path, final: Path, suffix: str, compression: str | None) -> None:
        super().__init__(path, final, suffix, compression)
        self._empty: pd.DataFrame | None = None

    @staticmethod
    def _lines(frame: pd.DataFrame) -> str:
        from .dataio import json_lines

        return json_lines(frame)

    def write(self, frame: pd.DataFrame) -> None:
        if len(frame) and len(frame.columns):
            self._text.write(self._lines(frame))
        elif self._empty is None:
            # No rows, or rows with no columns (a file of '{}' lines): pandas writes
            # these once for the whole frame, not once per chunk; see close().
            self._empty = frame.iloc[:0]
        self.chunks += 1
        self.rows += len(frame)

    def close(self) -> None:
        if not self._closed and self._empty is not None and (
            self.rows == 0 or not len(self._empty.columns)
        ):
            # What writing the whole result at once gives.
            whole = self._empty if self.rows == 0 else pd.DataFrame(index=range(self.rows))
            self._text.write(self._lines(whole))
        super().close()


class ArrowChunkWriter(ChunkWriter):
    """Parquet or Feather output, one row group / record batch per chunk."""

    def __init__(self, path: Path, final: Path, suffix: str) -> None:
        super().__init__(path, final)
        self.pa = _needs_pyarrow(f"Writing {suffix}")
        self.suffix = suffix
        self._segments: list[tuple[Path, Any]] = []
        self._writer: Any = None
        self._sink: Any = None
        self._schema: Any = None
        self._done = False
        #: The type pandas gave a column in a chunk where it held only nulls.
        self._null_types: dict[str, Any] = {}

    def _segment(self, schema: Any) -> None:
        self._end_segment()
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".cf-seg-", suffix=".arrow")
        os.close(fd)
        seg = Path(name)
        self._sink = self.pa.OSFile(str(seg), "wb")
        # Compressed staging keeps temporary disk use near the size of the output.
        options = self.pa.ipc.IpcWriteOptions(compression=_ipc_compression(self.pa))
        self._writer = self.pa.ipc.new_file(self._sink, schema, options=options)
        self._schema = schema
        self._segments.append((seg, schema))

    def _end_segment(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._sink.close()
            self._writer = self._sink = None

    def write(self, frame: pd.DataFrame) -> None:
        try:
            table = self.pa.Table.from_pandas(frame, preserve_index=False)
        except (self.pa.ArrowInvalid, self.pa.ArrowTypeError) as exc:
            raise OutputError(
                f"Could not convert cleaned rows to {self.suffix}: {exc}. A column mixes "
                "value types Arrow cannot store together; write CSV or JSON Lines instead."
            ) from exc
        table = self._nulls_untyped(table)
        if self._schema is None or not table.schema.equals(self._schema, check_metadata=False):
            self._segment(table.schema)
        self._writer.write_table(table)
        self.chunks += 1
        self.rows += len(frame)

    def _nulls_untyped(self, table: Any) -> Any:
        """Type an all-null chunk column as ``null`` so the schemas can unify.

        pandas gives an empty text column float64 (or str), so the same column could
        be ``double`` in one chunk and ``string`` in the next. The type is remembered
        and restored if the column holds no value anywhere in the file.
        """
        pa = self.pa
        for i, field in enumerate(table.schema):
            column = table.column(i)
            if pa.types.is_dictionary(field.type):
                continue  # a categorical keeps its type: IPC files allow one dictionary
            if column.null_count == len(column) and not pa.types.is_null(field.type):
                self._null_types.setdefault(field.name, field.type)
                table = table.set_column(i, pa.field(field.name, pa.null()), pa.nulls(len(column)))
        return table

    def _unified(self) -> Any:
        schemas = [schema for _, schema in self._segments]
        try:
            try:
                unified = self.pa.unify_schemas(schemas, promote_options="permissive")
            except TypeError:  # pyarrow < 14
                unified = self.pa.unify_schemas(schemas)
            for i, field in enumerate(unified):
                if self.pa.types.is_null(field.type) and field.name in self._null_types:
                    unified = unified.set(i, field.with_type(self._null_types[field.name]))
                elif _struct_inference_sorts(self.pa) and len(
                    {str(s.field(field.name).type) for s in schemas if field.name in s.names}
                ) > 1:
                    # Chunks inferred different structs; joining them appends the
                    # fields later chunks add. A whole-file write infers one struct
                    # from every value, which this pyarrow does in name order.
                    unified = unified.set(i, field.with_type(_by_name(self.pa, field.type)))
            return _whole_pandas_metadata(unified, schemas)
        except (self.pa.ArrowInvalid, self.pa.ArrowTypeError) as exc:
            raise OutputError(
                f"Cannot write {self.final.name}: a column's type differs between chunks "
                f"({exc}). Write CSV or JSON Lines, or replay it whole with apply_recipe()."
            ) from exc

    def close(self) -> None:
        if self._done:
            return
        self._done = True
        try:
            self._end_segment()
            if not self._segments:
                return
            schema = self._unified()
            try:
                self._rewrite(schema)
            except self.pa.ArrowException as exc:
                raise OutputError(f"Could not write {self.final.name}: {exc}.") from exc
        finally:
            self._cleanup()

    #: Rows per Parquet row group / Feather record batch in the final file, however
    #: small the chunks were: tiny groups bloat the footer and slow every reader.
    GROUP_ROWS = 128 * 1024

    def _rewrite(self, schema: Any) -> None:
        sink: Any = None
        if self.suffix == ".parquet":
            import pyarrow.parquet as pq

            out: Any = pq.ParquetWriter(str(self.path), schema)
        else:
            options = self.pa.ipc.IpcWriteOptions(compression=_ipc_compression(self.pa))
            sink = self.pa.OSFile(str(self.path), "wb")
            try:
                out = self.pa.ipc.new_file(sink, schema, options=options)
            except BaseException:
                sink.close()
                raise
        if self.suffix != ".parquet" and not len(schema) and self.rows:
            # Rows without columns: only pandas' stored index keeps their count, as
            # a whole-file write keeps it.
            pd.DataFrame(index=range(self.rows)).to_feather(self.path)
            return
        pending: list[Any] = []
        held = 0
        parquet = self.suffix == ".parquet"
        # Row groups (Parquet) and record batches (Feather) cut where a whole-file
        # write cuts them, so the bytes match whatever the chunk size was.
        unit = PARQUET_GROUP_ROWS if parquet else FEATHER_BATCH_ROWS

        def flush(final: bool) -> None:
            nonlocal pending, held
            if not pending:
                return
            table = self.pa.concat_tables(pending).combine_chunks()
            n = held if final else held // unit * unit
            if parquet:
                out.write_table(table.slice(0, n), row_group_size=unit)
            else:
                write_ipc_batches(out, table.slice(0, n))
            rest = table.slice(n)
            pending, held = ([rest] if rest.num_rows else []), held - n

        try:
            wrote = False
            for seg, _ in self._segments:
                # Read into memory, not mapped: pending rows outlive the segment file.
                with self.pa.OSFile(str(seg), "rb") as source:
                    reader = self.pa.ipc.open_file(source)
                    for i in range(reader.num_record_batches):
                        table = self.pa.Table.from_batches([reader.get_batch(i)]).cast(schema)
                        pending.append(table)
                        held += table.num_rows
                        wrote = True
                        if held >= self.GROUP_ROWS:
                            flush(final=False)
            flush(final=True)
            if not wrote:
                out.write_table(schema.empty_table())
        finally:
            out.close()
            if sink is not None:
                sink.close()

    def abort(self) -> None:
        self._done = True
        with contextlib.suppress(Exception):
            self._end_segment()
        self._cleanup()

    def _cleanup(self) -> None:
        for seg, _ in self._segments:
            with contextlib.suppress(OSError):
                seg.unlink()
        self._segments = []


def _whole_pandas_metadata(unified: Any, schemas: list[Any]) -> Any:
    """The pandas metadata a whole-file write records, from the segments' own.

    Joined schemas keep the first segment's metadata. A column with no value in that
    segment was typed by pandas from nothing there (``"empty"``, or ``float64``
    under pandas 3), so each column takes its entry from the first segment whose
    Arrow type for it is the final one.
    """
    raw = (unified.metadata or {}).get(b"pandas")
    if not raw:
        return unified
    doc = json.loads(raw)
    docs = [
        (s, json.loads(s.metadata[b"pandas"]))
        for s in schemas
        if s.metadata and b"pandas" in s.metadata
    ]
    changed = False
    for i, entry in enumerate(doc.get("columns", [])):
        name = entry.get("field_name")
        if name not in unified.names:
            continue
        final = unified.field(name).type
        for schema, other in docs:
            if name in schema.names and schema.field(name).type.equals(final):
                match = next((c for c in other.get("columns", []) if c.get("field_name") == name), None)
                if match is not None and match != entry:
                    doc["columns"][i] = match
                    changed = True
                break
    if not changed:
        return unified
    return unified.with_metadata({**unified.metadata, b"pandas": json.dumps(doc).encode("utf8")})


def _struct_inference_sorts(pa: Any) -> bool:
    """Whether this pyarrow orders the fields of a struct inferred from dicts by name.

    Some releases sort them; others keep the order the keys are first seen in, which
    joining the chunks' schemas reproduces already.
    """
    return bool(pa.array([{"b": 1, "a": 2}]).type.field(0).name == "a")


def _by_name(pa: Any, kind: Any) -> Any:
    """``kind`` with the fields of every struct inside it in name order."""
    if pa.types.is_struct(kind):
        fields = sorted((kind.field(i) for i in range(kind.num_fields)), key=lambda f: f.name)
        return pa.struct([f.with_type(_by_name(pa, f.type)) for f in fields])
    if pa.types.is_list(kind):
        return pa.list_(kind.value_field.with_type(_by_name(pa, kind.value_type)))
    if pa.types.is_large_list(kind):
        return pa.large_list(kind.value_field.with_type(_by_name(pa, kind.value_type)))
    return kind


#: Parquet row-group size for whole-file and streamed writes alike.
PARQUET_GROUP_ROWS = 128 * 1024
#: Record-batch size of a Feather write (pyarrow's ``write_feather`` default).
FEATHER_BATCH_ROWS = 64 * 1024


def write_ipc_batches(writer: Any, table: Any) -> None:
    """Write ``table`` as Feather record batches of ``FEATHER_BATCH_ROWS`` rows.

    Each batch is copied into buffers of its own first. Arrow writes a slice that
    starts a buffer with the rest of that buffer's bytes, so without the copy the
    file's bytes would depend on how the rows happened to be laid out in memory.
    Whole-file and streamed writes both come through here and match byte for byte.
    """
    import pyarrow as pa

    if table.num_rows == 0:
        writer.write_table(table)
        return
    for start in range(0, table.num_rows, FEATHER_BATCH_ROWS):
        part = table.slice(start, FEATHER_BATCH_ROWS)
        columns = [_canonical(pa.concat_arrays(column.chunks)) for column in part.columns]
        writer.write_batch(pa.RecordBatch.from_arrays(columns, schema=part.schema))


def _canonical(array: Any) -> Any:
    """One byte layout for equal values, whatever path built the array.

    A struct's fields are null wherever the struct is (as Parquet stores them);
    otherwise pandas reads a whole-file write's ``{"a": 2}`` back as ``2`` and a
    streamed one's as ``2.0``. An extension type (a pandas Period or Interval) is
    made canonical through its storage.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    kind = array.type
    if isinstance(kind, pa.ExtensionType):
        return pa.ExtensionArray.from_storage(kind, _canonical(array.storage))
    if pa.types.is_struct(kind):
        fields = [kind.field(i) for i in range(kind.num_fields)]
        children = array.flatten() if array.null_count else [array.field(i) for i in range(len(fields))]
        mask = pc.is_null(array) if array.null_count else None
        return pa.StructArray.from_arrays(
            [_canonical(child) for child in children], fields=fields, mask=mask
        )
    return _zero_under_nulls(array)


#: Integer types to view a fixed-width column's values as, by bit width.
_STORAGE_BITS = {8: "int8", 16: "int16", 32: "int32", 64: "int64"}


def _zero_under_nulls(array: Any) -> Any:
    """Store zero (or false) beneath each null of a number, time or boolean column.

    The bytes under a null mean nothing, but they differ by origin (NaN from pandas,
    zero from a cast), and they are written to the file. The values are rewritten
    through an integer view of the same width (dates and times have no cast from a
    plain integer), and the validity bitmap is rebuilt, so a sliced array keeps its
    nulls where they are.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    kind = array.type
    if not array.null_count:
        return array
    if array.null_count == len(array):
        return pa.nulls(len(array), kind)
    if pa.types.is_boolean(kind):
        filled = pc.fill_null(array, False)
    elif (
        (pa.types.is_integer(kind) or pa.types.is_floating(kind) or pa.types.is_temporal(kind))
        and not pa.types.is_interval(kind)
        and kind.bit_width in _STORAGE_BITS
    ):
        storage = getattr(pa, _STORAGE_BITS[kind.bit_width])()
        filled = pc.fill_null(array.view(storage), 0)
    else:
        return array
    valid = pc.is_valid(array)  # a fresh bitmap, from offset 0
    if filled.offset or valid.offset:
        filled, valid = pa.concat_arrays([filled]), pa.concat_arrays([valid])
    return pa.Array.from_buffers(
        kind, len(array), [valid.buffers()[1], filled.buffers()[1]], null_count=array.null_count
    )


def write_feather_file(table: Any, path: Path) -> None:
    """A Feather (Arrow IPC file) with ``DataFrame.to_feather``'s default compression."""
    import pyarrow as pa

    options = pa.ipc.IpcWriteOptions(compression=_ipc_compression(pa))
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, table.schema, options=options) as out:
        write_ipc_batches(out, table)


def _ipc_compression(pa: Any) -> str | None:
    """What ``DataFrame.to_feather`` uses by default: LZ4 when pyarrow has it."""
    return "lz4" if pa.Codec.is_available("lz4_frame") else None


def open_chunk_writer(staging: Path, final: Path) -> ChunkWriter:
    suffix, compression = split_suffix(final, probe=False)
    if suffix in CSV_SUFFIXES:
        return CsvChunkWriter(staging, final, suffix, compression)
    if suffix in JSON_LINES_SUFFIXES:
        return JsonLinesChunkWriter(staging, final, suffix, compression)
    if suffix == ".parquet" or suffix in ARROW_SUFFIXES:
        return ArrowChunkWriter(staging, final, suffix)
    raise CleanFrameError(f"Streaming cannot write {final.name}.")


def check_stream_output(target: Path) -> None:
    suffix, compression = split_suffix(target, probe=False)
    if suffix not in STREAM_OUTPUT_SUFFIXES:
        hint = (
            " A .json array needs the whole result at once: write .jsonl instead."
            if suffix == ".json" else
            " Excel cannot be written in chunks: write .csv, .parquet or .jsonl instead."
            if suffix in (".xlsx", ".xlsm", ".xls") else ""
        )
        raise CleanFrameError(
            f"Streaming writes CSV/TSV, JSON Lines, Parquet or Feather, not "
            f"{suffix or 'this format'!r}: {target}.{hint}"
        )
    if compression is not None and suffix not in (*CSV_SUFFIXES, *JSON_LINES_SUFFIXES):
        raise CleanFrameError(
            f"Cannot write {target.name}: {suffix} cannot be wrapped in {compression} "
            f"compression (it compresses internally). Drop the {target.suffix} suffix."
        )
