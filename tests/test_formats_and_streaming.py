"""File formats, transparent compression, typed-input streaming and sampled planning."""

from __future__ import annotations

import bz2
import gzip
import json
import lzma
import subprocess
import sys
import zipfile
from pathlib import Path

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe.errors import CleanFrameError, OutputError

try:
    import pyarrow  # noqa: F401

    HAS_ARROW = True
except ImportError:  # the minimum-pins CI job runs without the [parquet] extra
    HAS_ARROW = False

needs_arrow = pytest.mark.skipif(not HAS_ARROW, reason="needs pyarrow ([parquet] extra)")
_ARROW_NAMES = ("parquet", "feather")


def _skip_without_arrow(*names: str) -> None:
    if not HAS_ARROW and any(a in n for n in names for a in _ARROW_NAMES):
        pytest.skip("needs pyarrow ([parquet] extra)")

ROWS = 23

RECIPE = {
    "version": 1,
    "columns": [
        {"source": "name", "ops": ["strip_whitespace", "title_case"]},
        {"source": "amount", "ops": [{"parse_number": {"thousands": ",", "decimal": ".", "symbols": ["$"]}}]},
        {"source": "email", "ops": ["normalize_email"]},
    ],
    "validate": [{"column": "email", "check": "valid_email", "on_fail": "quarantine"}],
}


def _frame() -> pd.DataFrame:
    n = ROWS
    return pd.DataFrame({
        "id": list(range(n)),
        # Integer with its only null in the last chunk: float64 when read whole.
        "late_null_int": [i if i != n - 2 else None for i in range(n)],
        # Boolean with its only null at the end: object when read whole.
        "late_null_bool": [bool(i % 2) if i != n - 1 else None for i in range(n)],
        "name": [f"  name {i} " if i % 5 else None for i in range(n)],
        "amount": [f"${i},000.50" if i % 3 else "" for i in range(n)],
        "email": [f"u{i}@ex.com" if i % 7 else "bad" for i in range(n)],
        "cat": pd.Categorical([["x", "y", "z"][i % 3] if i < 15 else "w" for i in range(n)]),
        "when": pd.date_range("2024-01-01", periods=n, freq="D"),
    })


def _jsonl_rows() -> list[dict]:
    rows = []
    for i in range(ROWS):
        row = {
            "id": i, "name": f"  name {i} " if i % 5 else None,
            "amount": f"${i},000.50" if i % 3 else "", "email": f"u{i}@ex.com" if i % 7 else "bad",
            "flag": bool(i % 2), "maybe_int": i if i != 20 else None,
            "bigint": 2**63 + i if i > 18 else i, "nested": {"k": i} if i % 4 == 0 else None,
            "fl": i / 2,
        }
        if i == 21:
            row["late_key"] = "only here"  # a key first seen in a late chunk
        if i == 3:
            del row["flag"]  # a key missing from one row
        rows.append(row)
    return rows


@pytest.fixture()
def recipe_path(tmp_path: Path) -> Path:
    path = tmp_path / "r.yaml"
    cf.Recipe.from_dict(RECIPE).save(path)
    return path


def _inputs(tmp_path: Path) -> dict[str, Path]:
    out = {}
    df = _frame()
    if HAS_ARROW:
        out["parquet"] = tmp_path / "in.parquet"
        df.to_parquet(out["parquet"], index=False, row_group_size=5)
        out["feather"] = tmp_path / "in.feather"
        df.to_feather(out["feather"])
    jsonl = tmp_path / "in.jsonl"
    jsonl.write_text("\n".join(json.dumps(r) for r in _jsonl_rows()) + "\n", encoding="utf-8")
    out["jsonl"] = jsonl
    out["jsonl.gz"] = tmp_path / "in.jsonl.gz"
    out["jsonl.gz"].write_bytes(gzip.compress(jsonl.read_bytes()))
    return out


# ---------------------------------------------------------------------------
# Compressed input
# ---------------------------------------------------------------------------
def _csv_bytes() -> bytes:
    return b"id,amount\n001,$1\n002,$2\n"


@pytest.mark.parametrize(
    ("name", "pack"),
    [
        ("a.csv.gz", gzip.compress),
        ("a.csv.bz2", bz2.compress),
        ("a.csv.xz", lzma.compress),
        ("a.gz", gzip.compress),  # no inner extension: extension-less text is CSV
    ],
)
def test_compressed_csv_reads_like_the_plain_file(tmp_path, name, pack):
    plain = tmp_path / "a.csv"
    plain.write_bytes(_csv_bytes())
    packed = tmp_path / name
    packed.write_bytes(pack(_csv_bytes()))
    pd.testing.assert_frame_equal(cf.read_frame(packed), cf.read_frame(plain))
    a = cf.clean(str(packed))
    b = cf.clean(str(plain))
    pd.testing.assert_frame_equal(a.dataframe, b.dataframe)
    assert a.recipe.read == b.recipe.read


def test_zip_ignores_macos_junk_and_takes_format_from_its_member(tmp_path):
    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("export/data.tsv", "a\tb\n1\t2\n")
        z.writestr("__MACOSX/export/._data.tsv", "junk")
        z.writestr("export/.DS_Store", "junk")
    assert cf.read_frame(archive).to_dict("list") == {"a": [1], "b": [2]}


def test_zip_with_several_files_is_refused_with_their_names(tmp_path):
    archive = tmp_path / "two.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a.csv", "x\n1\n")
        z.writestr("b.csv", "x\n2\n")
    with pytest.raises(CleanFrameError, match=r"holds 2 files \(a.csv, b.csv\)"):
        cf.read_frame(archive)


def test_compressed_parquet_is_refused_not_guessed(tmp_path):
    path = tmp_path / "x.parquet.gz"
    path.write_bytes(gzip.compress(b"not parquet"))
    with pytest.raises(CleanFrameError, match="cannot be read through gzip"):
        cf.read_frame(path)


def test_empty_and_corrupt_compressed_files_get_clear_errors(tmp_path):
    empty = tmp_path / "e.csv.gz"
    empty.write_bytes(gzip.compress(b""))
    with pytest.raises(CleanFrameError, match="empty"):
        cf.read_frame(empty)
    corrupt = tmp_path / "c.csv.gz"
    corrupt.write_bytes(b"\x1f\x8b\x08\x00garbage")
    with pytest.raises(CleanFrameError):
        cf.clean(str(corrupt))


def test_compressed_jsonl_reads(tmp_path):
    path = tmp_path / "r.jsonl.bz2"
    path.write_bytes(bz2.compress(b'{"a": 1}\n{"a": 2}\n'))
    assert cf.read_frame(path)["a"].tolist() == [1, 2]


def test_zstd_roundtrip_or_clear_install_hint(tmp_path):
    df = pd.DataFrame({"a": ["x", "y"]})
    path = tmp_path / "o.csv.zst"
    try:
        import zstandard  # noqa: F401
    except ImportError:
        if sys.version_info < (3, 14):
            with pytest.raises(CleanFrameError, match="zstandard"):
                cf.write_frame(df, path)
            return
    cf.write_frame(df, path)
    pd.testing.assert_frame_equal(cf.read_frame(path), df)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------
def test_compressed_output_is_deterministic_and_reads_back(tmp_path):
    df = pd.DataFrame({"a": ["1", "2"], "b": ["x", None]})
    first = cf.write_frame(df, tmp_path / "one.csv.gz")
    second = cf.write_frame(df, tmp_path / "two.csv.gz")
    assert first.read_bytes() == second.read_bytes()  # no timestamp, no file name
    assert gzip.decompress(first.read_bytes()) == b"a,b\n1,x\n2,\n"
    zipped = cf.write_frame(df, tmp_path / "out.jsonl.zip")
    with zipfile.ZipFile(zipped) as z:
        assert z.namelist() == ["out.jsonl"]
    assert cf.read_frame(zipped)["b"].tolist() == ["x", None]


def test_formula_cells_are_still_escaped_in_compressed_csv(tmp_path):
    out = cf.write_frame(pd.DataFrame({"a": ["=SUM(A1)"]}), tmp_path / "o.csv.gz")
    assert b"'=SUM(A1)" in gzip.decompress(out.read_bytes())


def test_unknown_or_uncompressible_output_formats_are_refused(tmp_path):
    df = pd.DataFrame({"a": [1]})
    with pytest.raises(OutputError, match="unknown output format"):
        cf.write_frame(df, tmp_path / "out.data")
    with pytest.raises(OutputError, match="cannot be wrapped"):
        cf.write_frame(df, tmp_path / "out.parquet.gz")
    assert sorted(p.name for p in tmp_path.iterdir()) == []


@needs_arrow
def test_feather_roundtrip_keeps_types_and_requested_column_order(tmp_path):
    df = _frame()
    path = cf.write_frame(df, tmp_path / "f.feather")
    pd.testing.assert_frame_equal(cf.read_frame(path), df)
    picked = cf.read_frame(path, columns=["email", "id"])
    assert list(picked.columns) == ["email", "id"]
    with pytest.raises(CleanFrameError, match=r"not found in f.feather: \['nope'\]"):
        cf.read_frame(path, columns=["nope"])


# ---------------------------------------------------------------------------
# Error messages for bad text input
# ---------------------------------------------------------------------------
def test_ragged_row_names_the_line_and_field_counts(tmp_path):
    path = tmp_path / "ragged.csv"
    path.write_text("a,b\n1,2\n3\n4,5,6\n", encoding="utf-8")
    with pytest.raises(CleanFrameError, match="line 4 has 3 fields but the header has 2"):
        cf.read_frame(path)


def test_invalid_json_line_names_the_line(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text('{"a": 1}\n{"a": \n{"a": 3}\n', encoding="utf-8")
    with pytest.raises(CleanFrameError, match="line 2 is not valid JSON"):
        cf.read_frame(path)


# ---------------------------------------------------------------------------
# Streaming typed input
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["parquet", "feather", "jsonl", "jsonl.gz"])
@pytest.mark.parametrize("out_ext", [".csv", ".jsonl", ".parquet", ".feather", ".csv.gz"])
def test_streaming_typed_input_matches_whole_file_replay(tmp_path, recipe_path, kind, out_ext):
    _skip_without_arrow(kind, out_ext)
    src = _inputs(tmp_path)[kind]
    whole = cf.apply_recipe(src, recipe_path, check_drift=False)
    ref = cf.write_frame(whole.dataframe, tmp_path / f"ref{out_ext}")
    for chunksize in (1, 4, 7, 100):
        out = tmp_path / f"s{chunksize}{out_ext}"
        held = tmp_path / f"q{chunksize}{out_ext}"
        summary = cf.stream_apply(
            recipe_path, src, out, chunksize=chunksize, quarantine_path=held, check_drift=False
        )
        pd.testing.assert_frame_equal(cf.read_frame(out), cf.read_frame(ref))
        assert out.read_bytes() == ref.read_bytes(), (kind, out_ext, chunksize)
        assert summary.rows_out == len(whole.dataframe)
        assert summary.rows_quarantined == len(whole.quarantine) == len(cf.read_frame(held))
    assert not list(tmp_path.glob(".cf-*"))  # no staging files or Arrow segments left


@pytest.mark.parametrize("kind", ["parquet", "feather", "jsonl"])
@pytest.mark.parametrize(
    "read",
    [
        {"columns": ["email", "name"]},
        {"nrows": 9},
        {"skiprows": 4},
        {"skiprows": [1, 5, 22], "nrows": 10},
        {"skiprows": 3, "nrows": 0},
    ],
)
def test_streaming_typed_input_honours_the_recipe_read_selection(tmp_path, kind, read):
    _skip_without_arrow(kind)
    src = _inputs(tmp_path)[kind]
    recipe = cf.Recipe.from_dict({**RECIPE, "read": read})
    keep = read.get("columns")
    recipe.columns = [c for c in recipe.columns if keep is None or c.source in keep]
    whole = cf.apply_recipe(src, recipe, check_drift=False)
    ref = cf.write_frame(whole.dataframe.drop(columns=["mixed"], errors="ignore"), tmp_path / "ref.csv")
    for chunksize in (1, 4, 50):
        out = tmp_path / f"o{chunksize}.csv"
        cf.stream_apply(recipe, src, out, chunksize=chunksize, check_drift=False)
        assert out.read_bytes() == ref.read_bytes(), (kind, read, chunksize)


@pytest.mark.parametrize("kind", ["parquet", "feather", "jsonl"])
def test_streaming_a_planned_recipe_checks_drift_and_matches_apply(tmp_path, kind):
    _skip_without_arrow(kind)
    src = _inputs(tmp_path)[kind]
    planned = cf.clean(str(src)).recipe
    whole = cf.apply_recipe(src, planned)
    ref = cf.write_frame(whole.dataframe, tmp_path / "ref.csv")
    out = tmp_path / "o.csv"
    summary = cf.stream_apply(planned, src, out, chunksize=5)
    assert summary.drift is not None and not summary.drift.has_drift
    assert out.read_bytes() == ref.read_bytes()


@needs_arrow
def test_streaming_refuses_a_renamed_column_in_parquet_before_writing(tmp_path):
    src = tmp_path / "in.parquet"
    _frame().to_parquet(src, index=False)
    planned = cf.clean(str(src)).recipe
    _frame().rename(columns={"email": "mail"}).to_parquet(src, index=False)
    out = tmp_path / "o.csv"
    with pytest.raises(cf.DriftError):
        cf.stream_apply(planned, src, out, chunksize=5)
    assert not out.exists() and not list(tmp_path.glob(".cf-*"))


def test_streaming_refuses_json_arrays_and_non_object_lines(tmp_path, recipe_path):
    array = tmp_path / "a.json"
    array.write_text(json.dumps([{"email": "a@b.co"}]), encoding="utf-8")
    with pytest.raises(CleanFrameError, match="JSON Lines"):
        cf.stream_apply(recipe_path, array, tmp_path / "o.csv", check_drift=False)
    lines = tmp_path / "l.jsonl"
    lines.write_text('{"email": "a@b.co"}\n[1, 2]\n', encoding="utf-8")
    with pytest.raises(CleanFrameError, match="line 2 holds a JSON list"):
        cf.stream_apply(recipe_path, lines, tmp_path / "o.csv", check_drift=False)
    assert not (tmp_path / "o.csv").exists()


@needs_arrow
def test_streaming_output_format_errors(tmp_path, recipe_path):
    src = _inputs(tmp_path)["parquet"]
    with pytest.raises(CleanFrameError, match="Excel cannot be written in chunks"):
        cf.stream_apply(recipe_path, src, tmp_path / "o.xlsx", check_drift=False)
    with pytest.raises(CleanFrameError, match="cannot be wrapped"):
        cf.stream_apply(recipe_path, src, tmp_path / "o.parquet.gz", check_drift=False)


@needs_arrow
def test_failed_gate_leaves_no_partial_parquet_or_segments(tmp_path, recipe_path):
    src = _inputs(tmp_path)["parquet"]
    out = tmp_path / "o.parquet"
    with pytest.raises(cf.QualityGateFailure):
        cf.stream_apply(
            recipe_path, src, out, chunksize=3, check_drift=False,
            gate=cf.QualityGate(max_quarantined=0),
        )
    assert not out.exists()
    assert not list(tmp_path.glob(".cf-*"))


@needs_arrow
def test_streamed_parquet_gets_one_schema_when_a_column_starts_empty(tmp_path):
    src = tmp_path / "in.csv"
    pd.DataFrame({"note": [None] * 5 + ["late text"], "k": range(6)}).to_csv(src, index=False)
    recipe = cf.Recipe.from_dict({"version": 1, "columns": {"note": {"ops": ["strip_whitespace"]}}})
    out = tmp_path / "o.parquet"
    cf.stream_apply(recipe, src, out, chunksize=2, check_drift=False)
    whole = cf.apply_recipe(src, recipe, check_drift=False).dataframe
    ref = cf.write_frame(whole, tmp_path / "r.parquet")
    pd.testing.assert_frame_equal(cf.read_frame(out), cf.read_frame(ref))


def test_streaming_compressed_csv_matches_plain(tmp_path):
    plain = tmp_path / "in.csv"
    pd.DataFrame({"email": ["A@B.co", "bad", "c@d.co"] * 5}).to_csv(plain, index=False)
    packed = tmp_path / "in.csv.gz"
    packed.write_bytes(gzip.compress(plain.read_bytes()))
    recipe = cf.Recipe.from_dict(RECIPE)
    recipe.columns = [c for c in recipe.columns if c.source == "email"]
    a = cf.stream_apply(recipe, plain, tmp_path / "a.csv", chunksize=4, check_drift=False)
    b = cf.stream_apply(recipe, packed, tmp_path / "b.csv", chunksize=4, check_drift=False)
    assert (tmp_path / "a.csv").read_bytes() == (tmp_path / "b.csv").read_bytes()
    assert a.replay_counts() == b.replay_counts()


# ---------------------------------------------------------------------------
# Planning on a sample of a large file
# ---------------------------------------------------------------------------
def test_sample_rows_plans_on_a_sample_but_replays_every_row(tmp_path):
    src = tmp_path / "big.csv"
    pd.DataFrame({"email": [f"U{i}@EX.COM" for i in range(500)], "n": range(500)}).to_csv(src, index=False)
    result = cf.clean(str(src), sample_rows=50)
    assert len(result.dataframe) == 50
    assert "nrows" not in (result.recipe.read or {})
    assert result.recipe.meta["planned_on_rows"] == 50
    assert any("sample_rows=50" in line for line in result.log)
    replay = cf.apply_recipe(src, result.recipe)
    assert len(replay.dataframe) == 500


@pytest.mark.parametrize("suffix", [".csv", ".csv.gz", ".parquet", ".jsonl"])
def test_sample_rows_records_whole_file_types_so_replay_does_not_drift(tmp_path, suffix):
    _skip_without_arrow(suffix)
    # The first blank comes after the sample: the whole file reads qty as float.
    df = pd.DataFrame({
        "qty": [str(i) if i != 150 else "" for i in range(200)],
        "email": [f"u{i}@ex.com" for i in range(200)],
    })
    src = cf.write_frame(df if suffix != ".parquet" else df.replace("", None), tmp_path / f"in{suffix}")
    result = cf.clean(str(src), sample_rows=100)
    assert result.recipe.source_fingerprint["row_count"] == 200
    replay = cf.apply_recipe(src, result.recipe)
    assert not replay.drift.findings
    summary = cf.stream_apply(result.recipe, src, tmp_path / "o.csv", chunksize=64)
    assert not summary.drift.findings and summary.rows_in == 200


@needs_arrow
@pytest.mark.parametrize("suffix", [".parquet", ".feather", ".jsonl"])
def test_sample_rows_reads_only_the_sample_of_a_typed_file(tmp_path, suffix, monkeypatch):
    df = pd.DataFrame({"n": range(5000), "s": [f"v{i}" for i in range(5000)]})
    src = cf.write_frame(df, tmp_path / f"in{suffix}")
    import cleanframe.dataio as dataio

    def whole_read(*args, **kwargs):
        raise AssertionError("sampled planning read the whole file")

    monkeypatch.setattr(dataio, "_read_columnar", whole_read)
    real_json = dataio._read_json_table

    def json_read(path, options, *, limit=None):
        assert limit == 30
        return real_json(path, options, limit=limit)

    monkeypatch.setattr(dataio, "_read_json_table", json_read)
    result = cf.clean(str(src), sample_rows=30)
    assert len(result.dataframe) == 30


def test_sample_rows_on_a_dataframe_takes_its_head():
    result = cf.clean(pd.DataFrame({"a": [" x "] * 50}), sample_rows=5)
    assert len(result.dataframe) == 5


def test_sample_rows_keeps_an_explicit_nrows(tmp_path):
    src = tmp_path / "big.csv"
    pd.DataFrame({"n": range(100)}).to_csv(src, index=False)
    result = cf.clean(str(src), nrows=80, sample_rows=10)
    assert len(result.dataframe) == 10 and result.recipe.read["nrows"] == 80
    with pytest.raises(CleanFrameError, match="sample_rows must be 1 or more"):
        cf.clean(str(src), sample_rows=0)


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "cleanframe", *args], cwd=cwd, capture_output=True,
        text=True, encoding="utf-8", env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"},
    )


@needs_arrow
def test_cli_sample_rows_and_compressed_out_dir_names(tmp_path):
    src = tmp_path / "orders.csv.gz"
    body = "email\n" + "\n".join(f"u{i}@ex.com" for i in range(300)) + "\n"
    src.write_bytes(gzip.compress(body.encode()))
    done = _cli("clean", src.name, "--out-dir", "review", "--sample-rows", "40", cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    names = sorted(p.name for p in (tmp_path / "review").iterdir())
    assert "orders.recipe.yaml" in names and "orders.clean.csv" in names
    assert "Replay reads every row" in done.stdout
    assert "--chunksize 100000" in done.stdout
    done = _cli(
        "apply", src.name, "--recipe", "review/orders.recipe.yaml", "--chunksize", "64",
        "--out", "full.parquet", cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert len(pd.read_parquet(tmp_path / "full.parquet")) == 300


# ---------------------------------------------------------------------------
# Prompt size
# ---------------------------------------------------------------------------
def test_prompt_is_compact_and_long_text_patterns_are_capped():
    from cleanframe.llm import PROMPT_SKETCH_CHARS, build_metadata, build_prompt
    from cleanframe.types import LLMExposure

    df = pd.DataFrame({
        "review": ["word " * 400 + str(i) for i in range(20)],
        "city": ["Pune", "Delhi"] * 10,
    })
    profile = cf.profile_dataframe(df)
    meta = build_metadata(df, profile, cf.run_detectors(df, profile=profile), None, LLMExposure.SAMPLE)
    assert all(len(p) <= PROMPT_SKETCH_CHARS for c in meta["columns"] for p in c["patterns"])
    assert all(len(v) <= PROMPT_SKETCH_CHARS for v in meta["columns"][0]["example_values"])
    assert "sample_note" in meta and all("sample_note" not in c for c in meta["columns"])
    _, user = build_prompt(meta)
    assert "\n  " not in user and '": ' not in user
    assert len(user) < 1500


# ---------------------------------------------------------------------------
# Regressions from the 0.8.0 pre-release review
# ---------------------------------------------------------------------------
def _same_as_whole(src: Path, recipe: dict, out_ext: str, chunksizes=(1, 2, 3, 100)) -> None:
    """Streamed output equals a whole-file replay written in one go, byte for byte."""
    ref = src.parent / f"ref{out_ext}"
    cf.write_frame(cf.apply_recipe(src, recipe, check_drift=False).dataframe, ref, overwrite=True)
    for k in chunksizes:
        out = src.parent / f"s{k}{out_ext}"
        cf.stream_apply(recipe, src, out, chunksize=k, check_drift=False, overwrite=True)
        assert out.read_bytes() == ref.read_bytes(), (k, out.read_bytes()[:200], ref.read_bytes()[:200])


PASS = {"version": 1, "columns": [{"source": "s", "ops": ["strip_whitespace"]}]}


def test_corrupt_compressed_input_is_a_clean_error_everywhere(tmp_path):
    good = gzip.compress(b"a,b\n" + b"1,2\n" * 5000)
    bad = tmp_path / "c.csv.gz"
    bad.write_bytes(good[:40] + b"\xff" * 64 + good[104:])
    for call in (lambda: cf.clean(str(bad)), lambda: cf.read_frame(bad), lambda: cf.report(str(bad))):
        with pytest.raises(CleanFrameError, match="c.csv.gz"):
            call()


def test_writing_a_bare_zip_never_looks_at_the_old_file(tmp_path):
    target = tmp_path / "export.zip"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("export.json", "[1, 2]")
    df = pd.DataFrame({"id": [1, 2], "name": ["a", "b"]})
    cf.write_frame(df, target, overwrite=True)
    with zipfile.ZipFile(target) as archive:
        (info,) = archive.infolist()
        assert info.filename == "export.csv"
        assert (info.create_system, info.external_attr >> 16) == (3, 0o644)  # same bytes on any OS
    pd.testing.assert_frame_equal(cf.read_frame(target), df)


def test_dotted_and_tar_names(tmp_path):
    dated = tmp_path / "dump.2024-12-01.gz"
    dated.write_bytes(gzip.compress(b"a,b\n1,2\n"))
    assert cf.read_frame(dated).shape == (1, 2)
    versioned = tmp_path / "orders_v2.1.zip"
    with zipfile.ZipFile(versioned, "w") as archive:
        archive.writestr("orders_v2.1.csv", "a,b\n1,2\n")
    assert cf.read_frame(versioned).shape == (1, 2)
    tarball = tmp_path / "a.tar.gz"
    tarball.write_bytes(gzip.compress(b"x" * 600))
    with pytest.raises(CleanFrameError, match="tar archive"):
        cf.read_frame(tarball)


def test_duplicate_requested_columns_are_refused(tmp_path):
    src = tmp_path / "a.csv"
    src.write_text("a,b\n1,2\n")
    with pytest.raises(CleanFrameError, match="more than once"):
        cf.read_frame(src, columns=["a", "a"])


def test_json_zst_holding_json_lines(tmp_path):
    pytest.importorskip("zstandard") if sys.version_info < (3, 14) else None
    src = tmp_path / "lines.json.zst"
    cf.write_frame(pd.DataFrame({"a": [1, 2]}), tmp_path / "lines.jsonl.zst")
    (tmp_path / "lines.jsonl.zst").rename(src)
    assert cf.read_frame(src)["a"].tolist() == [1, 2]


@needs_arrow
# pyarrow 25+ warns that Feather v1 is deprecated; the file must still read.
@pytest.mark.filterwarnings("ignore:Feather V1 files are deprecated:DeprecationWarning")
def test_feather_v1_reads_with_columns_and_samples(tmp_path):
    import pyarrow.feather as feather

    src = tmp_path / "legacy.feather"
    feather.write_feather(pd.DataFrame({"a": range(6), "b": list("abcdef")}), str(src), version=1)
    assert list(cf.read_frame(src, columns=["b"]).columns) == ["b"]
    assert len(cf.clean(str(src), sample_rows=3).dataframe) == 3


@needs_arrow
@pytest.mark.parametrize("index", [
    pd.Index(["A1", "A2", "A3", "A4", "A5", "A6", "A7"], name="order_id"),  # stored as a column
    pd.RangeIndex(100, 107, name="order_id"),  # stored as start/step metadata only
])
def test_a_stored_pandas_index_is_kept_as_a_column(tmp_path, index):
    df = pd.DataFrame({"s": [f" x{i}" for i in range(7)], "v": range(7)}, index=index)
    src = tmp_path / "orders.parquet"
    df.to_parquet(src, row_group_size=3)
    assert list(cf.read_frame(src).columns) == ["order_id", "s", "v"]
    assert list(cf.clean(str(src), sample_rows=4).dataframe.columns) == ["order_id", "s", "v"]
    for ext in (".csv", ".jsonl", ".parquet"):
        _same_as_whole(src, PASS, ext)


def test_sampled_plan_stops_on_text_past_the_sample(tmp_path):
    src = tmp_path / "t.csv"
    rows = [f"{i},{i}" if i != 250 else f"{i},12 units" for i in range(300)]
    src.write_text("id,qty\n" + "\n".join(rows) + "\n")
    with pytest.warns(cf.CleanFrameWarning, match="past the sample"):
        result = cf.clean(str(src), sample_rows=100)
    assert result.recipe.source_fingerprint["dtypes"]["qty"] == "int64"
    with pytest.raises(cf.DriftError):
        cf.apply_recipe(src, result.recipe)


@pytest.mark.parametrize("suffix", [".csv", ".jsonl", ".xlsx", ".parquet"])
def test_sampled_plan_accepts_blanks_past_the_sample(tmp_path, suffix):
    _skip_without_arrow(suffix)
    columns = {"qty": [i if i != 250 else None for i in range(300)]}
    if suffix != ".xlsx":  # Excel reads a boolean column with a blank as 1.0/0.0
        columns["ok"] = [bool(i % 2) if i != 260 else None for i in range(300)]
    df = pd.DataFrame(columns)
    src = cf.write_frame(df, tmp_path / f"in{suffix}")
    result = cf.clean(str(src), sample_rows=100)
    assert result.recipe.source_fingerprint["row_count"] == 300
    assert not cf.apply_recipe(src, result.recipe).drift.findings


@pytest.mark.parametrize("late", ["2.5", "12 units"])
def test_sampled_plan_refuses_values_the_sample_never_showed(tmp_path, late):
    src = tmp_path / "n.csv"
    src.write_text("id,qty\n" + "".join(f"{i},{late if i == 250 else i}\n" for i in range(300)))
    with pytest.warns(cf.CleanFrameWarning, match="past the sample"):
        result = cf.clean(str(src), sample_rows=100)
    with pytest.raises(cf.DriftError):
        cf.stream_apply(result.recipe, src, tmp_path / "o.csv")
    assert not (tmp_path / "o.csv").exists()


def test_sampled_plan_raises_on_a_malformed_row_past_the_sample(tmp_path):
    src = tmp_path / "wide.csv"
    rows = [f"{i},x" if i != 250 else f"{i},x,extra" for i in range(300)]
    src.write_text("id,s\n" + "\n".join(rows) + "\n")
    with pytest.raises(CleanFrameError, match="has 3 fields"):
        cf.clean(str(src), sample_rows=100)


def test_streamed_csv_keeps_json_number_spelling(tmp_path):
    src = tmp_path / "p.jsonl"
    src.write_text("".join(
        json.dumps({"s": f" p{i}", "price": i if i != 7 else 2.5}) + "\n" for i in range(10)
    ))
    _same_as_whole(src, PASS, ".csv")
    assert "p0,0\n" in (tmp_path / "ref.csv").read_text()


@needs_arrow
@pytest.mark.parametrize("values", [
    pd.date_range("2024-01-01", periods=12, freq="h").insert(9, pd.Timestamp("2024-01-02 00:00:00.000001")),
    pd.date_range("2024-01-01", periods=12, freq="D").insert(10, pd.Timestamp("2024-02-01 09:00")),
    pd.to_timedelta([f"{i} days" for i in range(12)] + ["1 hours"]),
    pd.DatetimeIndex(["2024-01-01", None, "2024-01-02 03:04:05"] * 4),
])
def test_streamed_csv_formats_datetimes_like_a_whole_write(tmp_path, values):
    df = pd.DataFrame({"s": [f" e{i}" for i in range(len(values))], "t": values})
    src = tmp_path / "e.parquet"
    df.to_parquet(src, index=False)
    for ext in (".csv", ".tsv", ".csv.gz"):
        _same_as_whole(src, PASS, ext)
    assert not list(tmp_path.glob(".cf-*"))


@pytest.mark.parametrize("name", ["e.jsonl", "e.ndjson", "e.jsonl.gz", "e.parquet"])
def test_streaming_refuses_an_empty_file(tmp_path, name):
    src = tmp_path / name
    src.write_bytes(b"")
    out = tmp_path / "o.csv"
    out.write_text("keep me\n")
    with pytest.raises(CleanFrameError, match="empty"):
        cf.stream_apply(PASS, src, out, check_drift=False, overwrite=True)
    assert out.read_text() == "keep me\n"


@needs_arrow
def test_streamed_feather_keeps_a_categorical_with_a_null_only_chunk(tmp_path):
    src = tmp_path / "c.parquet"
    pd.DataFrame({"s": [" a"] * 4, "v": pd.Categorical(["a", "a", None, "c"])}).to_parquet(src)
    for k in (1, 2, 3):
        out = tmp_path / f"o{k}.feather"
        cf.stream_apply(PASS, src, out, chunksize=k, check_drift=False)
        assert pd.read_feather(out)["v"].astype(object).where(lambda s: s.notna(), None).tolist() == [
            "a", "a", None, "c"
        ]


@needs_arrow
def test_streamed_parquet_groups_small_chunks(tmp_path):
    import pyarrow.parquet as pq

    src = tmp_path / "n.parquet"
    pd.DataFrame({"s": [" x"] * 5000}).to_parquet(src)
    out = tmp_path / "o.parquet"
    cf.stream_apply(PASS, src, out, chunksize=10, check_drift=False)
    assert pq.ParquetFile(out).num_row_groups == 1


def test_cli_sample_hint_for_a_workbook_does_not_stream(tmp_path):
    cf.write_frame(pd.DataFrame({"a": range(50)}), tmp_path / "book.xlsx")
    done = _cli("clean", "book.xlsx", "--sample-rows", "10", cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert "cleanframe apply book.xlsx --recipe" in done.stdout
    assert "--chunksize" not in done.stdout


def test_sampled_plan_reports_a_bad_row_without_reading_the_whole_file(tmp_path, monkeypatch):
    src = tmp_path / "wide.csv"
    src.write_text("id,s\n" + "".join(f"{i},x\n" if i != 250 else f"{i},x,extra\n" for i in range(300)))
    import cleanframe.api as api

    def whole_read(*args, **kwargs):
        raise AssertionError("the sampled plan read the whole file into memory")

    real = api._as_frame
    calls = []

    def guarded(data, source, **kwargs):
        calls.append(kwargs)
        if not kwargs.get("nrows"):  # the sample read carries nrows; a whole read does not
            return whole_read()
        return real(data, source, **kwargs)

    monkeypatch.setattr(api, "_as_frame", guarded)
    with pytest.raises(CleanFrameError, match="has 3 fields"):
        cf.clean(str(src), sample_rows=100)


# ---------------------------------------------------------------------------
# 0.8.1: byte-identical columnar output, IPC streams, commits, sampled advice
# ---------------------------------------------------------------------------
def _same_bytes_every_chunksize(src: Path, outs=(".feather", ".parquet"), chunksizes=(1, 2, 3, 100), recipe=None):
    recipe = recipe or cf.clean(src).recipe
    whole = cf.apply_recipe(src, recipe, check_drift=False).dataframe
    for ext in outs:
        ref = cf.write_frame(whole, src.parent / f"ref{ext}", overwrite=True)
        for k in chunksizes:
            out = src.parent / f"s{k}{ext}"
            cf.stream_apply(recipe, src, out, chunksize=k, check_drift=False, overwrite=True)
            assert out.read_bytes() == ref.read_bytes(), (src.name, ext, k)


@needs_arrow
def test_columnar_output_cuts_row_groups_and_batches_where_a_whole_write_does(tmp_path):
    n = 140_000  # more than two Feather batches (64Ki rows) and one row group (128Ki)
    df = pd.DataFrame({"id": range(n), "s": [f" v{i % 97} " for i in range(n)]})
    src = tmp_path / "big.parquet"
    df.to_parquet(src, index=False)
    _same_bytes_every_chunksize(src, chunksizes=(50_000, 65_537, 200_000), recipe=PASS)
    import pyarrow.parquet as pq

    assert [pq.ParquetFile(tmp_path / "s50000.parquet").metadata.row_group(i).num_rows for i in range(2)] == [131072, 8928]


@needs_arrow
def test_feather_bytes_do_not_depend_on_null_slots_or_struct_layout(tmp_path):
    df = pd.DataFrame({
        "i": pd.array([1, None, 3, None, 5], dtype="Int64"),
        "f": [1.5, None, None, 2.0, 3.0],
        "d": pd.to_datetime(["2024-01-01", None, "2024-01-03", None, "2024-01-05"]),
        "b": pd.array([True, None, False, None, True], dtype="boolean"),
        "s": ["a", None, "c", None, "e"],
    })
    src = tmp_path / "n.parquet"
    df.to_parquet(src, index=False)
    _same_bytes_every_chunksize(src)
    nested = tmp_path / "nested.jsonl"
    nested.write_text(
        '{"id":1,"m":{"b":1,"a":2,"n":{"y":1,"x":2}},"l":[{"q":1,"p":2}]}\n'
        '{"id":2,"m":{"a":3,"c":4,"n":null},"l":[{"r":1}]}\n'
        '{"id":3,"m":null,"l":null}\n'
        '{"id":4,"m":{"b":7,"n":{"z":1}},"l":[]}\n'
    )
    _same_bytes_every_chunksize(nested)
    # A null struct's fields read back as null, so its numbers stay numbers.
    cf.write_frame(cf.read_frame(nested), tmp_path / "w.feather", overwrite=True)
    assert pd.read_feather(tmp_path / "w.feather")["m"][2] is None


def test_jsonl_of_empty_objects_streams_like_a_whole_write(tmp_path):
    src = tmp_path / "e.jsonl"
    src.write_text("{}\n{}\n{}\n")
    _same_bytes_every_chunksize(src, outs=(".jsonl", ".csv"))


@needs_arrow
def test_arrow_ipc_stream_format_reads_plans_and_streams(tmp_path):
    import pyarrow as pa

    df = pd.DataFrame({"a": [1.0, 2.0, None, 4.0, 5.0], "s": [" x", "y ", None, "z", "w"],
                       "c": pd.Categorical(list("ababa"))})
    table = pa.Table.from_pandas(df, preserve_index=False)
    stream = tmp_path / "s.arrow"
    with pa.OSFile(str(stream), "wb") as fh, pa.ipc.new_stream(fh, table.schema) as w:
        for batch in table.to_batches(max_chunksize=2):
            w.write_batch(batch)
    fileformat = tmp_path / "f.arrow"
    df.to_feather(fileformat)
    for kw in ({}, {"columns": ["s", "a"]}, {"nrows": 3}):
        pd.testing.assert_frame_equal(cf.read_frame(stream, **kw), cf.read_frame(fileformat, **kw))
    pd.testing.assert_frame_equal(cf.clean(stream).dataframe, cf.clean(fileformat).dataframe)
    sampled = cf.clean(stream, sample_rows=2)
    assert len(sampled.dataframe) == 2
    assert len(cf.apply_recipe(stream, sampled.recipe).dataframe) == 5
    _same_bytes_every_chunksize(stream, outs=(".csv", ".jsonl", ".feather", ".parquet"))
    empty = tmp_path / "empty.arrow"
    with pa.OSFile(str(empty), "wb") as fh, pa.ipc.new_stream(fh, table.schema):
        pass
    assert cf.read_frame(empty).shape == (0, 3)
    junk = tmp_path / "junk.arrow"
    junk.write_bytes(b"not arrow at all")
    with pytest.raises(CleanFrameError, match="not an Arrow IPC file"):
        cf.read_frame(junk)


@needs_arrow
def test_categories_are_joined_row_group_by_row_group_as_a_whole_read_joins_them(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    parts = [pd.Categorical(["b", "a"]), pd.Categorical(["c", "a", None]), pd.Categorical([None], categories=["q"])]
    tables = [pa.Table.from_pandas(pd.DataFrame({"c": p}), preserve_index=False) for p in parts]
    src = tmp_path / "cat.parquet"
    with pq.ParquetWriter(str(src), tables[0].schema) as w:
        for t in tables:
            w.write_table(t)
    from cleanframe._stream_io import TypedSource

    source = TypedSource(src, {}, 2)
    whole = pd.read_parquet(src)["c"].dtype
    assert list(source._whole_category("c").categories) == list(whole.categories)
    _same_bytes_every_chunksize(src, outs=(".csv", ".parquet", ".feather"))


def test_a_failed_output_move_puts_the_previous_quarantine_back(tmp_path, monkeypatch):
    src = tmp_path / "in.csv"
    src.write_text("email\nok@example.com\nnot-an-email\n")
    recipe = {"version": 1, "columns": [{"source": "email", "ops": ["normalize_email"]}],
              "validate": [{"column": "email", "check": "valid_email", "on_fail": "quarantine"}]}
    out, held = tmp_path / "out.csv", tmp_path / "held.csv"
    out.write_text("old output\n")
    held.write_text("old quarantine\n")
    import cleanframe.streaming as streaming

    real = streaming.os.replace

    def fail_on_output(a, b):
        if Path(b) == out:
            raise PermissionError("locked by another program")
        return real(a, b)

    monkeypatch.setattr(streaming.os, "replace", fail_on_output)
    with pytest.raises(OutputError, match="locked"):
        cf.stream_apply(recipe, src, out, chunksize=1, quarantine_path=held, overwrite=True, check_drift=False)
    assert out.read_text() == "old output\n"
    assert held.read_text() == "old quarantine\n"
    assert not list(tmp_path.glob(".cf-*"))
    held.unlink()  # no earlier quarantine: none is left behind either
    with pytest.raises(OutputError):
        cf.stream_apply(recipe, src, out, chunksize=1, quarantine_path=held, overwrite=True, check_drift=False)
    assert not held.exists()


def test_sampled_planning_gives_the_whole_file_advice_once(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Quarterly sales report"])
    ws.append(["id", "name", "amount"])
    for i in range(30):
        ws.append([i, f"n{i}", i * 1.5])
    ws.merge_cells("A1:C1")
    book = tmp_path / "t.xlsx"
    wb.save(book)
    csv = tmp_path / "s.csv"
    csv.write_text("a,b\n1,x\n2,y\n3,z\n4\n")
    for path, needle in ((book, "title row"), (book, "merged range"), (csv, "fewer fields")):
        with pytest.warns(cf.CleanFrameWarning) as caught:
            cf.clean(str(path), sample_rows=2)
        assert sum(needle in str(w.message) for w in caught) == 1, (path.name, needle)


# ---------------------------------------------------------------------------
# 0.8.1 pre-release review
# ---------------------------------------------------------------------------
@needs_arrow
def test_feather_writes_dates_times_periods_and_intervals_with_gaps(tmp_path):
    import datetime as dt

    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table({
        "d": pa.array([dt.date(2024, 1, 1), None, dt.date(2024, 1, 3), None, dt.date(2024, 1, 5)], pa.date32()),
        "t": pa.array([1000, None, 3000, 4000, None], pa.time32("ms")),
    })
    src = tmp_path / "dates.parquet"
    pq.write_table(table, src)
    _same_bytes_every_chunksize(src)
    back = cf.read_frame(cf.write_frame(cf.read_frame(src), tmp_path / "d.feather", overwrite=True))
    assert back["d"].tolist()[0] == dt.date(2024, 1, 1) and back["d"].isna().sum() == 2
    ext = pd.DataFrame({
        "p": pd.Series(pd.period_range("2020-01", periods=6, freq="M")).where(pd.Series(range(6)) % 2 == 0),
        "i": pd.arrays.IntervalArray.from_tuples([(0, 1), None, (2, 3), (3, 4), None, (5, 6)]),
    })
    ext_src = tmp_path / "ext.parquet"
    ext.to_parquet(ext_src, index=False)
    _same_bytes_every_chunksize(ext_src, outs=(".feather",))


@needs_arrow
def test_null_slot_rewrite_keeps_every_value_of_a_sliced_array():
    import datetime as dt

    import pyarrow as pa

    from cleanframe._stream_io import _canonical

    arrays = [
        pa.array([1, None, 3, None, 5, 6, None, 8, 9, 10]).slice(3),
        pa.array([True, None, False, True, None, False, True, None, True]).slice(3),
        pa.array([dt.date(2024, 1, 1), None, dt.date(2024, 1, 3), None], pa.date32()).slice(1),
        pa.array([{"a": 1}, None, {"a": None}, {"a": 4}]).slice(1),
        pa.array([None, pa.MonthDayNano([1, 2, 3])], pa.month_day_nano_interval()),
    ]
    for array in arrays:
        out = _canonical(array)
        assert out.type == array.type and out.to_pylist() == array.to_pylist()


@needs_arrow
def test_feather_keeps_the_row_count_of_a_frame_without_columns(tmp_path):
    path = cf.write_frame(pd.DataFrame(index=range(5)), tmp_path / "z.feather")
    assert len(pd.read_feather(path)) == 5
    src = tmp_path / "e.jsonl"
    src.write_text("{}\n{}\n{}\n")
    _same_bytes_every_chunksize(src, outs=(".feather",))


def test_read_advice_reaches_module_filters_and_survives_a_failed_read(tmp_path):
    import warnings

    src = tmp_path / "rep.csv"
    src.write_text("a,b\n1,2\n3,4\na,b\n5,6\n")  # a repeated header row
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warnings.filterwarnings("ignore", module="cleanframe")
        cf.clean(str(src), mode="auto")  # silenced by module, as in 0.8.0
    with pytest.warns(cf.CleanFrameWarning, match="header"):
        cf.clean(str(src), mode="auto", sample_rows=4)


def test_an_unrestorable_quarantine_is_kept_and_named(tmp_path, monkeypatch):
    src = tmp_path / "in.csv"
    src.write_text("email\nok@example.com\nnot-an-email\n")
    recipe = {"version": 1, "columns": [{"source": "email", "ops": ["normalize_email"]}],
              "validate": [{"column": "email", "check": "valid_email", "on_fail": "quarantine"}]}
    out, held = tmp_path / "out.csv", tmp_path / "held.csv"
    out.write_text("old output\n")
    held.write_text("old quarantine\n")
    import cleanframe.streaming as streaming

    real = streaming.os.replace

    def fail(a, b):
        if Path(b) == out or Path(a).name.startswith(".cf-prev-"):
            raise PermissionError("locked")
        return real(a, b)

    monkeypatch.setattr(streaming.os, "replace", fail)
    with pytest.raises(OutputError, match="previous quarantine is kept as"):
        cf.stream_apply(recipe, src, out, chunksize=1, quarantine_path=held, overwrite=True, check_drift=False)
    kept = list(tmp_path.glob(".cf-prev-*"))
    assert len(kept) == 1 and kept[0].read_text() == "old quarantine\n"


def test_parquet_row_groups_are_not_forced_on_fastparquet(tmp_path, monkeypatch):
    seen = {}

    def fake(self, path, **kwargs):
        seen.update(kwargs)
        Path(path).write_bytes(b"PAR1")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", fake)
    cf.write_frame(pd.DataFrame({"a": [1]}), tmp_path / "x.parquet", engine="fastparquet")
    assert "row_group_size" not in seen
