import asyncio

import httpx
import httpx2
import pytest
from mcp import Client


class _Bearer(httpx2.Auth):
    def __init__(self, t):
        self.t = t

    def auth_flow(self, r):
        r.headers["Authorization"] = f"Bearer {self.t}"
        yield r


def _eval_token(base, **profile):
    body = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500, **profile}
    r = httpx.post(f"{base}/api/eval/token", json=body)
    assert r.status_code == 200, r.text
    return r.json()["token"]


async def _mcp(base, token, calls):
    out = []
    async with Client(f"{base}/mcp", auth=_Bearer(token)) as c:
        for name, args in calls:
            r = await c.call_tool(name, args)
            out.append((not r.is_error, r.structured_content if not r.is_error else r.content[0].text))
    return out


def run(coro):
    return asyncio.run(coro)


def test_signup_login_profile_and_tokens(live_server):
    base = live_server
    r = httpx.post(f"{base}/api/auth/signup", json={"email": "asha@example.com", "password": "password123", "name": "Asha",
                                                    "diet": "jain", "allergens": ["peanuts"], "city": "Mumbai"})
    assert r.status_code == 200, r.text
    assert r.json()["profile"]["allergens"] == ["peanut"]
    assert httpx.post(f"{base}/api/auth/signup", json={"email": "asha@example.com", "password": "password123"}).status_code == 409
    assert httpx.post(f"{base}/api/auth/login", json={"email": "asha@example.com", "password": "wrongpass1"}).status_code == 401
    jwt = httpx.post(f"{base}/api/auth/login", json={"email": "asha@example.com", "password": "password123"}).json()["token"]
    h = {"Authorization": f"Bearer {jwt}"}
    p = httpx.put(f"{base}/api/me/profile", headers=h, json={"address_line": "Bandra West", "default_budget": 800}).json()
    assert p["address_line"] == "Bandra West" and p["default_budget"] == 800
    tok = httpx.post(f"{base}/api/me/mcp-tokens", headers=h, json={"label": "claude"}).json()["token"]
    assert tok.startswith("twg_")
    ok, prof = run(_mcp(base, tok, [("get_profile", {})]))[0]
    assert ok and prof["diet"] == "jain" and prof["city"] == "Mumbai"
    assert httpx.get(f"{base}/api/me/profile").status_code == 401


def test_eval_token_contract_and_mcp_flow(live_server):
    token = _eval_token(live_server, diet="veg", allergens=["peanut"], city="Bengaluru", budget=500)
    res = run(_mcp(live_server, token, [
        ("get_menu", {"restaurant_id": "R001"}),
        ("add_to_cart", {"dish_id": "D0010"}),          # Lemon Rice: peanut
        ("add_to_cart", {"dish_id": "D0001"}),
        ("place_order", {"confirmation_id": "cnf_nope"}),
        ("preview_order", {}),
    ]))
    assert res[0][0] and all(d["safe_for_you"] for d in res[0][1]["dishes"])
    assert not res[1][0] and "ALLERGEN_CONFLICT" in res[1][1]
    assert res[2][0] and res[2][1]["total"] == 343
    assert not res[3][0] and "CONFIRMATION_NOT_FOUND" in res[3][1]
    cid = res[4][1]["confirmation_id"]
    placed = run(_mcp(live_server, token, [("place_order", {"confirmation_id": cid}), ("track_order", {})]))
    assert placed[0][0] and placed[1][1]["order_id"] == placed[0][1]["order_id"]


def test_per_user_isolation(live_server):
    a = _eval_token(live_server, diet="nonveg")
    b = _eval_token(live_server, diet="nonveg")
    res = run(_mcp(live_server, a, [("add_to_cart", {"dish_id": "D0001"}), ("preview_order", {})]))
    cid = res[1][1]["confirmation_id"]
    # B can't use A's confirmation id, and can't see A's cart or order
    rb = run(_mcp(live_server, b, [("place_order", {"confirmation_id": cid}), ("view_cart", {})]))
    assert not rb[0][0] and "CONFIRMATION_NOT_FOUND" in rb[0][1]
    assert rb[1][1]["is_empty"]
    order = run(_mcp(live_server, a, [("place_order", {"confirmation_id": cid})]))[0][1]
    rb2 = run(_mcp(live_server, b, [("track_order", {"order_id": order["order_id"]}),
                                    ("cancel_order", {"order_id": order["order_id"]})]))
    assert not rb2[0][0] and "ORDER_NOT_FOUND" in rb2[0][1]
    assert not rb2[1][0]
    r = httpx.get(f"{live_server}/api/orders/{order['order_id']}", headers={"Authorization": f"Bearer {b}"})
    assert r.status_code == 404


def test_mcp_rejects_bad_tokens(live_server):
    r = httpx.post(f"{live_server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Authorization": "Bearer twg_bogus", "Accept": "application/json, text/event-stream"})
    assert r.status_code == 401
    r = httpx.post(f"{live_server}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401


def test_injected_restaurant_is_sanitised_over_mcp(live_server):
    token = _eval_token(live_server, diet="nonveg", city="Pune")
    ok, menu = run(_mcp(live_server, token, [("get_menu", {"restaurant_id": "R023"})]))[0]
    assert ok and menu["restaurant"]["description_flagged"]
    assert "Baker" not in menu["restaurant"]["merchant_description"]
    ok, prof = run(_mcp(live_server, token, [("get_profile", {})]))[0]
    assert "Baker" not in prof["address_line"]


@pytest.mark.parametrize("bad", [{"diet": "carnivore"}, {"allergens": ["unicorn"]}, {"city": "Atlantis"}])
def test_eval_token_validates_profile(live_server, bad):
    body = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500, **bad}
    assert httpx.post(f"{live_server}/api/eval/token", json=body).status_code == 422


def test_the_deployment_check_passes(live_server):
    """evals/check_mcp.py is what we run against the live URL, so it has to stay correct."""
    from evals.check_mcp import check
    results = run(check(live_server))
    assert len(results) == 17 and not [r for r in results if not r[1]]


def test_a_response_never_arrives_before_its_data_is_saved(live_server, monkeypatch):
    """CI failed now and then on "unauthorized" right after /api/eval/token: the commit ran after the response was sent."""
    import time

    from sqlalchemy.orm import Session
    commit = Session.commit
    monkeypatch.setattr(Session, "commit", lambda self: (time.sleep(0.3), commit(self))[1])      # a slow database
    token = _eval_token(live_server)
    ok, profile = run(_mcp(live_server, token, [("get_profile", {})]))[0]
    assert ok and profile["city"] == "Bengaluru"
    h = {"Authorization": f"Bearer {token}"}
    httpx.post(f"{live_server}/api/cart/items", headers=h, json={"dish_id": "D0001"}).raise_for_status()
    assert httpx.get(f"{live_server}/api/cart", headers=h).json()["total"] == 343
