"""Repair a recipe after the source file changed, without planning it again.

A replay that stops on drift is only useful if the recipe can then be fixed. Planning
from scratch loses hand edits and, with a model, costs tokens again. This module edits
the recipe that already exists, with rules only, and touches nothing it was not asked to:

* **Mechanical patches** are applied by default: an unambiguous column rename, and new
  date formats for values the recipe cannot parse today.
* **Everything else is a decision about the data contract** (a new column, a missing
  one, another type), so it needs ``accept=``. Whatever is not accepted stays in
  ``meta.unresolved_drift`` and keeps stopping replay.

The fingerprint is updated for exactly the columns that were accepted. Learning it again
from the new file would also approve changes nobody looked at.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from typing import Any

import pandas as pd

from .drift import (
    UNPARSED_DATES_KEY,
    DriftFinding,
    DriftReport,
    detect_drift,
    learn_unparsed_dates,
)
from .errors import CleanFrameError
from .fingerprint import NULL_SHARE_KEY, blank_count, fingerprint_dataframe, null_shares
from .recipe import ColumnRecipe, Recipe
from .types import Mode, Op, Severity

#: Findings a caller may accept, and what accepting each one does.
ACCEPTABLE: dict[str, str] = {
    "new_column": "plan the new column with the rules and add it",
    "missing_column": "remove the column and its validations from the recipe",
    "dtype_change": "record the column's new type",
    "blank_column": "record that the column may be entirely blank",
    "null_rate_change": "record this file's share of blanks as normal",
    "format_drift": "record the date shapes the recipe leaves unparsed as known",
    "unmapped_spelling": "add the new spellings to normalize_values",
}


class Acceptance:
    """Parsed ``accept=``: whole kinds (``"new_column"``) or one column (``"new_column:Tax"``)."""

    def __init__(self, items: Iterable[str] | str | None) -> None:
        self.kinds: set[str] = set()
        self.columns: set[tuple[str, str]] = set()
        for item in [items] if isinstance(items, str) else list(items or ()):
            kind, sep, column = str(item).partition(":")
            kind = kind.strip()
            if kind not in ACCEPTABLE:
                raise CleanFrameError(
                    f"Cannot accept {item!r}. Use KIND or KIND:COLUMN with one of: "
                    f"{', '.join(ACCEPTABLE)}. Other findings (a changed number format or "
                    "currency) need an edit to the recipe's ops."
                )
            if not sep:
                self.kinds.add(kind)
            elif column:
                self.columns.add((kind, column))
            else:
                raise CleanFrameError(f"Cannot accept {item!r}: no column name after ':'.")

    def __bool__(self) -> bool:
        return bool(self.kinds or self.columns)

    def __contains__(self, finding: DriftFinding) -> bool:
        return finding.kind in self.kinds or (finding.kind, finding.column) in self.columns

    def check_used(self, *reports: DriftReport) -> None:
        """A column named in ``accept`` must have that finding: a typo must not pass quietly."""
        present = {(f.kind, str(f.column)) for r in reports for f in r.findings if f.column is not None}
        unused = sorted(f"{k}:{c}" for k, c in self.columns - present)
        if unused:
            found = sorted({f"{k}:{c}" for k, c in present if k in ACCEPTABLE})
            raise CleanFrameError(
                f"Nothing to accept for {', '.join(unused)}. Findings in this file: "
                f"{', '.join(found) or 'none'}."
            )


def _apply_renames(report: DriftReport, renames: Mapping[str, str] | None) -> DriftReport:
    """A copy of ``report`` where the caller's ``{old: new}`` pairs are certain renames."""
    out = DriftReport(findings=list(report.findings), source=report.source)
    if not renames:
        return out
    if not isinstance(renames, Mapping):
        raise CleanFrameError("renames must be a mapping of old column name to new column name.")
    guessed = {f.evidence["source"]: f.column for f in report.by_kind("renamed_column")}
    missing = {f.column for f in report.by_kind("missing_column")} | set(guessed)
    new = {f.column for f in report.by_kind("new_column")} | set(guessed.values())
    pairs = {str(old): str(target) for old, target in renames.items()}
    for old, target in pairs.items():
        if old not in missing:
            raise CleanFrameError(
                f"Cannot rename {old!r}: it is not missing from this file. "
                f"Missing: {sorted(str(c) for c in missing) or 'none'}."
            )
        if target not in new:
            raise CleanFrameError(
                f"Cannot rename {old!r} to {target!r}: {target!r} is not a new column in this "
                f"file. New: {sorted(str(c) for c in new) or 'none'}."
            )
    if len(set(pairs.values())) != len(pairs):
        raise CleanFrameError("Two columns cannot be renamed to the same new column.")

    kept: list[DriftFinding] = []
    for f in out.findings:
        if f.kind in ("missing_column", "new_column") and (f.column in pairs or f.column in pairs.values()):
            continue
        if f.kind == "renamed_column" and (
            f.evidence["source"] in pairs or f.column in pairs.values()
        ):
            # The caller's pairing replaces the guess. Its other half is now unexplained.
            if f.evidence["source"] not in pairs:
                kept.append(DriftFinding("missing_column", f"{f.evidence['source']!r} is missing",
                                         column=f.evidence["source"]))
            if f.column not in pairs.values():
                kept.append(DriftFinding("new_column", f"{f.column!r} is new", column=f.column))
            continue
        kept.append(f)
    kept += [
        DriftFinding("renamed_column", f"{old!r} is now {target!r}", column=target,
                     evidence={"source": old})
        for old, target in pairs.items()
    ]
    out.findings = kept
    return out


def _emitted(col: ColumnRecipe) -> list[tuple[Op, str, str]]:
    """``(op, parameter, name)`` for every extra column the ops of ``col`` create."""
    out = []
    for op in col.ops:
        if op.name == "extract_currency":
            out.append((op, "to", str(op.params.get("to") or f"{col.source}_currency")))
        elif op.name == "normalize_unit" and op.params.get("emit_unit_column"):
            name = op.params["emit_unit_column"]
            out.append((op, "emit_unit_column", name if isinstance(name, str) else f"{col.source}_unit"))
    return out


def _output_names(recipe: Recipe, columns: Iterable[str]) -> set[str]:
    names = {col.output_name if (col := recipe.column(c)) else c for c in columns}
    return names | {name for col in recipe.columns for _, _, name in _emitted(col)}


def _free(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    n = 2
    while f"{name}_{n}" in taken:
        n += 1
    return f"{name}_{n}"


def _add_columns(recipe: Recipe, df: pd.DataFrame, new: list[str], existing: list[str]) -> list[str]:
    """Plan ``new`` on their own with the rules and append them. No model is called."""
    from .planner import plan_recipe

    try:
        mode = Mode.coerce(str(recipe.meta.get("mode") or Mode.REVIEW.value))
    except CleanFrameError:
        mode = Mode.REVIEW
    planned = plan_recipe(df[new], mode=mode)
    taken = _output_names(recipe, existing)
    changes = []
    for source in new:
        col = planned.column(source) or ColumnRecipe(source=source)
        planned_name = col.output_name
        name = _free(planned_name, taken)
        taken.add(name)
        col.rename_to = name if name != source else None
        for op, param, emitted in _emitted(col):
            op.params[param] = _free(emitted, taken)
            taken.add(op.params[param])
        if col.ops or col.rename_to or col.currency:
            recipe.columns.append(col)
        for rule in planned.validations:
            if rule.column == planned_name:
                rule.column = name
                recipe.validations.append(rule)
        steps = ", ".join(op.name for op in col.ops) or "no cleaning needed"
        changes.append(f"added new column {source!r} as {name!r} ({steps})")
    return changes


def _remove_column(recipe: Recipe, source: str) -> tuple[bool, str]:
    """Drop ``source`` and what refers to it, unless that would change what other rows mean."""
    col = recipe.column(source) or ColumnRecipe(source=source)
    outputs = {col.output_name, *(name for _, _, name in _emitted(col))}
    for op in recipe.frame_ops:
        used = outputs & set(op.params.get("subset") or ())
        if used:
            # One key fewer makes different rows look like duplicates, and drops them.
            return False, (
                f"kept {source!r}: {op.name} identifies duplicates by {sorted(used)}. Edit the "
                "recipe's dedup keys first"
            )
    required = [r for r in recipe.validations if r.column in outputs and r.require_column]
    if required:
        return False, (
            f"kept {source!r}: the schema requires it (require_column on {required[0].check!r}). "
            "Remove that rule first if the column is really optional"
        )
    dropped = [f"{r.column}:{r.check}" for r in recipe.validations if r.column in outputs]
    recipe.validations = [r for r in recipe.validations if r.column not in outputs]
    recipe.columns = [c for c in recipe.columns if c.source != source]
    for op in recipe.frame_ops:
        if op.name == "drop_columns":
            op.params["columns"] = [c for c in op.params.get("columns") or [] if c not in outputs]
    recipe.frame_ops = [
        op for op in recipe.frame_ops if op.name != "drop_columns" or op.params.get("columns")
    ]
    detail = f" and its validation(s) {', '.join(dropped)}" if dropped else ""
    return True, f"removed missing column {source!r}{detail}"


def _repoint(patched: Recipe, report: DriftReport, changes: list[str]) -> dict[str, str]:
    """Point renamed columns at their new header, keeping the output name and rules."""
    replacements: dict[str, str] = {}
    for finding in report.by_kind("renamed_column"):
        new_col = finding.column
        if new_col is None:
            continue
        old_col = finding.evidence["source"]
        col = patched.column(old_col)
        if col is None:
            col = ColumnRecipe(source=old_col)
            patched.columns.append(col)
        output = col.output_name
        for op in col.ops:
            if op.name == "extract_currency" and not op.params.get("to"):
                op.params["to"] = f"{old_col}_currency"
        col.source = new_col
        col.rename_to = output if output != new_col else None
        replacements[old_col] = new_col
        changes.append(f"repointed {old_col!r} → {new_col!r}")
    return replacements


def _extend_date_formats(
    patched: Recipe, report: DriftReport, df: pd.DataFrame, changes: list[str]
) -> None:
    """Teach ``parse_date`` the formats of values it cannot parse today."""
    from ._util import sample_non_null
    from .detectors.dates import _infer_formats
    from .ops import parse_dates_to_datetime

    for finding in report.by_kind("format_drift"):
        src = finding.column
        column = patched.column(src) if src is not None else None
        if column is None or src not in df.columns:
            continue
        for op in column.ops:
            if op.name != "parse_date":
                continue
            existing = list(op.params.get("formats") or [])
            # Learn formats only from the values the recipe cannot parse *today*.
            # Inferring from the whole column would also "learn" a competing reading
            # of values that already parse (03/03/2026 -> %m/%d/%Y) and break them.
            values = [str(v) for v in sample_non_null(df[src])]
            parsed = parse_dates_to_datetime(
                pd.Series(values, dtype="object"),
                existing,
                dayfirst=bool(op.params.get("dayfirst", False)),
                yearfirst=bool(op.params.get("yearfirst", False)),
            )
            unmatched = [v for v, ok in zip(values, parsed.notna().tolist(), strict=True) if not ok]
            new_formats, unparsed = _infer_formats(unmatched, op.params.get("dayfirst"))
            added = [f for f in new_formats if f not in existing]
            if added:
                op.params["formats"] = existing + added
                changes.append(f"added date format(s) {added} to {src!r}")
            if unparsed or (unmatched and not added):
                changes.append(
                    f"could not infer a date format for {unparsed or len(unmatched)} value(s) "
                    f"in {src!r} (e.g. {unmatched[0]!r}); add one by hand"
                )


def _merge_fingerprint(old: dict, df: pd.DataFrame) -> dict:
    """This file's fingerprint, keeping what the recipe already expected per column."""
    fresh = fingerprint_dataframe(df)
    dtypes = old.get("dtypes") or {}
    fresh["dtypes"] = {c: dtypes.get(c, now) for c, now in fresh["dtypes"].items()}
    shares = old.get(NULL_SHARE_KEY)
    if isinstance(shares, dict):
        known = set(dtypes)
        fresh[NULL_SHARE_KEY] = {
            c: s
            for c in fresh["column_names"]
            if (s := shares.get(c) if c in known else fresh[NULL_SHARE_KEY].get(c))
        }
    return {**old, **fresh}


def patch_recipe(
    recipe: Recipe,
    report: DriftReport,
    df: pd.DataFrame,
    *,
    accept: Acceptance | None = None,
    renames: Mapping[str, str] | None = None,
) -> Recipe:
    """Return a copy of ``recipe`` patched for the findings in ``report``."""
    accept = accept or Acceptance(None)
    patched = deepcopy(recipe)
    changes: list[str] = []
    fp = patched.source_fingerprint or {}

    before = _apply_renames(report, renames)
    # Keep the output schema stable, including references in validations and frame ops.
    replacements = _repoint(patched, before, changes)
    if replacements and fp:
        if patched.read and "columns" in patched.read:
            patched.read["columns"] = [replacements.get(c, c) for c in patched.read["columns"]]
        # Carry the old expectations across the header change. Learning them from
        # the new batch here would also approve unrelated drift.
        fp["column_names"] = [replacements.get(c, c) for c in fp.get("column_names") or []]
        for key in ("dtypes", UNPARSED_DATES_KEY, NULL_SHARE_KEY):
            if key in fp:
                fp[key] = {replacements.get(c, c): v for c, v in fp[key].items()}
        report = detect_drift(df, patched)
    accept.check_used(before, report)

    _extend_date_formats(patched, report, df, changes)
    if accept and fp:
        _accept(patched, fp, report, df, accept, changes)

    remaining = detect_drift(df, patched)
    if remaining.has_drift:
        patched.meta["unresolved_drift"] = [
            {"kind": f.kind, "column": f.column}
            for f in remaining.findings if f.severity.rank >= Severity.WARNING.rank
        ]
    else:
        patched.meta.pop("unresolved_drift", None)
        patched.source_fingerprint = _merge_fingerprint(fp, df)
    patched.stamp_meta(patched_for_drift=changes or "no automatic patch applied")
    return patched


def _accept(
    patched: Recipe, fp: dict, report: DriftReport, df: pd.DataFrame, accept: Acceptance,
    changes: list[str],
) -> None:
    """Apply the accepted findings to the recipe and to those columns' expectations."""
    accepted: dict[str, list[DriftFinding]] = {}
    for finding in report.findings:
        if finding.column is not None and finding in accept:
            accepted.setdefault(finding.kind, []).append(finding)

    names = list(fp.get("column_names") or [])
    fp["column_names"] = names
    dtypes = fp.setdefault("dtypes", {})
    shares_now = null_shares({str(c): blank_count(df[c]) for c in df.columns}, len(df))
    projected = (patched.read or {}).get("columns")

    for finding in accepted.get("missing_column", []):
        source = str(finding.column)
        removed, note = _remove_column(patched, source)
        changes.append(note)
        if not removed:
            continue
        names.remove(source)
        for key in ("dtypes", UNPARSED_DATES_KEY, NULL_SHARE_KEY):
            if isinstance(fp.get(key), dict):
                fp[key].pop(source, None)
        if projected is not None:
            projected = [c for c in projected if c != source]

    new = [str(f.column) for f in accepted.get("new_column", [])]
    if new:
        changes += _add_columns(patched, df, new, list(names))
        for source in new:
            names.append(source)
            dtypes[source] = str(df[source].dtype)
            if source in shares_now and isinstance(fp.get(NULL_SHARE_KEY), dict):
                fp[NULL_SHARE_KEY][source] = shares_now[source]
        if projected is not None:
            projected = [*projected, *(c for c in new if c not in projected)]
        learn_unparsed_dates(df, patched, set(new))
    if patched.read is not None and projected is not None:
        patched.read["columns"] = projected

    for finding in accepted.get("dtype_change", []):
        source = str(finding.column)
        dtypes[source] = str(df[source].dtype)
        changes.append(
            f"recorded the new type of {source!r} ({finding.evidence['was']} → {finding.evidence['now']})"
        )
        if isinstance(fp.get(NULL_SHARE_KEY), dict) and source in shares_now:
            # The blanks are often why the type changed.
            fp[NULL_SHARE_KEY][source] = max(fp[NULL_SHARE_KEY].get(source, 0.0), shares_now[source])

    for finding in accepted.get("blank_column", []):
        source = str(finding.column)
        # Not 1.0: the column's type and values are still what the recipe expects when it
        # is filled again next month.
        fp[NULL_SHARE_KEY][source] = max(fp[NULL_SHARE_KEY].get(source, 0.0), 0.9999)
        changes.append(f"recorded that {source!r} may be entirely blank")

    kinds_only = "null_rate_change" in accept.kinds
    if kinds_only and not isinstance(fp.get(NULL_SHARE_KEY), dict):
        fp[NULL_SHARE_KEY] = {c: s for c, s in shares_now.items() if c in dtypes}
        changes.append("recorded this file's share of blanks per column")
    for finding in accepted.get("null_rate_change", []):
        source = str(finding.column)
        fp[NULL_SHARE_KEY][source] = shares_now[source]
        changes.append(f"recorded {shares_now[source]:.0%} blank as normal for {source!r}")

    dates = {str(f.column) for f in accepted.get("format_drift", [])}
    if dates:
        learn_unparsed_dates(df, patched, dates)
        changes.append(f"recorded the unparsed date shapes of {sorted(dates)} as known")

    for finding in accepted.get("unmapped_spelling", []):
        col = patched.column(str(finding.column))
        if col is None:
            continue
        op = next(op for op in col.ops if op.name == "normalize_values")
        op.params["map"] = dict(sorted({**(op.params.get("map") or {}), **finding.evidence["mapping"]}.items(), key=_by_text))
        pairs = ", ".join(f"{k!r} → {v!r}" for k, v in finding.evidence["mapping"].items())
        changes.append(f"mapped new spelling(s) in {finding.column!r}: {pairs}")


def _by_text(item: tuple[Any, Any]) -> str:
    return str(item[0])


__all__ = ["ACCEPTABLE", "Acceptance", "patch_recipe"]
