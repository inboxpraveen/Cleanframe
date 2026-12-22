"""Schema-drift detection: catch the file that came back *different*.

Before replaying a recipe on next month's file, compare that file against the
recipe's ``source_fingerprint`` and its declared expectations. If a column was
renamed, a new one appeared, a dtype shifted, or values stopped matching the
formats the recipe parses, CleanFrame **stops and tells you** instead of silently
producing garbage — exactly the failure mode that makes hand-cleaning fragile.

Findings carry fuzzy-match suggestions ("94% match to recipe column …") so the fix
is obvious. By default ``apply_recipe`` / ``cleanframe apply`` **stop** on drift;
pass ``on_drift="warn"`` / ``--force`` only when you intentionally want to continue.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from ._util import best_match, canonicalize_dtype, normalize_key, similarity
from .errors import CleanFrameError
from .fingerprint import (
    DEFAULT_SAMPLE_ROWS,
    NULL_SHARE_KEY,
    blank_count,
    fingerprint_dataframe,
    null_shares,
)
from .llm import _sketch
from .ops import observed_currencies, parse_dates_to_datetime
from .recipe import Recipe
from .types import Severity

_RENAME_CONFIDENCE = 0.6


@dataclass
class DriftFinding:
    kind: str
    message: str
    severity: Severity = Severity.WARNING
    column: str | None = None
    suggestion: str | None = None
    evidence: dict = field(default_factory=dict)
    sheet: str | None = None


@dataclass
class DriftReport:
    findings: list[DriftFinding] = field(default_factory=list)
    source: str | None = None
    #: How much larger each column's share of blanks is than when the recipe was planned
    #: (columns that grew only). ``None`` when the recipe does not record the shares.
    null_increase: dict[str, float] | None = None
    recovery: str = "Run `cleanframe suggest <file> --recipe <recipe.yaml> --update` to review a patch."

    @property
    def has_drift(self) -> bool:
        return any(f.severity.rank >= Severity.WARNING.rank for f in self.findings)

    @property
    def worst(self) -> Severity | None:
        if not self.findings:
            return None
        return max((f.severity for f in self.findings), key=lambda s: s.rank)

    def by_kind(self, kind: str) -> list[DriftFinding]:
        return [f for f in self.findings if f.kind == kind]

    def render(self) -> str:
        if not self.findings:
            where = f" in {self.source}" if self.source else ""
            return f"✓ No schema drift detected{where}."
        where = f" in {self.source}" if self.source else ""
        lines = [f"⚠ Schema drift detected{where}"]
        for f in self.findings:
            lines.append(f"  • {f.message}")
            if f.suggestion:
                lines.append(f"    ↳ {f.suggestion}")
        lines.append(f"  {self.recovery}")
        return "\n".join(lines)

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return f"DriftReport({len(self.findings)} finding(s), has_drift={self.has_drift})"


def detect_drift(df: pd.DataFrame, recipe: Recipe, *, source: str | None = None) -> DriftReport:
    """Compare an incoming frame against the expectations baked into ``recipe``."""
    report = DriftReport(source=source)
    fp = recipe.source_fingerprint or {}
    if not isinstance(fp, dict):
        raise CleanFrameError(
            f"recipe source_fingerprint must be a mapping, got {type(fp).__name__}."
        )
    raw_cols = fp.get("column_names") or []
    if not isinstance(raw_cols, (list, tuple)):
        raise CleanFrameError("recipe source_fingerprint.column_names must be a list.")
    raw_dtypes = fp.get("dtypes") or {}
    if not isinstance(raw_dtypes, dict):
        raise CleanFrameError("recipe source_fingerprint.dtypes must be a mapping.")
    expected_cols: list[str] = [str(c) for c in raw_cols]
    expected_dtypes: dict[str, str] = {str(k): str(v) for k, v in raw_dtypes.items()}
    actual_cols = [str(c) for c in df.columns]

    # A fingerprint without column names (hand-written recipe) says nothing about
    # structure; comparing against an empty list would call every column new.
    missing = [c for c in expected_cols if c not in actual_cols] if expected_cols else []
    new = [c for c in actual_cols if c not in expected_cols] if expected_cols else []

    # A canonical output name can explain a replacement header, but only if its
    # source actually disappeared. Competing replacements need a human decision.
    renames = recipe.rename_map()
    candidates: dict[str, list[tuple[str, str, float]]] = {}
    uses: dict[str, int] = {}
    for col in new:
        candidates[col] = []
        for src in missing:
            label, score = best_match(col, [src, renames.get(src, src)])
            if label is not None and score >= _RENAME_CONFIDENCE:
                candidates[col].append((src, label, score))
                uses[src] = uses.get(src, 0) + 1
    for col in new:
        matches = candidates[col]
        if len(matches) == 1 and uses[matches[0][0]] == 1:
            src, label, score = matches[0]
            report.findings.append(
                DriftFinding(
                    kind="renamed_column",
                    message=f'Column "{col}" is new — {score:.0%} match to "{label}" for missing source "{src}"',
                    severity=Severity.WARNING,
                    column=col,
                    suggestion=f'If "{col}" replaces "{src}", update the recipe to map it.',
                    evidence={"source": src, "match": label, "score": round(score, 3)},
                )
            )
        else:
            report.findings.append(
                DriftFinding(
                    kind="new_column",
                    message=f'Column "{col}" is new and unrecognised',
                    severity=Severity.WARNING,
                    column=col,
                    suggestion=(
                        "Confirm the new column is expected, then accept it with "
                        f"`suggest --update --accept new_column:{col}`, or drop it before apply."
                    ),
                    evidence={},
                )
            )

    # -- missing columns not explained by a rename --------------------
    explained = {f.evidence["source"] for f in report.by_kind("renamed_column")}
    for col in missing:
        if col in explained:
            continue
        report.findings.append(
            DriftFinding(
                kind="missing_column",
                message=f'Column "{col}" expected by the recipe is missing',
                severity=Severity.WARNING,
                column=col,
                suggestion=_closest_hint(col, new),
                evidence={},
            )
        )

    # -- dtype changes, blank columns and null rates --------------------
    add_shape_findings(
        report, fp, expected_dtypes,
        {str(c): str(df[c].dtype) for c in df.columns},
        {str(c): blank_count(df[c]) for c in df.columns},
        len(df),
        {c for c in planned_int64(recipe) if c in actual_cols and has_fraction(df[c])},
    )

    # -- content fingerprint (row_count / hash_sample) ------------------
    _detect_content_drift(df, fp, report)

    # -- value-level format drift (declared parse_date formats) --------
    _detect_format_drift(df, recipe, report)

    # -- new spellings of mapped categories ----------------------------
    add_spelling_findings(
        report, recipe,
        {c: distinct_text(df[c]) for c in category_columns(recipe) if c in df.columns},
    )

    return report


#: A blank column stops replay only if it was at least this filled when planned, and the
#: batch is large enough that an all-blank column is not a coincidence.
_USUALLY_FILLED = 0.5
_BLANK_MIN_ROWS = 10


def null_baseline(fp: dict) -> dict[str, float] | None:
    """The recorded share of blanks per column, or ``None`` if the recipe has none (pre-0.9)."""
    raw = fp.get(NULL_SHARE_KEY)
    if not isinstance(raw, dict):
        return None
    out: dict[str, float] = {}
    for column, share in raw.items():
        try:
            out[str(column)] = float(share)
        except (TypeError, ValueError):
            continue
    return out


def planned_int64(recipe: Recipe) -> set[str]:
    """Source columns whose recorded type is the nullable ``Int64``."""
    dtypes = (recipe.source_fingerprint or {}).get("dtypes") or {}
    return {str(c) for c, dtype in dtypes.items() if str(dtype) == "Int64"}


def has_fraction(series: pd.Series) -> bool:
    """Whether a float column holds a value that is not a whole number."""
    if not pd.api.types.is_float_dtype(series.dtype):
        return False
    values = series.dropna()
    return bool((values % 1 != 0).any())


def add_shape_findings(
    report: DriftReport,
    fp: dict,
    expected: dict[str, str],
    actual: dict[str, str],
    blanks: dict[str, int],
    rows: int,
    fractional: set[str],
) -> None:
    """Compare column types and shares of blanks with the plan (whole and streamed replay).

    Types are compared by family, so ``object`` vs ``str`` is not drift. When the recipe
    records its shares of blanks, two more things are known: a column that is entirely
    blank has no type to compare (a CSV reads it as float), and whole numbers in a
    column planned as decimals are the same values, not a new type.

    A CSV column of whole numbers with blanks is float64, or ``Int64`` when a float
    would round one of them, so a change between those two says nothing by itself.
    ``fractional`` names the columns planned as ``Int64`` that hold a fraction now.
    """
    baseline = null_baseline(fp)
    now_shares = null_shares(blanks, rows)
    if baseline is not None:
        report.null_increase = {
            col: round(share - baseline.get(col, 0.0), 4)
            for col, share in now_shares.items()
            if col in expected and share > baseline.get(col, 0.0)
        }
    for col, now in actual.items():
        if col not in expected:
            continue
        was = expected[col]
        changed = canonicalize_dtype(was) != canonicalize_dtype(now)
        before = None if baseline is None else baseline.get(col, 0.0)
        share = now_shares.get(col, 0.0)
        if before is not None and share == 1.0:
            if before < 1.0:
                stops = before <= _USUALLY_FILLED and (rows >= _BLANK_MIN_ROWS or changed)
                report.findings.append(
                    DriftFinding(
                        kind="blank_column",
                        message=(
                            f'Column "{col}" is entirely blank '
                            f"({before:.0%} blank when the recipe was planned)"
                        ),
                        severity=Severity.WARNING if stops else Severity.INFO,
                        column=col,
                        suggestion=(
                            "Check whether the source stopped filling it. If a blank column is "
                            f"expected, accept it with `suggest --update --accept blank_column:{col}`."
                        ),
                        evidence={"was": before, "now": 1.0},
                    )
                )
            continue
        if changed:
            family = (canonicalize_dtype(was), canonicalize_dtype(now))
            same_values = (
                (family == ("float", "int") and before is not None and before < 1.0)
                or (family[0] == "float" and now == "Int64")
                or (was == "Int64" and family[1] == "float" and col not in fractional)
            )
            report.findings.append(
                DriftFinding(
                    kind="dtype_change",
                    message=f'Column "{col}" changed dtype ({was} → {now})',
                    severity=Severity.INFO if same_values else Severity.WARNING,
                    column=col,
                    suggestion=(
                        "Every number in this file is whole; the values are unchanged."
                        if same_values
                        else "Re-plan or update casts if ops assume the old dtype, or accept the new "
                        f"type with `suggest --update --accept dtype_change:{col}`."
                    ),
                    evidence={"was": was, "now": now},
                )
            )
        n = blanks.get(col, 0)
        # The same threshold as unparsed dates: at least 3 cells, over twice the usual share.
        if before is not None and n >= 3 and share > max(2 * before, before + 0.05):
            report.findings.append(
                DriftFinding(
                    kind="null_rate_change",
                    message=f'Column "{col}" is {share:.0%} blank ({before:.0%} when the recipe was planned)',
                    severity=Severity.INFO,
                    column=col,
                    suggestion="Stop a batch on this with QualityGate(max_null_increase=...).",
                    evidence={"was": before, "now": share},
                )
            )


#: Distinct values looked at per category column. Past this the column is free text.
_MAX_SPELLINGS = 5_000


def category_columns(recipe: Recipe) -> list[str]:
    return [c.source for c in recipe.columns if any(op.name == "normalize_values" for op in c.ops)]


def distinct_text(series: pd.Series) -> set[str]:
    values = series.dropna()
    try:
        return {v for v in values.unique() if isinstance(v, str)}
    except TypeError:  # unhashable cells
        return set()


def add_spelling_findings(report: DriftReport, recipe: Recipe, seen: dict[str, set[str]]) -> None:
    """Report new spellings of a label the recipe already maps to (``PUNE`` for ``Pune``).

    The recipe's own ops run on the distinct values, so a spelling a later casing op
    fixes is not reported. Only case, spacing and punctuation differences count: whether
    ``Poona`` is ``Pune`` is not something a rule can know.
    """
    for column in category_columns(recipe):
        values = seen.get(column) or set()
        if not values or len(values) > _MAX_SPELLINGS:
            continue
        mapping = _unmapped(recipe, column, sorted(values))
        if not mapping:
            continue
        example, target = next(iter(mapping.items()))
        report.findings.append(
            DriftFinding(
                kind="unmapped_spelling",
                message=(
                    f'{len(mapping)} spelling(s) in "{column}" are not in the recipe\'s mapping '
                    f"({example!r} looks like {target!r})"
                ),
                severity=Severity.INFO,
                column=column,
                suggestion=(
                    "Add them to normalize_values with "
                    f"`suggest --update --accept unmapped_spelling:{column}`."
                ),
                evidence={"mapping": mapping},
            )
        )


def _unmapped(recipe: Recipe, column: str, values: list[str]) -> dict[str, str]:
    from .detectors.categories import _skeleton
    from .errors import CleanFrameError
    from .ops import apply_column_op

    col = recipe.column(column)
    assert col is not None
    at = next(i for i, op in enumerate(col.ops) if op.name == "normalize_values")
    targets = sorted({v for v in (col.ops[at].params.get("map") or {}).values() if isinstance(v, str)})
    if not targets:
        return {}

    def run(cells: list[Any], ops: list[Any]) -> list[Any]:
        series = pd.Series(cells, dtype=object)
        for op in ops:
            series = apply_column_op(op, series).series
        return series.tolist()

    try:
        reached = run(values, col.ops[:at])
        final = run(reached, col.ops[at:])
        known = dict(zip(targets, run(list(targets), col.ops[at + 1 :]), strict=True))
    except CleanFrameError:
        return {}

    def key(value: str) -> tuple[str, str]:
        return normalize_key(value), _skeleton(value)

    by_key: dict[tuple[str, str], set[str]] = {}
    for target in targets:
        if normalize_key(target):
            by_key.setdefault(key(target), set()).add(target)
    outputs = {v for v in known.values() if isinstance(v, str)}
    found: dict[str, str] = {}
    for value, out in zip(reached, final, strict=True):
        if not isinstance(value, str) or not isinstance(out, str) or out in outputs:
            continue
        match = by_key.get(key(value), set())
        if len(match) == 1:
            found[value] = next(iter(match))
    return dict(sorted(found.items()))


def _detect_content_drift(df: pd.DataFrame, fp: dict, report: DriftReport) -> None:
    """Compare stored content fingerprint fields when present.

    Row-count and sample-hash changes are expected for monthly files, so they are
    INFO (visible in the report, do not stop apply). Schema / dtype / format
    findings remain the apply-blocking signals. Same row count + different hash is
    called out in the message so operators can spot a possible wrong-file swap.
    """
    expected_rows = fp.get("row_count")
    expected_hash = fp.get("hash_sample")
    if expected_rows is None and expected_hash is None:
        return

    try:
        sample_rows = int(fp.get("sampled_rows") or DEFAULT_SAMPLE_ROWS)
    except (TypeError, ValueError):
        sample_rows = DEFAULT_SAMPLE_ROWS
    actual_fp = fingerprint_dataframe(df, sample_rows=sample_rows)
    actual_rows = actual_fp["row_count"]
    actual_hash = actual_fp["hash_sample"]

    try:
        rows_changed = expected_rows is not None and int(expected_rows) != int(actual_rows)
    except (TypeError, ValueError):
        rows_changed = False
        expected_rows = None
    hash_changed = expected_hash is not None and str(expected_hash) != str(actual_hash)

    if rows_changed:
        report.findings.append(
            DriftFinding(
                kind="row_count_change",
                message=f"Row count changed ({expected_rows} → {actual_rows})",
                severity=Severity.INFO,
                evidence={"was": int(expected_rows), "now": int(actual_rows)},  # type: ignore[arg-type]
            )
        )

    if hash_changed:
        same_n = bool(expected_rows is not None and int(expected_rows) == int(actual_rows))
        report.findings.append(
            DriftFinding(
                kind="content_hash_change",
                message=(
                    "Leading-row content hash changed "
                    f"({expected_hash} → {actual_hash})"
                ),
                severity=Severity.INFO,
                suggestion=(
                    "Same row count but different sample values — confirm this is "
                    "the intended file (not a schema-matched swap)."
                    if same_n
                    else None
                ),
                evidence={"was": str(expected_hash), "now": str(actual_hash)},
            )
        )


#: Fingerprint key holding, per ``parse_date`` column, the shapes of the values the
#: recipe's formats could not parse when it was learned, with their share of the
#: column (``{"Signup Date": {"9+": 0.12}}``). A replay of the same data then reports
#: no drift; only a new shape, or a known one that became far more common, does.
#: Shapes are structural sketches (digits -> 9, letters -> A), never values.
UNPARSED_DATES_KEY = "unparsed_date_patterns"
_MAX_LEARNED_SHAPES = 20
_EXAMPLES_PER_SHAPE = 3


@dataclass
class UnparsedDates:
    """Values a ``parse_date`` op's formats do not parse, counted by shape."""

    counts: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[str]] = field(default_factory=dict)
    non_null: int = 0

    def add(self, other: UnparsedDates) -> None:
        self.non_null += other.non_null
        for shape, n in other.counts.items():
            self.counts[shape] = self.counts.get(shape, 0) + n
            kept = self.examples.setdefault(shape, [])
            kept.extend(other.examples.get(shape, [])[: _EXAMPLES_PER_SHAPE - len(kept)])


def _date_ops(recipe: Recipe):
    for col_recipe in recipe.columns:
        for op in col_recipe.ops:
            if op.name == "parse_date" and op.params.get("formats"):
                yield col_recipe.source, op


def unparsed_dates(series: pd.Series, op: Any) -> UnparsedDates:
    """Count the values of ``series`` that ``op``'s formats do not parse, by shape."""
    values = series.dropna()
    out = UnparsedDates(non_null=int(len(values)))
    if values.empty:
        return out
    parsed = parse_dates_to_datetime(
        values,
        list(op.params.get("formats") or []),
        dayfirst=bool(op.params.get("dayfirst", False)),
        yearfirst=bool(op.params.get("yearfirst", False)),
    )
    unmatched = values[parsed.isna().to_numpy()]
    if unmatched.empty:
        return out
    # One sketch per distinct value: a column of a million identical bad cells is cheap.
    for value, n in unmatched.astype(str).value_counts(sort=False).items():
        shape = _sketch(str(value))
        out.counts[shape] = out.counts.get(shape, 0) + int(n)
        kept = out.examples.setdefault(shape, [])
        if len(kept) < _EXAMPLES_PER_SHAPE:
            kept.append(str(value))
    return out


def learn_unparsed_dates(
    df: pd.DataFrame, recipe: Recipe, columns: set[str] | None = None
) -> None:
    """Record in the fingerprint what the recipe's date formats leave unparsed today.

    Called once when a recipe is planned (and again when it is patched for drift), so
    the values a user already accepted as unparseable are not reported as drift on
    every replay. Leaves the fingerprint untouched when every date parses. ``columns``
    limits the learning to those columns and keeps what is recorded for the others.
    """
    fp = recipe.source_fingerprint
    if not isinstance(fp, dict):
        return
    learned: dict[str, dict[str, float]] = {}
    if columns is not None:
        learned = {c: s for c, s in (fp.get(UNPARSED_DATES_KEY) or {}).items() if c not in columns}
    for src, op in _date_ops(recipe):
        if src not in df.columns or (columns is not None and src not in columns):
            continue
        seen = unparsed_dates(df[src], op)
        if not seen.counts or not seen.non_null:
            continue
        top = sorted(seen.counts.items(), key=lambda kv: (-kv[1], kv[0]))[:_MAX_LEARNED_SHAPES]
        learned[str(src)] = {shape: round(n / seen.non_null, 4) for shape, n in sorted(top)}
    if learned:
        fp[UNPARSED_DATES_KEY] = learned
    else:
        fp.pop(UNPARSED_DATES_KEY, None)


def _learned_shapes(recipe: Recipe, src: str) -> dict[str, float]:
    fp = recipe.source_fingerprint if isinstance(recipe.source_fingerprint, dict) else {}
    raw = (fp.get(UNPARSED_DATES_KEY) or {}).get(str(src)) or {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for shape, share in raw.items():
        try:
            out[str(shape)] = float(share)
        except (TypeError, ValueError):
            continue
    return out


def format_drift_finding(src: str, seen: UnparsedDates, learned: dict[str, float]) -> DriftFinding | None:
    """The finding for unparsed dates, or ``None`` when they match what was learned.

    A shape the recipe never met is a new format. A known shape counts again only
    when it is much more common than it was (at least 3 values, and over twice its
    learned share plus 5 points): a source switching from DD/MM to MM/DD shows up
    that way, while the same stray ``31/02/2024`` in every file does not.
    """
    if not seen.counts or not seen.non_null:
        return None
    new = {s: n for s, n in seen.counts.items() if s not in learned}
    grown = {
        s: n
        for s, n in seen.counts.items()
        if s in learned and n >= 3 and n / seen.non_null > max(2 * learned[s], learned[s] + 0.05)
    }
    flagged = {**grown, **new}
    if not flagged:
        return None
    shapes = sorted(flagged, key=lambda s: (-flagged[s], s))
    examples = [e for s in shapes for e in seen.examples.get(s, [])][:_EXAMPLES_PER_SHAPE]
    count = sum(flagged.values())
    if new:
        message = f'{count} value(s) in "{src}" match no allowed date format (new: {examples[0]!r})'
        suggestion = f"New pattern {sorted(new)[0]!r}; add its format to the recipe."
    else:
        message = (
            f'{count} value(s) in "{src}" match no allowed date format - far more than when '
            f"the recipe was learned (e.g. {examples[0]!r})"
        )
        suggestion = "Check whether the source changed its date format, then re-plan or patch."
    return DriftFinding(
        kind="format_drift",
        message=message,
        severity=Severity.WARNING,
        column=src,
        suggestion=suggestion,
        evidence={"count": int(count), "examples": examples, "sketches": sorted(flagged)},
    )


def currency_drift_finding(column: str, expected: str, observed: set[str]) -> DriftFinding | None:
    unexpected = sorted(observed - {expected})
    if not unexpected:
        return None
    return DriftFinding(
        kind="currency_change",
        message=f"Column {column!r}: expected currency {expected}, found {', '.join(unexpected)}.",
        column=column,
        suggestion="Re-plan on the new currencies or keep a currency column with the numeric amount.",
        evidence={"expected": expected, "unexpected": unexpected},
    )


def _detect_format_drift(df: pd.DataFrame, recipe: Recipe, report: DriftReport) -> None:
    for col_recipe in recipe.columns:
        src = col_recipe.source
        if src not in df.columns:
            continue
        if col_recipe.currency:
            currency_finding = currency_drift_finding(src, col_recipe.currency, observed_currencies(df[src]))
            if currency_finding:
                report.findings.append(currency_finding)
        for op in col_recipe.ops:
            if op.name == "parse_number":
                _detect_number_drift(df[src], src, op.params, report)
            elif op.name == "parse_date" and op.params.get("formats"):
                finding = format_drift_finding(
                    src, unparsed_dates(df[src], op), _learned_shapes(recipe, src)
                )
                if finding is not None:
                    report.findings.append(finding)


#: Share of digit-bearing values a ``parse_number`` op may reject before the column
#: counts as drifted (a stray "12ab34" is data noise; "1.200,50" everywhere is a
#: different number format).
_NUMBER_DRIFT_BLOCK_RATE = 0.05
_NUMBER_SAMPLE = 20_000


@dataclass
class NumberFormatSample:
    """Count digit-bearing strings rejected by one parse_number op, in file order."""

    column: str
    params: dict
    remaining: int = _NUMBER_SAMPLE
    numeric: int = 0
    rejected: int = 0
    examples: list[str] = field(default_factory=list)

    def observe(self, series: pd.Series) -> None:
        from ._numparse import parse_number_text

        values = series.dropna().head(self.remaining)
        self.remaining -= len(values)
        decimal = str(self.params.get("decimal", "."))
        thousands = str(self.params.get("thousands", ","))
        symbols = tuple(str(s) for s in self.params.get("symbols") or ())
        for value in values:
            if isinstance(value, str) and any(ch.isdigit() for ch in value):
                self.numeric += 1
                if math.isnan(parse_number_text(value, decimal, thousands, symbols)):
                    self.rejected += 1
                    if len(self.examples) < 3:
                        self.examples.append(value)

    def finding(self) -> DriftFinding | None:
        if not self.rejected:
            return None
        rate = self.rejected / self.numeric
        blocking = rate >= 0.5 or (rate >= _NUMBER_DRIFT_BLOCK_RATE and self.rejected >= 3)
        decimal = self.params.get("decimal", ".")
        thousands = self.params.get("thousands", ",")
        return DriftFinding(
            kind="number_format_drift",
            message=(
                f'{self.rejected} of {self.numeric} numeric value(s) in "{self.column}" do not fit the '
                f"recipe's number format (decimal {decimal!r}, thousands {thousands!r}; "
                f"new: {self.examples[0]!r})"
            ),
            severity=Severity.WARNING if blocking else Severity.INFO,
            column=self.column,
            suggestion=(
                "Set the op's decimal/thousands to the new convention "
                "(e.g. decimal: ',' thousands: '.') or re-plan."
            ),
            evidence={"count": self.rejected, "rate": round(rate, 4), "examples": self.examples},
        )


def _detect_number_drift(series: pd.Series, src: str, params: dict, report: DriftReport) -> None:
    sample = NumberFormatSample(src, params)
    sample.observe(series)
    finding = sample.finding()
    if finding is not None:
        report.findings.append(finding)


def _closest_hint(col: str, candidates: list[str]) -> str | None:
    if not candidates:
        return None
    best = max(candidates, key=lambda c: similarity(col, c))
    score = similarity(col, best)
    if score >= 0.4:
        return f'Did a new column "{best}" ({score:.0%} match) replace it?'
    return None


__all__ = ["detect_drift", "DriftReport", "DriftFinding"]
