"""The ``cleanframe`` command-line interface.

Subcommands mirror the library:

* ``report FILE``            — write an HTML profiling report.
* ``clean FILE``            — plan + clean; save recipe, code, cleaned data, report.
* ``apply FILE --recipe R`` — replay a recipe (with drift check).
* ``suggest FILE --recipe R`` — show drift and optionally patch the recipe.
* ``infer-schema FILE``     — draft a target schema.
* ``detectors`` / ``ops``   — list what's available.

Exit codes: ``0`` success, ``1`` data/recipe/output error, ``2`` usage error,
``3`` stopped on schema drift, ``4`` validation failed, ``70`` internal error,
``130`` interrupted. Pass ``--debug`` (or set ``CLEANFRAME_DEBUG=1``) to print a
traceback for an internal error instead of a one-line message.

Stdout is switched to UTF-8 so currency symbols and diff glyphs render on any
terminal (notably Windows consoles).
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import sys
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ._version import __version__
from .errors import CleanFrameError, CleanFrameWarning, DriftError, OutputError, ValidationFailure
from .gates import QualityGate, QualityGateFailure

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_DRIFT = 3
EXIT_VALIDATION = 4
EXIT_INTERNAL = 70
EXIT_INTERRUPT = 130

_ISSUE_URL = "https://github.com/inboxpraveen/Cleanframe/issues"


def _reconfigure_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):  # pragma: no cover - older/odd streams
            pass


#: Machine-readable run summary, filled in by the command handlers and printed by
#: ``main`` under ``--json``. With ``--json`` stdout carries exactly one JSON object;
#: every human-readable line moves to stderr.
_RUN: dict = {}
_JSON_MODE = False


def _note(**fields) -> None:
    _RUN.update(fields)


def _drift_json(report) -> dict | None:
    if report is None:
        return None
    return {
        "has_drift": bool(report.has_drift),
        "findings": [
            {
                "kind": f.kind,
                "severity": f.severity.value,
                "column": f.column,
                "message": f.message,
                **({"sheet": f.sheet} if f.sheet is not None else {}),
            }
            for f in report.findings
        ],
    }


_ARGV: list[str] | None = None


def _json_requested() -> bool:
    argv = _ARGV if _ARGV is not None else sys.argv[1:]
    return "--json" in argv


class _CliParser(argparse.ArgumentParser):
    """argparse that, under ``--json``, still puts one JSON object on stdout for a usage error."""

    def error(self, message: str):  # type: ignore[override]
        if _json_requested():
            print(
                json.dumps(
                    {
                        "cleanframe_version": __version__,
                        "command": None,
                        "status": "usage_error",
                        "exit_code": EXIT_USAGE,
                        "error": {"type": "UsageError", "message": message},
                        "warnings": [],
                    },
                    indent=2,
                )
            )
        super().error(message)


class _PipeGuard:
    """stdout or stderr, dropping what is written once the reader has gone.

    ``cleanframe apply ... | head`` closes the pipe early. That must not stop the run
    half way, nor replace the exit code a pipeline depends on.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    def _attempt(self, action: Callable[..., Any], *args: Any) -> None:
        if self._closed:
            return
        try:
            action(*args)
        except BrokenPipeError:
            self._closed = True
        except OSError as exc:
            # Windows reports a closed pipe as an invalid argument.
            if os.name != "nt" or exc.errno != errno.EINVAL:
                raise
            self._closed = True

    def write(self, text: str) -> int:
        self._attempt(self._stream.write, text)
        return len(text)

    def flush(self) -> None:
        self._attempt(self._stream.flush)

    def release(self) -> Any:
        """The stream itself, safe for the interpreter to flush when it exits."""
        self.flush()
        if self._closed:
            with contextlib.suppress(OSError, ValueError, AttributeError):
                sink = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(sink, self._stream.fileno())
                finally:
                    os.close(sink)
        return self._stream


@contextlib.contextmanager
def _guarded_pipes() -> Iterator[Callable[[], None]]:
    """Guard stdout and stderr for one run; yields a function that ends it early."""
    guards = {
        name: _PipeGuard(getattr(sys, name)) for name in ("stdout", "stderr")
        if getattr(sys, name) is not None
    }

    def release() -> None:
        for name, guard in guards.items():
            if getattr(sys, name) is guard:
                setattr(sys, name, guard.release())

    for name, guard in guards.items():
        setattr(sys, name, guard)
    try:
        yield release
    finally:
        release()


def _emit(text: str, *, stream=None) -> None:
    """Print a line, degrading gracefully on a console that cannot encode it."""
    target = stream or (sys.stderr if _JSON_MODE else sys.stdout)
    try:
        print(text, file=target)
    except UnicodeEncodeError:  # pragma: no cover - depends on console codepage
        encoding = getattr(target, "encoding", None) or "ascii"
        print(text.encode(encoding, "replace").decode(encoding, "replace"), file=target)


def _install_warning_format() -> None:
    """Show advisories as one readable line instead of a file path and source echo."""

    def show(message, category, filename, lineno, file=None, line=None):  # noqa: ANN001
        text = str(message)
        if text.startswith("CleanFrame:"):
            text = text[len("CleanFrame:") :].strip()
        elif not issubclass(category, CleanFrameWarning):
            text = f"{category.__name__}: {text}"
        _RUN.setdefault("warnings", []).append(text)
        _emit(f"⚠ {text}", stream=file or sys.stderr)

    warnings.showwarning = show


def _debug_enabled(args: argparse.Namespace | None = None) -> bool:
    if args is not None and getattr(args, "debug", False):
        return True
    return os.environ.get("CLEANFRAME_DEBUG", "").strip() not in ("", "0", "false", "False")


# ---------------------------------------------------------------------------
# argument helpers
# ---------------------------------------------------------------------------
def _nonneg_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return value


def _skiprows_arg(text: str) -> int | list[int]:
    """``N`` skips the first N data rows; ``3,17,40`` skips those (1-based) data rows."""
    if "," not in text:
        return _nonneg_int(text)
    rows = []
    for part in text.split(","):
        if not part.strip():
            continue
        row = _nonneg_int(part.strip())
        if row < 1:
            raise argparse.ArgumentTypeError(f"data-row numbers start at 1, got {row}")
        rows.append(row)
    if not rows:
        raise argparse.ArgumentTypeError(f"expected row numbers, got {text!r}")
    return rows


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a whole number, got {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, got {value}")
    return value


def _probability(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number between 0 and 1, got {text!r}") from None
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError(f"must be between 0 and 1, got {value}")
    return value


def _default_out(file: str, suffix: str) -> Path:
    """``orders.csv`` -> ``orders.clean.csv``; a compression suffix is dropped too."""
    from ._formats import COMPRESSIONS

    path = Path(file)
    if path.suffix.lower() in COMPRESSIONS:
        path = path.with_suffix("")
    return path.with_suffix(suffix)


def _add_selection_args(parser: argparse.ArgumentParser, *, sheet: bool = True) -> None:
    if sheet:
        parser.add_argument(
            "--sheet",
            help="Excel sheet name, or #N for a 0-based index (e.g. --sheet '#0')",
        )
    parser.add_argument("--columns", help="comma-separated column subset to read")
    parser.add_argument("--nrows", type=_nonneg_int, help="read only the first N data rows")
    parser.add_argument(
        "--skiprows",
        type=_skiprows_arg,
        help="skip the first N data rows, or a comma-separated list of 1-based data rows "
        "(e.g. 81,162); the header row is always kept",
    )
    parser.add_argument(
        "--header-row",
        type=_nonneg_int,
        dest="header_row",
        help="0-based line the header is on, when title rows sit above it",
    )


def _add_read_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--sep", help="field delimiter, overriding auto-detection")
    parser.add_argument("--encoding", help="file encoding, overriding auto-detection")
    parser.add_argument(
        "--text",
        action="store_true",
        help="read every field verbatim (keeps leading zeros, 'NA' text and 1e5 exact)",
    )
    parser.add_argument(
        "--no-correct", action="store_true", help="disable read-time format auto-detection"
    )


def _selection_kwargs(args: argparse.Namespace) -> dict:
    out: dict = {}
    sheet = getattr(args, "sheet", None)
    if sheet is not None:
        # Digits alone are sheet *names* (e.g. "2024"). Use "#0" / "#1" for indices.
        if sheet.startswith("#") and sheet[1:].lstrip("-").isdigit():
            out["sheet"] = int(sheet[1:])
        else:
            out["sheet"] = sheet
    cols = getattr(args, "columns", None)
    if cols:
        out["columns"] = [c.strip() for c in cols.split(",") if c.strip()]
    for name in ("nrows", "skiprows", "header_row"):
        if getattr(args, name, None) is not None:
            out[name] = getattr(args, name)
    return out


def _read_kwargs(args: argparse.Namespace) -> dict:
    out: dict = {}
    if getattr(args, "sep", None):
        out["sep"] = args.sep
    if getattr(args, "encoding", None):
        out["encoding"] = args.encoding
    if getattr(args, "text", False):
        out["text"] = True
    if hasattr(args, "no_correct"):
        out["correct_format"] = not args.no_correct
    return out


def _print_log(args: argparse.Namespace, log: list[str]) -> None:
    if getattr(args, "verbose", False) and log:
        _emit("")
        for line in log:
            _emit(f"  · {line}")


def _reserve_outputs(args: argparse.Namespace, *attrs: str) -> None:
    """Validate output paths up front so a bad one fails before any work is done."""
    from ._util import check_output_target
    from .dataio import check_write_format

    claimed = {}
    for name in ("recipe", "schema"):
        if name not in attrs and getattr(args, name, None):
            claimed[Path(getattr(args, name)).resolve()] = name
    for attr in attrs:
        target = getattr(args, attr, None)
        if target:
            if attr in ("out", "quarantine"):
                check_write_format(target)
            path = check_output_target(
                target, args.file, overwrite=getattr(args, "overwrite", False)
            ).resolve()
            if path in claimed:
                raise OutputError(
                    f"--{attr} and --{claimed[path]} must use different paths. Both refer to {path}."
                )
            claimed[path] = attr


def _guard_recipe_overwrite(path: Path, new_yaml: str | None, args: argparse.Namespace) -> None:
    """Refuse to replace a recipe that differs from the one just planned.

    A recipe is the durable, reviewed artifact - often hand-edited and committed. A
    re-run over unchanged input regenerates the same bytes and is allowed; anything
    else needs ``--overwrite`` so an edit is never lost silently.
    """
    from .errors import OutputError

    if getattr(args, "overwrite", False) or not path.exists() or new_yaml is None:
        return
    try:
        existing = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        existing = None
    if existing != new_yaml:
        raise OutputError(
            f"{path} already exists and differs from the recipe just planned (a hand-edited "
            "or older recipe?). Pass --overwrite to replace it, or --recipe to write elsewhere."
        )


def _load_cli_plugins(args: argparse.Namespace) -> None:
    """Import ``--plugin`` modules, and installed entry-point/env plugins unless disabled."""
    from .plugins import load_plugins

    load_plugins(
        getattr(args, "plugin", None) or (),
        discover=not getattr(args, "no_plugins", False),
    )


def _reject_unsupported(mode: str, args: argparse.Namespace, names: dict[str, str]) -> None:
    """Fail loudly for flags that would otherwise be silently ignored."""
    given = [flag for attr, flag in names.items() if getattr(args, attr, None)]
    if given:
        raise CleanFrameError(
            f"{', '.join(given)} {'is' if len(given) == 1 else 'are'} not supported in "
            f"{mode}. Re-run without {'it' if len(given) == 1 else 'them'}."
        )


# ---------------------------------------------------------------------------
# command handlers
# ---------------------------------------------------------------------------
def _cmd_report(args: argparse.Namespace) -> int:
    from . import report as _report
    from ._util import check_output_target

    rep = _report(args.file, schema=args.schema, **_selection_kwargs(args), **_read_kwargs(args))
    out = Path(args.out) if args.out else _default_out(args.file, ".report.html")
    rep.save(check_output_target(out, args.file))
    _emit(f"✓ Report written to {out}")
    q = rep.quality
    _note(outputs={"report": str(out)})
    if q:
        _note(quality={"score": q.score, "grade": q.grade, "label": q.label})
    if q:
        _emit(f"  Quality score: {q.score}/100 (grade {q.grade} — {q.label})")
    if args.open:
        import webbrowser

        webbrowser.open(out.resolve().as_uri())
    return EXIT_OK


def _cmd_demo(args: argparse.Namespace) -> int:
    from .demo import run_demo

    run = run_demo(args.out_dir, overwrite=args.overwrite)
    d = run.directory
    _note(outputs={k: str(v) for k, v in run.files.items()})
    _emit(f"CleanFrame demo → {d}\n")

    _emit("1) Profile a messy file (no changes made)")
    _emit(f"   $ cleanframe report {d / 'messy_customers.csv'}")
    q = run.quality
    if q is not None:
        _note(quality={"score": q.score, "grade": q.grade, "label": q.label})
        _emit(f"   Quality score {q.score}/100 (grade {q.grade} — {q.label})")
    for column, kind, message in run.issues[:6]:
        where = f"{column}: " if column else ""
        _emit(f"   • {where}{message}  [{kind}]")
    _emit(f"   ✓ {run.files['report']}\n")

    s = run.clean_summary
    _emit("2) Clean it into a reviewable recipe (rules only, no API key)")
    _emit(
        f"   $ cleanframe clean {d / 'messy_customers.csv'} --schema {d / 'customer.schema.yaml'} "
        f"--recipe {run.files['recipe']} --out {run.files['clean']} "
        f"--code {run.files['code']} --report {run.files['diff']}"
    )
    parts = [f"{s.get('changed_cells', 0)} cell(s) changed in {s.get('changed_columns', 0)} column(s)"]
    if run.duplicates:
        parts.append(f"{run.duplicates} duplicate row(s) dropped")
    if run.dropped:
        parts.append(f"{run.dropped} other row(s) dropped")
    parts.append(f"{run.quarantined} row(s) quarantined (held with a reason, never deleted)")
    _emit("   " + ", ".join(parts))
    _note(diff=s, rows_quarantined=run.quarantined)
    for key in ("recipe", "clean", "code", "diff"):
        _emit(f"   ✓ {run.files[key]}")
    _emit("")

    _emit("3) Next month's file arrives with a renamed column and a new date format")
    _emit(
        f"   $ cleanframe apply {d / 'next_month_customers.csv'} "
        f"--recipe {d / 'customer.recipe.yaml'}"
    )
    for line in run.drift_text.splitlines():
        _emit(f"   {line}")
    _emit("   → CleanFrame stopped instead of silently writing wrong data.\n")

    _emit("4) Review a patch for the drift, then replay with zero AI calls")
    _emit(
        f"   $ cleanframe suggest {d / 'next_month_customers.csv'} "
        f"--recipe {d / 'customer.recipe.yaml'} --update"
    )
    for note in run.patch_notes:
        _emit(f"   • {note}")
    _emit(f"   ✓ {run.files['patched']}  (replays cleanly: {run.replay_rows} row(s))\n")

    _emit("Next: open the HTML reports, read the recipe YAML, and try your own file:")
    _emit("   cleanframe report your.csv && cleanframe clean your.csv --out-dir cleaned/")
    _emit("   Docs: https://github.com/inboxpraveen/Cleanframe/wiki")
    if args.open:
        import webbrowser

        webbrowser.open(Path(run.files["report"]).resolve().as_uri())
    return EXIT_OK


def _cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve

    if getattr(args, "json", False):
        raise CleanFrameError(
            "--json is not supported by `cleanframe mcp`: stdout is the MCP protocol channel."
        )
    # _dispatch already imported --plugin modules and, unless --no-plugins, discovered the rest.
    return serve(discover=False)


def _is_multisheet_workbook(file: str, selection: dict) -> bool:
    """A multi-sheet .xlsx with no explicit --sheet -> clean every tab (workbook mode)."""
    path = Path(file)
    if path.suffix.lower() not in (".xlsx", ".xls", ".xlsm") or "sheet" in selection:
        return False
    try:
        from .dataio import excel_sheet_names

        return len(excel_sheet_names(path)) > 1
    except CleanFrameError:
        return False


def _out_dir_targets(args: argparse.Namespace, *, workbook: bool) -> None:
    """Expand --out-dir into the individual artifact paths."""
    from ._formats import COMPRESSIONS

    directory = Path(args.out_dir)
    path = Path(args.file)
    if path.suffix.lower() in COMPRESSIONS:  # orders.csv.gz -> orders
        path = path.with_suffix("")
    stem = path.stem
    args.recipe = args.recipe or str(directory / f"{stem}.recipe.yaml")
    if workbook:
        # A workbook produces one recipe and one rewritten workbook, nothing else.
        args.out = args.out or str(directory / f"{stem}.clean.xlsx")
        return
    args.out = args.out or str(directory / f"{stem}.clean.csv")
    args.code = args.code or str(directory / f"{stem}.py")
    args.report = args.report or str(directory / f"{stem}.report.html")


def _cmd_clean_workbook(args: argparse.Namespace) -> int:
    from .workbook import check_workbook_output, clean_workbook

    _reject_unsupported(
        "workbook mode (every sheet is cleaned into one recipe)",
        args,
        {
            "code": "--code", "report": "--report", "quarantine": "--quarantine",
            "nrows": "--nrows", "skiprows": "--skiprows", "sep": "--sep",
            "encoding": "--encoding", "header_row": "--header-row",
        },
    )
    if args.out:
        check_workbook_output(args.out)
    _reserve_outputs(args, "recipe", "out")
    selection = _selection_kwargs(args)
    result = clean_workbook(
        args.file,
        target_schema=args.schema,
        llm=args.llm,
        mode=args.mode,
        max_tokens_budget=args.max_tokens,
        llm_exposure=args.llm_exposure,
        llm_fallback=not args.no_llm_fallback,
        text=args.text,
        **{k: v for k, v in selection.items() if k == "columns"},
    )
    recipe_out = Path(args.recipe) if args.recipe else _default_out(args.file, ".recipe.yaml")
    _guard_recipe_overwrite(recipe_out, result.recipe.to_yaml(), args)
    result.save_recipe(recipe_out)
    _emit(f"✓ Workbook recipe → {recipe_out}  ({len(result.sheets)} sheet(s) cleaned)")
    outputs = {"recipe": str(recipe_out)}
    if args.out:
        result.save_data(args.out, overwrite=bool(args.overwrite))
        outputs["data"] = str(args.out)
        _emit(f"✓ Cleaned workbook → {args.out}")
    _note_workbook(result, outputs)
    _emit("")
    _emit(result.summary())
    if not args.out:
        _emit("\n  (pass --out cleaned.xlsx to write every cleaned sheet back)")
    return EXIT_OK


def _cmd_clean(args: argparse.Namespace) -> int:
    from . import clean as _clean
    from .dataio import write_frame

    selection = _selection_kwargs(args)
    workbook = _is_multisheet_workbook(args.file, selection)
    if workbook and args.decide:
        raise CleanFrameError(
            "--decide is not supported for multi-sheet workbooks yet; pass --sheet NAME "
            "to clean one sheet with decisions."
        )
    if args.out_dir:
        _out_dir_targets(args, workbook=workbook)
    args.recipe = args.recipe or str(_default_out(args.file, ".recipe.yaml"))
    if workbook:
        if args.sample_rows is not None:
            raise CleanFrameError(
                "--sample-rows is not supported for multi-sheet workbooks; pass --sheet NAME."
            )
        return _cmd_clean_workbook(args)

    _reserve_outputs(args, "recipe", "out", "code", "report", "quarantine")
    result = _clean(
        args.file,
        target_schema=args.schema,
        llm=args.llm,
        mode=args.mode,
        max_tokens_budget=args.max_tokens,
        llm_exposure=args.llm_exposure,
        llm_fallback=not args.no_llm_fallback,
        decide=args.decide,
        decision_threshold=args.decision_threshold,
        max_decisions=args.max_decisions,
        sample_rows=args.sample_rows,
        **selection,
        **_read_kwargs(args),
    )
    recipe_out = Path(args.recipe) if args.recipe else _default_out(args.file, ".recipe.yaml")
    _guard_recipe_overwrite(recipe_out, result.recipe.to_yaml(), args)
    result.recipe.save(recipe_out)
    _emit(f"✓ Recipe   → {recipe_out}")
    outputs = {"recipe": str(recipe_out)}
    _note(outputs=outputs, diff=result.diff.summary(), **result.replay_counts())

    if result.has_quarantine and args.quarantine:
        # First, so a new output never stands without the rows held back from it.
        write_frame(result.quarantine, args.quarantine, source=args.file, overwrite=args.overwrite)
        outputs["quarantine"] = args.quarantine
        _emit(f"✓ Quarantine → {args.quarantine}  ({len(result.quarantine)} rows)")
    if args.out:
        write_frame(result.dataframe, args.out, source=args.file, overwrite=args.overwrite)
        outputs["data"] = args.out
        _emit(f"✓ Cleaned  → {args.out}  ({len(result.dataframe)} rows)")
    if args.code:
        result.code.save(args.code)
        outputs["code"] = args.code
        _emit(f"✓ Code     → {args.code}")
    if args.report:
        result.report(args.report)
        outputs["report"] = args.report
        _emit(f"✓ Report   → {args.report}")
    if result.decisions is not None:
        _print_decisions(result.decisions)

    _emit("")
    result.diff.show(stream=sys.stderr if _JSON_MODE else None)
    if result.has_quarantine and not args.quarantine:
        _emit(
            f"\n⚠ {len(result.quarantine)} row(s) quarantined "
            "(pass --quarantine FILE to save them)."
        )
    _print_log(args, result.log)
    if args.sample_rows is not None:
        _print_sample_summary(args, result, recipe_out)
    return EXIT_OK


def _print_sample_summary(args, result, recipe_out: Path) -> None:  # noqa: ANN001
    """Say what a sampled plan covers and how to replay the whole file."""
    from ._formats import CSV_SUFFIXES, format_suffix
    from ._stream_io import TYPED_STREAM_SUFFIXES
    from .streaming import check_streamable

    _note(planned_on_rows=len(result.dataframe) + len(result.diff.dropped_rows))
    nrows = (result.recipe.read or {}).get("nrows")
    reads = "every row" if nrows is None else f"the first {nrows:,} row(s) (--nrows)"
    _emit(
        f"\nPlanned on a sample of the first {args.sample_rows:,} row(s); the outputs above "
        f"cover that sample. Replay reads {reads}."
    )
    for note in result.log:
        if note.startswith("read-fix: sample: "):
            _emit(f"  • {note[len('read-fix: sample: '):]}")
    command = ["cleanframe", "apply", str(args.file), "--recipe", str(recipe_out)]
    streamable = format_suffix(args.file) in (*CSV_SUFFIXES, *TYPED_STREAM_SUFFIXES)
    if streamable:
        try:
            check_streamable(result.recipe)
        except CleanFrameError:
            streamable = False
    if streamable:
        command += ["--chunksize", "100000"]
    # Double quotes only around parts with spaces: they work in sh, cmd and PowerShell alike.
    shown = [f'"{part}"' if any(ch.isspace() for ch in part) else part for part in command]
    _emit("Replay it with:\n  " + " ".join(shown))


def _print_decisions(log) -> None:  # noqa: ANN001 - decisions.DecisionLog, imported lazily
    summary = log.summary()
    _note(decisions=summary)
    calibrated = "" if log.calibrated else ", uncalibrated"
    _emit(
        f"✓ Decisions → {summary['asked']} asked ({log.model}{calibrated}) · "
        f"{summary['applied']} applied · {summary['suggested']} suggested · "
        f"{summary['vetoed']} vetoed (bar p ≥ {summary['threshold']})"
    )
    shown = [r for r in log.records if r.outcome in ("applied", "suggested", "vetoed")]
    for record in shown[:10]:
        where = f"{record.column}: " if record.column else ""
        _emit(
            f"    {record.outcome:<9} {where}{record.subject} → {record.answer}  "
            f"(p={record.probability:.2f})"
        )
    if len(shown) > 10:
        _emit(f"    … {len(shown) - 10} more in the recipe's meta.decisions")
    if log.error:
        _emit(
            f"    ⚠ the decision backend failed ({log.error}); unasked questions fell back to "
            "the rules plan. Re-run with --no-llm-fallback to make this an error."
        )
    for note in log.notes:
        _emit(f"    note: {note}")


def _drift_stop(args: argparse.Namespace, exc: DriftError, action: str) -> int:
    _note(drift=_drift_json(exc.report), status="drift")
    _emit(exc.report.render() if exc.report is not None else str(exc))
    _emit("")
    if args.mode == "strict":
        _emit(f"Stopped — strict mode never {action} a drifted file. Re-plan the recipe, or")
        _emit(f"  cleanframe suggest {args.file} --recipe {args.recipe} --update")
    else:
        _emit(f"Stopped — re-run with --force to {action} anyway, or")
        _emit(f"  cleanframe suggest {args.file} --recipe {args.recipe} --update")
    return EXIT_DRIFT


def _cmd_apply_workbook(args: argparse.Namespace, recipe) -> int:
    from .workbook import apply_workbook, check_workbook_output

    _reject_unsupported(
        "workbook mode (the recipe's per-sheet read: sections govern selection)",
        args,
        {
            "report": "--report", "quarantine": "--quarantine", "sheet": "--sheet",
            "columns": "--columns", "nrows": "--nrows", "skiprows": "--skiprows",
            "sep": "--sep", "encoding": "--encoding", "text": "--text",
            "header_row": "--header-row", "chunksize": "--chunksize",
        },
    )
    if not args.dry_run:
        check_workbook_output(args.out)
    on_drift = "ignore" if args.force else "error"
    result = apply_workbook(
        args.file, recipe, mode=args.mode,
        check_drift=not args.no_drift_check, on_drift=on_drift, gate=args.gate,
    )
    if result.drift is not None and result.drift.has_drift:
        _emit(result.drift.render())
    outputs = {}
    if not args.dry_run:
        result.save_data(args.out, overwrite=bool(args.overwrite))
        _emit(f"✓ Cleaned workbook → {args.out}")
        outputs["data"] = args.out
    _note_workbook(result, outputs)
    _emit("")
    _emit(result.summary())
    return EXIT_OK


def _note_workbook(result, outputs: dict[str, str]) -> None:
    totals = dict.fromkeys(("changed_cells", "rows_in", "rows_out", "rows_dropped", "rows_quarantined"), 0)
    sheets = {}
    for name in result.sheet_order:
        cleaned = result.sheets.get(name)
        if cleaned is None:
            rows = len(result.untouched[name])
            counts = {**dict.fromkeys(totals, 0), "rows_in": rows, "rows_out": rows}
        else:
            counts = cleaned.replay_counts()
        for key in totals:
            totals[key] += counts[key]
        sheets[name] = {
            "status": "processed" if cleaned is not None else "untouched",
            **counts, "drift": _drift_json(cleaned.drift) if cleaned is not None else None,
        }
    _note(outputs=outputs, sheets=sorted(result.sheets), sheet_summaries=sheets,
          drift=_drift_json(result.drift), **totals)


def _cmd_apply_stream(args: argparse.Namespace, recipe) -> int:
    from .streaming import stream_apply

    _reject_unsupported(
        "streaming mode (--chunksize); the recipe's read: section governs selection",
        args,
        {"report": "--report", "sheet": "--sheet", "columns": "--columns", "nrows": "--nrows",
         "skiprows": "--skiprows", "sep": "--sep", "encoding": "--encoding", "text": "--text",
         "header_row": "--header-row"},
    )
    try:
        summary = stream_apply(
            recipe, args.file, args.out, chunksize=args.chunksize, mode=args.mode, gate=args.gate,
            quarantine_path=args.quarantine, overwrite=args.overwrite,
            check_drift=not args.no_drift_check,
            on_drift="ignore" if args.force else "error",
        )
    except DriftError as exc:
        return _drift_stop(args, exc, "stream")
    outputs = {}
    if summary.out_path is not None:
        _emit(f"✓ Streamed → {summary.out_path}")
        outputs["data"] = str(summary.out_path)
    if summary.quarantine_path is not None:
        outputs["quarantine"] = str(summary.quarantine_path)
    _note(
        outputs=outputs, drift=_drift_json(summary.drift), chunks=summary.chunks,
        **summary.replay_counts(),
    )
    _emit(summary.render())
    return EXIT_OK


def _cmd_apply(args: argparse.Namespace) -> int:
    from . import apply_recipe
    from .dataio import write_frame
    from .workbook import WorkbookRecipe, load_recipe

    if args.dry_run:
        _note(dry_run=True, outputs={})
        _emit("Dry run. No files will be written.")
    limits = {
        key: getattr(args, key)
        for key in (
            "min_rows_out", "max_quarantined", "max_quarantine_rate", "max_parse_losses",
            "max_null_increase",
        )
        if getattr(args, key) is not None
    }
    args.gate = QualityGate(**limits) if limits else None
    if limits:
        _note(quality_gate=limits)
    loaded = load_recipe(args.recipe)
    if not args.dry_run:
        suffix = ".clean.xlsx" if isinstance(loaded, WorkbookRecipe) else ".clean.csv"
        args.out = args.out or str(_default_out(args.file, suffix))
        _reserve_outputs(args, "out", "report", "quarantine")
    if isinstance(loaded, WorkbookRecipe):
        return _cmd_apply_workbook(args, loaded)
    if args.chunksize:
        return _cmd_apply_stream(args, loaded)

    try:
        result = apply_recipe(
            args.file,
            loaded,
            mode=args.mode,
            gate=args.gate,
            check_drift=not args.no_drift_check,
            on_drift="ignore" if args.force else "error",
            **_selection_kwargs(args),
            **{k: v for k, v in _read_kwargs(args).items() if k != "correct_format"},
        )
    except DriftError as exc:
        return _drift_stop(args, exc, "apply")

    if result.drift is not None and result.drift.has_drift:
        _emit(result.drift.render())
        _emit("")
    outputs: dict[str, str] = {}
    _note(
        outputs=outputs, **result.replay_counts(),
        diff=result.diff.summary(),
        drift=_drift_json(result.drift),
    )
    if args.dry_run:
        _emit(
            f"{result.diff.n_rows_before} → {len(result.dataframe)} rows, "
            f"{result.diff.changed_cells} cell(s) changed, {len(result.quarantine)} quarantined."
        )
        return EXIT_OK
    if result.has_quarantine and args.quarantine:
        write_frame(result.quarantine, args.quarantine, source=args.file, overwrite=args.overwrite)
        outputs["quarantine"] = args.quarantine
        _emit(f"✓ Quarantine → {args.quarantine}  ({len(result.quarantine)} rows)")
    write_frame(result.dataframe, args.out, source=args.file, overwrite=args.overwrite)
    outputs["data"] = args.out
    _emit(f"✓ Cleaned → {args.out}  ({len(result.dataframe)} rows)")
    if args.report:
        result.report(args.report)
        outputs["report"] = args.report
        _emit(f"✓ Report  → {args.report}")
    if result.has_quarantine and not args.quarantine:
        _emit(
            f"⚠ {len(result.quarantine)} row(s) quarantined by validation "
            "(pass --quarantine FILE to save them)."
        )
    _emit("")
    result.diff.show(stream=sys.stderr if _JSON_MODE else None)
    _print_log(args, result.log)
    return EXIT_OK


def _cmd_suggest(args: argparse.Namespace) -> int:
    from . import suggest_update

    renames = {}
    for pair in args.rename or ():
        old, sep, new = pair.partition("=")
        if not (old and sep and new):
            raise CleanFrameError(f"--rename expects OLD=NEW, got {pair!r}.")
        if old in renames:
            raise CleanFrameError(f"--rename names {old!r} twice.")
        renames[old] = new
    if (args.accept or renames) and not args.update:
        raise CleanFrameError("--accept and --rename change the recipe, so they need --update.")
    patched, drift = suggest_update(
        args.file, args.recipe, accept=args.accept, renames=renames, **_selection_kwargs(args)
    )
    _note(drift=_drift_json(drift))
    _emit(drift.render())
    edited = isinstance(patched.meta.get("patched_for_drift"), list) and bool(args.accept)
    if not drift.has_drift and not edited:
        if args.update:
            _emit("\nNothing to patch — the recipe already matches this file.")
        return EXIT_OK

    if not args.update:
        _note(status="drift")
        _emit("\nRe-run with --update to write a patched recipe.")
        return EXIT_DRIFT

    src = Path(args.recipe)
    if args.out:
        write_to: Path = Path(args.out)
    elif args.in_place:
        write_to = src
    else:
        # Default: write a sibling patched file — never clobber the recipe silently.
        write_to = src.with_name(src.stem + ".patched.yaml")
    from ._util import check_output_target

    if not args.in_place and write_to.resolve() == src.resolve():
        raise OutputError("Use --in-place to replace the original recipe.")
    patched.save(check_output_target(write_to, args.file))
    _emit(f"\nRecipe draft written to {write_to}")
    changes = patched.meta.get("patched_for_drift")
    if isinstance(changes, list) and changes:
        for change in changes:
            _emit(f"  • {change}")
    unresolved = patched.meta.get("unresolved_drift")
    if unresolved:
        _note(status="drift", unresolved_drift=unresolved)
        for finding in unresolved:
            _emit(f"  • Still unresolved: {finding['kind']} on {finding['column']!r}")
        _emit("Review the remaining changes: --accept KIND[:COLUMN] adopts one, --rename OLD=NEW maps a header.")
        return EXIT_DRIFT
    return EXIT_OK


def _cmd_infer_schema(args: argparse.Namespace) -> int:
    from . import infer_schema
    from ._util import check_output_target

    schema = infer_schema(
        args.file, name=args.name, **_selection_kwargs(args), **_read_kwargs(args)
    )
    out = Path(args.out) if args.out else _default_out(args.file, ".schema.yaml")
    schema.save(check_output_target(out, args.file))
    _emit(f"✓ Schema ({len(schema.columns)} columns) → {out}")
    return EXIT_OK


def _cmd_detectors(args: argparse.Namespace) -> int:
    from .detectors import DETECTOR_REGISTRY, list_detectors

    items = []
    for name in list_detectors():
        spec = DETECTOR_REGISTRY[name]
        doc = (spec.doc or "").strip().splitlines()[0] if spec.doc else ""
        items.append({"name": name, "scope": spec.scope, "doc": doc})
        _emit(f"  {name:16s} [{spec.scope}]  {doc}")
    _note(detectors=items)
    return EXIT_OK


def _cmd_ops(args: argparse.Namespace) -> int:
    from .ops import OP_REGISTRY, list_ops

    items = []
    for name in list_ops():
        spec = OP_REGISTRY[name]
        doc = (spec.doc or "").strip().splitlines()[0] if spec.doc else ""
        items.append({"name": name, "scope": spec.scope, "doc": doc})
        _emit(f"  {name:20s} [{spec.scope}]  {doc}")
    _note(ops=items)
    return EXIT_OK


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------
_MODE_HELP = (
    "review (default: surface everything for approval), auto (unattended: only "
    "higher-confidence fixes), strict (fail on drift or validation failures)"
)


def build_parser() -> argparse.ArgumentParser:
    common = _CliParser(add_help=False)
    common.add_argument(
        "--verbose", "-v", action="store_true", default=argparse.SUPPRESS,
        help="print the run log (skipped columns, quarantine reasons, parse losses)",
    )
    common.add_argument(
        "--debug", action="store_true", default=argparse.SUPPRESS,
        help="print a traceback on an internal error",
    )
    common.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS,
        help="print one machine-readable JSON summary on stdout (human output goes to stderr)",
    )
    common.add_argument(
        "--plugin", action="append", metavar="MODULE", default=argparse.SUPPRESS,
        help="import MODULE first so its custom ops/detectors are available (repeatable)",
    )
    common.add_argument(
        "--no-plugins", action="store_true", default=argparse.SUPPRESS,
        help="do not auto-load installed entry-point / CLEANFRAME_PLUGINS plugins",
    )

    parser = _CliParser(
        prog="cleanframe",
        description="The reproducible data-cleaning engine. Profile, clean, replay, detect drift.",
    )
    parser.add_argument("--version", action="version", version=f"cleanframe {__version__}")
    parser.add_argument("--verbose", "-v", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--debug", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "demo",
        help="run a guided demo on bundled sample data (no files or API key needed)",
        parents=[common],
    )
    p.add_argument(
        "--out-dir", default="cleanframe-demo",
        help="directory for the sample files and outputs (default: ./cleanframe-demo)",
    )
    p.add_argument("--overwrite", action="store_true", help="replace an earlier demo's files")
    p.add_argument("--open", action="store_true", help="open the profiling report in a browser")
    p.set_defaults(func=_cmd_demo)

    sub.add_parser(
        "mcp",
        help="serve CleanFrame's agent tools over MCP stdio (needs the [mcp] extra)",
        parents=[common],
    ).set_defaults(func=_cmd_mcp)

    p = sub.add_parser("report", help="write an HTML profiling report", parents=[common])
    p.add_argument("file")
    p.add_argument("--out", "-o", help="output .html (default: <file>.report.html)")
    p.add_argument("--schema", help="target schema YAML (adds mapping diagnostics)")
    p.add_argument("--open", action="store_true", help="open the report in a browser")
    _add_read_args(p)
    _add_selection_args(p)
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser("clean", help="plan and clean a file", parents=[common])
    p.add_argument("file")
    p.add_argument("--recipe", help="recipe output (default: <file>.recipe.yaml)")
    p.add_argument("--out", "-o", help="cleaned data output (csv/tsv/xlsx/parquet/json)")
    p.add_argument(
        "--out-dir",
        help="write recipe, cleaned data, code and report into this directory",
    )
    p.add_argument("--code", help="export standalone pandas to this .py")
    p.add_argument("--report", help="write an HTML diff report here")
    p.add_argument("--quarantine", help="write quarantined rows to this file")
    p.add_argument("--schema", help="target schema YAML")
    p.add_argument(
        "--llm",
        help="LLM planner as provider/model, e.g. openrouter/anthropic/claude-sonnet-4, "
        "groq/llama-3.3-70b-versatile, anthropic/claude-sonnet-4-6",
    )
    p.add_argument("--max-tokens", type=_positive_int, default=None, help="LLM token budget cap")
    p.add_argument(
        "--llm-exposure",
        default="metadata",
        choices=["none", "metadata", "sample"],
        help="what the LLM may see (default: metadata — never raw cells)",
    )
    p.add_argument(
        "--no-llm-fallback",
        action="store_true",
        help="fail instead of degrading to the rules planner when an LLM or decision call fails",
    )
    p.add_argument(
        "--decide",
        metavar="SPEC",
        help="decision backend for judgment calls (aliases, typo merges, null tokens, schema "
        "matches), e.g. typesafe/jev-latest, openrouter/typesafe/jev-1.14, "
        "openrouter/liquid/d1-ultra, systemone/MODEL, "
        "rules, or any --llm spec; category questions need --llm-exposure sample",
    )
    p.add_argument(
        "--decision-threshold",
        type=_probability,
        default=0.9,
        help="probability a decision needs before it changes data (default: 0.9)",
    )
    p.add_argument(
        "--max-decisions",
        type=_nonneg_int,
        default=200,
        help="most questions to ask the decision backend (default: 200)",
    )
    p.add_argument("--mode", default="review", choices=["review", "auto", "strict"], help=_MODE_HELP)
    p.add_argument(
        "--sample-rows",
        type=_positive_int,
        default=None,
        metavar="N",
        help="plan on the first N data rows of a large file; unlike --nrows the recipe "
        "keeps no row limit, so `apply` replays every row (outputs here cover the sample)",
    )
    p.add_argument(
        "--overwrite",
        action="store_true",
        help="allow writing output over the input file (loses the original)",
    )
    _add_read_args(p)
    _add_selection_args(p)
    p.set_defaults(func=_cmd_clean)

    p = sub.add_parser("apply", help="replay a saved recipe (no LLM)", parents=[common])
    p.add_argument("file")
    p.add_argument("--recipe", required=True, help="recipe YAML to replay")
    p.add_argument(
        "--out", "-o",
        help="cleaned data output (default: <file>.clean.csv, or .clean.xlsx for a workbook recipe)",
    )
    p.add_argument("--report", help="write an HTML diff report here")
    p.add_argument("--mode", default="review", choices=["review", "auto", "strict"], help=_MODE_HELP)
    p.add_argument("--no-drift-check", action="store_true", help="skip schema-drift check")
    p.add_argument("--dry-run", action="store_true", help="replay and check the full batch without writing files")
    p.add_argument("--min-rows-out", type=_nonneg_int, help="minimum cleaned rows required")
    p.add_argument("--max-quarantined", type=_nonneg_int, help="maximum rows held in quarantine")
    p.add_argument("--max-quarantine-rate", type=_probability, help="maximum fraction of input rows quarantined (0 to 1)")
    p.add_argument("--max-parse-losses", type=_nonneg_int, help="maximum source cells lost to parse errors")
    p.add_argument(
        "--max-null-increase", type=_probability,
        help="maximum rise in any column's share of blanks since planning, from 0 to 1",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="apply even when schema drift is detected (default: stop)",
    )
    p.add_argument(
        "--overwrite",
        action="store_true",
        help="allow writing output over the input file (loses the original)",
    )
    p.add_argument(
        "--chunksize",
        type=_positive_int,
        help="stream the CSV in chunks of N rows (out-of-core; row-independent recipes only)",
    )
    p.add_argument("--quarantine", help="write quarantined rows to this file")
    p.add_argument("--sep", help="field delimiter, overriding the recipe's read: section")
    p.add_argument("--encoding", help="file encoding, overriding the recipe's read: section")
    p.add_argument("--text", action="store_true", help="read every field verbatim")
    _add_selection_args(p)
    p.set_defaults(func=_cmd_apply)

    p = sub.add_parser(
        "suggest", help="detect drift and optionally patch the recipe", parents=[common]
    )
    p.add_argument("file")
    p.add_argument("--recipe", required=True, help="recipe YAML to check")
    p.add_argument("--update", action="store_true", help="write a patched recipe")
    p.add_argument(
        "--accept", action="append", metavar="KIND[:COLUMN]",
        help="with --update, adopt a reported change: new_column, missing_column, dtype_change, "
        "blank_column, null_rate_change, format_drift or unmapped_spelling (repeatable)",
    )
    p.add_argument(
        "--rename", action="append", metavar="OLD=NEW",
        help="with --update, map a renamed header the names alone do not reveal (repeatable)",
    )
    p.add_argument(
        "--out", "-o",
        help="where to write the patched recipe (default: <recipe>.patched.yaml)",
    )
    p.add_argument(
        "--in-place",
        action="store_true",
        help="with --update, overwrite the recipe file (default writes *.patched.yaml)",
    )
    _add_selection_args(p)
    p.set_defaults(func=_cmd_suggest)

    p = sub.add_parser("infer-schema", help="draft a target schema from a file", parents=[common])
    p.add_argument("file")
    p.add_argument("--out", "-o", help="schema output (default: <file>.schema.yaml)")
    p.add_argument("--name", help="schema name")
    _add_read_args(p)
    _add_selection_args(p)
    p.set_defaults(func=_cmd_infer_schema)

    sub.add_parser("detectors", help="list available detectors", parents=[common]).set_defaults(
        func=_cmd_detectors
    )
    sub.add_parser("ops", help="list available ops", parents=[common]).set_defaults(func=_cmd_ops)

    return parser


def _print_json_summary(args: argparse.Namespace, code: int) -> None:
    status = _RUN.get("status") or (
        "ok" if code == EXIT_OK else "validation_failed" if code == EXIT_VALIDATION else "error"
    )
    summary = {
        "cleanframe_version": __version__,
        "command": getattr(args, "command", None),
        "input": getattr(args, "file", None),
        "status": status,
        "exit_code": code,
        **{k: v for k, v in _RUN.items() if k != "status"},
    }
    summary.setdefault("warnings", [])
    print(json.dumps(summary, indent=2, sort_keys=False, default=str))


def _fail(exc: BaseException, code: int, text: str | None = None) -> int:
    _note(error={"type": type(exc).__name__, "message": str(exc)})
    _emit(text if text is not None else f"✗ {exc}", stream=sys.stderr)
    return code


def _dispatch(args: argparse.Namespace) -> int:
    from .plugins import set_discovery

    discovery = set_discovery(not getattr(args, "no_plugins", False))
    try:
        _load_cli_plugins(args)
        return args.func(args)
    except QualityGateFailure as exc:
        _note(status="validation_failed", violations=exc.violations, outputs={},
              drift=_drift_json(exc.drift))
        if exc.sheet is None:
            _note(**exc.counts)
        else:
            # Report processed sheets only on failure. The Action needs the
            # totals even if the first breach was on a different sheet.
            sheets = exc.sheet_counts or {exc.sheet: exc.counts}
            _note(
                failed_sheet=exc.sheet, sheet_summaries=sheets,
                changed_cells=sum(s["changed_cells"] for s in sheets.values()),
                rows_quarantined=sum(s["rows_quarantined"] for s in sheets.values()),
            )
        return _fail(exc, EXIT_VALIDATION)
    except ValidationFailure as exc:
        _note(status="validation_failed")
        return _fail(exc, EXIT_VALIDATION)
    except DriftError as exc:
        _note(status="drift", drift=_drift_json(getattr(exc, "report", None)))
        return _fail(exc, EXIT_DRIFT)
    except CleanFrameError as exc:
        return _fail(exc, EXIT_ERROR)
    except KeyboardInterrupt:  # pragma: no cover
        _emit("Interrupted.", stream=sys.stderr)
        return EXIT_INTERRUPT
    except BrokenPipeError:  # pragma: no cover - `mcp`, whose client has gone
        return EXIT_OK
    except Exception as exc:  # noqa: BLE001 - the CLI must not hand users a traceback
        if _debug_enabled(args):
            raise
        return _fail(
            exc,
            EXIT_INTERNAL,
            f"✗ Internal error: {type(exc).__name__}: {exc}\n"
            f"  This is a bug. Re-run with --debug for a traceback, then report it at "
            f"{_ISSUE_URL}",
        )
    finally:
        set_discovery(discovery)


def main(argv: list[str] | None = None) -> int:
    with _guarded_pipes() as release:
        return _main(argv, release)


def _main(argv: list[str] | None, release: Callable[[], None]) -> int:
    global _JSON_MODE, _ARGV
    _ARGV = list(argv) if argv is not None else None
    _reconfigure_stdout()
    _install_warning_format()
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "dry_run", False) and (args.out or args.report or args.quarantine or args.overwrite):
        parser.error("--dry-run cannot be combined with --out, --report, --quarantine or --overwrite")
    if args.command == "mcp":
        release()  # the server must see its client go
    _RUN.clear()
    _JSON_MODE = bool(getattr(args, "json", False))
    if getattr(args, "verbose", False):
        import logging

        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logging.getLogger("cleanframe").addHandler(handler)
        logging.getLogger("cleanframe").setLevel(logging.INFO)
    try:
        code = _dispatch(args)
        if _JSON_MODE:
            _print_json_summary(args, code)
        return code
    finally:
        _JSON_MODE = False


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
