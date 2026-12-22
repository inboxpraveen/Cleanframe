"""File formats and transparent compression, decided by file name.

Every reader and writer asks this module which format a path holds. A
compressed name such as ``orders.csv.gz`` is the ``.csv`` format inside a gzip
stream. A ``.zip`` that holds one data file takes its format from that member
when the archive name has no inner extension (``export.zip`` holding
``export.csv``). Compression applies to delimited text and JSON only. Parquet,
Feather and Excel compress internally, so ``data.parquet.gz`` is refused with an
explanation rather than guessed at.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from .errors import CleanFrameError

#: Compression suffix -> method name (the names pandas uses).
COMPRESSIONS = {
    ".gz": "gzip",
    ".gzip": "gzip",
    ".bz2": "bz2",
    ".xz": "xz",
    ".zst": "zstd",
    ".zip": "zip",
}

EXCEL_SUFFIXES = (".xlsx", ".xls", ".xlsm")
#: Read as delimited text. Anything else is refused rather than parsed as CSV.
CSV_SUFFIXES = (".csv", ".txt", ".tsv", ".dat", "")
JSON_SUFFIXES = (".json", ".jsonl", ".ndjson")
JSON_LINES_SUFFIXES = (".jsonl", ".ndjson")
#: Arrow IPC files. ``.feather`` is Feather v2, which is the Arrow IPC file format.
ARROW_SUFFIXES = (".feather", ".arrow", ".ipc")
#: Columnar formats that carry their own types (no header row, no inference).
COLUMNAR_SUFFIXES = (".parquet", *ARROW_SUFFIXES)
#: Formats whose types come from the file rather than from parsing text.
TYPED_SUFFIXES = (*COLUMNAR_SUFFIXES, *JSON_SUFFIXES)
#: Formats that may sit inside a compression wrapper.
COMPRESSIBLE_SUFFIXES = (*CSV_SUFFIXES, *JSON_SUFFIXES)

READ_FORMATS_TEXT = (
    ".csv/.tsv/.txt/.dat, .xlsx/.xlsm/.xls, .parquet, .feather/.arrow, .json and "
    ".jsonl/.ndjson; CSV and JSON may also be compressed as .gz, .bz2, .xz, .zst or .zip"
)

#: Archive entries that are never the data (macOS resource forks, Windows thumbnails).
_ZIP_JUNK_PREFIXES = ("__MACOSX/",)
_ZIP_JUNK_NAMES = (".DS_Store", "Thumbs.db", "desktop.ini")


def _zip_members(path: Path) -> list[zipfile.ZipInfo]:
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise CleanFrameError(f"{path.name} is not a readable zip archive ({exc}).") from exc
    except OSError as exc:
        raise CleanFrameError(f"Could not read {path}: {exc}.") from exc
    members = []
    for info in infos:
        name = info.filename
        base = name.rsplit("/", 1)[-1]
        if info.is_dir() or name.startswith(_ZIP_JUNK_PREFIXES) or base.startswith("._"):
            continue
        if base in _ZIP_JUNK_NAMES:
            continue
        members.append(info)
    return members


def zip_member(path: Path) -> zipfile.ZipInfo:
    """The single data file inside a zip archive, or a clear error."""
    members = _zip_members(path)
    if len(members) == 1:
        return members[0]
    if not members:
        raise CleanFrameError(f"{path.name} is an empty zip archive: it holds no data file.")
    names = ", ".join(m.filename for m in members[:8])
    more = f" and {len(members) - 8} more" if len(members) > 8 else ""
    raise CleanFrameError(
        f"{path.name} holds {len(members)} files ({names}{more}). CleanFrame reads one "
        "file per run: extract the one you want, or zip it on its own."
    )


#: Every suffix CleanFrame reads as a format. Any other inner suffix of a compressed
#: name (``dump.2024-12-01.gz``, ``orders_v2.1.zip``) is part of the name, not a format.
KNOWN_SUFFIXES = frozenset(
    s for s in (*CSV_SUFFIXES, *JSON_SUFFIXES, *COLUMNAR_SUFFIXES, *EXCEL_SUFFIXES, ".tar") if s
)


def split_suffix(path: str | os.PathLike[str], *, probe: bool = True) -> tuple[str, str | None]:
    """``(format_suffix, compression)`` for a path, both lower-case.

    ``orders.csv.gz`` -> ``(".csv", "gzip")``; ``orders.parquet`` -> ``(".parquet",
    None)``; ``export.zip`` holding ``export.tsv`` -> ``(".tsv", "zip")``. A
    compressed name with no inner format extension (``dump.gz``,
    ``dump.2024-12-01.gz``) is extension-less text, which CleanFrame reads as CSV.

    ``probe=False`` never looks inside an existing archive: a write target's format
    comes from its name alone, not from whatever the file held before.
    """
    p = Path(path)
    suffix = p.suffix.lower()
    method = COMPRESSIONS.get(suffix)
    if method is None:
        return suffix, None
    inner = Path(p.stem).suffix.lower()
    if inner not in KNOWN_SUFFIXES:
        inner = ""
    if method == "zip" and inner == "" and probe and p.is_file():
        member = Path(zip_member(p).filename).suffix.lower()
        inner = member if member in KNOWN_SUFFIXES else ""
    return inner, method


def format_suffix(path: str | os.PathLike[str]) -> str:
    """The data format's suffix, ignoring any compression suffix."""
    return split_suffix(path)[0]


def compression_of(path: str | os.PathLike[str]) -> str | None:
    return split_suffix(path)[1]


def check_compression(path: Path, suffix: str, method: str | None) -> None:
    """Refuse compression around a format that cannot be read through it."""
    if method is None or suffix in COMPRESSIBLE_SUFFIXES:
        return
    if suffix == ".tar":
        raise CleanFrameError(
            f"{path.name} is a tar archive. CleanFrame reads one data file: extract it first "
            "(for example `tar -xf` on the archive)."
        )
    raise CleanFrameError(
        f"{path.name}: {suffix} files cannot be read through {method} compression. "
        f"{suffix} already compresses its contents; decompress the file first."
    )


def _zstd_module() -> Any:
    try:
        from compression import zstd  # type: ignore[import-not-found]  # Python 3.14+

        return zstd
    except ImportError:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]

        return zstandard
    except ImportError:
        raise CleanFrameError(
            "Reading or writing .zst needs the zstandard package: "
            "`pip install zstandard` (Python 3.14+ includes it)."
        ) from None


def open_binary(path: Path, method: str | None = None) -> IO[bytes]:
    """Open ``path`` for reading, decompressing it if its name says so."""
    if method is None:
        method = compression_of(path)
    if method is None:
        return open(path, "rb")
    if method == "gzip":
        return gzip.open(path, "rb")  # type: ignore[return-value]
    # bz2 and lzma are imported on use: some Python builds (Pyodide) ship them apart.
    if method == "bz2":
        import bz2

        return bz2.open(path, "rb")
    if method == "xz":
        import lzma

        return lzma.open(path, "rb")
    if method == "zstd":
        zstd = _zstd_module()
        if hasattr(zstd, "ZstdDecompressor") and hasattr(zstd.ZstdDecompressor, "stream_reader"):
            # A buffered wrapper makes it a regular binary file object for pandas.
            return io.BufferedReader(_ZstdReader(open(path, "rb"), zstd.ZstdDecompressor()))
        return zstd.open(path, "rb")
    if method == "zip":
        member = zip_member(path)
        archive = zipfile.ZipFile(path)
        try:
            handle = archive.open(member)
        except BaseException:  # encrypted or unsupported member: do not keep the file locked
            archive.close()
            raise
        # The member keeps the archive's file open until it is closed itself.
        archive.close()
        return handle
    raise CleanFrameError(f"Unknown compression {method!r} for {path.name}.")


def open_text(path: Path, encoding: str, *, newline: str | None = "", errors: str = "strict") -> IO[str]:
    """Open ``path`` as text, decompressing it if its name says so."""
    method = compression_of(path)
    if method is None:
        return open(path, encoding=encoding, newline=newline, errors=errors)
    return io.TextIOWrapper(open_binary(path, method), encoding=encoding, newline=newline, errors=errors)


def read_head(path: Path, size: int) -> bytes:
    """The first ``size`` decompressed bytes, with any decompression failure as a CleanFrameError."""
    method = compression_of(path)
    try:
        with open_binary(path, method) as fh:
            return fh.read(size)
    except CleanFrameError:
        raise
    except Exception as exc:  # noqa: BLE001 - corrupt, encrypted or unsupported archive
        what = f"decompress {path.name} ({method})" if method else f"read {path}"
        raise CleanFrameError(f"Could not {what}: {exc}.") from exc


def is_empty(path: Path) -> bool:
    """Whether the file holds no bytes once decompressed."""
    if path.stat().st_size == 0:
        return True
    method = compression_of(path)
    if method is None:
        return False
    try:
        with open_binary(path, method) as fh:
            return fh.read(1) == b""
    except CleanFrameError:
        raise
    except Exception as exc:  # noqa: BLE001 - corrupt archive: report it cleanly
        raise CleanFrameError(f"Could not decompress {path.name} ({method}): {exc}.") from exc


@contextlib.contextmanager
def pandas_source(path: Path) -> Iterator[Any]:
    """What to hand a pandas reader: the path itself, or a decompressed stream.

    Decompressing here (not with pandas' own inference) keeps zip archives with
    macOS junk entries and .zst files consistent with every other read.
    """
    method = compression_of(path)
    if method is None:
        yield path
        return
    with open_binary(path, method) as handle:
        yield handle


#: Compressed bytes decompressed at a time: small, because a block of repeated bytes
#: can expand several thousand times.
_ZSTD_BLOCK = 16 * 1024


class _ZstdReader(io.RawIOBase):
    """Decompressed bytes of a .zst file, frame by frame.

    ``zstandard``'s own stream reader treats the end of the input as the end of the
    data, so half a file reads as a shorter one. A frame that has not ended raises
    :class:`EOFError` here, as :mod:`gzip`, :mod:`bz2` and :mod:`lzma` do.
    """

    def __init__(self, raw: IO[bytes], decompressor: Any) -> None:
        self._raw = raw
        self._decompressor = decompressor
        self._frame: Any = None
        self._input = b""
        self._output = memoryview(b"")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while not len(self._output):
            if not self._input:
                self._input = self._raw.read(_ZSTD_BLOCK)
                if not self._input:
                    if self._frame is not None:
                        raise EOFError(
                            "Compressed file ended before the end-of-stream marker was reached"
                        )
                    return 0
            if self._frame is None:
                self._frame = self._decompressor.decompressobj()
            self._output = memoryview(self._frame.decompress(self._input))
            self._input = b""
            if self._frame.eof:
                self._input = self._frame.unused_data
                self._frame = None
        n = min(len(buffer), len(self._output))
        buffer[:n] = self._output[:n]
        self._output = self._output[n:]
        return n

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _ZipMemberWriter(io.RawIOBase):
    """A write-only stream into one member of a new zip archive."""

    def __init__(self, path: Path, member: str) -> None:
        self._archive = zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED)
        info = zipfile.ZipInfo(member, date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        # Fixed host and permissions: the same bytes on Windows, macOS and Linux.
        info.create_system = 3
        info.external_attr = 0o644 << 16
        try:
            self._member = self._archive.open(info, "w", force_zip64=True)
        except BaseException:
            self._archive.close()
            raise

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        return self._member.write(data)

    def close(self) -> None:
        if not self.closed:
            self._member.close()
            self._archive.close()
        super().close()


def open_binary_write(path: Path, method: str | None, *, member: str) -> IO[bytes]:
    """Open ``path`` for writing, compressed with ``method``.

    Output is deterministic: gzip headers carry no timestamp or file name, and a
    zip member is dated 1980-01-01 and named ``member``.
    """
    if method is None:
        return open(path, "wb")
    if method == "gzip":
        raw = open(path, "wb")
        return _OwnedGzip(raw)  # type: ignore[return-value]
    if method == "bz2":
        import bz2

        return bz2.open(path, "wb")
    if method == "xz":
        import lzma

        return lzma.open(path, "wb")
    if method == "zstd":
        zstd = _zstd_module()
        if hasattr(zstd, "ZstdCompressor") and hasattr(zstd.ZstdCompressor, "stream_writer"):
            raw = open(path, "wb")
            try:
                return zstd.ZstdCompressor().stream_writer(raw, closefd=True)
            except BaseException:
                raw.close()
                raise
        return zstd.open(path, "wb")
    if method == "zip":
        return io.BufferedWriter(_ZipMemberWriter(path, member))  # type: ignore[return-value]
    raise CleanFrameError(f"Unknown compression {method!r} for {path.name}.")


class _OwnedGzip(gzip.GzipFile):
    """A GzipFile that closes the raw file it writes to, with a reproducible header."""

    def __init__(self, raw: IO[bytes]) -> None:
        super().__init__(filename="", mode="wb", fileobj=raw, mtime=0)
        self._raw = raw

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._raw.close()


def member_name(path: Path) -> str:
    """The name a zip member gets when writing ``path``: the archive name minus .zip.

    A bare ``export.zip`` holds CSV, so its member is ``export.csv``: reading it back
    needs no guessing.
    """
    p = Path(path)
    stem = p.name[: -len(p.suffix)] if p.suffix else p.name
    if Path(stem).suffix.lower() not in KNOWN_SUFFIXES:
        stem += ".csv"
    return stem


__all__ = [
    "COMPRESSIONS",
    "split_suffix",
    "format_suffix",
    "compression_of",
    "open_binary",
    "open_text",
    "open_binary_write",
    "pandas_source",
    "is_empty",
    "read_head",
]
