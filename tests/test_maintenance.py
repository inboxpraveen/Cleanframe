"""A recipe can be repaired after the source changes, one accepted finding at a time."""

import json
from pathlib import Path

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe.cli import main
from cleanframe.errors import CleanFrameError, DriftError

N = 40


def _base():
    return pd.DataFrame(
        {
            "Order ID": [f"O{i:04d}" for i in range(N)],
            "City": ["Pune", "pune ", "Delhi", "Mumbai"] * (N // 4),
            "Amount": [f"${1000 + i * 7:,}" for i in range(N)],
            "Qty": range(N),
            "When": [f"{(i % 28) + 1:02d}/01/2024" for i in range(N)],
        }
    )


def _csv(tmp_path, df, name="b.csv"):
    path = tmp_path / name
    df.to_csv(path, index=False)
    return path


@pytest.fixture
def recipe(tmp_path):
    result = cf.clean(_csv(tmp_path, _base(), "a.csv"))
    # A hand edit that every repair must keep.
    result.recipe.column("City").ops.append(cf.Op("uppercase", {}))
    return cf.Recipe.from_yaml(result.recipe.to_yaml())


def _blocking(report):
    return [f.kind for f in report.findings if f.severity is not cf.Severity.INFO]


CHANGES = {
    "new_column": lambda d: d.assign(Discount=["$5", " $1,250"] * (N // 2)),
    "missing_column": lambda d: d.drop(columns="Qty"),
    "dtype_change": lambda d: d.assign(Qty=[None, *range(1, N)]),
    "blank_column": lambda d: d.assign(City=None),
}


@pytest.mark.parametrize("kind", sorted(CHANGES))
def test_each_ordinary_change_stops_then_is_repaired_only_when_accepted(tmp_path, recipe, kind):
    changed = _csv(tmp_path, CHANGES[kind](_base()))
    with pytest.raises(DriftError) as stop:
        cf.apply_recipe(changed, recipe)
    assert _blocking(stop.value.report) == [kind]
    untouched = recipe.to_yaml()

    draft, _ = cf.suggest_update(changed, recipe)
    assert [u["kind"] for u in draft.meta["unresolved_drift"]] == [kind]

    fixed, _ = cf.suggest_update(changed, recipe, accept=[kind])
    assert "unresolved_drift" not in fixed.meta
    saved = tmp_path / "fixed.yaml"
    fixed.save(saved)
    out = cf.apply_recipe(changed, saved, mode="strict")
    assert recipe.to_yaml() == untouched
    if kind != "blank_column":
        assert set(out.dataframe["city"]) == {"PUNE", "DELHI", "MUMBAI"}  # the hand edit survived
    if kind == "new_column":
        assert out.dataframe["discount_usd"].tolist()[:2] == [5.0, 1250.0]
    if kind == "missing_column":
        assert "qty" not in out.dataframe


@pytest.mark.parametrize("kind", ["dtype_change", "blank_column"])
def test_accepting_a_one_off_does_not_stop_the_normal_file_that_follows(tmp_path, recipe, kind):
    odd = _csv(tmp_path, CHANGES[kind](_base()))
    fixed, _ = cf.suggest_update(odd, recipe, accept=kind)
    normal = _csv(tmp_path, _base(), "next.csv")
    report = cf.apply_recipe(normal, fixed, mode="strict").drift
    assert not _blocking(report)
    # and a later odd file still passes
    assert not _blocking(cf.apply_recipe(odd, fixed, mode="strict").drift)


def test_only_the_named_column_is_accepted(tmp_path, recipe):
    changed = _csv(tmp_path, _base().assign(Tax=1, Fee=2))
    fixed, _ = cf.suggest_update(changed, recipe, accept="new_column:Tax")
    assert fixed.meta["unresolved_drift"] == [{"kind": "new_column", "column": "Fee"}]
    with pytest.raises(DriftError) as stop:
        cf.apply_recipe(changed, fixed)
    assert [f.column for f in stop.value.report.findings if f.kind == "new_column"] == ["Fee"]


def test_accepting_one_change_never_approves_another(tmp_path, recipe):
    changed = _csv(tmp_path, _base().assign(Tax=1).assign(Qty=["x", *range(1, N)]))
    fixed, _ = cf.suggest_update(changed, recipe, accept="new_column")
    assert fixed.meta["unresolved_drift"] == [{"kind": "dtype_change", "column": "Qty"}]


def test_bad_acceptances_are_refused(tmp_path, recipe):
    path = _csv(tmp_path, _base().assign(Tax=1))
    for bad in ("everything", "number_format_drift", "new_column:"):
        with pytest.raises(CleanFrameError, match="Cannot accept"):
            cf.suggest_update(path, recipe, accept=bad)
    with pytest.raises(CleanFrameError, match="Nothing to accept for new_column:Tex.*new_column:Tax"):
        cf.suggest_update(path, recipe, accept="new_column:Tex")


def test_explicit_renames_repair_headers_the_names_do_not_reveal(tmp_path, recipe):
    changed = _csv(tmp_path, _base().rename(columns={"Qty": "Units", "When": "Order Date"}))
    renames = {"Qty": "Units", "When": "Order Date"}
    fixed, _ = cf.suggest_update(changed, recipe, renames=renames)
    assert "unresolved_drift" not in fixed.meta
    out = cf.apply_recipe(changed, fixed, mode="strict").dataframe
    pd.testing.assert_frame_equal(out, cf.apply_recipe(_base(), recipe, on_drift="ignore").dataframe)
    with pytest.raises(CleanFrameError, match="not missing"):
        cf.suggest_update(changed, recipe, renames={"City": "Units"})
    with pytest.raises(CleanFrameError, match="not a new column"):
        cf.suggest_update(changed, recipe, renames={"Qty": "City"})
    with pytest.raises(CleanFrameError, match="same new column"):
        cf.suggest_update(changed, recipe, renames={"Qty": "Units", "When": "Units"})


def test_an_explicit_rename_overrides_a_wrong_guess():
    base = pd.DataFrame({"amount": [1, 2], "tax": [3, 4]})
    recipe = cf.clean(base).recipe
    changed = pd.DataFrame({"amounts": [30, 40], "gross": [10, 20]})
    _, report = cf.suggest_update(changed, recipe)
    assert report.by_kind("renamed_column")[0].column == "amounts"
    fixed, _ = cf.suggest_update(changed, recipe, renames={"amount": "gross", "tax": "amounts"})
    out = cf.apply_recipe(changed, fixed, mode="strict").dataframe
    assert out.to_dict("list") == {"tax": [30, 40], "amount": [10, 20]}


def test_a_new_column_never_takes_an_existing_output_name(recipe):
    changed = _base().assign(city=" x ", amount_usd=1)
    fixed, _ = cf.suggest_update(changed, recipe, accept="new_column")
    out = cf.apply_recipe(changed, fixed, mode="strict").dataframe
    assert {"city", "city_2", "amount_usd", "amount_usd_2"} <= set(out.columns)
    assert set(out["city_2"]) == {"x"} and set(out["city"]) == {"PUNE", "DELHI", "MUMBAI"}


def test_a_dedup_key_or_a_required_column_is_not_dropped_by_acceptance():
    base = pd.DataFrame({"id": [1, 1, 2], "day": ["a", "b", "a"], "v": [1, 2, 3]})
    recipe = cf.clean(base).recipe
    recipe.frame_ops.append(cf.Op("dedup", {"subset": ["id", "day"]}))
    fixed, _ = cf.suggest_update(base.drop(columns="day"), recipe, accept="missing_column")
    assert fixed.meta["unresolved_drift"] == [{"kind": "missing_column", "column": "day"}]
    assert "dedup" in fixed.meta["patched_for_drift"][0]

    schema = {"columns": {"id": {"required": True}, "v": {}}}
    recipe = cf.clean(base, target_schema=schema).recipe
    fixed, _ = cf.suggest_update(base.drop(columns="id"), recipe, accept="missing_column")
    assert fixed.meta["unresolved_drift"] == [{"kind": "missing_column", "column": "id"}]


def test_a_removed_column_takes_its_rules_and_projection_with_it(tmp_path):
    base = pd.DataFrame({"Email": ["a@b.co", "c@d.co"], "Qty": [1, 2]})
    recipe = cf.clean(_csv(tmp_path, base, "a.csv"), columns=["Email", "Qty"]).recipe
    assert recipe.validations
    changed = _csv(tmp_path, base.drop(columns="Email"))
    fixed, _ = cf.suggest_update(changed, recipe, accept="missing_column:Email")
    assert not fixed.validations and fixed.read["columns"] == ["Qty"]
    assert cf.apply_recipe(changed, fixed, mode="strict").dataframe.to_dict("list") == {"qty": [1, 2]}


def test_new_spellings_are_reported_and_adopted(tmp_path, recipe):
    recipe.column("City").ops.pop()  # without the upper-casing, "PUNE" stays apart from "Pune"
    changed = _csv(tmp_path, _base().assign(City=["PUNE", "pune.", "Poona", "Delhi"] * (N // 4)))
    result = cf.apply_recipe(changed, recipe)  # reported, never blocking
    finding = result.drift.by_kind("unmapped_spelling")[0]
    assert finding.severity is cf.Severity.INFO
    assert finding.evidence["mapping"] == {"PUNE": "Pune", "pune.": "Pune"}
    fixed, _ = cf.suggest_update(changed, recipe, accept="unmapped_spelling")
    out = cf.apply_recipe(changed, cf.Recipe.from_yaml(fixed.to_yaml()))
    assert set(out.dataframe["city"]) == {"Pune", "Poona", "Delhi"}
    assert not out.drift.by_kind("unmapped_spelling")


def test_a_spelling_a_later_op_fixes_or_a_different_code_is_not_reported():
    base = pd.DataFrame({"g": ["a+", "A+", "A+", "B"] * 5})
    recipe = cf.Recipe.from_dict({"columns": {"g": {"ops": [{"normalize_values": {"a+": "A+"}}]}}})
    assert not cf.detect_drift(base.assign(g="A-"), recipe).by_kind("unmapped_spelling")
    upper = cf.Recipe.from_dict(
        {"columns": {"g": {"ops": [{"normalize_values": {"pune": "Pune"}}, "uppercase"]}}}
    )
    assert not cf.detect_drift(base.assign(g="PuNe"), upper).by_kind("unmapped_spelling")


def test_null_rates_are_recorded_reported_and_gated():
    base = _base()
    base.loc[0, "City"] = None
    recipe = cf.clean(base).recipe
    assert recipe.source_fingerprint["null_share"] == {"City": 0.025}
    worse = _base()
    worse.loc[: N // 2 - 1, "City"] = ""  # empty text counts as blank too
    result = cf.apply_recipe(worse, recipe, gate=cf.QualityGate(max_null_increase=0.5))
    assert [f.kind for f in result.drift.findings if f.column == "City"] == ["null_rate_change"]
    with pytest.raises(cf.QualityGateFailure) as failed:
        cf.apply_recipe(worse, recipe, gate=cf.QualityGate(max_null_increase=0.1))
    assert failed.value.violations == [
        {"limit": "max_null_increase", "threshold": 0.1, "actual": 0.475}
    ]
    accepted, _ = cf.suggest_update(worse, recipe, accept="null_rate_change")
    cf.apply_recipe(worse, accepted, gate=cf.QualityGate(max_null_increase=0.0))


def test_a_null_limit_that_cannot_be_checked_is_an_error():
    recipe = cf.clean(_base()).recipe
    gate = cf.QualityGate(max_null_increase=0.1)
    with pytest.raises(CleanFrameError, match="cannot|has none"):
        cf.apply_recipe(_base(), recipe, check_drift=False, gate=gate)
    del recipe.source_fingerprint["null_share"]
    with pytest.raises(CleanFrameError, match="has none"):
        cf.apply_recipe(_base(), recipe, gate=gate)
    # suggest can record the shares without planning again
    upgraded, _ = cf.suggest_update(_base(), recipe, accept="null_rate_change")
    cf.apply_recipe(_base(), upgraded, gate=gate)
    with pytest.raises(CleanFrameError, match="max_null_increase"):
        cf.QualityGate(max_null_increase=1.5)


def test_a_sparse_column_may_be_blank_but_a_filled_one_may_not():
    base = _base().assign(Note=["x"] + [None] * (N - 1))
    recipe = cf.clean(base).recipe
    report = cf.apply_recipe(base.assign(Note=None), recipe, mode="strict").drift
    assert report.by_kind("blank_column")[0].severity is cf.Severity.INFO
    with pytest.raises(DriftError, match="entirely blank"):
        cf.apply_recipe(base.assign(City=None), recipe)


def _kinds(report):
    return sorted((f.kind, str(f.column), f.severity.value, f.message) for f in report.findings)


@pytest.mark.parametrize("suffix", [".csv", ".jsonl", ".parquet"])
def test_streamed_drift_equals_whole_file_drift(tmp_path, suffix, recipe):
    if suffix == ".parquet":
        pytest.importorskip("pyarrow")
    late = _base()
    late["Qty"] = [float(i) for i in range(N)]
    late.loc[N - 10 :, "City"] = None  # only the last chunks show it
    late.loc[N - 12, "City"] = "PUNE."
    late["Order ID"] = None
    source = tmp_path / f"in{suffix}"
    cf.write_frame(_base(), tmp_path / f"base{suffix}")
    planned = cf.clean(tmp_path / f"base{suffix}").recipe
    cf.write_frame(late, source)
    whole = cf.apply_recipe(source, planned, on_drift="ignore").drift
    for size in (7, 1000):
        streamed = cf.stream_apply(planned, source, None, chunksize=size, on_drift="ignore").drift
        assert _kinds(streamed) == _kinds(whole)
        assert streamed.null_increase == whole.null_increase
    assert {"blank_column", "null_rate_change", "unmapped_spelling"} <= {f.kind for f in whole.findings}


def test_a_late_json_key_is_blank_in_every_earlier_row(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_text("\n".join(json.dumps({"a": i, **({"b": "t"} if i > 7 else {})}) for i in range(10)))
    recipe = cf.clean(path).recipe
    assert recipe.source_fingerprint["null_share"] == {"b": 0.8}
    for size in (3, 100):
        drift = cf.stream_apply(recipe, path, None, chunksize=size).drift
        assert not drift.findings and drift.null_increase == {}


def test_a_sampled_plan_records_the_whole_file_shares(tmp_path):
    df = _base()
    df.loc[20:, "City"] = None
    path = _csv(tmp_path, df)
    recipe = cf.clean(path, sample_rows=10).recipe
    assert recipe.source_fingerprint["null_share"] == {"City": 0.5}
    assert not _blocking(cf.apply_recipe(path, recipe).drift)


def test_recipes_from_0_8_replay_as_before():
    """Without ``null_share`` nothing new can stop, or stop stopping, a scheduled job."""
    recipe = cf.clean(_base()).recipe
    del recipe.source_fingerprint["null_share"]
    recipe.source_fingerprint["dtypes"]["Qty"] = "float64"
    report = cf.detect_drift(_base().assign(City=None), recipe)
    assert report.null_increase is None
    assert not report.by_kind("blank_column") and not report.by_kind("null_rate_change")
    assert _blocking(report) == ["dtype_change"]


def test_cli_accepts_and_replays(tmp_path, capsys, recipe):
    recipe_path = tmp_path / "r.yaml"
    recipe.save(recipe_path)
    changed = _csv(tmp_path, _base().rename(columns={"Qty": "Units"}).assign(Tax=1))
    out = tmp_path / "fixed.yaml"
    base_cmd = ["suggest", str(changed), "--recipe", str(recipe_path)]
    assert main([*base_cmd, "--accept", "new_column"]) == 1  # needs --update
    assert main([*base_cmd, "--update", "--rename", "Qty", "--out", str(out)]) == 1
    capsys.readouterr()
    assert main([*base_cmd, "--update", "--accept", "new_column:Tax", "--rename", "Qty=Units",
                 "--out", str(out)]) == 0
    assert "added new column 'Tax'" in capsys.readouterr().out
    assert main(["apply", str(changed), "--recipe", str(out), "--dry-run", "--max-null-increase", "0"]) == 0


def test_cli_writes_an_accepted_info_finding(tmp_path, recipe):
    recipe.column("City").ops.pop()
    recipe_path = tmp_path / "r.yaml"
    recipe.save(recipe_path)
    changed = _csv(tmp_path, _base().assign(City="PUNE"))
    out = tmp_path / "fixed.yaml"
    assert main(["suggest", str(changed), "--recipe", str(recipe_path), "--update",
                 "--accept", "unmapped_spelling", "--out", str(out)]) == 0
    assert cf.Recipe.load(out).column("City").ops[-1].params["map"]["PUNE"] == "Pune"


def test_repairing_never_calls_a_model(tmp_path, recipe, monkeypatch):
    import cleanframe.decisions as decisions
    import cleanframe.llm as llm

    def refuse(*a, **k):  # pragma: no cover - must not run
        raise AssertionError("a model was called")

    monkeypatch.setattr(llm.LLMPlanner, "plan", refuse)
    monkeypatch.setattr(llm, "get_client", refuse)
    monkeypatch.setattr(decisions, "get_decision_client", refuse)
    recipe.meta["generated_by"] = "llm:some/model"
    fixed, _ = cf.suggest_update(_csv(tmp_path, _base().assign(Tax=1)), recipe, accept="new_column")
    assert "unresolved_drift" not in fixed.meta


def test_a_recipe_written_by_the_0_8_1_release_replays_to_the_same_bytes(tmp_path):
    """tests/fixtures/v0_8_1 was planned and replayed by the published 0.8.1 package."""
    old = Path(__file__).parent / "fixtures" / "v0_8_1"
    source, recipe = old / "orders.csv", old / "orders.recipe.yaml"
    result = cf.apply_recipe(source, recipe)
    cf.write_frame(result.dataframe, tmp_path / "whole.csv")
    cf.write_frame(result.quarantine, tmp_path / "held.csv")
    expected = _lines(old / "orders.clean.csv")
    assert _lines(tmp_path / "whole.csv") == expected
    assert _lines(tmp_path / "held.csv") == _lines(old / "orders.quarantine.csv")
    assert not result.drift.findings and result.drift.null_increase is None
    assert cf.Recipe.load(recipe).to_yaml() == cf.Recipe.from_yaml(cf.Recipe.load(recipe).to_yaml()).to_yaml()


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()  # git may check fixtures out as CRLF
