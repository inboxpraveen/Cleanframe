"""Reading and writing dataframes by file extension.

A thin, predictable wrapper so the CLI and API accept a path anywhere a dataframe
is expected. CSV/TSV/Excel/Parquet/JSON are dispatched by suffix. Reading uses
pandas' default NA handling (blank/``NA``/``null`` → NaN); CleanFrame's detectors
then catch the *disguised* nulls pandas leaves behind (``unknown``, ``-``, ``?``).

Cross-platform defaults:

* Paths go through :class:`pathlib.Path` (Windows / POSIX alike).
* CSV/TSV reads use ``utf-8-sig`` so Excel/Notepad BOMs on Windows don't break.
* CSV/TSV writes use UTF-8 + ``\\n`` line endings (not OS-dependent ``\\r\\n``).
* Parent directories are created automatically on write.
* Formula-like cells are sanitised on CSV/TSV export by default.
"""

from __future__ import annotations

import contextlib
import csv as _csv
import importlib.util
import io
import json
import math
import os
import re as _re
import warnings
import zipfile
from collections.abc import Iterator
from itertools import chain
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ._formats import (
    ARROW_SUFFIXES,
    COLUMNAR_SUFFIXES,
    CSV_SUFFIXES,
    EXCEL_SUFFIXES,
    JSON_SUFFIXES,
    READ_FORMATS_TEXT,
    TYPED_SUFFIXES,
    check_compression,
    is_empty,
    member_name,
    open_binary,
    open_binary_write,
    open_text,
    pandas_source,
    split_suffix,
)
from ._util import (
    check_output_target,
    is_string_like,
    looks_like_code_values,
    sanitize_dataframe_for_csv,
    sanitize_dataframe_for_spreadsheet,
    temporary_sibling,
)
from .errors import CleanFrameError, CleanFrameWarning, OutputError

#: Encoding for CSV/TSV. ``utf-8-sig`` accepts a BOM and writes plain UTF-8 when
#: pandas strips the sig on read; we still pass ``encoding="utf-8"`` on write.
_CSV_READ_ENCODING = "utf-8-sig"
_CSV_WRITE_ENCODING = "utf-8"


_EXCEL_SUFFIXES = EXCEL_SUFFIXES
_CSV_SUFFIXES = CSV_SUFFIXES
_JSON_SUFFIXES = JSON_SUFFIXES
_TYPED_SUFFIXES = TYPED_SUFFIXES


def _detail(exc: BaseException) -> str:
    return str(exc).strip().rstrip(".")


def _text_kwargs() -> dict[str, Any]:
    """Read every field verbatim: no numeric coercion, no invented nulls.

    Only an empty field becomes NaN, so leading zeros, ``NA``/``None`` tokens and
    ``1e5`` survive read-time inference and stay visible in the diff.
    """
    return {"dtype": str, "keep_default_na": False, "na_values": [""]}


_INFINITY_RE = _re.compile(r"[+-]?inf(?:inity)?", _re.IGNORECASE)
_WHOLE_NUMBER_RE = _re.compile(r"[+-]?[0-9]+")
#: Past this a float64 cannot hold every whole number.
_EXACT_INT = 2**53
#: Whether ``read_csv`` reads floats exactly on its own.
_EXACT_FLOATS = tuple(int(part) for part in pd.__version__.split(".")[:2]) >= (3, 1)


def parser_options(kwargs: dict) -> dict[str, Any]:
    """``read_csv`` options that make a value's reading depend on the value alone.

    pandas types a large file in blocks by default, so one column can come back part
    numbers and part text, cut where the blocks happened to end. Before pandas 3.1 its
    default float parser is also off in the last digit for about one value in seven
    (3.1 made the exact parser the default and deprecated the option). Only the
    C parser takes these options (pandas raises if it then falls back to the Python
    one), so they are left out where the separator needs the Python parser.
    """
    sep = kwargs.get("sep", ",")
    if kwargs.get("engine", "c") != "c" or not isinstance(sep, str):
        return {}
    if len(sep) != 1 or not sep.isascii():
        return {}
    options: dict[str, Any] = {"low_memory": False}
    if not _EXACT_FLOATS and kwargs.get("float_precision") is None:
        options["float_precision"] = "round_trip"
    return options


def float_needs_literals(low: float, high: float, blanks: bool) -> bool:
    """Whether a float64 column's fields must be read again as text, from its range."""
    if low == -math.inf or high == math.inf:
        return True
    return bool(blanks and (high >= _EXACT_INT or low <= -_EXACT_INT))


class FloatLiterals:
    """The type a column read as float64 should have, from its fields as text.

    ``Int64`` when every value is a whole number in the 64-bit range and one is too
    large for a float to hold: only the blanks made the column float, and an ID such as
    9007199254740993 would come back as its neighbour. ``object`` when a value is a
    number too large for a float (the code ``12E456``): it is text, not infinity.
    """

    def __init__(self) -> None:
        self._whole = True
        self._large = False
        self._overflow = False

    def add(self, text: pd.Series) -> None:
        for value in text.dropna().unique():
            token = value.strip()
            if _WHOLE_NUMBER_RE.fullmatch(token):
                number = int(token)
                self._whole = self._whole and -(2**63) <= number < 2**63
                self._large = self._large or abs(number) >= _EXACT_INT
            else:
                self._whole = False
            try:
                infinite = math.isinf(float(token))
            except ValueError:
                continue
            if infinite and not _INFINITY_RE.fullmatch(token):
                self._overflow = True

    @property
    def dtype(self) -> str:
        if self._overflow:
            return "object"
        return "Int64" if self._whole and self._large else "float64"


def text_to_int64(series: pd.Series) -> pd.Series:
    """Whole numbers read as text, as ``Int64``, without passing through float."""
    values = [None if v is None or v != v else int(v) for v in series]
    return pd.Series(pd.array(values, dtype="Int64"), index=series.index, name=series.name)


def _read_csv(path: Path, kwargs: dict) -> pd.DataFrame:
    """``pandas.read_csv``, keeping numbers a float64 cannot hold (see FloatLiterals)."""
    options = {**kwargs, **parser_options(kwargs)}
    with pandas_source(path) as src:
        df = pd.read_csv(src, **options)
    if any(kwargs.get(k) is not None for k in ("dtype", "converters", "decimal", "thousands")):
        return df  # the caller said how to read numbers
    if not isinstance(df, pd.DataFrame):  # chunksize= / iterator= passed through
        return df
    at = [
        i for i, dtype in enumerate(df.dtypes)
        if dtype == "float64" and len(df)
        and float_needs_literals(df.iloc[:, i].min(), df.iloc[:, i].max(), df.iloc[:, i].hasnans)
    ]
    if not at:
        return df
    options["dtype"] = str
    if "names" not in kwargs and "header" not in kwargs:
        options["usecols"] = [df.columns[i] for i in at]  # headers are unique by now
    with pandas_source(path) as src:
        raw = pd.read_csv(src, **options)
    for i in at:
        text = raw[df.columns[i]]
        literals = FloatLiterals()
        literals.add(text)
        if literals.dtype == "Int64":
            df.isetitem(i, text_to_int64(text))
        elif literals.dtype == "object":
            df.isetitem(i, text)
    return df


def _pandas_skiprows(skiprows: int | list[int] | None, blank_lines: int):
    """Translate public ``skiprows`` into pandas line indices.

    Public semantics are data rows, never file lines: ``skiprows=2`` drops the first
    two records and keeps the header (a bare pandas ``skiprows=2`` would eat it), and
    a list holds 1-based data-row numbers. ``blank_lines`` are the empty lines the
    format corrector found above the header.
    """
    lines = list(range(blank_lines))
    if skiprows is None:
        return lines or None
    if isinstance(skiprows, bool):
        raise CleanFrameError("skiprows must be a row count or a list of row numbers.")
    if isinstance(skiprows, int):
        if skiprows < 0:
            raise CleanFrameError(f"skiprows must be 0 or more, got {skiprows}.")
        lines += [blank_lines + i for i in range(1, skiprows + 1)]
    elif isinstance(skiprows, (list, tuple)):
        bad = [r for r in skiprows if isinstance(r, bool) or not isinstance(r, int) or r < 1]
        if bad:
            raise CleanFrameError(
                f"skiprows entries must be data-row numbers of 1 or more, got {bad}."
            )
        lines += [blank_lines + int(r) for r in skiprows]
    else:
        raise CleanFrameError(
            f"skiprows must be a row count or a list of row numbers, got "
            f"{type(skiprows).__name__}."
        )
    return lines or None


def _header_hint(path: Path, encoding: str, sep: str | None, blank_lines: int) -> str:
    """`` Try header_row=N`` when title rows plausibly sit above the header, else ``""``."""
    from .readfix import suggest_header_row

    try:
        with open_text(path, encoding) as fh:
            lines = [fh.readline().rstrip("\r\n") for _ in range(60)]
    except (OSError, UnicodeDecodeError, LookupError):
        return ""
    at = suggest_header_row(lines, sep or ",")
    if at is None or at <= blank_lines:
        return ""
    return (
        f" The real header may be on line {at + 1}: pass header_row={at} "
        f"(CLI --header-row {at}) to skip the {at} line(s) above it."
    )


_DELIMITER_NAMES = {";": "semicolon", "\t": "tab", "|": "pipe", ",": "comma"}


def _delimiter_hint(path: Path, encoding: str, sep: str | None, blank_lines: int) -> str:
    """A hint when the file is consistently split by a delimiter other than ``sep``."""
    try:
        with open_text(path, encoding) as fh:
            for _ in range(blank_lines):
                fh.readline()
            lines = [ln for ln in (fh.readline() for _ in range(6)) if ln.strip()]
    except (OSError, UnicodeDecodeError, LookupError):
        return ""
    current = sep or ","
    for delim in (";", "\t", "|", ","):
        if delim == current:
            continue
        counts = [ln.count(delim) for ln in lines]
        if counts and counts[0] >= 1 and len(set(counts)) == 1:
            return (
                f" The file looks {_DELIMITER_NAMES[delim]}-delimited: pass sep={delim!r} "
                f"(CLI --sep) - clean() and report() detect the delimiter for you."
            )
    return ""


def _blank_csv_line(line: str, delimiter: str) -> bool:
    # A tab by itself is two empty fields in TSV. Quoted whitespace is data.
    return delimiter not in line and not line.strip(" \r\n\t")


def _check_csv_header(path: Path, encoding: str, sep: str | None, blank_lines: int) -> int:
    """Refuse duplicate or blank CSV headers instead of letting pandas rename them.

    pandas turns a repeated ``name`` into ``name.1`` and a blank one into
    ``Unnamed: 3``, so the recipe would key lineage off a label the file never had.
    A title row above the real header is the usual cause, so the error suggests
    ``header_row=`` when it can find the header.
    """
    delimiter = "," if sep is None else sep
    if not isinstance(delimiter, str) or len(delimiter) != 1 or delimiter in "\r\n\x00":
        raise CleanFrameError(f"sep must be a single delimiter character, got {sep!r}.")
    try:
        with open_text(path, encoding) as fh:
            for _ in range(blank_lines):
                fh.readline()
            line = fh.readline()
            # pandas skips blank records before the header even without
            # format detection, including when replaying a hand-written recipe.
            while line and _blank_csv_line(line, delimiter):
                blank_lines += 1
                line = fh.readline()
            if not line:
                return blank_lines
            # A quoted header may span several physical lines.
            fields = next(_csv.reader(chain((line,), fh), delimiter=delimiter))
    except _csv.Error as exc:
        raise CleanFrameError(f"Could not read the header of {path.name}: {exc}.") from exc
    except (OSError, UnicodeDecodeError, LookupError):
        return blank_lines
    from .readfix import _SEP_DIRECTIVE_RE

    directive = _SEP_DIRECTIVE_RE.fullmatch(line.rstrip("\r\n"))
    if directive:
        found = directive.group(1)
        raise CleanFrameError(
            f"{path.name} starts with Excel's 'sep={found}' line, which names the delimiter. "
            f"Pass header_row={blank_lines + 1} and sep={found!r} (CLI --header-row "
            f"{blank_lines + 1} --sep '{found}'); clean() and report() handle it for you."
        )
    if len(fields) == 1 and fields[0].strip():
        hint = _header_hint(path, encoding, sep, blank_lines)
        if hint:
            # "The header is on line 2" would be the wrong advice for a file that is simply
            # split by another delimiter: say that first.
            delimiter = _delimiter_hint(path, encoding, sep, blank_lines)
            if delimiter:
                raise CleanFrameError(
                    f"{path.name} reads as a single column with sep={sep or ','!r}." + delimiter
                )
            raise CleanFrameError(
                f"The first row of {path.name} has a single field, but the rows below are "
                f"wider - it looks like a title, not a header.{hint}"
            )
        return blank_lines
    names = [f.strip() for f in fields]
    if any(not n for n in names):
        raise CleanFrameError(
            f"{path.name} has an empty column name in its header row "
            f"(position {names.index('') + 1} of {len(names)}). Name every column."
            + _header_hint(path, encoding, sep, blank_lines)
        )
    seen: dict[str, int] = {}
    for n in names:
        seen[n] = seen.get(n, 0) + 1
    dups = sorted(n for n, c in seen.items() if c > 1)
    if dups:
        raise CleanFrameError(
            f"{path.name} has duplicate column name(s) {dups} in its header row. "
            "CleanFrame needs unique names - rename them in the file."
            + _header_hint(path, encoding, sep, blank_lines)
        )
    return blank_lines


#: Text-file scans run over at most this many records (bounded, O(1) memory).
_SCAN_ROWS = 100_000
_NUL_CHUNK = 1 << 20
_FOOTER_RE = _re.compile(r"(?:grand\s+total|sub[\s-]?total|total)s?\s*:?", _re.IGNORECASE)
#: Workbooks above this size skip the (advisory) formula/merged-cell scan. The scan
#: streams the sheet XML, so it costs a fraction of pandas' own read of the file.
_STRUCTURE_SCAN_BYTES = 200 * 1024 * 1024


def _refuse_nul_bytes(path: Path, encoding: str) -> None:
    """pandas' C parser silently truncates a field at a NUL byte (``a<NUL>b`` -> ``a``).

    ``clean`` has always refused such a file; ``read_frame`` now does too, instead of
    handing back quietly shortened values. UTF-16/32 text legitimately contains NULs.
    """
    if not isinstance(encoding, str) or not encoding:
        raise CleanFrameError(f"Expected an encoding name, got {encoding!r}.")
    if encoding.lower().replace("_", "-").startswith(("utf-16", "utf-32", "utf16", "utf32")):
        # Check decoded characters, since most ASCII bytes have zero padding.
        try:
            with open_text(path, encoding, newline=None) as text:
                while block := text.read(_NUL_CHUNK):
                    if "\x00" in block:
                        raise CleanFrameError(f"{path.name} contains an embedded NUL character.")
        except (OSError, UnicodeError, LookupError):
            pass  # pandas reports an invalid encoding or truncated input.
        return
    try:
        with open_binary(path) as fh:
            while True:
                chunk = fh.read(_NUL_CHUNK)
                if not chunk:
                    return
                if b"\x00" in chunk:
                    break
    except OSError:
        return
    raise CleanFrameError(
        f"{path.name} contains NUL bytes, which the CSV parser would silently use to "
        "truncate values. It is either binary or UTF-16/32 text: pass an explicit "
        "encoding= (e.g. 'utf-16') if it is text, or clean the NULs out of the file."
    )


def _width_rows(lines: Iterator[str], delimiter: str) -> Iterator[list[str]]:
    """Yield one marker per field, preserving empty fields and blank records.

    Only width and presence matter. Skip quoted payloads, including embedded
    newlines and escaped quotes, without changing csv.field_size_limit() for
    other threads or buffering a whole multiline field.
    """
    for line in lines:
        if '"' not in line:
            row = line.rstrip("\r\n").split(delimiter)
            # Only a record of one field can be a blank line.
            yield [] if len(row) == 1 and _blank_csv_line(line, delimiter) else row
            continue
        if _blank_csv_line(line, delimiter):
            yield []
            continue
        line = line.rstrip("\r\n")
        row = []
        start = 0
        while True:
            pos = start
            if line.startswith('"', pos):
                pos += 1
                while True:
                    quote = line.find('"', pos)
                    if quote < 0:
                        following = next(lines, None)
                        if following is None:
                            raise _csv.Error("unterminated quoted field")
                        line = following.rstrip("\r\n")
                        start, pos = -1, 0  # the embedded newline is a value
                    elif line.startswith('""', quote):
                        pos = quote + 2
                    else:
                        pos = quote + 1
                        break
            end = line.find(delimiter, pos)
            stop = len(line) if end < 0 else end
            empty = start == stop or (start >= 0 and stop == start + 2 and line.startswith('""', start))
            row.append("" if empty else "x")
            if end < 0:
                break
            start = end + 1
        yield row


def _check_row_widths(path: Path, kwargs: dict, *, chunked: bool = False) -> bool:
    """Check for surplus nonempty fields before pandas can discard them.

    A chunked parser can silently trim any record. A whole-frame parser can
    do so when the first record is wide, or when reading selected columns.
    Exports padded with trailing empty fields are accepted: returns whether one was seen.
    """
    padded = False
    delimiter = kwargs.get("sep") or ","
    skip = kwargs.get("skiprows") or []
    skipped = set(range(skip) if isinstance(skip, int) else skip)
    limit = kwargs.get("nrows")
    try:
        with open_text(path, kwargs.get("encoding", _CSV_READ_ENCODING)) as handle:
            quoted: list[str] = []

            def lines() -> Iterator[str]:
                while (line := quoted.pop() if quoted else next(handle, None)) is not None:
                    yield line

            records = _width_rows(lines(), delimiter)
            sep = _re.escape(delimiter)
            # A leading literal lets the search jump from quote to quote.
            closed = _re.compile(rf'"(?<![^{sep}]")[^"]*"(?={sep}|[\r\n]*$)') if len(delimiter) == 1 else None
            width = None
            count = 0
            number = -1
            for line in handle:
                number += 1
                # Fields that open and close on this line. A quote left over (escaped,
                # stray or still open) needs the full reading below.
                plain = closed.sub("x", line) if closed and width is not None and '"' in line else line
                if width is not None and '"' not in plain and 0 < plain.count(delimiter) < width:
                    # The usual record: not blank and not too wide. Counting its
                    # delimiters is enough, and several times faster than splitting.
                    if number not in skipped:
                        count += 1
                        if count == limit or (count == 1 and not chunked and "usecols" not in kwargs):
                            break
                    continue
                quoted.append(line)
                row = next(records)
                if number in skipped or not row:
                    continue
                if width is None:
                    width = len(row)
                    if limit == 0:
                        break
                    continue
                count += 1
                if len(row) > width and any(row[width:]):
                    raise CleanFrameError(
                        f"{path.name}: data row {count} has {len(row)} fields but the header "
                        f"has {width}. Fix the extra field(s) to avoid losing values."
                    )
                padded = padded or len(row) > width
                # Without projection the whole-file parser rejects later
                # overflow itself, unless a wide first row set its width.
                if count == 1 and not chunked and "usecols" not in kwargs and len(row) <= width:
                    break
                if count == limit:
                    break
    except _csv.Error as exc:
        raise CleanFrameError(f"Could not verify field counts in {path.name}: {exc}.") from exc
    except (OSError, UnicodeError, LookupError):
        pass  # pandas reports the input failure with encoding and location.
    return padded


def _padded_width(path: Path, kwargs: dict) -> int | None:
    """The header's field count if every field past it is empty, else ``None``."""
    if "usecols" in kwargs:
        return None
    try:
        _check_row_widths(path, kwargs, chunked=True)
    except CleanFrameError:
        return None
    return header_width(path, kwargs)


def header_width(path: Path, kwargs: dict) -> int:
    options = {k: v for k, v in kwargs.items() if k in ("encoding", "sep", "skiprows", "index_col")}
    with pandas_source(path) as src:
        return len(pd.read_csv(src, nrows=0, **options, **parser_options(options)).columns)


def _csv_skiprows(path: Path, kwargs: dict, skiprows, offset: int) -> list[int] | None:
    """Map public, one-based data row numbers to pandas CSV record indices."""
    requested = _pandas_skiprows(skiprows, offset)
    if not requested or len(requested) == offset:
        return requested
    targets = {i - offset for i in requested[offset:]}
    last = max(targets)
    indices = list(range(offset))
    data_row = 0
    try:
        with open_text(path, kwargs["encoding"]) as handle:
            records = _width_rows(handle, kwargs.get("sep") or ",")
            for number, row in enumerate(records):
                if number <= offset or not row:
                    continue
                data_row += 1
                if data_row in targets:
                    indices.append(number)
                if data_row >= last:
                    break
    except (OSError, UnicodeError, LookupError, _csv.Error) as exc:
        raise CleanFrameError(f"Could not select rows in {path.name}: {exc}.") from exc
    return indices or None


def _warn_csv_shape(path: Path, encoding: str, sep: str | None, blank_lines: int) -> None:
    """Warn - never fix - about short (NaN-padded) rows and a trailing totals row."""
    header_len = 0
    header_no = 0
    short: list[int] = []
    n_short = 0
    last: list[str] | None = None
    reached_eof = True
    try:
        with open_text(path, encoding) as fh:
            reader = _csv.reader(fh, delimiter=sep or ",")
            seen_header = False
            skipped = 0
            for rec_no, row in enumerate(reader, start=1):
                if not seen_header:
                    if skipped < blank_lines:  # physical lines above the header
                        skipped += 1
                        continue
                    header_len, seen_header, header_no = len(row), True, rec_no
                    continue
                if rec_no - header_no > _SCAN_ROWS:
                    reached_eof = False
                    break
                if not row:
                    continue
                last = row
                if len(row) < header_len:
                    n_short += 1
                    if len(short) < 3:
                        short.append(rec_no)
    except (OSError, UnicodeDecodeError, LookupError, _csv.Error):
        return
    if n_short:
        rows = ", ".join(str(n) for n in short) + (", ..." if n_short > len(short) else "")
        warnings.warn(
            f"CleanFrame: {n_short} row(s) in {path.name} have fewer fields than the "
            f"{header_len}-column header (record {rows}); the missing cells were read as "
            "empty. Check for truncated or unquoted rows.",
            CleanFrameWarning,
            stacklevel=4,
        )
    if reached_eof and last and _FOOTER_RE.fullmatch(last[0].strip()):
        warnings.warn(
            f"CleanFrame: the last row of {path.name} starts with {last[0].strip()!r} - it "
            "looks like a footer/total row, which would be cleaned as data. Drop it with "
            "nrows= or remove it from the file if it is not a real record.",
            CleanFrameWarning,
            stacklevel=4,
        )


def _sheet_parts(archive: Any) -> dict[str, str]:
    """Sheet name -> worksheet XML part inside an .xlsx/.xlsm archive."""
    import posixpath
    import xml.etree.ElementTree as ET

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    targets = {}
    for rel in ET.fromstring(archive.read("xl/_rels/workbook.xml.rels")):
        target = rel.get("Target", "")
        part = target.lstrip("/") if target.startswith("/") else posixpath.normpath("xl/" + target)
        targets[rel.get("Id")] = part
    parts = {}
    for el in ET.fromstring(archive.read("xl/workbook.xml")).iter():
        if local(el.tag) == "sheet":
            rid = next((v for k, v in el.attrib.items() if local(k) == "id"), None)
            if rid in targets:
                parts[el.get("name", "")] = targets[rid]
    return parts


_FORMULA_TAG_RE = _re.compile(rb"<(?:\w+:)?f[\s>/]")
_MERGE_TAG_RE = _re.compile(rb"<(?:\w+:)?mergeCell[\s/>]")
_TAG_OVERLAP = 32


def _count_tags(archive: Any, part: str) -> tuple[bool, int]:
    """``(any formula tag, merged ranges)`` from the raw XML bytes - no parsing."""
    has_formula = False
    merged = 0
    carry = b""
    with archive.open(part) as fh:
        while True:
            chunk = fh.read(1 << 20)
            buf = carry + chunk
            # Count only matches that start before the overlap, which the next chunk
            # re-reads; at the end of the part, count everything.
            limit = len(buf) if not chunk else max(0, len(buf) - _TAG_OVERLAP)
            merged += sum(1 for m in _MERGE_TAG_RE.finditer(buf) if m.start() < limit)
            has_formula = has_formula or bool(_FORMULA_TAG_RE.search(buf))
            if not chunk:
                return has_formula, merged
            carry = buf[limit:]


def _scan_sheet_xml(archive: Any, part: str) -> tuple[int, int]:
    """``(uncached formula cells, merged ranges)`` of one worksheet, streamed.

    A formula cell is uncached when its ``<v>`` is missing or empty (openpyxl and
    other writers leave it so); a cached empty-string result (``t="str"``) is not.
    A sheet without formulas - most data exports - only gets a byte scan; otherwise
    parsed rows are dropped as the parse goes, so memory stays flat on any sheet size.
    """
    import xml.etree.ElementTree as ET

    has_formula, merged = _count_tags(archive, part)
    if not has_formula:
        return 0, merged
    uncached = 0
    rows = None  # <sheetData>, the parent every parsed row hangs off
    with archive.open(part) as fh:
        for event, el in ET.iterparse(fh, events=("start", "end")):
            tag = el.tag.rsplit("}", 1)[-1]
            if event == "start":
                if tag == "sheetData":
                    rows = el
                continue
            if tag == "c":
                formula = value = None
                for child in el:
                    name = child.tag.rsplit("}", 1)[-1]
                    if name == "f":
                        formula = child
                    elif name == "v":
                        value = child
                if formula is not None and el.get("t") != "str" and not (
                    value is not None and value.text
                ):
                    uncached += 1
            elif tag == "row" and rows is not None:
                rows.clear()
    return uncached, merged


def _warn_excel_structure(path: Path, sheet_names: list[str]) -> None:
    """Warn about cells pandas cannot see: uncached formulas and merged ranges.

    pandas reads cached formula results, so a formula that was never calculated (a
    file written by a script, never opened in Excel) reads as empty; a merged range
    keeps its value only in the top-left cell. Both look like ordinary missing data.
    The sheet XML is streamed straight from the archive: loading the workbook in
    openpyxl took 44 s and 1.6 GB for a 9 MB file. Advisory only: any failure here
    is swallowed.
    """
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return
    notes: list[str] = []
    try:
        if path.stat().st_size > _STRUCTURE_SCAN_BYTES:
            return
        with zipfile.ZipFile(path) as archive:
            parts = _sheet_parts(archive)
            for name in sheet_names:
                if name not in parts:
                    continue
                uncached, merged = _scan_sheet_xml(archive, parts[name])
                if uncached:
                    notes.append(
                        f"sheet {name!r}: {uncached} formula cell(s) have no cached value "
                        "(the workbook was never calculated) and read as empty"
                    )
                if merged:
                    notes.append(
                        f"sheet {name!r}: {merged} merged range(s) - only the top-left cell "
                        "of each keeps its value, the rest read as empty"
                    )
    except Exception:  # noqa: BLE001 - advisory
        return
    if notes:
        warnings.warn(
            f"CleanFrame: {path.name} has cells pandas cannot read as data - "
            + "; ".join(notes)
            + ".",
            CleanFrameWarning,
            stacklevel=4,
        )


def _warn_excel_title_rows(path: Path, sheet, df: pd.DataFrame) -> None:
    """Warn when an Excel sheet's 'header' is a title row (mostly ``Unnamed:`` columns)."""
    cols = [str(c) for c in df.columns]
    if len(cols) < 2 or sum(c.startswith("Unnamed:") for c in cols) * 2 < len(cols):
        return
    try:
        from .readfix import header_spans_rows, suggest_header_row_from_rows

        raw = pd.read_excel(path, sheet_name=sheet, header=None, nrows=40)
        rows = raw.astype(object).where(raw.notna(), None).values.tolist()
        at = suggest_header_row_from_rows(rows)
        spans = bool(at) and header_spans_rows(rows, int(at or 0))
    except Exception:  # noqa: BLE001 - advisory
        return
    if at:
        merged = (
            f" The header seems to span rows {at} and {at + 1} (merged cells): row {at + 1} "
            "becomes the column names, so rename the columns whose name was in the row above."
            if spans
            else ""
        )
        warnings.warn(
            f"CleanFrame: most column names in {path.name} are blank ('Unnamed: N') - a "
            f"title row is probably above the real header, on sheet row {at + 1}. Try "
            f"header_row={at} (CLI --header-row {at}).{merged}",
            CleanFrameWarning,
            stacklevel=4,
        )


def _warn_repeated_header(path: Path, df: pd.DataFrame) -> None:
    """Warn - never fix - about rows that repeat the header (exports joined together).

    Such a row would be cleaned as data: ``City`` becomes a city, ``Amount`` blocks the
    amount column from parsing. The check stops at the first column with no match, so
    a normal file costs one comparison of its first text column.
    """
    if len(df.columns) < 2 or df.empty:
        return
    mask = None
    for col in df.columns:
        series = df[col]
        if not is_string_like(series):
            return  # a typed column cannot hold its own name
        name = str(col).strip()
        hit = series.map(lambda v, n=name: isinstance(v, str) and v.strip() == n).to_numpy(bool)
        mask = hit if mask is None else (mask & hit)
        if not mask.any():
            return
    assert mask is not None
    rows = [int(i) + 1 for i in mask.nonzero()[0]]  # 1-based data rows, as skiprows takes them
    shown = ", ".join(map(str, rows[:5])) + (", ..." if len(rows) > 5 else "")
    # The CLI reads a bare number as "the first N rows"; a comma makes it a row list.
    cli = ",".join(map(str, rows[:20])) + ("," if len(rows) == 1 else "")
    warnings.warn(
        f"CleanFrame: {len(rows)} row(s) of {path.name} repeat the header (data row "
        f"{shown}) - the file looks like several exports joined together, and these rows "
        f"would be cleaned as data. Skip them with skiprows={rows[:20]} (CLI --skiprows "
        f"{cli}) or remove them from the file.",
        CleanFrameWarning,
        stacklevel=4,
    )


def _refuse_empty_slice(path: Path, df: pd.DataFrame, nrows, skiprows) -> None:
    """``skiprows`` past the end of the data used to succeed with an empty frame."""
    if len(df) or nrows == 0 or skiprows is None or isinstance(skiprows, bool):
        return
    skipped = skiprows if isinstance(skiprows, int) else len(skiprows)
    if skipped > 0:
        raise CleanFrameError(
            f"skiprows={skiprows!r} leaves no data rows in {path.name} - it skips past the "
            "end of the data. Lower it, or check that the right file is being read."
        )


_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _workbook_problem(path: Path) -> str | None:
    """What a file that does not open as a workbook really is, from its first bytes."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError:
        return None
    text = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if text.startswith((b"<", b"\xff\xfe<", b"\xfe\xff\x00<")):
        return (
            "it is an HTML or XML table saved with a spreadsheet name (a common web or "
            "ERP export). Open it in Excel and save it as .xlsx or CSV"
        )
    if head.startswith(_OLE_MAGIC) and path.suffix.lower() in (".xlsx", ".xlsm"):
        return (
            "it is a password-protected workbook, or a legacy .xls renamed to "
            f"{path.suffix.lower()}. Remove the password (or save it as .xlsx) in Excel"
        )
    if head.startswith(b"PK"):
        return (
            "it is a zip archive without the parts Excel writes: corrupt, or another "
            "format renamed. Re-export it from the program that made it"
        )
    return None


def excel_sheet_names(path: str | Path) -> list[str]:
    """Return a workbook's sheet names in file order (raises CleanFrameError on error)."""
    path = Path(path)
    try:
        with pd.ExcelFile(path) as workbook:
            return list(workbook.sheet_names)
    except ImportError as exc:  # pragma: no cover - optional engine missing
        problem = _workbook_problem(path)
        if problem:
            raise CleanFrameError(f"Could not open workbook {path.name}: {problem}.") from exc
        raise CleanFrameError(
            f"Reading {path.suffix.lower() or 'Excel'} requires an extra engine "
            f"({_detail(exc)}). .xlsx needs openpyxl (`pip install cleanframe-engine[excel]`); "
            "legacy .xls needs xlrd (`pip install xlrd`)."
        ) from exc
    except CleanFrameError:
        raise
    except Exception as exc:  # noqa: BLE001
        problem = _workbook_problem(path)
        raise CleanFrameError(
            f"Could not open workbook {path.name}: "
            + (f"{problem}." if problem else f"{_detail(exc)}.")
        ) from exc


def _apply_row_slice(df: pd.DataFrame, nrows: int | None, skiprows) -> pd.DataFrame:
    """Row selection for formats with no header line (parquet/json).

    Uses the same public semantics as the CSV path: an int drops that many leading
    data rows, a list names 1-based data rows.
    """
    if skiprows is not None:
        if isinstance(skiprows, int) and not isinstance(skiprows, bool):
            if skiprows < 0:
                raise CleanFrameError(f"skiprows must be 0 or more, got {skiprows}.")
            df = df.iloc[skiprows:]
        elif isinstance(skiprows, (list, tuple)):
            drop = {int(r) - 1 for r in skiprows}
            df = df.iloc[[i for i in range(len(df)) if i not in drop]]
        else:
            raise CleanFrameError(
                "skiprows must be a row count or a list of row numbers, got "
                f"{type(skiprows).__name__}."
            )
    if nrows is not None:
        if not isinstance(nrows, int) or isinstance(nrows, bool) or nrows < 0:
            raise CleanFrameError(f"nrows must be 0 or more, got {nrows!r}.")
        df = df.head(nrows)
    return df


_LEADING_ZERO_RE = _re.compile(r"^[+-]?0\d")
_SCI_RE = _re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")
_BOOL_TEXT = frozenset({"true", "false", "yes", "no"})
#: Spellings that mean "missing" in most datasets. Reading them as NaN is what the
#: file asked for, so it is not worth a warning — unless the column holds short
#: codes, where ``NA`` is Namibia. ``None``/``nil`` stay reportable everywhere.
_PLAIN_NULL_TEXT = frozenset(
    {"n/a", "na", "null", "nan", "-nan", "<na>", "#n/a", "#na", "#n/a n/a"}
)


def compare_for_losses(df: pd.DataFrame, raw: pd.DataFrame) -> dict[str, str]:
    """Columns where the coerced frame differs from the verbatim one, and how."""
    losses: dict[str, str] = {}
    rows = min(len(raw), len(df))
    for col in df.columns:
        if col not in raw.columns:
            continue
        coerced = df[col].to_numpy()
        literal = raw[col].to_numpy()
        code_column = looks_like_code_values(literal[:rows])
        for i in range(rows):
            text = literal[i]
            if not isinstance(text, str) or not text.strip():
                continue
            token = text.strip()
            value = coerced[i]
            try:
                missing = bool(pd.isna(value))
            except (TypeError, ValueError):  # pragma: no cover - exotic cell
                continue
            if missing:
                if token.casefold() in _PLAIN_NULL_TEXT and not code_column:
                    continue
                losses[str(col)] = f"{token!r} was read as a missing value"
            elif isinstance(value, bool) and token.casefold() in _BOOL_TEXT:
                losses[str(col)] = f"{token!r} was read as the boolean {value}"
            elif not isinstance(value, str) and _LEADING_ZERO_RE.match(token):
                losses[str(col)] = f"{token!r} lost its leading zero(s) and became {value}"
            elif not isinstance(value, str) and _SCI_RE.match(token):
                losses[str(col)] = f"{token!r} was rewritten as {value}"
            else:
                continue
            break
    return losses


def inference_losses(path: str | Path, df: pd.DataFrame, *, limit: int = 200, **read_kwargs):
    """Columns whose values pandas changed while reading ``path``, and how.

    Read-time coercion happens before CleanFrame sees the data, so no diff can show
    it: a leading-zero ZIP, a ``None`` token or a country code of ``NA`` is already
    gone. A bounded verbatim re-read makes the loss visible.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # the caller's own read already warned
            raw = read_frame(path, nrows=limit, text=True, **read_kwargs)
    except CleanFrameError:
        return {}
    return compare_for_losses(df, raw)


def _read_json_table(path: Path, options: dict, *, limit: int | None = None) -> pd.DataFrame:
    """Keep JSON string, numeric, boolean and null tokens distinct at ingestion.

    ``limit`` stops a JSON Lines read after that many records (sampled planning).
    """
    options = dict(options)
    encoding = options.pop("encoding", "utf-8-sig")
    suffix = split_suffix(path)[0]
    lines = options.pop("lines", True if suffix != ".json" else None)
    if options:
        # Honour explicitly requested pandas orientations, dtypes or parser options.
        options.setdefault("convert_dates", False)
        if options.get("orient") != "table":
            options.setdefault("dtype", False)
        try:
            with pandas_source(path) as src:
                return pd.read_json(src, encoding=encoding, lines=bool(lines), **options)
        except ValueError as exc:
            if lines is not None or "trailing data" not in str(exc).lower():
                raise
            with pandas_source(path) as src:
                return pd.read_json(src, encoding=encoding, lines=True, **options)

    handle = open_text(path, encoding, newline=None)
    with contextlib.ExitStack() as stack:
        stack.callback(lambda: handle.close())
        if not lines:
            try:
                payload = json.load(handle)
            except json.JSONDecodeError as exc:
                if lines is False or exc.msg != "Extra data":
                    raise
                lines = True
                # Re-open rather than seek: a decompressing stream (.zst) cannot rewind.
                handle.close()
                handle = open_text(path, encoding, newline=None)
        if lines:
            payload = []
            for number, line in enumerate(handle, start=1):
                if limit is not None and len(payload) >= limit:
                    break
                if not line.strip():
                    continue
                try:
                    payload.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise CleanFrameError(
                        f"{path.name}: line {number:,} is not valid JSON ({exc.msg} at "
                        f"column {exc.colno}). Fix or remove that line; JSON Lines files "
                        "hold one complete object per line."
                    ) from exc
    if isinstance(payload, dict) and payload and all(
        not isinstance(v, (dict, list)) for v in payload.values()
    ):
        payload = [payload]
    # Building directly with inferred dtypes can round a 64-bit integer to float
    # before we see it when another row is null. Infer only homogeneous columns.
    frame = pd.DataFrame(payload, dtype=object)
    for name in frame.columns:
        col = frame[name]
        kind = pd.api.types.infer_dtype(col, skipna=True)
        if kind == "integer" and col.hasnans:
            values = col.dropna()
            if -(2**63) <= values.min() and values.max() < 2**63:
                frame[name] = col.astype("Int64")
            elif values.min() >= 0 and values.max() < 2**64:
                frame[name] = col.astype("UInt64")
        elif kind in ("integer", "floating", "boolean"):
            frame[name] = col.infer_objects()
    return frame


_UNNAMED_INDEX = _re.compile(r"__index_level_\d+__")
_FIELDS_RE = _re.compile(r"Expected (\d+) fields in line (\d+), saw (\d+)")


def _parser_message(path: Path, exc: BaseException) -> str:
    """A plain-language parse error, naming the line when pandas reports one."""
    found = _FIELDS_RE.search(str(exc))
    if found:
        want, line, saw = (int(g) for g in found.groups())
        return (
            f"{path.name}: line {line:,} has {saw} fields but the header has {want}. "
            "A value probably contains an unquoted delimiter: quote that value, remove "
            "the extra field, or pass the right sep= (CLI --sep)."
        )
    return (
        f"Could not parse {path.name}: {type(exc).__name__}: {_detail(exc)}. "
        "Check the delimiter/quoting, that the file matches its extension, and "
        "that it is not truncated."
    )


def _rows_needed(nrows: int | None, skiprows) -> int | None:
    """Leading rows that cover ``skiprows`` + ``nrows``, or ``None`` for all of them."""
    if nrows is None or isinstance(nrows, bool) or not isinstance(nrows, int) or nrows < 0:
        return None
    if skiprows is None:
        return nrows
    if isinstance(skiprows, int) and not isinstance(skiprows, bool):
        return nrows + max(skiprows, 0)
    if isinstance(skiprows, (list, tuple)):
        return nrows + len(skiprows)
    return None


def _read_columnar_head(
    path: Path, suffix: str, wanted: list[str] | None, rows: int | None
) -> pd.DataFrame:
    """The first ``rows`` rows of a Parquet or Arrow file, reading no further.

    ``rows=None`` reads an Arrow file to the end (how a stream-format file is read
    whole: pandas reads only the IPC file format).
    """
    import pyarrow as pa

    from ._stream_io import (
        arrow_to_pandas,
        exact_ints,
        ipc_batches,
        range_indexes,
        with_range_indexes,
    )

    batches: list[Any] = []
    have = 0
    if suffix == ".parquet":
        import pyarrow.parquet as pq

        with pq.ParquetFile(path) as parquet:
            schema = parquet.schema_arrow
            for batch in parquet.iter_batches(
                batch_size=max(1, min(rows or 65_536, 65_536)), columns=wanted,
                use_pandas_metadata=True,
            ):
                batches.append(batch)
                have += batch.num_rows
                if have >= rows:
                    break
            ranges = range_indexes(schema)
            if batches:
                schema = batches[0].schema
            table = pa.Table.from_batches(batches, schema=schema) if batches else None
    else:
        with ipc_batches(path) as ipc:
            if ipc is None:  # Feather v1 has no record batches to read a few of
                return _read_columnar(path, suffix, wanted, {})
            schema, ipc_iter = ipc
            ranges = range_indexes(schema)
            for batch in ipc_iter:
                batches.append(batch.select(wanted) if wanted else batch)
                have += batch.num_rows
                if have is not None and rows is not None and have >= rows:
                    break
            if batches:
                table = pa.Table.from_batches(batches)
            elif rows is None:  # a stream with no batches: read whole as an empty table
                table = schema.empty_table()
                table = table.select(wanted) if wanted else table
            else:
                table = None
    if table is None:
        return _read_columnar(path, suffix, wanted, {})
    table = table if rows is None else table.slice(0, rows)
    df = with_range_indexes(exact_ints(arrow_to_pandas(table), table), ranges, 0)
    return df[wanted] if wanted else df


def _check_columnar_columns(path: Path, suffix: str, wanted: list[str] | None) -> None:
    if not wanted:
        return
    available = columnar_column_names(path, suffix)
    missing = [c for c in wanted if c not in available]
    if missing:
        raise CleanFrameError(
            f"Requested column(s) not found in {path.name}: {missing}. "
            f"Available: {available}."
        )


def _read_columnar(path: Path, suffix: str, columns, kwargs: dict) -> pd.DataFrame:
    """Parquet or Arrow IPC (Feather), with a clear error for a missing column."""
    wanted = list(columns) if columns else None
    _check_columnar_columns(path, suffix, wanted)
    from ._stream_io import index_as_columns

    if suffix == ".parquet":
        df = pd.read_parquet(path, columns=wanted, **kwargs)
        if not kwargs:
            df = _exact_columnar(df, path, suffix)
    elif _ipc_stream_format(path):
        if kwargs:
            raise CleanFrameError(
                f"{path.name} is in the Arrow IPC stream format, which takes no reader "
                f"options; got {sorted(kwargs)}."
            )
        return _read_columnar_head(path, suffix, wanted, None)
    else:
        df = pd.read_feather(path, columns=wanted, **kwargs)
        if not kwargs:
            df = _exact_columnar(df, path, suffix)
    df = index_as_columns(df)
    # Requested order, whatever order the engine returns the columns in.
    return df[wanted] if wanted else df


def _exact_columnar(df: pd.DataFrame, path: Path, suffix: str) -> pd.DataFrame:
    """Read integer columns again that pandas turned to float only because of nulls.

    Only those holding a value a float64 rounds; every other column keeps its type.
    """
    names = [
        str(name) for name, dtype in zip(df.columns, df.dtypes, strict=True)
        if dtype == "float64" and len(df)
        and float_needs_literals(df[name].min(), df[name].max(), df[name].hasnans)
    ] if df.columns.is_unique else []
    if not names:
        return df
    from ._stream_io import exact_ints

    if suffix == ".parquet":
        import pyarrow.parquet as pq

        table = pq.read_table(path, columns=names)
    else:
        import pyarrow.feather as feather

        table = feather.read_table(str(path), columns=names)
    return exact_ints(df, table)


def _ipc_stream_format(path: Path) -> bool:
    """An Arrow file in the IPC stream format (neither ``ARROW1`` nor Feather v1)."""
    with open(path, "rb") as fh:
        magic = fh.read(6)
    return magic != b"ARROW1" and magic[:4] != b"FEA1"


def columnar_column_names(path: Path, suffix: str) -> list[str]:
    """Column names of a Parquet or Arrow file, read from its schema alone."""

    if suffix == ".parquet":
        import pyarrow.parquet as pq

        schema = pq.read_schema(path)
    else:
        from ._stream_io import ipc_batches

        with ipc_batches(path) as ipc:
            schema = ipc[0] if ipc is not None else None
        if schema is None:  # Feather v1
            import pyarrow.feather as feather

            schema = feather.read_table(str(path)).schema
    # A stored named index is read as columns (see index_as_columns); an unnamed one
    # (``__index_level_0__``) is row numbers and is dropped.
    return [name for name in schema.names if not _UNNAMED_INDEX.fullmatch(name)]


def read_frame(
    path: str | Path,
    *,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
    blank_lines: int = 0,
    text: bool = False,
    **kwargs,
) -> pd.DataFrame:
    """Read a single dataframe, dispatching on file extension.

    Parameters
    ----------
    sheet:
        Excel only — a sheet name or 0-based index. If a workbook has more than one
        sheet and none is chosen, a :class:`~cleanframe.errors.CleanFrameError` is
        raised (never silently pick the first). Use :func:`cleanframe.clean_workbook`
        to clean every sheet.
    columns / nrows / skiprows:
        Select a subset of columns (``usecols``) and/or a row range. ``columns`` is a
        *filter*, not a reorder — output keeps file order. ``skiprows`` counts *data
        rows*, never file lines: an int drops that many leading records and keeps the
        header; a list names 1-based data rows. Under ``skiprows``/``nrows`` the diff's
        ``row_id`` is relative to the loaded slice, not the physical file line.
    header_row:
        0-based physical line (CSV) or row (Excel) holding the column names, for a
        file with title rows above the header. Everything above it is skipped.
    text:
        Read every field as a string (CSV/Excel). Pandas otherwise infers types while
        reading, which drops leading zeros, turns ``NA``/``None`` text into NaN and
        rewrites ``1e5`` — losses no diff can show because they happen before CleanFrame
        sees the data.

    Any failure pandas/pyarrow would surface as a raw traceback is re-raised as a
    :class:`~cleanframe.errors.CleanFrameError` with an actionable hint.
    """
    df = _read_frame(
        path, sheet=sheet, columns=columns, nrows=nrows, skiprows=skiprows,
        header_row=header_row, blank_lines=blank_lines, text=text, **kwargs,
    )
    _refuse_empty_slice(Path(path), df, nrows, skiprows)
    return df


def _read_frame(
    path: str | Path,
    *,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
    blank_lines: int = 0,
    text: bool = False,
    **kwargs,
) -> pd.DataFrame:
    path = Path(path)
    # Planning on a sample: typed formats stop reading after the rows asked for.
    # Replay never sets it, so an nrows recorded in a recipe still types columns
    # from the whole file, as streaming does.
    head_only = bool(kwargs.pop("_head_only", False))
    # A second read of the same file for its types only: the advice below was
    # already given when the file was first read.
    advice = bool(kwargs.pop("_advice", True))
    if not path.exists():
        raise CleanFrameError(f"Input file not found: {path}")
    if not path.is_file():
        raise CleanFrameError(f"Input path is not a file (is it a directory?): {path}")
    if columns is not None:
        duplicated = sorted({str(c) for c in columns if list(columns).count(c) > 1})
        if duplicated:
            raise CleanFrameError(f"columns= names {duplicated} more than once. Name each column once.")
    suffix, compression = split_suffix(path)
    check_compression(path, suffix, compression)
    if is_empty(path):
        raise CleanFrameError(f"Input file is empty (no columns to parse): {path}")
    is_excel = suffix in _EXCEL_SUFFIXES
    if header_row is not None:
        if isinstance(header_row, bool) or not isinstance(header_row, int) or header_row < 0:
            raise CleanFrameError(f"header_row must be 0 or more, got {header_row!r}.")
        if suffix in _TYPED_SUFFIXES:
            raise CleanFrameError(
                f"header_row= applies to CSV and Excel files only, not {suffix}: "
                f"{suffix} files store column names separately from the rows."
            )
        blank_lines = header_row  # rows above the header are skipped, like blank lines
    if sheet is not None and not is_excel:
        raise CleanFrameError(f"sheet= is only valid for Excel files, not {suffix or 'this file'}.")
    if not is_excel and suffix not in _CSV_SUFFIXES and suffix not in _TYPED_SUFFIXES:
        raise CleanFrameError(
            f"Unsupported input format {suffix!r} for {path.name}. CleanFrame reads "
            f"{READ_FORMATS_TEXT}. Convert the file, or rename it to the extension "
            "matching its contents."
        )
    try:
        if is_excel:
            if sheet is not None:
                names = excel_sheet_names(path)
                if isinstance(sheet, str) and sheet not in names:
                    hint = (
                        " A bare number is read as a sheet *name*; use the CLI form "
                        f"--sheet '#{sheet}' (or sheet={sheet} in Python) for a positional index."
                        if sheet.isdigit()
                        else ""
                    )
                    raise CleanFrameError(
                        f"Sheet {sheet!r} not found in {path.name}. "
                        f"Available sheets: {names}.{hint}"
                    )
                if isinstance(sheet, int) and not -len(names) <= sheet < len(names):
                    raise CleanFrameError(
                        f"Sheet index {sheet} is out of range for {path.name}, which has "
                        f"{len(names)} sheet(s): {names}."
                    )
            if sheet is None:
                names = excel_sheet_names(path)
                if len(names) > 1:
                    raise CleanFrameError(
                        f"{path.name} has {len(names)} sheets ({names}). Pass sheet='NAME' "
                        "(or a 0-based index) to pick one, or use cleanframe.clean_workbook() "
                        "/ the `cleanframe clean` CLI, which cleans every sheet."
                    )
                sheet = 0
            xl_kwargs = dict(kwargs)
            xl_kwargs.pop("encoding", None)
            xl_kwargs.pop("sep", None)
            if text:
                for key, value in _text_kwargs().items():
                    xl_kwargs.setdefault(key, value)
            xl_skiprows = _pandas_skiprows(skiprows, blank_lines)
            if columns is not None:
                head_skip = _pandas_skiprows(None, blank_lines)
                head_kw = {"skiprows": head_skip} if head_skip is not None else {}
                available = list(
                    pd.read_excel(path, sheet_name=sheet, nrows=0, **head_kw).columns
                )
                missing = [c for c in columns if c not in available]
                if missing:
                    raise CleanFrameError(
                        f"Requested column(s) not found in {path.name}: {missing}. "
                        f"Available: {available}."
                    )
                xl_kwargs["usecols"] = list(columns)
            if nrows is not None:
                xl_kwargs["nrows"] = nrows
            if xl_skiprows is not None:
                xl_kwargs["skiprows"] = xl_skiprows
            df = pd.read_excel(path, sheet_name=sheet, **xl_kwargs)
            if isinstance(df, dict):
                raise CleanFrameError("sheet must select a single sheet (a name or index).")
            # A sample read (head_only) plans for the whole sheet, so it gets the
            # whole-sheet advice too; these checks are bounded.
            whole = (nrows is None or head_only) and advice
            if header_row is None and whole:
                _warn_excel_title_rows(path, sheet, df)
            if skiprows is None and advice:
                _warn_repeated_header(path, df)
            if whole:
                names = excel_sheet_names(path)
                _warn_excel_structure(path, [names[sheet] if isinstance(sheet, int) else sheet])
            return df
        if suffix in COLUMNAR_SUFFIXES:
            needed = _rows_needed(nrows, skiprows) if head_only else None
            if needed is not None and not kwargs:
                _check_columnar_columns(path, suffix, list(columns) if columns else None)
                df = _read_columnar_head(path, suffix, list(columns) if columns else None, needed)
            else:
                df = _read_columnar(path, suffix, columns, kwargs)
            return _apply_row_slice(df, nrows, skiprows)
        if suffix in _JSON_SUFFIXES:
            needed = _rows_needed(nrows, skiprows) if head_only else None
            df = _read_json_table(path, kwargs, limit=needed)
            if needed is not None and columns is not None and any(c not in df.columns for c in columns):
                # A requested key may first appear past the sample: look at the whole file.
                df = _read_json_table(path, kwargs)
            if columns is not None:
                missing = [c for c in columns if c not in df.columns]
                if missing:
                    raise CleanFrameError(
                        f"Requested column(s) not found in {path.name}: {missing}. "
                        f"Available: {list(df.columns)}."
                    )
                df = df[list(columns)]
            return _apply_row_slice(df, nrows, skiprows)
        # CSV family (.csv/.txt/.tsv/.dat and extension-less files).
        kwargs.setdefault("encoding", _CSV_READ_ENCODING)
        if suffix == ".tsv":
            kwargs.setdefault("sep", "\t")
        if text:
            for key, value in _text_kwargs().items():
                kwargs.setdefault(key, value)
        _refuse_nul_bytes(path, kwargs["encoding"])
        blank_lines = _check_csv_header(path, kwargs["encoding"], kwargs.get("sep"), blank_lines)
        # index_col=False: a row with one field too many (a stray trailing delimiter)
        # otherwise becomes the index and shifts every column one place left.
        kwargs.setdefault("index_col", False)
        csv_skiprows = _csv_skiprows(path, kwargs, skiprows, blank_lines)
        if csv_skiprows is not None:
            kwargs["skiprows"] = csv_skiprows
        if columns is not None:
            header_kwargs = {
                k: v for k, v in kwargs.items() if k in ("encoding", "sep", "skiprows", "index_col")
            }
            with pandas_source(path) as src:
                available = list(
                    pd.read_csv(src, nrows=0, **header_kwargs, **parser_options(header_kwargs)).columns
                )
            missing = [c for c in columns if c not in available]
            if missing:
                raise CleanFrameError(
                    f"Requested column(s) not found in {path.name}: {missing}. "
                    f"Available: {available}."
                )
            kwargs["usecols"] = list(columns)
        if nrows is not None:
            if not isinstance(nrows, int) or isinstance(nrows, bool) or nrows < 0:
                raise CleanFrameError(f"nrows must be 0 or more, got {nrows!r}.")
            kwargs["nrows"] = nrows
        _check_row_widths(path, kwargs)
        try:
            # Only empty trailing fields can remain after the width check.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore", message="Length of header or names", category=pd.errors.ParserWarning
                )
                try:
                    df = _read_csv(path, kwargs)
                except pd.errors.ParserError:
                    # A record is wider than the header. Trailing delimiters are only
                    # padding, wherever in the file they start.
                    width = _padded_width(path, kwargs)
                    if width is None:
                        raise
                    df = _read_csv(path, {**kwargs, "usecols": range(width)})
        except pd.errors.ParserError as exc:
            hint = _header_hint(path, kwargs["encoding"], kwargs.get("sep"), blank_lines)
            if not hint:
                raise CleanFrameError(_parser_message(path, exc)) from exc
            raise CleanFrameError(
                f"Could not parse {path.name}: {type(exc).__name__}: {_detail(exc)}.{hint}"
            ) from exc
        if (nrows is None or head_only) and advice:
            _warn_csv_shape(path, kwargs["encoding"], kwargs.get("sep"), blank_lines)
        if skiprows is None and advice:
            _warn_repeated_header(path, df)
        return df
    except ImportError as exc:  # pragma: no cover - optional engine missing
        hint = "Try `pip install cleanframe-engine[excel]` for Excel support."
        if suffix in COLUMNAR_SUFFIXES:
            hint = (
                "Try `pip install cleanframe-engine[parquet]` (pyarrow) for Parquet, "
                "Feather and Arrow support."
            )
        elif suffix == ".xls":
            hint = "Legacy .xls needs xlrd: `pip install xlrd` (.xlsx needs only openpyxl)."
        if suffix in COLUMNAR_SUFFIXES:  # pandas' own message is a paragraph
            raise CleanFrameError(
                f"Reading {suffix} needs pyarrow, which is not installed. "
                'Run `pip install "cleanframe-engine[parquet]"`.'
            ) from exc
        raise CleanFrameError(
            f"Reading {suffix} requires an extra engine ({_detail(exc)}). {hint}"
        ) from exc
    except CleanFrameError:
        raise
    except UnicodeDecodeError as exc:
        raise CleanFrameError(
            f"Could not decode {path.name} as UTF-8 ({exc}). It may be saved as "
            "Latin-1 / Windows-1252 / UTF-16 (common for Excel 'Save as CSV' on "
            "Windows). Read it with cleanframe.read_frame(..., encoding='cp1252'), "
            "let `clean`/`report` detect the encoding for you, or record it in the "
            "recipe's read: section (encoding: cp1252) for replay."
        ) from exc
    except (pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise CleanFrameError(_parser_message(path, exc)) from exc
    except OSError as exc:
        raise CleanFrameError(f"Could not read {path}: {_detail(exc)}.") from exc
    except Exception as exc:  # noqa: BLE001 - IO boundary: surface any failure cleanly
        raise CleanFrameError(
            f"Could not read {path.name}: {type(exc).__name__}: {_detail(exc)}."
        ) from exc


#: Decimals written for a JSON number that pandas' default of 10 would change
#: (``1.23e-12`` becomes ``0.0``): the most pandas offers. A value under about 1e-15, or
#: one with more than 15 decimals, is still shortened. Parquet, Feather and CSV keep
#: every digit. Other numbers stay at 10, where 8.13 is not spelled 8.130000000000001.
JSON_DECIMALS = 15


def _needs_more_decimals(df: pd.DataFrame) -> np.ndarray:
    """Per row, whether it holds a float that 10 decimals do not reproduce."""
    rows = np.zeros(len(df), dtype=bool)
    for i, dtype in enumerate(df.dtypes):
        column = df.iloc[:, i]
        if pd.api.types.is_object_dtype(dtype):
            if pd.api.types.infer_dtype(column, skipna=True) in ("string", "empty", "integer", "boolean"):
                continue
            column = column.map(lambda v: v if isinstance(v, float) else math.nan)
        elif not pd.api.types.is_float_dtype(dtype):
            continue
        values = column.to_numpy(dtype="float64", na_value=math.nan)
        with np.errstate(all="ignore"):
            suspect = np.isfinite(values) & (np.round(values, 10) != values)
        # Rounding in binary is itself inexact for large values: settle those as text.
        at = np.flatnonzero(suspect & ~rows)
        rows[[k for k in at if float(f"{values[k]:.10f}") != values[k]]] = True
    return rows


def json_lines(df: pd.DataFrame) -> str:
    """``df`` as JSON Lines. Each line depends on its own row only, so chunks can be joined."""
    options: dict[str, Any] = {
        "orient": "records", "lines": True, "force_ascii": False, "date_format": "iso",
    }
    text = df.to_json(**options)
    more = _needs_more_decimals(df)
    if not more.any():
        return text
    lines = text.split("\n")
    precise = df[more].to_json(**options, double_precision=JSON_DECIMALS).split("\n")
    for at, line in zip(np.flatnonzero(more), precise, strict=False):
        lines[at] = line
    return "\n".join(lines)


def _write_utf8(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def check_write_format(path: str | Path) -> tuple[str, str | None]:
    """``(suffix, compression)`` of an output path, or an :class:`OutputError`.

    Decided by the name alone, so it can run before any work is done. An existing
    archive's contents never choose the output format.
    """
    path = Path(path)
    suffix, compression = split_suffix(path, probe=False)
    if compression is not None and suffix not in (*_CSV_SUFFIXES, *_JSON_SUFFIXES):
        raise OutputError(
            f"Cannot write {path.name}: {suffix or 'this format'} cannot be wrapped in "
            f"{compression} compression. Compress CSV or JSON output, or drop the "
            f"{path.suffix} suffix (Parquet and Feather compress internally)."
        )
    if suffix not in (*_CSV_SUFFIXES, *_JSON_SUFFIXES, *_EXCEL_SUFFIXES, *COLUMNAR_SUFFIXES):
        raise OutputError(
            f"Cannot write {path.name}: unknown output format {suffix!r}. Use .csv, .tsv, "
            ".txt, .json, .jsonl, .ndjson, .xlsx, .parquet or .feather (CSV and JSON may "
            "end in .gz, .bz2, .xz, .zst or .zip)."
        )
    if suffix == ".xls":
        raise OutputError(
            "Writing legacy .xls is not supported: pandas emits .xlsx bytes, which "
            "Excel refuses under an .xls name. Write .xlsx instead."
        )
    if suffix == ".xlsm":
        raise OutputError(
            f"Cannot write {path.name}: .xlsm is a workbook with macros, and Excel refuses "
            "one that has none. Write .xlsx instead."
        )
    return suffix, compression


def _write_dispatch(
    df: pd.DataFrame,
    target: Path,
    suffix: str,
    sanitize_csv: bool,
    kwargs: dict,
    *,
    compression: str | None = None,
    member: str = "",
) -> None:
    if suffix == ".parquet":
        from ._stream_io import PARQUET_GROUP_ROWS

        if kwargs.get("engine", "auto") in ("auto", "pyarrow") and importlib.util.find_spec("pyarrow"):
            # Streamed writes use the same row groups, so both give the same bytes.
            # (fastparquet has no row_group_size.)
            kwargs = {"row_group_size": PARQUET_GROUP_ROWS, **kwargs}
        df.to_parquet(target, index=False, **kwargs)
        return
    if suffix in ARROW_SUFFIXES:
        import pyarrow as pa

        # No index, as for Parquet, and the streamed writer's batches: both give the
        # same bytes (a stored RangeIndex would read back the same anyway).
        if not len(df.columns):
            # Rows without columns: only pandas' stored index keeps their count.
            # Built the same way as streamed output builds it, for the same bytes.
            pd.DataFrame(index=range(len(df))).to_feather(target, **kwargs)
            return
        table = pa.Table.from_pandas(df, preserve_index=False)
        if kwargs:
            import pyarrow.feather as feather

            feather.write_feather(table, str(target), **kwargs)
        else:
            from ._stream_io import write_feather_file

            write_feather_file(table, target)
        return
    if compression is not None:
        # One compressed stream, so the bytes do not depend on a temporary file name.
        encoding = kwargs.pop("encoding", _CSV_WRITE_ENCODING)
        with open_binary_write(target, compression, member=member) as raw:
            text = io.TextIOWrapper(raw, encoding=encoding, newline="")
            try:
                _write_text_format(df, text, suffix, sanitize_csv, kwargs)
                text.flush()
            finally:
                text.detach()  # the with-block closes the compressed stream
        return
    _write_text_format(df, target, suffix, sanitize_csv, kwargs)


def _write_text_format(df: pd.DataFrame, target: Any, suffix: str, sanitize_csv: bool, kwargs: dict) -> None:
    """CSV/TSV, JSON or Excel to a path or an open binary stream."""
    if suffix in _JSON_SUFFIXES:
        kwargs.setdefault("force_ascii", False)
        # ISO 8601 text, not epoch milliseconds (pandas 4 makes the same switch).
        kwargs.setdefault("date_format", "iso")
        kwargs.setdefault("lines", suffix != ".json")
        kwargs.setdefault("indent", None if kwargs["lines"] else 2)
        if "double_precision" not in kwargs:
            if kwargs == {"force_ascii": False, "date_format": "iso", "lines": True, "indent": None}:
                text = json_lines(df)
                if isinstance(target, Path):
                    _write_utf8(target, text)
                else:
                    target.write(text)
                return
            if _needs_more_decimals(df).any():
                kwargs["double_precision"] = JSON_DECIMALS
        df.to_json(target, orient="records", **kwargs)
        return
    if suffix == ".xlsx":
        out = sanitize_dataframe_for_spreadsheet(df) if sanitize_csv else df
        kwargs.setdefault("engine", "openpyxl")
        out.to_excel(target, index=False, **kwargs)
        return
    out = sanitize_dataframe_for_csv(df) if sanitize_csv else df
    if isinstance(target, Path):
        kwargs.setdefault("encoding", _CSV_WRITE_ENCODING)
    kwargs.setdefault("lineterminator", "\n")
    kwargs.setdefault("sep", "\t" if suffix == ".tsv" else ",")
    out.to_csv(target, index=False, **kwargs)


def write_frame(
    df: pd.DataFrame,
    path: str | Path,
    *,
    sanitize_csv: bool = True,
    source: str | Path | None = None,
    overwrite: bool = False,
    **kwargs,
) -> Path:
    """Write a dataframe, dispatching on file extension. Never writes the index: a named
    one raises a :class:`CleanFrameWarning` (call ``reset_index()`` to keep it as columns).

    The frame is written to a temporary sibling and moved into place, so a failure
    part-way through leaves the previous file intact rather than a truncated one.

    Parameters
    ----------
    sanitize_csv:
        When ``True`` (default), string cells and headers that look like spreadsheet
        formulas (leading ``=``, ``@``, or ``+``/``-`` followed by a non-number) are
        escaped before CSV/TSV/Excel export. Set ``False`` only when you intentionally
        need raw formula cells.
    source / overwrite:
        ``source`` is the path the data was read from; writing back over it needs
        ``overwrite=True`` so the original is never destroyed by accident.
    """
    if not isinstance(df, pd.DataFrame):
        raise CleanFrameError(f"write_frame expects a DataFrame, got {type(df).__name__}.")
    suffix, compression = check_write_format(path)
    path = check_output_target(path, source, overwrite=overwrite)
    named = [str(n) for n in df.index.names if n is not None]
    if named:
        warnings.warn(
            f"CleanFrame: the index {named} is not written to {path.name}. Call "
            "reset_index() first to keep it as columns.",
            CleanFrameWarning,
            stacklevel=2,
        )
    try:
        with temporary_sibling(path) as tmp:
            _write_dispatch(
                df, tmp, suffix, sanitize_csv, kwargs,
                compression=compression, member=member_name(path),
            )
            os.replace(tmp, path)
    except ImportError as exc:  # pragma: no cover - optional engine missing
        extra = "parquet" if suffix in COLUMNAR_SUFFIXES else "excel"
        if suffix in COLUMNAR_SUFFIXES:
            raise OutputError(
                f"Writing {suffix} needs pyarrow, which is not installed. "
                'Run `pip install "cleanframe-engine[parquet]"`.'
            ) from exc
        raise OutputError(
            f"Writing {suffix} requires an extra engine ({_detail(exc)}). "
            f"Try `pip install cleanframe-engine[{extra}]`."
        ) from exc
    except CleanFrameError:
        raise
    except OSError as exc:
        raise OutputError(f"Could not write {path}: {_detail(exc)}.") from exc
    except Exception as exc:  # noqa: BLE001 - IO boundary
        raise OutputError(
            f"Could not write {path.name}: {type(exc).__name__}: {_detail(exc)}."
        ) from exc
    return path


__all__ = [
    "read_frame",
    "write_frame",
    "excel_sheet_names",
    "inference_losses",
    "compare_for_losses",
]
