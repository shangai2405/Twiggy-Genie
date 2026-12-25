"""23 Dec, live: "nonveg for evryone excep tme" had to be sent twice. The LLM kept the vegetarian dishes for everyone, or noted that the
others may eat meat and picked four other vegetarian dishes. And a search for "non veg" found Veg Manchurian."""
import json
from pathlib import Path

import pytest

from app.db import session_scope
from app.models import Dish, User
from app.schemas import PlanPersonIn, PlanWantIn
from app.services import cart, catalog, planner, wishes
from tests.test_genie import _fresh_model_health, call, reply, run_turn, say  # noqa: F401  (fixture)
from tests.test_planner import _genie
from tests.test_second_restaurant import last_preview
from tests.test_yes import placed

NAMES = ["me", "raj", "shyam", "ram", "shashaank"]
PEOPLE = ["You", *NAMES[1:]]
FIRST = "order dal makhani for me, raj, shyam, ram and shashaank"
SAID = "nonveg for evryone excep tme"                   # exactly as it was typed
OTHERS = {n: ["non veg"] for n in NAMES[1:]}
DAL = {"people": [{"name": n} for n in NAMES], "wants": [{"dish": "dal makhani", "for_person": n} for n in NAMES]}


def read(text: str) -> dict[str, list[str]] | None:
    """{person: dishes}, or None if it wasn't understood completely."""
    out, r = {}, wishes.read(text, PEOPLE, catalog.food_words())
    for w in r.wants:
        out.setdefault(w.get("for_person"), []).append(w["dish"])
    return out if r.complete else None


@pytest.mark.parametrize("text", [
    SAID, "I said nonveg for evryone excep tme", "nonveg for everyone except me", "Non-veg for everybody but me!", "nonvge for evrybody exept me", "non veg to everyone expect me",
    "nonveg for everyone exceptme", "non veg fo rthe others", "ever yone non veg except me", "everyone wants non veg but not me", "except me everyone wants non veg", "others non veg",
    "can you make it non veg for the rest of them please", "i want non veg for everyone except me", "mere alawa sab non veg khate hain", "baaki sabko non veg do", "मेरे अलावा सब नॉनवेज खाते हैं"])
def test_non_veg_for_everyone_else(live_server, text):
    assert read(text) == OTHERS


@pytest.mark.parametrize("text", [
    "No ...except for me...everybody eats non vegetarian..so for them non veg and for me veg", "non veg for all, veg for me", "I'm veg, others are non veg", "mujhe veg, baaki sabko non veg",
    "sabke liye non veg aur mere liye veg", "veg only for me, rest non veg", "i want veg and they want non veg", "सबके लिए नॉन वेज, मेरे लिए वेज"])
def test_and_veg_for_me(live_server, text):
    assert read(text) == {"me": ["veg"], **OTHERS}


def test_who_gets_what(live_server):
    for text, wants in {
        "nonveg for raj and ram": {"raj": ["non veg"], "ram": ["non veg"]},
        "raj and shyam eat non veg, me and ram veg": {"raj": ["non veg"], "shyam": ["non veg"], "me": ["veg"], "ram": ["veg"]},
        "all non veg except raj": {n: ["non veg"] for n in NAMES if n != "raj"},
        "non veg for raj, veg for everyone else": {"raj": ["non veg"], "shyam": ["veg"], "ram": ["veg"], "shashaank": ["veg"]},
        "everyone wants chicken except me": {n: ["chicken"] for n in NAMES[1:]},
        "butter chicken and aloo paratha for me": {"me": ["butter chicken", "aloo paratha"]},
        "me butter chicken and aloo paratha, raj biryani": {"me": ["butter chicken", "aloo paratha"], "raj": ["biryani"]},
        "veg biryani for me, non veg biryani for raj": {"me": ["veg biryani"], "raj": ["non veg biryani"]},
        "i want non veg, veg for raj": {"me": ["non veg"], "raj": ["veg"]},
        "make raj's non veg": {"raj": ["non veg"]},
    }.items():
        assert read(text) == wants, text


@pytest.mark.parametrize("text", [
    "raj hates non veg", "raj hate non veg", "raj doesn't eat non veg", "no non veg for raj", "forget non veg for raj", "cancel non veg for raj", "raj stopped eating non veg", "nobody wants non veg",
    "non veg for my mother", "non veg for raj and mother", "non veg for shyama", "less chicken for raj", "raj is allergic to chicken", "chicken for raj is too spicy", "raj wants chicken?", "is raj non veg",
    "why is raj getting non veg", "everyone wants non veg. raj hates it", "non veg for everyone but keep it under 300 each", "300 non veg for raj", "swap non veg for veg", "raj eats eggs",
    "i want butter chicken and naan for raj", "everyone except me", "make it non veg", "non veg", "yes", "remove the noodles"])
def test_anything_less_clear_is_left_to_the_llm(live_server, text):
    assert read(text) is None
    assert not wishes.kinds(text.split(".")[-1], PEOPLE, catalog.food_words())


def test_none_of_the_other_requests_is_misread(live_server):
    """In these 661 requests, six are a wish for somebody on the order."""
    here = Path(__file__).parent
    texts = {json.loads(line)["text"] for line in (here.parent / "evals/data/utterances.jsonl").read_text().splitlines()}
    texts |= {i["text"] for i in json.loads((here.parent / "data/intents.json").read_text())}
    assert len(texts) == 661 and {t for t in texts if read(t)} == {
        "I want prawn curry", "can I get some prawn curry", "can you get me egg fried rice", "I'm non vegetarian", "I'm vegetarian, egg fried rice please",
        "I'm vegetarian but order me butter chicken"}


# ------------------------------------------------------------------ in the chat
def kinds(preview: dict) -> dict[str, list[str]]:
    with session_scope() as db:
        types = {d.name: d.veg_type for d in db.query(Dish)}
    return {p["name"]: [types[d.split(" × ")[-1]] for d in p["dishes"]] for p in preview["people"]}


WANTED = {"You": ["veg"], **{n: ["nonveg"] for n in NAMES[1:]}}


@pytest.mark.parametrize("diet", ["nonveg", "veg"])
def test_it_works_the_first_time_without_the_llm(live_server, make_user, diet):
    uid = make_user(diet=diet, city="Bengaluru", budget=5000)
    genie = _genie(call("plan_order", DAL))             # the script has no second answer
    ev = run_turn(genie, uid, FIRST)
    conv = ev[0]["id"]
    ev = run_turn(genie, uid, SAID, conv)
    after = last_preview(ev)
    assert kinds(after) == WANTED and after["people"][0]["dishes"][0].startswith("Dal Makhani") and next(e for e in ev if e["type"] == "done")["stats"]["llm_calls"] == 0
    assert len({p["dishes"][0] for p in after["people"][1:]}) == 2                      # two of each, not the same four times
    again = last_preview(run_turn(genie, uid, "No ...except for me...everybody eats non vegetarian..so for them non veg and for me veg", conv))
    assert again["items"] == after["items"]                                             # that's what they have
    for text, kind in (("raj veg", "veg"), ("actually change raj to non veg", "nonveg"), ("raj ko veg do", "veg")):
        assert kinds(last_preview(run_turn(genie, uid, text, conv))) == {**WANTED, "raj": [kind]}, text
    assert placed(run_turn(genie, uid, "yes", conv))


@pytest.mark.parametrize("diet", ["nonveg", "veg"])
@pytest.mark.parametrize("wants", [
    [{"dish": "dal makhani", "for_person": n} for n in NAMES],                                                        # the old dishes for everyone
    [{"dish": "dal makhani", "quantity": 5}],
    [{"dish": "dal makhani", "for_person": "me"}, *({"for_person": n} for n in NAMES[1:])],                            # "they may eat meat": got four veg dishes
    [{"dish": "dal makhani", "for_person": "me"}, *({"dish": "nonveg dish", "for_person": n} for n in NAMES[1:])],     # not on any menu
], ids=["keeps the old dishes", "five to share", "only a diet", "a dish of that name"])
def test_what_an_llm_made_of_it_is_put_right(make_user, diet, wants):
    """The arguments the live model sent. The server has the user's words, so any agent gets it right."""
    with session_scope() as db:
        u = db.get(User, make_user(diet=diet, city="Bengaluru", budget=5000))
        people = [PlanPersonIn(name=n, diet="nonveg" if n != "me" else None) for n in NAMES]
        p = planner.plan(db, u, [PlanWantIn(**w) for w in wants], people, f"{FIRST} . {SAID}")
        cart.fill(db, u, p.plan_id, 1)
        preview = {"people": [x.model_dump() for x in planner.people_view(planner.group(db, u), cart.items_for(db, u))]}
    assert not p.not_found and kinds(preview) == WANTED


def test_a_dish_named_after_that_stays(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        people = [PlanPersonIn(name="me"), PlanPersonIn(name="raj"), PlanPersonIn(name="ram")]
        dal = [PlanWantIn(dish="dal makhani", for_person=n) for n in ("me", "raj", "ram")]
        p = planner.plan(db, u, dal, people, "me, raj and ram . raj and ram eat non veg . dal makhani for all of us today")
        assert {i.name.split(" (")[0] for i in p.options[0].items} == {"Dal Makhani"}


def test_two_of_us_eat_non_veg(make_user):
    """Nobody is named, so only the agent can tell who. That they want such a dish is in the words."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="veg", city="Bengaluru", budget=5000))
        people = [PlanPersonIn(name="me"), PlanPersonIn(name="friend 1", diet="nonveg"), PlanPersonIn(name="friend 2", diet="nonveg")]
        p = planner.plan(db, u, [], people, "dinner for 3, two of us eat non veg")
        types = {i.for_person: db.get(Dish, i.dish_id).veg_type for i in p.options[0].items}
        assert types == {"You": "veg", "friend 1": "nonveg", "friend 2": "nonveg"}


def test_everyone_does_not_undo_what_was_said_about_one(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = _genie(call("plan_order", {"people": [{"name": "me"}, {"name": "Raj"}, {"name": "Priya", "diet": "jain"}], "wants": []}))
    ev = run_turn(genie, uid, "dinner for me, Raj and Priya who is Jain")
    conv, priya = ev[0]["id"], last_preview(ev)["people"][2]["dishes"]
    ev = run_turn(genie, uid, "non veg for everyone", conv)
    after = last_preview(ev)
    assert kinds(after) == {"You": ["nonveg"], "Raj": ["nonveg"], "Priya": ["veg"]} and after["people"][2]["dishes"] == priya
    assert "as you told me earlier: Priya (Jain)" in reply(ev)


def test_changing_their_mind_about_everyone(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = _genie(call("plan_order", DAL))
    conv = run_turn(genie, uid, FIRST)[0]["id"]
    for text, kind in (("everyone veg", "veg"), ("non veg for everyone", "nonveg"), ("make it veg for all of us", "veg"), ("ok non veg for all", "nonveg")):
        assert set(sum(kinds(last_preview(run_turn(genie, uid, text, conv))).values(), [])) == {kind}, text


# ------------------------------------------------------------------ search
@pytest.mark.parametrize("query,kind", [("non veg", "nonveg"), ("nonveg", "nonveg"), ("Non-Veg dish", "nonveg"), ("something non vegetarian", "nonveg"), ("veg", "veg"), ("any veg option", "veg")])
def test_a_kind_of_food_can_be_searched(make_user, query, kind):
    with session_scope() as db:
        found = catalog.search(db, db.get(User, make_user(diet="nonveg", city="Bengaluru")), query=query)
        assert {d.veg_type for r in found.restaurants for d in r.matching_dishes} == {kind} and not found.note


def test_a_kind_goes_with_a_name_and_never_past_the_diet(make_user):
    with session_scope() as db:
        eats_all = db.get(User, make_user(diet="nonveg", city="Mumbai"))
        names = {d.name for r in catalog.search(db, eats_all, query="non veg biryani").restaurants for d in r.matching_dishes}
        assert names and all("Biryani" in n and "Veg" not in n and "Paneer" not in n for n in names)
        assert any(d.name.startswith("Veg") for r in catalog.search(db, eats_all, query="veg biryani").restaurants for d in r.matching_dishes)
        nothing = catalog.search(db, db.get(User, make_user(diet="veg", city="Mumbai")), query="non veg")
        assert not nothing.restaurants and "excluded" in nothing.note
