"""The audit must match the actual input, even with capped detail and chunking."""

from __future__ import annotations

import json

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe.agent_tools import _diff_dict
from cleanframe.cli import main
from cleanframe.report import render_clean_report


@pytest.mark.parametrize("cap", [0, 1, 2, 3])
@pytest.mark.parametrize("target", ["a", "c"])
def test_rename_swap_or_chain_keeps_exact_totals_with_no_detail(cap, target):
    df = pd.DataFrame({"a": [" x ", " y "], "b": [" m ", " n "]})
    recipe = cf.Recipe.from_dict({
        "columns": {
            "a": {"ops": ["strip_whitespace"], "rename_to": "b"},
            "b": {"ops": ["strip_whitespace"], "rename_to": target},
        },
        "validate": [{"column": "b", "check": "in [x]"}],
    })
    with pytest.warns(cf.CleanFrameWarning, match="truncated"):
        result = cf.execute(recipe, df, max_diff_changes=cap)
    diff = result.diff
    assert result.lineage == {"b": "a", target: "b"}
    assert diff.renamed_columns == {"a": "b", "b": target}
    assert diff.removed_columns == [] and diff.added_columns == []
    assert diff.change_counts == {"b": 2, target: 2}
    assert diff.changed_columns == ["b", target] and not diff.is_empty()
    assert diff.changed_cells == 4 and len(diff.changes) == cap
    assert diff.render(color=False).count("(2 changed)") == 2
    assert "No changes" not in diff.render()
    html = render_clean_report(diff)
    assert html.count("2 changed</span>") == 2 and f"limited to {cap} of 4" in html
    assert "No cell values changed" not in html
    payload = _diff_dict(diff, {})
    assert payload["changes_by_column_exact"] and payload["changes_by_column"] == diff.change_counts
    assert payload["preview_truncated"] and len(payload["preview"]) == cap
    assert [c.before for c in diff.changes] == [" x ", " y ", " m ", " n "][:cap]


@pytest.mark.parametrize("content,read,reason", [
    ("id,note\n1,hello\n2,bad\x00value\n", {}, "NUL"),
    ("id,name,name\n1,A,B\n", {}, "duplicate"),
    ('id,"line one\nline two",id\n1,A,B\n', {}, "duplicate"),
    ('""\nx\n', {}, "empty column"),
    ("\t\nid\tname\n1\tA\n", {"sep": "\t"}, "empty column"),
    ("id,name\n1,A\n", {"nrows": -1}, "nrows"),
    ("id,name\n1,A\n", {"sep": "::"}, "sep"),
    ("\n\nid,name,name\n1,A,B\n", {}, "duplicate"),
    ("title\nid,name,name\n1,A,B\n", {"header_row": 1}, "duplicate"),
    ("id,,name\n1,A,B\n", {}, "empty column"),
    ("id,name\n1,A,important\n", {}, "3 fields"),
    ("id,name\n1,A,NA\n", {}, "3 fields"),
    ("id,name\n1,A,\n2,B,NULL\n", {}, "3 fields"),
    ("id,name\n1,A\n", {"encoding": "bogus-codec"}, "bogus-codec"),
    ("id,name\n    \n1,A,important\n", {"nrows": 1}, "3 fields"),
    ("id,name\n1,A\n2,B,extra\n", {"columns": ["id"]}, "3 fields"),
    ("id,name\n1,A\n", {"skiprows": 5}, "no data rows"),
])
def test_read_guards_are_shared_even_without_drift(tmp_path, content, read, reason):
    src = tmp_path / "bad.csv"
    src.write_text(content, encoding="utf-8")
    recipe = cf.Recipe.from_dict({"read": read})
    with pytest.raises(cf.CleanFrameError, match=reason):
        cf.apply_recipe(src, recipe, check_drift=False)
    with pytest.raises(cf.CleanFrameError, match=reason):
        cf.stream_apply(recipe, src, tmp_path / "out.csv", check_drift=False, chunksize=1)
    assert list(tmp_path.iterdir()) == [src]


@pytest.mark.parametrize("value", [
    "a" * 140_000 + ', "abc"', "q" * 75_000 + "\n" + "p" * 75_000, "," * 140_000,
], ids=["long", "multiline", "delimiters"])
def test_large_csv_fields_keep_contents_and_surplus_field_checks(tmp_path, value):
    import csv

    limit = csv.field_size_limit()
    src = tmp_path / "notes.csv"
    frame = pd.DataFrame({"id": [1], "note": [value]})
    frame.to_csv(src, index=False)
    recipe = {"read": {"columns": ["id", "note"]}}
    result = cf.apply_recipe(src, recipe, check_drift=False)
    assert result.dataframe["note"].tolist() == [value]
    out = tmp_path / "out.csv"
    cf.stream_apply(recipe, src, out, chunksize=1, check_drift=False)
    assert pd.read_csv(out)["note"].tolist() == [value]
    src.write_text(src.read_text(encoding="utf-8") + "2,b,c\n", encoding="utf-8")
    with pytest.raises(cf.CleanFrameError, match="3 fields"):
        cf.stream_apply(recipe, src, None, chunksize=1, check_drift=False)
    assert csv.field_size_limit() == limit


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_real_nul_in_wide_text_is_rejected(tmp_path, encoding):
    src = tmp_path / "wide.csv"
    src.write_text("id,name\n1,before\x00after\n", encoding=encoding)
    recipe = {"read": {"encoding": encoding}}
    with pytest.raises(cf.CleanFrameError, match="NUL"):
        cf.apply_recipe(src, recipe, check_drift=False)
    with pytest.raises(cf.CleanFrameError, match="NUL"):
        cf.stream_apply(recipe, src, None, check_drift=False)


def test_leading_blanks_never_turn_skipped_data_into_the_header(tmp_path):
    src = tmp_path / "offset.csv"
    src.write_text("\n   \nid,name\n1,A\n2,B\n", encoding="utf-8")
    recipe = {"read": {"skiprows": 1}}
    assert cf.apply_recipe(src, recipe, check_drift=False).dataframe.to_dict("list") == {
        "id": [2], "name": ["B"],
    }
    out = tmp_path / "out.csv"
    cf.stream_apply(recipe, src, out, check_drift=False, chunksize=1)
    assert out.read_bytes() == b"id,name\n2,B\n"


def test_skiprows_counts_records_across_blank_lines_and_quoted_newlines(tmp_path):
    src = tmp_path / "offset.csv"
    src.write_text('id,name\n1,"A\nA"\n\n2,B\n3,C\n', encoding="utf-8", newline="\n")
    recipe = {"read": {"skiprows": [2]}}
    assert cf.apply_recipe(src, recipe, check_drift=False).dataframe.id.tolist() == [1, 3]
    out = tmp_path / "out.csv"
    cf.stream_apply(recipe, src, out, check_drift=False, chunksize=1)
    assert out.read_bytes() == b'id,name\n1,"A\nA"\n3,C\n'


def test_stream_uses_replay_types_and_row_limit_for_content_hash(tmp_path):
    from cleanframe.fingerprint import fingerprint_dataframe

    src = tmp_path / "ids.csv"
    src.write_text("id\n001\n002\n", encoding="utf-8")
    for read in ({"text": True}, {"nrows": 0}):
        recipe = cf.Recipe(read=read, source_fingerprint=fingerprint_dataframe(cf.read_frame(src, **read)))
        whole = cf.apply_recipe(src, recipe)
        streamed = cf.stream_apply(recipe, src, None, chunksize=1)
        assert whole.drift.findings == streamed.drift.findings == []
        assert whole.replay_counts() == streamed.replay_counts()


def test_quoted_whitespace_counts_as_data_for_nrows(tmp_path):
    src = tmp_path / "quoted.csv"
    src.write_text('id\n" "\n2,extra\n', encoding="utf-8")
    recipe = {"read": {"nrows": 1}}
    assert cf.stream_apply(recipe, src, None, check_drift=False).rows_in == 1


def test_width_scan_matches_csv_writer_for_quoted_and_multiline_records():
    import csv
    import io
    import random

    from cleanframe.dataio import _width_rows

    rng = random.Random(153)
    for delimiter in (",", "\t", ";", "|"):
        data = io.StringIO(newline="")
        writer = csv.writer(data, delimiter=delimiter)
        rows = [
            ["".join(rng.choices('x \t\r\nα"' + delimiter, k=rng.randrange(16)))
             for _ in range(rng.randrange(2, 10))]
            for _ in range(250)
        ]
        writer.writerows(rows)
        data.seek(0)
        assert [list(map(bool, row)) for row in _width_rows(data, delimiter)] == [
            list(map(bool, row)) for row in rows
        ]


def test_header_offset_utf16_and_empty_trailing_field_are_safe(tmp_path):
    src = tmp_path / "good.csv"
    src.write_text('title\nid;note\n001;"hello, world";\n002;second;\n', encoding="utf-16")
    recipe = {"read": {"header_row": 1, "encoding": "utf-16", "sep": ";", "text": True}}
    result = cf.apply_recipe(src, recipe, check_drift=False)
    assert result.dataframe.id.tolist() == ["001", "002"]
    out = tmp_path / "saved.tsv"
    preview = cf.stream_apply(recipe, src, None, chunksize=1, check_drift=False)
    assert preview.replay_counts() == result.replay_counts()
    assert list(tmp_path.iterdir()) == [src]
    cf.stream_apply(recipe, src, out, chunksize=1, check_drift=False)
    assert out.read_bytes() == cf.write_frame(result.dataframe, tmp_path / "ref.tsv").read_bytes()


def test_preview_keeps_forced_drift_and_refuses_quarantine_destination(tmp_path, capsys):
    src = tmp_path / "demo.csv"
    src.write_text("name\nAda\n", encoding="utf-8")
    recipe = cf.clean(src).recipe.save(tmp_path / "demo.yaml")
    src.write_text("name,extra\nAda,1\n", encoding="utf-8")
    args = ["apply", str(src), "--recipe", str(recipe), "--dry-run", "--json", "--chunksize", "1"]
    assert main(args) == 3
    assert json.loads(capsys.readouterr().out)["drift"]["has_drift"]
    assert main([*args, "--force"]) == 0
    assert json.loads(capsys.readouterr().out)["drift"]["has_drift"]
    assert main([*args, "--force", "--min-rows-out", "2"]) == 4
    assert json.loads(capsys.readouterr().out)["drift"]["has_drift"]
    with pytest.raises(cf.CleanFrameError, match="dry run"):
        cf.stream_apply(recipe, src, None, quarantine_path=tmp_path / "q.csv")
    assert set(tmp_path.iterdir()) == {src, recipe}


def test_cli_output_aliases_fail_before_any_write(tmp_path):
    src = tmp_path / "sample.csv"
    src.write_text("name\nAda\n", encoding="utf-8")
    recipe = cf.Recipe().save(tmp_path / "sample.recipe.yaml")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    for extra in ([], ["--chunksize", "1"]):
        args = ["apply", str(src), "--recipe", str(recipe), *extra]
        assert main([*args, "--quarantine", str(tmp_path / "sample.clean.csv")]) == 1
        assert main([*args, "--out", str(recipe), "--overwrite"]) == 1
    assert main(["clean", str(src), "--code", str(recipe), "--overwrite"]) == 1
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_writers_never_touch_a_preexisting_staging_name(tmp_path):
    src = tmp_path / "data.csv"
    src.write_text("name\nAda\n", encoding="utf-8")
    for name in ("clean.csv", "stream.csv", "recipe.yaml", "book.xlsx"):
        (tmp_path / (name + ".cf-tmp")).write_bytes(b"keep")
    recipe = cf.Recipe()
    frame = cf.read_frame(src)
    cf.write_frame(frame, tmp_path / "clean.csv")
    recipe.save(tmp_path / "recipe.yaml")
    cf.stream_apply(recipe, src, tmp_path / "stream.csv", check_drift=False)
    cf.clean_workbook({"data": frame}).save_data(tmp_path / "book.xlsx")
    assert [p.read_bytes() for p in tmp_path.glob("*.cf-tmp")] == [b"keep"] * 4
    assert not list(tmp_path.glob(".cf-*"))
