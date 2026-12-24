"""Group orders and orders from two restaurants.

plan() takes what everyone wants and finds restaurants that can serve it: one if possible, two if needed (one rider, one
extra fare). The agent says who wants what; the server keeps each person's limits and checks every dish against them.

The agent's list of people is audited against the user's own words, like every other limit:
  * a diet or allergy the user mentioned that nobody on the list has is applied to everyone;
  * "₹200 each" applies to each person whatever the agent passed;
  * someone may only eat more freely than the account's own diet if the user's words mention meat, egg or "anything";
  * the account's allergies apply to every dish, because the food arrives together.
"""
import itertools
import re
import secrets
from collections import Counter
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.models import Dish, OrderPlan, Restaurant, User
from app.schemas import PersonView, PlanLine, PlanOption, PlanPersonIn, PlanResult, PlanWantIn, RestaurantRef
from app.services import catalog, geo, intent, rules, wishes
from app.services.errors import DomainError
from app.services.users import user_point

ME = {"me", "i", "myself", "you", "self", "user", "owner", "main", "mai"}
_STRICTNESS = {"nonveg": 0, "eggetarian": 1, "veg": 2, "jain": 3}
_FREELY_RE = re.compile(r"\b(?:non[- ]?veg\w*|meat|chicken|mutton|fish|prawns?|egg\w*|anda|everything|anything|kuch bhi|sab kuch|no restrictions?)\b", re.I)
_PER_HEAD = r"(?:each|apiece|per\s+(?:person|head|pax)|a\s+(?:head|person)|har\s+ek)"
_EACH_RE = re.compile(rf"(\d[\d,]{{1,6}})\s*(?:/-|rs\.?|rupees|bucks)?\s*(?:max|tops|or less)?\s*(?:for\s+)?{_PER_HEAD}\b"
                      rf"|\b{_PER_HEAD}\s+(?:[a-z]+\s+){{0,3}}(?:₹|rs\.?)?\s*(\d[\d,]{{1,6}})", re.I)
_SWEET_RE = re.compile(r"\b(?:desserts?|sweets?|sweet dish|mithai|meetha)\b", re.I)
_CHEAP_RE = re.compile(r"\b(?:cheap(?:er|est)?|sast[aei]|least expensive)\b", re.I)
_FAST_RE = re.compile(r"\b(?:fast(?:er|est)?|quick(?:ly|er|est)?|asap|jaldi|urgent(?:ly)?|hurry)\b", re.I)
_SIZE_RE = re.compile(r"\s*\(.*?\)$")
SOON = 60       # minutes: what the first option should manage if anything can


# ------------------------------------------------------------------ the active plan
def _now():
    from app.services.orders import utcnow
    return utcnow()


def active(db: Session, user: User) -> OrderPlan | None:
    """The plan the current cart was filled from, if it is for named people or two restaurants."""
    from app.services.orders import as_utc
    row = db.scalar(select(OrderPlan).where(OrderPlan.user_id == user.id, OrderPlan.closed_at.is_(None), OrderPlan.chosen.is_not(None))
                    .order_by(OrderPlan.created_at.desc()).limit(1))
    return row if row and as_utc(row.expires_at) > _now() else None


def group(db: Session, user: User) -> OrderPlan | None:
    """The active plan, if it has people on it."""
    row = active(db, user)
    return row if row and row.people else None


def close(db: Session, user: User) -> None:
    for row in db.scalars(select(OrderPlan).where(OrderPlan.user_id == user.id, OrderPlan.closed_at.is_(None))):
        row.closed_at = _now()
    db.flush()


def touch(row: OrderPlan | None) -> None:
    if row:
        row.expires_at = _now() + timedelta(seconds=get_settings().intent_ttl_seconds)


def who_is(user: User, name: str) -> str:
    """'me', 'I' and the account's own name are all the same person."""
    key, own = name.strip().lower(), (user.name or "").strip().lower()
    return "you" if key in ME or (own and key in (own, own.split()[0])) else key


def person(row: OrderPlan, user: User, name: str) -> dict:
    key = who_is(user, name)
    for p in row.people:
        if p["name"].lower() == key:
            return p
    raise DomainError("PERSON_NOT_FOUND", f"Nobody called '{name}' is on this order. People: {', '.join(p['name'] for p in row.people)}.")


def shares(row: OrderPlan | None, dish_id: str) -> dict[str, int]:
    """Who gets this dish, and how many: {'Rahul': 1}."""
    return dict((row.assigned or {}).get(dish_id, {})) if row else {}


def assign(row: OrderPlan, dish_id: str, name: str, quantity: int) -> None:
    who = {**shares(row, dish_id)}
    who[name] = who.get(name, 0) + quantity
    row.assigned = {**(row.assigned or {}), dish_id: who}


def unassign(row: OrderPlan, dish_id: str, name: str) -> int:
    """Take a dish away from one person. Returns how many they had."""
    who = shares(row, dish_id)
    had = who.pop(name, 0)
    row.assigned = {**{k: v for k, v in (row.assigned or {}).items() if k != dish_id}, **({dish_id: who} if who else {})}
    return had


def trim(row: OrderPlan | None, dish_id: str, quantity: int) -> None:
    """The dish's quantity went down: take it from the people added last."""
    who = shares(row, dish_id)
    for name in reversed(list(who)):
        extra = sum(who.values()) - quantity
        if extra <= 0:
            break
        who[name] -= min(extra, who[name])
    if row and row.assigned:
        rest = {k: v for k, v in row.assigned.items() if k != dish_id}
        kept = {n: q for n, q in who.items() if q}
        row.assigned = {**rest, dish_id: kept} if kept else rest


# ------------------------------------------------------------------ who may eat what
def conflicts(user: User, people: list[dict], dish: Dish) -> list[str]:
    """Why this dish isn't right for these people (all of them, if it is shared). Empty if it's fine."""
    out = []
    for p in people:
        avoid = list(dict.fromkeys([*p["allergens"], *(user.allergens or [])]))
        v = rules.check_dish(p["diet"], avoid, dish.veg_type, dish.jain_friendly, dish.allergens)
        if not v.safe:
            out.append(f"{p['name']}: {rules.explain_reasons(v.reasons)}")
        out += [f"{p['name']}: asked for no {n}" for n in p.get("avoid_names", []) if n in dish.name.lower()]
    return out


def people_for(row: OrderPlan, dish_id: str) -> list[dict]:
    """The people a dish is for. A dish nobody is named for is shared, so it has to suit everyone."""
    who = shares(row, dish_id)
    return [p for p in row.people if p["name"] in who] or list(row.people)


def people_view(row: OrderPlan, items: list) -> list[PersonView]:
    """Each person with their limits, their dishes and what those come to."""
    out = []
    for p in row.people:
        mine = [(i, shares(row, i.dish_id).get(p["name"], 0)) for i in items]
        shared = sum(i.dish.price * (i.quantity - sum(shares(row, i.dish_id).values())) for i in items)      # split evenly
        out.append(PersonView(**_person_out(p), subtotal=sum(i.dish.price * q for i, q in mine) + round(shared / len(row.people)),
                              dishes=[f"{q} × {i.dish.name}" if q > 1 else i.dish.name for i, q in mine if q]))
    return out


# ------------------------------------------------------------------ reading the people
def _as_said(user: User, folks: list[dict], text: str) -> tuple[dict[str, tuple[str, int]], list[dict]]:
    """({name: (veg_type they asked for, where in the text)}, who keeps their diet), from "nonveg for everyone except me". Sets the others' diets.
    "Everyone" doesn't undo what was said about one person: Priya is still Jain. It does undo an earlier "everyone veg"."""
    said = wishes.kinds(text, [p["name"] for p in folks], catalog.food_words()) if text and folks else {}
    out, held = {}, []
    for p in folks:
        if not (heard := said.get("me" if p["you"] else p["name"])):
            continue
        kind, at, wide = heard[-1]
        before = heard[-2] if len(heard) > 1 else ("", 0, False)
        if kind == wishes.VEG:
            p["diet"] = max(p["diet"], "veg", key=_STRICTNESS.get)
            out[p["name"]] = ("veg", at)
        elif p["you"] and user.diet != "nonveg":       # the account's own diet is only changed in the profile
            continue
        elif wide and (before[0] == wishes.VEG and not before[2]
                       or _STRICTNESS[p["diet"]] > _STRICTNESS[user.diet] and (p["diet"], *before[::2]) != ("veg", wishes.VEG, True)):
            held.append(p)
        else:
            p["diet"] = "nonveg"
            out[p["name"]] = ("nonveg", at)
    return out, held


def _audit(user: User, people: list[PlanPersonIn], text: str) -> tuple[list[dict], list[str]]:
    parsed, notes, out = intent.parse(text), [], []
    each = min((int((m.group(1) or m.group(2)).replace(",", "")) for m in _EACH_RE.finditer(text or "")), default=0)     # "₹200 each"
    each = each if each >= intent.MIN_PLAUSIBLE_PRICE else None
    freely = bool(_FREELY_RE.search(text or ""))
    amounts = {int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", text or "")}
    for p in people:
        you = who_is(user, p.name) == "you"
        if p.max_price and text and p.max_price not in amounts:        # e.g. the profile's budget, passed on as if they had said it
            notes.append(f"₹{p.max_price} for {p.name} isn't in the user's words, so it was ignored.")
            p = p.model_copy(update={"max_price": None})
        try:
            allergens = rules.normalize_allergens(p.allergens)
        except ValueError as e:
            raise DomainError("INVALID_ALLERGEN", str(e)) from e
        diet = p.diet or user.diet
        if you and _STRICTNESS[diet] < _STRICTNESS[user.diet]:
            diet = user.diet
        elif _STRICTNESS[diet] < _STRICTNESS[user.diet] and not freely:
            notes.append(f"{p.name} is held to the account's {user.diet} diet: the user's words don't say {p.name} eats more than that.")
            diet = user.diet
        out.append({"name": "You" if you else p.name.strip()[:40], "you": you, "diet": diet, "allergens": allergens, "avoid_names": [],
                    "max_price": min(x for x in (p.max_price, each) if x) if (p.max_price or each) else None})
    names = [p["name"].lower() for p in out]
    if len(set(names)) < len(names):
        raise DomainError("DUPLICATE_PERSON", "Give each person a different name.")
    _as_said(user, out, text)
    for c in parsed.constraints:       # nothing the user said may get lost on the way
        if c.kind == "avoid_allergen" and not any(c.value in p["allergens"] for p in out):
            notes.append(f"The user said “{c.span}” and you didn't say who that is, so it applies to everyone.")
            for p in out:
                p["allergens"] = [*p["allergens"], c.value]
        elif c.kind == "diet" and c.strength == "hard" and not any(_STRICTNESS[p["diet"]] >= _STRICTNESS[str(c.value)] for p in out):
            notes.append(f"The user said “{c.span}” and you didn't say who that is, so it applies to everyone.")
            for p in out:
                p["diet"] = str(c.value)
        elif c.kind == "avoid_name":
            for p in out:
                p["avoid_names"] = [*p["avoid_names"], str(c.value)]
    return out, notes


# ------------------------------------------------------------------ planning
def routes(user: User, rests: list[Restaurant]) -> list[dict[str, int]]:
    """One rider, one or two pickups. For each order of pickups: minutes from leaving a kitchen to the user's door, by restaurant.
    A dish arrives prep + those minutes after the order, so the order's ETA is the largest of these."""
    out = []
    for path in itertools.permutations(rests):
        minutes, stop, after = 0, user_point(user), {}
        for r in reversed(path):
            minutes += geo.travel_minutes(geo.haversine_km(r.lat, r.lng, *stop))
            after[r.id], stop = minutes, (r.lat, r.lng)
        out.append(after)
    return out


def trip(user: User, dishes: list[Dish]) -> tuple[int, list[dict]]:
    """(ETA, stops): the quicker order of pickups, and for each kitchen when its food is ready and when the rider takes it.
    The rider comes just in time, so nothing waits on the bike for the other kitchen."""
    rests = {d.restaurant_id: d.restaurant for d in dishes}
    prep = {rid: max(d.prep_minutes for d in dishes if d.restaurant_id == rid) for rid in rests}
    eta, after = min(((max(prep[r] + a[r] for r in a), a) for a in routes(user, list(rests.values()))), key=lambda x: x[0])
    stops = [{"id": r, "name": rests[r].name, "ready": prep[r], "pickup": eta - after[r]} for r in sorted(after, key=after.get, reverse=True)]
    return eta, stops


def extra_fee(n_restaurants: int) -> int:
    return max(0, n_restaurants - 1) * get_settings().extra_restaurant_fee


def _together(old: list[dict], new: list[dict]) -> list[dict]:
    """The people already on the order, plus new ones. What is said about someone later adds to what is known."""
    out = {p["name"].lower(): dict(p) for p in old}
    for p in new:
        if not (q := out.get(p["name"].lower())):
            out[p["name"].lower()] = p
            continue
        q["allergens"] = list(dict.fromkeys([*q["allergens"], *p["allergens"]]))
        q["avoid_names"] = list(dict.fromkeys([*q["avoid_names"], *p["avoid_names"]]))
        q["diet"] = max(q["diet"], p["diet"], key=_STRICTNESS.get)
        q["max_price"] = p["max_price"] or q["max_price"]
    return list(out.values())


def _meant(user: User, wants: list[PlanWantIn], held: list[dict]) -> list[PlanWantIn]:
    """Non-veg "for everyone" isn't meant for those who keep their diet."""
    names = {p["name"].lower() for p in held}
    return [w for w in wants if catalog.kind_of(w.dish) != ("nonveg", []) or who_is(user, w.for_person or "") not in names]


def meant(user: User, row: OrderPlan | None, wants: list[PlanWantIn], text: str) -> list[PlanWantIn]:
    return _meant(user, wants, _as_said(user, [dict(p) for p in row.people], text)[1]) if row else wants


Line = tuple[Dish | None, PlanWantIn, bool]       # (the dish in the cart, or None for a new wish; what is wanted; picked by us)


def _what_they_said(user: User, lines: list[Line], folks: list[dict], said: dict[str, tuple[str, int]], text: str, kitchens: list[Restaurant]) -> list[Line]:
    """Whoever asked for non-veg gets non-veg: a veg dish from before makes way, whoever chose it, and "something" means something non-veg.
    A dish they named after saying so stays. An LLM tends to keep the old dishes, or to note only that they *may* eat meat."""
    text = text.lower()

    def last_said(words: list[str]) -> int:
        return max(map(text.rfind, words), default=-1)

    def still(dish: Dish | None, want: PlanWantIn, ours: bool, kind: str, at: int) -> PlanWantIn | None:
        """This line, for someone who asked for `kind` at that point in the text. None if it's out of date."""
        if dish:
            return want if dish.veg_type == kind or not ours and last_said(catalog.tokens(_SIZE_RE.sub("", dish.name))) > at else None
        asked, words = catalog.kind_of(want.dish)
        if not words or asked == kind or last_said(words) > at:
            return want if words or asked == kind else None
        if not any(d.veg_type == kind and catalog.covers(words, d, r) for r in kitchens for d in r.dishes):
            return None                                                    # dal makhani, and since then they asked for non-veg
        return want.model_copy(update={"dish": f"{wishes.NONVEG} {want.dish}"}) if kind == "nonveg" else want        # biryani
    out: list[Line] = []
    for dish, want, ours in lines:
        eaters = [p["name"] for p in folks if not want.for_person or p["name"].lower() == who_is(user, want.for_person)]
        each, rest = divmod(want.quantity, len(eaters) or 1)
        if not set(eaters) & set(said) or not each or rest:                # nobody's change of mind, or a side dish they all share
            out.append((dish, want, ours))
            continue
        for name in eaters:
            mine = want.model_copy(update={"for_person": name, "quantity": each})
            if mine := still(dish, mine, ours, *said[name]) if name in said else mine:
                out.append((dish, mine, ours))
    has = {w.for_person for d, w, _ in out if d and w.for_person in said and d.veg_type == said[w.for_person][0]}
    out = [(d, w, o) for d, w, o in out if d or w.for_person not in has or catalog.kind_of(w.dish)[1]]       # "veg for me": there is dal makhani already
    served = {w.for_person for _, w, _ in out}
    return out + [(None, PlanWantIn(dish=wishes.NONVEG if kind == "nonveg" else wishes.VEG, for_person=name), False)
                  for name, (kind, _) in said.items() if name not in served]


def plan(db: Session, user: User, wants: list[PlanWantIn], people: list[PlanPersonIn], user_request: str,
         max_total: int | None = None, max_eta: int | None = None, max_item_price: int | None = None,
         keep: list[tuple[Dish, int, str | None, bool]] | None = None, order: OrderPlan | None = None) -> PlanResult:
    """`keep`: (dish, quantity, person, picked by us) already in the cart and staying there. `order`: the group they belong to."""
    s = get_settings()
    folks, notes = _audit(user, people, user_request) if people else ([], [])
    folks = _together(order.people, folks) if order else folks
    owner = {"name": "You", "you": True, "diet": user.diet, "allergens": [], "avoid_names": [], "max_price": None}
    if len(folks) == 1 and folks[0]["you"]:           # "me" alone isn't a group
        owner, folks = folks[0], []
        max_total = min((x for x in (max_total, owner["max_price"]) if x), default=None)
    if keep and folks and not order:                  # until now the cart was the user's own
        folks = folks if any(p["you"] for p in folks) else [owner, *folks]
        keep = [(d, q, name or "You", ours) for d, q, name, ours in keep]
    lookup = {p["name"].lower(): p for p in folks or [owner]}

    def who(name: str | None) -> list[dict]:
        if not name:
            return folks or [owner]
        key = who_is(user, name)
        if key not in lookup:
            raise DomainError("PERSON_NOT_FOUND", f"'{name}' isn't in people. Add them there with their diet and allergies.")
        return [lookup[key]]

    kitchens = [r for r in db.scalars(select(Restaurant).where(Restaurant.city == user.city).options(selectinload(Restaurant.dishes)))
                if catalog.can_take_orders(r)[0]]
    wants = [w for w in wants if 1 <= w.quantity <= s.max_item_quantity]
    said, held = _as_said(user, folks, user_request)
    wants, meat = _meant(user, wants, held), set()
    if said:
        lines = [*((d, PlanWantIn(dish=d.name, quantity=q, for_person=name), ours) for d, q, name, ours in keep or []), *((None, w, False) for w in wants)]
        lines = _what_they_said(user, lines, folks, said, user_request, kitchens)
        keep = [(d, w.quantity, w.for_person, ours) for d, w, ours in lines if d]
        wants = [w for d, w, _ in lines if not d]
    elif not held and catalog.kind_of(user_request)[0] == "nonveg":       # "two of us eat non veg": the agent knows who, but not that they mean the dish
        meat = {who_is(user, p.name) for p in people if p.diet == "nonveg"}
        wants = [w.model_copy(update={"dish": wishes.NONVEG}) if not w.dish.strip() and w.for_person and who_is(user, w.for_person) in meat else w for w in wants]
    fixed = [(PlanWantIn(dish=d.name, quantity=q, for_person=name), who(name)) for d, q, name, _ in keep or []]
    todo = fixed + [(w, who(w.for_person)) for w in wants]
    named = {p["name"] for w, ps in todo if w.for_person for p in ps}
    todo += [(PlanWantIn(dish=wishes.NONVEG if p["name"].lower() in meat else "", for_person=p["name"]), [p])
             for p in folks if p["name"] not in named and not any(not w.for_person for w, _ in todo)]
    if not todo and people:
        todo = [(PlanWantIn(dish=""), [owner])]
    if not todo:
        raise DomainError("NOTHING_TO_PLAN", "Say what is wanted (wants) or who the order is for (people).")
    if len(todo) > 12:
        raise DomainError("TOO_MANY_ITEMS", "Plan at most 12 dishes at a time.")

    menu: dict[tuple[int, str], list[Dish]] = {}       # (want, restaurant) -> dishes there that fit, best rated first
    exact: dict[int, set[str]] = {}                    # want -> dishes with just that name: "masala dosa" isn't Mysore Masala Dosa
    sweet = bool(_SWEET_RE.search(user_request or ""))
    missing: list[str] = []
    unnamed = {n for n, (w, _) in enumerate(todo) if n >= len(fixed) and not catalog.kind_of(w.dish)[1]}       # "something", "non veg"
    ours = unnamed | {n for n, k in enumerate(keep or []) if k[3]}      # nobody named these
    for n, (d, *_) in enumerate(keep or []):
        menu[n, d.restaurant_id] = [d]
    for n, (w, eaters) in list(enumerate(todo))[len(fixed):]:
        (kind, tokens), reasons, seen = catalog.kind_of(w.dish), {}, False
        budgets = [p["max_price"] for p in eaters if w.for_person and p["max_price"]]
        cap = min([b // w.quantity for b in budgets] + [x for x in (max_item_price,) if x], default=None)
        for r in kitchens:
            if not tokens and r.cuisine == "Desserts" and not sweet:       # "order for 3" means a meal
                continue
            named_here = [d for d in r.dishes if (not kind or d.veg_type == kind) and (not tokens or catalog.covers(tokens, d, r))]
            seen |= bool(named_here)
            safe = []
            for d in named_here:
                if bad := conflicts(user, eaters, d):
                    reasons[bad[0]] = reasons.get(bad[0], 0) + 1
                else:
                    safe.append(d)
            if fits := [d for d in safe if cap is None or d.price <= cap]:
                menu[n, r.id] = sorted(fits, key=lambda d: (-d.rating, d.price))
                exact.setdefault(n, set()).update(d.id for d in fits if _SIZE_RE.sub("", d.name).lower() == " ".join(w.dish.lower().split()))
            elif safe:
                reasons[f"over ₹{cap}"] = reasons.get(f"over ₹{cap}", 0) + 1
        if not any(k[0] == n for k in menu):
            why = max(reasons, key=reasons.get) if reasons else "not on any menu here" if not seen else "not available"
            missing.append(f"{_called(w)}{f' for {w.for_person}' if w.for_person and folks else ''} ({why})")
    doable = [n for n in range(len(todo)) if any(k[0] == n for k in menu)]
    if not doable:
        return PlanResult(options=[], not_found=missing, people=[_person_out(p) for p in folks], extra_fee_per_restaurant=s.extra_restaurant_fee,
                          note=" ".join([*notes, "Nothing on this list can be ordered. Tell the user why and suggest something else."]))

    by_id = {r.id: r for r in kitchens}
    reach = {ids: [n for n in doable if any((n, i) in menu for i in ids)] for k in (1, 2) for ids in itertools.combinations(by_id, k)}
    most = max(reach.values(), key=lambda ns: (sum(n < len(fixed) for n in ns), len(ns), [n in ns for n in doable]))      # what is in the cart stays, then as much as possible
    if len(most) < len(doable):        # dishes from three kinds of kitchens: plan what two restaurants can do, and say what is left out
        for n in doable:
            if n not in most:
                missing.append(f"{_called(todo[n][0])}{f' for {todo[n][0].for_person}' if todo[n][0].for_person and folks else ''} (would need a third restaurant)")
        doable = most

    def option(after: dict[str, int], prefer, vary: bool, by_name: bool) -> PlanOption | None:
        """The best way these restaurants can do it on this route, taking from each menu the dish that comes first under `prefer`."""
        choices = {n: sorted((d for i in after for d in menu.get((n, i), []) if (not max_eta or d.prep_minutes + after[i] <= max_eta)
                              and not (by_name and exact.get(n) and d.id not in exact[n])), key=lambda d: prefer(d, after)) for n in doable}
        if not all(choices.values()):
            return None
        chosen, taken = {}, Counter()
        for n in sorted(doable, key=lambda n: len({d.name for d in choices[n]})):      # the pickiest first, so others can work around them
            here = choices[n]
            # "something for each": not the same dish three times, and if there are too few, as evenly as possible
            dish = min(here, key=lambda d: taken[_SIZE_RE.sub("", d.name)]) if vary and n in unnamed else here[0]
            taken[_SIZE_RE.sub("", dish.name)] += 1
            chosen[n] = dish
        picks = [(todo[n][0], chosen[n]) for n in doable]
        used = list({d.restaurant_id: by_id[d.restaurant_id] for _, d in picks}.values())      # in the order the dishes were asked for
        if len(used) < len(after):
            return None
        fee = extra_fee(len(used))
        total = sum(d.price * w.quantity for w, d in picks) + fee
        eta = max(d.prep_minutes + after[d.restaurant_id] for _, d in picks)
        spent: dict[str, float] = {}
        for w, d in picks:
            for p in who(w.for_person):
                spent[p["name"]] = spent.get(p["name"], 0) + d.price * w.quantity / (1 if w.for_person else len(folks) or 1)
        if any(p["max_price"] and spent.get(p["name"], 0) > p["max_price"] for p in folks):
            return None
        if folks and all(p["max_price"] for p in folks) and total > sum(p["max_price"] for p in folks):      # the extra fare has to fit in too
            return None
        if max_total and total > max_total:
            return None
        return PlanOption(
            option=0, restaurants=[RestaurantRef(id=r.id, name=r.name) for r in used], items_total=total - fee, extra_fee=fee, total=total, eta_minutes=eta,
            items=[PlanLine(dish_id=d.id, name=d.name, price=d.price, quantity=w.quantity, restaurant_name=by_id[d.restaurant_id].name, picked=n in ours,
                            for_person=(who(w.for_person)[0]["name"] if w.for_person and folks else None)) for n, (w, d) in zip(doable, picks, strict=True)])

    rated, cheap, quick = (lambda d, _: (-d.rating, d.price)), (lambda d, _: (d.price, -d.rating)), (lambda d, after: (d.prep_minutes + after[d.restaurant_id], d.price))

    def every_way(n_kitchens: int) -> list[PlanOption]:
        roads = [after for ids in itertools.combinations(by_id, n_kitchens) for after in routes(user, [by_id[i] for i in ids])]
        for by_name in (True, False):
            for vary, ways in ((True, (rated, cheap, quick)), (False, (cheap,))):                # tight budget: the same dish twice beats nothing
                if found := [o for after in roads for prefer in ways if (o := option(after, prefer, vary, by_name))]:
                    found.sort(key=lambda o: -o.eta_minutes)            # the same dishes over the quicker route win
                    return list({tuple(i.dish_id for i in o.items): o for o in found}.values())
        return []
    singles = every_way(1)
    pairs = [] if singles or s.max_restaurants_per_order < 2 else every_way(2)
    ratings = {d.id: d.rating for ds in menu.values() for d in ds}

    def rating(o: PlanOption) -> float:
        return sum(ratings[i.dish_id] for i in o.items) / len(o.items)
    ways = {"Cheapest": lambda o: (o.total, o.eta_minutes), "Quickest": lambda o: (o.eta_minutes, o.total), "Best rated": lambda o: (-rating(o), o.total)}
    found, options = singles or pairs, []

    def offer(label: str, key, among: list[PlanOption]) -> None:
        best = min((o for o in among if o not in options), key=key, default=None)
        if best and len(options) < 3 and (not options or key(best) < key(options[0])):  # only if it really is cheaper / quicker / better rated
            best.option, best.label = len(options) + 1, label
            options.append(best)
    asked = "Cheapest" if _CHEAP_RE.search(user_request or "") else "Quickest" if _FAST_RE.search(user_request or "") else None
    left_to_us = not keep and bool(unnamed & set(doable))
    first = asked or ("Best rated" if left_to_us else "Cheapest")
    if not asked and (soon := [o for o in found if o.eta_minutes <= SOON]):             # nobody wants the cheapest dinner in two hours, unless they say so
        slower = min(found, key=ways[first]).eta_minutes > SOON
        offer(first + (" within the hour" if slower else ""), ways[first], soon)
    for label in (first, *(w for w in ways if w != first)):
        offer(label, ways[label], found)
    if pairs:
        notes.append(f"No single restaurant can do all of this, so these use two: one delivery, ₹{s.extra_restaurant_fee} extra. Tell the user.")
    if not options:
        notes.append("These dishes exist, but not together within the user's limits. Tell them, and offer to drop or change something.")
    if missing:
        notes.append("Not everything could be found (see not_found). Tell the user before they confirm.")
    if held:
        notes.append("Non-veg for everyone doesn't include those in kept_diet: the user said earlier what they eat. Tell them.")
    now = _now()
    row = OrderPlan(id="pln_" + secrets.token_urlsafe(9), user_id=user.id, people=folks, options=[o.model_dump() for o in options], assigned={},
                    request_text=(user_request or "")[:1000], created_at=now, expires_at=now + timedelta(seconds=s.intent_ttl_seconds))
    db.add(row)
    db.flush()
    return PlanResult(plan_id=row.id, options=options, not_found=missing, people=[_person_out(p) for p in folks],
                      extra_fee_per_restaurant=s.extra_restaurant_fee, note=" ".join(notes),
                      kept_from=list(dict.fromkeys(d.restaurant.name for d, *_ in keep or [])),
                      kept_diet=[f"{p['name']} ({_person_out(p)['limits'][0]})" for p in held])


def _called(w: PlanWantIn) -> str:
    kind, words = catalog.kind_of(w.dish)
    return w.dish if words else {"nonveg": "a non-veg dish", "veg": "a veg dish"}.get(kind, "something suitable")


def _person_out(p: dict) -> dict:
    limits = [] if p["diet"] == "nonveg" else [{"veg": "vegetarian", "jain": "Jain", "eggetarian": "eggetarian"}[p["diet"]]]
    limits += [f"no {a.replace('_', ' ')}" for a in p["allergens"]] + [f"no {n}" for n in p["avoid_names"]]
    return {"name": p["name"], "limits": limits, "max_price": p["max_price"]}


def choose(db: Session, user: User, plan_id: str | None, option: int) -> tuple[OrderPlan, PlanOption]:
    from app.services.orders import as_utc
    stmt = select(OrderPlan).where(OrderPlan.user_id == user.id, OrderPlan.closed_at.is_(None)).order_by(OrderPlan.created_at.desc())
    row = db.scalar(stmt.where(OrderPlan.id == plan_id.strip()) if plan_id else stmt.limit(1))
    if not row or as_utc(row.expires_at) <= _now():
        raise DomainError("PLAN_NOT_FOUND", "No such plan, or it expired. Call plan_order again.")
    if not 1 <= option <= len(row.options):
        raise DomainError("OPTION_NOT_FOUND", f"This plan has {len(row.options)} option(s).")
    for other in db.scalars(select(OrderPlan).where(OrderPlan.user_id == user.id, OrderPlan.closed_at.is_(None), OrderPlan.id != row.id)):
        other.closed_at = _now()
    row.chosen, row.assigned = option, {}
    touch(row)
    db.flush()
    return row, PlanOption(**row.options[option - 1])
