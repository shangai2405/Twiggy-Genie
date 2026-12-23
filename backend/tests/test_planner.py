"""Group orders and orders from two restaurants."""
import json

import pytest
from sqlalchemy import select

from app.db import session_scope
from app.models import Dish, Restaurant, User
from app.schemas import PlanPersonIn, PlanWantIn
from app.services import cart, catalog, ledger, orders, planner, users
from app.services.errors import DomainError
from app.services.rules import diet_allows

WORDS = "Order for 3: I'm veg, Rahul is allergic to peanuts, Priya is Jain, ₹250 each"


def _err(fn) -> DomainError:
    with pytest.raises(DomainError) as e:
        fn()
    return e.value


def want(dish="", who=None, n=1):
    return PlanWantIn(dish=dish, for_person=who, quantity=n)


def three():
    return [PlanPersonIn(name="me", diet="veg"), PlanPersonIn(name="Rahul", allergens=["peanut"]), PlanPersonIn(name="Priya", diet="jain")]


def dishes(db, option):
    return {line.for_person: db.get(Dish, line.dish_id) for line in option.items}


def test_one_restaurant_if_possible_two_if_needed(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=2000))
        one = planner.plan(db, u, [want("masala dosa"), want("idli")], [], "a masala dosa and idli")
        assert one.options and all(len(o.restaurants) == 1 and o.extra_fee == 0 for o in one.options)
        two = planner.plan(db, u, [want("masala dosa"), want("butter chicken", n=2)], [], "masala dosa and 2 butter chicken")
        best = two.options[0]
        assert len(best.restaurants) == 2 and best.extra_fee == 40 and "two" in two.note
        assert best.total == sum(i.price * i.quantity for i in best.items) + 40 == best.items_total + 40
        view = cart.fill(db, u, two.plan_id, 1)
        assert view.total == best.total and view.extra_fee == 40 and len(view.restaurants) == 2 and view.eta_minutes == best.eta_minutes
        p = orders.preview(db, u)
        assert p.total == best.total and " and " in p.restaurant_name and {i.restaurant_name for i in p.items} == {r.name for r in p.restaurants}
        o = orders.place(db, u, p.confirmation_id)
        assert o.total == best.total and o.extra_fee == 40 and len(o.restaurants) == 2 and cart.view(db, u).is_empty
        assert orders.track(db, u, o.order_id).extra_fee == 40
        homes = {x.dish_id: x.restaurant_id for x in users.usual_orders(db, u)}
        assert all(db.get(Dish, d).restaurant_id == r for d, r in homes.items()) and len(homes) == 2


def test_each_person_gets_something_that_suits_them(make_user):
    for city in ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"):
        with session_scope() as db:
            u = db.get(User, make_user(diet="veg", city=city, budget=2000))
            plan = planner.plan(db, u, [], three(), WORDS)
            assert plan.options, city
            for o in plan.options:
                got = dishes(db, o)
                assert set(got) == {"You", "Rahul", "Priya"} and all(i.price <= 250 for i in o.items)
                assert diet_allows("veg", got["You"].veg_type, got["You"].jain_friendly) and got["Priya"].jain_friendly
                assert "peanut" not in got["Rahul"].allergens
            assert [p.max_price for p in plan.people] == [250] * 3       # "₹250 each" comes from the words, not the agent


def test_the_list_of_people_is_checked_against_the_words(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="veg", city="Bengaluru"))
        # the agent forgot Rahul's allergy: it then applies to everyone, and the agent is told
        plan = planner.plan(db, u, [], [PlanPersonIn(name="me"), PlanPersonIn(name="Rahul")], "for me and Rahul, he is allergic to peanuts")
        assert all("no peanut" in p.limits for p in plan.people) and "didn't say who" in plan.note
        # "Rahul eats meat" has to come from the user, not from the agent
        meat = [PlanPersonIn(name="me"), PlanPersonIn(name="Rahul", diet="nonveg")]
        made_up = planner.plan(db, u, [want("butter chicken", "Rahul")], meat, "dinner for me and Rahul")
        assert not [o for o in made_up.options if any("Chicken" in i.name for i in o.items)] and "held to the account's veg diet" in made_up.note
        said = planner.plan(db, u, [want("butter chicken", "Rahul"), want("dal makhani", "me")], meat, "butter chicken for Rahul and dal makhani for me")
        assert "Chicken" in dishes(db, said.options[0])["Rahul"].name and "vegetarian" in said.people[0].limits
        # the user's own diet can't be loosened at all
        me = PlanPersonIn(name="me", diet="nonveg")
        assert "vegetarian" in planner.plan(db, u, [], [me, PlanPersonIn(name="Rahul")], "anything, even chicken").people[0].limits
        alone = planner.plan(db, u, [want("chicken", "me")], [me], "anything, even chicken")
        assert not alone.options and "chicken" in alone.not_found[0]


def test_me_alone_is_not_a_group(make_user):
    """What the real LLM sent for "Masala dosa and butter chicken in one order"."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Pune", budget=2000))
        wants, me = [want("Masala dosa", "me"), want("Butter chicken")], [PlanPersonIn(name="me")]
        p = planner.plan(db, u, wants, me, "Masala dosa and butter chicken in one order")
        assert not p.people and all(i.for_person is None for i in p.options[0].items) and p.options[0].extra_fee == 40
        assert not cart.fill(db, u, p.plan_id, 1).people
        me = [PlanPersonIn(name="me", allergens=["dairy"], max_price=500)]                        # limits the LLM heard still count
        assert all("dairy" not in db.get(Dish, i.dish_id).allergens for o in planner.plan(db, u, [want("dosa")], me, "x").options for i in o.items)
        assert all(o.total <= 500 for o in planner.plan(db, u, wants, [PlanPersonIn(name="me", max_price=500)], "at most 500 for me").options)
        assert planner.plan(db, u, [], [PlanPersonIn(name="me")], "something for me").options


def test_a_dish_called_exactly_that_comes_first(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Pune", budget=2000))
        for text in ("Masala dosa and butter chicken", "the cheapest masala dosa and butter chicken"):
            p = planner.plan(db, u, [want("Masala  Dosa"), want("butter chicken")], [], text)
            assert p.options and all(o.items[0].name.startswith("Masala Dosa") for o in p.options)
        assert planner.plan(db, u, [want("mysore masala dosa")], [], "x").options[0].items[0].name.startswith("Mysore")
        assert planner.plan(db, u, [want("paneer")], [], "x").options                                # nothing is called just that


def test_the_users_own_name_means_the_user(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="jain", city="Bengaluru", budget=2000))
        u.name = "Asha Rao"
        people = [PlanPersonIn(name="Asha", diet="nonveg"), PlanPersonIn(name="Ravi")]
        p = planner.plan(db, u, [want("", "asha")], people, "something for me and Ravi")
        assert [x.name for x in p.people] == ["You", "Ravi"] and "Jain" in p.people[0].limits          # and nobody can loosen the account's diet that way


def test_the_accounts_allergies_cover_the_whole_order(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", allergens=["peanut"], city="Bengaluru"))
        plan = planner.plan(db, u, [want("lemon rice", "Rahul")], [PlanPersonIn(name="Rahul")], "lemon rice for Rahul")
        assert not plan.options and "contains peanut" in plan.not_found[0]


def test_changing_a_group_cart(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="veg", city="Bengaluru", budget=3000))
        words = "masala dosa for me, chicken for Rahul who is allergic to peanuts, ₹700 each"
        people = [PlanPersonIn(name="me"), PlanPersonIn(name="Rahul", diet="nonveg", allergens=["peanut"])]
        ledger.record(db, u, words)
        plan = planner.plan(db, u, [want("masala dosa", "me"), want("chettinad chicken", "Rahul")], people, words)
        v = cart.fill(db, u, plan.plan_id, 1)
        assert len(v.restaurants) == 1 and {n for i in v.items for n in i.for_people} == {"You", "Rahul"} and not v.warnings
        rest = v.restaurant_id
        menu = {d.name.split(" (")[0]: d.id for d in db.query(Dish).filter(Dish.restaurant_id == rest)}
        assert _err(lambda: cart.add(db, u, menu["Lemon Rice"], for_person="Rahul")).code == "ALLERGEN_CONFLICT"
        assert _err(lambda: cart.add(db, u, menu["Chettinad Chicken"], for_person="me")).code == "DIET_CONFLICT"
        assert _err(lambda: cart.add(db, u, menu["Chettinad Chicken"])).code == "DIET_CONFLICT"            # shared: has to suit everyone
        assert _err(lambda: cart.add(db, u, menu["Idli Sambar"], for_person="Zoya")).code == "PERSON_NOT_FOUND"
        p = orders.preview(db, u)
        assert {x.name for x in p.people} == {"You", "Rahul"} and p.people[1].dishes
        cart.add(db, u, menu["Idli Sambar"], for_person="Rahul")
        assert _err(lambda: orders.place(db, u, p.confirmation_id)).code == "CART_CHANGED"
        chicken = next(i for i in cart.view(db, u).items if "Chicken" in i.name)
        cart.set_quantity(db, u, chicken.dish_id, 1)
        for _ in range(2):
            cart.add(db, u, chicken.dish_id, for_person="Rahul")
        bad = _err(lambda: orders.preview(db, u))
        assert bad.code == "CONSTRAINT_MISMATCH" and "Rahul's dishes come to" in bad.message
        over = orders.preview(db, u, override_constraints=True)
        assert "CONSTRAINT_OVERRIDE" in [a.code for a in over.required_acknowledgements]
        o = orders.place(db, u, over.confirmation_id, [a.code for a in over.required_acknowledgements])
        assert next(i for i in o.items if "Chicken" in i.name).for_people == ["Rahul"]
        # the next order is the user's own again
        assert _err(lambda: cart.add(db, u, chicken.dish_id)).code == "DIET_CONFLICT"
        assert planner.active(db, u) is None


def test_removing_dishes_keeps_track_of_whose_they_were(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=3000))
        plan = planner.plan(db, u, [want("masala dosa", "Asha"), want("masala dosa", "Ravi")], [PlanPersonIn(name="Asha"), PlanPersonIn(name="Ravi")], "dosa for Asha and Ravi")
        v = cart.fill(db, u, plan.plan_id, 1)
        assert v.items[0].quantity == 2 and v.items[0].for_people == ["Asha", "Ravi"]
        v = cart.set_quantity(db, u, v.items[0].dish_id, 1)
        assert v.items[0].for_people == ["Asha"]
        cart.clear(db, u)
        assert planner.active(db, u) is None


def test_a_second_restaurant_only_when_asked_for(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=2000))
        cart.add(db, u, "D0001")
        others = [d for d in db.query(Dish).join(Dish.restaurant).filter_by(city="Bengaluru", is_open=True) if d.restaurant_id != "R001"]
        second = others[0]
        third = next(d for d in others if d.restaurant_id != second.restaurant_id)
        e = _err(lambda: cart.add(db, u, second.id))
        assert e.code == "CART_HAS_OTHER_RESTAURANT" and "₹40 extra" in e.message
        v = cart.add(db, u, second.id, second_restaurant=True)
        assert v.total == 343 + second.price + 40 and len(v.restaurants) == 2
        assert _err(lambda: cart.add(db, u, third.id, second_restaurant=True)).code == "TOO_MANY_RESTAURANTS"
        assert cart.set_quantity(db, u, second.id, 0).total == 343               # back to one restaurant, no extra fare


def test_limits_include_the_extra_fare(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=2000))
        wants = [want("masala dosa"), want("butter chicken")]
        best = planner.plan(db, u, wants, [], "x").options[0]
        assert planner.plan(db, u, wants, [], "x", max_total=best.total).options
        tight = planner.plan(db, u, wants, [], "x", max_total=best.total - 1)
        assert not tight.options and "within the user's limits" in tight.note


def test_cheapest_is_the_cheapest_and_a_tight_budget_still_finds_it(make_user):
    """Compared with every pair of kitchens in the city, not just each kitchen's best-rated dish."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=2000))
        eater = {"name": "You", "you": True, "diet": "nonveg", "allergens": [], "avoid_names": [], "max_price": None}
        kitchens = [r for r in db.scalars(select(Restaurant).where(Restaurant.city == u.city)) if catalog.can_take_orders(r)[0]]

        def lowest(dish):
            return min(d.price for r in kitchens for d in r.dishes if d.name.lower().startswith(dish) and not planner.conflicts(u, [eater], d))
        true = lowest("masala dosa") + lowest("butter chicken") + 40
        wants = [want("masala dosa"), want("butter chicken")]
        assert planner.plan(db, u, wants, [], "cheapest please").options[0].total == true
        assert [o.total for o in planner.plan(db, u, wants, [], "x", max_total=true).options] == [true]


def test_the_first_option_arrives_within_the_hour_unless_asked_otherwise(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="jain", city="Mumbai", budget=2000))

        def options(text):
            return [(o.label, o.eta_minutes) for o in planner.plan(db, u, [want("idli"), want("sprouts chaat")], [], text).options]
        labels = options("in one order")
        assert labels[0][0] == "Cheapest within the hour" and labels[0][1] <= 60 and dict(labels)["Cheapest"] > 60     # the slow one is still on offer
        assert options("the cheapest you can find")[0][0] == "Cheapest" and options("jaldi chahiye")[0][0] == "Quickest"


def test_what_people_can_pay_together_includes_the_extra_fare(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Bengaluru", budget=2000))
        wants = [want("masala dosa", "Asha"), want("butter chicken", "Ravi")]
        best = planner.plan(db, u, wants, [PlanPersonIn(name="Asha"), PlanPersonIn(name="Ravi")], "x").options[0]
        assert best.extra_fee == 40
        def people(spare):
            return [PlanPersonIn(name=i.for_person, max_price=i.price + spare) for i in best.items]
        def words(spare):
            return ", ".join(f"{p.max_price} for {p.name}" for p in people(spare))
        assert not planner.plan(db, u, wants, people(0), words(0)).options           # each dish fits, but nobody can pay the ₹40
        assert best.total in [o.total for o in planner.plan(db, u, wants, people(20), words(20)).options]


def test_three_kitchens_become_two_and_the_rest_is_named(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", city="Delhi", budget=2000))
        plan = planner.plan(db, u, [want("noodles"), want("butter chicken"), want("gulab jamun", n=2)], [], "noodles, butter chicken, 2 gulab jamun")
        assert len(plan.options[0].items) == 2 and "(would need a third restaurant)" in plan.not_found[0]


def test_what_cannot_be_had_is_named(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="veg", city="Delhi"))
        plan = planner.plan(db, u, [want("dal makhani"), want("naan"), want("butter chicken")], [], "dal makhani, naan and butter chicken")
        assert plan.options and any(x.startswith("naan (not on any menu here") for x in plan.not_found)
        assert any("butter chicken" in x and "veg diet" in x for x in plan.not_found)


# ------------------------------------------------------------------ Genie
def _genie(*steps):
    from app.genie.agent import Genie
    from tests.test_genie import FakeLLM
    return Genie(llm=FakeLLM(steps))


def test_genie_plans_a_group_and_switches_option(live_server, make_user):
    from tests.test_genie import call, reply, run_turn
    uid = make_user(diet="veg", city="Bengaluru", budget=2000)
    args = {"wants": [], "people": [{"name": "me", "diet": "veg"}, {"name": "Rahul"}, {"name": "Priya", "diet": "jain"}]}   # forgets the peanuts
    genie = _genie(call("plan_order", args))
    ev = run_turn(genie, uid, WORDS)
    assert [e["name"] for e in ev if e["type"] == "tool_call"] == ["declare_intent", "plan_order", "use_plan", "preview_order"]
    assert "use_plan" not in genie.llm.seen_tools[0] and genie.llm.steps == []                 # one LLM call for the whole plan
    plan = next(e["plan"] for e in ev if e["type"] == "plan")
    assert all("no peanut" in p["limits"] for p in plan["people"]) and "Rahul" in reply(ev)
    if len(plan["options"]) > 1:
        ev = run_turn(genie, uid, "Option 2", ev[0]["id"])                                     # by code, no LLM
        assert next(e["preview"] for e in ev if e["type"] == "preview")["total"] == plan["options"][1]["total"]
    ev = run_turn(genie, uid, "yes", ev[0]["id"])
    order = next(e["order"] for e in ev if e["type"] == "order")
    assert order["status"] == "PLACED" and {p["name"] for p in order["people"]} == {"You", "Rahul", "Priya"}


def test_genie_plans_for_the_group_even_if_the_llm_starts_adding_dishes(live_server, make_user):
    from tests.test_genie import call, run_turn
    uid = make_user(diet="nonveg", city="Mumbai", budget=2000)
    with session_scope() as db:
        any_dish = next(d for d in db.scalars(select(Dish).join(Restaurant).where(Restaurant.city == "Mumbai")) if catalog.can_take_orders(d.restaurant)[0]).id
    people = [{"name": "me"}, {"name": "Friend 1", "diet": "jain"}, {"name": "Friend 2"}, {"name": "Friend 3"}]
    ev = run_turn(_genie(call("add_to_cart", {"dish_id": any_dish}), call("plan_order", {"people": people})), uid, "we're 4, one of us is Jain, ₹200 each")
    tried = [(e["name"], e["ok"]) for e in ev if e["type"] == "tool_result"]
    assert tried[1:] == [("add_to_cart", False), ("plan_order", True), ("use_plan", True), ("preview_order", True)]
    p = next(e["preview"] for e in ev if e["type"] == "preview")
    assert p["total"] <= 800 and [x["max_price"] for x in p["people"]] == [200] * 4 and "Jain" in p["people"][1]["limits"]


def test_genie_combines_two_restaurants_and_says_what_it_costs(live_server, make_user):
    from tests.test_genie import call, reply, run_turn
    uid = make_user(diet="nonveg", city="Bengaluru", budget=2000)
    genie = _genie(call("plan_order", {"wants": [{"dish": "masala dosa"}, {"dish": "butter chicken"}, {"dish": "naan"}]}))
    said = reply(run_turn(genie, uid, "masala dosa, butter chicken and naan"))
    assert "in one delivery for ₹40 extra" in said and "naan (not on any menu here" in said and "Extra fare for the second restaurant — ₹40" in said


def test_an_impossible_plan_goes_back_to_the_llm(live_server, make_user):
    from tests.test_genie import call, reply, run_turn, say
    uid = make_user(diet="veg", city="Bengaluru")
    genie = _genie(call("plan_order", {"wants": [{"dish": "pizza"}]}), lambda m, t: say("No pizza here, sorry.")(m, t) if "not on any menu" in json.dumps(m[-1]) else 1 / 0)
    assert reply(run_turn(genie, uid, "a pizza and a burger")) == "No pizza here, sorry."
