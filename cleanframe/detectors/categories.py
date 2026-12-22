"""Category canonicalisation.

Finds values that *mean the same thing* but are spelled differently and proposes a
``normalize_values`` mapping to a single canonical spelling. Two mechanisms, both
deterministic:

* **Exact-after-normalisation** clusters (``"Bengaluru"``/``"bengaluru "``/
  ``"BENGALURU"``) — high confidence.
* **Fuzzy typo** clusters (``"Banglore"`` vs ``"Bangalore"``) via a similarity
  threshold — lower confidence.

Semantic abbreviations (``"BLR"`` → ``"Bangalore"``) are deliberately *out of
scope* for rules — that's domain knowledge for a human or the LLM planner. The
canonical spelling for each cluster is the most frequent original (ties broken
alphabetically), so results never depend on row order.
"""

from __future__ import annotations

import re
import unicodedata

import pandas as pd

from .._textparse import normalize_unicode_text
from .._util import is_string_like, normalize_key, sample_non_null, similarity
from ..issues import Issues
from ..types import Op, Severity
from .base import DetectorContext, detector

#: Above this cardinality a column is treated as free text, not categories.
_MAX_CATEGORY_CARDINALITY = 60
_FUZZY_THRESHOLD = 0.86
#: A fuzzy typo cluster only merges when the variant is this much rarer than the
#: canonical it would fold into. This stops two *both-frequent* look-alikes
#: (``insured``/``uninsured``, ``activated``/``deactivated``) from collapsing —
#: a real typo is nearly always far rarer than the correct spelling.
_FUZZY_MERGE_MAX_RATIO = 0.34
_WS = re.compile(r"\s+")


def _clean(value: str) -> str:
    """Whitespace-normalise a value so category clustering sees post-trim spellings.

    Categories run *after* whitespace ops in a recipe, so clustering on the cleaned
    form keeps the ``normalize_values`` map keys matching the data at that point and
    prevents a whitespace-messy spelling from ever being chosen as canonical. The same
    goes for invisible characters and decomposed accents.
    """
    if not value.isascii():
        value = normalize_unicode_text(value)
    return _WS.sub(" ", value).strip()


_SIGNIFICANT = frozenset("-+.,()%$€£¥₹/:'\"*")
#: A percent sign, currency symbol or comparison changes what a value *is*, wherever it
#: sits: "10 %" is not "10", "> 30 days" is not "< 30 days".
_ALWAYS_SIGNIFICANT = frozenset("%$€£¥₹<>=~")
_DASHES = {ord(c): "-" for c in "−‐‑‒–—"}
#: Decoration on a name, unlike every other symbol (``🔴 High`` is not ``🟢 High``).
_COSMETIC_SYMBOLS = frozenset("®™©")
#: Marks that change meaning next to letters too: blood groups ``A+``/``A-``, grades
#: ``B+``/``B``, languages ``C``/``C++``/``C#``. A hyphen *between* letters
#: (``New-York``) stays cosmetic; a leading or trailing one is kept by the loop below.
_MARK_SIGNIFICANT = frozenset("+#")


def _skeleton(value: str) -> str:
    """The characters that make one value differ from another beyond its letters.

    Digits; any sign/decimal/grouping/currency mark touching a digit; a leading sign or
    a trailing ``-``; and every ``+``/``#``. ``-1,200`` / ``1,200`` / ``12.00`` /
    ``A-1`` / ``A1`` / ``A+`` / ``A-`` / ``C#`` all have different skeletons, so they
    are never one category — whereas ``St. Louis`` and ``St Louis`` (punctuation
    between letters) share one. Comparisons, fractions, ratios, footnote stars and any
    non-ASCII symbol count as well.
    """
    out = []
    value = value.strip()
    if not value.isascii():
        value = value.translate(_DASHES)
    last = len(value) - 1
    for i, c in enumerate(value):
        if c.isdigit() or c in _ALWAYS_SIGNIFICANT or c in _MARK_SIGNIFICANT or _is_symbol(c):
            out.append(c)
        elif c in _SIGNIFICANT and (
            (i > 0 and value[i - 1].isdigit())
            or (i < last and value[i + 1].isdigit())
            or (i == 0 and c in "-+")
            or (i == last and c in "-*")
            or (i == 0 and c == "*")
        ):
            out.append(c)
    return "".join(out)


def _is_symbol(c: str) -> bool:
    if c.isascii():
        return False
    return c.isnumeric() or (unicodedata.category(c)[0] == "S" and c not in _COSMETIC_SYMBOLS)


def _casing_rank(s: str) -> int:
    """Tie-break spellings: short CODE > Title > Mixed > lower > UPPER.

    Short all-caps tokens (``CA``, ``NY``, ``INR``) are codes whose canonical form
    *is* upper case; anything longer reads better title-cased.
    """
    if s.isupper() and len(s.strip()) <= 3:
        return 0
    if s.istitle():
        return 1
    if not s.isupper() and not s.islower():
        return 2
    if s.islower():
        return 3
    return 4


def _canonical(spellings: dict[str, int]) -> str:
    """Canonical spelling: most frequent, then nicest casing, then alphabetical.

    All three keys are deterministic, so the choice never depends on row order.
    """
    return sorted(spellings.items(), key=lambda kv: (-kv[1], _casing_rank(kv[0]), kv[0]))[0][0]


#: A negated spelling is a different category, however similar it looks.
_NEGATION_PREFIXES = (
    "un", "non", "in", "im", "ir", "il", "dis", "de", "re", "anti", "no", "not",
)


def _negated(x: str, y: str) -> bool:
    longer, shorter = (x, y) if len(x) > len(y) else (y, x)
    if not shorter or not longer.endswith(shorter):
        return False
    return longer[: -len(shorter)] in _NEGATION_PREFIXES


_WORD_RE = re.compile(r"[^\W_]+")
_ROMAN_RE = re.compile(r"[ivx]+$")


def _is_label_pair(a: str, b: str) -> bool:
    """True when the values differ in a short label, not in how a word is spelled.

    ``Hepatitis A`` / ``Hepatitis B``, ``Stage II`` / ``Stage III`` and ``Section`` /
    ``Section A`` are one edit apart, as a typo is, and are different things.
    """
    wa = [w.casefold() for w in _WORD_RE.findall(a)]
    wb = [w.casefold() for w in _WORD_RE.findall(b)]
    if len(wa) == len(wb):
        differing = {w for p, q in zip(wa, wb, strict=True) if p != q for w in (p, q)}
        romans = bool(differing) and all(_ROMAN_RE.match(w) for w in differing)
        return len(wa) > 1 and (romans or any(len(w) <= 2 for w in differing))
    return any(len(w) <= 2 for w in set(wa) ^ set(wb))


def _is_negation_pair(a: str, b: str) -> bool:
    """True when one spelling is the other plus a negation/repetition prefix.

    Checked on the whole value (``uninsured``/``insured``, ``not satisfied``) and word
    by word, so a negated word inside a phrase counts too (``Very dissatisfied`` /
    ``Very satisfied``).
    """
    x, y = normalize_key(a), normalize_key(b)
    if x == y:
        return False
    if _negated(x, y):
        return True
    wa = [w.casefold() for w in _WORD_RE.findall(a)]
    wb = [w.casefold() for w in _WORD_RE.findall(b)]
    if len(wa) == len(wb):
        differing = [(p, q) for p, q in zip(wa, wb, strict=True) if p != q]
        return len(differing) == 1 and _negated(*differing[0])
    return False


def _edit_distance(a: str, b: str, limit: int) -> int:
    """Optimal-string-alignment distance (a transposition is one edit), capped at ``limit + 1``."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


_ACCENTS = {c: None for c in range(0x300, 0x370)}


def _drops_accents(a: str, b: str) -> bool:
    """True when ``a`` is ``b`` typed without its Latin accents (``Bogota`` for ``Bogotá``)."""
    if not a.isascii() or b.isascii():
        return False  # "Böhl" and "Bühl" are two names; nobody adds an accent by accident
    plain = unicodedata.normalize("NFD", b).translate(_ACCENTS)
    return plain.isascii() and normalize_key(a) == normalize_key(plain)


def _is_typo_distance(a: str, b: str) -> bool:
    """True when ``a`` and ``b`` are one typo apart.

    Similarity alone folded different words that share most of their letters:
    ``Austria`` into ``Australia``, ``Hypothyroidism`` into ``Hyperthyroidism``,
    ``Prednisone`` into ``Prednisolone`` - all two edits apart. A typo is a dropped,
    doubled, swapped or wrong letter: one edit. Rarer two-edit typos are left for a
    human or a decision model (an alias question), because a wrong merge corrupts data
    and a missed one only leaves a spelling unmerged.
    """
    x, y = normalize_key(a), normalize_key(b)
    return _edit_distance(x, y, 1) <= 1


def _cluster(
    counts: dict[str, int],
    seed_map: dict[str, str] | None,
    forbidden: frozenset[tuple[str, str]] | None = None,
) -> dict[str, str]:
    """Return a mapping ``{variant: canonical}`` covering only values that change.

    ``forbidden`` holds ``(group canonical, cluster canonical)`` pairs that must not
    fuzzy-merge - the pairs a decision model said are different categories (see
    :mod:`cleanframe.decisions`). It never adds a merge.
    """
    groups, canon_of_group, cluster_rep = _cluster_groups(counts, forbidden)

    # 3) build variant -> canonical, honouring any seed overrides first.
    mapping: dict[str, str] = {}
    for key, spellings in groups.items():
        rep_key = cluster_rep[key]
        canonical = canon_of_group[rep_key]
        for value in spellings:
            target = (seed_map or {}).get(value, canonical)
            if value != target:
                mapping[value] = target
    # Sort keys so the emitted recipe is byte-identical regardless of input row
    # order (the cleaned data is order-independent either way).
    return dict(sorted(mapping.items()))


def _cluster_groups(
    counts: dict[str, int],
    forbidden: frozenset[tuple[str, str]] | None = None,
) -> tuple[dict[str, dict[str, int]], dict[str, str], dict[str, str]]:
    """Group spellings, then fuzzy-merge whole groups.

    Returns ``(groups, canon_of_group, cluster_rep)``: the spellings of each group
    with their counts, each group's canonical spelling, and the group each group was
    folded into (itself when it was not merged).
    """
    # 1) group by aggressive normalisation key
    groups: dict[str, dict[str, int]] = {}
    for value, n in counts.items():
        key = normalize_key(value)
        if not key:
            continue  # punctuation-only values ("-", "?") are not category variants
        # Numbers/codes that differ in sign, decimal or grouping are different values
        # (``-300`` is not ``300``; ``12.00`` is not ``1,200``), never spellings.
        groups.setdefault(f"{key}\x00{_skeleton(value)}", {})[value] = n

    canon_of_group = {key: _canonical(spellings) for key, spellings in groups.items()}

    # 2) fuzzy-merge whole groups whose canonical spellings are near-identical.
    #    Deterministic: iterate group keys in sorted order, attach to the first
    #    (largest, then alphabetically-first) existing cluster within threshold.
    ordered = sorted(groups, key=lambda k: (-sum(groups[k].values()), k))
    cluster_rep: dict[str, str] = {}
    reps: list[str] = []
    for key in ordered:
        canon = canon_of_group[key]
        key_count = sum(groups[key].values())
        match = None
        for rep in reps:
            # Only fold this group into `rep` if it is BOTH near-identical in
            # spelling AND rare relative to it — otherwise two distinct, comparably
            # frequent categories would be silently merged (semantic inversion).
            rep_count = sum(groups[rep].values())
            if _is_negation_pair(canon, canon_of_group[rep]) or _is_label_pair(
                canon, canon_of_group[rep]
            ):
                continue
            if _skeleton(canon) != _skeleton(canon_of_group[rep]):
                continue
            if forbidden and (canon, canon_of_group[rep]) in forbidden:
                continue
            if key_count <= rep_count * _FUZZY_MERGE_MAX_RATIO and (
                _drops_accents(canon, canon_of_group[rep])
                or (
                    similarity(canon, canon_of_group[rep]) >= _FUZZY_THRESHOLD
                    and _is_typo_distance(canon, canon_of_group[rep])
                )
            ):
                match = rep
                break
        if match is None:
            reps.append(key)
            cluster_rep[key] = key
        else:
            cluster_rep[key] = match
    return groups, canon_of_group, cluster_rep


#: Semantic types whose values are identifiers or formatted data, never categories.
_NOT_CATEGORY_TYPES = frozenset({"email", "phone", "url", "currency", "date", "datetime", "id"})


def is_category_column(series: pd.Series, cp) -> bool:  # noqa: ANN001 - ColumnProfile
    """True for a low-cardinality text column the category rules apply to."""
    if cp is None or cp.count == 0 or not is_string_like(series):
        return False
    return cp.unique_count <= _MAX_CATEGORY_CARDINALITY and cp.semantic_type not in _NOT_CATEGORY_TYPES


def category_counts(series: pd.Series) -> dict[str, int]:
    """Whitespace-normalised spelling -> count, over the detector sample."""
    counts: dict[str, int] = {}
    for v in sample_non_null(series):
        if isinstance(v, str):
            cleaned = _clean(v)
            counts[cleaned] = counts.get(cleaned, 0) + 1
    return counts


@detector("categories", priority=50)
def detect_categories(series: pd.Series, ctx: DetectorContext) -> Issues:
    """Cluster case/whitespace/typo variants of a category into one canonical value."""
    issues = Issues()
    cp = ctx.column_profile
    # Only meaningful for low-cardinality text columns.
    if not is_category_column(series, cp):
        return issues

    counts = category_counts(series)
    if len(counts) < 2:
        return issues

    seed_map = ctx.option("category_map", {}).get(ctx.column) if ctx.option("category_map") else None
    mapping = _cluster(counts, seed_map)
    if not mapping:
        return issues

    distinct_before = len(counts)
    distinct_after = len({counts_key if counts_key not in mapping else mapping[counts_key]
                          for counts_key in counts})
    # Confidence: purely case/space merges are safe; fuzzy typo merges less so.
    fuzzy = any(k.casefold() != v.casefold() for k, v in mapping.items())
    confidence = 0.7 if fuzzy else 0.9

    issues.add(
        "category_variants",
        f"{len(mapping)} value(s) are variants of other categories "
        f"({distinct_before} → {distinct_after} distinct)",
        severity=Severity.WARNING,
        confidence=confidence,
        evidence={
            "mapping": mapping,
            "distinct_before": distinct_before,
            "distinct_after": distinct_after,
            "fuzzy": fuzzy,
        },
        ops=[Op("normalize_values", {"map": mapping})],
    )
    return issues


__all__ = ["detect_categories"]
