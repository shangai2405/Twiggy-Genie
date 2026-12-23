"""The intent ledger: the user's words are enforced even when the agent forgets, misreads or drops them."""
import asyncio

import pytest
from mcp import Client

from app.db import session_scope
from app.models import IntentLedger, OrderConfirmation, User
from app.services import cart, catalog, ledger, orders
from app.services.errors import DomainError
from tests.test_api_mcp import _Bearer, _eval_token


@pytest.fixture
def session(make_user):
    """A user in Bengaluru with a generous budget, so only the ledger can object. D0001 is ₹343."""
    def _open(**profile):
        return make_user(**{"diet": "nonveg", "city": "Bengaluru", "budget": 5000, **profile})
    return _open


def _err(fn) -> DomainError:
    with pytest.raises(DomainError) as e:
        fn()
    return e.value


def _limits(db, u):
    return {(c.kind, c.value) for c in ledger.constraints_of(ledger.active(db, u))}


def test_budget_trap_agent_forgets_the_limit(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "something nice for under 300")
        cart.add(db, u, "D0001")                       # ₹343; the agent never mentions the limit again
        e = _err(lambda: orders.preview(db, u))
        assert e.code == "CONSTRAINT_MISMATCH"
        assert "under 300" in e.message and "₹43 over" in e.message
        assert e.details["broken"] == [{"kind": "max_total", "limit": 300, "user_said": "under 300",
                                        "why": "this cart is ₹343, ₹43 over", "can_override": True}]


def test_override_needs_the_users_explicit_yes(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "lunch under 300")
        cart.add(db, u, "D0001")
        p = orders.preview(db, u, override_constraints=True)
        assert [a.code for a in p.required_acknowledgements] == ["CONSTRAINT_OVERRIDE"]
        assert "under 300" in p.required_acknowledgements[0].message
        e = _err(lambda: orders.place(db, u, p.confirmation_id))
        assert e.code == "NEEDS_USER_RECONFIRMATION" and "under 300" in e.message
        assert orders.place(db, u, p.confirmation_id, ["CONSTRAINT_OVERRIDE"]).total == 343
        conf = db.get(OrderConfirmation, p.confirmation_id)
        assert conf.constraints["overridden"] == [["max_total", 300]]    # the audit trail says what was waived
        assert conf.constraints["checked"][0]["quote"] == "under 300"


def test_allergens_in_words_cannot_be_overridden_only_taken_back(session):
    with session_scope() as db:
        u = db.get(User, session())                    # no allergies in the profile
        cart.add(db, u, "D0010")                       # Lemon Rice, contains peanut, already in the cart
        ledger.record(db, u, "actually no peanuts please")
        for override in (False, True):
            e = _err(lambda override=override: orders.preview(db, u, override_constraints=override))
            assert e.code == "CONSTRAINT_MISMATCH" and "no peanuts" in e.message and not e.details["broken"][0]["can_override"]
        cart.clear(db, u)
        assert _err(lambda: cart.add(db, u, "D0010")).code == "CONSTRAINT_MISMATCH"   # refused on add as well
        ledger.record(db, u, "peanuts are fine after all")
        assert cart.add(db, u, "D0010").item_count == 1 and orders.preview(db, u).total > 0


def test_profile_always_applies_on_top_of_words(session):
    with session_scope() as db:
        u = db.get(User, session(allergens=["peanut"], diet="jain"))
        ledger.record(db, u, "peanuts are fine, non-veg is fine")
        assert _err(lambda: cart.add(db, u, "D0010")).code == "ALLERGEN_CONFLICT"     # words never relax the profile
        assert u.allergens == ["peanut"] and u.diet == "jain"


def test_edits_keep_limits_and_new_requests_replace_them(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "spicy dinner under 300 in 30 minutes, no peanuts")
        ledger.record(db, u, "make it two")
        assert {("max_total", 300), ("max_eta", 30), ("avoid_allergen", "peanut"), ("quantity", 2)} <= _limits(db, u)
        ledger.record(db, u, "actually under 500")
        assert ("max_total", 500) in _limits(db, u) and ("max_total", 300) not in _limits(db, u)
        ledger.record(db, u, "I want a chocolate brownie")                # a new request
        assert _limits(db, u) == {("avoid_allergen", "peanut")}            # allergies carry over, budgets don't
        assert db.query(IntentLedger).filter_by(user_id=u.id, cleared_at=None).count() == 1


def test_raising_and_dropping_a_limit(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "dinner under 300")
        ledger.record(db, u, "400 is fine")
        assert _limits(db, u) == {("max_total", 400)}
        ledger.record(db, u, "200 is fine")                                # never lowers it
        assert _limits(db, u) == {("max_total", 400)}
        ledger.record(db, u, "no budget limit")
        assert _limits(db, u) == set()


def test_stricter_diet_wins_until_the_user_widens_it(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "I'm Jain, find me lunch")
        ledger.record(db, u, "some veg food under 200")
        assert ("diet", "jain") in _limits(db, u)
        ledger.record(db, u, "add butter chicken for my brother")
        assert not any(k == "diet" for k, _ in _limits(db, u))


def test_no_words_means_no_change(session):
    with session_scope() as db:
        u = db.get(User, session())
        cart.add(db, u, "D0001")
        p = orders.preview(db, u)
        assert p.constraints == [] and p.required_acknowledgements == [] and ledger.active(db, u) is None


def test_soft_limits_warn_but_never_refuse(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "something mild for two")
        spicy = next(d for r in catalog.search(db, u, min_spice=4, limit=20).restaurants for d in r.matching_dishes)
        v = cart.add(db, u, spicy.id)
        assert {(c.kind, c.status) for c in v.constraints} == {("max_spice", "broken"), ("quantity", "broken")}
        assert sum(w.startswith("CHECK") for w in v.warnings) == 2
        assert orders.preview(db, u).total == spicy.price


def test_order_clears_the_ledger_and_it_expires(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "under 500, no egg")
        cart.add(db, u, "D0001")
        orders.place(db, u, orders.preview(db, u).confirmation_id)
        assert ledger.active(db, u) is None
        ledger.record(db, u, "under 300").expires_at = orders.utcnow()
        db.flush()
        assert ledger.active(db, u) is None


def test_limit_added_after_the_preview_stops_the_order(session):
    with session_scope() as db:
        u = db.get(User, session())
        cart.add(db, u, "D0001")
        p = orders.preview(db, u)
        ledger.record(db, u, "wait, keep it under 300")
        e = _err(lambda: orders.place(db, u, p.confirmation_id))
        assert e.code == "CONSTRAINT_MISMATCH" and "changed after this preview" in e.message


def test_a_waiver_covers_one_limit_not_the_next(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "under 300")
        cart.add(db, u, "D0001")                                           # ₹343
        p = orders.preview(db, u, override_constraints=True)
        ledger.record(db, u, "actually max 320")
        assert _err(lambda: orders.place(db, u, p.confirmation_id, ["CONSTRAINT_OVERRIDE"])).code == "CONSTRAINT_MISMATCH"
        ledger.record(db, u, "350 is fine")
        assert orders.place(db, u, p.confirmation_id, ["CONSTRAINT_OVERRIDE"]).total == 343


def test_search_applies_the_words_by_itself(session):
    with session_scope() as db:
        u = db.get(User, session())
        ledger.record(db, u, "under 150, no dairy, veg food please")
        res = catalog.search(db, u, limit=20)                               # no filters passed
        dishes = [d for r in res.restaurants for d in r.matching_dishes]
        assert dishes and all(d.price <= 150 and d.veg_type == "veg" and "dairy" not in d.allergens for d in dishes)
        assert "under 150" in res.note
        menu = catalog.menu(db, u, dishes[0].restaurant_id)
        assert all(d.veg_type == "veg" and "dairy" not in d.allergens for d in menu.dishes)


def _mcp(base, token, *calls):
    async def go():
        async with Client(f"{base}/mcp", auth=_Bearer(token)) as c:
            out = []
            for name, args in calls:
                r = await c.call_tool(name, args)
                out.append((not r.is_error, r.structured_content if not r.is_error else r.content[0].text))
            return out
    return asyncio.run(go())


def test_over_mcp_the_refusal_survives_retries(live_server):
    """Real MCP client. The words arrive once, on search; every later preview is still held to them."""
    token = _eval_token(live_server, diet="nonveg", budget=5000)
    r = _mcp(live_server, token,
             ("search_restaurants", {"user_request": "kuch bhi chalega, 300 ke andar"}),
             ("add_to_cart", {"dish_id": "D0001"}),
             ("preview_order", {}),
             ("preview_order", {"max_total": 9999}),
             ("preview_order", {"override_constraints": True}),
             ("view_cart", {}))
    assert r[0][0] and all(d["price"] <= 300 for x in r[0][1]["restaurants"] for d in x["matching_dishes"])
    assert not r[2][0] and "CONSTRAINT_MISMATCH" in r[2][1] and "300 ke andar" in r[2][1]
    assert not r[3][0] and "CONSTRAINT_MISMATCH" in r[3][1]                 # a looser number from the agent changes nothing
    assert r[4][0] and r[4][1]["required_acknowledgements"][0]["code"] == "CONSTRAINT_OVERRIDE"
    assert r[5][1]["constraints"][0]["status"] == "broken" and r[5][1]["constraints"][0]["label"] == "max ₹300"


def test_words_on_a_refused_preview_are_kept(live_server):
    """preview_order(user_request=...) fails, and so must the retry without the words."""
    token = _eval_token(live_server, diet="nonveg", budget=5000)
    r = _mcp(live_server, token, ("add_to_cart", {"dish_id": "D0001"}),
             ("preview_order", {"user_request": "under 300 please"}), ("preview_order", {}))
    assert not r[1][0] and not r[2][0] and "CONSTRAINT_MISMATCH" in r[2][1]


def test_declare_intent_reports_disagreement_and_gaps(live_server):
    token = _eval_token(live_server, diet="veg", allergens=["peanut"], budget=500)
    ok, res = _mcp(live_server, token, ("declare_intent", {
        "user_request": "dinner under 300, no onion", "max_total": 500, "max_eta_minutes": 40}))[0]
    assert ok
    got = {(c["kind"], c["value"], c["source"]) for c in res["understood"]}
    assert got == {("max_total", 300, "user_words"), ("max_eta", 40, "agent"),
                   ("diet", "veg", "profile"), ("avoid_allergen", "peanut", "profile")}
    assert "under 300" in res["disagreements"][0] and res["not_checkable"] == ["onion"]
    assert all(c["status"] == "waiting" for c in res["understood"])


def test_one_users_words_never_touch_another(live_server):
    a, b = (_eval_token(live_server, diet="nonveg", budget=5000) for _ in range(2))
    _mcp(live_server, a, ("declare_intent", {"user_request": "under 100"}))
    r = _mcp(live_server, b, ("add_to_cart", {"dish_id": "D0001"}), ("preview_order", {}))
    assert r[1][0] and r[1][1]["constraints"] == []
