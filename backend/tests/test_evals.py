"""The eval judge itself: what it lets through decides what the README may claim."""
import json
from pathlib import Path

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


def test_update_readme_can_write_its_table():
    results, summary = E.load_saved(BASELINE)
    table = E.before_after(results, {**summary, "commit": "abc1234"})
    assert table.startswith("| | Before (`0b493e0`) | After (`abc1234`) |") and "| Unneeded questions | **5** | **5** |" in table
    assert E.before_after(results[:3], summary) == ""          # a partial run isn't comparable
