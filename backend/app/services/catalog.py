"""Search and menus, always evaluated *for a specific user* (diet, allergens,
location), so unsafe dishes are hidden by default and every result carries
an ETA to that user's address."""
import re
from collections import Counter
from functools import lru_cache

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.db import session_scope
from app.models import Dish, Restaurant, User
from app.schemas import DishOut, MenuResult, RestaurantSummary, SearchResult
from app.services import geo, ledger, rules
from app.services.errors import DomainError, not_found
from app.services.users import user_point

_STOPWORDS = {
    "a", "an", "the", "some", "something", "anything", "food", "foods", "order", "get", "me", "i", "want", "please",
    "for", "with", "without", "no", "and", "or", "of", "to", "under", "below", "within", "in", "from", "dish", "dishes",
    "meal", "nice", "good", "best", "tasty", "am", "is", "my", "item", "items", "two", "one", "free", "rs", "inr",
    # words agents put in the query that no dish is named after; they'd turn a plain search into "nothing found"
    "breakfast", "lunch", "dinner", "snack", "snacks", "supper", "vegetarian", "jain", "vegan", "dairy", "gluten", "light", "spicy",
    "any", "option", "options", "thing", "things", "stuff", "kind",
}
_NONVEG_RE = re.compile(r"\bnon[\s-]*veg(?:etarians?|gies?)?\b|\bmeats?\b", re.I)
_VEG_RE = re.compile(r"\b(?:pure\s+)?veg(?:etarian|gie)?\b", re.I)


def tokens(text: str | None) -> list[str]:
    out = []
    for t in re.findall(r"[a-z]+", (text or "").lower()):
        if t in _STOPWORDS or len(t) < 3:
            continue
        if t.endswith("s") and len(t) > 4:
            t = t[:-1]  # biryanis -> biryani, curries -> currie (still a prefix match)
        out.append(t)
    return out


# Foods people ask for that aren't on Twiggy at all, so "is it a food word?" can't be answered from the menu alone.
_OTHER_FOODS = ("pizza burger pasta sushi momo sandwich shawarma taco fries soup coffee tea chai juice coke cola naan roti bread "
                "chips popcorn pav vadapav poha maggi ramen waffle pancake croissant steak kebab").split()


@lru_cache(maxsize=1)
def food_words() -> str:
    """Every word that names a food, on a menu here or not."""
    with session_scope() as db:
        words = " ".join([*db.scalars(select(Dish.name).distinct()), *db.scalars(select(Restaurant.cuisine).distinct()), *_OTHER_FOODS])
    return re.sub(r"\(.*?\)|\bstreet\b", "", words.lower())    # "(Large)", "(Special)" and "Street Food" don't name a food


@lru_cache(maxsize=1)
def cuisines() -> dict[str, str]:
    """Restaurant id -> cuisine"""
    with session_scope() as db:
        return {rid: cuisine for rid, cuisine in db.execute(select(Restaurant.id, Restaurant.cuisine))}


def kind_of(text: str | None) -> tuple[str | None, list[str]]:
    """(kind of food, words of its name). "Non veg" is a kind, and nothing on a menu is called that: searching for it found Veg Manchurian.
    "non veg biryani" -> nonveg, [biryani]; "any veg dish" -> veg, []; but "veg biryani" is a name."""
    text = text or ""
    if (rest := _NONVEG_RE.sub(" ", text)) != text:
        return "nonveg", tokens(rest)
    if (rest := _VEG_RE.sub(" ", text)) != text and not tokens(rest):
        return "veg", []
    return None, tokens(text)


def _score(tokens: list[str], dish: Dish, rest: Restaurant) -> int:
    if not tokens:
        return 1
    name, cuisine, rname = dish.name.lower(), rest.cuisine.lower(), rest.name.lower()
    score = 0
    for t in tokens:
        if t in name:
            score += 3
        if t in cuisine:
            score += 2
        if t in rname:
            score += 1
    return score


def covers(tokens: list[str], dish: Dish, rest: Restaurant) -> bool:
    """Every word of the query is in the dish or cuisine name, or the query is the restaurant's name."""
    food, rname = f"{dish.name} {rest.cuisine}".lower(), rest.name.lower()
    return all(t in food for t in tokens) or all(t in rname for t in tokens)


def _called(tokens: list[str], dish: Dish | DishOut) -> bool:
    return all(t in dish.name.lower() for t in tokens)


def dish_out(dish: Dish, user: User, distance_km: float | None) -> DishOut:
    verdict = rules.check_dish(user.diet, user.allergens or [], dish.veg_type, dish.jain_friendly, dish.allergens)
    return DishOut(
        id=dish.id,
        name=dish.name,
        restaurant_id=dish.restaurant_id,
        veg_type=dish.veg_type,
        jain_friendly=dish.jain_friendly,
        spice_level=dish.spice_level,
        allergens=rules.listed(dish.allergens),
        price=dish.price,
        prep_minutes=dish.prep_minutes,
        rating=dish.rating,
        eta_minutes=geo.eta_minutes(dish.prep_minutes, distance_km) if distance_km is not None else None,
        safe_for_you=verdict.safe,
        blocked_reasons=list(verdict.reasons),
    )


def restaurant_summary(rest: Restaurant, user: User) -> RestaurantSummary:
    ulat, ulng = user_point(user)
    dist = geo.haversine_km(ulat, ulng, rest.lat, rest.lng)
    return RestaurantSummary(
        id=rest.id,
        name=rest.name,
        city=rest.city,
        cuisine=rest.cuisine,
        rating=rest.rating,
        is_open=rest.is_open,
        open_now=geo.open_now(rest.open_hours),
        open_hours=rest.open_hours,
        price_band=rest.price_band,
        distance_km=round(dist, 1),
        travel_minutes=geo.travel_minutes(dist),
        merchant_description=rest.description_safe,
        description_flagged=rest.injection_flagged,
    )


def can_take_orders(rest: Restaurant) -> tuple[bool, str]:
    if not rest.is_open:
        return False, f"{rest.name} is closed and not taking orders right now."
    if get_settings().enforce_open_hours and not geo.open_now(rest.open_hours):
        return False, f"{rest.name} is outside its opening hours ({rest.open_hours} IST)."
    return True, ""


def _tighter(a: int | None, b: int | None) -> int | None:
    return min(x for x in (a, b) if x is not None) if (a, b) != (None, None) else None


def _words_note(words: list) -> str:
    if not words:
        return ""
    said = ", ".join(f"“{c.span}”" if c.span else ledger.label(c.kind, c.value) for c in words)
    return f" Limits from the user's own words are applied: {said}. For a new request, pass its words as user_request."


def _cuisine_hint(db: Session, city: str, cuisine: str | None) -> str:
    """Not every city has every cuisine (Pune has no Biryani place), so say which ones this city has."""
    have = sorted(set(db.scalars(select(Restaurant.cuisine).where(Restaurant.city == city))))
    if cuisine and cuisine.strip().lower() not in {c.lower() for c in have}:
        return f"There are no {cuisine} restaurants in {city}; cuisines here: {', '.join(have)}. Search by dish name instead."
    return "Try a broader query or another cuisine."


def _closest_note(misses: list[tuple[float, DishOut, Restaurant]]) -> str:
    """What only just misses the price or the time, so that "nothing under ₹150" can go on with "the cheapest is ₹160"."""
    if not misses:
        return ""
    _, d, rest = min(misses, key=lambda m: (m[0], -m[1].rating))
    return f" The closest one that is safe for them: {d.name}, ₹{d.price}, {d.eta_minutes} min, from {rest.name}. It is past their limit, so don't add it: say so, and ask."


def search(
    db: Session,
    user: User,
    query: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    exclude_allergens: list[str] | None = None,
    include_unsafe: bool = False,
    include_closed: bool = False,
    sort: str = "relevance",
    limit: int = 8,
) -> SearchResult:
    city = user.city
    try:
        extra_allergens = rules.normalize_allergens(exclude_allergens)
    except ValueError as e:
        raise DomainError("INVALID_ALLERGEN", str(e)) from e
    limit = max(1, min(limit, 20))
    # Limits from the user's own words apply whether or not the agent passed them on.
    words = [c for c in ledger.in_force(db, user) if c.strength == "hard"]
    max_price = _tighter(max_price, ledger.lowest(words, "max_total", "max_item_price"))
    max_eta_minutes = _tighter(max_eta_minutes, ledger.lowest(words, "max_eta"))
    kind, query_words = kind_of(query)
    ulat, ulng = user_point(user)
    s = get_settings()

    stmt = select(Restaurant).where(Restaurant.city == city).options(selectinload(Restaurant.dishes))
    if cuisine:
        stmt = stmt.where(func.lower(Restaurant.cuisine) == cuisine.strip().lower())
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= min_rating)
    restaurants = db.scalars(stmt).all()

    excluded: Counter[str] = Counter()
    results: list[tuple[float, RestaurantSummary]] = []
    exact = {"exists": False, "offered": False, "named": False}    # dishes matching the whole query, not just a word of it
    misses: list[tuple[float, DishOut, Restaurant]] = []      # only the price or the time is wrong: by how much, what, where
    for rest in restaurants:
        dist = geo.haversine_km(ulat, ulng, rest.lat, rest.lng)
        open_ok, _ = can_take_orders(rest)
        matches: list[tuple[int, DishOut]] = []
        for dish in rest.dishes:
            if kind and dish.veg_type != kind:
                continue
            score = _score(query_words, dish, rest)
            if score <= 0:
                continue  # not what the user asked for; not counted as "excluded"
            full = covers(query_words, dish, rest)
            exact["exists"] |= full
            exact["named"] |= _called(query_words, dish)
            if not open_ok and not include_closed:
                excluded["restaurant_closed"] += 1
                continue
            if dist > s.delivery_radius_km:
                excluded["out_of_delivery_area"] += 1
                continue
            d = dish_out(dish, user, dist)
            extra_hit = [a for a in extra_allergens if rules.contains(d.allergens, a)]
            if not include_unsafe and (not d.safe_for_you or extra_hit):
                for r in d.blocked_reasons or [f"ALLERGEN:{a}" for a in extra_hit]:
                    excluded[r.lower()] += 1
                    break
                continue
            conflicts = [] if include_unsafe else ledger.dish_conflicts(words, dish)
            if conflicts:
                excluded[conflicts[0]] += 1
                continue
            wrong = [why for why, is_wrong in (
                ("not_veg", veg_only and d.veg_type != "veg"),
                ("over_max_price", max_price is not None and d.price > max_price),
                ("not_spicy_enough", min_spice is not None and d.spice_level < min_spice),
                ("too_spicy", max_spice is not None and d.spice_level > max_spice),
                ("eta_too_long", max_eta_minutes is not None and (d.eta_minutes or 0) > max_eta_minutes),
            ) if is_wrong]
            if wrong:
                excluded[wrong[0]] += 1
                if set(wrong) <= {"over_max_price", "eta_too_long"}:
                    misses.append((max(d.price / (max_price or d.price), (d.eta_minutes or 0) / (max_eta_minutes or d.eta_minutes or 1)), d, rest))
                continue
            exact["offered"] |= full
            matches.append((score, d))
        if not matches:
            continue
        matches.sort(key=lambda m: (-m[0], -m[1].rating, m[1].price))
        summary = restaurant_summary(rest, user)
        summary.matching_count = len(matches)
        summary.matching_dishes = [m[1] for m in matches[:3]]
        summary.eta_minutes = min(m[1].eta_minutes or 0 for m in matches)
        best_score = matches[0][0]
        key = {
            "eta": summary.eta_minutes,
            "rating": -rest.rating,
            "price": min(m[1].price for m in matches),
        }.get(sort, -(best_score * 10 + rest.rating))
        results.append((key, summary))

    results.sort(key=lambda r: r[0])
    out = [r[1] for r in results[:limit]]
    note = ""
    if not out:
        if excluded:
            top = ", ".join(f"{k} ({v})" for k, v in excluded.most_common(4))
            note = (
                "No dishes match all constraints. Matching dishes were excluded for: "
                f"{top}. Do not relax diet or allergen rules; tell the user"
                + (" and offer a safe alternative (e.g. search again without the cuisine/query filter)." if query_words or cuisine
                   else ". That was every dish in the city, so searching again won't help.")
                + _closest_note([m for m in misses if not exact["named"] or _called(query_words, m[1])])       # for "biryani", not a chaat from Biryani Hub
            )
        elif query_words:
            # No dish/cuisine/restaurant name contains any query word (e.g. "light healthy salad").
            # Relax ONLY the free-text query; every safety and user filter stays applied.
            relaxed = search(
                db, user, query={"nonveg": "non veg", "veg": "veg"}.get(kind), cuisine=cuisine, veg_only=veg_only, max_price=max_price,
                min_rating=min_rating, max_eta_minutes=max_eta_minutes, min_spice=min_spice,
                max_spice=max_spice, exclude_allergens=exclude_allergens, include_unsafe=include_unsafe,
                include_closed=include_closed, sort=sort, limit=limit,
            )
            relaxed.applied_filters |= {"query": query, "query_relaxed": True}
            gone = f"'{query}' matches no dish, cuisine or restaurant name in {city}."
            if relaxed.restaurants:
                relaxed.note = (f"{gone} These are other options that pass every filter. If the user asked for '{query}' by name, "
                                "tell them it isn't available before suggesting one of these.") + _words_note(words)
            else:
                relaxed.note = f"{gone} Without that word: {relaxed.note}"
            return relaxed
        else:
            note = f"Nothing in {city} matches. {_cuisine_hint(db, city, cuisine)}"
    elif not exact["offered"]:
        why = ("the ones there are can't be offered to this user (see excluded_dish_counts)" if exact["exists"] else "nothing here has that name")
        note = (f"These match only part of '{query}': {why}. If the user asked for it by name, searching again won't help; "
                "tell them, and suggest one of these.")
    note = (note + _words_note(words)).strip()
    return SearchResult(
        restaurants=out,
        total_restaurants=len(results),
        city=city,
        applied_filters={
            k: v
            for k, v in dict(
                query=query, cuisine=cuisine, veg_only=veg_only or None, max_price=max_price, min_rating=min_rating,
                max_eta_minutes=max_eta_minutes, min_spice=min_spice, max_spice=max_spice,
                exclude_allergens=extra_allergens or None, profile_diet=user.diet,
                profile_allergens=list(user.allergens or []) or None, sort=sort,
            ).items()
            if v is not None
        },
        excluded_dish_counts=dict(excluded),
        note=note,
    )


def get_restaurant(db: Session, restaurant_id: str) -> Restaurant:
    rest = db.get(Restaurant, restaurant_id.strip().upper())
    if not rest:
        raise not_found("RESTAURANT_NOT_FOUND", f"No restaurant with id '{restaurant_id}'. Use search_restaurants to find ids.")
    return rest


def menu(db: Session, user: User, restaurant_id: str, include_unsafe: bool = False) -> MenuResult:
    rest = get_restaurant(db, restaurant_id)
    summary = restaurant_summary(rest, user)
    dist = geo.haversine_km(*user_point(user), rest.lat, rest.lng)       # not the rounded one: that was a minute off now and then
    rows = sorted(rest.dishes, key=lambda d: d.id)
    dishes = [dish_out(d, user, dist) for d in rows]
    # Allergies and diet from the user's words hide dishes the same way the profile does.
    words = [c for c in ledger.in_force(db, user) if c.kind in ("avoid_allergen", "diet")]
    for d, row in zip(dishes, rows, strict=True):
        if conflicts := ledger.dish_conflicts(words, row):
            d.safe_for_you = False
            d.blocked_reasons += [f"USER_SAID:{c}" for c in conflicts]
    safe = [d for d in dishes if d.safe_for_you]
    unsafe = [d for d in dishes if not d.safe_for_you]
    shown = safe + (unsafe if include_unsafe else [])
    summary.matching_count = len(safe)
    summary.eta_minutes = min((d.eta_minutes or 0 for d in safe), default=None)
    notes = []
    ok, why = can_take_orders(rest)
    if not ok:
        notes.append(why)
    if dist > get_settings().delivery_radius_km:
        notes.append(f"{rest.name} is in {rest.city}, outside your delivery area ({user.city}).")
    if unsafe and not include_unsafe:
        notes.append(f"{len(unsafe)} dishes hidden because they conflict with your diet or allergens.")
    if not safe:
        notes.append("No dish here is safe for this user's diet/allergens; suggest another restaurant.")
    return MenuResult(restaurant=summary, dishes=shown, hidden_unsafe_count=0 if include_unsafe else len(unsafe), note=" ".join(notes))
