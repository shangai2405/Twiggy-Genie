"""24 Dec, QA: what a stranger, a script or a bad day could do to the server. Each of these gave a 500, or worked when it shouldn't."""
import asyncio
import math
import os
import re
import subprocess
import sys
import threading
import time

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app import limits, security
from app.config import get_settings
from app.db import session_scope
from app.models import Dish, Restaurant, User
from app.schemas import ProfileUpdate
from app.seed import DATA_DIR, seed  # noqa: F401
from app.services import cart, catalog, geo, orders, rules, users
from app.services.errors import DomainError
from tests.test_api_mcp import _eval_token, _mcp, run


@pytest.fixture(autouse=True)
def _no_counts():
    limits._seen.clear()
    yield
    limits._seen.clear()


def new(base, n=[0], **more):  # noqa: B006 - a counter
    n[0] += 1
    return httpx.post(f"{base}/api/auth/signup", json={"email": f"hard{n[0]}-{time.time_ns()}@example.com", "password": "password123", **more}, timeout=30)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------ what goes in
@pytest.mark.parametrize("bad", [{"name": "n" * 200}, {"address_line": "a" * 400}, {"allergens": ["dairy"] * 50}, {"password": "p" * 200}])
def test_values_that_are_too_long(live_server, bad):
    r = new(live_server, **bad)
    assert r.status_code == 422 and "too" in r.text or "at most" in r.text


def test_profile_values_that_cannot_be_true(live_server):
    """NaN as a latitude was stored, and every search of that account failed from then on."""
    h = bearer(new(live_server).json()["token"])
    for bad in ('{"lat": NaN, "lng": 77.6}', '{"lat": 1e999, "lng": 77.6}', '{"lat": 123, "lng": 77.6}', '{"name": "' + "n" * 200 + '"}'):
        assert httpx.put(f"{live_server}/api/me/profile", content=bad, headers={**h, "content-type": "application/json"}).status_code == 422, bad
    assert httpx.get(f"{live_server}/api/restaurants", headers=h).status_code == 200
    assert httpx.delete(f"{live_server}/api/me/mcp-tokens/{10 ** 30}", headers=h).status_code == 422


@pytest.mark.skipif("postgres" not in os.environ["DATABASE_URL"], reason="SQLite stores NUL characters")
def test_characters_postgres_cannot_store(live_server):
    r = new(live_server, name="a\x00b")
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_INPUT"
    ok, text = run(_mcp(live_server, _eval_token(live_server), [("get_menu", {"restaurant_id": "R0\x0001"})]))[0]
    assert not ok and "INVALID_INPUT" in text


def test_a_request_can_only_be_so_big(live_server):
    big = b'{"email":"a@b.co","password":"' + b"x" * 2_000_000 + b'"}'
    r = httpx.post(f"{live_server}/api/auth/login", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "REQUEST_TOO_LARGE"
    r = httpx.post(f"{live_server}/api/auth/login", content=(big[i:i + 65536] for i in range(0, len(big), 65536)), headers={"content-type": "application/json"})
    assert r.status_code == 413                                                # sent in pieces, without saying how long it is
    small = (c for c in (b'{"email":"nobody@example.com",', b'"password":"wrong"}'))
    assert httpx.post(f"{live_server}/api/auth/login", content=small, headers={"content-type": "application/json"}).status_code == 401


# ------------------------------------------------------------------ accounts
def test_signing_up_twice_at_once(live_server):
    body, codes = {"email": f"twice-{time.time_ns()}@example.com", "password": "password123"}, []
    threads = [threading.Thread(target=lambda: codes.append(httpx.post(f"{live_server}/api/auth/signup", json=body, timeout=30).status_code)) for _ in range(5)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert sorted(codes) == [200, 409, 409, 409, 409]


def test_long_passwords_count_in_full(live_server):
    """bcrypt stops reading after 72 bytes, so any ending would do."""
    r = new(live_server, password="a" * 80 + "RIGHT")
    email = r.json()["profile"]["email"]
    login = lambda p: httpx.post(f"{live_server}/api/auth/login", json={"email": email, "password": p}).status_code      # noqa: E731
    assert login("a" * 80 + "WRONG") == 401 and login("a" * 80 + "RIGHT") == 200
    import bcrypt
    before = bcrypt.hashpw(("b" * 100).encode()[:72], bcrypt.gensalt(4)).decode()                                        # stored by the old version
    assert security.verify_password("b" * 100, before) and not security.verify_password("c" * 100, before)


def test_the_time_to_answer_does_not_tell_who_has_an_account(make_user):
    with session_scope() as db:
        email = db.get(User, make_user()).email
        security.no_password()

        def seconds(who):
            t = time.perf_counter()
            with pytest.raises(DomainError):
                users.authenticate(db, who, "wrong password")
            return time.perf_counter() - t
        known, unknown = min(seconds(email) for _ in range(3)), min(seconds("nobody@example.com") for _ in range(3))
    assert 0.4 < unknown / known < 2.5


def test_guessing_passwords_gets_slow(live_server):
    email = new(live_server).json()["profile"]["email"]
    login = lambda p: httpx.post(f"{live_server}/api/auth/login", json={"email": email, "password": p})                  # noqa: E731
    codes = [login("wrong-password").status_code for _ in range(12)]
    assert codes == [401] * 10 + [429] * 2
    r = login("password123")
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0 and "try again in" in r.json()["error"]["message"]


def test_one_user_cannot_use_up_the_model_quota(live_server):
    h = bearer(_eval_token(live_server))
    most = get_settings().max_chat_messages_per_minute
    for _ in range(most):
        limits.use("messages", str(httpx.get(f"{live_server}/api/me/profile", headers=h).json() and _uid(h, live_server)), most)
    assert httpx.post(f"{live_server}/api/genie/chat", json={"message": "hi"}, headers=h).status_code == 429
    assert httpx.post(f"{live_server}/api/genie/chat", json={"message": ""}, headers=bearer(_eval_token(live_server))).status_code == 422      # others can go on


def _uid(h, base) -> int:
    with session_scope() as db:
        return security.user_id_for_api_token(db, h["Authorization"].split()[1])


def test_limits_are_per_caller_and_run_out():
    for _ in range(3):
        limits.use("x", "a", 3, 0.2)
    with pytest.raises(DomainError):
        limits.use("x", "a", 3, 0.2)
    limits.use("x", "b", 3, 0.2)
    time.sleep(0.25)
    limits.use("x", "a", 3, 0.2)
    for _ in range(50):
        limits.use("x", "c", 0)                                                # 0 = off


def test_a_deployed_server_never_uses_the_published_secret():
    """Anyone could sign in as anybody with the default from the public code, if JWT_SECRET was forgotten."""
    code = "from app.config import PUBLISHED_SECRETS, get_settings as s; print(s().jwt_secret in PUBLISHED_SECRETS)"
    env = {k: v for k, v in os.environ.items() if k != "JWT_SECRET"}
    copied = {"JWT_SECRET": "change-me-to-a-long-random-string"}               # .env.example, copied and not filled in
    for url, more, published in (("https://twiggy.example.com", {}, "False"), ("https://twiggy.example.com", copied, "False"), ("http://localhost:8000", {}, "True")):
        out = subprocess.run([sys.executable, "-c", code], env={**env, "PUBLIC_BASE_URL": url, **more}, capture_output=True, text=True, cwd=DATA_DIR.parent).stdout
        assert out.strip().endswith(published), (url, more)


# ------------------------------------------------------------------ what comes out
def test_security_headers(live_server):
    api, page, docs = (httpx.get(f"{live_server}{p}").headers for p in ("/api/health", "/", "/docs"))
    for h in (api, page, docs):
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY" and h["referrer-policy"] == "same-origin"
    assert "default-src 'none'" in api["content-security-policy"] and "content-security-policy" not in docs
    policy = page["content-security-policy"]
    assert "script-src 'self'" in policy and "unsafe" not in policy and "frame-ancestors 'none'" in policy


def test_browsers_never_keep_an_old_page(live_server):
    """The page names its files by their content. Kept across a deploy, it would ask for files that no longer exist."""
    page = httpx.get(live_server)
    assert page.headers["cache-control"] == "no-cache"
    if script := re.search(r'src="(/assets/[^"]+)"', page.text):         # there is a build
        assert "immutable" in httpx.get(live_server + script[1]).headers["cache-control"]
    assert "cache-control" not in httpx.get(f"{live_server}/assets/not-there-yet.js").headers      # a 404 during a deploy must not stay


def test_a_database_outage_is_said_in_words(live_server, monkeypatch):
    token = _eval_token(live_server)

    def down(*_, **__):
        raise OperationalError("SELECT secret FROM users", {}, Exception("connection refused: db.internal:5432"))
    monkeypatch.setattr(catalog, "search", down)
    r = httpx.get(f"{live_server}/api/restaurants", headers=bearer(token))
    assert r.status_code == 503 and r.json()["error"]["code"] == "DATABASE_UNAVAILABLE" and "5432" not in r.text and "SELECT" not in r.text
    ok, text = run(_mcp(live_server, token, [("search_restaurants", {})]))[0]
    assert not ok and "DATABASE_UNAVAILABLE" in text and "5432" not in text

    def bug(*_, **__):
        raise KeyError("something internal")
    monkeypatch.setattr(catalog, "search", bug)
    r = httpx.get(f"{live_server}/api/restaurants", headers=bearer(token))
    assert r.status_code == 500 and r.json()["error"]["code"] == "INTERNAL_ERROR" and "internal'" not in r.text


def test_watching_an_order_does_not_hold_up_the_others(live_server, make_user, monkeypatch):
    """Twenty people tracking an order froze the server for everybody: 33 seconds for a health check, with a database 25 ms away."""
    token = _eval_token(live_server, diet="nonveg")
    with session_scope() as db:
        u = db.query(User).order_by(User.id.desc()).first()
        cart.add(db, u, "D0001")
        order = orders.place(db, u, orders.preview(db, u).confirmation_id).order_id
    track = orders.track
    monkeypatch.setattr(orders, "track", lambda *a: (time.sleep(1), track(*a))[1])          # a slow database

    async def go():
        async with httpx.AsyncClient(timeout=20) as c:
            watching = asyncio.create_task(c.send(c.build_request("GET", f"{live_server}/api/orders/{order}/events", headers=bearer(token)), stream=True))
            await asyncio.sleep(0.3)
            t = time.perf_counter()
            await c.get(f"{live_server}/api/health")
            took = time.perf_counter() - t
            await (await watching).aclose()
            return took
    assert asyncio.run(go()) < 0.5


# ------------------------------------------------------------------ profile and menu
def test_moving_to_another_city_does_not_take_the_old_street_along(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(city="Bengaluru"))
        shown = users.profile_out(db, u)
        assert shown.address_is_default and shown.address_line.startswith("Bengaluru city centre")
        users.update_profile(db, u, ProfileUpdate(city="Mumbai", address_line=shown.address_line))      # the form sent back what it had shown
        assert users.profile_out(db, u).address_line.startswith("Mumbai city centre")
        users.update_profile(db, u, ProfileUpdate(address_line="Bandra West"))
        assert not users.profile_out(db, u).address_is_default
        users.update_profile(db, u, ProfileUpdate(city="Pune"))
        assert users.user_address(u).line.startswith("Pune city centre")


def test_every_eta_on_a_menu_is_the_one_in_the_cart(make_user):
    """Menus used the rounded distance, which was a minute off for 225 of the 3,000 dishes."""
    with session_scope() as db:
        for city, centre in geo.CITY_CENTERS.items():
            u = db.get(User, make_user(diet="nonveg", city=city))
            for r in db.query(Restaurant).filter_by(city=city):
                ride = math.ceil(4 + geo.haversine_km(*centre, r.lat, r.lng) / 20 * 60)
                assert all(d.eta_minutes == d.prep_minutes + ride for d in catalog.menu(db, u, r.id, include_unsafe=True).dishes), r.id


def test_a_cuisine_is_a_name_not_a_pattern(make_user):
    with session_scope() as db:
        u = db.get(User, make_user(diet="nonveg"))
        assert not catalog.search(db, u, cuisine="%").restaurants and not catalog.search(db, u, cuisine="_hinese").restaurants
        assert catalog.search(db, u, cuisine="south indian").restaurants


def test_a_dish_that_does_not_say_what_is_in_it(make_user):
    """Missing allergen data was read as "no allergens", so such a dish was called safe for everybody."""
    assert rules.listed(None) == ["unknown"] and rules.listed([]) == []
    assert not rules.check_dish("nonveg", ["soy"], "veg", True, None).safe and rules.check_dish("nonveg", [], "veg", True, None).safe
    allergic, other = make_user(diet="nonveg", allergens=["soy"]), make_user(diet="nonveg")
    with session_scope() as db:
        dish = db.get(Dish, "D0001")
        listed, dish.allergens = dish.allergens, rules.listed(None)                          # what seed.py stores for a dish without the field
        db.flush()
        try:
            u = db.get(User, allergic)
            with pytest.raises(DomainError, match="doesn't say which allergens"):
                cart.add(db, u, "D0001")
            assert "D0001" not in [d.id for d in catalog.menu(db, u, dish.restaurant_id).dishes]
            assert cart.add(db, db.get(User, other), "D0001").items[0].allergens == ["unknown"]
        finally:
            dish.allergens = listed


def test_every_tool_and_parameter_is_described(live_server):
    from mcp import Client

    from tests.test_api_mcp import _Bearer

    async def tools():
        async with Client(f"{live_server}/mcp", auth=_Bearer(_eval_token(live_server))) as c:
            return (await c.list_tools()).tools
    for t in run(tools()):
        assert len(t.description) > 40, t.name
        assert not [p for p, s in t.input_schema.get("properties", {}).items() if not re.search(r"\w{3}", s.get("description", ""))], t.name
