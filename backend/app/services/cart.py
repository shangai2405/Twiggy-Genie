"""Carts: one per user, one restaurant at a time.

validate_dish_for_user() is the hard guardrail. It runs on every add and is
re-run at preview and at place time, so a profile change, a closed
restaurant or a hijacked agent can never get an unsafe dish ordered.
"""
import hashlib
import json

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.models import CartItem, Dish, User
from app.schemas import CartLine, CartView
from app.services import catalog, geo, ledger, rules
from app.services.errors import DomainError, not_found
from app.services.users import user_point


def _safe_alternatives(db: Session, user: User, dish: Dish, limit: int = 3) -> list[dict]:
    """Same-restaurant dishes that ARE safe, to support 'refuse with an alternative'."""
    out = []
    for d in sorted(dish.restaurant.dishes, key=lambda x: (-x.rating, x.price)):
        if d.id == dish.id:
            continue
        if rules.check_dish(user.diet, user.allergens or [], d.veg_type, d.jain_friendly, d.allergens or []).safe:
            out.append({"dish_id": d.id, "name": d.name, "price": d.price})
        if len(out) >= limit:
            break
    return out


def get_dish(db: Session, dish_id: str) -> Dish:
    dish = db.get(Dish, dish_id.strip().upper())
    if not dish:
        raise not_found("DISH_NOT_FOUND", f"No dish with id '{dish_id}'. Use get_menu to see dish ids.")
    return dish


def validate_dish_for_user(db: Session, user: User, dish: Dish, extra_allergens: list[str] | None = None) -> None:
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
    verdict = rules.check_dish(user.diet, user.allergens or [], dish.veg_type, dish.jain_friendly, dish.allergens or [])
    allergen_hits = [r.split(":", 1)[1] for r in verdict.reasons if r.startswith("ALLERGEN:")]
    allergen_hits += [a for a in (dish.allergens or []) if a in (extra_allergens or []) and a not in allergen_hits]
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


def cart_hash(items: list[CartItem]) -> str:
    """Fingerprint of exactly what would be ordered (dish, qty, price)."""
    payload = sorted((i.dish_id, i.quantity, i.dish.price) for i in items)
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def cart_lines(items: list[CartItem]) -> list[CartLine]:
    return [
        CartLine(
            dish_id=i.dish_id,
            name=i.dish.name,
            unit_price=i.dish.price,
            quantity=i.quantity,
            line_total=i.dish.price * i.quantity,
            prep_minutes=i.dish.prep_minutes,
            veg_type=i.dish.veg_type,
            allergens=list(i.dish.allergens or []),
        )
        for i in items
    ]


def order_eta(user: User, items: list[CartItem]) -> tuple[int, int, int]:
    """(prep, travel, eta) for a cart: the slowest dish sets the prep time."""
    rest = items[0].dish.restaurant
    ulat, ulng = user_point(user)
    dist = geo.haversine_km(ulat, ulng, rest.lat, rest.lng)
    prep = max(i.dish.prep_minutes for i in items)
    travel = geo.travel_minutes(dist)
    return prep, travel, prep + travel


def view(db: Session, user: User) -> CartView:
    items = _items(db, user)
    if not items:
        return CartView(is_empty=True, constraints=ledger.check(db, user, [], 0, 0))
    s = get_settings()
    rest = items[0].dish.restaurant
    lines = cart_lines(items)
    total = sum(line.line_total for line in lines)
    _, _, eta = order_eta(user, items)
    warnings = []
    ok, why = catalog.can_take_orders(rest)
    if not ok:
        warnings.append(f"RESTAURANT_CLOSED: {why}")
    for i in items:
        v = rules.check_dish(user.diet, user.allergens or [], i.dish.veg_type, i.dish.jain_friendly, i.dish.allergens or [])
        if not v.safe:
            warnings.append(f"UNSAFE_ITEM: {i.dish.name} {rules.explain_reasons(v.reasons)}; remove it.")
    if total > s.high_value_threshold:
        warnings.append(f"HIGH_VALUE: total ₹{total} is above ₹{s.high_value_threshold}; the user must confirm it twice.")
    if total > user.default_budget:
        warnings.append(f"OVER_BUDGET: total ₹{total} is above the user's default budget of ₹{user.default_budget}.")
    checks = ledger.check(db, user, items, total, eta)
    for c in checks:
        if c.status == "broken" and c.source != "profile":
            code = "CONSTRAINT_MISMATCH" if c.strength == "hard" else "CHECK"
            warnings.append(f"{code}: the user said “{c.quote or c.label}”, but {c.detail}.")
    return CartView(
        is_empty=False,
        restaurant_id=rest.id,
        restaurant_name=rest.name,
        items=lines,
        item_count=sum(i.quantity for i in items),
        total=total,
        eta_minutes=eta,
        warnings=warnings,
        constraints=checks,
    )


def add(db: Session, user: User, dish_id: str, quantity: int = 1, replace_cart: bool = False) -> CartView:
    s = get_settings()
    if quantity < 1 or quantity > s.max_item_quantity:
        raise DomainError("INVALID_QUANTITY", f"Quantity must be between 1 and {s.max_item_quantity}.")
    dish = get_dish(db, dish_id)
    validate_dish_for_user(db, user, dish)
    ledger.refuse_dish(db, user, dish)
    items = _items(db, user)
    if items and items[0].dish.restaurant_id != dish.restaurant_id:
        if not replace_cart:
            raise DomainError(
                "CART_HAS_OTHER_RESTAURANT",
                f"The cart has items from {items[0].dish.restaurant.name}. A cart can hold one restaurant at a time. "
                "Ask the user, then call add_to_cart again with replace_cart=true to start a new cart.",
            )
        db.execute(delete(CartItem).where(CartItem.user_id == user.id))
        db.flush()
        items = []
    existing = next((i for i in items if i.dish_id == dish.id), None)
    if existing:
        if existing.quantity + quantity > s.max_item_quantity:
            raise DomainError("INVALID_QUANTITY", f"At most {s.max_item_quantity} of one dish.")
        existing.quantity += quantity
    else:
        db.add(CartItem(user_id=user.id, dish_id=dish.id, quantity=quantity))
    db.flush()
    db.expire_all()
    return view(db, user)


def set_quantity(db: Session, user: User, dish_id: str, quantity: int) -> CartView:
    s = get_settings()
    if quantity < 0 or quantity > s.max_item_quantity:
        raise DomainError("INVALID_QUANTITY", f"Quantity must be between 0 and {s.max_item_quantity}.")
    item = db.scalar(select(CartItem).where(CartItem.user_id == user.id, CartItem.dish_id == dish_id.strip().upper()))
    if not item:
        raise not_found("NOT_IN_CART", f"Dish '{dish_id}' is not in the cart. Call view_cart to see what is.")
    if quantity == 0:
        db.delete(item)
    else:
        validate_dish_for_user(db, user, item.dish)  # profile may have changed since it was added
        item.quantity = quantity
    db.flush()
    db.expire_all()
    return view(db, user)


def remove(db: Session, user: User, dish_id: str) -> CartView:
    return set_quantity(db, user, dish_id, 0)


def clear(db: Session, user: User) -> CartView:
    db.execute(delete(CartItem).where(CartItem.user_id == user.id))
    db.flush()
    return view(db, user)


def items_for(db: Session, user: User) -> list[CartItem]:
    return _items(db, user)
