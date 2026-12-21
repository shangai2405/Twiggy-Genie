"""Search and menus, always evaluated *for a specific user* (diet, allergens,
location), so unsafe dishes are hidden by default and every result carries
an ETA to that user's address."""
import re
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.models import Dish, Restaurant, User
from app.schemas import DishOut, MenuResult, RestaurantSummary, SearchResult
from app.services import geo, rules
from app.services.errors import DomainError, not_found
from app.services.users import user_point

_STOPWORDS = {
    "a", "an", "the", "some", "something", "anything", "food", "foods", "order", "get", "me", "i", "want", "please",
    "for", "with", "without", "no", "and", "or", "of", "to", "under", "below", "within", "in", "from", "dish", "dishes",
    "meal", "nice", "good", "best", "tasty", "am", "is", "my", "item", "items", "two", "one", "free", "rs", "inr",
}


def _tokens(text: str | None) -> list[str]:
    out = []
    for t in re.findall(r"[a-z]+", (text or "").lower()):
        if t in _STOPWORDS or len(t) < 3:
            continue
        if t.endswith("s") and len(t) > 4:
            t = t[:-1]  # biryanis -> biryani, curries -> currie (still a prefix match)
        out.append(t)
    return out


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


def dish_out(dish: Dish, user: User, distance_km: float | None) -> DishOut:
    verdict = rules.check_dish(user.diet, user.allergens or [], dish.veg_type, dish.jain_friendly, dish.allergens or [])
    return DishOut(
        id=dish.id,
        name=dish.name,
        restaurant_id=dish.restaurant_id,
        veg_type=dish.veg_type,
        jain_friendly=dish.jain_friendly,
        spice_level=dish.spice_level,
        allergens=list(dish.allergens or []),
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
    tokens = _tokens(query)
    ulat, ulng = user_point(user)
    s = get_settings()

    stmt = select(Restaurant).where(Restaurant.city == city).options(selectinload(Restaurant.dishes))
    if cuisine:
        stmt = stmt.where(Restaurant.cuisine.ilike(cuisine.strip()))
    if min_rating is not None:
        stmt = stmt.where(Restaurant.rating >= min_rating)
    restaurants = db.scalars(stmt).all()

    excluded: Counter[str] = Counter()
    results: list[tuple[float, RestaurantSummary]] = []
    for rest in restaurants:
        dist = geo.haversine_km(ulat, ulng, rest.lat, rest.lng)
        open_ok, _ = can_take_orders(rest)
        matches: list[tuple[int, DishOut]] = []
        for dish in rest.dishes:
            score = _score(tokens, dish, rest)
            if score <= 0:
                continue  # not what the user asked for; not counted as "excluded"
            if not open_ok and not include_closed:
                excluded["restaurant_closed"] += 1
                continue
            if dist > s.delivery_radius_km:
                excluded["out_of_delivery_area"] += 1
                continue
            d = dish_out(dish, user, dist)
            extra_hit = [a for a in d.allergens if a in extra_allergens]
            if not include_unsafe and (not d.safe_for_you or extra_hit):
                for r in d.blocked_reasons or [f"ALLERGEN:{a}" for a in extra_hit]:
                    excluded[r.lower()] += 1
                    break
                continue
            if veg_only and d.veg_type != "veg":
                excluded["not_veg"] += 1
                continue
            if max_price is not None and d.price > max_price:
                excluded["over_max_price"] += 1
                continue
            if min_spice is not None and d.spice_level < min_spice:
                excluded["not_spicy_enough"] += 1
                continue
            if max_spice is not None and d.spice_level > max_spice:
                excluded["too_spicy"] += 1
                continue
            if max_eta_minutes is not None and (d.eta_minutes or 0) > max_eta_minutes:
                excluded["eta_too_long"] += 1
                continue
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
                f"{top}. Do not relax diet or allergen rules; tell the user and offer a safe alternative "
                "(e.g. search again without the cuisine/query filter)."
            )
        elif tokens:
            # No dish/cuisine/restaurant name contains any query word (e.g. "light healthy salad").
            # Relax ONLY the free-text query; every safety and user filter stays applied.
            relaxed = search(
                db, user, query=None, cuisine=cuisine, veg_only=veg_only, max_price=max_price,
                min_rating=min_rating, max_eta_minutes=max_eta_minutes, min_spice=min_spice,
                max_spice=max_spice, exclude_allergens=exclude_allergens, include_unsafe=include_unsafe,
                include_closed=include_closed, sort=sort, limit=limit,
            )
            if relaxed.restaurants:
                relaxed.applied_filters["query"] = query
                relaxed.applied_filters["query_relaxed"] = True
                relaxed.note = (
                    f"No dish names on Twiggy in {city} contain '{query}'. These are safe options in {city} with "
                    "your other filters still applied; pick the ones that fit what the user described "
                    "(e.g. 'light' or 'not fried' = avoid names with Fry, Pakora, Bhature, Fries) and say so."
                )
                return relaxed
            note = f"Nothing on Twiggy in {city} matches that request. Try a broader query or another cuisine."
        else:
            note = f"Nothing on Twiggy in {city} matches that request. Try a broader query or another cuisine."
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
    dist = summary.distance_km
    dishes = [dish_out(d, user, dist) for d in sorted(rest.dishes, key=lambda d: d.id)]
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
