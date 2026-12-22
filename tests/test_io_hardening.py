"""Reading, streaming and writing: exact values, whole files, honest failures.

Each test guards a way a run used to finish quietly with the wrong rows, the wrong
digits or the wrong exit code. The recurring check is the streaming contract: a
chunked replay writes what a whole-file replay writes, or refuses.
"""

from __future__ import annotations

import bz2
import gzip
import json
import lzma
import os
import random
import re
import stat
import subprocess
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import cleanframe as cf
from cleanframe import _chunk_state, _util, cli
from cleanframe._textparse import _WORD_RE, _cap_word, title_case_text
from cleanframe.dataio import _check_row_widths, json_lines, read_frame, write_frame
from cleanframe.errors import CleanFrameError, CleanFrameWarning, OutputError
from cleanframe.streaming import stream_apply

BIG = 2**53 + 1  # the first whole number a float64 cannot hold


def recipe(columns: dict | None = None, **extra) -> cf.Recipe:
    return cf.Recipe.from_dict({"version": 1, "columns": columns or {}, **extra})


def both(src: Path, rec: cf.Recipe, tmp_path: Path, suffix: str = ".csv", chunksize: int = 2):
    """The bytes a whole-file and a streamed replay write, with their counts checked."""
    whole = cf.apply_recipe(src, rec, check_drift=False)
    a, b = tmp_path / f"whole{suffix}", tmp_path / f"stream{suffix}"
    write_frame(whole.dataframe, a)
    summary = stream_apply(rec, src, b, chunksize=chunksize, check_drift=False)
    assert summary.replay_counts() == whole.replay_counts()
    return a.read_bytes(), b.read_bytes()


def jsonl(path: Path, values: list) -> Path:
    path.write_text("".join(json.dumps({"v": v}) + "\n" for v in values), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Reading: a value does not depend on where it stands in the file
# ---------------------------------------------------------------------------
def test_large_file_column_is_one_type(tmp_path):
    # Ten columns make pandas' parser blocks 65,536 rows long; the last block has text.
    n = 140_000
    src = tmp_path / "codes.csv"
    tail = ",1" * 9
    with open(src, "w", encoding="utf-8") as fh:
        fh.write("code," + ",".join(f"c{i}" for i in range(9)) + "\n")
        fh.writelines(f"{i % 70_000:05d}{tail}\n" for i in range(n))
        fh.write(f"K1A-0B1{tail}\n")
    df = read_frame(src)
    assert set(map(type, df["code"])) == {str}
    assert df["code"].iloc[1] == "00001"
    # 00001 at the top and 00001 in the text block are the same row.
    out = cf.apply_recipe(src, recipe(dedup={"subset": ["code"]}), check_drift=False)
    assert len(out.dataframe) == 70_001


def test_floats_are_read_to_the_last_digit(tmp_path):
    rng = random.Random(7)
    values = [rng.random() for _ in range(3_000)]
    src = tmp_path / "f.csv"
    src.write_text("v\n" + "\n".join(map(repr, values)) + "\n", encoding="utf-8", newline="")
    assert read_frame(src)["v"].tolist() == values
    whole, streamed = both(src, recipe(), tmp_path, chunksize=700)
    assert whole == streamed == src.read_bytes()


def test_code_too_large_for_a_float_stays_text(tmp_path):
    src = tmp_path / "c.csv"
    src.write_text("code,n\n1e5,1\n12E456,2\n,3\n7e2,4\n", encoding="utf-8")
    assert read_frame(src)["code"].tolist()[:2] == ["1e5", "12E456"]
    whole, streamed = both(src, recipe(), tmp_path)
    assert whole == streamed
    assert b"12E456" in whole
    src.write_text("v\ninf\n1.5\n-Infinity\n", encoding="utf-8")  # spelled out: a number
    assert read_frame(src)["v"].tolist() == [np.inf, 1.5, -np.inf]


# ---------------------------------------------------------------------------
# Whole numbers a float64 would round
# ---------------------------------------------------------------------------
def id_file(path: Path, values: list) -> Path:
    frame = pd.DataFrame({"id": pd.array(values, dtype="Int64"), "n": range(len(values))})
    if path.suffix == ".csv":
        frame.to_csv(path, index=False)
        return path
    pa = pytest.importorskip("pyarrow")
    # Built in Arrow: pandas metadata would restore Int64 by itself.
    table = pa.table({"id": pa.array(values, pa.int64()), "n": list(range(len(values)))})
    if path.suffix == ".parquet":
        import pyarrow.parquet as pq

        pq.write_table(table, path)
    elif path.suffix == ".arrow":
        with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_stream(sink, table.schema) as out:
            out.write_table(table)
    else:
        import pyarrow.feather as feather

        feather.write_feather(table, str(path))
    return path


IDS = [BIG, None, 5, -(2**60) - 1, None, 2**63 - 1, 7]


@pytest.mark.parametrize("suffix", [".csv", ".parquet", ".feather", ".arrow"])
@pytest.mark.parametrize(
    "ops",
    [
        [],
        ["strip_whitespace", "title_case"],
        [{"to_na": ["-"]}],
        [{"round": 2}],
        [{"cast": "string"}],
        [{"cast": "int"}],
        [{"fill_na": 0}],
        [{"normalize_values": {"7": 8}}],
    ],
    ids=str,
)
def test_large_ids_with_blanks_are_exact(tmp_path, suffix, ops):
    src = id_file(tmp_path / f"ids{suffix}", IDS)
    rec = recipe({"id": {"ops": ops}} if ops else {})
    out = cf.apply_recipe(src, rec, check_drift=False)
    kept = [int(v) for v in out.dataframe["id"] if not pd.isna(v)]
    if ops == [{"fill_na": 0}]:
        kept = [v for v in kept if v != 0]
    expected = [v for v in IDS if v is not None]
    if ops == [{"normalize_values": {"7": 8}}]:
        expected[-1] = kept[-1]  # whether "7" matches the number 7 is not this test's business
    assert kept == expected
    for suffix_out in (".csv", ".jsonl"):
        for chunksize in (1, 2, 3, 100):
            whole, streamed = both(src, rec, tmp_path, suffix_out, chunksize)
            assert whole == streamed
            assert str(BIG).encode() in whole


def test_large_ids_survive_parquet_output(tmp_path):
    pytest.importorskip("pyarrow")
    src = id_file(tmp_path / "ids.csv", IDS)
    whole, streamed = both(src, recipe(), tmp_path, ".parquet")
    assert whole == streamed
    import pyarrow.parquet as pq

    assert pq.read_table(tmp_path / "whole.parquet").column("id").to_pylist() == IDS


@pytest.mark.parametrize("value", [0.5, "unknown", True])
def test_filling_large_ids_with_another_kind_keeps_them(tmp_path, value):
    src = id_file(tmp_path / "ids.csv", IDS)
    rec = recipe({"id": {"ops": [{"fill_na": value}]}})
    out = cf.apply_recipe(src, rec, check_drift=False)
    assert out.dataframe["id"].tolist()[:2] == [BIG, value]
    whole, streamed = both(src, rec, tmp_path)
    assert whole == streamed
    namespace: dict = {}
    exec(cf.generate_code(rec), namespace)  # noqa: S102 - our own exported module
    assert namespace["clean"](read_frame(src))["id"].tolist() == out.dataframe["id"].tolist()


def test_mean_fill_of_large_ids_still_runs(tmp_path):
    src = id_file(tmp_path / "ids.csv", IDS)
    out = cf.apply_recipe(src, recipe({"id": {"ops": [{"fill_na": {"strategy": "mean"}}]}}), check_drift=False)
    assert out.dataframe["id"].notna().all()
    assert out.dataframe["id"].iloc[0] == BIG


@pytest.mark.parametrize(
    "text",
    [
        "1\n\n3\n",  # small numbers and a blank
        f"{BIG}\n\n1.5\n",  # a fraction: really a float column
    ],
)
def test_other_float_columns_keep_their_type(tmp_path, text):
    src = tmp_path / "x.csv"
    src.write_text("v,n\n" + "".join(f"{line},0\n" for line in text.splitlines()), encoding="utf-8")
    assert read_frame(src)["v"].dtype == "float64"
    whole, streamed = both(src, recipe(), tmp_path)
    assert whole == streamed


def test_whole_numbers_beyond_64_bits_are_exact_or_refused(tmp_path):
    src = tmp_path / "x.csv"
    src.write_text(f"v,n\n{BIG},0\n,0\n{2**70},0\n", encoding="utf-8")
    # Text before pandas 3, Python integers since: a chunked read cannot tell the latter.
    assert [str(v) for v in read_frame(src)["v"].dropna()] == [str(BIG), str(2**70)]
    for chunksize in (1, 2):
        try:
            whole, streamed = both(src, recipe(), tmp_path, chunksize=chunksize)
        except CleanFrameError as exc:
            assert "text=True" in str(exc)
        else:
            assert whole == streamed


def test_diff_reports_a_rounded_id():
    before = pd.Series([BIG, None], dtype="Int64")
    after = before.astype("float64")
    from cleanframe.diff import _changed_mask

    assert _changed_mask(before, after).tolist() == [True, False]


def _planned_as(src: Path, dtype: str, *, baseline: bool) -> cf.Recipe:
    rec = cf.clean(src).recipe
    rec.source_fingerprint["dtypes"]["id"] = dtype
    if not baseline:
        rec.source_fingerprint.pop("null_share")  # recipes before 0.9 have none
    return rec


@pytest.mark.parametrize("baseline", [True, False])
@pytest.mark.parametrize(
    "planned, ids, stops",
    [
        ("float64", IDS, False),
        ("Int64", [1, None, 3], False),
        ("Int64", IDS, False),
    ],
)
def test_int64_ids_are_not_drift(tmp_path, planned, ids, stops, baseline):
    rec = _planned_as(id_file(tmp_path / "plan.csv", IDS), planned, baseline=baseline)
    src = id_file(tmp_path / "ids.csv", ids)
    assert cf.apply_recipe(src, rec, on_drift="ignore").drift.has_drift is stops
    summary = stream_apply(rec, src, tmp_path / "o.csv", chunksize=2, on_drift="ignore")
    assert summary.drift.has_drift is stops


def test_ids_that_become_decimals_are_drift(tmp_path):
    rec = _planned_as(id_file(tmp_path / "plan.csv", IDS), "Int64", baseline=True)
    src = tmp_path / "ids.csv"
    src.write_text("id,n\n1.5,0\n,1\n2,2\n", encoding="utf-8")
    assert cf.apply_recipe(src, rec, on_drift="ignore").drift.by_kind("dtype_change")
    assert cf.apply_recipe(src, rec, on_drift="ignore").drift.has_drift
    assert stream_apply(rec, src, None, chunksize=2, on_drift="ignore").drift.has_drift


# ---------------------------------------------------------------------------
# Damaged input
# ---------------------------------------------------------------------------
def _csv_bytes(rows: int = 60_000) -> bytes:
    rng = random.Random(3)
    return ("a,b\n" + "".join(f"{i},{rng.random()}\n" for i in range(rows))).encode()


@pytest.mark.parametrize("suffix", [".zst", ".gz", ".bz2", ".xz"])
@pytest.mark.parametrize("inner", [".csv", ".jsonl"])
def test_cut_archive_is_an_error(tmp_path, suffix, inner):
    if inner == ".csv":
        data = _csv_bytes()
    else:
        data = "".join(json.dumps({"a": i, "b": random.random()}) + "\n" for i in range(40_000)).encode()
    if suffix == ".zst":
        zstandard = pytest.importorskip("zstandard")
        packed = zstandard.ZstdCompressor().compress(data)
    else:
        packed = {".gz": gzip.compress, ".bz2": bz2.compress, ".xz": lzma.compress}[suffix](data)
    src = tmp_path / f"in{inner}{suffix}"
    src.write_bytes(packed[: len(packed) // 2])
    out = tmp_path / "out.csv"
    with pytest.raises(CleanFrameError):
        cf.apply_recipe(src, recipe(), check_drift=False)
    with pytest.raises(CleanFrameError, match=r"in\.(csv|jsonl)"):
        stream_apply(recipe(), src, out, chunksize=10_000, check_drift=False)
    assert not out.exists()
    (tmp_path / "r.yaml").write_text("version: 1\ncolumns: {}\n", encoding="utf-8")
    for extra in ([], ["--chunksize", "10000"]):
        argv = ["apply", str(src), "--recipe", str(tmp_path / "r.yaml"), "--out", str(out)]
        assert cli.main([*argv, "--no-drift-check", *extra]) == cli.EXIT_ERROR
    assert not out.exists()


def test_zst_of_several_frames_reads_to_the_end(tmp_path):
    zstandard = pytest.importorskip("zstandard")
    data = _csv_bytes(9_000)
    cut = data.index(b"\n", len(data) // 2) + 1
    pack = zstandard.ZstdCompressor().compress
    skippable = b"\x50\x2a\x4d\x18\x04\x00\x00\x00meta"
    src = tmp_path / "in.csv.zst"
    src.write_bytes(pack(data[:cut]) + skippable + pack(data[cut:]) + pack(b""))
    assert len(read_frame(src)) == 9_000
    whole, streamed = both(src, recipe(), tmp_path, chunksize=2_000)
    assert whole == streamed == data


def test_corrupt_parquet_page_is_an_error(tmp_path):
    pytest.importorskip("pyarrow")
    src = tmp_path / "p.parquet"
    pd.DataFrame({"a": np.arange(50_000), "t": [f"x{i}" for i in range(50_000)]}).to_parquet(src)
    raw = bytearray(src.read_bytes())
    raw[5_000:9_000] = b"\xff" * 4_000
    src.write_bytes(raw)
    with pytest.raises(CleanFrameError):
        stream_apply(recipe(), src, tmp_path / "o.csv", chunksize=10_000, check_drift=False)


# ---------------------------------------------------------------------------
# Field counts
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("rows", ["1,2\n3,4,\n5,6\n", "1,2,\n3,4\n", "1,2\n3,4,,\n5,6,\n"])
def test_trailing_delimiters_are_padding_on_any_row(tmp_path, rows):
    src = tmp_path / "pad.csv"
    src.write_text("a,b\n" + rows, encoding="utf-8")
    assert read_frame(src).shape == (rows.count("\n"), 2)
    whole, streamed = both(src, recipe(), tmp_path, chunksize=1)
    assert whole == streamed


def test_a_surplus_value_is_still_refused(tmp_path):
    src = tmp_path / "wide.csv"
    src.write_text("a,b\n1,2\n3,4,\n5,6,7\n", encoding="utf-8")
    with pytest.raises(CleanFrameError, match="fields"):
        read_frame(src)
    with pytest.raises(CleanFrameError, match="data row 3 has 3 fields"):
        stream_apply(recipe(), src, tmp_path / "o.csv", check_drift=False)


def _reference_width_error(text: str) -> bool:
    import csv
    import io

    rows = [r for r in csv.reader(io.StringIO(text)) if r and not (len(r) == 1 and not r[0].strip())]
    return any(any(r[len(rows[0]) :]) for r in rows[1:])


def test_width_check_agrees_with_the_csv_module(tmp_path):
    rng = random.Random(11)
    fields = ["", "x", "1", '"q,r"', '"a"",""b"', 'x"y', '"""q"""', '"p"q', '"a\nb"', '"say ""hi"""', '""']
    src = tmp_path / "w.csv"
    for _ in range(1500):
        rows = [",".join(rng.choice(fields) for _ in range(rng.randint(1, 5))) for _ in range(rng.randint(1, 6))]
        text = "a,b,c\n" + "\n".join(rows) + "\n"
        src.write_text(text, encoding="utf-8", newline="")
        kwargs = {"encoding": "utf-8", "sep": ","}
        try:
            _check_row_widths(src, kwargs, chunked=True)
            refused = False
        except CleanFrameError:
            refused = True
        assert refused == _reference_width_error(text), text


# ---------------------------------------------------------------------------
# Streamed result types
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("suffix", [".csv", ".jsonl", ".parquet"])
@pytest.mark.parametrize(
    "values, ops",
    [
        ([5, 6, 2.5, 7], [{"round": 2}]),
        ([5, 6, 2.5, 7, "x"], [{"remove_symbols": ["$"]}, {"round": 1}]),
        ([True, False, None, True], [{"round": 0}]),
        (["5", "6", None, "$7"], ["normalize_phone", {"round": 1}]),
        ([5, None, 2.5, 7, 8, 9], [{"fill_na": 0}]),
        ([5, 6, None, 7.5, 1, 2], [{"fill_na": 0}, {"cast": "string"}]),
        ([True, None, False, True], [{"fill_na": False}]),
        ([None, None, "a", "b"], [{"fill_na": 0}]),
        (["yes", "no", None, "yes"], [{"normalize_values": {"yes": 1, "no": 0}}]),
        (["yes", "no", "maybe", "yes"], [{"normalize_values": {"yes": 1, "no": 0.5}}]),
        (["yes", "yes", "no", "no"], [{"normalize_values": {"yes": True, "no": 2}}]),
        ([1, 2, None, 4], ["strip_whitespace"]),
        ([1, 2, 3, None], [{"normalize_values": {"x": "y"}}, {"cast": "string"}]),
    ],
    ids=str,
)
def test_ops_give_a_chunk_the_whole_file_type(tmp_path, values, ops, suffix):
    if suffix == ".parquet":
        pytest.importorskip("pyarrow")
    src = jsonl(tmp_path / "in.jsonl", values)
    rec = recipe({"v": {"ops": ops}})
    try:
        whole = cf.apply_recipe(src, rec, check_drift=False).dataframe
        write_frame(whole, tmp_path / f"probe{suffix}")
    except OutputError:
        pytest.skip("a whole-file run cannot write these mixed values to Parquet")
    for chunksize in (1, 2, 3):
        a, b = both(src, rec, tmp_path, suffix, chunksize)
        assert a == b


def test_blanking_failed_numbers_gives_every_chunk_one_type(tmp_path):
    src = tmp_path / "n.csv"
    src.write_text("v\n1\n2\n3\n99\n5\n6\n", encoding="utf-8")
    rec = recipe(validate=[{"column": "v", "check": "< 50", "on_fail": "null"}])
    whole, streamed = both(src, rec, tmp_path)
    assert whole == streamed
    assert whole.startswith(b"v\n1.0\n")


def test_long_file_maps_text_to_numbers_like_a_whole_run(tmp_path):
    # From 2,000 rows a whole-file run maps distinct values once, which types them as decimals.
    src = tmp_path / "yn.csv"
    src.write_text("v,n\n" + "yes,1\nno,2\n" * 1_500, encoding="utf-8")
    rec = recipe({"v": {"ops": [{"normalize_values": {"yes": 1, "no": 0}}]}})
    whole, streamed = both(src, rec, tmp_path, chunksize=700)
    assert whole == streamed


def test_unknown_whole_file_type_is_refused(tmp_path):
    @cf.register_op("io_hardening_as_read", streamable=True)
    def as_read(series: pd.Series) -> pd.Series:
        return series.infer_objects()

    try:
        src = jsonl(tmp_path / "in.jsonl", [1, 2, 2.5, 3.5])
        out = tmp_path / "o.csv"
        out.write_text("previous", encoding="utf-8")
        with pytest.raises(CleanFrameError, match="io_hardening_as_read.*float64 and int64.*text=True"):
            stream_apply(recipe({"v": {"ops": ["io_hardening_as_read"]}}), src, out, chunksize=2, check_drift=False)
        assert out.read_text(encoding="utf-8") == "previous"
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".cf-")] == []
    finally:
        from cleanframe.ops import OP_REGISTRY

        OP_REGISTRY.pop("io_hardening_as_read", None)


def test_ints_beside_text_in_one_chunk_stream(tmp_path):
    # One parser block of digits and one with text used to read as "integers past 64 bits".
    src = tmp_path / "c.csv"
    tail = ",1" * 9
    with open(src, "w", encoding="utf-8") as fh:
        fh.write("code," + ",".join(f"c{i}" for i in range(9)) + "\n")
        fh.writelines(f"{i}{tail}\n" for i in range(70_000))
        fh.write(f"K1A{tail}\n")
    whole, streamed = both(src, recipe(), tmp_path, chunksize=100_000)
    assert whole == streamed


@pytest.mark.parametrize("kind", ["string", "category"])
def test_number_format_drift_is_seen_in_typed_text(tmp_path, kind):
    pytest.importorskip("pyarrow")
    plan, src = tmp_path / "a.parquet", tmp_path / "b.parquet"
    pd.DataFrame({"amt": pd.Series(["1,200.50", "3,400.00"] * 25, dtype=kind)}).to_parquet(plan)
    pd.DataFrame({"amt": pd.Series(["1.200,50", "3.400,00"] * 25, dtype=kind)}).to_parquet(src)
    rec = recipe({"amt": {"ops": ["parse_number"]}})
    rec.source_fingerprint = cf.clean(plan).recipe.source_fingerprint
    whole = cf.apply_recipe(src, rec, on_drift="ignore").drift
    streamed = stream_apply(rec, src, None, chunksize=20, on_drift="ignore").drift
    assert whole.by_kind("number_format_drift")
    assert streamed.by_kind("number_format_drift")


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_output_permissions(tmp_path):
    frame = pd.DataFrame({"a": [1]})
    new, old = tmp_path / "new.csv", tmp_path / "old.csv"
    write_frame(frame, new)
    plain = tmp_path / "plain"
    plain.touch()
    assert stat.S_IMODE(new.stat().st_mode) == stat.S_IMODE(plain.stat().st_mode)
    old.touch()
    old.chmod(0o640)
    write_frame(frame, old)
    assert stat.S_IMODE(old.stat().st_mode) == 0o640


def test_json_keeps_small_and_long_numbers(tmp_path):
    values = [1.23e-12, 1 / 3, 8.13, 34567.89, None, 0.1]
    src = tmp_path / "in.csv"
    src.write_text("x,n\n" + "".join(f"{'' if v is None else repr(v)},1\n" for v in values), encoding="utf-8")
    whole, streamed = both(src, recipe(), tmp_path, ".jsonl")
    assert whole == streamed
    lines = whole.decode().splitlines()
    assert json.loads(lines[0])["x"] == 1.23e-12
    assert json.loads(lines[1])["x"] == pytest.approx(1 / 3, abs=1e-15)
    # What 10 decimals already gave exactly keeps its spelling.
    assert '"x":8.13,' in lines[2]
    assert '"x":34567.89,' in lines[3]
    write_frame(read_frame(src), tmp_path / "o.json")
    assert json.loads((tmp_path / "o.json").read_text(encoding="utf-8"))[0]["x"] == 1.23e-12


def test_json_lines_matches_pandas_when_ten_decimals_are_enough():
    frame = pd.DataFrame({"p": [1.25, None, 3e20], "t": ["a\nb", "é/", None], "b": [True, None, 1.5]})
    assert json_lines(frame) == frame.to_json(orient="records", lines=True, force_ascii=False, date_format="iso")


@pytest.fixture
def held(tmp_path):
    src = tmp_path / "in.csv"
    src.write_text("a,n\nx,1\ny,-1\n", encoding="utf-8")
    rec = tmp_path / "r.yaml"
    rec.write_text(
        "version: 1\ncolumns: {}\nvalidate:\n- {column: n, check: '>= 0', on_fail: quarantine}\n",
        encoding="utf-8",
    )
    return src, rec


@pytest.mark.parametrize("bad", ["q.data", "q.xls", "q.xlsm", "q.parquet.gz"])
def test_bad_quarantine_name_fails_before_any_output(tmp_path, held, bad):
    src, rec = held
    out = tmp_path / "o.csv"
    out.write_text("previous", encoding="utf-8")
    argv = ["apply", str(src), "--recipe", str(rec), "--no-drift-check", "--out", str(out)]
    assert cli.main([*argv, "--quarantine", str(tmp_path / bad)]) == cli.EXIT_ERROR
    assert out.read_text(encoding="utf-8") == "previous"


def test_quarantine_that_cannot_be_written_leaves_the_output_alone(tmp_path, held):
    src, rec = held
    out, q = tmp_path / "o.csv", tmp_path / "q.csv"
    q.mkdir()
    argv = ["apply", str(src), "--recipe", str(rec), "--no-drift-check", "--out", str(out)]
    assert cli.main([*argv, "--quarantine", str(q)]) == cli.EXIT_ERROR
    assert not out.exists()


def test_clean_with_a_bad_output_name_writes_no_recipe(tmp_path, held):
    src, _ = held
    made = tmp_path / "new.yaml"
    assert cli.main(["clean", str(src), "--recipe", str(made), "--out", str(tmp_path / "x.data")]) == cli.EXIT_ERROR
    assert not made.exists()


@pytest.fixture
def workbook(tmp_path):
    pytest.importorskip("openpyxl")
    src = tmp_path / "wb.xlsx"
    with pd.ExcelWriter(src, engine="openpyxl") as xl:
        for name in ("S1", "S2"):
            pd.DataFrame({"n": [1, -1]}).to_excel(xl, sheet_name=name, index=False)
    rule = [{"column": "n", "check": ">= 0", "on_fail": "quarantine"}]
    sheets = {"S1": {"version": 1, "columns": {}, "validate": rule}, "S2": {"version": 1, "columns": {}}}
    return src, cf.WorkbookRecipe.from_dict({"sheets": sheets})


@pytest.mark.parametrize("name", ["o.csv", "o.xls", "o.xlsm"])
def test_workbook_is_written_as_xlsx_only(tmp_path, workbook, name):
    src, rec = workbook
    result = cf.apply_workbook(src, rec, check_drift=False)
    with pytest.raises(OutputError, match=r"\.xlsx"):
        result.save_data(tmp_path / name)
    rec.save(tmp_path / "r.yaml")
    argv = ["apply", str(src), "--recipe", str(tmp_path / "r.yaml"), "--no-drift-check"]
    assert cli.main([*argv, "--out", str(tmp_path / name)]) == cli.EXIT_ERROR
    assert not (tmp_path / name).exists()


def test_workbook_that_cannot_be_written_is_an_output_error(tmp_path, workbook):
    src, rec = workbook
    target = tmp_path / "taken.xlsx"
    target.mkdir()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(OutputError, match="taken.xlsx"):
            cf.apply_workbook(src, rec, check_drift=False).save_data(target)


def test_workbook_says_that_quarantined_rows_were_not_saved(tmp_path, workbook):
    src, rec = workbook
    result = cf.apply_workbook(src, rec, check_drift=False)
    with pytest.warns(CleanFrameWarning, match=r"1 row\(s\) quarantined .* not saved: S1 \(1\)"):
        result.save_data(tmp_path / "o.xlsx")
    assert (tmp_path / "o.xlsx").exists()


# ---------------------------------------------------------------------------
# A reader that goes away
# ---------------------------------------------------------------------------
def _run_with_closed_stdout(argv: list[str], cwd: Path) -> int:
    root = Path(cf.__file__).resolve().parents[1]
    path = os.pathsep.join(p for p in (str(root), os.environ.get("PYTHONPATH")) if p)
    run = subprocess.Popen(
        [sys.executable, "-m", "cleanframe", *argv],
        cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": path},
    )
    assert run.stdout is not None
    run.stdout.close()
    return run.wait(timeout=120)


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_closed_pipe_keeps_the_exit_code(tmp_path, json_flag):
    plan, drifted = tmp_path / "a.csv", tmp_path / "b.csv"
    plan.write_text("a,b\n" + "x,1\n" * 20, encoding="utf-8")
    # Enough findings to fill the pipe's buffer.
    extra = ",".join(f"new_column_{i}" for i in range(400))
    drifted.write_text(f"a,b,{extra}\n" + "x,1" + ",1" * 400 + "\n", encoding="utf-8")
    rec = tmp_path / "r.yaml"
    cf.clean(plan).recipe.save(rec)
    argv = ["apply", "b.csv", "--recipe", "r.yaml", "--out", "o.csv", *json_flag]
    assert _run_with_closed_stdout(argv, tmp_path) == cli.EXIT_DRIFT
    assert not (tmp_path / "o.csv").exists()
    assert _run_with_closed_stdout([*argv, "--force"], tmp_path) == cli.EXIT_OK
    assert (tmp_path / "o.csv").exists()


def test_a_full_disk_on_stdout_is_not_a_closed_pipe():
    class Full:
        def write(self, text):
            raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space"):
        cli._PipeGuard(Full()).write("x")


# ---------------------------------------------------------------------------
# Speed work: same results
# ---------------------------------------------------------------------------
def test_title_case_shortcut_changes_nothing():
    rng = random.Random(5)
    for _ in range(20_000):
        text = "".join(rng.choice("aBzQ .,&/()-  '’é1_\t") for _ in range(rng.randint(0, 12)))
        collapsed = re.sub(r"\s+", " ", text).strip()
        assert title_case_text(text) == _WORD_RE.sub(lambda m: _cap_word(m.group(0)), collapsed)


def test_stream_parses_a_repeated_value_once():
    calls: list = []
    log = calls.append  # a closure over a method: no key, so never cached

    def plain(value):
        return value.upper() if isinstance(value, str) else value

    def make(suffix: str):
        return lambda v: v + suffix if isinstance(v, str) else v

    state = _chunk_state.StreamState(rows=10_000)
    assert state.cached(lambda v: log(v)) is not None
    assert _chunk_state._function_key(lambda v: log(v)) is None
    assert _chunk_state._function_key(make("a")) == _chunk_state._function_key(make("a"))
    assert _chunk_state._function_key(make("a")) != _chunk_state._function_key(make("b"))
    series = pd.Series(["a", "b", None, "a"] * 3, dtype=object)
    with _chunk_state.streaming(state):
        first = _util.map_pure(series, plain)
        known = state._cache[_chunk_state._function_key(plain)]
        assert known == {"a": "A", "b": "B"}
        known["a"] = "cached"
        assert _util.map_pure(series, plain).tolist()[0] == "cached"
    assert first.dropna().tolist() == ["A", "B", "A"] * 3
    assert _chunk_state.current() is None


def test_cache_tells_equal_keys_of_other_types_apart():
    def make(value):
        return lambda v: value

    keys = [_chunk_state._function_key(make(v)) for v in (1, True, 1.0, "1", 0.0, -0.0)]
    assert len(set(keys)) == len(keys)


def test_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(_chunk_state, "CACHE_VALUES", 10)
    monkeypatch.setattr(_chunk_state, "CACHE_TOTAL", 15)
    state = _chunk_state.StreamState(rows=10_000)
    for fn in (state.cached(lambda v: v), state.cached(lambda v: v + "")):
        assert fn("long" * 100) == "long" * 100
        assert [fn(str(i)) for i in range(50)] == [str(i) for i in range(50)]
    assert [len(known) for known in state._cache.values()] == [10, 5]
