"""The intent parser: accuracy on labelled requests, and no false alarms on the menu itself."""
import json
import random
import re
from pathlib import Path

import pytest

from app.services import intent
from evals.score_intent import found, load, rates, score, table

DATA = Path(__file__).resolve().parent.parent / "data"
DISHES = sorted({re.sub(r"\s*\((Combo|Large|Regular|Special)\)$", "", d["name"]) for d in json.loads((DATA / "dishes.json").read_text())})


def test_accuracy_gate():
    """A wrong limit refuses a good order, so precision has a floor per kind. Recall may be lower: a miss only
    means the older checks apply."""
    counts, errors = score(load())
    print("\n" + table(counts))
    for kind, c in counts.items():
        precision, recall = rates(*c)
        assert precision >= 0.95, (kind, errors)
        assert recall >= 0.85, (kind, errors)


def test_menu_names_are_never_limits():
    restaurants = [r["name"] for r in json.loads((DATA / "restaurants.json").read_text())]
    texts = [f.format(d) for d in DISHES for f in ("{}", "one {} please", "2 {}", "add {}", "{} for two")]
    texts += [f"{a} and {b}" for a in DISHES for b in DISHES] + [f"order from {r}" for r in restaurants]
    assert [t for t in texts if found(t)] == []


def test_random_combinations():
    """Limits must survive being mixed with each other and with dish names, in any order."""
    rnd = random.Random(7)
    money = [("under {}", 1), ("max {} rupees", 1), ("{} ke andar", 1), ("{} tak", 1), ("budget {}", 1), ("below Rs. {}", 1), ("{} ku kulla", 1)]
    time = ["within {} minutes", "in {} min", "{} minute mein", "max {} minutes", "{} minutes la"]
    allergy = [("no peanuts", "peanut"), ("without dairy", "dairy"), ("gluten free", "gluten"), ("mungfali nahi", "peanut"), ("egg vendam", "egg")]
    plain = [d for d in DISHES if not re.search("chicken|mutton|prawn|crab|fish|egg|rogan", d, re.I)]
    for _ in range(3000):
        n, m = rnd.choice([120, 250, 450, 1500]), rnd.choice([20, 30, 45])
        a, allergen = rnd.choice(allergy)
        options = [(rnd.choice(money)[0].format(n), ("max_total", n)), (rnd.choice(time).format(m), ("max_eta", m)),
                   (a, ("avoid_allergen", allergen)), (rnd.choice(["I'm vegetarian", "shakahari khana"]), ("diet", "veg")),
                   (rnd.choice(plain), None)]
        picked = rnd.sample(options, rnd.randint(1, 5))
        text = rnd.choice([", ", ". "]).join(p[0] for p in picked)
        assert found(text) == {p[1] for p in picked if p[1]}, text


@pytest.mark.parametrize("text,quote", [
    ("Kuch spicy, 300 ke andar please", "300 ke andar"),
    ("dinner Under ₹1,200 for us", "Under ₹1,200"),
    ("₹३०० के अंदर कुछ मीठा", "₹३०० के अंदर"),
])
def test_quotes_are_the_users_exact_words(text, quote):
    assert [c.span for c in intent.parse(text).get("max_total")] == [quote]


def test_things_it_cannot_check_are_reported():
    assert intent.parse("veg thali, no onion no garlic").unchecked == ["onion", "garlic"]
    assert intent.parse("allergic to sesame").unchecked == ["sesame"]
    assert intent.parse("under 200 per person").unchecked == ["₹200 per person"]


@pytest.mark.parametrize("text,total", [
    ("lunch for 4, ₹200 per person", 800), ("order for 3: me, Rahul and Priya, ₹250 each", 750), ("hum 4 log, ₹200 har ek", 800),
    ("under 200 per person, we are four", 800), ("lunch for 4 under 900, 300 each", 900),           # what they said about the total wins
])
def test_a_limit_per_person_also_caps_the_whole_order(text, total):
    got = intent.parse(text)
    assert [c.value for c in got.get("max_total")] == [total] and any(u.endswith("per person") for u in got.unchecked)


@pytest.mark.parametrize("text", ["2 rolls, ₹100 each", "order for 3 dosas ₹100 each", "₹200 each", "lunch for 4, about 200 each", "food for 2, 45 min max"])
def test_an_amount_without_a_headcount_does_not(text):
    assert not intent.parse(text).get("max_total")


def test_taking_limits_back():
    assert intent.parse("peanuts are fine").releases == ["avoid_allergen:peanut"]
    assert "max_total" in intent.parse("no budget limit").releases
    assert "diet" in intent.parse("non-veg is fine").releases
    assert [(c.kind, c.value) for c in intent.parse("500 is ok").loosen] == [("max_total", 500)]


def test_long_or_odd_input_is_cheap():
    for t in ("", "   ", "🍕🍕", "under " * 4000, "300 to " * 4000, "no nuts, " * 4000, "\u0900" * 5000):
        intent.parse(t)


@pytest.mark.parametrize("text", [
    "I don't mind paying more than 400", "don't care if it goes over 500", "the one for ₹249", "I have a 300 rs coupon", "got 200 rupees cashback yesterday",
    "I reach home in 30 minutes", "order food I will reach home in 30 minutes", "eggs are no problem", "is the paneer out of stock?", "my order of 450 was cold",
    "call me 10 min before", "is paneer no longer available", "peanuts are fine", "chicken makes me happy", "I paid for 300 rs last time", "for 100 people",
    "anything over 4 stars", "I hate waiting", "my flat is 1203, tower 5", "call 9876543210", "total 3 dishes"])
def test_these_are_not_limits(text):
    assert not [c for c in intent.parse(text).constraints if c.strength == "hard"]


def test_tamil_mixed_with_english():
    """Live, 24 Dec: "enakku spicy food venum, 300 kulla, peanut vendam allergy iruku" was understood by the LLM and by nothing else."""
    for text, kind, value, said in (
            ("enakku spicy food venum, 300 kulla", "max_total", 300, "300 kulla"), ("450 ku mela poga koodadhu", "max_total", 450, "450 ku mela poga koodadhu"),
            ("peanut vendam, allergy iruku", "avoid_allergen", "peanut", "peanut vendam"), ("arai mani nerathula venum", "max_eta", 30, "arai mani nerathula"),
            ("30 minutes la varanum", "max_eta", 30, "30 minutes la"), ("naan saivam", "diet", "veg", "naan saivam")):
        assert [(c.kind, c.value, c.span) for c in intent.parse(text).constraints if c.strength == "hard"] == [(kind, value, said)], text
    for text in ("butter naan 2 venum", "8 mani ku dinner venum", "a la carte menu", "peanut ulla dish venuma"):        # bread, eight o'clock, French, "with peanuts"
        assert not intent.parse(text).constraints, text
    assert intent.parse("pizza la do").food_words == ["pizza"]                       # Hindi: bring a pizza


def test_no_such_allergy():
    for text in ("peanut allergy nahi hai", "peanut allergy illa", "mujhe peanut allergy nahi hai, chikki bhejo"):
        assert intent.parse(text).releases == ["avoid_allergen:peanut"] and not intent.parse(text).constraints, text
    assert [c.value for c in intent.parse("paneer se allergy nahi hai but doodh se hai").constraints] == ["dairy"]
