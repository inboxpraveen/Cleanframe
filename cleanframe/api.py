"""The high-level API: ``clean``, ``report``, ``apply_recipe``, ``suggest_update``.

These stitch the pipeline stages (profile → detect → plan → execute) into the few
calls most users ever touch. Every function accepts either a DataFrame or a path,
and returns rich result objects rather than bare frames so the recipe, diff, and
report are always one attribute away.
"""

from __future__ import annotations

import difflib
import logging
import warnings
from copy import deepcopy
from pathlib import Path
from typing import Any

import pandas as pd

from .dataio import read_frame
from .detectors import run_detectors
from .drift import DriftReport, detect_drift, learn_unparsed_dates
from .errors import CleanFrameError, CleanFrameWarning, DriftError
from .executor import ExecutionResult, execute
from .gates import QualityGate
from .issues import Issues
from .planner import Planner, RulesPlanner, plan_recipe
from .profile import profile_dataframe
from .quality import quality_score
from .recipe import ColumnRecipe, Recipe
from .result import CleanResult, Report, build_profile_report_object
from .schema import Schema
from .schema import infer_schema as _infer_schema
from .types import Mode, Severity


# ---------------------------------------------------------------------------
# input coercion
# ---------------------------------------------------------------------------
def _read_binding(sheet, columns, nrows, skiprows, header_row=None) -> dict[str, Any]:  # noqa: D401
    """Collect the non-default read/selection options into a dict (empty if none).

    ``header_row`` is also recorded as ``blank_lines`` (lines above the header) so the
    streaming reader, which only knows ``blank_lines``, skips the same lines.
    """
    binding = {
        "sheet": sheet, "columns": columns, "nrows": nrows, "skiprows": skiprows,
        "header_row": header_row,
    }
    out = {k: v for k, v in binding.items() if v is not None}
    if header_row:
        out["blank_lines"] = header_row
    return out


def _read_input(
    data, source, *, sheet, columns, nrows, skiprows, correct_format, text=False,
    sep=None, encoding=None, warn=False, header_row=None, head_only=False,
) -> tuple[pd.DataFrame, str | None, dict[str, Any], list[str]]:
    """Read ``data`` with optional CSV format auto-correction.

    Returns ``(df, source, read_binding, notes)`` where ``read_binding`` is the full
    selection+format binding to record in a recipe's ``read:`` section.
    """
    fmt_kwargs: dict[str, Any] = {}
    notes: list[str] = []
    if correct_format and isinstance(data, (str, Path)):
        from .readfix import detect_csv_options, is_csv_family

        # Only sniff a file that is actually there: read_frame owns the
        # missing-file / directory / empty-file messages.
        if is_csv_family(data) and Path(data).is_file() and Path(data).stat().st_size:
            # raises on an ambiguous delimiter or a multi-byte-looking file, unless the
            # caller already named the sep/encoding.
            _opts, report_ = detect_csv_options(
                data, encoding=encoding, sep=sep, header_row=header_row
            )
            fmt_kwargs = report_.as_read_binding()  # {encoding?, sep?, blank_lines?}
            notes = report_.notes
            if warn and notes:
                warnings.warn(
                    "CleanFrame: read-time format correction — " + "; ".join(notes),
                    CleanFrameWarning,
                    stacklevel=3,
                )
    # An explicit sep/encoding always wins over what detection guessed.
    fmt_kwargs.update({k: v for k, v in (("sep", sep), ("encoding", encoding)) if v is not None})
    extra = {"_head_only": True} if head_only and isinstance(data, (str, Path)) else {}
    df, source = _as_frame(
        data, source, sheet=sheet, columns=columns, nrows=nrows, skiprows=skiprows,
        header_row=header_row, text=text, **fmt_kwargs, **extra,
    )
    if correct_format and not text and isinstance(data, (str, Path)):
        from ._formats import format_suffix
        from .dataio import _TYPED_SUFFIXES, inference_losses

        if Path(data).is_file() and format_suffix(data) not in _TYPED_SUFFIXES:
            losses = inference_losses(
                data, df, sheet=sheet, columns=columns, skiprows=skiprows,
                header_row=header_row, **fmt_kwargs,
            )
            if losses:
                detail = "; ".join(f"{col}: {why}" for col, why in sorted(losses.items()))
                notes = [*notes, f"type inference changed values on read — {detail}"]
                if warn:
                    warnings.warn(
                        "CleanFrame: pandas type inference changed values while reading "
                        f"({detail}). Pass text=True to read every field verbatim.",
                        CleanFrameWarning,
                        stacklevel=3,
                    )
    binding = _read_binding(sheet, columns, nrows, skiprows, header_row)
    if text:
        binding["text"] = True
    binding.update(fmt_kwargs)
    return df, source, binding, notes


def _as_frame(
    data: pd.DataFrame | str | Path,
    source: str | None,
    *,
    sheet=None,
    columns=None,
    nrows=None,
    skiprows=None,
    header_row=None,
    text: bool = False,
    **read_kwargs,
) -> tuple[pd.DataFrame, str | None]:
    from ._util import ensure_string_columns

    if isinstance(data, pd.DataFrame):
        if (
            sheet is not None or nrows is not None or skiprows is not None
            or header_row is not None
        ):
            raise CleanFrameError(
                "sheet=/nrows=/skiprows=/header_row= selection applies to file inputs only, "
                "not an in-memory DataFrame. Slice the DataFrame yourself first."
            )
        df = data
        if columns is not None:  # a column projection is well-defined on a DataFrame
            missing = [c for c in columns if c not in df.columns]
            if missing:
                raise CleanFrameError(
                    f"Requested column(s) not found: {missing}. "
                    f"Available: {list(df.columns)}."
                )
            df = df[list(columns)]
        return ensure_string_columns(df), source  # read_kwargs (encoding/sep) are file-only
    if isinstance(data, (str, Path)):
        df = read_frame(
            data, sheet=sheet, columns=columns, nrows=nrows, skiprows=skiprows,
            header_row=header_row, text=text, **read_kwargs,
        )
        return ensure_string_columns(df), source or str(data)
    raise CleanFrameError(f"Expected a DataFrame or file path, got {type(data).__name__}.")


def _restore_index(result: ExecutionResult, index: pd.Index) -> None:
    """Give the cleaned and quarantined rows the labels they had in the caller's frame.

    ``execute`` works on positional row ids 0..n-1 (the ids the diff reports), which
    would drop a caller's index: after ``df.set_index("order_id")`` the ids themselves.
    Rows are matched by position, never by label, so duplicate labels are safe.
    """
    if isinstance(index, pd.RangeIndex) and index.equals(pd.RangeIndex(len(index))) and index.name is None:
        return  # the labels already are the positions
    for name in ("dataframe", "quarantine"):
        frame = getattr(result, name)
        rows = frame.index
        if name == "quarantine" and frame.empty and not len(frame.columns):
            continue  # nothing was quarantined: a bare empty frame
        if not pd.api.types.is_integer_dtype(rows.dtype) or (
            len(rows) and (rows.min() < 0 or rows.max() >= len(index))
        ):
            continue  # a custom frame op made its own rows; their labels are its own
        frame = frame.copy(deep=False)
        frame.index = index.take(rows)
        setattr(result, name, frame)


def _resolve_schema(schema: Any) -> Schema | None:
    if schema is None or isinstance(schema, Schema):
        return schema
    if isinstance(schema, (str, Path)):
        return Schema.load(schema)
    if isinstance(schema, dict):
        return Schema.from_dict(schema)
    raise CleanFrameError(f"Unsupported schema type: {type(schema).__name__}.")


def _resolve_recipe(recipe: Any) -> Recipe:
    if isinstance(recipe, Recipe):
        return recipe
    if isinstance(recipe, (str, Path)):
        return Recipe.load(recipe)
    if isinstance(recipe, dict):
        return Recipe.from_dict(recipe)
    raise CleanFrameError(f"Unsupported recipe type: {type(recipe).__name__}.")


def _resolve_planner(
    planner: Planner | None,
    llm: Any,
    llm_exposure: str,
    max_tokens_budget: int | None,
    llm_fallback: bool = True,
) -> Planner:
    if planner is not None:
        if not hasattr(planner, "plan"):
            raise CleanFrameError(
                f"planner must have a .plan() method, got {type(planner).__name__}."
            )
        return planner
    from .llm import coerce_exposure
    from .types import LLMExposure

    exposure = coerce_exposure(llm_exposure)  # a typo must fail even with llm=None
    if llm is None:
        if max_tokens_budget is not None:
            warnings.warn(
                "CleanFrame: max_tokens_budget was ignored because no llm= was given; "
                "planning used the deterministic rules planner, which makes no LLM calls.",
                CleanFrameWarning,
                stacklevel=3,
            )
        return RulesPlanner()

    if exposure is LLMExposure.NONE:
        # "none" means nothing leaves the machine, so there is no request to make.
        warnings.warn(
            "CleanFrame: llm_exposure='none' keeps everything local, so the LLM was not "
            "called — planning with deterministic rules instead.",
            CleanFrameWarning,
            stacklevel=3,
        )
        return RulesPlanner()
    from .llm import LLMPlanner, get_client

    if isinstance(llm, str):
        client = get_client(llm)
    elif hasattr(llm, "complete"):
        client = llm
    else:
        raise CleanFrameError(
            "llm must be a 'provider/model' string or an object with a .complete() method."
        )
    return LLMPlanner(
        client,
        exposure=exposure,
        max_tokens_budget=max_tokens_budget,
        fallback="rules" if llm_fallback else None,
    )


_ON_DRIFT = ("error", "warn", "ignore")


def _check_on_drift(on_drift: Any) -> str:
    if on_drift not in _ON_DRIFT:
        raise CleanFrameError(
            f"on_drift must be one of {list(_ON_DRIFT)}, got {on_drift!r}. A typo here "
            "would silently disable the drift guard."
        )
    return on_drift

logger = logging.getLogger(__name__)


def _check_options(options: Any) -> dict[str, Any]:
    if options is None:
        return {}
    if not isinstance(options, dict):
        raise CleanFrameError(
            f"options must be a mapping of detector knobs, got {type(options).__name__}."
        )
    cap = options.get("max_diff_changes", 0)
    if cap is not None and (not isinstance(cap, int) or isinstance(cap, bool) or cap < 0):
        raise CleanFrameError(
            f"options['max_diff_changes'] must be a non-negative int or None, got {cap!r}."
        )
    unknown = sorted(str(k) for k in options if k not in _KNOWN_OPTIONS)
    if unknown:
        hints = []
        for key in unknown:
            close = difflib.get_close_matches(key, sorted(_KNOWN_OPTIONS), n=1, cutoff=0.6)
            hints.append(f"{key!r}" + (f" (did you mean {close[0]!r}?)" if close else ""))
        warnings.warn(
            f"CleanFrame: unknown option(s) {', '.join(hints)} were ignored unless a custom "
            f"detector reads them. Built-in options: {sorted(_KNOWN_OPTIONS)}.",
            CleanFrameWarning,
            stacklevel=3,
        )
    return dict(options)


#: Options the built-in planner and detectors read. Custom detectors may read others.
_KNOWN_OPTIONS = frozenset(
    {"max_diff_changes", "rename_columns", "category_map", "phone_country_code", "region", "dayfirst"}
)


# ---------------------------------------------------------------------------
# clean
# ---------------------------------------------------------------------------
def clean(
    data: pd.DataFrame | str | Path,
    *,
    target_schema: Any = None,
    schema: Any = None,
    llm: Any = None,
    mode: Mode | str = Mode.REVIEW,
    options: dict[str, Any] | None = None,
    planner: Planner | None = None,
    max_tokens_budget: int | None = None,
    llm_exposure: str = "metadata",
    source: str | None = None,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
    correct_format: bool = True,
    text: bool = False,
    sep: str | None = None,
    encoding: str | None = None,
    llm_fallback: bool = True,
    decide: Any = None,
    decision_threshold: float = 0.9,
    max_decisions: int = 200,
    sample_rows: int | None = None,
) -> CleanResult:
    """Profile, plan, and clean ``data`` — the main entry point.

    ``sheet``/``columns``/``nrows``/``skiprows``/``header_row`` select part of a file
    (see :func:`read_frame`; ``header_row`` skips title rows above the header); the selection is recorded in the recipe's ``read:`` section
    so :func:`apply_recipe` re-reads the same slice. For a multi-sheet workbook, pass
    ``sheet=`` or use :func:`clean_workbook` to clean every sheet.

    ``correct_format`` (default ``True``) auto-detects a CSV-family file's encoding
    and delimiter at read time (e.g. a ``;``-separated or cp1252 file), warns, and
    pins the choice into the recipe's ``read:`` section for deterministic replay. An
    ambiguous delimiter raises rather than guessing. It also reports values that
    pandas' type inference changed while reading (a leading-zero ZIP, an ``NA``
    token); pass ``text=True`` to read every field verbatim instead.

    ``llm_fallback`` (default ``True``) keeps the documented behaviour of degrading
    to the rules planner when an LLM call fails. Pass ``False`` to make such a
    failure raise instead of quietly producing a rules-only recipe.

    A DataFrame keeps its index: every surviving and quarantined row has the label it
    came in with. The diff refers to rows by position (``df.iloc[row_id]``). The input
    frame is never modified.

    Parameters
    ----------
    data:
        A DataFrame or a path to a CSV/Excel/Parquet/JSON file.
    target_schema / schema:
        Optional target :class:`~cleanframe.schema.Schema`, path, or dict. Drives
        column mapping and validation synthesis.
    llm:
        ``None`` (rules-only, default), a ``"provider/model"`` string, or any object
        with a ``.complete()`` method. The planner receives metadata by default.
        Sample exposure can send cell values (see :mod:`cleanframe.llm`).
    mode:
        ``"review"`` (default), ``"auto"``, or ``"strict"``.
    max_tokens_budget:
        Cap on LLM planning tokens. Checked before the call (from a ~4 chars/token
        estimate) and again against the usage the provider reports, so a call that
        overshoots is rejected but may already have been billed. Ignored (with a
        warning) when no ``llm=`` is given.
    llm_exposure:
        ``"metadata"`` (default), ``"sample"`` (also sends example cell values) or
        ``"none"`` (no request at all). Validated case-insensitively on every call.
        It governs ``decide=`` too: category questions need ``"sample"``.
    decide:
        Optional decision backend that answers the judgment calls rules leave open
        (category aliases, typo merges, ambiguous null tokens, weak schema matches)
        as typed questions: ``"typesafe/jev-latest"``, ``"openrouter/typesafe/jev-1.14"``,
        ``"openrouter/liquid/d1-ultra"``,
        ``"systemone/<model>"`` (self-hosted, ``SYSTEMONE_BASE_URL``), ``"rules"``, any
        LLM spec, or an object with ``.decide()``. Accepted answers are frozen into the
        recipe as ordinary ops; replay never calls the backend. Cannot be combined
        with ``llm=`` yet. See :mod:`cleanframe.decisions`.
    decision_threshold:
        Probability an answer needs before it changes data (the mode's threshold
        applies when it is higher). Below it, answers are recorded as suggestions.
    max_decisions:
        Upper bound on questions asked, a cost and latency cap.
    sample_rows:
        Plan on the first ``sample_rows`` data rows only, to bound time and memory on
        a large file. Unlike ``nrows``, the limit is **not** recorded in the recipe,
        so :func:`apply_recipe` / :func:`stream_apply` replay every row. The returned
        frame, diff and report cover the sample. One more pass over the whole file
        (bounded memory for CSV, Parquet, Feather and JSON Lines) records the file's
        column types and row count, so a blank past the sample that turns integers into
        floats, or booleans into booleans-with-blanks, is not drift on replay. Anything
        else past the sample that the sample did not show (text in a number column, a
        new column, a new date format) raises a :class:`CleanFrameWarning` here and
        stops replay as drift.

    Returns
    -------
    CleanResult
        Cleaned dataframe plus recipe, diff, quarantine, issues, and report.
    """
    from .llm import coerce_exposure

    llm_exposure = coerce_exposure(llm_exposure).value  # fail on a typo before any work
    decision_client = None
    if decide is not None:
        if llm is not None:
            raise CleanFrameError(
                "decide= and llm= cannot be combined yet: the LLM planner writes the whole "
                "recipe and would discard the decisions. Use one of them."
            )
        if (
            isinstance(decision_threshold, bool)
            or not isinstance(decision_threshold, (int, float))
            or not 0 <= decision_threshold <= 1
        ):
            raise CleanFrameError(
                f"decision_threshold must be a number between 0 and 1, got {decision_threshold!r}."
            )
        if isinstance(max_decisions, bool) or not isinstance(max_decisions, int) or max_decisions < 0:
            raise CleanFrameError(f"max_decisions must be 0 or more, got {max_decisions!r}.")
        from .decisions import get_decision_client

        decision_client = get_decision_client(decide)  # a bad spec fails before any reading
    read_rows = nrows
    whole_frame: pd.DataFrame | None = None
    if sample_rows is not None:
        if isinstance(sample_rows, bool) or not isinstance(sample_rows, int) or sample_rows < 1:
            raise CleanFrameError(f"sample_rows must be 1 or more, got {sample_rows!r}.")
        if isinstance(data, pd.DataFrame):
            whole_frame = data
            data = data.head(sample_rows)  # nrows= is refused for in-memory frames
        else:
            read_rows = sample_rows if nrows is None else min(nrows, sample_rows)
    df, source, read_binding, read_notes = _read_input(
        data, source, sheet=sheet, columns=columns, nrows=read_rows, skiprows=skiprows,
        header_row=header_row, correct_format=correct_format, text=text, sep=sep,
        encoding=encoding, warn=True, head_only=sample_rows is not None,
    )
    if sample_rows is not None:
        # The sample bounds planning only: replay must read the rows the caller asked for.
        if nrows is None:
            read_binding.pop("nrows", None)
        else:
            read_binding["nrows"] = nrows
        replays = "every row" if nrows is None else f"the first {nrows:,} row(s), as nrows= asks"
        read_notes = [
            *read_notes,
            f"planned on the first {len(df):,} data row(s) (sample_rows={sample_rows:,}); "
            f"replay reads {replays}",
        ]
    schema_obj = _resolve_schema(target_schema if target_schema is not None else schema)
    options = _check_options(options)

    profile = profile_dataframe(df)
    issues = run_detectors(df, profile=profile, schema=schema_obj, options=options)
    # Scored from the detectors alone, so the quality score never depends on a model.
    quality = quality_score(profile, issues)
    decision_log = None
    if decision_client is not None:
        from .decisions import refine_issues

        if llm_exposure == "none":
            warnings.warn(
                "CleanFrame: llm_exposure='none' keeps everything local, so the decision "
                "backend was not called.",
                CleanFrameWarning,
                stacklevel=2,
            )
        issues, decision_log = refine_issues(
            df, profile, issues,
            client=decision_client, schema=schema_obj, mode=mode, exposure=llm_exposure,
            decision_threshold=float(decision_threshold), max_questions=max_decisions,
            options=options, fallback=llm_fallback,
        )
    the_planner = _resolve_planner(
        planner, llm, llm_exposure, max_tokens_budget, llm_fallback=llm_fallback
    )
    recipe = plan_recipe(
        df, profile=profile, issues=issues, schema=schema_obj, mode=mode, options=options,
        planner=the_planner,
    )
    # Dates the recipe already cannot parse are part of what it learned, not drift.
    learn_unparsed_dates(df, recipe)
    if decision_log is not None:
        recipe.meta["decisions"] = decision_log.to_meta()

    # Record the read/selection + format binding so `apply` re-reads identically.
    if read_binding:
        recipe.read = {**(recipe.read or {}), **read_binding}
    if sample_rows is not None:
        recipe.meta["planned_on_rows"] = int(len(df))
        whole: Path | pd.DataFrame = whole_frame if whole_frame is not None else Path(data)
        read_notes = [*read_notes, *_fingerprint_whole_file(recipe, whole)]

    from ._util import DEFAULT_MAX_DIFF_CHANGES

    max_diff = options.get("max_diff_changes", DEFAULT_MAX_DIFF_CHANGES)
    exec_result = execute(recipe, df, mode=mode, max_diff_changes=max_diff)
    _restore_index(exec_result, df.index)

    return CleanResult(
        dataframe=exec_result.dataframe,
        recipe=recipe,
        diff=exec_result.diff,
        quarantine=exec_result.quarantine,
        issues=issues,
        profile=profile,
        validation_results=exec_result.validation_results,
        quality=quality,
        source=source,
        log=[*(f"read-fix: {n}" for n in read_notes), *exec_result.log],
        decisions=decision_log,
        parse_losses=exec_result.parse_losses,
    )


#: Value kinds a column planned as each type may hold past the sample: a blank turns
#: an integer column into floats, but a 2.5 or a word is something the plan never saw.
_FITS_PLAN = {"int": {"int"}, "float": {"int", "float"}, "bool": {"bool"}}


def _whole_file_shape(recipe: Recipe, data: Path | pd.DataFrame, sampled: int | None) -> dict:
    """The whole input's types, read as replay reads it: streamed when possible."""
    from ._stream_io import CannotStream
    from ._util import ensure_string_columns
    from .fingerprint import DEFAULT_SAMPLE_ROWS, fingerprint_dataframe
    from .streaming import value_kinds, whole_file_fingerprint

    if isinstance(data, pd.DataFrame):
        df = ensure_string_columns(data)
    else:
        try:
            # Bounded memory. A fault in the data past the sample (a malformed row,
            # NUL bytes, a bad encoding) is raised from here, as planning on the
            # whole file would raise it, without reading the file into memory.
            return whole_file_fingerprint(recipe, data, head_rows=sampled)
        except CannotStream as exc:
            # Excel, a .json array, or a shape chunks cannot reproduce: read it whole.
            from ._formats import EXCEL_SUFFIXES, format_suffix

            if format_suffix(data) not in (*EXCEL_SUFFIXES, ".json"):
                warnings.warn(
                    f"CleanFrame: reading all of {Path(data).name} to record its column "
                    f"types, because a chunked pass cannot ({exc})",
                    CleanFrameWarning,
                    stacklevel=4,
                )
        # The sample read gave the file's advice (title rows, merged cells, short or
        # repeated header rows); this read is for the types only.
        df, _ = _as_frame(data, None, **(recipe.read or {}), _advice=False)
    fp = fingerprint_dataframe(df, sample_rows=sampled or DEFAULT_SAMPLE_ROWS)
    return {**fp, "kinds": {str(c): sorted(value_kinds(df[c])) for c in df.columns}}


def _fingerprint_whole_file(recipe: Recipe, path: Path | pd.DataFrame) -> list[str]:
    """Point a sample-planned recipe's fingerprint at the whole file.

    The sample can miss what only later rows show. A blank that makes an integer
    column float (or a boolean column hold blanks) is the file's own shape, so the
    fingerprint takes the whole-file type and replay does not call it drift. Values
    the sample never showed (text in a number column, a new column) are different:
    the fingerprint keeps the sample's view, a warning says so now, and replay stops
    with drift rather than turning those values into blanks.
    """
    from ._util import canonicalize_dtype

    fp = recipe.source_fingerprint
    if not fp:
        return []
    whole = _whole_file_shape(recipe, path, int(fp.get("sampled_rows") or 0) or None)
    notes: list[str] = []
    unseen: list[str] = []
    recorded = fp.setdefault("dtypes", {})
    kinds = whole.get("kinds")
    for column, now in whole["dtypes"].items():
        was = recorded.get(column)
        if was is None:
            unseen.append(f"column {column!r} first appears past the sample")
            continue
        before, after = canonicalize_dtype(was), canonicalize_dtype(now)
        if before == after:
            continue
        held = None if kinds is None else set(kinds.get(column, ()))
        fits = _FITS_PLAN.get(before)
        if held is None or (fits is not None and held <= fits):
            recorded[column] = now
            notes.append(
                f"column {column!r} reads as {now} in the whole file ({was} in the sample: "
                "blanks past the sample); the recipe records the whole-file type"
            )
        else:
            unseen.append(f"column {column!r} reads as {now} in the whole file but {was} in the sample")
    fp["row_count"] = int(whole["row_count"])
    if not unseen:
        fp["hash_sample"] = whole["hash_sample"]
    else:
        warnings.warn(
            "CleanFrame: rows past the sample hold values the sample did not show: "
            + "; ".join(unseen)
            + ". The recipe was not planned for them, so replaying it on this file stops "
            "with drift. Plan on more rows (a larger sample_rows / --sample-rows) or on the "
            "whole file.",
            CleanFrameWarning,
            stacklevel=3,
        )
        notes.extend(f"{u}; replay stops with drift" for u in unseen)
    return [f"sample: {n}" for n in notes]


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------
def report(
    data: pd.DataFrame | str | Path,
    *,
    schema: Any = None,
    options: dict[str, Any] | None = None,
    source: str | None = None,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
    correct_format: bool = True,
    text: bool = False,
    sep: str | None = None,
    encoding: str | None = None,
) -> Report:
    """Profile ``data`` and return an HTML :class:`~cleanframe.result.Report` (no changes made)."""
    df, source, _, _ = _read_input(
        data, source, sheet=sheet, columns=columns, nrows=nrows, skiprows=skiprows,
        header_row=header_row, correct_format=correct_format, text=text, sep=sep, encoding=encoding, warn=True,
    )
    schema_obj = _resolve_schema(schema)
    profile = profile_dataframe(df)
    issues = run_detectors(df, profile=profile, schema=schema_obj, options=_check_options(options))
    quality = quality_score(profile, issues)
    return build_profile_report_object(profile, issues, source=source, quality=quality)


# ---------------------------------------------------------------------------
# apply (replay)
# ---------------------------------------------------------------------------
def apply_recipe(
    data: pd.DataFrame | str | Path,
    recipe: Recipe | str | Path | dict,
    *,
    mode: Mode | str = Mode.REVIEW,
    check_drift: bool = True,
    on_drift: str = "error",
    gate: QualityGate | None = None,
    source: str | None = None,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
    text: bool = False,
    sep: str | None = None,
    encoding: str | None = None,
) -> CleanResult:
    """Replay a saved recipe on new data — deterministic, no LLM.

    If ``check_drift`` and the incoming schema drifted, ``on_drift`` decides:
    ``"error"`` (default — raise :class:`~cleanframe.errors.DriftError` so nothing
    is silently corrupted), ``"warn"`` (attach the report and warn, then continue),
    or ``"ignore"``. ``strict`` mode always raises on drift.

    An optional ``gate`` checks the completed batch and raises
    :class:`~cleanframe.QualityGateFailure` if any limit is breached.

    The selection used to plan the recipe (its ``read:`` section) is re-applied when
    ``data`` is a path, unless overridden by an explicit ``sheet``/``columns``/etc.
    """
    recipe_obj = _resolve_recipe(recipe)
    mode = Mode.coerce(mode)
    _check_on_drift(on_drift)

    # Precedence: explicit call args > recipe-recorded read binding > whole file.
    call = _read_binding(sheet, columns, nrows, skiprows, header_row)
    call.update({k: v for k, v in (("sep", sep), ("encoding", encoding)) if v is not None})
    if text:
        call["text"] = True
    effective = {**(recipe_obj.read or {}), **call}
    if isinstance(data, pd.DataFrame) and effective:
        unreplayable = {
            k for k in effective if k in ("sheet", "nrows", "skiprows", "header_row")
        }
        if unreplayable and not call:
            warnings.warn(
                f"CleanFrame: recipe's recorded read binding {sorted(unreplayable)} cannot "
                "replay against an in-memory DataFrame; ignoring it.",
                CleanFrameWarning,
                stacklevel=2,
            )
            effective = {k: v for k, v in effective.items() if k == "columns"}
    df, source = _as_frame(data, source, **effective)

    drift: DriftReport | None = None
    if check_drift and not recipe_obj.source_fingerprint:
        warnings.warn(
            "CleanFrame: recipe has no source_fingerprint — drift check skipped. "
            "Re-plan or stamp a fingerprint for production replay.",
            CleanFrameWarning,
            stacklevel=2,
        )
    if check_drift and recipe_obj.source_fingerprint:
        drift = detect_drift(df, recipe_obj, source=source)
        for finding in drift.findings:
            logger.warning("drift [%s] %s", finding.kind, finding.message)
        if drift.has_drift:
            if on_drift == "error" or mode is Mode.STRICT:
                raise DriftError(drift.render(), report=drift)
            if on_drift == "warn":
                warnings.warn("CleanFrame: " + drift.render(), CleanFrameWarning, stacklevel=2)

    exec_result = execute(recipe_obj, df, mode=mode)
    _restore_index(exec_result, df.index)
    log = list(exec_result.log)
    if drift is not None and drift.has_drift:
        log.insert(0, "drift detected: " + "; ".join(f.message for f in drift.findings))

    result = CleanResult(
        dataframe=exec_result.dataframe,
        recipe=recipe_obj,
        diff=exec_result.diff,
        quarantine=exec_result.quarantine,
        issues=Issues(),
        profile=None,
        validation_results=exec_result.validation_results,
        quality=None,
        source=source,
        log=log,
        drift=drift,
        parse_losses=exec_result.parse_losses,
    )
    if gate is not None:
        gate.check(result)
    return result


# ---------------------------------------------------------------------------
# suggest --update (drift patch)
# ---------------------------------------------------------------------------
def suggest_update(
    data: pd.DataFrame | str | Path,
    recipe: Recipe | str | Path | dict,
    *,
    out: str | Path | None = None,
    source: str | None = None,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
) -> tuple[Recipe, DriftReport]:
    """Return a recipe patched to accommodate drift in ``data``, plus the drift report.

    Applies safe, mechanical patches: repoint a renamed column to its new source,
    and teach ``parse_date`` any new date formats that appeared. Structural
    additions are reported but not auto-adopted — those are a human's call.

    The recipe's recorded ``read:`` binding (sheet, delimiter, encoding, selection)
    is re-applied, so a workbook or ``;``-separated file is read the same way it was
    planned instead of reporting every column as drifted.
    """
    original = _resolve_recipe(recipe)
    call = _read_binding(sheet, columns, nrows, skiprows, header_row)
    effective = {**(original.read or {}), **call}
    if isinstance(data, pd.DataFrame):
        effective = {k: v for k, v in effective.items() if k == "columns"}
    missing_projection: list[str] = []
    try:
        df, source = _as_frame(data, source, **effective)
    except CleanFrameError:
        selected = effective.get("columns")
        if columns is not None or not selected or not isinstance(original.source_fingerprint, dict):
            raise
        if not original.source_fingerprint.get("column_names"):
            raise
        # The fingerprint records only selected columns. An apparent replacement
        # in the full file might always have existed outside the projection.
        # Inspect headers and retain only surviving selections until a caller
        # explicitly identifies the replacement columns.
        probe: dict[str, Any] = {**effective, "columns": None}
        if isinstance(data, pd.DataFrame):
            header, source = _as_frame(data.iloc[:0], source, **probe)
        else:
            header, source = _as_frame(data, source, **{**probe, "nrows": 0})
        missing_projection = [c for c in selected if c not in header.columns]
        if not missing_projection:
            raise
        surviving = [c for c in selected if c in header.columns]
        if surviving:
            df, source = _as_frame(data, source, **{**effective, "columns": surviving})
        else:
            df = header.iloc[:, :0]
    report_ = detect_drift(df, original, source=source)
    for finding in report_.by_kind("missing_column"):
        if finding.column in missing_projection:
            finding.suggestion = (
                "Restore this projected header or specify the complete replacement projection "
                "with columns= (CLI --columns) when running suggest again."
            )
    patched = _patch_recipe_for_drift(original, report_, df)
    if out is not None:
        from ._util import check_output_target

        patched.save(check_output_target(out, data if isinstance(data, (str, Path)) else None))
    return patched, report_


def _patch_recipe_for_drift(recipe: Recipe, report: DriftReport, df: pd.DataFrame) -> Recipe:
    from ._util import sample_non_null
    from .detectors.dates import _infer_formats
    from .drift import UNPARSED_DATES_KEY
    from .fingerprint import fingerprint_dataframe
    from .ops import parse_dates_to_datetime

    patched = deepcopy(recipe)
    changes: list[str] = []

    # Keep the output schema stable, including references in validations and frame ops.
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

    # Carry the old expectations across the header change. Learning them from
    # the new batch here would also approve unrelated drift.
    fp = patched.source_fingerprint
    if replacements and fp:
        if patched.read and "columns" in patched.read:
            patched.read["columns"] = [replacements.get(c, c) for c in patched.read["columns"]]
        fp["column_names"] = [replacements.get(c, c) for c in fp["column_names"]]
        for field in ("dtypes", UNPARSED_DATES_KEY):
            if field in fp:
                fp[field] = {replacements.get(c, c): v for c, v in fp[field].items()}
        report = detect_drift(df, patched)

    # 2) new date formats -> extend the parse_date op
    for finding in report.by_kind("format_drift"):
        src = finding.column
        if src is None:
            continue
        column = next((c for c in patched.columns if c.source == src), None)
        if column is None:
            continue
        for op in column.ops:
            if op.name != "parse_date" or src not in df.columns:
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

    remaining = detect_drift(df, patched)
    if remaining.has_drift:
        patched.meta["unresolved_drift"] = [
            {"kind": f.kind, "column": f.column}
            for f in remaining.findings if f.severity.rank >= Severity.WARNING.rank
        ]
    else:
        patched.meta.pop("unresolved_drift", None)
        patched.source_fingerprint = {**(fp or {}), **fingerprint_dataframe(df)}
    patched.stamp_meta(patched_for_drift=changes or "no automatic patch applied")
    return patched


# re-export
def infer_schema(
    df: pd.DataFrame | str | Path,
    name: str | None = None,
    *,
    sheet: str | int | None = None,
    columns: list[str] | None = None,
    nrows: int | None = None,
    skiprows: int | list[int] | None = None,
    header_row: int | None = None,
    correct_format: bool = True,
    text: bool = False,
    sep: str | None = None,
    encoding: str | None = None,
) -> Schema:
    """Infer a target :class:`~cleanframe.schema.Schema` from data.

    See :func:`cleanframe.schema.infer_schema`. Like :func:`clean`, a CSV-family
    file's encoding and delimiter are detected unless ``correct_format=False``.
    """
    frame, _, _, _ = _read_input(
        df, None, sheet=sheet, columns=columns, nrows=nrows, skiprows=skiprows,
        header_row=header_row, correct_format=correct_format, text=text, sep=sep, encoding=encoding,
    )
    return _infer_schema(frame, name=name)


__all__ = ["clean", "report", "apply_recipe", "suggest_update", "infer_schema"]
