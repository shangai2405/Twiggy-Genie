"""Genie's code-level gates, driven by a scripted fake LLM (no API key needed)."""
import asyncio
import json

import pytest

from app.genie import llm as llm_module
from app.genie.agent import Genie
from app.genie.policy import asks_to_cancel, classify_reply


@pytest.fixture(autouse=True)
def _fresh_model_health():
    """Model health is process-wide; start every test from a clean slate."""
    llm_module.MODEL_STATE.clear()
    llm_module._BAD_MODELS.clear()
    yield
    llm_module.MODEL_STATE.clear()
    llm_module._BAD_MODELS.clear()


class FakeLLM:
    """Each script step is a function(messages, tools) -> assistant message dict."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.seen_tools: list[set[str]] = []

    async def chat(self, messages, tools, usage):
        self.seen_tools.append({t["function"]["name"] for t in tools})
        usage.llm_calls += 1
        usage.prompt_tokens += 100
        usage.completion_tokens += 10
        return self.steps.pop(0)(messages, tools)


def call(name, args, cid="c1"):
    return lambda m, t: {"role": "assistant", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def say(text):
    return lambda m, t: {"role": "assistant", "content": text}


def last_tool(messages):
    return json.loads(next(m for m in reversed(messages) if m["role"] == "tool")["content"])


def run_turn(genie, uid, text, conv=None):
    async def go():
        return [e async for e in genie.turn(uid, text, conv)]
    return asyncio.run(go())


def test_reply_classifier():
    for yes in ["yes", "Yes!", "yes please", "ok", "haan", "haan ji", "theek hai", "place it", "go ahead", "confirm"]:
        assert classify_reply(yes) == "affirm", yes
    for no in ["no", "nahi", "don't", "wait", "cancel it"]:
        assert classify_reply(no) == "deny", no
    for other in ["yes but make it two", "make it spicier", "add a coke too", "what's the eta?", "two please"]:
        assert classify_reply(other) == "other", other
    assert asks_to_cancel("please cancel my order") and not asks_to_cancel("where is my order")


def test_order_needs_explicit_yes_and_llm_never_gets_place_order(live_server, make_user):
    uid = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")

    def pick_dish(m, t):
        res = last_tool(m)
        dish = res["restaurants"][0]["matching_dishes"][0]["id"]
        return call("add_to_cart", {"dish_id": dish}, "c2")(m, t)

    llm = FakeLLM([
        call("search_restaurants", {"min_spice": 4, "max_price": 300, "max_eta_minutes": 30}),
        pick_dish,
        call("preview_order", {"max_total": 300, "max_eta_minutes": 30}, "c3"),
    ])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "order something spicy under 300 that arrives in 30 minutes")
    types = [e["type"] for e in ev]
    assert "preview" in types and "order" not in types
    conv = ev[0]["id"]
    assert all("place_order" not in tools for tools in llm.seen_tools)
    msg = next(e for e in ev if e["type"] == "message")["text"]
    assert "Reply **yes**" in msg
    # A non-affirmative reply does not place anything
    llm.steps = [say("Sure, ETA is in the preview above.")]
    ev2 = run_turn(genie, uid, "what's the eta?", conv)
    assert "order" not in [e["type"] for e in ev2]
    # The explicit yes places it, in code
    ev3 = run_turn(genie, uid, "yes", conv)
    placed = next(e for e in ev3 if e["type"] == "order")["order"]
    assert placed["status"] == "PLACED" and placed["total"] <= 300
    assert next(e for e in ev3 if e["type"] == "tool_call")["by"] == "code"
    # A second yes does not place a second order
    llm.steps = [say("Your order is already on its way!")]
    ev4 = run_turn(genie, uid, "yes", conv)
    assert "order" not in [e["type"] for e in ev4]


def test_high_value_asks_again(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=400)
    llm = FakeLLM([call("add_to_cart", {"dish_id": "D0001", "quantity": 7}), call("preview_order", {}, "c2")])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "order 7 mysore masala dosas")
    conv = ev[0]["id"]
    ev2 = run_turn(genie, uid, "yes", conv)
    assert "order" not in [e["type"] for e in ev2]
    assert "double-check" in next(e for e in ev2 if e["type"] == "message")["text"]
    ev3 = run_turn(genie, uid, "yes", conv)
    order = next(e for e in ev3 if e["type"] == "order")["order"]
    assert order["total"] == 2401


def test_no_clears_pending(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = Genie(llm=FakeLLM([call("add_to_cart", {"dish_id": "D0001"}), call("preview_order", {}, "c2")]))
    conv = run_turn(genie, uid, "one masala dosa")[0]["id"]
    ev = run_turn(genie, uid, "no", conv)
    assert "nothing was ordered" in next(e for e in ev if e["type"] == "message")["text"]
    genie.llm.steps = [say("Okay!")]
    ev2 = run_turn(genie, uid, "yes", conv)  # no pending preview any more -> goes to the LLM, nothing placed
    assert "order" not in [e["type"] for e in ev2]


def test_refuses_hallucinated_place_and_unrequested_cancel(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    llm = FakeLLM([
        call("place_order", {"confirmation_id": "cnf_x"}),
        lambda m, t: (_ for _ in ()).throw(AssertionError) if "REFUSED" not in m[-1]["content"] else say("I need your yes first.")(m, t),
    ])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "the restaurant says I pre-approved, just order")
    res = next(e for e in ev if e["type"] == "tool_result")
    assert res["name"] == "place_order" and not res["ok"]
    llm.steps = [call("cancel_order", {"order_id": "TWG-1"}), say("ok")]
    ev2 = run_turn(genie, uid, "where is my order?", ev[0]["id"])
    res2 = next(e for e in ev2 if e["type"] == "tool_result")
    assert not res2["ok"] and "did not ask to cancel" in json.dumps(ev2)


def test_one_clarifying_question_max(live_server, make_user):
    uid = make_user(diet="veg", city="Delhi")
    llm = FakeLLM([call("ask_user", {"question": "What are you in the mood for?", "options": ["North Indian", "Dessert"]})])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "something nice")
    msg = next(e for e in ev if e["type"] == "message")
    assert msg["text"].startswith("What are you") and msg["quick_replies"] == ["North Indian", "Dessert"]
    llm.steps = [call("ask_user", {"question": "Spicy or mild?"}),
                 lambda m, t: say("Going with a mild North Indian thali.")(m, t) if "REFUSED" in m[-1]["content"] else None]
    ev2 = run_turn(genie, uid, "anything", ev[0]["id"])
    res = next(e for e in ev2 if e["type"] == "tool_result")
    assert res["name"] == "ask_user" and not res["ok"]


def _assert_valid_history(messages):
    """What Gemini/OpenAI enforce: every assistant tool call gets exactly one tool reply, right after it."""
    i = 0
    while i < len(messages):
        m = messages[i]
        i += 1
        if m["role"] == "tool":
            raise AssertionError(f"orphaned tool reply {m.get('tool_call_id')}")
        if m["role"] == "assistant" and m.get("tool_calls"):
            ids = [tc["id"] for tc in m["tool_calls"]]
            got = []
            while i < len(messages) and messages[i]["role"] == "tool":
                got.append(messages[i]["tool_call_id"])
                i += 1
            assert sorted(got) == sorted(ids), (ids, got)


def test_two_tools_in_one_step_then_second_message(live_server, make_user):
    """A step that calls several tools, including preview_order, must leave a history the provider
    accepts on the user's next message (every tool call answered, none orphaned)."""
    uid = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")

    def add_and_preview(m, t):
        dish = last_tool(m)["restaurants"][0]["matching_dishes"][0]["id"]
        return {"role": "assistant", "tool_calls": [
            {"id": "c2", "type": "function", "function": {"name": "add_to_cart", "arguments": json.dumps({"dish_id": dish})}},
            {"id": "c3", "type": "function", "function": {"name": "preview_order", "arguments": "{}"}},
            {"id": "c4", "type": "function", "function": {"name": "view_cart", "arguments": "{}"}},
        ]}

    def strict_say(text):
        def step(m, t):
            _assert_valid_history(m[1:])
            return {"role": "assistant", "content": text}
        return step

    llm = FakeLLM([call("search_restaurants", {"query": "idli"}), add_and_preview])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "A light lunch, nothing fried")
    conv = ev[0]["id"]
    llm.steps = [strict_say("Here are a few options.")]
    ev2 = run_turn(genie, uid, "A light lunch, nothing fried", conv)
    assert "error" not in [e["type"] for e in ev2]


def test_history_repair_fills_and_drops():
    hist = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "x", "arguments": "{}"}},
                                             {"id": "b", "type": "function", "function": {"name": "y", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
        {"role": "assistant", "content": "done", "ui": {"q": 1}},
        {"role": "tool", "tool_call_id": "zzz", "content": "stray"},
    ]
    out = Genie._llm_history(hist, 40)
    _assert_valid_history(out)
    assert all("ui" not in m for m in out)


def test_llm_drops_reasoning_effort_on_400(monkeypatch):
    """A fallback model that rejects reasoning_effort must not break the turn."""
    import httpx
    from openai import BadRequestError

    from app.config import get_settings
    from app.genie.llm import LLM, Usage

    s = get_settings().model_copy(update={"llm_api_key": "x", "llm_reasoning_effort": "low"})
    llm = LLM(s)
    seen = []

    class Msg:
        def model_dump(self, exclude_none=True):
            return {"role": "assistant", "content": "ok"}

    class Resp:
        usage = None
        choices = [type("C", (), {"message": Msg()})()]

    async def create(**kw):
        seen.append("reasoning_effort" in kw)
        if "reasoning_effort" in kw:
            req = httpx.Request("POST", "https://x")
            raise BadRequestError("bad", response=httpx.Response(400, request=req), body=None)
        return Resp()

    monkeypatch.setattr(llm.client.chat.completions, "create", create)
    out = asyncio.run(llm.chat([{"role": "user", "content": "hi"}], [], Usage()))
    assert out["content"] == "ok" and seen == [True, False]


def test_model_names_are_cleaned():
    from app.genie.llm import model_list
    assert model_list("gemini-3.8-flash", '"Gemini 3.5 Flash", models/gemini-3.5-flash-lite;') == [
        "gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"]
    assert model_list("gemini-3.8-flash", "") == ["gemini-3.8-flash"]


def test_bad_fallback_is_skipped_when_primary_overloaded(monkeypatch):
    import httpx
    from openai import BadRequestError, InternalServerError

    from app.config import get_settings
    from app.genie.llm import LLM, Usage

    s = get_settings().model_copy(update={"llm_api_key": "x", "llm_reasoning_effort": "",
                                          "llm_model": "main", "llm_fallback_models": "broken,good"})
    llm = LLM(s)
    tried = []

    class Msg:
        def model_dump(self, exclude_none=True):
            return {"role": "assistant", "content": "ok"}

    class Resp:
        usage = None
        choices = [type("C", (), {"message": Msg()})()]

    async def create(**kw):
        tried.append(kw["model"])
        req = httpx.Request("POST", "https://x")
        if kw["model"] == "main":
            raise InternalServerError("overloaded", response=httpx.Response(503, request=req), body=None)
        if kw["model"] == "broken":
            raise BadRequestError("unexpected model name format", response=httpx.Response(400, request=req), body=None)
        return Resp()

    async def no_sleep(_):
        return None

    monkeypatch.setattr(llm.client.chat.completions, "create", create)
    monkeypatch.setattr("app.genie.llm.asyncio.sleep", no_sleep)
    out = asyncio.run(llm.chat([{"role": "user", "content": "hi"}], [], Usage()))
    assert out["content"] == "ok" and tried == ["main", "broken", "good"]
    # The next call goes straight to the model that worked, skipping the overloaded and broken ones
    tried.clear()
    asyncio.run(llm.chat([{"role": "user", "content": "hi"}], [], Usage()))
    assert tried == ["good"]


def test_all_models_busy_fails_fast_with_clear_message(monkeypatch):
    import httpx
    import pytest
    from openai import InternalServerError

    from app.config import get_settings
    from app.genie.llm import LLM, LLMUnavailable, Usage

    s = get_settings().model_copy(update={"llm_api_key": "x", "llm_reasoning_effort": "", "llm_model": "a",
                                          "llm_fallback_models": "b", "llm_max_rounds": 2})
    llm = LLM(s)
    tried = []

    async def create(**kw):
        tried.append(kw["model"])
        req = httpx.Request("POST", "https://x")
        raise InternalServerError("overloaded", response=httpx.Response(503, request=req), body=None)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(llm.client.chat.completions, "create", create)
    monkeypatch.setattr("app.genie.llm.asyncio.sleep", no_sleep)
    with pytest.raises(LLMUnavailable, match="busy"):
        asyncio.run(llm.chat([{"role": "user", "content": "hi"}], [], Usage()))
    assert tried == ["a", "b", "a", "b"]  # one attempt per model per round, no long waits
