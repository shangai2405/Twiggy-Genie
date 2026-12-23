"""23 Dec, live: "For shyam hakka noodles" got "Dosa Junction 97 doesn't have Hakka Noodles. Would you like to pick something else?".
Genie now adds it from a second restaurant by itself, and the preview asks. Each restaurant then has its own timeline."""
from datetime import timedelta

import pytest

from app.db import session_scope
from app.genie.agent import named_wants, whole_order
from app.genie.policy import spoken
from app.models import Order, User
from app.schemas import PlanPersonIn, PlanWantIn
from app.services import cart, orders, planner
from tests.test_genie import _fresh_model_health, call, reply, run_turn, say  # noqa: F401  (fixture)
from tests.test_planner import _genie
from tests.test_yes import placed

FIRST = "order for me, Shyam and Raj. butter chicken and aloo paratha for me"
PEOPLE = [{"name": "me"}, {"name": "Shyam"}, {"name": "Raj"}]
WANTS = [{"dish": "butter chicken", "for_person": "me"}, {"dish": "aloo paratha", "for_person": "me"}]
ASKS = "Dosa Junction 97 doesn't have Hakka Noodles. Would you like to pick something else from their menu, or should I look for a different restaurant?"


def last_preview(ev):
    return [e["preview"] for e in ev if e["type"] == "preview"][-1]


@pytest.mark.parametrize("answer", [say(ASKS), call("ask_user", {"question": ASKS})])
def test_genie_adds_the_second_restaurant_itself_and_asks(live_server, make_user, answer):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=400)
    genie = _genie(call("plan_order", {"people": PEOPLE, "wants": WANTS}), answer)
    first = run_turn(genie, uid, FIRST)
    before = last_preview(first)
    assert before["extra_fee"] == 0 and all(len(p["dishes"]) >= 1 for p in before["people"])
    ev = run_turn(genie, uid, "For shyam hakka noodles", first[0]["id"])
    after, text = last_preview(ev), reply(ev)
    assert ASKS not in text and after["extra_fee"] == 40 and len(after["restaurants"]) == 2
    assert f"**{before['restaurant_name']}** doesn't have Veg Hakka Noodles, so I've added it from" in text and "Shall I order from both?" in text
    who = {p["name"]: p["dishes"] for p in after["people"]}
    assert who["Shyam"] == ["Veg Hakka Noodles"] or [d.split(" (")[0] for d in who["Shyam"]] == ["Veg Hakka Noodles"]       # instead of what we had picked for him
    assert who["You"] == {p["name"]: p["dishes"] for p in before["people"]}["You"] and who["Raj"]                           # the others keep theirs
    if not placed(ev := run_turn(genie, uid, "yes", first[0]["id"])):
        ev = run_turn(genie, uid, "yes", first[0]["id"])                                       # over the usual budget: asked twice
    assert len(placed(ev)[0]["kitchens"]) == 2


def test_the_llm_cannot_lose_the_rest_of_the_order(live_server, make_user):
    """It passes only the new dish to plan_order, which replaces the cart."""
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = _genie(call("plan_order", {"people": PEOPLE, "wants": WANTS}),
                   call("plan_order", {"people": [{"name": "Shyam"}], "wants": [{"dish": "hakka noodles", "for_person": "Shyam"}]}))
    first = run_turn(genie, uid, FIRST)
    after = last_preview(run_turn(genie, uid, "For shyam hakka noodles", first[0]["id"]))
    assert [p["name"] for p in after["people"]] == ["You", "Shyam", "Raj"] and all(p["dishes"] for p in after["people"])


def test_a_limit_the_user_never_gave_is_not_theirs(live_server, make_user):
    """The LLM passed the profile's ₹400 budget as "my" limit, and the user was told about "the limit you gave"."""
    uid = make_user(diet="nonveg", city="Bengaluru", budget=400)
    people = [{"name": "me", "max_price": 400}, {"name": "Shyam"}]
    ev = run_turn(_genie(call("plan_order", {"people": people, "wants": WANTS})), uid, "order for me and Shyam. butter chicken and aloo paratha for me")
    p = last_preview(ev)
    assert all(x["max_price"] is None for x in p["people"]) and not [c for c in p["constraints"] if c["kind"] == "person_budget"]
    with session_scope() as db:
        u = db.get(User, uid)
        said = planner.plan(db, u, [], [PlanPersonIn(name="me", max_price=400), PlanPersonIn(name="Shyam")], "for me and Shyam, 400 for me")
        assert said.people[0].max_price == 400


def test_who_gets_nothing_is_said(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = _genie(call("plan_order", {"people": PEOPLE, "wants": WANTS}), lambda m, t: call("remove_from_cart", {"dish_id": raj_dish()})(m, t), call("preview_order", {}, "c9"))
    first = run_turn(genie, uid, FIRST)

    def raj_dish():
        return next(i["dish_id"] for i in last_preview(first)["items"] if i["for_people"] == ["Raj"])
    ev = run_turn(genie, uid, "remove raj's dish", first[0]["id"])
    assert "Nothing for Raj yet." in reply(ev)


def test_what_stays_and_what_makes_way(make_user):
    want = lambda dish, who=None: PlanWantIn(dish=dish, for_person=who)                       # noqa: E731
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        cart.fill(db, u, planner.plan(db, u, [want("butter chicken", "me")], [PlanPersonIn(name="me"), PlanPersonIn(name="Raj")], "x").plan_id, 1)

        def add(wants, people=(), instead_of=()):
            group = planner.group(db, u)
            p = planner.plan(db, u, wants, list(people), "x", keep=cart.kept(db, u, wants, list(instead_of)), order=group)
            assert not p.not_found
            return {x.name: x.dishes for x in cart.fill(db, u, p.plan_id, 1).people}
        mine = add([want("hakka noodles", "Raj")])                                            # we had picked Raj's dish: it makes way
        assert len(mine["Raj"]) == 1 and "Noodles" in mine["Raj"][0]
        more = add([want("fried rice", "Raj")])                                               # he named the noodles: they stay
        assert len(more["Raj"]) == 2
        butter = next(i for i in cart.items_for(db, u) if "Butter" in i.dish.name).dish_id
        swapped = add([want("kadai paneer", "me")], instead_of=[butter])
        assert len(swapped["You"]) == 1 and "Paneer" in swapped["You"][0]
        joined = add([want("fried rice", "Anu")], people=[PlanPersonIn(name="Anu")])
        assert list(joined) == ["You", "Raj", "Anu"] and joined["Anu"]


def test_a_third_restaurant_is_never_added(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        cart.fill(db, u, planner.plan(db, u, [PlanWantIn(dish="masala dosa"), PlanWantIn(dish="butter chicken")], [], "x").plan_id, 1)
        wants = [PlanWantIn(dish="hakka noodles")]
        p = planner.plan(db, u, wants, [], "x", keep=cart.kept(db, u, wants, []))
        assert p.not_found == ["hakka noodles (would need a third restaurant)"] and len(p.options[0].items) == 2


def test_when_someone_joins_the_cart_was_the_users(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        cart.fill(db, u, planner.plan(db, u, [PlanWantIn(dish="butter chicken")], [], "x").plan_id, 1)
        wants = [PlanWantIn(dish="hakka noodles", for_person="Shyam")]
        p = planner.plan(db, u, wants, [PlanPersonIn(name="Shyam", diet="veg")], "x", keep=cart.kept(db, u, wants, []))
        people = {x.name: x.dishes for x in cart.fill(db, u, p.plan_id, 1).people}
        assert list(people) == ["You", "Shyam"] and "Butter Chicken" in people["You"][0]


def test_reading_which_dish_is_for_whom():
    people = ["You", "Shyam", "Raj"]
    for text, wants in {
        "For shyam hakka noodles": [("hakka noodles", 1, "Shyam")],
        "hakka noodles for shyam and 2 egg biryani for raj": [("hakka noodles", 1, "Shyam"), ("egg biryani", 2, "Raj")],
        "shyam ke liye hakka noodles aur mere liye gulab jamun": [("hakka noodles", 1, "Shyam"), ("gulab jamun", 1, "me")],
        "remove the noodles": [], "do you have hakka noodles": [], "is it spicy?": [], "looks good": [], "no noodles please": [],
    }.items():
        assert [(w["dish"], w["quantity"], w.get("for_person")) for w in named_wants(text, people)[0]] == wants, text
    dosa = [{"name": "Masala Dosa (Large)", "people": []}]
    new = {"wants": [{"dish": "hakka noodles"}]}
    assert whole_order(new, "and hakka noodles", dosa, [])["keep_cart"] is True
    assert whole_order(new, "actually hakka noodles instead", dosa, []) == new
    everything = {"wants": [{"dish": "masala dosa"}, {"dish": "hakka noodles"}]}
    assert whole_order(everything, "and hakka noodles", dosa, []) == everything


# ------------------------------------------------------------------ one rider, two kitchens
def two_kitchens(db, u):
    cart.fill(db, u, planner.plan(db, u, [PlanWantIn(dish="masala dosa"), PlanWantIn(dish="butter chicken")], [], "x").plan_id, 1)
    p = orders.preview(db, u)
    return p, orders.place(db, u, p.confirmation_id, [a.code for a in p.required_acknowledgements])


def test_the_eta_is_the_quicker_order_of_pickups(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        p, o = two_kitchens(db, u)
        dishes = [i.dish for i in cart.items_for(db, u)] or [db.get(Order, o.order_id)]
        assert o.eta_minutes == p.eta_minutes and len(o.kitchens) == 2 and dishes
        cart.fill(db, u, planner.plan(db, u, [PlanWantIn(dish="masala dosa"), PlanWantIn(dish="butter chicken")], [], "x").plan_id, 1)
        chosen = [i.dish for i in cart.items_for(db, u)]
        both = [max(d.prep_minutes + after[d.restaurant_id] for d in chosen) for after in planner.routes(u, [d.restaurant for d in chosen])]
        eta, stops = planner.trip(u, chosen)
        assert eta == min(both) and all(s["ready"] <= s["pickup"] < eta for s in stops) and stops[0]["pickup"] < stops[1]["pickup"]


def test_each_kitchen_has_its_own_timeline(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        _, o = two_kitchens(db, u)
        row = db.get(Order, o.order_id)
        assert [k.status for k in o.kitchens] == ["PLACED", "PLACED"] and {d for k in o.kitchens for d in k.dishes} == {i.name for i in o.items}
        seen = []
        for minute in range(0, o.eta_minutes + 2):
            v = orders.order_out(db, row, orders.as_utc(row.placed_at) + timedelta(minutes=(minute + 0.01) / 10))         # SIM_SPEED 10
            state = (v.status, *(k.status for k in v.kitchens))
            if not seen or seen[-1] != state:
                seen.append(state)
        first = [s[1] for s in seen]
        assert seen[0] == ("PLACED", "PLACED", "PLACED") and seen[-1] == ("DELIVERED",) * 3
        assert ("PREPARING", "PICKED_UP", "PREPARING") in seen or ("PREPARING", "PICKED_UP", "READY") in seen              # one is on the bike, the other still in the kitchen
        assert first == sorted(first, key=["PLACED", "ACCEPTED", "PREPARING", "READY", "PICKED_UP", "DELIVERED"].index)
        assert all((s[0] == "OUT_FOR_DELIVERY") == (s[1] == s[2] == "PICKED_UP") for s in seen)                             # on the way once both are picked up


def test_one_restaurant_has_no_kitchen_list(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=5000))
        cart.fill(db, u, planner.plan(db, u, [PlanWantIn(dish="butter chicken")], [], "x").plan_id, 1)
        p = orders.preview(db, u)
        o = orders.place(db, u, p.confirmation_id)
        assert not o.kitchens and o.eta_minutes == db.get(Order, o.order_id).prep_minutes + db.get(Order, o.order_id).travel_minutes


# ------------------------------------------------------------------ "Shall I order from both?" has more answers than yes
LEAK = """Ah, Tadka Cafe 73 doesn't have Hakka noodles. Let's check other restaurants or use `plan_order` to see if there's any restaurant with *both*.
Wait, let's check `plan_order` results again. So no single restaurant serves both items. Let's explain this to the user politely.\
No single restaurant serves both Butter Chicken and Hakka Noodles. Would you like just one of them?"""


def two_restaurants(make_user, *then, budget=5000):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=budget)
    genie = _genie(call("plan_order", {"wants": [{"dish": "butter chicken"}, {"dish": "hakka noodles"}]}), *then)
    ev = run_turn(genie, uid, "butter chicken and hakka noodles")
    assert "Shall I order from both?" in reply(ev)
    return uid, genie, ev[0]["id"], last_preview(ev)


@pytest.mark.parametrize("answer", ["yes, both", "from both", "yes order from both restaurants", "haan dono se", "both are fine"])
def test_both_is_a_yes_to_shall_i_order_from_both(live_server, make_user, answer):
    uid, genie, conv, _ = two_restaurants(make_user)
    assert len(placed(run_turn(genie, uid, answer, conv))[0]["kitchens"]) == 2


@pytest.mark.parametrize("answer", ["no", "no, only one restaurant please", "I don't want to pay extra", "ek hi restaurant se"])
def test_not_two_restaurants_gets_a_clear_choice(live_server, make_user, answer):
    """23 Dec, live: "no, only one restaurant please" got the backup model's own thoughts and no answer."""
    uid, genie, conv, before = two_restaurants(make_user)
    ev = run_turn(genie, uid, answer, conv)
    names = [r["name"] for r in before["restaurants"]]
    assert all(f"• **{n}**: " in reply(ev) for n in names) and len([e for e in ev if e["type"] == "message"][0]["quick_replies"]) == 3
    assert not placed(run_turn(genie, uid, "keep both", conv))                    # chosen, not confirmed: the order is shown again
    assert len(placed(run_turn(genie, uid, "yes", conv))[0]["kitchens"]) == 2


@pytest.mark.parametrize("which", [0, 1])
def test_only_one_of_the_two(live_server, make_user, which):
    uid, genie, conv, before = two_restaurants(make_user)
    run_turn(genie, uid, "no, just one restaurant", conv)
    name = before["restaurants"][which]["name"]
    ev = run_turn(genie, uid, f"Only {name}", conv)
    after = last_preview(ev)
    assert after["restaurant_name"] == name and after["extra_fee"] == 0 and len(after["items"]) == 1
    assert reply(ev).startswith(f"Only **{name}** then, so no extra fare.") and not placed(ev)
    assert placed(run_turn(genie, uid, "yes", conv))[0]["total"] == after["total"]


def test_in_a_group_nobody_goes_hungry_for_it(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    genie = _genie(call("plan_order", {"people": PEOPLE, "wants": WANTS}), say(ASKS))
    first = run_turn(genie, uid, FIRST)
    before = last_preview(run_turn(genie, uid, "For shyam hakka noodles", first[0]["id"]))
    name = next(i["restaurant_name"] for i in before["items"] if "Hakka" in i["name"])
    after = last_preview(run_turn(genie, uid, f"only {name} please", first[0]["id"]))
    assert after["restaurant_name"] == name and all(p["dishes"] for p in after["people"]) and len(after["people"]) == 3
    assert any("Hakka" in d for p in after["people"] if p["name"] == "Shyam" for d in p["dishes"])


def test_option_2_is_still_an_option(live_server, make_user):
    uid, genie, conv, before = two_restaurants(make_user)
    after = last_preview(run_turn(genie, uid, "option 2", conv))
    assert after["total"] != before["total"] and len(after["restaurants"]) == 2


# ------------------------------------------------------------------ thinking aloud
def test_the_models_thoughts_stay_out_of_the_chat(live_server, make_user):
    uid = make_user(diet="nonveg", city="Bengaluru")
    genie = _genie(say(LEAK), say("I should call get_menu for the user."), say("We have biryani and dosa today."))
    ev = run_turn(genie, uid, "anything good?")
    assert reply(ev) == "No single restaurant serves both Butter Chicken and Hakka Noodles. Would you like just one of them?"
    assert reply(run_turn(genie, uid, "what else?", ev[0]["id"])) == "We have biryani and dosa today."      # nothing but thoughts: asked once more


@pytest.mark.parametrize("text", ["Your order is on its way! It arrives in 12 min.\n• **Dosa Co 25** 1.5 km away\nEnjoy.", "Kya aapko veg chahiye? Batao!", "₹40 extra.", ""])
def test_ordinary_replies_are_left_alone(text):
    assert spoken(text) == text
