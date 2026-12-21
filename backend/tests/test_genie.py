"""Genie's code-level gates, driven by a scripted fake LLM (no API key needed)."""
import asyncio
import json

from app.genie.agent import Genie
from app.genie.policy import asks_to_cancel, classify_reply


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
