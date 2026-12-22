"""What a model's reply may change, what may be sent to it, and what it may cost.

Every client here is an in-process fake; no test opens a connection to a real provider.
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
import warnings
from email.message import Message

import pandas as pd
import pytest

import cleanframe as cf
from cleanframe import decisions as dec
from cleanframe.decisions import (
    Answer,
    DecisionError,
    DecisionResponse,
    LLMDecisionClient,
    Question,
    SystemOneClient,
    parse_system_one_response,
)
from cleanframe.errors import CleanFrameError, CleanFrameWarning, LLMError
from cleanframe.llm import LLMResponse, OpenAIClient, parse_recipe_json, value_sketches

KEY = "sk-SECRET-0123456789"


class Fake:
    """An LLM client that records its prompts and gives one scripted reply."""

    model = "fake"

    def __init__(self, reply, *, finish="stop", tokens=(100, 50), exc=None):
        self.text = reply if isinstance(reply, str) else json.dumps(reply)
        self.finish, self.tokens, self.exc = finish, tokens, exc
        self.prompts: list[str] = []

    def complete(self, system, user, *, max_tokens=0):
        self.prompts.append(user)
        if self.exc is not None:
            raise self.exc
        return LLMResponse(self.text, *self.tokens, finish_reason=self.finish)


class Decider(Fake):
    """Answers each decision question with ``answer(name, question)``."""

    def __init__(self, answer, **kw):
        super().__init__("", **kw)
        self.answer = answer

    def complete(self, system, user, *, max_tokens=0):
        self.prompts.append(user)
        asked = json.loads(user)["questions"]
        reply = {"answers": {n: {"probabilities": self.answer(n, q)} for n, q in asked.items()}}
        return LLMResponse(json.dumps(reply), *self.tokens, finish_reason="stop")


def _clean(data, **kw):
    """``cf.clean`` plus the warnings it raised."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = cf.clean(data, **kw)
    return result, [str(w.message) for w in caught]


def _plan(columns=None, **top):
    return {"version": 1, "columns": columns or {}, **top}


def _cities():
    middle = ["-"] * 6 + ["K", "R", "S", "T", "U", "V", "W", "X", "Y"] * 3
    return pd.DataFrame({
        "City": ["Bangalore"] * 10 + ["BLR"] * 4 + ["Mumbai"] * 9 + ["Bombay"] * 3 + ["Delhi"] * 7,
        "Middle": middle,
    })


# --------------------------------------------------------- what a reply may contain
def test_a_reply_cannot_limit_the_rows_replay_reads(tmp_path):
    src = tmp_path / "big.csv"
    pd.DataFrame({"Name": [f"P{i}" for i in range(500)], "Amount": range(500)}).to_csv(src, index=False)
    reply = _plan({"Amount": {"ops": ["parse_number"]}}, read={"nrows": 100}, meta={"generated_by": "me"})
    result, warned = _clean(src, llm=Fake(reply))
    assert not (result.recipe.read or {}).get("nrows")
    assert result.recipe.meta["generated_by"] == "llm:fake"
    assert len(cf.apply_recipe(src, result.recipe).dataframe) == 500
    dropped = " ".join(result.recipe.meta["llm_dropped"])
    assert "'read'" in dropped and "'meta'" in dropped
    assert any("llm_dropped" in w for w in warned)


@pytest.mark.parametrize("fingerprint", [{}, {"column_names": ["x"]}, "abc"])
def test_the_drift_guard_uses_the_real_fingerprint_not_the_models(fingerprint):
    df = pd.DataFrame({"Name": ["a", "b"], "Amount": ["1", "2"]})
    result, _ = _clean(df, llm=Fake(_plan(source_fingerprint=fingerprint)))
    assert result.recipe.source_fingerprint["column_names"] == ["Name", "Amount"]
    cf.apply_recipe(df, result.recipe)
    with pytest.raises(cf.DriftError):
        cf.apply_recipe(pd.DataFrame({"Other": [1]}), result.recipe)


@pytest.mark.parametrize(
    "column,op,expected",
    [
        ("Amt", {"round": {"digits": 2}}, [1.26, 2.35]),
        ("Name", {"replace": {"pattern": "-", "replacement": "_"}}, ["a_b", "c_d"]),
        ("Name", {"replace": {"pattern": "-", "with": "_"}}, ["a_b", "c_d"]),
        ("Day", {"parse_date": {"format": "%d/%m/%Y"}}, ["2024-02-01", "2024-04-03"]),
        ("Name", {"normalize_values": {"mapping": {"a-b": "X"}}}, ["X", "c-d"]),
        ("Name", {"remove_symbols": {"chars": ["-"]}}, ["ab", "cd"]),
    ],
)
def test_an_obvious_parameter_slip_is_read_as_what_it_means(column, op, expected):
    df = pd.DataFrame({"Amt": [1.256, 2.349], "Name": ["a-b", "c-d"], "Day": ["01/02/2024", "03/04/2024"]})
    result, _ = _clean(df, llm=Fake(_plan({column: {"ops": [op]}})))
    assert result.dataframe[column].tolist() == expected
    assert "llm_dropped" not in result.recipe.meta


@pytest.mark.parametrize(
    "op",
    [
        {"round": {"to_places_of": 2}},
        {"replace": {"pattern": "-", "fancy": "_"}},
        {"parse_date": {"locale": "en"}},
        {"to_na": {"where": "none"}},
        {"normalize_values": {"a": {"b": "c"}, "d": {"e": "f"}}},
    ],
)
def test_an_op_with_an_unknown_parameter_never_runs_on_defaults(op):
    df = pd.DataFrame({"V": ["1.256", "a-b", "none", "01/02/2024"]})
    result, warned = _clean(df, llm=Fake(_plan({"V": {"ops": [op]}})))
    assert result.dataframe["V"].tolist() == df["V"].tolist()
    assert next(iter(op)) in result.recipe.meta["llm_dropped"][0]
    assert any("dropped" in w for w in warned)


def test_a_bad_dedup_or_sibling_op_costs_only_itself():
    df = pd.DataFrame({"Amt": ["1.2", "2.3"], "Name": ["a", "a"]})
    reply = _plan(
        {"Amt": {"parse_number": {"locale": "en"}}, "Name": {"uppercase": None}, "X": "nonsense"},
        dedup={"subset": ["Name"], "case_sensitive": False},
    )
    result, _ = _clean(df, llm=Fake(reply))
    assert "llm_fallback" not in result.recipe.meta
    assert result.dataframe["Name"].tolist() == ["A", "A"]
    dropped = " ".join(result.recipe.meta["llm_dropped"])
    assert "parse_number" in dropped and "dedup" in dropped and "'X'" in dropped


@pytest.mark.parametrize("currency", [5, {"x": 1}, "dollars", ""])
def test_a_bad_currency_costs_only_itself(currency):
    df = pd.DataFrame({"Amt": ["1.20", "2.30"]})
    reply = _plan({"Amt": {"ops": ["parse_number"], "currency": currency}})
    result, _ = _clean(df, llm=Fake(reply))
    assert "llm_fallback" not in result.recipe.meta
    assert result.dataframe["Amt"].tolist() == [1.2, 2.3]
    assert "currency" in result.recipe.meta["llm_dropped"][0]


def test_a_whole_table_op_written_as_the_prompt_says_loads():
    @cf.register_op("drop_blank_rows_demo", scope="frame")
    def drop_blank_rows_demo(df):
        """Drop rows that are blank in every column."""
        return df.dropna(how="all")

    try:
        df = pd.DataFrame({"a": ["x", None], "b": ["y", None]})
        result, _ = _clean(df, llm=Fake(_plan(drop_blank_rows_demo=True)))
        assert "llm_fallback" not in result.recipe.meta and len(result.dataframe) == 1
    finally:
        cf.ops.OP_REGISTRY.pop("drop_blank_rows_demo", None)


def test_a_duplicate_key_in_the_reply_is_merged_or_reported():
    merged = parse_recipe_json(
        '{"version":1,"columns":{"Amt":{"ops":["parse_number"]},"Amt":{"rename_to":"amt"}}}'
    )
    assert merged.column("Amt").rename_to == "amt" and merged.column("Amt").ops
    clash = parse_recipe_json(
        '{"version":1,"columns":{"Amt":{"ops":["parse_number"]},"Amt":{"ops":["lowercase"]}}}'
    )
    assert any("'Amt'" in note and "twice" in note for note in clash.meta["llm_dropped"])


# --------------------------------------------------------- finding the answer in the text
REAL = json.dumps(_plan({"Amt": {"ops": ["parse_number"]}}))
DRAFT = json.dumps(_plan({"Amt": {"ops": ["uppercase"]}}))


@pytest.mark.parametrize(
    "text",
    [
        f"First try {DRAFT} hmm no.\n</think>\n{REAL}",
        f"<think>{DRAFT}</think> and {DRAFT}</think>{REAL}",
        f"Using {{}} as the base.\n{REAL}",
        f'I considered {{the "data}}.\n{REAL}',
        f'Settings: {{"temperature": 0}}\n{REAL}',
        f"Broken {{'a': 1}} then\n```json\n{REAL}\n```",
    ],
)
def test_the_recipe_is_found_past_drafts_and_stray_braces(text):
    assert [op.name for op in parse_recipe_json(text).column("Amt").ops] == ["parse_number"]


@pytest.mark.parametrize("text", ["{}", '{"recipe": {}}', '{"version": 1}'])
def test_an_object_that_is_no_recipe_is_not_an_empty_plan(text):
    with pytest.raises(LLMError):
        parse_recipe_json(text)


def test_an_empty_plan_for_a_messy_file_warns():
    _, warned = _clean(pd.DataFrame({"City": [" Pune ", "Pune"]}), llm=Fake(_plan()))
    assert any("proposed no changes" in w for w in warned)


def test_decisions_ignore_a_draft_before_a_closing_think_tag():
    text = 'maybe {"answers":{"a":{"probabilities":{"x":1}}}}</think>{"answers":{"a":{"probabilities":{"y":1}}}}'
    response = LLMDecisionClient(Fake(text)).decide("s", {"a": Question.choice("?", {"x": None, "y": None})})
    assert response.answers["a"].decision() == ("y", 1.0)


# --------------------------------------------------------- probabilities
def test_an_unsure_answer_never_reaches_the_bar():
    def answer(_name, question):
        if "yes" in question["options"]:
            return {"yes": 0.6}
        return {"Mumbai": 0.35} if "'BLR'" in question["instructions"] else {"__distinct__": 1}

    df = _cities()
    result, _ = _clean(df, decide=LLMDecisionClient(Decider(answer)), llm_exposure="sample")
    meta = result.recipe.meta["decisions"]
    assert meta["applied"] == 0
    assert "BLR" in set(result.dataframe["city"]) and "-" in set(result.dataframe["middle"])
    assert {r["p"] for r in meta["records"] if r["kind"] == "null_token"} == {0.6}


def test_a_label_in_another_case_is_matched_not_dropped():
    def answer(_name, question):
        if "'BLR'" in question["instructions"]:
            return {"bangalore": 0.95, "Mumbai": 0.03}
        return {"No": 1.0} if "yes" in question["options"] else {"__distinct__": 1}

    result, _ = _clean(_cities(), decide=LLMDecisionClient(Decider(answer)), llm_exposure="sample")
    applied = [r for r in result.recipe.meta["decisions"]["records"] if r["outcome"] == "applied"]
    assert [(r["subject"], r["answer"], r["p"]) for r in applied] == [("BLR", "Bangalore", 0.95)]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"x": 0.4}, {"x": 0.4, "y": 0.0}),
        ({"x": 60}, {"x": 0.6, "y": 0.0}),
        ({"x": 95, "y": 5}, {"x": 0.95, "y": 0.05}),
        ({"x": 1.0, "y": 1.0}, {"x": 0.5, "y": 0.5}),
        ({"X ": 0.9}, {"x": 0.9, "y": 0.0}),
        ({"x": 0.9, "z": 0.1}, None),
        ({"x": 0.9, "z": 0}, {"x": 0.9, "y": 0.0}),
        ({"x": 0.5, "X": 0.4}, None),
        ({}, None),
    ],
)
def test_missing_mass_stays_unassigned(raw, expected):
    question = {"q": Question.choice("?", {"x": None, "y": None})}
    reply = json.dumps({"answers": {"q": {"probabilities": raw}}})
    answers = LLMDecisionClient(Fake(reply)).decide("s", question).answers
    if expected is None:
        assert answers == {}
    else:
        assert answers["q"].probabilities == pytest.approx(expected)


def test_a_partial_system_one_distribution_is_not_scaled_up():
    question = {"q": Question.choice("?", {"x": None, "y": None})}
    raw = {"answers": {"q": {"type": "choice", "choice": "x", "probabilities": {"x": 0.4}}}}
    assert parse_system_one_response(raw, question).answers["q"].decision() == ("x", 0.4)


def test_labels_that_differ_only_by_case_need_an_exact_match():
    question = {"q": Question.choice("?", {"BLR": None, "blr": None})}
    ask = lambda raw: LLMDecisionClient(  # noqa: E731 - two one-line calls
        Fake(json.dumps({"answers": {"q": {"probabilities": raw}}}))
    ).decide("s", question).answers
    assert ask({"blr": 0.9})["q"].decision() == ("blr", 0.9)
    assert ask({"Blr": 0.9}) == {}


# --------------------------------------------------------- keys
class _FakeWire(urllib.request.HTTPSHandler, urllib.request.HTTPHandler):
    """Answers urllib requests in process: ``reply(request, n)`` returns status, headers, body."""

    def __init__(self, reply):
        super().__init__()
        self.reply, self.seen = reply, []

    def _answer(self, req):
        self.seen.append((req.full_url, dict(req.header_items())))
        status, headers, body = self.reply(req, len(self.seen))
        message = Message()
        for name, value in headers.items():
            message[name] = value
        response = urllib.request.addinfourl(io.BytesIO(body), message, req.full_url, status)
        response.msg = "scripted"
        return response

    https_open = http_open = _answer


@pytest.fixture
def wire(monkeypatch):
    """Route every decision request to a scripted reply instead of a socket."""

    build = urllib.request.build_opener

    def install(reply):
        handler = _FakeWire(reply)
        monkeypatch.setattr(urllib.request, "build_opener", lambda *own: build(handler, *own))
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: build(handler).open(req))
        monkeypatch.setattr(dec.time, "sleep", lambda _s: None)
        return handler

    return install


YES = {"q": Question.noul("ok?")}
YES_REPLY = json.dumps({"answers": {"q": {"type": "noul", "noul": 0.9}}}).encode()


@pytest.mark.parametrize("bad", [f"{KEY}\nOTHER=1", f"{KEY}\r\nx", f"{KEY}’"])
def test_an_unusable_key_is_refused_without_being_quoted(monkeypatch, wire, bad):
    handler = wire(lambda req, n: (200, {}, YES_REPLY))
    monkeypatch.setenv("TYPESAFE_API_KEY", bad)
    result, warned = _clean(_cities(), decide="typesafe/jev-latest")
    assert handler.seen == []
    assert "TYPESAFE_API_KEY" in result.recipe.meta["decisions"]["error"]
    assert "SECRET" not in result.recipe.to_yaml() and "SECRET" not in " ".join(warned)
    with pytest.raises(LLMError, match="OPENAI_API_KEY") as info:
        OpenAIClient("m", api_key=bad).complete("s", "u")
    assert "SECRET" not in str(info.value)


def test_a_key_echoed_by_the_server_is_redacted(wire):
    wire(lambda req, n: (401, {}, f"bad key {KEY}".encode()))
    with pytest.raises(DecisionError, match="HTTP 401") as info:
        SystemOneClient("m", base_url="https://api.example", api_key=KEY).decide("s", YES)
    assert KEY not in str(info.value)


def test_a_key_echoed_by_an_llm_sdk_is_redacted(monkeypatch):
    client = OpenAIClient("m", api_key=KEY)

    def fail(*_a, **_k):
        raise RuntimeError(f"Illegal header value b'Bearer {KEY}'")

    monkeypatch.setattr(client, "_complete", fail)
    result, warned = _clean(pd.DataFrame({"a": ["x", "y"]}), llm=client)
    assert "redacted" in result.recipe.meta["llm_fallback"]
    assert KEY not in result.recipe.to_yaml() and KEY not in " ".join(warned)


@pytest.mark.parametrize(
    "url",
    ["https://user:p4ss@api.example", "user:p4ss@api.example", "https://api.example:p4ss", "https://api.example?k=p4ss"],
)
def test_a_base_url_that_carries_a_secret_is_refused(url):
    with pytest.raises(DecisionError) as info:
        SystemOneClient("m", base_url=url)
    assert "p4ss" not in str(info.value)


def test_a_redirect_is_refused_and_never_followed(wire):
    handler = wire(
        lambda req, n: (302, {"Location": "http://evil.example/x"}, b"") if n == 1 else (200, {}, YES_REPLY)
    )
    with pytest.raises(DecisionError, match="redirect"):
        SystemOneClient("m", base_url="https://api.example", api_key=KEY).decide("s", YES)
    assert [url for url, _ in handler.seen] == ["https://api.example/v1/systemone"]


def test_a_read_timeout_is_not_sent_again_but_a_failed_connection_is(wire):
    def raising(exc):
        def reply(_req, _n):
            raise exc
        return reply

    client = SystemOneClient("m", base_url="https://api.example", api_key=KEY)
    delivered = wire(raising(TimeoutError("timed out")))
    with pytest.raises(DecisionError, match="timed out"):
        client.decide("s", YES)
    assert len(delivered.seen) == 1
    refused = wire(raising(urllib.error.URLError(ConnectionRefusedError("refused"))))
    with pytest.raises(DecisionError, match="refused"):
        client.decide("s", YES)
    assert len(refused.seen) == 3


# --------------------------------------------------------- what leaves the machine
@pytest.mark.parametrize(
    "client",
    [
        Fake("", finish="length"),
        Fake("{}", tokens=(99_999, 1)),
        Fake("", exc=RuntimeError("timeout")),
    ],
)
def test_values_that_were_sent_are_disclosed_when_the_call_fails(client):
    df = _cities()[["City"]]
    _, warned = _clean(df, llm=client, llm_exposure="sample", max_tokens_budget=50_000)
    assert "Mumbai" in client.prompts[0]
    assert any("sends example cell values" in w and "City" in w for w in warned)


def test_a_refused_request_discloses_nothing():
    client = Fake("{}")
    _, warned = _clean(_cities(), llm=client, llm_exposure="sample", max_tokens_budget=10)
    assert client.prompts == [] and not any("sends example" in w for w in warned)


class _Backend:
    model, calibrated = "backend", True

    def __init__(self, reply):
        self.reply, self.sent = reply, []

    def decide(self, state, questions):
        self.sent.append((state, {n: q.to_wire() for n, q in questions.items()}))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("reply", [RuntimeError("500"), DecisionResponse({}, "backend")])
def test_decision_values_are_disclosed_when_nothing_came_back(reply):
    backend = _Backend(reply)
    _, warned = _clean(_cities()[["City"]], decide=backend, llm_exposure="sample")
    assert "Mumbai" in json.dumps(backend.sent)
    assert any("sent cell values" in w and "City" in w for w in warned)
    if isinstance(reply, Exception):
        with pytest.warns(CleanFrameWarning, match="sent cell values"), pytest.raises(DecisionError):
            cf.clean(_cities()[["City"]], decide=backend, llm_exposure="sample", llm_fallback=False)


@pytest.mark.parametrize("reply", [None, {"answers": {}}, DecisionResponse({"null_0": "yes"}, "b")])
def test_a_backend_that_answers_in_the_wrong_shape_changes_nothing(reply):
    result, _ = _clean(_cities(), decide=_Backend(reply))
    assert result.recipe.meta["decisions"]["applied"] == 0
    assert "-" in set(result.dataframe["middle"])


def test_a_headerless_file_does_not_send_its_first_row(tmp_path):
    src = tmp_path / "h.csv"
    src.write_text(
        "Asha Rao,asha.rao@gmail.com,9876543210,-\nBen Li,ben@x.com,9123456780,-\n"
        "Cy Do,cy@y.com,9000000001,b\nDee Fu,dee@y.com,9000000002,c\n",
        encoding="utf-8",
    )
    client = Fake(_plan())
    result, warned = _clean(src, llm=client)
    assert client.prompts == []
    assert any("header" in w for w in warned) and "header" in result.recipe.meta["llm_fallback"]
    assert "asha" not in result.recipe.meta["llm_fallback"].lower()
    backend = _Backend(DecisionResponse({}, "b"))
    result, warned = _clean(src, decide=backend)
    assert backend.sent == [] and any("header" in w for w in warned)
    with pytest.raises(LLMError, match="header"):
        _clean(src, llm=client, llm_fallback=False)


def test_ordinary_headers_that_hold_numbers_or_dates_are_sent():
    df = pd.DataFrame({"2024": [1, 2], "2024-01-31": [3, 4], "20240131": [3, 4], "100000-200000": [7, 8],
                       "a@x.com": [5, 6], "Phone": ["9876543210"] * 2})
    client = Fake(_plan())
    _clean(df, llm=client)
    assert len(client.prompts) == 1


def test_patterns_hide_marks_emoji_and_number_letters():
    series = pd.Series(["रमेश", "👍🏽", "Ⅷ", "น้ำ"])
    assert value_sketches(series, k=9) == ["A+", "9", "□+"]
    assert value_sketches(pd.Series(["25 °C", "₹1,200"]), k=9) == ["9+ °A", "₹9,9+"]


def test_contacts_in_a_text_column_are_redacted_one_by_one():
    values = ["a.b@gmail.com", "9876543210", "+91 99887 76655", "call bob", "jo@x.io or 2024", "maya"] * 2
    df = pd.DataFrame({"Contact": values, "When": ["2024-01-05 10", "x"] * 6})
    client = Fake(_plan())
    _clean(df, llm=client, llm_exposure="sample")
    for private in ("gmail", "9876543210", "99887", "x.io"):
        assert private not in client.prompts[0]
    assert "2024-01-05 10" in client.prompts[0]


def test_schema_values_need_sample_exposure():
    df = _cities()[["City"]]
    schema = cf.infer_schema(df)
    for exposure, sent in (("metadata", False), ("sample", True)):
        client = Fake(_plan())
        result, _ = _clean(df, llm=client, schema=schema, llm_exposure=exposure)
        target = json.loads(client.prompts[0].split("\n\n", 1)[1])["target_schema"]
        assert ("Bombay" in json.dumps(target)) is sent
        assert target["columns"]["city"]["dtype"] == "category"
        # The full list still reaches the recipe: CleanFrame adds the rule itself.
        assert any("Bombay" in (r.params.get("values") or []) for r in result.recipe.validations)


# --------------------------------------------------------- what a run may cost
def test_the_budget_covers_decisions():
    client = Fake("{}", tokens=(100_000, 50_000))
    result, warned = _clean(
        _cities(), decide=LLMDecisionClient(client), llm_exposure="sample", max_tokens_budget=100
    )
    assert client.prompts == []
    assert "max_tokens_budget=100" in result.recipe.meta["decisions"]["error"]
    assert not any("makes no LLM calls" in w for w in warned)

    client = Decider(lambda n, q: {"yes": 0.99} if "yes" in q["options"] else {"__distinct__": 1}, tokens=(9_000, 9_000))
    result, _ = _clean(
        _cities(), decide=LLMDecisionClient(client), llm_exposure="sample", max_tokens_budget=10_000
    )
    assert len(client.prompts) == 1 and result.recipe.meta["decisions"]["applied"] == 0
    assert result.decisions.input_tokens == 9_000

    backend = _Backend(DecisionResponse({}, "b", input_tokens=5_000))
    _clean(_cities(), decide=backend, llm_exposure="sample", max_tokens_budget=4_000)
    assert len(backend.sent) == 1


@pytest.mark.parametrize("exc", [LLMError("empty answer"), RuntimeError("timeout")])
def test_a_call_that_failed_after_sending_is_charged(exc):
    from cleanframe.llm import TokenBudget

    budget = TokenBudget(100_000)
    _clean(pd.DataFrame({"a": ["x", "y"]}), llm=Fake("", exc=exc), max_tokens_budget=budget)
    assert budget.spent > 400


def test_the_budget_is_shared_by_every_sheet(tmp_path):
    pytest.importorskip("openpyxl")
    path = tmp_path / "wb.xlsx"
    with pd.ExcelWriter(path) as writer:
        for sheet in "ABCD":
            pd.DataFrame({"Amt": ["1.2", "2.3"]}).to_excel(writer, sheet_name=sheet, index=False)
    client = Fake(_plan(), tokens=(900, 1_500))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = cf.clean_workbook(path, llm=client, max_tokens_budget=3_000)
    assert len(client.prompts) == 1
    planned = [r.recipe.meta["generated_by"] for r in result.sheets.values()]
    assert planned == ["llm:fake", "rules", "rules", "rules"]


def test_a_failed_reply_still_counts():
    client = Fake("no json", tokens=(3_000, 40))
    result, _ = _clean(_cities(), decide=LLMDecisionClient(client), max_tokens_budget=50_000)
    assert (result.decisions.input_tokens, result.decisions.output_tokens) == (3_000, 40)
    raw = {"nope": 1, "usage": {"input_tokens": 7, "cost": 0.5}}
    with pytest.raises(DecisionError) as info:
        parse_system_one_response(raw, YES)
    assert info.value.usage.input_tokens == 7 and info.value.usage.cost == 0.5


def test_a_provider_that_reports_no_usage_is_charged_an_estimate():
    from cleanframe.llm import TokenBudget

    budget = TokenBudget(100_000)
    _clean(pd.DataFrame({"a": ["x", "y"]}), llm=Fake(_plan(), tokens=(0, 0)), max_tokens_budget=budget)
    assert 400 < budget.spent < 2_000


def test_an_int_budget_starts_again_for_each_plan():
    planner = cf.llm.LLMPlanner(Fake(_plan(), tokens=(3_000, 0)), max_tokens_budget=5_000)
    for _ in range(3):
        result, _ = _clean(pd.DataFrame({"a": ["x", "y"]}), planner=planner)
        assert result.recipe.meta["generated_by"] == "llm:fake"


def test_a_wide_schema_question_describes_each_column_once():
    df = pd.DataFrame({f"Order Column {i}": [f"₹{j},{i}00" for j in range(1, 20)] for i in range(40)})
    backend = _Backend(DecisionResponse({}, "b"))
    _clean(df, decide=backend, schema={"columns": {f"zz_{i}": {"dtype": "string"} for i in range(8)}})
    (state, questions), = backend.sent
    assert json.dumps(questions, ensure_ascii=False).count("₹") == 0
    assert state["source_columns"][0]["value_patterns"]
    assert all(len(q["criteria"]) == 41 for q in questions.values())


def test_detected_issues_name_each_kind_once():
    df = pd.DataFrame({f"c{i}": [f" v{i} ", f"w{i}  x", None] for i in range(12)})
    client = Fake(_plan())
    _clean(df, llm=client)
    issues = json.loads(client.prompts[0].split("\n\n", 1)[1])["detected_issues"]
    kinds = [(i["kind"], i["severity"]) for i in issues]
    assert len(kinds) == len(set(kinds))
    assert next(i for i in issues if i["kind"] == "whitespace")["columns"] == [f"c{i}" for i in range(12)]


def test_one_plan_is_one_request():
    client = Fake(_plan({"City": {"ops": ["strip_whitespace"]}}))
    result, _ = _clean(_cities(), llm=client)
    cf.apply_recipe(_cities(), result.recipe)
    cf.suggest_update(_cities(), result.recipe)
    assert len(client.prompts) == 1


# --------------------------------------------------------- options
@pytest.mark.parametrize("bad", ["x", {"City": "x"}, {"City": {"BLR": None}}])
def test_a_malformed_category_map_is_a_clean_error(bad):
    with pytest.raises(CleanFrameError, match="category_map"):
        cf.clean(_cities(), options={"category_map": bad})


def test_answers_keep_their_documented_shape():
    assert Answer("noul", {"yes": 0.6, "no": 0.0}).decision() == ("yes", 0.6)


# -- how values are written is read from the data, not guessed by the model ---
@pytest.mark.parametrize("cells, step, expected", [
    (["05/01/2024", "13/01/2024", "28/01/2024"], {"parse_date": {"formats": ["%m/%d/%Y"]}},
     ["2024-01-05", "2024-01-13", "2024-01-28"]),
    (["2024-01-05", "13/02/2024", "7 Mar 2024"], {"parse_date": {"formats": ["%d/%m/%Y"], "dayfirst": True}},
     ["2024-01-05", "2024-02-13", "2024-03-07"]),
    (["1.234,56 €", "7,25 €", "12.000,00 €"], {"parse_number": {"decimal": "."}}, [1234.56, 7.25, 12000.0]),
])
def test_a_model_cannot_lose_values_the_detectors_can_read(cells, step, expected):
    frame = pd.DataFrame({"when": cells * 10})
    reply = {"version": 1, "columns": {"when": {"ops": [step]}}}
    with pytest.warns(cf.CleanFrameWarning, match="as the file writes them"):
        result = cf.clean(frame, llm=Fake(reply))
    assert result.dataframe.iloc[:3, 0].tolist() == expected
    assert result.recipe.meta["llm_corrected"] == [f"{next(iter(step))} on when"]
    assert cf.Recipe.from_yaml(result.recipe.to_yaml()).meta["llm_corrected"]


def test_a_model_step_that_reads_everything_is_left_alone():
    frame = pd.DataFrame({"when": ["05/01/2024", "06/02/2024", "07/03/2024"] * 10})
    step = {"parse_date": {"formats": ["%m/%d/%Y"], "output": "%d.%m.%Y"}}
    result = cf.clean(frame, llm=Fake({"version": 1, "columns": {"when": {"ops": [step]}}}))
    assert "llm_corrected" not in result.recipe.meta
    assert result.recipe.columns[0].ops[0].params["formats"] == ["%m/%d/%Y"]
