from datetime import timedelta

import pytest

from app.db import session_scope
from app.models import Dish, Order, OrderConfirmation, Restaurant, User
from app.services import cart, catalog, orders
from app.services.errors import DomainError


def _code(fn):
    with pytest.raises(DomainError) as e:
        fn()
    return e.value.code


def _first(db, **flt):
    q = db.query(Dish).join(Restaurant)
    for k, v in flt.items():
        q = q.filter(getattr(Restaurant if k in ("city", "is_open", "cuisine") else Dish, k) == v)
    return q.order_by(Dish.id).first()


def test_search_hides_unsafe_and_explains(make_user):
    uid = make_user(diet="veg", allergens=["soy"], city="Pune")
    with session_scope() as db:
        u = db.get(User, uid)
        res = catalog.search(db, u, cuisine="Chinese")
        assert res.restaurants == []
        assert res.excluded_dish_counts.get("allergen:soy", 0) > 0
        assert "Do not relax" in res.note
        anything = catalog.search(db, u, limit=20)
        for r in anything.restaurants:
            for d in r.matching_dishes:
                assert d.safe_for_you and "soy" not in d.allergens and d.veg_type == "veg"


def test_mood_words_relax_query_but_keep_safety(make_user):
    uid = make_user(diet="jain", allergens=["peanut"], city="Bengaluru")
    with session_scope() as db:
        u = db.get(User, uid)
        res = catalog.search(db, u, query="light healthy salad soup", max_price=200)
        assert res.restaurants, "a query with no name matches should fall back to safe options"
        assert res.applied_filters.get("query_relaxed") is True
        for r in res.restaurants:
            for d in r.matching_dishes:
                assert d.safe_for_you and "peanut" not in d.allergens and d.price <= 200
        exact = catalog.search(db, u, query="idli")
        assert exact.applied_filters.get("query_relaxed") is None


def test_an_empty_search_names_the_closest_dish(make_user):
    """Live, 24 Dec: "a dessert under 150" in Hyderabad, where nothing veg and nut-free is that cheap. "Try a broader query" had the model
    search 16 times, and the user never heard what the cheapest one costs."""
    uid = make_user(diet="veg", allergens=["tree_nut"], city="Hyderabad")
    with session_scope() as db:
        u = db.get(User, uid)
        fits = [d for d in db.query(Dish).join(Restaurant).filter(Restaurant.city == "Hyderabad", Restaurant.is_open.is_(True), Dish.veg_type == "veg")
                if "tree_nut" not in d.allergens]
        cheapest = min(d.price for d in fits)
        assert cheapest > 150
        for query in (None, "dessert", "kulfi"):          # nothing there has these names, so both end up looking at everything
            res = catalog.search(db, u, query=query, max_price=150)
            assert res.restaurants == [] and res.excluded_dish_counts["over_max_price"] == len(fits), query
            assert f"₹{cheapest}," in res.note and "searching again won't help" in res.note and "broader" not in res.note, res.note
        named = next(d for d in fits if d.price == cheapest and d.name in res.note)
        assert named.restaurant.name in res.note
        assert "closest" not in catalog.search(db, u, query="biryani", max_price=100).note     # every biryani there has nuts or meat, and a chaat from Biryani Hub isn't one
        u.allergens = []
        assert "Biryani" in catalog.search(db, u, query="biryani", max_price=100).note.split("closest")[1].split(",")[0]
        assert "closest" not in catalog.search(db, u, min_spice=9).note                       # not spicy enough: no price or minutes to talk about
        quick = catalog.search(db, u, max_eta_minutes=5).note                                 # and the same for time
        assert f"{min(d.eta_minutes for r in catalog.search(db, u, limit=20, sort='eta').restaurants for d in r.matching_dishes)} min" in quick


def test_search_filters_and_eta(make_user):
    uid = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")
    with session_scope() as db:
        u = db.get(User, uid)
        res = catalog.search(db, u, min_spice=4, max_price=300, max_eta_minutes=30, sort="eta")
        assert res.restaurants, "intent 1 should be satisfiable"
        for r in res.restaurants:
            assert r.is_open
            for d in r.matching_dishes:
                assert d.spice_level >= 4 and d.price <= 300 and d.eta_minutes <= 30 and "peanut" not in d.allergens


def test_add_to_cart_guardrails(make_user):
    uid = make_user(diet="veg", allergens=["peanut"], city="Bengaluru")
    with session_scope() as db:
        u = db.get(User, uid)
        peanut = db.query(Dish).join(Restaurant).filter(Restaurant.city == "Bengaluru", Restaurant.is_open.is_(True)).all()
        peanut_dish = next(d for d in peanut if "peanut" in d.allergens)
        nonveg = next(d for d in peanut if d.veg_type == "nonveg" and not d.allergens)
        assert _code(lambda: cart.add(db, u, peanut_dish.id)) == "ALLERGEN_CONFLICT"
        assert _code(lambda: cart.add(db, u, nonveg.id)) == "DIET_CONFLICT"
        closed = db.query(Dish).filter(Dish.restaurant_id == "R013").first()
        assert _code(lambda: cart.add(db, u, closed.id)) == "RESTAURANT_CLOSED"
        mumbai = db.query(Dish).join(Restaurant).filter(Restaurant.city == "Mumbai", Restaurant.is_open.is_(True)).first()
        assert _code(lambda: cart.add(db, u, mumbai.id)) == "OUT_OF_DELIVERY_AREA"
        assert _code(lambda: cart.add(db, u, "D9999")) == "DISH_NOT_FOUND"
        assert cart.view(db, u).is_empty


def test_jain_and_eggetarian(make_user):
    jain = make_user(diet="jain", city="Mumbai")
    egg = make_user(diet="eggetarian", city="Mumbai", allergens=[])
    with session_scope() as db:
        dishes = db.query(Dish).join(Restaurant).filter(Restaurant.city == "Mumbai", Restaurant.is_open.is_(True)).all()
        veg_not_jain = next(d for d in dishes if d.veg_type == "veg" and not d.jain_friendly)
        egg_dish = next(d for d in dishes if d.veg_type == "egg")
        assert _code(lambda: cart.add(db, db.get(User, jain), veg_not_jain.id)) == "DIET_CONFLICT"
        assert not cart.add(db, db.get(User, egg), egg_dish.id).is_empty


def test_one_restaurant_per_cart(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru")
    with session_scope() as db:
        u = db.get(User, uid)
        cart.add(db, u, "D0001")
        other = db.query(Dish).filter(Dish.restaurant_id == "R007").first()  # another open Bengaluru restaurant
        assert _code(lambda: cart.add(db, u, other.id)) == "CART_HAS_OTHER_RESTAURANT"
        v = cart.add(db, u, other.id, replace_cart=True)
        assert v.restaurant_id == "R007" and v.item_count == 1


def test_confirmation_flow(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    other_uid = make_user(diet="nonveg", city="Bengaluru")
    with session_scope() as db:
        u = db.get(User, uid)
        assert _code(lambda: orders.preview(db, u)) == "CART_EMPTY"
        cart.add(db, u, "D0001")  # ₹343
        assert _code(lambda: orders.preview(db, u, max_total=300)) == "BUDGET_EXCEEDED"
        assert _code(lambda: orders.preview(db, u, max_eta_minutes=5)) == "ETA_EXCEEDED"
        assert _code(lambda: orders.place(db, u, "cnf_made_up")) == "CONFIRMATION_NOT_FOUND"
        p = orders.preview(db, u)
        assert p.total == 343 and p.required_acknowledgements == []
        # someone else's id is indistinguishable from a made-up one
        assert _code(lambda: orders.place(db, db.get(User, other_uid), p.confirmation_id)) == "CONFIRMATION_NOT_FOUND"
        # cart change invalidates
        cart.set_quantity(db, u, "D0001", 2)
        assert _code(lambda: orders.place(db, u, p.confirmation_id)) == "CART_CHANGED"
        cart.set_quantity(db, u, "D0001", 1)
        # expiry
        p2 = orders.preview(db, u)
        db.get(OrderConfirmation, p2.confirmation_id).expires_at = orders.utcnow() - timedelta(seconds=1)
        db.flush()
        assert _code(lambda: orders.place(db, u, p2.confirmation_id)) == "CONFIRMATION_EXPIRED"
        # happy path, then single use
        p3 = orders.preview(db, u)
        o = orders.place(db, u, p3.confirmation_id)
        assert o.status == "PLACED" and o.total == 343 and cart.view(db, u).is_empty
        assert _code(lambda: orders.place(db, u, p3.confirmation_id)) == "CONFIRMATION_ALREADY_USED"


def test_search_says_when_nothing_has_that_name(make_user):
    """Genie kept searching for biryani in Delhi: 13 partial matches (Butter Chicken...) came back without a word about it."""
    def note(query, city, **profile):
        with session_scope() as db:
            return catalog.search(db, db.get(User, make_user(city=city, **profile)), query=query).note
    assert "nothing here has that name" in note("chicken biryani", "Delhi", diet="nonveg")
    assert "can't be offered to this user" in note("egg fried rice", "Chennai", diet="nonveg", allergens=["egg"])
    for query, city in (("masala dosa", "Bengaluru"), ("dosas", "Bengaluru"), ("chinese", "Delhi"), ("something spicy for dinner", "Pune")):
        assert "only part" not in note(query, city, diet="nonveg"), query


def test_a_placed_order_still_says_what_is_in_it(make_user):
    """Order lines used to come back with allergens=[] and no veg type, which reads as "nothing to worry about"."""
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    with session_scope() as db:
        u = db.get(User, uid)
        before = cart.add(db, u, "D0010").items[0]   # Lemon Rice, contains peanut
        placed = orders.place(db, u, orders.preview(db, u).confirmation_id)
        for order in (placed, orders.track(db, u, placed.order_id), orders.list_orders(db, u).orders[0]):
            assert order.items[0] == before and "peanut" in order.items[0].allergens


def test_high_value_needs_acknowledgement(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=500)
    with session_scope() as db:
        u = db.get(User, uid)
        cart.add(db, u, "D0001", quantity=7)  # ₹2,401
        p = orders.preview(db, u)
        assert {a.code for a in p.required_acknowledgements} == {"HIGH_VALUE", "OVER_BUDGET"}
        assert _code(lambda: orders.place(db, u, p.confirmation_id)) == "NEEDS_USER_RECONFIRMATION"
        assert _code(lambda: orders.place(db, u, p.confirmation_id, ["HIGH_VALUE"])) == "NEEDS_USER_RECONFIRMATION"
        o = orders.place(db, u, p.confirmation_id, ["HIGH_VALUE", "OVER_BUDGET"])  # not consumed by the failed tries
        assert o.total == 2401


def test_closed_after_preview_blocks_place(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    with session_scope() as db:
        u = db.get(User, uid)
        cart.add(db, u, "D0001")  # R001, Bengaluru
        p = orders.preview(db, u)
        db.get(Restaurant, "R001").is_open = False
        db.flush()
        try:
            assert _code(lambda: orders.place(db, u, p.confirmation_id)) == "RESTAURANT_CLOSED"
        finally:
            db.get(Restaurant, "R001").is_open = True


def test_simulator_and_cancel(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    with session_scope() as db:
        u = db.get(User, uid)
        cart.add(db, u, "D0001")
        o = orders.place(db, u, orders.preview(db, u).confirmation_id)
        order = db.get(Order, o.order_id)
        t0 = orders.as_utc(order.placed_at)
        speed = 10  # SIM_SPEED in conftest: 1 real minute = 10 simulated minutes
        at = lambda sim_min: t0 + timedelta(minutes=sim_min / speed)  # noqa: E731
        assert orders.status_at(order, at(0.5)) == "PLACED"
        assert orders.status_at(order, at(1.5)) == "ACCEPTED"
        assert orders.status_at(order, at(order.prep_minutes - 1)) == "PREPARING"
        assert orders.status_at(order, at(order.prep_minutes + 1)) == "OUT_FOR_DELIVERY"
        assert orders.status_at(order, at(order.eta_minutes + 1)) == "DELIVERED"
        assert order.eta_minutes == order.prep_minutes + order.travel_minutes
        c = orders.cancel(db, u, o.order_id, "changed my mind")
        assert c.status == "CANCELLED" and not c.can_cancel
        assert _code(lambda: orders.cancel(db, u, o.order_id)) == "ALREADY_CANCELLED"


def test_cannot_cancel_once_preparing(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    with session_scope() as db:
        u = db.get(User, uid)
        cart.add(db, u, "D0001")
        o = orders.place(db, u, orders.preview(db, u).confirmation_id)
        db.get(Order, o.order_id).placed_at = orders.utcnow() - timedelta(minutes=1)  # 10 sim minutes ago
        db.flush()
        assert _code(lambda: orders.cancel(db, u, o.order_id)) == "CANNOT_CANCEL"


def test_concurrent_place_creates_exactly_one_order(make_user):
    """Two simultaneous place_order calls with one confirmation id: the atomic
    UPDATE ... WHERE used_at IS NULL lets exactly one through."""
    import threading

    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    with session_scope() as db:
        u = db.get(User, uid)
        cart.add(db, u, "D0001")
        cid = orders.preview(db, u).confirmation_id
    outcomes, barrier = [], threading.Barrier(2)

    def attempt():
        barrier.wait()
        try:
            with session_scope() as db:
                orders.place(db, db.get(User, uid), cid)
            outcomes.append("ok")
        except DomainError as e:
            outcomes.append(e.code)
        except Exception as e:  # SQLite may refuse the loser at the lock instead
            outcomes.append(type(e).__name__)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("ok") == 1, outcomes
    with session_scope() as db:
        assert db.query(Order).filter(Order.user_id == uid).count() == 1