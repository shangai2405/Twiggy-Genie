"""Placing an order while another one is on its way hid the first: the app and "where is my order?" only knew the newest."""
import json
from datetime import timedelta

import httpx

from app.config import get_settings
from app.db import session_scope
from app.models import Order, User
from app.services import cart, catalog, orders
from tests.test_genie import _fresh_model_health, add_first, call, reply, run_turn, say  # noqa: F401  (fixture)
from tests.test_planner import _genie


def place(user_id: int, nth: int) -> str:
    """An order from the nth restaurant that has something for this user."""
    with session_scope() as db:
        user = db.get(User, user_id)
        rests = [r for r in catalog.search(db, user, limit=20).restaurants if r.matching_dishes]
        cart.add(db, user, rests[nth].matching_dishes[0].id, 1)
        conf = orders.preview(db, user)
        return orders.place(db, user, conf.confirmation_id, [a.code for a in conf.required_acknowledgements]).order_id


def minutes_pass(order_id: str, minutes: float) -> None:
    with session_scope() as db:
        order = db.get(Order, order_id)
        order.placed_at = order.placed_at - timedelta(minutes=minutes / get_settings().sim_speed)


def test_tracking_tells_about_every_order_on_its_way(make_user):
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    first, second = place(uid, 0), place(uid, 1)
    minutes_pass(first, 5)
    with session_scope() as db:
        user = db.get(User, uid)
        newest = orders.track(db, user)
        assert newest.order_id == second and [o.order_id for o in newest.also_running] == [first]
        assert newest.also_running[0].status == "PREPARING" and not newest.also_running[0].can_cancel
        assert [o.order_id for o in orders.track(db, user, first).also_running] == [second]
    minutes_pass(second, 500)                                # the newer one arrives first
    with session_scope() as db:
        user = db.get(User, uid)
        assert orders.track(db, user).order_id == first and not orders.track(db, user).also_running       # not "delivered"
        assert orders.track(db, user, second).status == "DELIVERED"


def test_one_connection_follows_all_orders(live_server):
    """Both orders arrive over /api/orders/events, each gets its last update, and then the connection ends."""
    token = httpx.post(f"{live_server}/api/eval/token", json={"diet": "nonveg", "city": "Bengaluru", "budget": 5000}).json()["token"]
    auth = {"Authorization": f"Bearer {token}"}
    assert httpx.get(f"{live_server}/api/orders/events", headers=auth, timeout=10).text == ""                 # nothing on its way: nothing to wait for
    with session_scope() as db:
        uid = db.query(User).order_by(User.id.desc()).first().id
    ids = [place(uid, 0), place(uid, 1)]
    minutes_pass(ids[0], 500)                                                                       # already here
    minutes_pass(ids[1], 5)
    seen, done = [], False
    with httpx.stream("GET", f"{live_server}/api/orders/events", headers=auth, timeout=20) as r:
        for line in r.iter_lines():
            if line.startswith("data:"):
                o = json.loads(line[5:])
                seen.append((o["order_id"], o["status"]))
                if not done:
                    ids.append(place(uid, 2))                                                       # one more while it is open
                    done = True
                elif seen[-1][0] == ids[2] and seen[-1][1] != "DELIVERED":
                    for i in ids[1:]:
                        minutes_pass(i, 500)
    assert ids[0] not in {i for i, _ in seen}                                                       # it had arrived before
    assert [s for i, s in seen if i == ids[1]][0] == "PREPARING" and {i for i, s in seen if s == "DELIVERED"} == set(ids[1:])


def test_genie_mentions_what_else_is_coming(live_server, make_user):
    uid = make_user(diet="veg", city="Pune", budget=5000)
    first = place(uid, 3)
    with session_scope() as db:
        name = orders.track(db, db.get(User, uid), first).restaurant_name
    genie = _genie(call("search_restaurants", {"query": ""}), add_first(), call("preview_order", {}))
    ev = run_turn(genie, uid, "get me something nice for dinner")
    text = reply(run_turn(genie, uid, "yes", ev[0]["id"]))
    assert "Order placed!" in text and f"Still on the way too: **{name}** (~" in text


def test_where_is_my_order_covers_all_of_them(live_server, make_user):
    """A small backup model may read out only the first one."""
    uid = make_user(diet="nonveg", city="Bengaluru", budget=5000)
    place(uid, 0), place(uid, 1)
    with session_scope() as db:
        newest = orders.track(db, db.get(User, uid))
    a, b = newest.restaurant_name, newest.also_running[0].restaurant_name
    ask = "where is my order?"
    text = reply(run_turn(_genie(call("track_order", {}), say(f"Your order from {a} arrives in 40 min.")), uid, ask))
    assert a in text and f"Still on the way too: **{b}**" in text
    text = reply(run_turn(_genie(call("track_order", {}), say(f"{a} arrives in 40 min and {b} in 35.")), uid, ask))
    assert text.count(b) == 1                                                    # said already
    text = reply(run_turn(_genie(call("track_order", {"order_id": newest.order_id}), say(f"{a} arrives in 40 min.")), uid, f"and {a}?"))
    assert b not in text                                                         # asked about that one
