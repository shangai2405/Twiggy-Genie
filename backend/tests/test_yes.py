"""A yes places an order. On 23 Dec the live version took "yes, option 2" and "haan lekin do kar do" as a yes to the order as it was."""
import json
from pathlib import Path

import pytest

from app.genie.agent import Genie
from app.genie.phrases import language
from app.genie.policy import classify_reply, option_asked
from tests.test_genie import FakeLLM, _fresh_model_health, call, last_tool, reply, run_turn, say  # noqa: F401  (fixture)

YES = """yes|Yes!|YES 🙏|y|k|yes please|Yes, place it|Yes, confirm|yes place the order|ok|okay go ahead|sure, go ahead and place it|yep do it|yeah that works|confirm|done
perfect, order it|yes i want to spend that|yes again|sounds good, thanks|yes thank you|that's fine, place it|let's do it|ok this is perfect|yes looks amazing
haan|haan ji|haan haan|Haan, order karo|Haan, pakka|haan kar do|haan bas|theek hai|thik hai|kar do|kar do na|order kar do|order place kar do|chalega|bilkul|phir se yes|haan bhai bhej do
haan mangwa do|ok bhai jaldi bhejo|हाँ|हां जी|ठीक है|हाँ, ऑर्डर करो|हाँ, पक्का"""
NO = "no|nope|no thanks|No|don't|don't place it|wait|stop|not now|never mind|cancel|no, cancel it|ok cancel it|nahi|Nahi|nahi chahiye|rehne do|नहीं|नहीं चाहिए|मत करो"
OTHER = """yes option 2|ok, option 3 please|yes, the second one|yes cheapest one|yes for two people|ok 2 of them|ok make it 3|yes but make it two|yes and one more|ok add a coke
yes with extra cheese|yes no onions|no onions please|no i want something else|yes to mumbai office|yes tomorrow|yes order from another place|yes ₹300|2|order|order placed
is it spicy?|is it done|is it done?|done?|ok is this good|which one is cheaper|sure is it spicy|ha ha|haan jaldi wala
haan lekin do kar do|haan do kar do|haan par paneer hata do|haan aur ek dosa bhi|haan sirf ek|theek hai lekin sasta wala|हाँ लेकिन दो कर दो|हाँ दो कर दो"""


@pytest.mark.parametrize("kind,texts", [("affirm", YES), ("deny", NO), ("other", OTHER)])
def test_only_a_message_that_is_nothing_but_a_yes_is_a_yes(kind, texts):
    wrong = {t: classify_reply(t) for t in texts.replace("\n", "|").split("|") if classify_reply(t) != kind}
    assert not wrong


def test_no_order_request_is_ever_a_yes():
    """None of the 661 labelled requests may confirm a waiting order, with or without a yes in front."""
    lines = (Path(__file__).parents[1] / "evals/data/utterances.jsonl").read_text().splitlines()
    texts = [json.loads(line)["text"] for line in lines]
    assert not [t for t in texts for p in ("", "yes ", "ok, ", "haan ") if classify_reply(p + t) == "affirm"]


def test_picking_an_option_in_words():
    options = [{"option": 1, "label": "Cheapest within the hour"}, {"option": 2, "label": "Cheapest"}, {"option": 3, "label": "Quickest"}]
    for text, n in {"option 2": 2, "Option 3": 3, "yes option 2": 2, "ok, option 3 please": 3, "yes, the second one": 2, "cheapest please": 2, "quickest": 3,
                    "i'll take option two": 2, "doosra wala": 2, "sabse sasta wala": 2, "haan option 2 kar do": 2, "first": 1}.items():
        assert option_asked(text, options) == n, text
    for text in ("option 5", "option 2 but no nuts", "2", "make it two", "one more", "best rated", "cheapest biryani", "yes"):
        assert option_asked(text, options) is None, text


def test_the_language_follows_the_user():
    for text, lang in {"mere liye pav bhaji aur Neha ke liye hakka noodles": "hinglish", "kuch spicy mangwa do": "hinglish", "कुछ तीखा मंगवा दो": "hi",
                       "veg chow mein please": "en", "order for me and Abhi": "en", "hi do you have dosa": "en", "order from Sharma ka Dhaba": "en"}.items():
        assert language(text) == lang, text
    for short in ("yes", "option 2", "Yes, place it", "I want to change something"):
        assert language(short, "hinglish") == "hinglish" and language(short, "en") == "en", short


def _search_add_preview(query):
    add = lambda m, t: call("add_to_cart", {"dish_id": last_tool(m)["restaurants"][0]["matching_dishes"][0]["id"]}, "c2")(m, t)      # noqa: E731
    return [call("search_restaurants", {"query": query}), add, call("preview_order", {}, "c3")]


def placed(ev):
    return [e["order"] for e in ev if e["type"] == "order" and e["order"]["status"] == "PLACED"]


def test_a_hinglish_order_from_start_to_finish(live_server, make_user):
    uid = make_user(diet="veg", city="Bengaluru", budget=5000)
    two = lambda m, t: call("update_cart_item", {"dish_id": last_tool(m)["items"][0]["dish_id"], "quantity": 2}, "c5")(m, t)          # noqa: E731
    genie = Genie(llm=FakeLLM([*_search_add_preview("dosa"), call("view_cart", {}, "c4"), two, call("preview_order", {}, "c6")]))
    ev = run_turn(genie, uid, "bhai ek dosa mangwa do")
    conv, buttons = ev[0]["id"], next(e["quick_replies"] for e in ev if e["type"] == "message")
    assert reply(ev).startswith("Ye raha aapka order") and buttons == ["Haan, order karo", "Kuch badalna hai"]
    ev = run_turn(genie, uid, "haan lekin do kar do", conv)                    # "yes, but make it two"
    assert not placed(ev) and "2 ×" in reply(ev)
    ev = run_turn(genie, uid, buttons[0], conv)
    assert placed(ev)[0]["items"][0]["quantity"] == 2 and reply(ev).startswith("Order ho gaya!")


def test_yes_option_2_switches_and_orders_nothing(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = Genie(llm=FakeLLM([call("plan_order", {"wants": [{"dish": "masala dosa"}, {"dish": "butter chicken"}]})]))
    ev = run_turn(genie, uid, "masala dosa and butter chicken in one order")
    plan = next(e["plan"] for e in ev if e["type"] == "plan")
    ev2 = run_turn(genie, uid, "yes, option 2", ev[0]["id"])
    assert not placed(ev2) and next(e["preview"] for e in ev2 if e["type"] == "preview")["total"] == plan["options"][1]["total"]
    assert placed(run_turn(genie, uid, "yes", ev[0]["id"]))[0]["total"] == plan["options"][1]["total"]


def test_a_yes_to_another_question_does_not_order(live_server, make_user):
    """Preview, "is it spicy?", "Yes. Want something milder?", "yes": that yes is about the milder dish."""
    uid = make_user(diet="veg", city="Bengaluru", budget=5000)
    genie = Genie(llm=FakeLLM([*_search_add_preview("dosa"), say("It is. Would you like something milder?"), say("It has a potato filling."), ]))
    conv = run_turn(genie, uid, "a masala dosa please")[0]["id"]
    run_turn(genie, uid, "is it spicy?", conv)
    ev = run_turn(genie, uid, "yes", conv)
    assert not placed(ev) and reply(ev).startswith("Just so I don't place it by mistake") and [e for e in ev if e["type"] == "preview"]
    run_turn(genie, uid, "what is in it?", conv)                               # an answer without a question of its own
    assert placed(run_turn(genie, uid, "yes", conv))


def test_place_it_is_clear_whatever_was_said_in_between(live_server, make_user):
    uid = make_user(diet="veg", city="Bengaluru", budget=5000)
    genie = Genie(llm=FakeLLM([*_search_add_preview("dosa"), say("It is. Would you like something milder?")]))
    conv = run_turn(genie, uid, "a masala dosa please")[0]["id"]
    run_turn(genie, uid, "is it spicy?", conv)
    assert placed(run_turn(genie, uid, "Yes, place it", conv))                 # what the button in the order panel sends


def test_hindi_script(live_server, make_user):
    uid = make_user(diet="veg", city="Bengaluru", budget=300)
    genie = Genie(llm=FakeLLM(_search_add_preview("dosa")))
    ev = run_turn(genie, uid, "एक डोसा मंगवा दो")
    assert reply(ev).startswith("ये रहा आपका ऑर्डर")
    ev2 = run_turn(genie, uid, "हाँ", ev[0]["id"])
    if not placed(ev2):                                                        # over the usual budget: the second question
        assert "एक बार फिर" in reply(ev2)
        ev2 = run_turn(genie, uid, "हाँ, पक्का", ev[0]["id"])
    assert placed(ev2) and reply(ev2).startswith("ऑर्डर हो गया")
