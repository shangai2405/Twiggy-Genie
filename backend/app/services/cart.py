"""Carts: one per user, from one restaurant, or two when the user agrees to the extra fare.

validate_dish_for_user() is the hard guardrail. It runs on every add and is
re-run at preview and at place time, so a profile change, a closed
restaurant or a hijacked agent can never get an unsafe dish ordered.
"""
import hashlib
import json

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.models import CartItem, Dish, OrderPlan, Restaurant, User
from app.schemas import CartLine, CartView, RestaurantRef
from app.services import catalog, geo, ledger, planner, rules
from app.services.errors import DomainError, not_found
from app.services.users import lock, user_point


def _safe_alternatives(db: Session, user: User, dish: Dish, limit: int = 3) -> list[dict]:
    """Same-restaurant dishes that ARE safe, to support 'refuse with an alternative'."""
    out = []
    for d in sorted(dish.restaurant.dishes, key=lambda x: (-x.rating, x.price)):
        if d.id == dish.id:
            continue
        if rules.check_dish(user.diet, user.allergens or [], d.veg_type, d.jain_friendly, d.allergens).safe:
            out.append({"dish_id": d.id, "name": d.name, "price": d.price})
        if len(out) >= limit:
            break
    return out


def get_dish(db: Session, dish_id: str) -> Dish:
    dish = db.get(Dish, dish_id.strip().upper())
    if not dish:
        raise not_found("DISH_NOT_FOUND", f"No dish with id '{dish_id}'. Use get_menu to see dish ids.")
    return dish


def validate_dish_for_user(db: Session, user: User, dish: Dish, extra_allergens: list[str] | None = None,
                           eaters: list[dict] | None = None) -> None:
    """`eaters`: in a group order, the people this dish is for; their limits then apply instead of the user's diet."""
    rest = dish.restaurant
    ok, why = catalog.can_take_orders(rest)
    if not ok:
        raise DomainError("RESTAURANT_CLOSED", why, {"restaurant_id": rest.id})
    ulat, ulng = user_point(user)
    dist = geo.haversine_km(ulat, ulng, rest.lat, rest.lng)
    if dist > get_settings().delivery_radius_km:
        raise DomainError(
            "OUT_OF_DELIVERY_AREA",
            f"{rest.name} is in {rest.city} ({dist:.0f} km away); it can't deliver to your address in {user.city}.",
        )
    if eaters:
        if bad := planner.conflicts(user, eaters, dish):
            code = "ALLERGEN_CONFLICT" if any("contains" in b for b in bad) else "DIET_CONFLICT"
            raise DomainError(code, f"'{dish.name}' isn't right for this group ({'; '.join(bad)}). It was NOT added.",
                              {"dish_id": dish.id, "for": [p["name"] for p in eaters]})
        verdict = rules.check_dish("nonveg", user.allergens or [], dish.veg_type, dish.jain_friendly, dish.allergens)
    else:
        verdict = rules.check_dish(user.diet, user.allergens or [], dish.veg_type, dish.jain_friendly, dish.allergens)
    allergen_hits = [r.split(":", 1)[1] for r in verdict.reasons if r.startswith("ALLERGEN:")]
    allergen_hits += [a for a in rules.listed(dish.allergens) if extra_allergens and a in [*extra_allergens, rules.UNKNOWN] and a not in allergen_hits]
    if rules.UNKNOWN in allergen_hits:
        raise DomainError(
            "ALLERGEN_CONFLICT",
            f"The menu doesn't say which allergens '{dish.name}' contains, and the user has to avoid some. It was NOT added. Offer a safe alternative instead.",
            {"dish_id": dish.id, "allergens": allergen_hits, "safe_alternatives_here": _safe_alternatives(db, user, dish)},
        )
    if allergen_hits:
        raise DomainError(
            "ALLERGEN_CONFLICT",
            f"'{dish.name}' contains {', '.join(a.replace('_', ' ') for a in allergen_hits)}, which the user must avoid. "
            "It was NOT added. Offer a safe alternative instead.",
            {"dish_id": dish.id, "allergens": allergen_hits, "safe_alternatives_here": _safe_alternatives(db, user, dish)},
        )
    if any(r.startswith("DIET:") for r in verdict.reasons):
        raise DomainError(
            "DIET_CONFLICT",
            f"'{dish.name}' is {dish.veg_type}{' and not Jain-friendly' if user.diet == 'jain' else ''}; "
            f"the user follows a {user.diet} diet. It was NOT added.",
            {"dish_id": dish.id, "safe_alternatives_here": _safe_alternatives(db, user, dish)},
        )


def _items(db: Session, user: User) -> list[CartItem]:
    return list(
        db.scalars(
            select(CartItem)
            .where(CartItem.user_id == user.id)
            .options(selectinload(CartItem.dish).selectinload(Dish.restaurant))
            .order_by(CartItem.added_at, CartItem.id)
        )
    )


def cart_hash(items: list[CartItem], group: OrderPlan | None = None) -> str:
    """Fingerprint of exactly what would be ordered (dish, qty, price), and in a group order for whom."""
    payload = sorted((i.dish_id, i.quantity, i.dish.price) for i in items)
    if group:
        payload = [payload, sorted((d, sorted(who.items())) for d, who in (group.assigned or {}).items()), group.people]
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def restaurants_of(items: list[CartItem]) -> list[Restaurant]:
    return list({i.dish.restaurant_id: i.dish.restaurant for i in items}.values())


def money(items: list[CartItem]) -> tuple[int, int]:
    """(total, extra fare in it)"""
    fee = planner.extra_fee(len(restaurants_of(items)))
    return sum(i.dish.price * i.quantity for i in items) + fee, fee


def eaters_of(group: OrderPlan | None, dish_id: str) -> list[dict] | None:
    return planner.people_for(group, dish_id) if group else None


def cart_lines(items: list[CartItem], group: OrderPlan | None = None) -> list[CartLine]:
    two = len(restaurants_of(items)) > 1
    return [
        CartLine(
            dish_id=i.dish_id,
            name=i.dish.name,
            unit_price=i.dish.price,
            quantity=i.quantity,
            line_total=i.dish.price * i.quantity,
            prep_minutes=i.dish.prep_minutes,
            veg_type=i.dish.veg_type,
            allergens=rules.listed(i.dish.allergens),
            restaurant_name=i.dish.restaurant.name if two else "",
            for_people=list(planner.shares(group, i.dish_id)),
        )
        for i in items
    ]


def order_eta(user: User, items: list[CartItem]) -> tuple[int, int, int]:
    """(until everything is picked up, the last stretch, eta). With one restaurant: the slowest dish, then the ride."""
    eta, stops = planner.trip(user, [i.dish for i in items])
    return stops[-1]["pickup"], eta - stops[-1]["pickup"], eta


def kept(db: Session, user: User, wants: list, instead_of: list[str]) -> list[tuple[Dish, int, str | None, bool]]:
    """What stays in the cart when `wants` are added to it: (dish, quantity, person, picked by us).
    A dish we picked for someone makes way for what they ask for now; a dish they named stays."""
    items, plan, group = _items(db, user), planner.active(db, user), planner.group(db, user)
    gone = {d.strip().upper() for d in instead_of}
    known = {p["name"].lower(): p["name"] for p in group.people} if group else {}
    asking = {known.get(planner.who_is(user, w.for_person)) if w.for_person else None for w in wants}
    ours = {(line["dish_id"], line.get("for_person")) for line in (plan.options[plan.chosen - 1]["items"] if plan else []) if line.get("picked")}
    out = []
    for i in items:
        if i.dish_id in gone:
            continue
        who = planner.shares(group, i.dish_id)
        for name, quantity in [*who.items(), (None, i.quantity - sum(who.values()))]:
            if quantity > 0 and not (name in asking and (i.dish_id, name) in ours):
                out.append((i.dish, quantity, name, (i.dish_id, name) in ours))
    return out


def view(db: Session, user: User) -> CartView:
    items = _items(db, user)
    if not items:
        return CartView(is_empty=True, constraints=ledger.check(db, user, [], 0, 0))
    s = get_settings()
    group = planner.group(db, user)
    rests = restaurants_of(items)
    lines = cart_lines(items, group)
    total, fee = money(items)
    _, _, eta = order_eta(user, items)
    warnings = []
    for rest in rests:
        ok, why = catalog.can_take_orders(rest)
        if not ok:
            warnings.append(f"RESTAURANT_CLOSED: {why}")
    owner = {"name": "You", "diet": user.diet, "allergens": []}
    for i in items:
        if bad := planner.conflicts(user, eaters_of(group, i.dish_id) or [owner], i.dish):
            warnings.append(f"UNSAFE_ITEM: {i.dish.name} ({'; '.join(bad) if group else bad[0].split(': ', 1)[1]}); remove it.")
    if total > s.high_value_threshold:
        warnings.append(f"HIGH_VALUE: total ₹{total} is above ₹{s.high_value_threshold}; the user must confirm it twice.")
    if total > user.default_budget:
        warnings.append(f"OVER_BUDGET: total ₹{total} is above the user's default budget of ₹{user.default_budget}.")
    checks = ledger.check(db, user, items, total, eta)
    for c in checks:
        if c.status == "broken" and c.source != "profile":
            code = "CONSTRAINT_MISMATCH" if c.strength == "hard" else "CHECK"
            warnings.append(f"{code}: {f'the user said “{c.quote}”' if c.quote else f'the limit is {c.label}'}, but {c.detail}.")
    return CartView(
        is_empty=False,
        restaurant_id=rests[0].id,
        restaurant_name=" and ".join(r.name for r in rests),
        restaurants=[RestaurantRef(id=r.id, name=r.name) for r in rests],
        items=lines,
        item_count=sum(i.quantity for i in items),
        total=total,
        extra_fee=fee,
        people=planner.people_view(group, items) if group else [],
        eta_minutes=eta,
        warnings=warnings,
        constraints=checks,
    )


def _make_way(db: Session, user: User, group: OrderPlan | None, who: dict | None) -> None:
    """"This instead": the whole cart goes, whichever restaurant it is from. Said about one person in a group, only that person's dishes go."""
    for item in _items(db, user):
        gone = planner.unassign(group, item.dish_id, who["name"]) if who else item.quantity
        if gone < item.quantity:
            item.quantity -= gone
        else:
            db.delete(item)
    db.flush()


def add(db: Session, user: User, dish_id: str, quantity: int = 1, replace_cart: bool = False,
        second_restaurant: bool = False, for_person: str | None = None) -> CartView:
    s = get_settings()
    if quantity < 1 or quantity > s.max_item_quantity:
        raise DomainError("INVALID_QUANTITY", f"Quantity must be between 1 and {s.max_item_quantity}.")
    lock(db, user)
    dish = get_dish(db, dish_id)
    if replace_cart and not for_person:
        planner.close(db, user)                    # a new cart is a new order, for the user again
    group = planner.group(db, user)
    if for_person and not group:
        raise DomainError("NO_GROUP_ORDER", "for_person needs a group order. Call plan_order with the people and their limits first.")
    who = planner.person(group, user, for_person) if for_person else None
    already = eaters_of(group, dish.id) if group and planner.shares(group, dish.id) else []
    validate_dish_for_user(db, user, dish, eaters=[who, *already] if who else (list(group.people) if group else None))
    ledger.refuse_dish(db, user, dish)
    if replace_cart:
        _make_way(db, user, group, who)
    items = _items(db, user)
    rests = restaurants_of(items)
    if items and dish.restaurant_id not in {r.id for r in rests}:
        if second_restaurant:
            if len(rests) >= s.max_restaurants_per_order:
                raise DomainError("TOO_MANY_RESTAURANTS", f"One order can use at most {s.max_restaurants_per_order} restaurants.")
        else:
            raise DomainError(
                "CART_HAS_OTHER_RESTAURANT",
                f"The cart has items from {' and '.join(r.name for r in rests)}. Go by what the user said, without asking them first. If they want this instead: "
                "add_to_cart again with replace_cart=true."
                + (f" If they want it as well: with second_restaurant=true, one delivery for ₹{s.extra_restaurant_fee} extra. The preview shows that, and they decide there."
                   if len(rests) < s.max_restaurants_per_order else f" An order can't use more than {s.max_restaurants_per_order} restaurants."),
            )
    existing = next((i for i in items if i.dish_id == dish.id), None)
    if existing:
        if existing.quantity + quantity > s.max_item_quantity:
            raise DomainError("INVALID_QUANTITY", f"At most {s.max_item_quantity} of one dish.")
        existing.quantity += quantity
    else:
        db.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=quantity))
    if who:
        planner.assign(group, dish.id, who["name"], quantity)
    planner.touch(group)
    db.flush()
    db.expire_all()
    return view(db, user)


def fill(db: Session, user: User, plan_id: str | None, option: int = 1) -> CartView:
    """Replace the cart with one option of a plan. Every dish is checked again on the way in."""
    lock(db, user)
    db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    row, chosen = planner.choose(db, user, plan_id, option)
    group = row if row.people else None
    amounts: dict[str, int] = {}
    for line in chosen.items:
        amounts[line.dish_id] = amounts.get(line.dish_id, 0) + line.quantity
        if group and line.for_person:
            planner.assign(row, line.dish_id, line.for_person, line.quantity)
    for dish_id, quantity in amounts.items():
        validate_dish_for_user(db, user, get_dish(db, dish_id), eaters=eaters_of(group, dish_id))
        db.add(CartItem(user_id=user.id, dish_id=dish_id, quantity=min(quantity, get_settings().max_item_quantity)))
    db.flush()
    db.expire_all()
    return view(db, user)


def set_quantity(db: Session, user: User, dish_id: str, quantity: int) -> CartView:
    s = get_settings()
    if quantity < 0 or quantity > s.max_item_quantity:
        raise DomainError("INVALID_QUANTITY", f"Quantity must be between 0 and {s.max_item_quantity}.")
    lock(db, user)
    item = db.scalar(select(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish_id.strip().upper()))
    if not item:
        raise not_found("NOT_IN_CART", f"Dish '{dish_id}' is not in the cart. Call view_cart to see what is.")
    group = planner.group(db, user)
    if quantity == 0:
        db.delete(item)
    else:
        validate_dish_for_user(db, user, item.dish, eaters=eaters_of(group, item.dish_id))  # profile may have changed since it was added
        item.quantity = quantity
    planner.trim(group, item.dish_id, quantity)
    planner.touch(group)
    db.flush()
    db.expire_all()
    return view(db, user)


def remove(db: Session, user: User, dish_id: str) -> CartView:
    return set_quantity(db, user, dish_id, 0)


def clear(db: Session, user: User) -> CartView:
    lock(db, user)
    planner.close(db, user)
    db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    db.flush()
    return view(db, user)


def items_for(db: Session, user: User) -> list[CartItem]:
    return _items(db, user)
