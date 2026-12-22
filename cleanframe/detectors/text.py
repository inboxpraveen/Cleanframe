"""Text hygiene: whitespace and casing.

These are the safest, most universal fixes, so they run first (low priority
number). Whitespace trimming is non-lossy and always proposed when present.
Title-casing is opinionated (it would mangle ``"McDonald"``), so it is proposed
only for name-like columns and at a confidence low enough that ``strict`` mode
declines it.
"""

from __future__ import annotations

import re
import unicodedata

import pandas as pd

from .._util import is_string_like, sample_non_null, token_set
from ..issues import Issues, _cap_examples
from ..types import Op, Severity
from .base import DetectorContext, detector

_DOUBLE_WS = re.compile(r"\s{2,}")
_ALPHAWORDS = re.compile(r"^[A-Za-z][A-Za-z.'\- ]*$")


_INVISIBLE_RE = re.compile("[\u200b\u2060\ufeff]")


@detector("unicode", priority=8)
def detect_unicode(series: pd.Series, ctx: DetectorContext) -> Issues:
    """Flag invisible characters and decomposed accents that split otherwise-equal values."""
    issues = Issues()
    cp = ctx.column_profile
    if cp is None or cp.count == 0 or not is_string_like(series):
        return issues

    strings = [v for v in sample_non_null(series) if isinstance(v, str)]
    invisible = [v for v in strings if _INVISIBLE_RE.search(v)]
    nbsp = [v for v in strings if "\u00a0" in v]
    decomposed = [v for v in strings if unicodedata.normalize("NFC", v) != v]
    if not (invisible or nbsp or decomposed):
        return issues
    parts = []
    if invisible:
        parts.append(f"{len(invisible)} with zero-width characters / BOMs")
    if nbsp:
        parts.append(f"{len(nbsp)} with non-breaking spaces")
    if decomposed:
        parts.append(f"{len(decomposed)} with decomposed accents")
    issues.add(
        "unicode_hygiene",
        "Values that look normal but are not: " + ", ".join(parts),
        severity=Severity.WARNING,
        confidence=0.95,
        evidence={
            "zero_width": len(invisible),
            "nbsp": len(nbsp),
            "decomposed": len(decomposed),
            "examples": _cap_examples([ascii(v) for v in (invisible or nbsp or decomposed)]),
        },
        ops=[Op("normalize_unicode")],
    )
    return issues


#: ``="00123"``: how exports force Excel to keep a value as text (leading zeros, long
#: ids). Outside Excel it is just a wrapper around the value.
_EXCEL_TEXT_RE = re.compile(r'^="([^"]*)"$')
_EXCEL_TEXT_PATTERN = r'^="([^"]*)"$'


@detector("excel_text", priority=9)
def detect_excel_text(series: pd.Series, ctx: DetectorContext) -> Issues:
    """Unwrap Excel's ``="value"`` text formulas when most of a column uses them."""
    issues = Issues()
    cp = ctx.column_profile
    if cp is None or cp.count == 0 or not is_string_like(series):
        return issues
    strings = [v for v in sample_non_null(series) if isinstance(v, str)]
    wrapped = [v for v in strings if _EXCEL_TEXT_RE.match(v)]
    if not wrapped or 2 * len(wrapped) < len(strings):
        return issues
    issues.add(
        "excel_text_formula",
        f'{len(wrapped)} value(s) are wrapped as Excel text formulas (="..."), the way '
        "exports keep leading zeros in Excel",
        severity=Severity.WARNING,
        confidence=0.9,
        evidence={"count": len(wrapped), "examples": _cap_examples([repr(v) for v in wrapped])},
        ops=[Op("replace", {"pattern": _EXCEL_TEXT_PATTERN, "repl": r"\1", "regex": True})],
    )
    return issues


@detector("whitespace", priority=10)
def detect_whitespace(series: pd.Series, ctx: DetectorContext) -> Issues:
    """Flag leading/trailing or repeated internal whitespace and propose a trim."""
    issues = Issues()
    cp = ctx.column_profile
    if cp is None or cp.count == 0 or not is_string_like(series):
        return issues

    strings = [v for v in sample_non_null(series) if isinstance(v, str)]
    trailing = [v for v in strings if v != v.strip()]
    doubles = [v for v in strings if _DOUBLE_WS.search(v)]
    if not trailing and not doubles:
        return issues

    # collapse_whitespace subsumes a plain strip, so pick one op, not both.
    if doubles:
        op = Op("collapse_whitespace")
        msg = f"{len(set(trailing) | set(doubles))} value(s) have irregular whitespace"
    else:
        op = Op("strip_whitespace")
        msg = f"{len(trailing)} value(s) have leading/trailing whitespace"

    issues.add(
        "whitespace",
        msg,
        severity=Severity.WARNING,
        confidence=1.0,
        evidence={
            "leading_trailing": len(trailing),
            "internal_doubles": len(doubles),
            "examples": _cap_examples([repr(v) for v in (doubles or trailing)]),
        },
        ops=[op],
    )
    return issues


@detector("text_case", priority=60)
def detect_text_case(series: pd.Series, ctx: DetectorContext) -> Issues:
    """Propose title-casing for inconsistently-cased *name* columns (low confidence)."""
    issues = Issues()
    cp = ctx.column_profile
    if cp is None or cp.count == 0 or cp.semantic_type != "text":
        return issues
    if not _looks_like_name_column(ctx.column, series):
        return issues

    strings = [v.strip() for v in sample_non_null(series) if isinstance(v, str)]
    if not strings:
        return issues
    inconsistent = [v for v in strings if v != v.title()]
    frac = len(inconsistent) / len(strings)
    if frac < 0.25:
        return issues

    issues.add(
        "inconsistent_case",
        f"{len(inconsistent)} value(s) are not in Title Case",
        severity=Severity.INFO,
        confidence=0.55,
        evidence={"count": len(inconsistent), "examples": _cap_examples(inconsistent)},
        ops=[Op("title_case")],
    )
    return issues


_LOGIN_WORDS = frozenset({"user", "login", "file", "host", "domain", "screen", "nick", "path", "table"})
_LOGIN_SUFFIXES = ("username", "filename", "hostname", "nickname", "codename", "pathname", "tablename")


def _looks_like_name_column(column: str | None, series: pd.Series) -> bool:
    if column is None:
        return False
    words = token_set(column)
    if words & _LOGIN_WORDS or any(w.endswith(_LOGIN_SUFFIXES) for w in words):
        return False  # "username" holds identifiers, where case can matter
    hinted = any(h in str(column).lower() for h in ("name", "city", "state", "country", "title"))
    if not hinted:
        return False
    strings = [v for v in series.dropna().head(50).tolist() if isinstance(v, str)]
    if not strings:
        return False
    alpha = sum(1 for v in strings if _ALPHAWORDS.match(v.strip()))
    return alpha / len(strings) >= 0.8


__all__ = ["detect_whitespace", "detect_text_case"]
