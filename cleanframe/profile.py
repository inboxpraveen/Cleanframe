"""Deterministic profiling: what is *in* each column before we touch it.

The profiler is the first stage of the pipeline. It computes per-column statistics
(nulls, cardinality, examples) and — crucially — a best-guess **semantic type**
(``email``, ``currency``, ``date``, ``categorical``, …) that detectors and schema
inference build on. Everything here is read-only and reproducible: profiling the
same frame twice yields identical numbers.

Performance note: pattern-matching fractions are computed over a bounded, stable
*head* sample (:data:`PATTERN_SAMPLE_CAP`) so profiling a million-row file stays
fast without becoming non-deterministic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from ._phoneparse import _PHONE_EXT_RE
from ._util import token_set
from .ops import COMMON_DATE_FORMATS, CURRENCY_SYMBOLS, parse_unit_scalar

PATTERN_SAMPLE_CAP = 5000

#: Values longer than this are never dates/currency/phones/numbers, and scanning
#: them with the pattern regexes costs O(len^2) — a single long note or JSON blob
#: would otherwise stall profiling for minutes.
_MAX_PATTERN_VALUE_LEN = 200

# -- reusable patterns -------------------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
URL_RE = re.compile(r"^(https?://|www\.)\S+$", re.IGNORECASE)
_DATEISH_RE = re.compile(r"[/.\-]|\d{1,2}\s*[A-Za-z]{3,}|[A-Za-z]{3,}\s*\d{1,2}")
#: Clock times and ISO dates are not phone numbers, however many digits they hold.
_TIMESTAMPISH_RE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}:\d{2}")
_DIGIT_RE = re.compile(r"\d")
_BOOL_TOKENS = {"true", "false", "yes", "no", "t", "f", "y", "n"}

#: Re-exported from :mod:`cleanframe.ops`, which owns date parsing. Imported here
#: because profiling and schema inference both classify against the same table.

# Column-name hints (lowercased substrings) that nudge ambiguous classifications.
_NAME_HINTS = {
    "email": ("email", "e-mail", "mail"),
    "phone": ("phone", "mobile", "contact", "tel", "cell", "whatsapp"),
    "date": ("date", "dob", "day", "created", "updated", "signup", "joined", "timestamp"),
    "currency": ("amount", "price", "cost", "salary", "revenue", "inr", "usd", "paid", "total"),
    "id": ("id", "code", "uuid", "guid", "ref", "sku"),
    "unit": ("weight", "mass", "height", "length", "width", "depth", "volume", "qty", "quantity", "size"),
}


@dataclass
class ColumnProfile:
    """Read-only statistics and a semantic-type guess for one column."""

    name: str
    dtype: str
    count: int  # non-null
    null_count: int
    unique_count: int
    semantic_type: str = "text"
    type_confidence: float = 0.0
    sample_values: list[Any] = field(default_factory=list)
    most_common: list[tuple[Any, int]] = field(default_factory=list)
    numeric_stats: dict[str, float] | None = None
    str_len_stats: dict[str, float] | None = None
    signals: dict[str, float] = field(default_factory=dict)

    @property
    def n(self) -> int:
        return self.count + self.null_count

    @property
    def null_fraction(self) -> float:
        return self.null_count / self.n if self.n else 0.0

    @property
    def unique_fraction(self) -> float:
        return self.unique_count / self.count if self.count else 0.0

    @property
    def is_unique(self) -> bool:
        return self.count > 0 and self.unique_count == self.count

    @property
    def is_constant(self) -> bool:
        return self.unique_count == 1


@dataclass
class DataFrameProfile:
    """Profiles for every column plus a few frame-level facts."""

    n_rows: int
    n_columns: int
    columns: list[ColumnProfile]
    duplicate_row_count: int = 0

    def column(self, name: str) -> ColumnProfile | None:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    def __iter__(self):
        return iter(self.columns)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _str_sample(series: pd.Series, cap: int = PATTERN_SAMPLE_CAP) -> list[str]:
    """Bounded, stable list of stringified non-null values."""
    non_null = series.dropna()
    if len(non_null) > cap:
        non_null = non_null.head(cap)
    return [v if isinstance(v, str) else str(v) for v in non_null.tolist()]


def _name_hint(column_name: str, kind: str) -> bool:
    low = str(column_name).lower()
    return any(h in low for h in _NAME_HINTS.get(kind, ()))


#: Whole words of a column name. ``can|cell|ed``, ``ho|tel`` and ``mail`` in ``mailing``
#: contain a hint without being one, so contact columns are recognised by word.
_CONTACT_WORDS = {
    "email": frozenset({"email", "emails", "mail", "e_mail"}),
    "phone": frozenset(
        {"phone", "phones", "mobile", "mobiles", "tel", "telephone", "cell", "cellphone",
         "whatsapp", "contact", "fax", "msisdn"}
    ),
}
_CONTACT_SUFFIXES = {"email": ("email",), "phone": ("phone", "mobile", "whatsapp")}


def contact_hint(column_name: str, kind: str) -> bool:
    """Does the column *name* say email / phone, as a word or at the end of a joined one?"""
    words = token_set(str(column_name))
    return bool(words & _CONTACT_WORDS[kind]) or any(
        w.endswith(_CONTACT_SUFFIXES[kind]) for w in words
    )


_DATE_WORDS = frozenset(
    {"date", "dates", "dob", "doj", "day", "on", "at", "when", "time", "timestamp", "due", "birth",
     "birthday", "born", "month", "period", "expiry", "expires", "expiration", "start", "end",
     "from", "until", "till", "created", "updated", "modified", "signup", "joined", "issued",
     "received", "shipped", "delivered", "paid", "datum", "fecha"}
)


def _frac(matches: int, total: int) -> float:
    return matches / total if total else 0.0


def _looks_date(value: str) -> bool:
    if len(value) > _MAX_PATTERN_VALUE_LEN:
        return False
    return bool(_DATEISH_RE.search(value)) and bool(_DIGIT_RE.search(value))


def _matching_dates(values: list[str]) -> list[str]:
    """Return the subset of ``values`` that look like and parse as a common date."""
    dateish = [v for v in values if _looks_date(v)]
    if not dateish:
        return []
    ser = pd.Series(dateish, dtype="object")
    matched = pd.Series(False, index=ser.index)
    for fmt in COMMON_DATE_FORMATS:
        pending = ser[~matched]
        if pending.empty:
            break
        parsed = pd.to_datetime(pending, format=fmt, errors="coerce")
        matched.loc[pending.index[parsed.notna().to_numpy()]] = True
    return ser[matched].tolist()


def _looks_currency(value: str) -> bool:
    if len(value) > _MAX_PATTERN_VALUE_LEN:
        return False
    has_symbol = any(sym in value for sym in CURRENCY_SYMBOLS)
    up = value.upper()
    has_code = any(f" {c}" in f" {up} " or up.strip().endswith(c) or up.strip().startswith(c)
                   for c in ("USD", "EUR", "GBP", "INR", "JPY"))
    return (has_symbol or has_code) and bool(_DIGIT_RE.search(value))


def _looks_unit(value: str) -> bool:
    if len(value) > _MAX_PATTERN_VALUE_LEN:
        return False
    return parse_unit_scalar(value) is not None


#: ``5M`` is five million, ``4G`` a network and ``10L`` ten lakh as often as metres, grams
#: and litres.
_AMBIGUOUS_UNIT_RE = re.compile(r"\d\s*[MGLT]\s*$")


def units_are_evident(name: str, values: list[str]) -> bool:
    """Does the column name, or one spelled-out unit, say that these are measurements?"""
    return _name_hint(name, "unit") or any(
        _looks_unit(v) and not _AMBIGUOUS_UNIT_RE.search(v) for v in values
    )


#: ``1.10.24`` and ``01-02-03``: a date, a software version or a part number.
_SHORT_DOTTED_DATE_RE = re.compile(r"^\s*\d{1,2}([.-])\d{1,2}\1\d{2}\s*$")


_LETTER_RE = re.compile(r"[^\W\d_]")
#: Accounting negatives, grouped amounts and signed decimals: ``(1,200.00)``, ``+40.7128``.
_SIGNED_AMOUNT_RE = re.compile(
    r"^(?:\([+-]?[\d,]*\d(?:\.\d+)?\)|[+-]?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|[+-]?\d*\.\d+)$"
)


def _looks_phone(value: str) -> bool:
    if len(value) > _MAX_PATTERN_VALUE_LEN or _TIMESTAMPISH_RE.search(value):
        return False
    value = _PHONE_EXT_RE.sub("", value)
    if _LETTER_RE.search(value) or _SIGNED_AMOUNT_RE.match(value.strip()):
        return False  # "HX-1001234" is a code; "(1,200,000.00)" and "+40.712776" are numbers
    digits = re.sub(r"\D", "", value)
    if not (7 <= len(digits) <= 15):
        return False
    # Reject values that are "just a number" with no phone-like structure and no
    # leading + / 0 — those are more likely quantities than phone numbers.
    structured = bool(re.search(r"[+\-() ]", value)) or value.strip().startswith(("+", "0"))
    return structured


_STRICT_NUM_RE = re.compile(r"^[+-]?\d+(\.\d+)?$")


def _is_strict_numeric(value: str) -> bool:
    """True only for genuine numbers (allowing thousands separators/parentheses).

    Deliberately stricter than :func:`ops._parse_number_scalar`, which strips *any*
    non-digit and would turn an id like ``"U001"`` into ``1``. Here a stray letter
    disqualifies the value, so alphanumeric ids are not mistaken for numbers.
    """
    if len(value) > _MAX_PATTERN_VALUE_LEN:
        return False
    s = value.strip()
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1]
    s = s.replace(",", "").replace(" ", "")
    return bool(_STRICT_NUM_RE.match(s))


def _infer_semantic_type(
    name: str, series: pd.Series, count: int, unique_count: int
) -> tuple[str, float, dict[str, float]]:
    """Return ``(semantic_type, confidence, signals)`` for a column.

    Object/string columns are classified by the fraction of sampled values that
    match each pattern, resolved by a fixed priority so the result is stable.
    """
    signals: dict[str, float] = {}
    if count == 0:
        return "empty", 1.0, signals

    dtype = series.dtype
    if pd.api.types.is_bool_dtype(dtype):
        return "boolean", 1.0, signals
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return "datetime", 1.0, signals
    if pd.api.types.is_integer_dtype(dtype):
        return "integer", 1.0, signals
    if pd.api.types.is_float_dtype(dtype):
        return "float", 1.0, signals

    values = _str_sample(series)
    total = len(values)
    if total == 0:
        return "text", 0.0, signals

    # Evaluate each pattern predicate once per DISTINCT value, weighted by frequency.
    # A 5000-value sample of a low-cardinality column has only a handful of distinct
    # values; scoring each predicate per-occurrence re-does identical work. Fractions
    # are exact (weighted counts), so classification is byte-identical.
    from collections import Counter

    vcounts = Counter(values)
    distinct = list(vcounts)

    def _wfrac(pred) -> float:
        return sum(vcounts[v] for v in distinct if pred(v)) / total

    def _short(v: str) -> bool:
        return len(v) <= _MAX_PATTERN_VALUE_LEN

    frac_bool = _wfrac(lambda v: _short(v) and v.strip().casefold() in _BOOL_TOKENS)
    frac_email = _wfrac(lambda v: _short(v) and bool(EMAIL_RE.match(v.strip())))
    frac_url = _wfrac(lambda v: _short(v) and bool(URL_RE.match(v.strip())))
    frac_currency = _wfrac(_looks_currency)
    frac_unit = _wfrac(_looks_unit)
    frac_phone = _wfrac(_looks_phone)
    dates = _matching_dates(distinct)
    if not (token_set(name) & _DATE_WORDS or _name_hint(name, "date")) and all(
        _SHORT_DOTTED_DATE_RE.match(v) for v in dates
    ):
        dates = []
    frac_date = sum(vcounts[v] for v in dates) / total
    frac_dial_prefix = _wfrac(lambda v: v.strip().startswith(("+", "(")))
    numeric_distinct = [v for v in distinct if _is_strict_numeric(v)]
    frac_numeric = sum(vcounts[v] for v in numeric_distinct) / total
    numeric_has_decimal = any("." in v for v in numeric_distinct)

    signals.update(
        bool=round(frac_bool, 3), email=round(frac_email, 3), url=round(frac_url, 3),
        currency=round(frac_currency, 3), unit=round(frac_unit, 3),
        date=round(frac_date, 3), phone=round(frac_phone, 3), numeric=round(frac_numeric, 3),
        dial_prefix=round(frac_dial_prefix, 3),
    )

    uniq_frac = unique_count / count

    # Fixed-priority resolution. Currency/date beat plain numeric because a money
    # or date column also "parses as a number" once symbols are stripped.
    if frac_bool >= 0.9:
        return "boolean", frac_bool, signals
    if frac_email >= 0.8 or (frac_email >= 0.5 and contact_hint(name, "email")):
        return "email", max(frac_email, 0.8 if contact_hint(name, "email") else frac_email), signals
    if frac_url >= 0.8:
        return "url", frac_url, signals
    if frac_currency >= 0.6:
        return "currency", frac_currency, signals
    if (frac_unit >= 0.6 and units_are_evident(name, distinct)) or (
        frac_unit >= 0.4 and _name_hint(name, "unit")
    ):
        return "unit", max(frac_unit, 0.8 if _name_hint(name, "unit") else frac_unit), signals
    if frac_date >= 0.8 or (frac_date >= 0.5 and _name_hint(name, "date")):
        return "date", max(frac_date, 0.8 if _name_hint(name, "date") else frac_date), signals
    if contact_hint(name, "phone"):
        if frac_phone >= 0.5:
            return "phone", max(frac_phone, 0.8), signals
    elif frac_phone >= 0.8 and frac_dial_prefix >= 0.5:
        # Without a phone-ish column name, only an explicit dial prefix is evidence:
        # timestamps and dashed ids otherwise look identical to a local number.
        return "phone", frac_phone, signals
    if frac_numeric >= 0.95:
        return ("float" if numeric_has_decimal else "integer"), frac_numeric, signals
    if unique_count <= 50 and uniq_frac < 0.5:
        return "categorical", 1.0 - uniq_frac, signals
    if uniq_frac >= 0.95:
        return "id" if _name_hint(name, "id") else "text", uniq_frac, signals
    return "text", 0.5, signals


def _value_counts_stable(series: pd.Series, top: int = 10) -> list[tuple[Any, int]]:
    import heapq

    try:
        vc = series.dropna().value_counts()
    except (TypeError, NotImplementedError):  # unhashable cells (lists/dicts) have no value counts
        return []
    # Deterministic tie-break: count desc, then string of value asc. heapq.nsmallest
    # is sorted(...)[:top] without materialising/sorting every unique value, which
    # matters on high-cardinality columns (millions of near-unique values).
    pairs = heapq.nsmallest(top, vc.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))
    return [(k, int(v)) for k, v in pairs]


def profile_column(series: pd.Series, name: str | None = None) -> ColumnProfile:
    name = str(series.name if name is None else name)
    n = len(series)
    null_count = int(series.isna().sum())
    count = n - null_count
    non_null = series.dropna()
    try:
        unique_count = int(non_null.nunique())
    except (TypeError, NotImplementedError):  # unhashable cells (lists, dicts) — compare by repr
        unique_count = int(non_null.map(repr).nunique())

    semantic_type, confidence, signals = _infer_semantic_type(name, series, count, unique_count)

    try:
        sample_values = non_null.drop_duplicates().head(5).tolist()
    except (TypeError, NotImplementedError):
        sample_values = non_null.head(5).tolist()
    most_common = _value_counts_stable(series)

    numeric_stats = None
    if pd.api.types.is_numeric_dtype(series.dtype) and count:
        numeric = pd.to_numeric(non_null, errors="coerce")
        numeric_stats = {
            "min": float(numeric.min()),
            "max": float(numeric.max()),
            "mean": float(numeric.mean()),
        }

    str_len_stats = None
    if semantic_type in ("text", "categorical", "id") and count:
        # Bounded sample: a categorical column cannot be mapped elementwise, and a
        # million-row text column should not be materialised just for three numbers.
        lengths = [len(v) for v in _str_sample(series)]
        if lengths:
            str_len_stats = {
                "min": float(min(lengths)),
                "max": float(max(lengths)),
                "mean": float(sum(lengths) / len(lengths)),
            }

    return ColumnProfile(
        name=name,
        dtype=str(series.dtype),
        count=count,
        null_count=null_count,
        unique_count=unique_count,
        semantic_type=semantic_type,
        type_confidence=round(float(confidence), 3),
        sample_values=sample_values,
        most_common=most_common,
        numeric_stats=numeric_stats,
        str_len_stats=str_len_stats,
        signals=signals,
    )


def profile_dataframe(df: pd.DataFrame) -> DataFrameProfile:
    """Profile every column plus frame-level facts (row count, exact-duplicate rows)."""
    from ._util import ensure_string_columns

    df = ensure_string_columns(df)
    columns = [profile_column(df[c], name=str(c)) for c in df.columns]
    try:
        duplicate_row_count = int(df.duplicated().sum())
    except (TypeError, NotImplementedError):  # unhashable cells cannot be compared row-wise
        duplicate_row_count = 0
    return DataFrameProfile(
        n_rows=int(len(df)),
        n_columns=int(df.shape[1]),
        columns=columns,
        duplicate_row_count=duplicate_row_count,
    )


__all__ = [
    "ColumnProfile",
    "DataFrameProfile",
    "profile_column",
    "profile_dataframe",
    "COMMON_DATE_FORMATS",
    "EMAIL_RE",
    "URL_RE",
]
