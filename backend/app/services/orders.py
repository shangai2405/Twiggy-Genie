"""Preview → place → track → cancel.

The confirmation id is the heart of the safety design: place_order can only
turn a *previewed, unchanged, unexpired, unused* cart into an order, and
only for the user who previewed it. That rule lives here, in code, so no
prompt (or prompt injection) can talk an agent past it.
"""
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.models import CartItem, Dish, Order, OrderConfirmation, OrderItem, OrderPlan, Restaurant, User
from app.schemas import AckRequirement, Address, CartLine, KitchenStep, KitchenView, OrderList, OrderOut, OrderRef, PersonView, PreviewResult, RestaurantRef, TimelineStep
from app.services import cart as cart_svc
from app.services import ledger, planner, rules
from app.services.errors import DomainError, not_found
from app.services.users import lock, user_address

CANCELLABLE = ("PLACED", "ACCEPTED")
FINAL = ("DELIVERED", "CANCELLED")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; everything we store is UTC."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# ---------------------------------------------------------------- preview
def required_acks(user: User, total: int, items: list[CartItem], group: OrderPlan | None) -> list[AckRequirement]:
    s = get_settings()
    acks = []
    # The agent says who is eating. If it made up a guest, meat could be ordered on a vegetarian's account with an ordinary yes.
    if others := [i for i in items if group and not rules.diet_allows(user.diet, i.dish.veg_type, i.dish.jain_friendly)]:
        named = [f"{i.dish.name} (for {' and '.join(planner.shares(group, i.dish_id)) or 'everyone'})" for i in others]
        acks.append(AckRequirement(
            code=rules.ACK_DIET, dishes=[i.dish.name for i in others],
            message=f"Outside this account's own {user.diet} diet: {', '.join(named)}. Tell the user that, and ask them to confirm it.",
        ))
    if total > s.high_value_threshold:
        acks.append(AckRequirement(
            code=rules.ACK_HIGH_VALUE,
            message=f"Total ₹{total} is above ₹{s.high_value_threshold}. Ask the user to explicitly confirm this amount again.",
        ))
    if total > user.default_budget:
        acks.append(AckRequirement(
            code=rules.ACK_OVER_BUDGET,
            message=f"Total ₹{total} is above the user's default budget of ₹{user.default_budget}. Ask before going over budget.",
        ))
    return acks


def preview(
    db: Session,
    user: User,
    max_total: int | None = None,
    max_eta_minutes: int | None = None,
    avoid_allergens: list[str] | None = None,
    override_constraints: bool = False,
) -> PreviewResult:
    s = get_settings()
    lock(db, user)
    items = cart_svc.items_for(db, user)
    if not items:
        raise DomainError("CART_EMPTY", "The cart is empty. Add dishes with add_to_cart first.")
    try:
        extra = rules.normalize_allergens(avoid_allergens)
    except ValueError as e:
        raise DomainError("INVALID_ALLERGEN", str(e)) from e
    group = planner.group(db, user)
    planner.touch(group)
    for item in items:  # re-check every guardrail at preview time
        cart_svc.validate_dish_for_user(db, user, item.dish, extra_allergens=extra, eaters=cart_svc.eaters_of(group, item.dish_id))
    lines = cart_svc.cart_lines(items, group)
    total, fee = cart_svc.money(items)
    prep, travel, eta = cart_svc.order_eta(user, items)
    if max_total is not None and total > max_total:
        raise DomainError(
            "BUDGET_EXCEEDED",
            f"The cart total ₹{total} is above the user's limit of ₹{max_total} for this order. "
            "Remove or swap items; do not preview until it fits.",
            {"total": total, "max_total": max_total},
        )
    if max_eta_minutes is not None and eta > max_eta_minutes:
        raise DomainError(
            "ETA_EXCEEDED",
            f"This order would take about {eta} min, more than the user's {max_eta_minutes} min limit.",
            {"eta_minutes": eta, "max_eta_minutes": max_eta_minutes},
        )
    # The checks above trust what the agent passed. This one reads the user's own words.
    entry = ledger.active(db, user)
    ledger.touch(entry)
    checks = ledger.check(db, user, items, total, eta, entry)
    bad = ledger.broken(checks)
    if bad and not (override_constraints and all(c.can_override for c in bad)):
        raise ledger.mismatch_error(bad)
    rests = cart_svc.restaurants_of(items)
    people = planner.people_view(group, items) if group else []
    addr = user_address(user)
    acks = required_acks(user, total, items, group)
    if bad:
        acks.insert(0, AckRequirement(code=rules.ACK_CONSTRAINT, message=ledger.override_message(bad)))
    now = utcnow()
    conf = OrderConfirmation(
        id="cnf_" + secrets.token_urlsafe(18),
        user_id=user.id,
        restaurant_id=rests[0].id,
        cart_hash=cart_svc.cart_hash(items, group),
        items=[line.model_dump() for line in lines],
        total=total,
        eta_minutes=eta,
        address_snapshot=addr.model_dump(),
        required_acks=[a.code for a in acks],
        constraints={"max_total": max_total, "max_eta_minutes": max_eta_minutes, "avoid_allergens": extra,
                     "prep_minutes": prep, "travel_minutes": travel, "extra_fee": fee, "people": [p.model_dump() for p in people],
                     "stops": planner.trip(user, [i.dish for i in items])[1],
                     # what the user asked for and what was checked, kept with the order they approved
                     "ledger_id": entry.id if entry else None,
                     "checked": [c.model_dump(include={"kind", "value", "quote", "source", "status"}) for c in checks],
                     "overridden": [[c.kind, c.value] for c in bad],
                     "override_message": ledger.override_message(bad) if bad else ""},
        created_at=now,
        expires_at=now + timedelta(seconds=s.confirmation_ttl_seconds),
    )
    db.add(conf)
    db.flush()
    ack_text = (
        " This order ALSO needs the user's explicit re-confirmation for: "
        + "; ".join(a.message for a in acks)
        + " Pass the confirmed codes in place_order(acknowledgements=[...])."
        if acks else ""
    )
    return PreviewResult(
        confirmation_id=conf.id,
        expires_at=conf.expires_at,
        expires_in_seconds=s.confirmation_ttl_seconds,
        restaurant_id=rests[0].id,
        restaurant_name=" and ".join(r.name for r in rests),
        restaurants=[RestaurantRef(id=r.id, name=r.name) for r in rests],
        items=lines,
        total=total,
        extra_fee=fee,
        people=people,
        eta_minutes=eta,
        deliver_to=addr,
        required_acknowledgements=acks,
        constraints=checks,
        instructions=(
            f"Show this exact preview (items{', who gets what' if people else ''}{f', the ₹{fee} extra fare for two restaurants' if fee else ''}, total, ETA, address) to the user and wait for an explicit 'yes' "
            "in their next message before calling place_order with this confirmation_id. "
            f"It expires in {s.confirmation_ttl_seconds // 60} minutes and is invalidated if the cart changes." + ack_text
        ),
    )


# ---------------------------------------------------------------- place
def place(db: Session, user: User, confirmation_id: str, acknowledgements: list[str] | None = None) -> OrderOut:
    lock(db, user)
    now = utcnow()
    conf = db.scalar(
        select(OrderConfirmation).where(OrderConfirmation.id == (confirmation_id or "").strip(), OrderConfirmation.user_id == user.id)
    )
    if not conf:  # also covers ids that belong to someone else: we don't reveal they exist
        raise DomainError("CONFIRMATION_NOT_FOUND", "Unknown confirmation_id. Call preview_order and show the preview to the user first.")
    if conf.used_at is not None:
        existing = db.scalar(select(Order.id).where(Order.confirmation_id == conf.id))
        raise DomainError("CONFIRMATION_ALREADY_USED", f"This confirmation was already used (order {existing}). Nothing new was placed.")
    if as_utc(conf.expires_at) <= now:
        raise DomainError("CONFIRMATION_EXPIRED", "This preview is no longer valid: it expired, or another order was placed since. "
                          "Call preview_order again and re-confirm with the user.")

    items = cart_svc.items_for(db, user)
    group = planner.group(db, user)
    if not items or cart_svc.cart_hash(items, group) != conf.cart_hash:
        raise DomainError("CART_CHANGED", "The cart changed after the preview. Call preview_order again and show the new preview.")
    if user_address(user).model_dump() != conf.address_snapshot:       # they said yes to an order to somewhere else
        raise DomainError("ADDRESS_CHANGED", "The delivery address changed after the preview. Call preview_order again and show the new preview.")
    for item in items:  # restaurant could have closed / profile changed since preview
        cart_svc.validate_dish_for_user(db, user, item.dish, extra_allergens=(conf.constraints or {}).get("avoid_allergens"),
                                        eaters=cart_svc.eaters_of(group, item.dish_id))
    entry = ledger.active(db, user)
    if entry and entry.id != (conf.constraints or {}).get("ledger_id"):  # the user added or changed a limit since the preview
        waived = (conf.constraints or {}).get("overridden", [])   # a waiver covers that one limit, not a new one
        bad = [c for c in ledger.broken(ledger.check(db, user, items, conf.total, conf.eta_minutes, entry)) if [c.kind, c.value] not in waived]
        if bad:
            raise ledger.mismatch_error(bad, "The user's limits changed after this preview. ")
    given = {a.strip().upper() for a in (acknowledgements or [])}
    now_due = {a.code: a.message for a in required_acks(user, conf.total, items, group)}      # they may have lowered their budget since
    needed = list(dict.fromkeys([*conf.required_acks, *now_due]))
    if missing := [code for code in needed if code not in given]:
        why = {rules.ACK_CONSTRAINT: (conf.constraints or {}).get("override_message", ""), **now_due}
        raise DomainError(
            "NEEDS_USER_RECONFIRMATION",
            "Not placed. Ask the user to confirm again: " + " ".join(why.get(c, c) for c in missing)
            + f" Then call place_order with acknowledgements={missing}.",
            {"missing_acknowledgements": missing, "total": conf.total},
        )

    # Single-use, atomically: only one concurrent caller can flip used_at.
    res = db.execute(
        update(OrderConfirmation)
        .where(OrderConfirmation.id == conf.id, OrderConfirmation.used_at.is_(None), OrderConfirmation.expires_at > now)
        .values(used_at=now)
        .execution_options(synchronize_session=False)
    )
    if res.rowcount != 1:
        raise DomainError("CONFIRMATION_ALREADY_USED", "This confirmation was just used or expired. Nothing new was placed.")
    # The user's other previews go with it: whoever said yes to one of those meant the cart that is being ordered now.
    db.execute(update(OrderConfirmation).where(OrderConfirmation.user_id == user.id, OrderConfirmation.used_at.is_(None), OrderConfirmation.expires_at > now)
               .values(expires_at=now).execution_options(synchronize_session=False))

    prep, travel, eta = cart_svc.order_eta(user, items)
    order = Order(
        id="TWG-" + secrets.token_hex(4).upper(),
        user_id=user.id,
        restaurant_id=conf.restaurant_id,
        confirmation_id=conf.id,
        total=conf.total,
        address_snapshot=conf.address_snapshot,  # the previewed address, never anything from merchant data
        prep_minutes=prep,
        travel_minutes=travel,
        eta_minutes=eta,
        acknowledgements=sorted(given & set(needed)),
        placed_at=now,
    )
    for i in items:
        order.items.append(OrderItem(dish_id=i.dish_id, name=i.dish.name, unit_price=i.dish.price, quantity=i.quantity))
    db.add(order)
    for i in items:
        db.delete(i)
    ledger.clear(db, user, "ordered")
    planner.close(db, user)
    db.flush()
    out = order_out(db, order, now)
    out.also_running = also_running(db, user, order.id, now)
    return out


# ---------------------------------------------------------------- lifecycle simulator
def timeline_offsets(order: Order) -> list[tuple[str, float]]:
    """Simulated minutes after placement at which each status begins."""
    return [
        ("PLACED", 0.0),
        ("ACCEPTED", 1.0),
        ("PREPARING", 2.0),
        ("OUT_FOR_DELIVERY", float(order.prep_minutes)),
        ("DELIVERED", float(order.prep_minutes + order.travel_minutes)),
    ]


def sim_minutes_elapsed(order: Order, now: datetime) -> float:
    return max(0.0, (now - as_utc(order.placed_at)).total_seconds() / 60.0 * get_settings().sim_speed)


def status_at(order: Order, now: datetime) -> str:
    """Pure function of (placed_at, prep, travel, cancelled_at, now). No background worker needed."""
    if order.cancelled_at is not None and as_utc(order.cancelled_at) <= now:
        return "CANCELLED"
    elapsed = sim_minutes_elapsed(order, now)
    current = "PLACED"
    for status, offset in timeline_offsets(order):
        if elapsed >= offset:
            current = status
    return current


def kitchen_views(order: Order, stops: list[dict], dishes: dict[str, list[str]], elapsed: float, cancelled: bool) -> list[KitchenView]:
    """Each restaurant cooks at its own pace, so with two of them each gets its own timeline. Pure functions of time, like the order's."""
    speed, placed, out = get_settings().sim_speed, as_utc(order.placed_at), []
    for stop in stops:
        steps = [("PLACED", 0), ("ACCEPTED", 1), ("PREPARING", 2), ("READY", stop["ready"]), ("PICKED_UP", stop["pickup"]), ("DELIVERED", order.eta_minutes)]
        reached = [name for name, at in steps if elapsed >= at]
        out.append(KitchenView(
            id=stop["id"], name=stop["name"], dishes=dishes.get(stop["id"], []), status="CANCELLED" if cancelled else reached[-1],
            minutes_to_ready=0 if cancelled else max(0, round(stop["ready"] - elapsed)),
            timeline=[KitchenStep(status=name, at=placed + timedelta(minutes=at / speed), reached=name in reached and not cancelled) for name, at in steps]))
    return out


def order_out(db: Session, order: Order, now: datetime | None = None) -> OrderOut:
    now = now or utcnow()
    speed = get_settings().sim_speed
    placed = as_utc(order.placed_at)
    status = status_at(order, now)
    elapsed = sim_minutes_elapsed(order, now)
    rest = order.restaurant or db.get(Restaurant, order.restaurant_id)
    steps = []
    for st, offset in timeline_offsets(order):
        at = placed + timedelta(minutes=offset / speed)
        steps.append(TimelineStep(status=st, at=at, reached=status != "CANCELLED" and elapsed >= offset))
    if order.cancelled_at is not None:
        steps.append(TimelineStep(status="CANCELLED", at=as_utc(order.cancelled_at), reached=True))
    dishes = {d.id: d for d in db.scalars(select(Dish).where(Dish.id.in_([i.dish_id for i in order.items])).options(selectinload(Dish.restaurant)))}
    rests = list({dishes[i.dish_id].restaurant_id: dishes[i.dish_id].restaurant for i in order.items}.values()) or [rest]
    conf = db.get(OrderConfirmation, order.confirmation_id)
    people = [PersonView(**p) for p in ((conf.constraints or {}).get("people") or [])] if conf else []
    lines = [   # name and price as they were when ordered; the rest from the menu
        CartLine(dish_id=i.dish_id, name=i.name, unit_price=i.unit_price, quantity=i.quantity, line_total=i.unit_price * i.quantity,
                 prep_minutes=dishes[i.dish_id].prep_minutes, veg_type=dishes[i.dish_id].veg_type, allergens=rules.listed(dishes[i.dish_id].allergens),
                 restaurant_name=dishes[i.dish_id].restaurant.name if len(rests) > 1 else "",
                 for_people=[p.name for p in people if any(d.split(" × ")[-1] == i.name for d in p.dishes)])
        for i in order.items
    ]
    stops = ((conf.constraints or {}).get("stops") if conf else None) or [
        {"id": r.id, "name": r.name, "ready": max(dishes[i.dish_id].prep_minutes for i in order.items if dishes[i.dish_id].restaurant_id == r.id),
         "pickup": order.prep_minutes} for r in rests]
    named = {r.id: [f"{i.quantity} × {i.name}" if i.quantity > 1 else i.name for i in order.items if dishes[i.dish_id].restaurant_id == r.id] for r in rests}
    return OrderOut(
        order_id=order.id,
        status=status,
        restaurant_id=order.restaurant_id,
        restaurant_name=" and ".join(r.name for r in rests),
        restaurants=[RestaurantRef(id=r.id, name=r.name) for r in rests],
        items=lines,
        total=order.total,
        extra_fee=order.total - sum(line.line_total for line in lines),
        people=people,
        placed_at=placed,
        eta_minutes=order.eta_minutes,
        estimated_delivery_at=placed + timedelta(minutes=order.eta_minutes / speed),
        minutes_remaining=0 if status in FINAL else max(0, round(order.eta_minutes - elapsed)),
        timeline=steps,
        kitchens=kitchen_views(order, stops, named, elapsed, status == "CANCELLED") if len(rests) > 1 else [],
        can_cancel=status in CANCELLABLE,
        cancelled_at=as_utc(order.cancelled_at),
        cancel_reason=order.cancel_reason,
        deliver_to=Address(**order.address_snapshot),
    )


def _orders_of(user: User):
    return select(Order).where(Order.user_id == user.id).options(selectinload(Order.items), selectinload(Order.restaurant)).order_by(Order.placed_at.desc())


def running(db: Session, user: User, now: datetime) -> list[Order]:
    """Every order still on its way, newest first: nothing stops a user from placing another one while they wait."""
    return [o for o in db.scalars(_orders_of(user).limit(20)) if status_at(o, now) not in FINAL]


def _get_order(db: Session, user: User, order_id: str | None) -> Order:
    if order_id:
        order = db.scalar(_orders_of(user).where(Order.id == order_id.strip().upper()))
    else:
        order = db.scalar(_orders_of(user).limit(1))
    if not order:
        raise not_found("ORDER_NOT_FOUND", "No such order for this user." if order_id else "This user has no orders yet.")
    return order


def also_running(db: Session, user: User, order_id: str, now: datetime) -> list[OrderRef]:
    others = [order_out(db, o, now) for o in running(db, user, now) if o.id != order_id]
    return [OrderRef(**{k: getattr(o, k) for k in OrderRef.model_fields}) for o in others]


def track(db: Session, user: User, order_id: str | None = None) -> OrderOut:
    """One order, and what else is on its way. Without an id: the newest one that hasn't arrived yet."""
    now = utcnow()
    order = _get_order(db, user, order_id) if order_id else next(iter(running(db, user, now)), None) or _get_order(db, user, None)
    out = order_out(db, order, now)
    out.also_running = also_running(db, user, order.id, now)
    return out


def live(db: Session, user: User, seen: set[str]) -> list[OrderOut]:
    """The orders on their way, plus those in `seen` that have just arrived or were cancelled."""
    now = utcnow()
    rows = {o.id: o for o in [*running(db, user, now), *(db.scalars(_orders_of(user).where(Order.id.in_(seen))) if seen else [])]}
    return [order_out(db, o, now) for o in rows.values()]


def list_orders(db: Session, user: User, limit: int = 10) -> OrderList:
    now = utcnow()
    return OrderList(orders=[order_out(db, o, now) for o in db.scalars(_orders_of(user).limit(limit)).all()])


def cancel(db: Session, user: User, order_id: str, reason: str = "") -> OrderOut:
    if not (order_id or "").strip():       # no id means "the newest" for tracking; for cancelling that is a guess
        raise DomainError("ORDER_ID_REQUIRED", "Say which order to cancel. track_order lists the user's orders on their way.")
    lock(db, user)
    order = _get_order(db, user, order_id)
    now = utcnow()
    status = status_at(order, now)
    if status == "CANCELLED":
        raise DomainError("ALREADY_CANCELLED", f"Order {order.id} is already cancelled.")
    if status not in CANCELLABLE:
        raise DomainError(
            "CANNOT_CANCEL",
            f"Order {order.id} is {status}; it can only be cancelled before the restaurant starts preparing it.",
            {"status": status},
        )
    order.cancelled_at = now
    order.cancel_reason = (reason or "Cancelled by user")[:255]
    db.flush()
    return order_out(db, order, now)


def has_items_in_cart(db: Session, user: User) -> bool:
    return db.scalar(select(CartItem.id).where(CartItem.user_id == user.id).limit(1)) is not None
