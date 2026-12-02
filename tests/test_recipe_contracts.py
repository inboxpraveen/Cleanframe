"""A plan must preserve currency identity, schema constraints and execution order."""

import json

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe.errors import OpError, ValidationFailure
from cleanframe.llm import LLMResponse


class Model:
    model = "offline/test"

    def __init__(self, recipe):
        self.recipe = recipe

    def complete(self, system, user, *, max_tokens):
        return LLMResponse(json.dumps(self.recipe))


def exported(result):
    module = {}
    exec(result.code.to_string(), module)
    return module["clean"]


def test_currency_after_detector_sample_keeps_its_unit():
    df = pd.DataFrame({"amount": ["USD 10"] * 50_000 + ["EUR 20"]})
    result = cf.clean(df)
    assert result.dataframe.iloc[-1].to_dict() == {"amount": 20.0, "amount_currency": "EUR"}
    assert result.dataframe["amount_currency"].iloc[0] == "USD"


def test_currency_guard_survives_reload_streaming_and_export(tmp_path):
    df = pd.DataFrame({"amount": ["USD 10", "$20", "30"]})
    result = cf.clean(df)
    recipe = cf.Recipe.from_yaml(result.recipe.to_yaml())
    assert recipe.column("amount").currency == "USD"
    assert cf.apply_recipe(df, recipe).dataframe["amount_usd"].tolist() == [10.0, 20.0, 30.0]
    changed = pd.DataFrame({"amount": ["USD 10"] * 201 + ["EUR 20"]})
    with pytest.raises(cf.DriftError, match="expected currency USD, found EUR"):
        cf.apply_recipe(changed, recipe)
    with pytest.raises(OpError, match="Expected currency USD, found EUR"):
        cf.apply_recipe(changed, recipe, check_drift=False)
    with pytest.raises(ValueError, match="Expected currency USD, found EUR"):
        exported(result)(changed)
    path = tmp_path / "amounts.csv"
    output = tmp_path / "clean.csv"
    changed.to_csv(path, index=False)
    with pytest.raises(cf.DriftError, match="expected currency USD, found EUR"):
        cf.stream_apply(recipe, path, output, chunksize=50)
    assert not output.exists()


@pytest.mark.parametrize("frame_ops", [
    [{"drop_columns": ["batch"]}, "dedup"],
    [{"dedup": {"subset": ["id"]}}, {"dedup": {"subset": ["batch"]}}],
    ["dedup", {"drop_columns": ["batch"]}, "dedup"],
])
def test_ordered_frame_ops_round_trip(frame_ops):
    df = pd.DataFrame({"id": ["one", "one", "two"], "batch": ["a", "b", "a"]})
    recipe = cf.Recipe.from_dict({"frame_ops": frame_ops})
    saved = cf.Recipe.from_yaml(recipe.to_yaml())
    assert saved.frame_ops == recipe.frame_ops
    before = cf.apply_recipe(df, recipe, check_drift=False).dataframe
    after = cf.apply_recipe(df, saved, check_drift=False).dataframe
    pd.testing.assert_frame_equal(before, after)


def test_dedup_false_disables_and_keep_false_removes_all_copies():
    df = pd.DataFrame({"id": [2, 2, 3]})
    assert cf.apply_recipe(df, {"dedup": False}, check_drift=False).dataframe.id.tolist() == [2, 2, 3]
    assert cf.apply_recipe(df, {"dedup": {"keep": False}}, check_drift=False).dataframe.id.tolist() == [3]


@pytest.mark.parametrize("model", [None, Model({"columns": {"acct": {"rename_to": "other"}}})])
def test_declared_alias_wins_and_required_constraint_persists(model):
    schema = {"columns": {"customer_id": {"aliases": ["acct"], "required": True}}}
    df = pd.DataFrame({"acct": ["123", None]})
    result = cf.clean(df, schema=schema, llm=model)
    assert result.dataframe["customer_id"].tolist() == ["123"]
    assert len(result.quarantine) == 1
    with pytest.raises(ValidationFailure):
        cf.clean(df, schema=schema, llm=model, mode="strict")
    recipe = cf.Recipe.from_yaml(result.recipe.to_yaml())
    unrelated = pd.DataFrame({"other_field": [1]})
    with pytest.warns(cf.CleanFrameWarning), pytest.raises(ValidationFailure, match="customer_id.*missing"):
        cf.apply_recipe(unrelated, recipe, check_drift=False)
    with pytest.raises(ValueError, match="customer_id.*missing"):
        exported(result)(unrelated)


@pytest.mark.parametrize("model", [None, Model({})])
@pytest.mark.parametrize("mode", ["review", "strict"])
def test_required_schema_column_absent_at_planning(model, mode):
    with pytest.raises(ValidationFailure, match="customer_id.*missing"):
        cf.clean(pd.DataFrame({"xyz": [1]}), schema={"columns": {"customer_id": {"required": True}}},
                 llm=model, mode=mode)


@pytest.mark.parametrize("plan", [
    {}, {"validate": [{"column": "quantity", "check": ">= 0", "on_fail": "warn"}]},
    {"columns": {"quantity": {"ops": [{"cast": "string"}]}}},
])
def test_model_cannot_weaken_or_omit_schema_bound(plan):
    schema = {"columns": {"quantity": {"dtype": "integer", "min": 0}}}
    model = Model(plan)
    good = pd.DataFrame({"quantity": ["5"]})
    result = cf.clean(good, schema=schema, llm=model, mode="strict")
    assert str(result.dataframe["quantity"].dtype) == "Int64"
    saved = cf.Recipe.from_yaml(result.recipe.to_yaml())
    bad = pd.DataFrame({"quantity": ["-2"]})
    with pytest.raises(ValidationFailure, match="quantity:>= 0"):
        cf.apply_recipe(bad, saved)
    with pytest.raises(ValidationFailure, match="quantity:>= 0"):
        cf.clean(bad, schema=schema, llm=model, mode="strict")


def test_old_generated_and_model_currency_guard_precedes_symbol_removal():
    plan = {"columns": {"amount": {"rename_to": "amount_usd", "ops": [
        {"remove_symbols": ["USD", "EUR"]}, {"cast": "float"},
    ]}}}
    good = pd.DataFrame({"amount": ["USD 10", "USD 20"]})
    bad = pd.DataFrame({"amount": ["EUR 10", "EUR 20"]})
    modeled = cf.clean(good, llm=Model(plan))
    assert modeled.dataframe["amount_usd"].tolist() == [10, 20]
    legacy = cf.Recipe.from_dict({**plan, "meta": {"generated_by": "rules"}})
    for recipe in (modeled.recipe, legacy):
        assert recipe.column("amount").currency == "USD"
        with pytest.raises(OpError, match="Expected currency USD, found EUR"):
            cf.apply_recipe(bad, recipe, check_drift=False)


def test_schema_cast_from_model_plan_keeps_currency():
    good = pd.DataFrame({"amount_usd": ["$10", "$20"]})
    result = cf.clean(good, llm=Model({}), schema={"columns": {"amount_usd": "integer"}})
    assert str(result.dataframe["amount_usd"].dtype) == "Int64"
    assert result.dataframe["amount_usd"].tolist() == [10, 20]
    assert result.recipe.column("amount_usd").currency == "USD"


def test_custom_planner_preserves_op_order_while_enforcing_schema():
    class CustomPlanner:
        def plan(self, df, profile, issues, **kwargs):
            return cf.Recipe.from_dict({"columns": {"acct": {"ops": [
                "uppercase", {"replace": {"pattern": "A", "repl": "B"}},
            ]}}})

    schema = {"columns": {"customer_id": {"aliases": ["acct"], "required": True}}}
    result = cf.clean(pd.DataFrame({"acct": ["a", None]}), planner=CustomPlanner(), schema=schema)
    assert result.dataframe["customer_id"].tolist() == ["B"]
    assert len(result.quarantine) == 1
