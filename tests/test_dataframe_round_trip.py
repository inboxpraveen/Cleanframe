"""A DataFrame handed to clean / apply_recipe comes back as the caller's own frame, cleaned."""

import warnings

import numpy as np
import pandas as pd
import pytest

import cleanframe as cf
from cleanframe import Recipe


def _frame(n=12):
    return pd.DataFrame(
        {
            "Name": [f" person {i} " for i in range(n)],
            "Email": ["bad" if i == 3 else f"p{i}@example.com" for i in range(n)],
            "Qty": range(n),
        }
    )


INDEXES = {
    "named ids": lambda n: pd.Index([f"O{i:03d}" for i in range(n)], name="Order ID"),
    "duplicate labels": lambda n: pd.Index([i // 2 for i in range(n)]),
    "datetime": lambda n: pd.date_range("2024-01-01", periods=n, name="day"),
    "multi": lambda n: pd.MultiIndex.from_arrays([["a", "b"] * (n // 2), range(n)], names=["k", "i"]),
    "offset range": lambda n: pd.RangeIndex(100, 100 + n),
    "named range": lambda n: pd.RangeIndex(n, name="row"),
}


@pytest.mark.parametrize("kind", sorted(INDEXES))
def test_the_index_survives_clean_and_replay(kind):
    df = _frame()
    df.index = INDEXES[kind](len(df))
    before = df.copy(deep=True)
    planned = cf.clean(df)
    replayed = cf.apply_recipe(df, planned.recipe)
    for result in (planned, replayed):
        assert result.quarantine.index.tolist() == [df.index[3]]
        kept = [i for i in range(len(df)) if i != 3]
        pd.testing.assert_index_equal(result.dataframe.index, df.index[kept], exact="equiv")
        assert result.dataframe.index.names == df.index.names
        assert result.dataframe["qty"].tolist() == kept  # each label is still on its own row
        assert [rid for rid, _ in result.diff.dropped_rows] == [3]  # the diff speaks in positions
    pd.testing.assert_frame_equal(df, before)  # the input is never modified


def test_a_default_index_gives_the_positions_as_before():
    result = cf.clean(_frame(5))
    assert result.dataframe.index.tolist() == [0, 1, 2, 4]
    assert result.quarantine.index.tolist() == [3]


def test_a_filtered_frame_can_be_joined_back_to_its_source():
    source = _frame()
    part = source[source.Qty % 3 == 0]
    out = cf.clean(part).dataframe
    assert out.index.tolist() == [0, 6, 9]
    assert source.join(out[["name"]])["name"].dropna().tolist() == ["person 0", "person 6", "person 9"]


def test_dedup_keeps_the_label_of_the_surviving_row():
    df = pd.DataFrame({"a": ["x", "x", "y"]}, index=["first", "second", "third"])
    recipe = Recipe.from_dict({"dedup": True})
    out = cf.apply_recipe(df, recipe, check_drift=False)
    assert out.dataframe.index.tolist() == ["first", "third"]
    assert [rid for rid, _ in out.diff.dropped_rows] == [1]


def test_sampled_planning_keeps_the_labels_of_the_sample():
    df = _frame()
    df.index = INDEXES["named ids"](len(df))
    result = cf.clean(df, sample_rows=3)
    assert result.dataframe.index.tolist() == ["O000", "O001", "O002"]


@pytest.mark.parametrize("kind", ["named ids", "duplicate labels", "datetime", "multi"])
def test_exported_code_keeps_the_same_index(kind):
    df = _frame()
    df.index = INDEXES[kind](len(df))
    result = cf.clean(df)
    namespace: dict = {}
    exec(result.code.to_string(), namespace)
    pd.testing.assert_frame_equal(namespace["clean"](df), result.dataframe)


def test_an_empty_frame_keeps_its_index_type():
    df = _frame().set_index("Name")
    recipe = cf.clean(df).recipe
    out = cf.apply_recipe(df.iloc[:0], recipe, on_drift="ignore")
    assert out.dataframe.empty and out.dataframe.index.name == "Name"


def test_a_custom_frame_op_that_makes_its_own_rows_keeps_its_own_labels():
    from cleanframe.ops import OP_REGISTRY

    @cf.register_op("repeat_rows_for_test", scope="frame")
    def repeat(df):
        out = pd.concat([df, df])
        out.index = range(1000, 1000 + len(out))
        return out

    try:
        df = pd.DataFrame({"a": [1, 2]}, index=["x", "y"])
        out = cf.apply_recipe(df, Recipe.from_dict({"frame_ops": ["repeat_rows_for_test"]}), check_drift=False)
        assert out.dataframe.index.tolist() == [1000, 1001, 1002, 1003]
    finally:
        del OP_REGISTRY["repeat_rows_for_test"]


def test_writing_a_named_index_warns_instead_of_losing_it_quietly(tmp_path):
    result = cf.clean(_frame().set_index("Name"))
    with pytest.warns(cf.CleanFrameWarning, match=r"index \['Name'\] is not written"):
        cf.write_frame(result.dataframe, tmp_path / "out.csv")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cf.write_frame(result.dataframe.reset_index(), tmp_path / "kept.csv")
        cf.write_frame(cf.clean(_frame()).dataframe, tmp_path / "plain.csv")
    assert "Name" in pd.read_csv(tmp_path / "kept.csv").columns


def _text_dtypes():
    out = ["string"]
    try:
        import pyarrow as pa

        out.append("string[pyarrow]")
        if hasattr(pd, "ArrowDtype"):
            out.append(pd.ArrowDtype(pa.string()))
    except ImportError:
        pass
    return out


@pytest.mark.parametrize("dtype", _text_dtypes(), ids=str)
def test_text_columns_keep_their_dtype(dtype):
    df = pd.DataFrame(
        {
            "city": pd.Series([" Pune", "pune ", None, "Delhi"] * 5, dtype=dtype),
            "when": pd.Series(["01/02/2024", "13/02/2024", None, "x"] * 5, dtype=dtype),
            "amount": pd.Series(["$1,200", "$5", None, "$7"] * 5, dtype=dtype),
        }
    )
    recipe = Recipe.from_dict(
        {
            "columns": {
                "city": {"ops": ["strip_whitespace", {"normalize_values": {"pune": "Pune"}}]},
                "when": {"ops": [{"parse_date": {"formats": ["%d/%m/%Y"]}}]},
                "amount": {"ops": ["parse_number"]},
            }
        }
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", cf.CleanFrameWarning)
        out = cf.apply_recipe(df, recipe, check_drift=False).dataframe
    assert out["city"].dtype == df["city"].dtype
    assert out["when"].dtype == df["when"].dtype
    assert out["amount"].dtype == "float64"
    assert out["city"].dropna().unique().tolist() == ["Pune", "Delhi"]
    namespace: dict = {}
    exec(cf.generate_code(recipe), namespace)
    pd.testing.assert_frame_equal(namespace["clean"](df), out)


def test_object_columns_stay_object_and_mixed_cells_are_untouched():
    df = pd.DataFrame({"a": pd.Series([" x ", 5, None, np.nan], dtype=object)})
    out = cf.apply_recipe(
        df, Recipe.from_dict({"columns": {"a": {"ops": ["strip_whitespace"]}}}), check_drift=False
    ).dataframe
    assert out["a"].dtype == object
    assert out["a"].tolist()[:2] == ["x", 5]
