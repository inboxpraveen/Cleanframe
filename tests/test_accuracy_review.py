"""Ordinary columns that a default ``clean()`` used to change into wrong data."""

import decimal
import warnings

import numpy as np
import pandas as pd
import pytest

import cleanframe as cf
from cleanframe._numparse import parse_int_text, parse_number_text, split_number_unit
from cleanframe._phoneparse import normalize_phone_text
from cleanframe.detectors.categories import _cluster


def _clean(values, name="v", **kw):
    df = pd.DataFrame({name: values, "row": range(len(values))})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", cf.CleanFrameWarning)
        result = cf.clean(df, **kw)
    namespace: dict = {}
    exec(result.code.to_string(), namespace)
    exported = namespace["clean"](df)
    pd.testing.assert_frame_equal(exported.reset_index(drop=True),
                                  result.dataframe.reset_index(drop=True))
    return result


def _kind(issues, kind):
    return [i for i in issues if i.kind == kind]


def _out(values, name="v", **kw):
    return _clean(values, name, **kw).dataframe.iloc[:, 0].tolist()


# -- contact columns ----------------------------------------------------------
@pytest.mark.parametrize(
    ("name", "values"),
    [
        ("cancelled_orders", [5, 6, 7, 8]),
        ("hotel_id", ["HX-1001", "HX-1002", "HX-1003", "HX-1004"]),
        ("contact_name", ["Alice Smith", "Bob Jones", "Cara Diaz", "Dan Wu"]),
        ("phone_type", ["Home", "Work", "Home", "Work"]),
        ("lat", ["+40.712776", "+41.878113", "+34.052235", "+29.760427"]),
        ("Mailing Address", ["12 Main St, NY", "9 Oak Rd, LA", "7 Elm St, SF", "1 Bay Dr, SF"]),
        ("mail_code", ["AbC1", "XyZ2", "QrS3", "TuV4"]),
        ("username", ["jsmith", "adoe", "bWayne", "ckent"]),
        ("created_by", ["jsmith", "adoe", "bwayne", "ckent"]),
        ("version", ["1.10.24", "2.3.11", "1.2.05", "3.4.12"]),
        ("part_no", ["01-02-03", "04-05-06", "07-08-09", "10-11-12"]),
        ("followers", ["5M", "10M", "3M", "7M"]),
        ("network", ["4G", "5G", "4G", "5G"]),
        ("region", ["NA", "EMEA", "APAC", "LATAM"]),
        ("element", ["Na", "K", "Cl", "Fe"]),
        ("tenure", ["< 30 days", "< 30 days", "> 30 days", "1-2 yr"]),
        ("revenue", ["$1.5M", "$500K", "$2B", "$3M"]),
        ("salary", ["₹5 lakh", "₹2 Cr", "₹1.5 crore", "₹8 lakh"]),
    ],
)
def test_the_column_is_left_alone(name, values):
    assert _out(values, name) == values


def test_a_boolean_or_datetime_column_is_never_a_phone_number():
    df = pd.DataFrame(
        {"cancelled": [True, False, True], "cancelled_at": pd.to_datetime(["2024-01-05"] * 3),
         "cell": pd.to_datetime(["2024-01-05"] * 3)}
    )
    out = cf.clean(df).dataframe
    assert out.dtypes.astype(str).to_dict() == df.dtypes.astype(str).to_dict()


def test_accounting_negatives_are_not_phone_numbers():
    values = ["(1,200,000.00)", "(3,400,000.00)", "5,100,000.00", "(2,000,000.00)"]
    assert _out(values, "net") == values


@pytest.mark.parametrize("name", ["phone", "Mobile No", "cell", "homephone", "Tel"])
def test_real_phone_columns_are_still_cleaned(name):
    assert _out(["98765 43210", "(987) 654-3211", "9876543212"], name) == [
        "9876543210", "9876543211", "9876543212"]
    assert _out([9876543210, 9876543211, 9876543212], name) == [
        "9876543210", "9876543211", "9876543212"]


def test_real_email_columns_are_still_cleaned():
    assert _out(["A@B.CO", "c@d.co", "bad"], "Work Email", mode="review")[:2] == ["a@b.co", "c@d.co"]


@pytest.mark.parametrize(
    ("raw", "cc", "expected"),
    [
        ("+44 (0)20 7946 0958", None, "+442079460958"),
        ("0044 (0) 20 7946 0958", None, "+442079460958"),
        ("9123456789", "+91", "+919123456789"),
        ("919123456789", "+91", "+919123456789"),
        ("09123456789", "+91", "+919123456789"),
        ("1 415 555 2671", "+1", "+14155552671"),
        ("(020) 7946-0958 ext 12", "+44", "+442079460958"),
        ("5551234 / 5555678", None, None),
        ("+1 415 555 2671; +1 415 555 2672", None, None),
        (decimal.Decimal("9876543210.0"), None, "9876543210"),
        (np.float32(5551234.0), None, "5551234"),
        (True, None, None),
    ],
)
def test_phone_numbers(raw, cc, expected):
    got = normalize_phone_text(raw, cc)
    assert (got == expected) if expected else got != got


# -- numbers ------------------------------------------------------------------
NAN = float("nan")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$1.5M", NAN), ("$500K", NAN), ("$2B", NAN), ("5 lakh", NAN), ("₹2 Cr", NAN),
        ("1.5 million USD", NAN), ("USD 3 bn", NAN), ("$5m", NAN), ("(1.5M)", NAN), ("50¢", NAN),
        ("₹500/-", 500.0), ("₹1,200/-", 1200.0), ("€5,-", 5.0), ("$5.–", 5.0), ("€5,--", 5.0),
        ("-₹500/-", -500.0), ("5-", -5.0), ("(5)", -5.0), ("5 -", -5.0),
        ("Rs.500", 500.0), ("Rs. 1,500", 1500.0), ("Rs.1,500.75", 1500.75), ("$.50", 0.5), (".5", 0.5),
        ("$500¹", NAN), ("$30²", NAN), ("５００", 500.0),
        # units, credit marks and codes are decoration, as before
        ("1200 INR", 1200.0), ("5 m", 5.0), ("1,200.00 Cr", 1200.0), ("12 kg", 12.0),
        ("5 KG", 5.0), ("$5 MXN", 5.0), ("5 mi", 5.0), ("3 bottles", 3.0), ("7 Kits", 7.0),
    ],
)
def test_number_text(raw, expected):
    got = parse_number_text(raw)
    assert got == expected or (got != got and expected != expected)


def test_european_no_cents_and_footnoted_units():
    assert parse_number_text("€5,-", ",", ".") == 5.0
    assert parse_number_text("1.200,--", ",", ".") == 1200.0
    assert split_number_unit("5² kg") is None


@pytest.mark.parametrize(
    "value",
    [decimal.Decimal("9007199254740993"), np.int64(9007199254740993), "9007199254740993.0",
     "9007199254740993", 9007199254740993],
)
def test_whole_numbers_are_exact(value):
    assert parse_int_text(value) == 9007199254740993


def test_other_integer_cells():
    assert [parse_int_text(v) for v in (decimal.Decimal("2.5"), decimal.Decimal("3.5"), "2.5")] == [2, 4, 2]
    assert parse_int_text(decimal.Decimal("NaN")) is None
    assert parse_int_text(decimal.Decimal("Infinity")) is None
    assert parse_int_text(decimal.Decimal("1e30")) is None


def test_one_odd_cell_does_not_flip_the_number_format():
    out = _out(["$1,234", "$5,678", "$900", "$12,34"], "amount")
    assert out[:3] == [1234.0, 5678.0, 900.0] and np.isnan(out[3])
    assert _out(["€1,234", "€2,5", "€15", "€999,99"], "amount") == [1.234, 2.5, 15.0, 999.99]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (["1 234,56 €", "99,90 €", "12 345 678,00 €"], [1234.56, 99.9, 12345678.0]),
        (["1\u202f234,56 €", "99,90 €", "5 €"], [1234.56, 99.9, 5.0]),
        (["1'234.50 €", "99.90 €", "12'000 €"], [1234.5, 99.9, 12000.0]),
    ],
)
def test_space_and_apostrophe_grouping(values, expected):
    result = _clean(values, "amount")
    assert result.dataframe.iloc[:, 0].tolist() == expected
    replay = cf.apply_recipe(pd.DataFrame({"amount": values, "row": [0, 1, 2]}), result.recipe)
    assert not replay.drift.has_drift


def test_a_mostly_unreadable_money_column_is_reported_not_blanked():
    result = _clean(["$1.5M", "$500K", "$2B", "$7"], "revenue")
    assert _kind(result.issues, "unsupported_number_format")


# -- categories ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Склад 1 Москва", "Склад 1 Казань"), ("VIP клиент", "VIP гость"), ("Böhl", "Bühl"),
        ("> 30 days", "< 30 days"), ("age >= 5", "age <= 5"), ("12", "1/2"), ("15", "1–5"),
        ("−5", "5"), ("A*", "A"), ('5"', "5'"), ("5½", "5"), ("🔴 High", "🟢 High"),
        ("m²", "m2"), ("Type I diabetes", "Type II diabetes"), ("Stage III", "Stage II"),
        ("Hepatitis A", "Hepatitis B"), ("Section B", "Section A"), ("Section", "Section A"),
        ("Grade IV", "Grade V"), ("दिल्ली", "दिल्ला"),
    ],
)
@pytest.mark.parametrize("counts", [(8, 2), (2, 8), (5, 5)])
def test_different_categories_stay_different(a, b, counts):
    assert _cluster({a: counts[0], b: counts[1]}, None) == {}


@pytest.mark.parametrize(
    ("canonical", "variant"),
    [("Москва", "МОСКВА"), ("Zürich", "ZÜRICH"), ("Bangalore", "Banglore"), ("New York", "new-york"),
     ("New York", "New Yrok"), ("St. Louis", "St Louis"), ("Pfizer", "Pfizer®"),
     ("Café", "Cafe\u0301"), ("दिल्ली", " दिल्ली."), ("Bogotá", "Bogota"), ("São Tomé", "Sao Tome")],
)
def test_spellings_of_one_category_still_merge(canonical, variant):
    assert _cluster({canonical: 8, variant: 1}, None) == {variant: canonical}


# -- dates --------------------------------------------------------------------
def test_a_long_sorted_month_first_file_is_not_read_day_first():
    days = pd.date_range("2024-01-01", "2024-01-15")
    values = np.repeat(days.strftime("%m/%d/%Y").to_numpy(), 4500)
    df = pd.DataFrame({"order_date": values})
    out = cf.clean(df).dataframe["order_date"]
    assert (out.to_numpy() == np.repeat(days.strftime("%Y-%m-%d").to_numpy(), 4500)).all()


def test_dates_are_inferred_from_the_trimmed_text():
    values = ["2024-02-01"] * 9 + [" 13/02/2024 "]
    assert _out(values, "when")[-1] == "2024-02-13"


def test_birth_dates_do_not_land_in_the_future():
    values = ["15/02/65", "01/03/72", "20/11/88"]
    result = _clean(values, "DOB")
    assert result.dataframe["dob"].tolist() == values
    assert _kind(result.issues, "ambiguous_century")
    assert _out(["15/02/75", "01/03/72", "20/11/88"], "DOB")[0] == "1975-02-15"


def test_short_dates_are_still_dates_in_a_date_column():
    assert _out(["01-02-23", "13-02-23", "14-03-23"], "order_date")[1] == "2023-02-13"
    assert _out(["01/02/23", "13/02/23", "14/03/23"], "col")[1] == "2023-02-13"


# -- units and blanks -----------------------------------------------------------
def test_unit_columns():
    assert _out(["1L", "500ml", "2L", "750ml"], "pack") == [1.0, 0.5, 2.0, 0.75]
    assert _out(["5G", "7G", "9G"], "weight") == [5.0, 7.0, 9.0]
    values = ["70 kg", "82 kg", "65000 g", "71"]
    result = _clean(values, "weight")
    assert result.dataframe["weight"].tolist() == values
    assert _kind(result.issues, "ambiguous_units")


def test_blank_text_is_reported_but_not_converted():
    result = _clean(["a", "", "  ", "b"], "note", mode="strict")
    kinds = _kind(result.issues, "disguised_nulls")
    assert kinds and kinds[0].evidence["count"] == 2
    assert result.dataframe["note"].tolist() == ["a", "", "", "b"]


# -- names, checks and crashes ------------------------------------------------------
def test_accented_headers_keep_their_letters():
    df = pd.DataFrame({"Größe": ["x", "y"], "Año Fiscal": [1, 2], "名前1": [1, 2], "दिल्ली": [3, 4]})
    assert list(cf.clean(df).dataframe) == ["größe", "año_fiscal", "名前1", "दिल्ली"]


@pytest.mark.parametrize(
    "columns",
    [["Price", "Price Currency"], ["Price", "price_currency"], ["Цена", "Сумма"], ["Price", "price"],
     ["?", "!"]],
)
def test_a_created_currency_column_never_takes_a_used_name(columns):
    money = ["$5", "€6", "$7"]
    second = ["a", "b", "c"] if "urrency" in columns[1] else money
    df = pd.DataFrame({columns[0]: money, columns[1]: second})
    out = cf.clean(df).dataframe
    assert out.columns.is_unique
    if second != money:
        assert any(out[c].tolist() == second for c in out)
    assert sum(out[c].tolist() == ["USD", "EUR", "USD"] for c in out) == (1 if second != money else 2)


@pytest.mark.parametrize("values", [[0.00001, 2.0, 3.0], [1e16, 2.0, 3.0], [-1e-07, 1.0, 2.0],
                                    [float("inf"), 1.0, 2.0]])
def test_an_inferred_schema_can_be_used(values):
    df = pd.DataFrame({"x": values, "y": [1, 2, 3]})
    result = cf.clean(df, schema=cf.infer_schema(df))
    assert len(result.dataframe) == 3
    cf.Recipe.from_yaml(result.recipe.to_yaml())
    namespace: dict = {}
    exec(result.code.to_string(), namespace)
    pd.testing.assert_frame_equal(namespace["clean"](df), result.dataframe)


def test_unusual_dtypes_do_not_stop_clean():
    units = pd.DataFrame({"weight": pd.Series(["5 kg", "300 g", "5 kg"]).astype("category"), "n": range(3)})
    assert cf.clean(units).dataframe["weight"].tolist() == [5000.0, 300.0, 5000.0]
    money = pd.DataFrame({"amount": pd.Series(["$5", "$6", "$5"]).astype("category"), "n": range(3)})
    assert cf.clean(money).dataframe["amount_usd"].sum() == 16.0
    mixed = pd.DataFrame({"tag": [["a"], "Red", "red", "Red", "Red", "Red"], "n": range(6)})
    assert cf.clean(mixed).dataframe["tag"].tolist()[1:] == ["Red"] * 5


def test_arrow_decimal_and_list_columns():
    pa = pytest.importorskip("pyarrow")
    if not hasattr(pd, "ArrowDtype"):
        pytest.skip("needs pandas 2")
    decimals = [decimal.Decimal(i) for i in range(8)] + [None] * 4
    df = pd.DataFrame(
        {"d": pd.array(decimals, dtype=pd.ArrowDtype(pa.decimal128(10, 2))),
         "l": pd.array([[1, 2]] * 12, dtype=pd.ArrowDtype(pa.list_(pa.int64())))}
    )
    pd.testing.assert_frame_equal(cf.clean(df).dataframe, df)


# -- exported code ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("op", "values"),
    [
        ({"to_na": []}, ["NA", "-", "x"]),
        ({"to_na": {"case_insensitive": False}}, ["#N/A", "#n/a", "NA", "na"]),
        ({"to_na": ["n/a"]}, ["n/a", 5, 6]),
        ({"replace": {"pattern": "a", "repl": "b"}}, [1, 2, None]),
        ({"normalize_phone": {}}, pd.Series(["98765 43210", None], dtype="string")),
        ({"normalize_unit": "g"}, pd.Series(["5 kg", None, "3"], dtype="string")),
        ({"parse_number": {}}, pd.Series(["$5", None, "₹500/-"], dtype="category")),
        ({"normalize_values": {"red": "Red"}}, [["a"], "red", None]),
    ],
)
def test_exported_code_matches_the_executor(op, values):
    df = pd.DataFrame({"a": values})
    recipe = cf.Recipe.from_dict({"columns": {"a": {"ops": [op]}}})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", cf.CleanFrameWarning)
        out = cf.apply_recipe(df, recipe, check_drift=False).dataframe
    namespace: dict = {}
    exec(cf.generate_code(recipe), namespace)
    pd.testing.assert_frame_equal(namespace["clean"](df), out)


@pytest.mark.parametrize("name", ["pd", "re", "str", "parse_number_text", "df"])
def test_an_export_cannot_be_named_like_something_it_uses(name):
    recipe = cf.Recipe.from_dict({"columns": {"a": {"ops": ["parse_number"]}}})
    with pytest.raises(cf.CleanFrameError, match="uses itself"):
        cf.generate_code(recipe, func_name=name)
    namespace: dict = {}
    exec(cf.generate_code(recipe, func_name="clean_orders"), namespace)
    assert namespace["clean_orders"](pd.DataFrame({"a": ["$5"]}))["a"].tolist() == [5.0]


BIG = 9007199254740993


def _both(recipe, frame):
    namespace: dict = {}
    exec(cf.generate_code(recipe), namespace)
    return cf.execute(recipe, frame).dataframe, namespace["clean"](frame)


@pytest.mark.parametrize("op", [
    "strip_whitespace", {"replace": {"pattern": "a", "repl": "b"}}, "to_na", {"remove_symbols": {"symbols": ["$"]}},
    "normalize_email", "normalize_phone", {"normalize_values": {"map": {"x": "y"}}},
])
def test_export_keeps_large_nullable_ids_like_replay(op):
    frame = pd.DataFrame({"id": pd.array([BIG, None, 5], dtype="Int64")})
    ran, exported = _both(cf.Recipe.from_dict({"columns": {"id": {"ops": [op]}}}), frame)
    pd.testing.assert_frame_equal(ran, exported)
    assert str(BIG) in str(ran["id"].tolist()[0])


@pytest.mark.parametrize("rows", [3, 2500])
@pytest.mark.parametrize("fails", [True, False])
@pytest.mark.parametrize("big", [BIG, 7])
def test_blanking_failed_cells_keeps_ids_exact_everywhere(tmp_path, rows, fails, big):
    values = [big, -1 if fails else 1, *range(3, rows + 1)]
    frame = pd.DataFrame({"id": values})
    recipe = cf.Recipe.from_dict({
        "columns": {"id": {}}, "validate": [{"column": "id", "check": ">= 0", "on_fail": "null"}],
    })
    ran, exported = _both(recipe, frame)
    pd.testing.assert_frame_equal(ran, exported)
    assert int(ran["id"].iloc[0]) == big and ran["id"].isna().sum() == int(fails)
    source, whole, streamed = (tmp_path / n for n in ("in.csv", "whole.csv", "streamed.csv"))
    frame.to_csv(source, index=False)
    cf.apply_recipe(source, recipe, check_drift=False).dataframe.to_csv(whole, index=False)
    for size in (1, 2, 1000) if rows < 10 else (700,):
        cf.stream_apply(recipe, source, streamed, chunksize=size, check_drift=False, overwrite=True)
        assert streamed.read_bytes().split() == whole.read_bytes().split()


@pytest.mark.parametrize("rows", [100, 2500])
def test_text_mapped_to_numbers_has_one_type_in_replay_and_export(rows):
    recipe = cf.Recipe.from_dict({"columns": {"a": {"ops": [
        {"normalize_values": {"map": {"low": 1, "high": 2}}}]}}})
    pd.testing.assert_frame_equal(*_both(recipe, pd.DataFrame({"a": ["low", "high"] * (rows // 2)}, dtype=object)))


def test_the_shortcut_for_plain_money_agrees_with_the_full_rules(monkeypatch):
    import random
    import re

    from cleanframe import _numparse

    rng = random.Random(3)
    cells = [
        rng.choice(["", "$", "€", "₹"]) + ",".join(
            [str(rng.randint(0, 1200))] + [f"{rng.randint(0, 999):03d}" for _ in range(rng.randint(0, 3))]
        ) + rng.choice(["", ".", ".5", ".25", ".000"])
        for _ in range(5_000)
    ] + ["0,393.00", "$0.5", "$001", "1,23", "$1,234.5\n"]
    quick = [repr(_numparse.parse_number_text(c)) for c in cells]
    monkeypatch.setattr(_numparse, "_PLAIN_MONEY_RE", re.compile(r"(?!)"))
    assert quick == [repr(_numparse.parse_number_text(c)) for c in cells]


@pytest.mark.parametrize("cells", [
    pd.Series([1.0, 0.0, None]), pd.Series(pd.array([1, 0, None], dtype="Int64")),
    pd.Series([1, 0, None], dtype=object), pd.Series(["1", "no", None], dtype=object),
])
def test_ones_and_zeros_beside_a_blank_cast_to_booleans(cells):
    recipe = cf.Recipe.from_dict({"columns": {"v": {"ops": [{"cast": "bool"}]}}})
    for frame in _both(recipe, pd.DataFrame({"v": cells})):
        assert frame["v"].tolist()[:2] == [True, False] and frame["v"].isna().tolist() == [False, False, True]


def test_failed_booleans_can_be_blanked():
    recipe = cf.Recipe.from_dict({
        "columns": {"v": {}}, "validate": [{"column": "v", "check": "in [True]", "on_fail": "null"}],
    })
    for frame in _both(recipe, pd.DataFrame({"v": [True, False]})):
        assert frame["v"].isna().tolist() == [False, True] and frame["v"].iloc[0] is True


def test_membership_check_on_an_all_blank_text_column(tmp_path):
    source = tmp_path / "blank.csv"
    source.write_text("v,w\n,1\n,2\n", encoding="utf-8")
    recipe = cf.Recipe.from_dict({
        "columns": {"v": {"ops": ["normalize_phone", {"cast": "string"}, "lowercase"]}},
        "validate": [{"column": "v", "check": "in [a, b]", "on_fail": "quarantine"}],
    })
    for frame in _both(recipe, cf.read_frame(source)):
        assert frame["v"].isna().all() and len(frame) == 2


def test_streaming_a_map_over_nullable_integers_agrees_or_refuses(tmp_path):
    source, whole, streamed = (tmp_path / n for n in ("in.csv", "whole.jsonl", "streamed.jsonl"))
    source.write_text("v,w\n2,a\n2,a\n,a\n2,a\n1,a\n", encoding="utf-8")
    recipe = cf.Recipe.from_dict({"columns": {"v": {"ops": [
        {"cast": "int"}, {"normalize_values": {"map": {"1": "one"}}}]}}})
    cf.write_frame(cf.apply_recipe(source, recipe, check_drift=False).dataframe, whole)
    for size in (1, 2, 3):
        try:
            cf.stream_apply(recipe, source, streamed, chunksize=size, check_drift=False, overwrite=True)
        except cf.CleanFrameError as exc:
            assert "Cannot stream" in str(exc)
        else:
            assert streamed.read_bytes() == whole.read_bytes()


# -- speed ------------------------------------------------------------------------
def test_free_text_does_not_stall_the_duplicate_scan():
    import time

    text = "the parcel arrived late and the box was open so please send another one "
    df = pd.DataFrame({"customer_feedback": [f"{text * 4}{i * 7919}" for i in range(200)], "n": range(200)})
    start = time.perf_counter()
    cf.clean(df)
    assert time.perf_counter() - start < 5  # took over 20 s
    names = pd.DataFrame({"name": ["Jonathan Smith", "Jonathon Smith", "Priya Patel"], "n": [1, 2, 3]})
    assert _kind(cf.clean(names).issues, "fuzzy_duplicates")[0].evidence["count"] == 1
