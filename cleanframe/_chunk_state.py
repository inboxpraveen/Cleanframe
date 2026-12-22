"""What one chunk of a streamed replay must know about the rest of the file.

Three ops take their result's type from the values they are given: ``round``, a
constant ``fill_na`` and ``normalize_values``. So does a validation that blanks failing
cells, which turns whole numbers into decimals only where one fails. pandas makes
``[5, 6]`` whole numbers and ``[5, 6.5]`` decimals, so a chunk can print ``5`` where the
whole file prints ``5.0``. A :class:`StreamState` records the type every op gives in
every chunk. When
chunks disagree, :meth:`StreamState.settle` works out the type the whole file gives,
and the stream runs again with that type fixed; where it cannot tell, it says so and
the stream refuses.

The state also carries a bounded cache of parsed values, so that a spelling repeated
in every chunk is parsed once per file.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import FunctionType
from typing import Any

import pandas as pd

#: Distinct values remembered per op and in all, and the longest text worth keeping: at
#: most some 50 MB for any file. Past this, values are parsed every time.
CACHE_VALUES = 50_000
CACHE_TOTAL = 250_000
_CACHE_TEXT = 100
_CACHE_FUNCTIONS = 256

#: Position of the ``null`` validation policy, after every op of its column.
AFTER_VALIDATION = 1 << 30

#: Ops whose result type depends on the values, and can be fixed from outside.
_VALUE_TYPED = frozenset({"round", "fill_na", "normalize_values", "null"})
_NUMBERS = frozenset({"int64", "float64"})


@dataclass(frozen=True)
class _Outcome:
    """The type one op gave one chunk."""

    dtype: str
    #: What the values alone would be read as; ``object`` if they fit no other type.
    values: str
    #: The chunk's result has no value at all, so its type means nothing.
    blank: bool
    #: The op's input had a missing cell.
    had_missing: bool
    #: The op's input was an object column, and whether it held text only.
    from_object: bool
    from_text: bool
    #: The type of the op's input, and whether it holds whole numbers a float64 rounds.
    source: str
    large: bool


def _family(dtype: Any) -> str:
    name = str(dtype)
    return "object" if name in ("str", "string") or name.startswith("string") else name


@dataclass
class StreamState:
    #: Rows of the whole input: whether a whole-file run maps distinct values once.
    rows: int
    #: ``(column, op position)`` -> the type fixed for that op's result.
    pins: dict[tuple[str, int], str] = field(default_factory=dict)
    _seen: dict[tuple[str, int], set[_Outcome]] = field(default_factory=dict)
    _names: dict[tuple[str, int], str] = field(default_factory=dict)
    _cache: dict[Any, dict[str, Any]] = field(default_factory=dict)
    _cached: int = 0
    _distinct: dict[tuple[str, int], set[str]] = field(default_factory=dict)
    #: While set, :func:`_util.map_pure` keeps each cell's own type.
    cell_by_cell: bool = False

    # -- result types ----------------------------------------------------
    def record(self, column: str, at: int, name: str, before: pd.Series, after: pd.Series) -> None:
        key = (column, at)
        self._names[key] = name
        dtype = _family(after.dtype)
        blank = not after.notna().any()
        values, had_missing, from_object, from_text = dtype, False, False, False
        if name in _VALUE_TYPED:
            had_missing = bool(before.isna().any())
            from_object = before.dtype == object
            if from_object:
                from_text = pd.api.types.infer_dtype(before, skipna=True) in ("string", "empty")
            if dtype == "object":
                values = _family(after.infer_objects().dtype)
            if name == "normalize_values" and from_text and (
                dtype != "object" or pd.api.types.infer_dtype(after, skipna=True) == "boolean"
            ):
                self._distinct.setdefault(key, set()).update(before.dropna().unique())
        source, large = str(before.dtype), False
        if source == "Int64":
            had_missing = bool(before.isna().any())
            present = before.dropna()
            large = bool(len(present) and (present.max() >= 2**53 or present.min() <= -(2**53)))
            if dtype == "float64" and bool((after.dropna() % 1 == 0).all()):
                values = "int64"
        elif name == "null" and source == "int64" and len(before):
            large = bool(before.max() >= 2**53 or before.min() <= -(2**53))
        self._seen.setdefault(key, set()).add(
            _Outcome(dtype, values, blank, had_missing, from_object, from_text, source, large)
        )

    def settle(self) -> tuple[bool, str | None]:
        """``(run again, refusal)`` once every chunk has been through the recipe.

        Only a column's first disagreement is settled per run: what follows it was
        computed from an input of the wrong type.
        """
        again = False
        done: set[str] = set()
        for column, at in sorted(self._seen):
            if column in done:
                continue
            outcomes = self._seen[column, at]
            if len({o.dtype for o in outcomes}) == 1:
                continue
            done.add(column)
            name = self._names[column, at]
            pin = _whole_dtype(name, outcomes)
            if pin == "":
                # Only chunks without a value differ. Text output is the same; a Parquet or
                # Feather column with no value at all may be stored as another type.
                done.discard(column)
                continue
            if pin is None or (column, at) in self.pins:
                kinds = " and ".join(sorted({o.dtype for o in outcomes}))
                return False, (
                    f"Cannot stream: op {name!r} on column {column!r} gives {kinds} in different "
                    "chunks, so a chunked run cannot reproduce the whole-file result. Replay it "
                    "whole with apply_recipe() (CLI: drop --chunksize), or plan with text=True "
                    "so every value stays text."
                )
            self.pins[column, at] = pin
            again = True
        for key, values in self._distinct.items():
            if len(values) > self.rows * _max_share() and not any(
                o.had_missing for o in self._seen[key]
            ):
                return False, (
                    "Cannot stream: normalize_values maps nearly every row to its own number, and "
                    "how a whole-file run types that depends on the row count. Replay it whole "
                    "with apply_recipe() (CLI: drop --chunksize)."
                )
        self._seen.clear()
        self._distinct.clear()
        return again, None

    # -- parsed values ---------------------------------------------------
    def cached(self, fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
        """``fn`` for text cells, remembering its results across chunks."""
        key = _function_key(fn)
        if key is None:
            return fn
        if key not in self._cache and len(self._cache) >= _CACHE_FUNCTIONS:
            return fn
        known = self._cache.setdefault(key, {})

        def lookup(value: Any) -> Any:
            if type(value) is not str:
                return fn(value)
            try:
                return known[value]
            except KeyError:
                result = fn(value)
                if len(value) <= _CACHE_TEXT and len(known) < CACHE_VALUES and self._cached < CACHE_TOTAL:
                    known[value] = result
                    self._cached += 1
                return result

        return lookup


def _max_share() -> float:
    from . import _util

    return _util._UNIQUE_MAP_MAX_SHARE


def _old_nullable_map() -> bool:
    """Whether mapping a nullable integer column with a blank keeps the integers as objects.

    pandas 1.5 does; from 2.0 the function is given floats.
    """
    return pd.Series(pd.array([1, None], dtype="Int64")).map(lambda v: v).dtype == object


def _whole_dtype(op: str, outcomes: set[_Outcome]) -> str | None:
    """The whole-file type for chunks that disagree; ``""`` if they do not really, ``None`` if unknown."""
    filled = {o for o in outcomes if not o.blank}
    dtypes = {o.dtype for o in filled}
    blanks = len(filled) < len(outcomes)
    if not filled:
        return ""
    if op not in ("round", "fill_na") and all(o.source == "Int64" for o in outcomes) and (
        dtypes <= {*_NUMBERS, "Int64"} or _old_nullable_map() and dtypes <= {*_NUMBERS, "Int64", "object"}
    ):
        # Mapping a nullable integer column gives whole numbers without a blank and
        # decimals with one, unless a decimal would round a value (_util.holds_large_ints).
        if not any(o.large for o in outcomes):
            return "object" if _old_nullable_map() else "float64"
        # A mapping may give fractions, which Int64 cannot hold beside the whole numbers.
        return "Int64" if all(o.blank or o.values in ("int64", "Int64") for o in outcomes) else None
    if op == "null" and all(o.source == "int64" for o in outcomes):
        # Blanking keeps large whole numbers exact as Int64 (_util.blankable).
        return "Int64" if any(o.large for o in outcomes) else "float64"
    if op == "normalize_values" and "object" in dtypes and all(o.source == "Int64" for o in outcomes) and (
        any(o.had_missing for o in outcomes)
    ):
        return None  # a blank anywhere makes some pandas versions map 1 as 1.0 in the whole file
    if len(dtypes) == 1 and next(iter(dtypes)) in ("object", "float64", "Int64"):
        return ""  # a missing cell fits these types
    if all(o.source == "boolean" for o in outcomes) and dtypes <= {"bool", "object"}:
        return "object"  # booleans with a missing cell somewhere
    if op not in _VALUE_TYPED:
        return None
    if op == "fill_na":
        # A chunk with nothing to fill keeps the column's type; the whole file is typed
        # from all its values together.
        kinds = {o.values for o in filled}
        if "object" in kinds or any(o.source == "Int64" and o.dtype == "object" for o in filled):
            return "object"
        if len(kinds) == 1 or kinds == _NUMBERS:
            pin = "float64" if kinds == _NUMBERS else next(iter(kinds))
            return pin if pin in {*_NUMBERS, "bool"} else None
        return "object" if kinds <= {*_NUMBERS, "bool", "Int64"} else None
    if op == "round":
        kinds = {"float64" if o.blank else o.dtype for o in outcomes}
        if kinds <= {*_NUMBERS, "bool", "float16"}:  # to_numeric reads True as 1
            return "float64" if "float64" in kinds else "int64"
        return "Float64" if dtypes == {"Int64", "Float64"} else None  # nullable text input
    if dtypes <= _NUMBERS:
        if op == "normalize_values" and len({o.from_text for o in filled}) > 1:
            return None  # text and other values together: the whole file maps them cell by cell
        return "float64"
    if op in ("normalize_values", "null") and dtypes <= {*_NUMBERS, "bool", "object"} and (
        "object" in dtypes or "bool" in dtypes and (blanks or len(dtypes) > 1)
    ):
        return "object"
    return None


def run_pinned(op: Any, series: pd.Series, pin: str, run: Callable[[pd.Series], pd.Series]) -> pd.Series:
    """The result of ``op`` on a chunk, as the type the whole file gives."""
    state = current()
    assert state is not None
    if op.name == "round":
        return run(pd.to_numeric(series, errors="coerce").astype(pin))
    if op.name == "fill_na" and pin == "object":
        # Filled cell by cell: filling would turn a chunk of numbers into one type.
        value = {"zero": 0, "empty": ""}.get(op.params.get("strategy"), op.params.get("value"))
        missing = series.isna()
        cells = [value if gone else cell for cell, gone in zip(series.astype(object), missing, strict=True)]
        return pd.Series(cells, index=series.index, dtype=object, name=series.name)
    if op.name == "normalize_values" and pin == "object":
        state.cell_by_cell = True
        try:
            return run(series)
        finally:
            state.cell_by_cell = False
    result = run(series)
    if result.dtype == object:
        result = result.infer_objects()
    return result.astype(pin)


# ---------------------------------------------------------------------------
# Cache keys
# ---------------------------------------------------------------------------
class _NoKey(Exception):
    pass


_PLAIN = (str, int, bool, bytes, type(None))


def _freeze(value: Any) -> Any:
    if isinstance(value, float):
        return float, repr(value)  # NaN differs from itself, and 0.0 equals -0.0
    if isinstance(value, _PLAIN):
        return type(value), value
    if isinstance(value, (list, tuple)):
        return type(value), tuple(_freeze(v) for v in value)
    if isinstance(value, dict):
        return dict, tuple((_freeze(k), _freeze(v)) for k, v in value.items())
    if isinstance(value, (set, frozenset)):
        return set, frozenset(_freeze(v) for v in value)
    if isinstance(value, re.Pattern):
        return re.Pattern, value.pattern, value.flags
    raise _NoKey


def _function_key(fn: Callable[[Any], Any]) -> Any:
    """What ``fn`` computes, as a dict key: its code and the plain values it closes over.

    A new function object is made for every chunk, so identity would never match. A
    function that closes over anything else has no key and is not cached.
    """
    if not isinstance(fn, FunctionType):
        return None
    try:
        cells = tuple(_freeze(cell.cell_contents) for cell in fn.__closure__ or ())
        return fn.__code__, id(fn.__globals__), cells, _freeze(fn.__defaults__), _freeze(fn.__kwdefaults__)
    except (_NoKey, ValueError):  # ValueError: an empty cell
        return None


_STATE: ContextVar[StreamState | None] = ContextVar("cleanframe_stream_state", default=None)


def current() -> StreamState | None:
    """The stream this thread is replaying, if any."""
    return _STATE.get()


@contextmanager
def streaming(state: StreamState) -> Iterator[StreamState]:
    token = _STATE.set(state)
    try:
        yield state
    finally:
        _STATE.reset(token)


__all__ = ["StreamState", "current", "run_pinned", "streaming"]
