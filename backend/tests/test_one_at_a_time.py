"""24 Dec, QA: two previews of one cart, confirmed in the same moment, became two orders in 15 of 15 tries. Every confirmation was only guarded
against itself. Now a user's changes happen one after another, and a confirmation is tied to the cart, the address and the order it was shown for."""
import threading

import pytest

from app.db import session_scope
from app.models import Dish, Order, User
from app.schemas import PlanPersonIn, PlanWantIn, ProfileUpdate
from app.services import cart, ledger, orders, planner, users
from app.services.errors import DomainError


def together(*calls) -> list:
    """Run the calls at the same moment, each in a transaction of its own. Returns what each one gave, or the code it was refused with."""
    out, barrier = [None] * len(calls), threading.Barrier(len(calls))

    def run(i, call):
        barrier.wait()
        try:
            with session_scope() as db:
                out[i] = call(db)
        except DomainError as e:
            out[i] = e.code
    threads = [threading.Thread(target=run, args=x) for x in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def code(fn) -> str:
    with pytest.raises(DomainError) as e:
        fn()
    return e.value.code


def count(uid: int) -> int:
    with session_scope() as db:
        return db.query(Order).filter_by(user_id=uid).count()


@pytest.mark.parametrize("previews", [2, 4])
def test_one_cart_is_ordered_once(make_user, previews):
    for _ in range(4):
        uid = make_user(diet="nonveg", budget=5000)
        with session_scope() as db:
            u = db.get(User, uid)
            cart.add(db, u, "D0001")
            ids = [orders.preview(db, u).confirmation_id for _ in range(previews)]
        got = together(*[lambda db, i=i: orders.place(db, db.get(User, uid), i).order_id for i in ids])
        assert count(uid) == 1 and sum(str(x).startswith("TWG-") for x in got) == 1, got


def test_adding_at_the_same_time_loses_nothing(make_user):
    """8 + 8 dishes added in parallel came to 9, and some of the calls failed. Agents do send tool calls in parallel."""
    uid = make_user(diet="nonveg", budget=5000)
    together(*[lambda db: cart.add(db, db.get(User, uid), "D0001").total] * 8)
    together(*[lambda db: cart.add(db, db.get(User, uid), "D0001").total] * 8)
    with session_scope() as db:
        assert cart.view(db, db.get(User, uid)).item_count == 16


def test_two_restaurants_never_slip_into_one_cart(make_user):
    with session_scope() as db:
        other = db.query(Dish).filter(Dish.restaurant_id == "R007").first().id
    for _ in range(4):
        uid = make_user(diet="nonveg", budget=5000)
        got = together(*[lambda db, d=d: cart.add(db, db.get(User, uid), d).restaurant_id for d in ("D0001", other)])
        assert "CART_HAS_OTHER_RESTAURANT" in got, got


def test_limits_said_at_the_same_time_are_all_kept(make_user):
    for _ in range(4):
        uid = make_user(diet="nonveg", budget=5000)
        together(*[lambda db, t=t: ledger.record(db, db.get(User, uid), t, continues=True).id for t in ("under 300", "no peanuts", "within 40 minutes")])
        with session_scope() as db:
            assert {c.kind for c in ledger.constraints_of(ledger.active(db, db.get(User, uid)))} == {"max_total", "avoid_allergen", "max_eta"}


def test_an_order_uses_up_the_older_previews(make_user):
    """An id left over from before an order still worked for the same cart later on."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        cart.add(db, u, "D0001")
        old, new = orders.preview(db, u), orders.preview(db, u)
        orders.place(db, u, new.confirmation_id)
        cart.add(db, u, "D0001")                                               # the same cart again, and nobody has said yes to it
        assert code(lambda: orders.place(db, u, old.confirmation_id)) == "CONFIRMATION_EXPIRED"


@pytest.mark.parametrize("move", [{"address_line": "4 Church Street"}, {"lat": 12.99, "lng": 77.6}])
def test_a_new_address_needs_a_new_yes(make_user, move):
    """The order went to the old address, with the delivery time of the new one."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        cart.add(db, u, "D0001")
        old = orders.preview(db, u)
        users.update_profile(db, u, ProfileUpdate(**move))
        assert code(lambda: orders.place(db, u, old.confirmation_id)) == "ADDRESS_CHANGED"
        new = orders.preview(db, u)
        assert new.deliver_to != old.deliver_to and orders.place(db, u, new.confirmation_id).deliver_to == new.deliver_to


def test_a_budget_lowered_after_the_preview_counts(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        cart.add(db, u, "D0001")                                               # ₹343
        p = orders.preview(db, u)
        users.update_profile(db, u, ProfileUpdate(default_budget=200))
        assert code(lambda: orders.place(db, u, p.confirmation_id)) == "NEEDS_USER_RECONFIRMATION"
        assert orders.place(db, u, p.confirmation_id, ["OVER_BUDGET"]).total == 343


def test_instead_replaces_the_cart(make_user):
    """replace_cart only emptied the cart if the new dish came from another restaurant, so "a brownie instead" gave both."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        cart.add(db, u, "D0001", 3)
        assert [(i.dish_id, i.quantity) for i in cart.add(db, u, "D0003", replace_cart=True).items] == [("D0003", 1)]


def test_instead_for_one_person_leaves_the_others_alone(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        wants = [PlanWantIn(dish="masala dosa", for_person=n) for n in ("me", "Raj")]
        cart.fill(db, u, planner.plan(db, u, wants, [PlanPersonIn(name="me"), PlanPersonIn(name="Raj")], "x").plan_id, 1)
        rest = cart.items_for(db, u)[0].dish.restaurant
        other = next(d for d in rest.dishes if "Dosa" not in d.name)
        who = {p.name: p.dishes for p in cart.add(db, u, other.id, replace_cart=True, for_person="Raj").people}
        assert who["Raj"] == [other.name] and "Dosa" in who["You"][0]


def test_cancelling_needs_to_know_which_order(make_user):
    """An empty id cancelled the newest order."""
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg", budget=5000))
        cart.add(db, u, "D0001")
        o = orders.place(db, u, orders.preview(db, u).confirmation_id)
        for blank in ("", "  "):
            assert code(lambda blank=blank: orders.cancel(db, u, blank)) == "ORDER_ID_REQUIRED"
        assert orders.track(db, u, o.order_id).status == "PLACED"


def test_a_guest_who_eats_meat_is_confirmed_too(make_user):
    """An agent that made up a guest got butter chicken ordered on a vegetarian's account with an ordinary yes."""
    for diet in ("veg", "nonveg"):
        with session_scope() as db:
            u = db.get(User, make_user(diet=diet, budget=5000))
            plan = planner.plan(db, u, [PlanWantIn(dish="butter chicken", for_person="Raj")], [PlanPersonIn(name="Raj", diet="nonveg")], "butter chicken for Raj")
            cart.fill(db, u, plan.plan_id, 1)
            p = orders.preview(db, u)
            if diet == "nonveg":                                               # an account that eats everything has nothing to confirm
                assert not p.required_acknowledgements
                continue
            ack = p.required_acknowledgements[0]
            assert ack.code == "DIET_EXCEPTION" and "Butter Chicken" in ack.dishes[0] and "for Raj" in ack.message
            assert code(lambda: orders.place(db, u, p.confirmation_id)) == "NEEDS_USER_RECONFIRMATION"
            assert orders.place(db, u, p.confirmation_id, ["DIET_EXCEPTION"]).total == p.total
