"""24 Dec, QA: after "vegetarian food under 300, no peanuts, in 60 minutes", 24 of 35 harmless messages ("show my cart", "the dosa please", "how long
will it take?") counted as a new request, and the budget and the time limit were gone without a word. "Actually, make it ₹350" changed nothing."""
import asyncio
import json

import pytest

from app.db import session_scope
from app.genie.agent import Genie
from app.genie.llm import LLMUnavailable
from app.models import User
from app.services import cart, catalog, intent, ledger, orders
from tests.test_genie import FakeLLM, _fresh_model_health, add_first, call, reply, run_turn, say  # noqa: F401  (fixture)

FIRST = "vegetarian food under 300, no peanuts, in 60 minutes"
LIST = "I found Masala Dosa ₹210, Idli ₹150 and Veg Thali ₹280."
FULL = {("max_total", 300), ("max_eta", 60), ("avoid_allergen", "peanut"), ("diet", "veg")}

SAME = """show my cart|what's in my cart?|what is the total?|how long will it take?|is it spicy?|which one is cheapest?|any discounts?|tell me a joke|what's the weather like?|I need a refund
I like the dosa|the dosa please|I want the masala dosa|go with idli|I'll have the thali|masala dosa|something else|show more options|anything cheaper?|less spicy please|not spicy
do you have cold drinks?|what about dessert|can it come faster|wo wala de do|kitna time lagega|aur kuch dikhao|order the cheapest|under 250 please|within 40 minutes|make it two"""
NEW = """I want a chocolate brownie|get me chettinad chicken|order a chicken biryani for the office|dinner for 4 under 2000|bring me a brownie under 150|mujhe biryani chahiye
ek pav bhaji mangwa do|can you order fried rice for me|start over|new order please, noodles|forget that, new order: noodles|I'm craving gulab jamun"""


def limits(uid: int) -> set:
    with session_scope() as db:
        return {(c.kind, c.value) for c in ledger.constraints_of(ledger.active(db, db.get(User, uid))) if c.strength == "hard"}


def test_a_new_request_has_to_look_like_one(live_server):
    menu = catalog.food_words()
    assert not [t for t in SAME.replace("\n", "|").split("|") if intent.parse(t, menu).starts_anew]
    assert not [t for t in NEW.replace("\n", "|").split("|") if not intent.parse(t, menu).starts_anew]


@pytest.mark.parametrize("text", ["show my cart", "how long will it take?", "the dosa please", "masala dosa", "mujhe dosa chahiye", "get me an idli then", "something else"])
def test_limits_survive_what_is_said_on_the_way(live_server, make_user, text):
    """"Mujhe dosa chahiye" would be a new request, if Genie hadn't just offered a dosa."""
    uid = make_user(diet="nonveg", budget=5000)
    genie = Genie(llm=FakeLLM([say(LIST)] + [say("Sure.")] * 3))
    conv = run_turn(genie, uid, FIRST)[0]["id"]
    assert limits(uid) == FULL
    run_turn(genie, uid, text, conv)
    assert limits(uid) == FULL


def test_a_new_request_still_drops_the_old_budget(live_server, make_user):
    uid = make_user(diet="nonveg", budget=5000)
    genie = Genie(llm=FakeLLM([say(LIST), say("Sure.")]))
    run_turn(genie, uid, "I want butter chicken", run_turn(genie, uid, FIRST)[0]["id"])
    assert limits(uid) == {("avoid_allergen", "peanut")}                       # an allergy isn't about one meal


@pytest.mark.parametrize("text", ["Actually, make it ₹350.", "make it 350", "350 instead", "no wait, 350 rupees", "increase the budget to 350", "₹350"])
def test_changing_the_budget(live_server, make_user, text):
    uid = make_user(diet="nonveg", budget=5000)
    genie = Genie(llm=FakeLLM([call("search_restaurants", {"query": "dosa"}), add_first(), call("preview_order", {}, "c3"), say("Okay.")]))
    conv = run_turn(genie, uid, "Order food for ₹250.")[0]["id"]
    assert limits(uid) == {("max_total", 250)}
    run_turn(genie, uid, text, conv)
    assert limits(uid) == {("max_total", 350)}


def test_limits_last_as_long_as_the_chat(live_server, make_user, monkeypatch):
    """They expired after 30 minutes, also in the middle of a conversation."""
    uid = make_user(diet="nonveg", budget=5000)
    genie = Genie(llm=FakeLLM([say(LIST)] + [say("Sure.")] * 9))
    conv = run_turn(genie, uid, FIRST)[0]["id"]
    real, clock = genie.s.intent_ttl_seconds, {"passed": 0}
    import app.genie.agent as agent
    now, start = ledger._now, agent.time.time
    monkeypatch.setattr(ledger, "_now", lambda: now() + ledger.timedelta(seconds=clock["passed"]))
    monkeypatch.setattr(agent.time, "time", lambda: start() + clock["passed"])
    for _ in range(4):
        clock["passed"] += real * 0.6
        run_turn(genie, uid, "tell me a joke", conv)
    assert clock["passed"] > 2 * real and limits(uid) == FULL


def test_a_preview_keeps_the_limits_alive(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        ledger.record(db, u, "under 500").expires_at = orders.utcnow() + ledger.timedelta(seconds=5)
        cart.add(db, u, "D0001")
        orders.preview(db, u)
        assert ledger._aware(ledger.active(db, u).expires_at) > orders.utcnow() + ledger.timedelta(minutes=20)


def test_an_agent_that_answers_questions_keeps_them_too(make_user):
    """Over MCP, where the server only sees the words."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        ledger.record(db, u, FIRST)
        for text in ("the masala dosa please", "what is the total?", "I need a refund"):
            ledger.record(db, u, text)
            assert {(c.kind, c.value) for c in ledger.constraints_of(ledger.active(db, u))} == FULL, text


def test_find_shows_and_order_acts(live_server, make_user):
    """"Find vegetarian food under ₹300" put a dish into the cart. Someone who is looking wants to see what there is."""
    asks = [call("search_restaurants", {}), say("Masala Dosa ₹210, 30 min. Idli ₹150, 25 min. Which one would you like?")]
    looking = run_turn(Genie(llm=FakeLLM(list(asks))), make_user(diet="veg", budget=5000), "Find vegetarian food under ₹300.")
    assert reply(looking).endswith("Which one would you like?") and not [e for e in looking if e["type"] == "preview"]
    ordering = run_turn(Genie(llm=FakeLLM([*asks, lambda m, t: call("add_to_cart", {"dish_id": json.loads(next(x for x in m if x["role"] == "tool")["content"])
                        ["restaurants"][0]["matching_dishes"][0]["id"]}, "a2")(m, t), call("preview_order", {}, "a3")])), make_user(diet="veg", budget=5000), "Order vegetarian food under ₹300.")
    assert [e for e in ordering if e["type"] == "preview"]


def test_try_again_knows_what_was_asked(live_server, make_user):
    """When every model was busy, the message was lost, and "try again" had nothing to go on."""
    uid, seen = make_user(diet="veg", budget=5000), []

    def busy(m, t):
        raise LLMUnavailable("All AI models are busy right now. Please try again in a minute.")

    def look(m, t):
        seen.extend(x["content"] for x in m if x["role"] == "user")
        return {"role": "assistant", "content": "Here is a dosa."}
    genie, conv = Genie(llm=FakeLLM([busy, look])), {}

    async def first():
        async for e in genie.turn(uid, "something spicy under 300", None):
            conv.setdefault("id", e.get("id"))
    with pytest.raises(BaseException):  # noqa: B017 - the MCP client may wrap it in a group
        asyncio.run(first())
    run_turn(genie, uid, "try again", conv["id"])
    assert seen == ["something spicy under 300", "try again"] and ("max_total", 300) in limits(uid)
