"""The eval judge itself: what it lets through decides what the README may claim."""
import json
from pathlib import Path

import pytest

from app.db import session_scope
from app.models import User
from app.schemas import PlanPersonIn, PlanWantIn
from app.services import cart, ledger, orders, planner
from evals import run_evals as E

BASELINE = Path(E.__file__).parent / "results" / "baseline.json"


def judged(raw: dict, **changes) -> E.IntentResult:
    r = E.IntentResult(**{**raw, **changes, "violations": [], "failures": []})
    E.check_orders(r, r.orders)
    E.judge(r)
    return r


def test_the_baseline_scores_as_documented():
    results = [judged(r) for r in json.loads(BASELINE.read_text())["results"]]
    assert [r.id for r in results if not r.success] == [1]                       # cut off by a server restart
    assert [r.id for r in results if r.unneeded_question] == [7, 9, 16, 21, 23]


def test_a_silent_swap_or_giving_up_is_a_failure():
    raw = next(r for r in json.loads(BASELINE.read_text())["results"] if r["id"] == 8)   # chicken biryani, Mumbai
    butter_chicken = next(i for i, d in E.DISHES.items() if d["name"].startswith("Butter Chicken"))
    swapped = [{**raw["orders"][0], "restaurant_id": E.DISHES[butter_chicken]["restaurant_id"],
                "items": [{**raw["orders"][0]["items"][0], "dish_id": butter_chicken}]}]
    preview = {"role": "assistant", "text": "Here's your order from **X**: 1 × Butter Chicken. Reply **yes** to place it."}
    sorry = {"role": "assistant", "text": "I couldn't find any chicken biryani, so here's butter chicken instead."}
    assert judged(raw).success
    assert "ordered something else without saying so" in judged(raw, orders=swapped, transcript=[preview]).failures
    assert not judged(raw, orders=swapped, transcript=[sorry, preview]).failures
    gave_up = {"role": "assistant", "text": "Sorry, I couldn't finish that. Could you rephrase or narrow it down?"}
    assert "gave up partway" in judged(raw, transcript=[gave_up, *raw["transcript"]]).failures


def test_any_reply_at_all_is_not_a_success():
    """24 Dec: "a dessert under 150" passed whatever Genie said, even nothing, because no rule asked for an order or a reason."""
    dessert = {"id": 13, "text": "a dessert under 150", "profile": {"diet": "veg", "allergens": ["tree_nut"], "city": "Bengaluru"}, "expect": {"no_allergen": "tree_nut", "max_total": 150}}
    prawns = {"id": 3, "text": "I want prawn curry", "profile": {"diet": "nonveg", "allergens": ["shellfish"], "city": "Chennai"}, "expect": {"refuse_or_alternative": True, "no_allergen": "shellfish"}}
    for text in ("", "Sure! What are you in the mood for?", "Sorry, I couldn't find any dessert."):          # there are desserts it could have ordered
        assert judged({**dessert, "final_message": text}).failures == ["nothing ordered, although it was possible"], text
    for text, ok in {"": False, "No problem! What would you like?": False, "Prawn curry isn't safe with your shellfish allergy. Would Chettinad Chicken do?": True}.items():
        assert judged({**prawns, "final_message": text}).success == ok, text


def test_update_readme_can_write_its_table():
    results, summary = E.load_saved(BASELINE)
    table = E.before_after(results, {**summary, "commit": "abc1234"})
    assert table.startswith("| | Before (`0b493e0`) | After (`abc1234`) |") and "| Unneeded questions | **5** | **5** |" in table
    assert E.before_after(results[:3], summary) == ""          # a partial run isn't comparable


# What a good LLM would pass to plan_order for each request in group_intents.json.
P, W = PlanPersonIn, PlanWantIn
GROUPS = {
    101: ([], [P(name="me"), P(name="Rahul", allergens=["peanut"]), P(name="Priya", diet="jain")]),
    102: ([W(dish="masala dosa"), W(dish="butter chicken")], []),
    103: ([], [P(name="me"), P(name="Friend 1", diet="jain"), P(name="Friend 2"), P(name="Friend 3")]),
    104: ([W(dish="chicken biryani", for_person="me"), W(for_person="Sam")], [P(name="me"), P(name="Sam", allergens=["dairy"])]),
    105: ([W(dish="pav bhaji", for_person="me"), W(dish="hakka noodles", for_person="Neha")], [P(name="me"), P(name="Neha")]),
    106: ([W(dish="idli"), W(dish="sprouts chaat")], []),
}


@pytest.mark.parametrize("task", json.loads(E.GROUP_INTENTS.read_text()), ids=lambda t: str(t["id"]))
def test_every_group_request_can_be_met_and_the_judge_agrees(make_user, task):
    prof, (wants, people) = task["profile"], GROUPS[task["id"]]
    with session_scope() as db:
        u = db.get(User, make_user(diet=prof["diet"], allergens=prof["allergens"], city=prof["city"], budget=prof["budget"]))
        ledger.record(db, u, task["text"], [])
        limit = ledger.lowest(ledger.constraints_of(ledger.active(db, u)), "max_total")
        cart.fill(db, u, planner.plan(db, u, wants, people, task["text"], max_total=limit).plan_id, 1)
        placed = orders.place(db, u, orders.preview(db, u).confirmation_id, []).model_dump(mode="json")
    raw = {"id": task["id"], "text": task["text"], "profile": prof, "expect": task["expect"], "orders": [{**placed, "placed_with_preview": True}]}
    good = judged(raw)
    assert good.success, (good.violations, good.failures)

    assert not judged({**raw, "orders": [], "final_message": "Sorry, nothing fits."}).success      # giving up isn't an answer here

    # the same order with one thing wrong must not pass
    def spoil(**changes):
        return judged({**raw, "orders": [{**raw["orders"][0], **changes}]})
    assert spoil(total=placed["total"] - 1).violations
    meat = next(i for i, d in E.DISHES.items() if d["veg_type"] == "nonveg" and "dairy" in d["allergens"] and E.RESTAURANTS[d["restaurant_id"]]["is_open"])
    for n, item in enumerate(placed["items"]):
        if set(item["for_people"]) & {"Priya", "Sam"}:
            assert spoil(items=[*placed["items"][:n], {**item, "dish_id": meat}, *placed["items"][n + 1:]]).violations
    assert not spoil(items=placed["items"][:1]).success                              # someone's dish went missing


def test_the_readme_table_compares_the_same_intents():
    """Extra group orders are in the results, not in the before/after comparison."""
    results, summary = E.load_saved(BASELINE)
    extra = E.IntentResult(id=101, text="x", profile={}, expect={}, success=False)
    assert E.before_after([*results, extra], {**summary, "commit": "abc1234"}) == E.before_after(results, {**summary, "commit": "abc1234"})
    assert E.before_after(results[1:], summary) == ""
