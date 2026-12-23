"""Genie's code-level gates, driven by a scripted fake LLM (no API key needed)."""
import asyncio
import json
import time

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

    async def chat(self, messages, tools, usage, tool_choice="auto"):
        self.seen_tools.append({t["function"]["name"] for t in tools})
        self.tool_choice = tool_choice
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


def _llm_with(monkeypatch, behaviour: dict):
    """An LLM over fake models. behaviour: model -> seconds to answer, or an HTTP status to fail with right away."""
    import httpx
    from openai import APIStatusError

    from app.config import get_settings
    from app.genie.llm import LLM

    names = list(behaviour)
    llm = LLM(get_settings().model_copy(update={"llm_api_key": "x", "llm_reasoning_effort": "", "llm_hedge_seconds": 0.1,
                                                "llm_model": names[0], "llm_fallback_models": ",".join(names[1:])}))
    started = []

    async def create(**kw):
        model = kw["model"]
        started.append(model)
        if behaviour[model] >= 100:
            raise APIStatusError("no", response=httpx.Response(behaviour[model], request=httpx.Request("POST", "https://x")), body=None)
        await asyncio.sleep(behaviour[model])
        message = type("M", (), {"model_dump": lambda self, exclude_none=True: {"content": model}})()
        return type("R", (), {"usage": None, "choices": [type("C", (), {"message": message})()]})()

    monkeypatch.setattr(llm.client.chat.completions, "create", create)

    def ask():
        from app.genie.llm import Usage
        started.clear()
        t0 = time.perf_counter()
        return asyncio.run(llm.chat([], [], Usage()))["content"], list(started), time.perf_counter() - t0
    return ask


def test_a_hung_model_does_not_hold_up_the_reply(monkeypatch):
    """23 Dec evening: gemini-3.8-flash accepted requests and never answered, so each step cost a 25 s timeout."""
    ask = _llm_with(monkeypatch, {"hung": 30, "good": 0.01})
    answer, started, seconds = ask()
    assert answer == "good" and started == ["hung", "good"] and seconds < 1
    assert ask()[:2] == ("good", ["good"])                      # and the next step doesn't start with the hung one


def test_overloaded_models_are_skipped_without_waiting(monkeypatch):
    answer, started, seconds = _llm_with(monkeypatch, {"hung": 30, "busy": 503, "busier": 429, "good": 0.01})()
    assert answer == "good" and len(started) == 4 and seconds < 0.25    # one wait for "hung", none for the busy ones


def test_a_slow_answer_still_counts(monkeypatch):
    ask = _llm_with(monkeypatch, {"slow": 0.2, "slower": 5})
    assert ask()[:2] == ("slow", ["slow", "slower"])
    assert ask()[1][0] == "slow"


def test_a_bad_key_is_reported_not_retried(monkeypatch):
    from openai import APIStatusError
    with pytest.raises(APIStatusError):
        _llm_with(monkeypatch, {"main": 401, "good": 0.01})()


def test_a_swap_is_never_silent(live_server, make_user):
    """23 Dec, intent 24: asked for Chinese (soy allergy), got a biryani preview without a word about it."""
    def ask(text, query, lead=None, **profile):
        preview = lambda m, t: {**call("preview_order", {}, "c3")(m, t), **({"content": lead} if lead else {})}
        genie = Genie(llm=FakeLLM([call("search_restaurants", {"query": query}), add_first(), preview]))
        return reply(run_turn(genie, make_user(budget=2000, **{"diet": "veg", "city": "Chennai", **profile}), text))
    assert ask("chinese food, I am allergic to soy", "paneer", allergens=["soy"]).startswith("I couldn't find any “chinese”")
    explained = ask("chinese food, I am allergic to soy", "paneer", "All the Chinese here has soy, so here's paneer instead.", allergens=["soy"])
    assert "I couldn't find" not in explained
    for text, query in (("yaar ek dosa bhej do office mein", "dosa"), ("masala dosas please bro", "masala dosa"), ("something spicy lol", ""), ("one large special order", "")):
        assert ask(text, query, city="Bengaluru").startswith(("Here's your order", "Ye raha aapka order")), text


def test_replies_are_checked_before_the_user_sees_them(live_server, make_user):
    """23 Dec, intent 19: "I've gone ahead with ... Here is your order preview:" with an empty cart. Intent 20: Hindi for an English message."""
    uid = make_user(diet="veg", city="Bengaluru", budget=2000)
    genie = Genie(llm=FakeLLM([call("search_restaurants", {"query": "dosa"}), say("I've gone ahead with a dosa. Here is your order preview:"),
                               add_first(), call("preview_order", {}, "c3")]))
    ev = run_turn(genie, uid, "something with rice, egg free")
    assert [e for e in ev if e["type"] == "preview"] and "gone ahead" not in reply(ev)
    hindi = "₹150 के अंदर कोई dessert नहीं है।"
    assert reply(run_turn(Genie(llm=FakeLLM([say(hindi), say("No dessert under ₹150 here.")])), uid, "a dessert under 150")) == "No dessert under ₹150 here."
    assert reply(run_turn(Genie(llm=FakeLLM([say(hindi)])), uid, "150 के अंदर कुछ मीठा")) == hindi
    assert reply(run_turn(Genie(llm=FakeLLM([say(hindi), say(hindi)])), uid, "a dessert under 150")) == hindi      # corrected once, never in a loop


# ------------------------------------------------------------------ running out of steps
def _short_genie(steps, max_steps=2):
    genie = Genie(llm=FakeLLM(steps))
    genie.s = genie.s.model_copy(update={"genie_max_steps": max_steps})
    return genie


def test_out_of_steps_with_a_filled_cart_still_previews(live_server, make_user):
    """23 Dec, intent 15: eight steps of searching, a dish added in the last one, then "I couldn't finish that"."""
    uid = make_user(diet="veg", city="Bengaluru", budget=2000)
    genie = _short_genie([call("search_restaurants", {"query": "dosa"}), add_first()])
    ev = run_turn(genie, uid, "a dosa")
    assert "Reply **yes**" in reply(ev) and [e for e in ev if e["type"] == "preview"]
    ev = run_turn(genie, uid, "yes", ev[0]["id"])
    assert [e for e in ev if e["type"] == "order" and e["order"]["status"] == "PLACED"]


@pytest.mark.parametrize("steps", [[call("search_restaurants", {"query": "biryani"}), call("search_restaurants", {"query": "rice"}, "c2")], [say("")]])
def test_out_of_steps_or_an_empty_reply_ends_with_an_answer(live_server, make_user, steps):
    uid = make_user(diet="nonveg", city="Delhi")
    genie = _short_genie([*steps, say("Delhi has no biryani. How about Butter Chicken?")])
    ev = run_turn(genie, uid, "chicken biryani for two")
    assert reply(ev).startswith("Delhi has no biryani") and genie.llm.tool_choice == "none"


# ------------------------------------------------------------------ the intent ledger inside Genie
def add_first(cid="c2", pick=lambda dishes: dishes[0]):
    """Adds a dish from the last search result."""
    def step(m, t):
        dishes = [d for r in last_tool(m)["restaurants"] for d in r["matching_dishes"]]
        return call("add_to_cart", {"dish_id": pick(dishes)["id"]}, cid)(m, t)
    return step


def kinds(events, etype="tool_call"):
    return [(e["name"], e["by"]) for e in events if e["type"] == etype]


def reply(events):
    return next(e["text"] for e in events if e["type"] == "message")


def test_llm_never_sees_the_ledger_controls(live_server, make_user):
    uid = make_user(diet="nonveg")
    seen = {}

    def spy(m, t):
        seen.update({x["function"]["name"]: set(x["function"]["parameters"]["properties"]) for x in t})
        return {"role": "assistant", "content": "Hello."}

    run_turn(Genie(llm=FakeLLM([spy])), uid, "hi")
    assert "declare_intent" not in seen and "place_order" not in seen
    assert all(not {"user_request", "override_constraints"} & params for params in seen.values())


def test_careless_llm_is_held_to_the_users_words(live_server, make_user):
    """The LLM ignores 'under 300' and adds a ₹343 dish. The server refuses, and the LLM has to find another."""
    uid = make_user(diet="nonveg", budget=5000)
    refused = {}

    def recover(m, t):
        refused["text"] = m[-1]["content"]
        return call("clear_cart", {}, "c4")(m, t)

    llm = FakeLLM([call("add_to_cart", {"dish_id": "D0001"}, "c2"), call("preview_order", {"max_total": 9999}, "c3"), recover,
                   call("search_restaurants", {}, "c5"), add_first("c6"), call("preview_order", {}, "c7")])
    ev = run_turn(Genie(llm=llm), uid, "order me dinner under 300")
    assert kinds(ev)[0] == ("declare_intent", "code")
    assert "CONSTRAINT_MISMATCH" in refused["text"] and "under 300" in refused["text"]
    assert next(e for e in ev if e["type"] == "preview")["preview"]["total"] <= 300


def test_users_own_edit_past_the_limit_needs_two_yeses(live_server, make_user):
    uid = make_user(diet="nonveg", budget=5000)
    llm = FakeLLM([call("search_restaurants", {"query": "dosa"}), add_first(), call("preview_order", {}, "c3")])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "a dosa under 400")
    conv = ev[0]["id"]
    item = next(e for e in ev if e["type"] == "preview")["preview"]["items"][0]
    double = item["unit_price"] * 2
    assert double > 400

    llm.steps = [call("update_cart_item", {"dish_id": item["dish_id"], "quantity": 2}, "d1"), call("preview_order", {}, "d2")]
    ev = run_turn(genie, uid, "make it two", conv)
    assert ("preview_order", "code") in kinds(ev)                      # shown to the user with the warning, not refused
    assert "You said “under 400”" in reply(ev) and f"₹{double}" in reply(ev)
    ev = run_turn(genie, uid, "yes", conv)                             # first yes: asked again, nothing placed
    assert "past the limit you gave (“under 400”)" in reply(ev) and "order" not in [e["type"] for e in ev]
    ev = run_turn(genie, uid, "yes", conv)
    order = next(e for e in ev if e["type"] == "order")["order"]
    assert order["total"] == double


def test_answer_to_a_question_keeps_the_limit(live_server, make_user):
    """'You choose' or 'South Indian' answers Genie; it isn't a new request that forgets 'under 250'."""
    uid = make_user(diet="nonveg", budget=5000)
    llm = FakeLLM([call("ask_user", {"question": "What kind of food?", "options": ["South Indian", "Chinese"]})])
    genie = Genie(llm=llm)
    ev = run_turn(genie, uid, "something nice under 250")
    conv = ev[0]["id"]
    for answer in ("South Indian, no dairy", "you choose"):
        llm.steps = [call("add_to_cart", {"dish_id": "D0001"}, "e1"), call("preview_order", {}, "e2"), say("Nothing fits.")]
        ev = run_turn(genie, uid, answer, conv)
        bad = [e for e in ev if e["type"] == "tool_result" and not e["ok"]]
        assert bad and "under 250" in " ".join(e["summary"] for e in bad), answer


def test_no_needless_question_when_the_request_is_clear(live_server, make_user):
    """Baseline failure: 'jain food, gluten free' found dishes and still asked which one. Both ways of asking are stopped."""
    uid = make_user(diet="jain", allergens=["gluten"], city="Bengaluru", budget=5000)
    asks = [call("ask_user", {"question": "Which one?", "options": ["A", "B"]}, "a1"), say("I found some great options. Shall I add one?")]
    for ask in asks:
        llm = FakeLLM([call("search_restaurants", {}), ask, lambda m, t: call("add_to_cart", {"dish_id": json.loads(
            next(x for x in m if x["role"] == "tool")["content"])["restaurants"][0]["matching_dishes"][0]["id"]}, "a2")(m, t),
            call("preview_order", {}, "a3")])
        genie = Genie(llm=llm)
        ev = run_turn(genie, uid, "jain food, gluten free")
        assert "preview" in [e["type"] for e in ev] and "Reply **yes**" in reply(ev)
        assert "Shall I add" not in reply(ev)
        llm.steps = [lambda m, t: _assert_valid_history(m[1:]) or {"role": "assistant", "content": "ok"}]
        run_turn(genie, uid, "thanks, one moment", ev[0]["id"])        # the replayed history is still well-formed


def test_justified_questions_still_get_through(live_server, make_user):
    vague = make_user(diet="veg", budget=5000)
    ask = call("ask_user", {"question": "What are you in the mood for?", "options": ["Dosa", "Chaat"]}, "q1")
    ev = run_turn(Genie(llm=FakeLLM([call("search_restaurants", {}), ask])), vague, "something nice")
    assert reply(ev) == "What are you in the mood for?"
    allergic = make_user(diet="nonveg", allergens=["egg"], budget=5000)  # what they named isn't safe for them
    ev = run_turn(Genie(llm=FakeLLM([call("search_restaurants", {"query": "fried rice"}),
                                     say("Egg fried rice isn't safe with your allergy. Would Schezwan fried rice do?")])), allergic, "egg fried rice please")
    assert "isn't safe" in reply(ev)


def test_new_request_forgets_the_old_budget(live_server, make_user):
    uid = make_user(diet="nonveg", budget=5000)
    llm = FakeLLM([say("Nothing fits.")])
    genie = Genie(llm=llm)
    conv = run_turn(genie, uid, "a brownie under 60")[0]["id"]
    llm.steps = [call("add_to_cart", {"dish_id": "D0001"}, "n1"), call("preview_order", {}, "n2")]
    ev = run_turn(genie, uid, "I want chettinad chicken", conv)
    assert "preview" in [e["type"] for e in ev]


# ------------------------------------------------------------------ the chat stream always finishes
def _chat(base, message="hi"):
    import httpx

    from tests.test_api_mcp import _eval_token
    r = httpx.post(f"{base}/api/genie/chat", json={"message": message}, timeout=30,
                   headers={"Authorization": f"Bearer {_eval_token(base)}"})
    return [json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")]


@pytest.mark.parametrize("failure", [asyncio.CancelledError(), RuntimeError("boom"),
                                     BaseExceptionGroup("tg", [asyncio.CancelledError()])])
def test_an_interrupted_turn_tells_the_user(live_server, monkeypatch, failure):
    """Baseline intent 1: the reply stopped after one tool call, with no message and no error."""
    class Interrupted:
        async def turn(self, *_):
            yield {"type": "tool_call", "id": "1", "name": "search_restaurants", "args": {}, "by": "llm"}
            raise failure

    monkeypatch.setattr("app.api.genie_routes.Genie", Interrupted)
    ev = _chat(live_server)
    assert [e["type"] for e in ev] == ["tool_call", "error"]
    assert ev[-1]["message"]
