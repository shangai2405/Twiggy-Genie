"""The intent ledger: the user's own words, turned into limits the cart is checked against.

Every other guardrail trusts the agent to pass the user's limits along (preview_order(max_total=300)).
An agent that forgets, or rounds up, or got talked out of it by a restaurant description, gets past
those. Here the server reads the user's words itself (services/intent.py, a parser, not an LLM) and
refuses a cart that contradicts them, quoting the words back.

Rules:
  * One active entry per user. A new request replaces it, and has to be recognisable as one: "get me a
    brownie", "dinner for 4 under 2000". Anything else ("under 400 instead", "the second one", "how long
    will it take?") updates or keeps it. A placed order clears it; it expires after INTENT_TTL_SECONDS.
  * Allergies and diet describe the person, so they carry over to the next request.
    Budget, time, spice and quantity describe one meal, so they don't.
  * The profile always applies as well, and is never changed from here. Whichever is stricter wins.
  * Budget and time limits can be exceeded if the user says so (CONSTRAINT_OVERRIDE). Allergens and
    diet can't: the user has to take the words back ("peanuts are fine").

What it can't do: an agent that never passes the user's words isn't caught by it. All the other
guardrails still apply then.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import CartItem, Dish, IntentLedger, User
from app.schemas import ConstraintCheck, IntentResult
from app.services import intent, rules
from app.services.errors import DomainError
from app.services.intent import Constraint
from app.services.users import lock

PERSON_KINDS = {"avoid_allergen", "avoid_name", "diet"}
MULTI_KINDS = {"avoid_allergen", "avoid_name"}                    # you can avoid several things; you have one budget
OVERRIDABLE = {"max_total", "max_item_price", "max_eta", "avoid_name"}
_OPPOSITE = {"min_spice": "max_spice", "max_spice": "min_spice"}
_STRICTNESS = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}
_DIET_LABEL = {"veg": "vegetarian only", "jain": "Jain only", "eggetarian": "no meat"}
_DIET_ADJECTIVE = {"veg": "vegetarian", "jain": "Jain-friendly", "eggetarian": "meat-free"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt   # SQLite drops the zone


# ------------------------------------------------------------------ recording
def active(db: Session, user: User) -> IntentLedger | None:
    row = db.scalar(select(IntentLedger).where(IntentLedger.user_id == user.id, IntentLedger.cleared_at.is_(None))
                    .order_by(IntentLedger.id.desc()).limit(1))
    return row if row and _aware(row.expires_at) > _now() else None


def constraints_of(entry: IntentLedger | None) -> list[Constraint]:
    return [Constraint(**c) for c in entry.constraints] if entry else []


def touch(entry: IntentLedger | None) -> None:
    """Still being worked on, so it doesn't expire in the middle of a long chat."""
    if entry:
        entry.expires_at = _now() + timedelta(seconds=get_settings().intent_ttl_seconds)


def clear(db: Session, user: User, reason: str) -> None:
    for row in db.scalars(select(IntentLedger).where(IntentLedger.user_id == user.id, IntentLedger.cleared_at.is_(None))):
        row.cleared_at, row.cleared_reason = _now(), reason
    db.flush()


def _merge(old: list[Constraint], parsed: intent.ParsedIntent, new: list[Constraint]) -> list[Constraint]:
    kept = [c for c in old if c.kind not in parsed.releases and f"{c.kind}:{c.value}" not in parsed.releases]
    if parsed.starts_anew:
        kept = [c for c in kept if c.kind in PERSON_KINDS]
    if parsed.wants_meat:                      # "add butter chicken" after "veg please": the user widened it themselves
        kept = [c for c in kept if c.kind != "diet"]
    for c in new:
        if c.kind in MULTI_KINDS:
            kept = [k for k in kept if (k.kind, k.value) != (c.kind, c.value)]
        elif c.kind == "diet" and any(k.kind == "diet" and _STRICTNESS[k.value] > _STRICTNESS[c.value] for k in kept):
            continue                           # "I'm Jain", later "veg options?": still Jain
        else:
            kept = [k for k in kept if k.kind not in (c.kind, _OPPOSITE.get(c.kind))]
        kept.append(c)
    for c in parsed.loosen:                    # "500 is fine" only ever raises a limit that is already there
        kept = [c if k.kind == c.kind and k.value < c.value else k for k in kept]
    return kept


def record(db: Session, user: User, text: str | None, agent: list[Constraint] | None = None,
           continues: bool | None = None) -> IntentLedger | None:
    """Read `text` (the user's words) and put its limits in force. Returns the active entry, if any.
    `continues`: whether this message carries on the current request; None lets the parser decide."""
    text = (text or "").strip()[:intent.MAX_TEXT]
    if text or agent:
        lock(db, user)             # two agents, or two calls at once: neither may lose the other's limits
    prev = active(db, user)
    if not text and not agent:
        return prev
    from app.services import catalog
    parsed = intent.parse(text, catalog.food_words())
    if continues is not None:
        parsed.starts_anew = not continues
    # The agent's reading only fills gaps in the server's. Where both have a limit, the user's words win.
    said = {c.kind for c in parsed.constraints if c.kind not in MULTI_KINDS}
    new = parsed.constraints + [c for c in agent or [] if c.kind not in said
                                and (c.kind, c.value) not in {(p.kind, p.value) for p in parsed.constraints}]
    if prev and prev.request_text == text:      # the same words on search and again on preview
        parsed.starts_anew = False
    merged = _merge(constraints_of(prev), parsed, new)
    unchecked = list(dict.fromkeys((prev.unchecked if prev and not parsed.starts_anew else []) + parsed.unchecked))
    expires = _now() + timedelta(seconds=get_settings().intent_ttl_seconds)
    if prev and constraints_of(prev) == merged and prev.unchecked == unchecked:
        prev.expires_at = expires
        db.flush()
        return prev
    if prev:
        clear(db, user, "new request" if parsed.starts_anew else "edited")
    if not merged and not unchecked:
        return None
    row = IntentLedger(user_id=user.id, request_text=text, constraints=[c.as_dict() for c in merged],
                       unchecked=unchecked, created_at=_now(), expires_at=expires)
    db.add(row)
    db.flush()
    return row


# ------------------------------------------------------------------ checking
def label(kind: str, value: int | str) -> str:
    return {
        "max_total": f"max ₹{value}", "max_item_price": f"max ₹{value} per dish", "max_eta": f"within {value} min",
        "avoid_allergen": f"no {str(value).replace('_', ' ')}", "avoid_name": f"no {value}",
        "diet": _DIET_LABEL.get(str(value), str(value)), "min_spice": "spicy", "max_spice": "mild", "quantity": f"for {value}",
    }.get(kind, f"{kind} {value}")


PER_PERSON = ("diet", "avoid_allergen", "avoid_name", "max_item_price")


def in_force(db: Session, user: User, entry: IntentLedger | None = None) -> list[Constraint]:
    """The request's limits that apply to the whole order. In a group order, diets and allergies belong to people instead
    (planner.py makes sure none of them got lost), so "I'm veg" doesn't stop Rahul's chicken."""
    from app.services import planner
    words = constraints_of(entry or active(db, user))
    return [c for c in words if c.kind not in PER_PERSON] if planner.group(db, user) else words


def _breaks(c: Constraint, items: list[CartItem], total: int, eta: int) -> str:
    """Why the cart breaks this limit, or '' if it doesn't."""
    dishes = [i.dish for i in items]
    if c.kind == "max_total":
        return f"this cart is ₹{total}, ₹{total - c.value} over" if total > c.value else ""
    if c.kind == "max_item_price":
        over = [f"{d.name} is ₹{d.price}" for d in dishes if d.price > c.value]
        return ", ".join(over)
    if c.kind == "max_eta":
        return f"this order takes about {eta} min" if eta > c.value else ""
    if c.kind == "avoid_allergen":
        bad, unsure = ([d.name for d in dishes if rules.contains(d.allergens, str(c.value)) and (rules.UNKNOWN in rules.listed(d.allergens)) == u] for u in (False, True))
        return "; ".join([*([f"{', '.join(bad)} contains {str(c.value).replace('_', ' ')}"] if bad else []),
                          *([f"the menu doesn't say what {', '.join(unsure)} contains"] if unsure else [])])
    if c.kind == "avoid_name":
        bad = [d.name for d in dishes if str(c.value) in d.name.lower()]
        return f"the cart has {', '.join(bad)}" if bad else ""
    if c.kind == "diet":
        bad = [d.name for d in dishes if not rules.diet_allows(str(c.value), d.veg_type, d.jain_friendly)]
        return f"{', '.join(bad)} isn't {_DIET_ADJECTIVE[str(c.value)]}" if bad else ""
    if c.kind == "min_spice":
        return "nothing in the cart is spicy" if max(d.spice_level for d in dishes) < c.value else ""
    if c.kind == "max_spice":
        hot = [d.name for d in dishes if d.spice_level > c.value]
        return f"{', '.join(hot)} is spicy" if hot else ""
    if c.kind == "quantity":
        n = sum(i.quantity for i in items)
        return f"the cart has {n} item{'s' if n != 1 else ''}" if n < c.value else ""
    return ""


def check(db: Session, user: User, items: list[CartItem], total: int, eta: int, entry: IntentLedger | None = None) -> list[ConstraintCheck]:
    """Every limit in force against this cart: the user's words first, then the profile."""
    from app.services import planner
    group = planner.group(db, user)
    out: list[ConstraintCheck] = []
    profile = [Constraint("diet", user.diet, "", "hard", "profile")] if user.diet != "nonveg" and not group else []
    profile += [Constraint("avoid_allergen", a, "", "hard", "profile") for a in user.allergens or []]
    words = in_force(db, user, entry)
    for c in words + [p for p in profile if (p.kind, p.value) not in {(w.kind, w.value) for w in words}]:
        why = _breaks(c, items, total, eta) if items else ""
        out.append(ConstraintCheck(
            kind=c.kind, value=c.value, label=label(c.kind, c.value), quote=c.span, source=c.source, strength=c.strength,
            status="broken" if why else ("ok" if items else "waiting"), detail=why,
            can_override=c.kind in OVERRIDABLE and c.source != "profile"))
    for p in planner.people_view(group, items) if group else []:
        if p.max_price:
            over = p.subtotal - p.max_price
            out.append(ConstraintCheck(
                kind="person_budget", value=f"{p.name} ₹{p.max_price}", label=f"max ₹{p.max_price} for {'you' if p.name == 'You' else p.name}", source="user_words", strength="hard",
                status="broken" if over > 0 else ("ok" if p.subtotal else "waiting"),
                detail=f"{p.name}'s dishes come to ₹{p.subtotal}, ₹{over} over" if over > 0 else "", can_override=True))
    return out


def _quoted(c: ConstraintCheck) -> str:
    if c.source == "user_words":
        return f"The user said “{c.quote}”" if c.quote else f"The limit is {c.label}"
    return f"You declared {c.label}"


def broken(checks: list[ConstraintCheck]) -> list[ConstraintCheck]:
    """Hard limits from the request that this cart breaks. Profile rules have their own, earlier, errors."""
    return [c for c in checks if c.status == "broken" and c.strength == "hard" and c.source != "profile"]


def mismatch_error(bad: list[ConstraintCheck], prefix: str = "") -> DomainError:
    fixed = [c for c in bad if not c.can_override]
    text = prefix + "; ".join(f"{_quoted(c)}, but {c.detail}" for c in bad) + ". Nothing was previewed. "
    if fixed:
        text += "Remove or swap it. This can't be overridden; if the user changed their mind, pass their new words in user_request."
    else:
        text += ("Change the cart to fit. Only if the user knowingly wants it anyway, call preview_order with "
                 "override_constraints=true; place_order will then also need acknowledgements=[\"CONSTRAINT_OVERRIDE\"].")
    return DomainError("CONSTRAINT_MISMATCH", text, {
        "broken": [{"kind": c.kind, "limit": c.value, "user_said": c.quote, "why": c.detail, "can_override": c.can_override} for c in bad]})


def override_message(bad: list[ConstraintCheck]) -> str:
    return "; ".join(f"{_quoted(c)}, but {c.detail}" for c in bad) + ". Ask the user to confirm they want it anyway."


# ------------------------------------------------------------------ using the limits before there is a cart
def dish_conflicts(words: list[Constraint], dish: Dish) -> list[str]:
    """Why this dish could never satisfy the request, as short codes ('allergen:peanut', 'diet:veg', 'asked_without:paneer')."""
    out = []
    for c in words:
        if c.strength != "hard":
            continue
        if c.kind == "avoid_allergen" and rules.contains(dish.allergens, str(c.value)):
            out.append(f"allergen:{c.value}")
        elif c.kind == "diet" and not rules.diet_allows(str(c.value), dish.veg_type, dish.jain_friendly):
            out.append(f"diet:{c.value}")
        elif c.kind == "avoid_name" and str(c.value) in dish.name.lower():
            out.append(f"asked_without:{c.value}")
    return out


def refuse_dish(db: Session, user: User, dish: Dish) -> None:
    """Adding something the user ruled out for themselves (allergen, diet) fails right away, not at preview."""
    words = [c for c in in_force(db, user) if c.kind in ("avoid_allergen", "diet") and c.strength == "hard"]
    for c in words:
        if dish_conflicts([c], dish):
            item = SimpleNamespace(dish=dish, quantity=1)
            raise mismatch_error([ConstraintCheck(
                kind=c.kind, value=c.value, label=label(c.kind, c.value), quote=c.span, source=c.source, strength="hard",
                status="broken", detail=_breaks(c, [item], dish.price, 0))])


def lowest(words: list[Constraint], *kinds: str) -> int | None:
    values = [int(c.value) for c in words if c.kind in kinds and c.strength == "hard"]
    return min(values) if values else None


# ------------------------------------------------------------------ declare_intent
def declare(db: Session, user: User, items: list[CartItem], total: int, eta: int, user_request: str,
            max_total: int | None = None, max_eta_minutes: int | None = None, avoid_allergens: list[str] | None = None,
            continues: bool | None = None) -> IntentResult:
    parsed = intent.parse(user_request)
    try:
        avoid = rules.normalize_allergens(avoid_allergens)
    except ValueError as e:
        raise DomainError("INVALID_ALLERGEN", str(e)) from e
    agent = [Constraint(k, v, "", "hard", "agent") for k, v in (("max_total", max_total), ("max_eta", max_eta_minutes)) if v]
    agent += [Constraint("avoid_allergen", a, "", "hard", "agent") for a in avoid]
    disagreements = []
    for c in agent:
        for p in parsed.get(c.kind) if c.kind not in MULTI_KINDS else []:
            if p.value != c.value:
                disagreements.append(f"You passed {label(c.kind, c.value)}, but the user said “{p.span}” ({label(p.kind, p.value)}). Their words are in force.")
    entry = record(db, user, user_request, agent, continues)
    checks = check(db, user, items, total, eta, entry)
    unchecked = [u for u in (entry.unchecked if entry else []) if not u.endswith(" per person")]
    notes = []
    if entry and len(unchecked) < len(entry.unchecked):
        notes.append("A limit per person is enforced once you call plan_order with the people.")
    if not entry or not entry.constraints:
        notes.append("No limits found in these words.")
    if unchecked:
        notes.append(f"The menu data can't confirm: {', '.join(unchecked)}. Tell the user you can't guarantee it.")
    return IntentResult(understood=checks, not_checkable=unchecked, disagreements=disagreements, note=" ".join(notes))
