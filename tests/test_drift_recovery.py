"""A suggested patch may update demonstrated renames and formats, never accept unrelated drift."""

import json

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe.cli import main


@pytest.mark.parametrize("change", ["extra", "missing", "ambiguous"])
def test_unresolved_headers_still_stop_a_saved_draft(tmp_path, change):
    base = pd.DataFrame({"email": [" a@b.co "], "amount": [2]})
    recipe = cf.clean(base).recipe
    original = recipe.to_yaml()
    if change == "extra":
        incoming = base.assign(email2=" backup@b.co ")
    elif change == "missing":
        incoming = base.drop(columns="amount")
    else:
        incoming = base.rename(columns={"email": "email1"}).assign(email2=" backup@b.co ")
    path = tmp_path / "draft.yaml"
    draft, report = cf.suggest_update(incoming, recipe, out=path)
    assert report.has_drift
    assert not report.by_kind("renamed_column")
    assert draft.column("email") == recipe.column("email")
    assert recipe.to_yaml() == original
    with pytest.raises(cf.DriftError):
        cf.apply_recipe(incoming, path)


def test_patch_keeps_the_output_name_and_validation_after_a_true_rename():
    source = pd.DataFrame({"quantity": [1, 2]})
    recipe = cf.clean(source, target_schema={"columns": {"quantity": {"min": 0}}}).recipe
    incoming = pd.DataFrame({"quantity_new": [1, -1]})
    draft, _ = cf.suggest_update(incoming, recipe)
    replay = cf.apply_recipe(incoming, cf.Recipe.from_yaml(draft.to_yaml()))
    assert replay.dataframe.to_dict("list") == {"quantity": [1]}
    assert replay.quarantine["quantity"].tolist() == [-1]


def test_suggest_cli_returns_drift_for_a_partial_patch(tmp_path, capsys):
    base = pd.DataFrame({"quantity": [1, 2], "tax": [2, 3]})
    recipe_path = tmp_path / "recipe.yaml"
    cf.clean(base).recipe.save(recipe_path)
    source = tmp_path / "month.csv"
    base.rename(columns={"quantity": "quantity_new"}).drop(columns="tax").to_csv(source, index=False)
    draft = tmp_path / "draft.yaml"
    code = main(["suggest", str(source), "--recipe", str(recipe_path), "--update",
                 "--out", str(draft), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == payload["exit_code"] == 3
    assert payload["unresolved_drift"] == [{"kind": "missing_column", "column": "tax"}]
    with pytest.raises(cf.DriftError) as stopped:
        cf.apply_recipe(source, draft)
    assert stopped.value.report.by_kind("missing_column")[0].column == "tax"
    assert not stopped.value.report.by_kind("renamed_column")


@pytest.mark.parametrize("keep", [[], ["region"]])
def test_projected_rename_requires_an_explicit_replacement_and_repairs_the_read(tmp_path, keep):
    old = tmp_path / "old.csv"
    new = tmp_path / "new.csv"
    base = pd.DataFrame({"quantity": [1, 2], "quantity_backup": [10, 20], "region": ["a", "b"]})
    base.to_csv(old, index=False)
    # A similarly named existing column outside the projection is no evidence of a rename.
    base.rename(columns={"quantity": "quantity_new"}).to_csv(new, index=False)
    recipe = cf.clean(old, columns=["quantity", *keep]).recipe
    untouched = recipe.to_yaml()
    partial, report = cf.suggest_update(new, recipe)
    assert not report.by_kind("renamed_column")
    assert "--columns" in report.by_kind("missing_column")[0].suggestion
    assert partial.meta["unresolved_drift"] == [{"kind": "missing_column", "column": "quantity"}]

    draft = tmp_path / "patched.yaml"
    confirmed, _ = cf.suggest_update(new, recipe, columns=["quantity_new", *keep], out=draft)
    assert confirmed.read["columns"] == ["quantity_new", *keep]
    assert not confirmed.meta.get("unresolved_drift")
    replay = cf.apply_recipe(new, draft, mode="strict")
    assert replay.dataframe.to_dict("list") == base[["quantity", *keep]].to_dict("list")
    assert recipe.to_yaml() == untouched


def test_source_rename_preserves_implicit_and_explicit_derived_columns(tmp_path):
    from cleanframe.fingerprint import fingerprint_dataframe

    base = pd.DataFrame({"amount": ["USD 10", "EUR 20"], "mass": ["1 kg", "2 kg"]})
    recipe = cf.Recipe.from_dict({
        "source_fingerprint": fingerprint_dataframe(base),
        "columns": {
            "amount": {"ops": ["extract_currency", "parse_number"]},
            "mass": {"normalize_unit": {"to": "g", "emit_unit_column": "mass_unit"}},
        },
        "validate": [{"column": c, "check": "not_null", "on_fail": "error"}
                     for c in ("amount_currency", "mass_unit")],
    })
    changed = base.rename(columns={"amount": "amount_new", "mass": "mass_new"})
    path = tmp_path / "draft.yaml"
    draft, _ = cf.suggest_update(changed, recipe, out=path)
    assert not draft.meta.get("unresolved_drift")
    expected = cf.apply_recipe(base, recipe, mode="strict")
    actual = cf.apply_recipe(changed, path, mode="strict")
    pd.testing.assert_frame_equal(actual.dataframe, expected.dataframe)
