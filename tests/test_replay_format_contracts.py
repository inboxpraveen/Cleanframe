"""File format and value parity across ordinary and chunked replay."""

from __future__ import annotations

import json

import pandas as pd
import pytest

import cleanframe as cf


@pytest.mark.parametrize("suffix,lines", [(".json", False), (".json", True), (".jsonl", True), (".ndjson", True)])
def test_json_tokens_survive_read_clean_and_replay(tmp_path, suffix, lines):
    records = [
        {"id": "000123", "date": "2024-03-01", "mixed": "007", "n": 2**53 + 1, "active": False},
        {"id": "000129", "date": "2024-04-22", "mixed": 7, "n": None, "active": True},
    ]
    path = tmp_path / ("in" + suffix)
    path.write_text(
        "\n".join(map(json.dumps, records)) if lines else json.dumps(records), encoding="utf-8"
    )
    frame = cf.read_frame(path)
    assert frame["id"].tolist() == ["000123", "000129"]
    assert frame["date"].tolist() == ["2024-03-01", "2024-04-22"]
    assert frame["mixed"].tolist() == ["007", 7]
    assert int(frame["n"].iloc[0]) == 2**53 + 1
    assert pd.isna(frame["n"].iloc[1])
    assert frame["active"].tolist() == [False, True]
    result = cf.clean(path)
    assert result.dataframe["id"].tolist() == ["000123", "000129"]
    assert cf.apply_recipe(path, result.recipe).dataframe["id"].tolist() == ["000123", "000129"]
    out = cf.write_frame(frame, tmp_path / ("out" + suffix))
    text = out.read_text(encoding="utf-8")
    written = json.loads(text) if suffix == ".json" else list(map(json.loads, text.splitlines()))
    assert written == records


@pytest.mark.parametrize("chunksize", [1, 70, 300])
def test_streaming_reports_the_same_number_drift_as_whole_frame(tmp_path, chunksize):
    src = tmp_path / "amounts.csv"
    # The first 200 numeric-looking records are strings in the whole-file dtype,
    # even though an individual chunk would infer int64.
    pd.DataFrame({"amount": ["123"] * 200 + ["1.200,25"] * 100}).to_csv(src, index=False)
    recipe = cf.Recipe.from_dict({
        "source_fingerprint": {"column_names": ["amount"], "dtypes": {"amount": "object"}},
        "columns": {"amount": {"ops": ["parse_number"]}},
    })
    out = tmp_path / "out.csv"
    with pytest.raises(cf.DriftError) as whole:
        cf.apply_recipe(src, recipe, mode="strict")
    with pytest.raises(cf.DriftError) as streamed:
        cf.stream_apply(recipe, src, out, chunksize=chunksize, mode="strict")
    expected = whole.value.report.by_kind("number_format_drift")
    assert expected[0].evidence["count"] == 100
    assert streamed.value.report.by_kind("number_format_drift") == expected
    assert not out.exists()


@pytest.mark.parametrize("chunksize", [1, 2, 10])
def test_mixed_timezone_offsets_keep_each_local_calendar_date(tmp_path, chunksize):
    src = tmp_path / "times.csv"
    timestamps = ["2024-01-01T00:30:00+0530", "2024-03-02T23:30:00-0600"]
    pd.DataFrame({"timestamp": timestamps}).to_csv(src, index=False)
    recipe = cf.Recipe.from_dict({"columns": {"timestamp": {"ops": [
        {"parse_date": {"formats": ["%Y-%m-%dT%H:%M:%S%z"]}}
    ]}}})
    whole = cf.apply_recipe(src, recipe, check_drift=False).dataframe
    assert whole["timestamp"].tolist() == ["2024-01-01", "2024-03-02"]
    out = tmp_path / "dates.csv"
    cf.stream_apply(recipe, src, out, chunksize=chunksize, check_drift=False)
    assert out.read_bytes() == cf.write_frame(whole, tmp_path / "whole.csv").read_bytes()


def test_streaming_respects_output_and_quarantine_formats(tmp_path):
    src = tmp_path / "in.tsv"
    src.write_text("email\tlabel\na@b.com\tx\ninvalid\ty\n", encoding="utf-8")
    recipe = cf.Recipe.from_dict({
        "validate": [{"column": "email", "check": "valid_email", "on_fail": "quarantine"}]
    })
    out = tmp_path / "out.tsv"
    bad = tmp_path / "bad.tsv"
    cf.stream_apply(recipe, src, out, quarantine_path=bad, chunksize=1, check_drift=False)
    assert cf.read_frame(out).to_dict("records") == [{"email": "a@b.com", "label": "x"}]
    assert cf.read_frame(bad)["email"].tolist() == ["invalid"]
    original = out.read_bytes()
    with pytest.raises(cf.CleanFrameError, match="different paths"):
        cf.stream_apply(recipe, src, out, quarantine_path=out, overwrite=True)
    with pytest.raises(cf.CleanFrameError, match="Excel cannot be written in chunks"):
        cf.stream_apply(recipe, src, out, quarantine_path=tmp_path / "bad.xlsx")
    with pytest.raises(cf.CleanFrameError, match="json array needs the whole result"):
        cf.stream_apply(recipe, src, tmp_path / "data.json")
    assert out.read_bytes() == original
    assert not (tmp_path / "bad.xlsx").exists() and not (tmp_path / "data.json").exists()


def test_stream_refuses_chunk_dependent_native_datetime_csv_format():
    recipe = cf.Recipe.from_dict({"columns": {"timestamp": {"ops": [
        {"parse_date": {"formats": ["%Y-%m-%dT%H:%M:%S%z"], "output": "datetime"}}
    ]}}})
    with pytest.raises(cf.CleanFrameError, match="raw datetime output"):
        cf.check_streamable(recipe)
