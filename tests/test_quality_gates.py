"""Batch limits, including late failures and file-free previews on every replay path."""

from __future__ import annotations

import json
import warnings

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe.cli import main


def test_gate_type_hints_resolve_for_runtime_introspection():
    from typing import get_type_hints

    assert "result" in get_type_hints(cf.QualityGate.check)
    assert "drift" in get_type_hints(cf.QualityGateFailure.__init__)


@pytest.fixture
def batch(tmp_path):
    src = tmp_path / "orders.csv"
    src.write_text("id,amount\n01,2\n02,-1\n03,5\n04,broken\n", encoding="utf-8")
    recipe = cf.Recipe.from_dict({
        "read": {"text": True},
        "columns": {"amount": {"rename_to": "price", "ops": ["parse_number"]}},
        "validate": [
            {"column": "price", "check": ">= 0"},
            {"column": "price", "check": "> 0"},  # row 02 fails both rules
            {"column": "price", "check": "not_null"},
        ],
    })
    return src, recipe.save(tmp_path / "orders.yaml")


@pytest.mark.parametrize("key,value", [
    ("min_rows_out", -1), ("max_quarantined", True), ("max_parse_losses", 0.2),
    ("max_quarantine_rate", False), ("max_quarantine_rate", float("nan")),
    ("max_quarantine_rate", 1.001), ("max_quarantine_rate", "1"),
])
def test_bad_limits_are_rejected(key, value):
    with pytest.raises(cf.CleanFrameError, match=key):
        cf.QualityGate(**{key: value})


@pytest.mark.parametrize("chunk", [1, 2, 3, 20])
def test_inclusive_limits_cover_the_entire_batch(batch, tmp_path, chunk):
    src, recipe = batch
    gate = cf.QualityGate(min_rows_out=2, max_quarantined=2, max_quarantine_rate=0.5,
                          max_parse_losses=1)
    out, held = tmp_path / "ok.csv", tmp_path / "held.csv"
    with pytest.warns(cf.CleanFrameWarning, match="became missing"):
        result = cf.apply_recipe(src, recipe, gate=gate, check_drift=False)
    assert result.replay_counts() == {
        "rows_in": 4, "rows_out": 2, "rows_dropped": 2, "rows_quarantined": 2,
        "changed_cells": 4, "changes_by_column": {"price": 4}, "parse_losses": {"amount": 1},
    }
    with pytest.warns(cf.CleanFrameWarning, match="became missing"):
        stream = cf.stream_apply(recipe, src, out, gate=gate, quarantine_path=held,
                                 chunksize=chunk, check_drift=False)
    assert stream.replay_counts() == result.replay_counts()
    assert stream.quarantine_path == held
    assert out.read_bytes() == cf.write_frame(result.dataframe, tmp_path / "ref.csv").read_bytes()
    assert held.read_bytes() == cf.write_frame(result.quarantine, tmp_path / "q.csv").read_bytes()


def test_all_breaches_are_reported_and_previous_outputs_survive(batch, tmp_path):
    src, recipe = batch
    gate = cf.QualityGate(min_rows_out=3, max_quarantined=1, max_quarantine_rate=0.49,
                          max_parse_losses=0)
    out, held = tmp_path / "ok.csv", tmp_path / "held.csv"
    out.write_bytes(b"old output")
    held.write_bytes(b"old quarantine")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.warns(cf.CleanFrameWarning), pytest.raises(cf.QualityGateFailure) as whole:
        cf.apply_recipe(src, recipe, check_drift=False, gate=gate)
    with pytest.raises(cf.QualityGateFailure) as streamed:
        cf.stream_apply(recipe, src, out, gate=gate, quarantine_path=held,
                        chunksize=1, check_drift=False)
    assert isinstance(streamed.value, cf.ValidationFailure)
    assert whole.value.counts == streamed.value.counts
    assert whole.value.violations == streamed.value.violations
    assert {v["limit"]: v["actual"] for v in streamed.value.violations} == {
        "min_rows_out": 2, "max_quarantined": 2, "max_quarantine_rate": 0.5,
        "max_parse_losses": 1,
    }
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_fill_cannot_conceal_a_parse_failure():
    recipe = {"columns": {"a": {"ops": [
        {"to_na": ["unknown"]}, "parse_number", {"fill_na": {"value": 0}},
    ]}}}
    frame = pd.DataFrame({"a": ["unknown", None, "invalid", "3"]})
    with pytest.warns(cf.CleanFrameWarning, match="a \\(1\\)"):
        result = cf.apply_recipe(frame, recipe, check_drift=False)
    assert result.dataframe.a.tolist() == [0, 0, 0, 3]
    assert result.parse_losses == result.summary()["parse_losses"] == {"a": 1}
    with pytest.raises(cf.QualityGateFailure):
        cf.QualityGate(max_parse_losses=0).check(result)


def test_duplicate_source_cannot_lose_operations_or_undercount_parse_failures():
    with pytest.raises(cf.RecipeError, match="Duplicate recipe source"):
        cf.Recipe.from_dict({"columns": [
            {"source": "amount", "ops": ["parse_number"]},
            {"source": "amount", "ops": [{"fill_na": {"value": 0}}]},
        ]})


def test_empty_input_has_zero_rate_and_can_be_refused(tmp_path):
    src = tmp_path / "empty.csv"
    src.write_text("id,price\n", encoding="utf-8")
    recipe = cf.Recipe()
    gate = cf.QualityGate(max_quarantine_rate=0)
    result = cf.apply_recipe(src, recipe, gate=gate, check_drift=False)
    summary = cf.stream_apply(recipe, src, None, gate=gate, check_drift=False)
    assert result.replay_counts() == summary.replay_counts()
    with pytest.raises(cf.ValidationFailure, match="min_rows_out"):
        cf.QualityGate(min_rows_out=1).check(result)


@pytest.mark.parametrize("extra", [[], ["--chunksize", "1"]])
def test_cli_preview_and_gate_failure_are_file_free(batch, tmp_path, capsys, extra):
    src, recipe = batch
    args = ["apply", str(src), "--recipe", str(recipe), "--no-drift-check", "--json", *extra]
    assert main([*args, "--dry-run", "--max-quarantine-rate", "0.5"]) == 0
    captured = capsys.readouterr()
    preview = json.loads(captured.out)
    assert preview["dry_run"] and preview["outputs"] == {}
    assert preview["rows_out"] == 2 and preview["rows_quarantined"] == 2
    assert preview["parse_losses"] == {"amount": 1} and preview["changes_by_column"] == {"price": 4}
    assert "broken" not in captured.out + captured.err
    assert main([*args, "--max-parse-losses", "0", "--force"]) == 4
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == "validation_failed" and failed["outputs"] == {}
    assert failed["violations"] == [{"limit": "max_parse_losses", "threshold": 0, "actual": 1}]
    assert set(tmp_path.iterdir()) == {src, recipe}


@pytest.mark.parametrize("args", [
    ["--dry-run", "--out", "x"], ["--dry-run", "--quarantine", "q"],
    ["--dry-run", "--report", "r"], ["--dry-run", "--overwrite"],
    ["--max-quarantine-rate", "NaN"], ["--min-rows-out", "-1"],
])
def test_invalid_preview_options_are_usage_errors(args, capsys):
    with pytest.raises(SystemExit) as error:
        main(["apply", "in.csv", "--recipe", "r.yml", "--json", *args])
    assert error.value.code == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"


def test_workbook_limits_ignore_untouched_sheets_and_name_failing_sheet(tmp_path, capsys):
    src = tmp_path / "book.xlsx"
    with pd.ExcelWriter(src, engine="openpyxl") as writer:
        pd.DataFrame({"id": [1, 2, 3]}).to_excel(writer, sheet_name="Large", index=False)
        pd.DataFrame({"id": [4]}).to_excel(writer, sheet_name="Small", index=False)
        pd.DataFrame({"id": []}).to_excel(writer, sheet_name="Notes", index=False)
    recipe = cf.WorkbookRecipe(sheets={"Large": cf.Recipe(), "Small": cf.Recipe()})
    path = recipe.save(tmp_path / "book.yaml")
    args = ["apply", str(src), "--recipe", str(path), "--no-drift-check", "--json"]
    assert main([*args, "--dry-run", "--min-rows-out", "1"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["rows_out"] == 4 and preview["outputs"] == {}
    assert preview["sheet_summaries"]["Notes"]["status"] == "untouched"
    assert main([*args, "--min-rows-out", "2"]) == 4
    failed = json.loads(capsys.readouterr().out)
    assert failed["failed_sheet"] == "Small" and failed["violations"][0]["actual"] == 1
    assert set(failed["sheet_summaries"]) == {"Large", "Small"}
    assert failed["rows_quarantined"] == 0 and failed["changed_cells"] == 0
    assert set(tmp_path.iterdir()) == {src, path}


def test_workbook_gate_cannot_pass_when_no_sheets_match():
    incoming = {"Notes": pd.DataFrame({"id": [1]})}
    recipe = cf.WorkbookRecipe(sheets={"Orders": cf.Recipe()})
    with pytest.raises(cf.ValidationFailure, match="No matching"):
        cf.apply_workbook(incoming, recipe, on_drift="ignore", gate=cf.QualityGate(min_rows_out=1))


def test_workbook_gates_cannot_hide_later_drift():
    incoming = {"A": pd.DataFrame({"id": [1]}), "B": pd.DataFrame({"id": [1], "new": [2]})}
    recipe = cf.WorkbookRecipe(sheets={
        name: cf.Recipe(source_fingerprint={"column_names": ["id"]}) for name in incoming
    })
    with pytest.raises(cf.DriftError) as error:
        cf.apply_workbook(incoming, recipe, gate=cf.QualityGate(min_rows_out=2))
    assert error.value.report.findings[0].sheet == "B"


def test_stream_promoted_warning_cannot_replace_the_previous_output(batch, tmp_path):
    src, recipe = batch
    out = tmp_path / "saved.csv"
    out.write_bytes(b"previous")
    with warnings.catch_warnings():
        warnings.simplefilter("error", cf.CleanFrameWarning)
        with pytest.raises(cf.CleanFrameWarning, match="became missing"):
            cf.stream_apply(recipe, src, out, chunksize=1, check_drift=False)
    assert out.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {src, recipe, out}
