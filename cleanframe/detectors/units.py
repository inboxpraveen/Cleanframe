"""Unit-quantity detection: ``5kg`` / ``5000 g`` / ``5 KG`` → one canonical unit."""

from __future__ import annotations

from collections import Counter

import pandas as pd

from .._util import sample_non_null
from ..issues import Issues, _cap_examples
from ..ops import UNIT_FAMILIES, parse_plain_number, parse_unit_scalar
from ..profile import units_are_evident
from ..types import Op, Severity
from .base import DetectorContext, detector

# Preferred target unit per family (SI-ish, matches README examples for mass).
_PREFERRED_TARGET = {"mass": "g", "length": "m", "volume": "l"}


@detector("units", priority=46)
def detect_units(series: pd.Series, ctx: DetectorContext) -> Issues:
    """Detect mixed unit strings and propose ``normalize_unit`` to a single base."""
    issues = Issues()
    cp = ctx.column_profile
    if cp is None or cp.count == 0:
        return issues
    if cp.semantic_type not in ("unit", "text", "categorical"):
        return issues

    parsed: list[tuple[float, str]] = []
    raw_examples: list[str] = []
    sample = sample_non_null(series)
    for v in sample:
        p = parse_unit_scalar(v)
        if p is None:
            continue
        parsed.append(p)
        raw_examples.append(str(v))

    if len(parsed) < max(2, int(0.5 * max(len(sample), 1))):
        return issues
    if not units_are_evident(ctx.column or "", raw_examples):
        return issues  # "5M" followers and "4G" networks are not metres and grams

    families: Counter[str] = Counter()
    units: Counter[str] = Counter()
    for _, unit in parsed:
        for fam, table in UNIT_FAMILIES.items():
            if unit in table:
                families[fam] += 1
                units[unit] += 1
                break

    if not families:
        return issues
    family, _ = families.most_common(1)[0]
    distinct = sorted(u for u, _ in units.most_common() if u in UNIT_FAMILIES[family])
    if len(distinct) < 1:
        return issues

    mixed = len(distinct) > 1
    bare = [v for v in sample if parse_unit_scalar(v) is None and _is_bare_number(v)]
    if mixed and bare:
        # "71" next to "70 kg" and "65000 g" could be either; the op would read it as the
        # target unit, a silent 1000x error if that guess is wrong.
        issues.add(
            "ambiguous_units",
            f"{len(bare)} value(s) such as {str(bare[0])!r} have no unit in a column that mixes "
            f"{distinct}. Not guessed: add the unit, or a normalize_unit op whose target is the "
            "unit the bare numbers are in.",
            severity=Severity.WARNING,
            confidence=0.9,
            evidence={"family": family, "units": distinct, "count": len(bare),
                      "examples": _cap_examples(bare)},
        )
        return issues
    # When units are mixed, normalize to the family SI base (matches README:
    # 5kg / 5000 g → grams). A single unit keeps that unit.
    if mixed:
        target = _PREFERRED_TARGET[family]
    else:
        target = distinct[0] if distinct else _PREFERRED_TARGET[family]

    issues.add(
        "mixed_units" if mixed else "unit_format",
        (
            f"Unit quantities stored as text "
            f"({'mixed units ' + str(distinct) if mixed else 'unit ' + distinct[0]}); "
            f"normalize to {target}"
        ),
        severity=Severity.WARNING if mixed else Severity.INFO,
        confidence=0.9 if mixed else 0.75,
        evidence={
            "family": family,
            "units": distinct,
            "target": target,
            "examples": _cap_examples(raw_examples),
        },
        ops=[Op("normalize_unit", {"to": target})],
    )
    return issues


def _is_bare_number(value: object) -> bool:
    if isinstance(value, str):
        return parse_plain_number(value.strip()) is not None
    return isinstance(value, (int, float)) and not isinstance(value, bool)


__all__ = ["detect_units"]
