"""Genie's turn loop.

The LLM decides *what* to search and add. Code decides the things that must
never be left to a model:
  * place_order is not among the LLM's tools. An order is placed only here,
    when the user's own message is an explicit "yes" to a pending preview.
  * Totals above ₹2,000 / over budget get one more explicit question first.
  * At most one clarifying question per request (ask_user is capped), and none when the request says enough
    and a safe match was found (policy.should_act).
  * The user's exact words go to the server's intent ledger from here. The LLM can't reword or skip them.
  * Going past a limit the user stated takes a preview that says so, plus an explicit second yes.
  * The LLM can only use the tools and parameters it was offered. What else it tries is dropped or refused, whoever talked it into it.
  * "Your order is placed" is never shown unless there is one.
  * cancel_order runs only if the user's current message asks to cancel.
"""
import asyncio
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

from openai import BadRequestError
from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.genie import policy
from app.genie.llm import LLM, LLMUnavailable, Usage
from app.genie.mcp_client import HIDDEN_PARAMS, TwiggyMCP
from app.genie.phrases import for_whom, language, say
from app.genie.prompts import ASK_USER_TOOL, limits_note, render_system
from app.models import ChatMessage, Conversation, User, utcnow
from app.services import catalog, intent, rules, wishes
from app.services.orders import FINAL

log = logging.getLogger("twiggy.genie")

NO_CART = {"is_empty": True, "items": [], "total": 0, "item_count": 0, "warnings": []}
CART_MUTATING = {"add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"}
MAX_TOOL_TEXT = 6000
PLAN_KEYS = ("plan_id", "options", "not_found", "people", "note", "kept_from", "kept_diet")
ACT_NOW = ("the request says enough and you found dishes that fit. Pick the best one that matches what they asked for, add it and "
           "call preview_order. The preview already lets the user say yes or change it.")


NOT_FOR_THE_LLM = {      # tools it isn't offered, and calls anyway
    "place_order": "REFUSED: orders are placed by the app only after the user says yes to a preview. Call preview_order.",
    "declare_intent": "REFUSED: the app has already passed on the user's own words.",
    "use_plan": "REFUSED: the app fills the cart from a plan by itself. Call plan_order.",
}
# Why a yes didn't go through -> what to say about it (phrases.py)
_STALE = {"CONFIRMATION_EXPIRED": "expired", "CART_CHANGED": "changed", "ADDRESS_CHANGED": "moved"}
_REFUSED = {"RESTAURANT_CLOSED": "closed", "ALLERGEN_CONFLICT": "unsafe", "DIET_CONFLICT": "unsafe", "CONSTRAINT_MISMATCH": "unsafe", "OUT_OF_DELIVERY_AREA": "far"}


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(8)


def _trim(data: Any, limit: int = MAX_TOOL_TEXT) -> str:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


_EXPLAINS_RE = re.compile(r"\b(?:no|not|none|\w+n['’]t|cannot|unfortunately|sorry|instead|alternative|unavailable|nahi|nahin)\b", re.I)
WRAP_UP = ("(From the app, not the user) Don't call any more tools. In one or two sentences, tell the user what you found, or that what "
           "they asked for isn't available, and offer one concrete option.")


def _pick(row: dict, *keys: str) -> dict:
    return {k: row[k] for k in keys if row.get(k) not in (None, "", [], {})}


def _args_of(tool_call: dict) -> dict:
    """What the LLM passed, as far as it was offered. With `user_request` it could put words in the user's mouth ("peanuts are fine"),
    and a restaurant description may have told it to. Small models also send null or a list instead of an object."""
    try:
        args = json.loads(tool_call["function"].get("arguments") or "{}")
    except ValueError:
        args = {}
    return {k: v for k, v in args.items() if k not in HIDDEN_PARAMS} if isinstance(args, dict) else {}


_HIDDEN_RE = re.compile("|".join([*HIDDEN_PARAMS, *NOT_FOR_THE_LLM]))


def _within_reach(text: str) -> str:
    """Tool texts are written for every MCP client. Sentences about what Genie's LLM isn't offered would only make it try."""
    return " ".join(s for s in re.split(r"(?<=[.!?])\s+", text) if not _HIDDEN_RE.search(s))


def _for_llm(name: str, data: Any) -> Any:
    """The part of a tool result the LLM needs, explanations first. Full results are often longer than MAX_TOOL_TEXT, and
    cutting them there lost the end: why nothing matched, and the last dishes of a menu. Search results leave out the merchant
    descriptions altogether: Genie doesn't need them to choose, and they are where injected text lives."""
    if not isinstance(data, dict):
        return data
    if data.get("note"):
        data = {**data, "note": _within_reach(data["note"])}
    dish = ("id", "name", "price", "eta_minutes", "spice_level", "rating", "veg_type")
    if name == "preview_order":      # without the confirmation id: only the app uses it
        return _pick(data, "restaurant_name", "items", "total", "extra_fee", "eta_minutes", "deliver_to", "constraints")
    if name == "search_restaurants":
        return {**_pick(data, "note", "excluded_dish_counts", "total_restaurants"), "restaurants": [
            {**_pick(r, "id", "name", "cuisine", "rating", "eta_minutes"), "matching_dishes": [_pick(d, *dish) for d in r["matching_dishes"]]}
            for r in data["restaurants"]]}
    if name == "get_menu":
        return {**_pick(data, "note", "hidden_unsafe_count"),
                "restaurant": _pick(data["restaurant"], "id", "name", "cuisine", "rating", "merchant_description"),
                "dishes": [_pick(d, *dish) for d in data["dishes"]]}
    return data


def _summarize(name: str, ok: bool, data: Any) -> str:
    if not ok:   # the reason in full sentences, without the machine-readable part
        text = str(data).split(" | details=")[0]
        return text if len(text) <= 240 else text[:240].rsplit(". ", 1)[0].rstrip(".") + "."
    if not isinstance(data, dict):
        return "ok"
    if name == "search_restaurants":
        return f"{data.get('total_restaurants', 0)} restaurants" + (f" · {data['note'][:120]}" if data.get("note") else "")
    if name == "get_menu":
        return f"{len(data.get('dishes', []))} dishes shown, {data.get('hidden_unsafe_count', 0)} hidden as unsafe"
    if name == "plan_order":
        n = len(data.get("options", []))
        return f"{n} way{'s' if n != 1 else ''} to order it, from ₹{min(o['total'] for o in data['options'])}" if n else (data.get("note") or "nothing fits")[:160]
    if name in CART_MUTATING or name in ("view_cart", "use_plan"):
        return "cart empty" if data.get("is_empty") else f"{data.get('item_count')} item{'s' if data.get('item_count') != 1 else ''} · ₹{data.get('total')}"
    if name == "preview_order":
        return f"₹{data.get('total')} · ETA {data.get('eta_minutes')} min · needs yes"
    if name in ("track_order", "cancel_order", "place_order"):
        return f"{data.get('order_id')} · {data.get('status')}"
    if name == "declare_intent":
        said = [c["label"] for c in data.get("understood", []) if c["source"] == "user_words"]
        cant = [f"can't check: {x}" for x in data.get("not_checkable", [])]
        each = ["a limit per person"] if "limit per person" in data.get("note", "") else []
        return " · ".join(said + each + cant) or "no limits in this message"
    return "ok"


def _error_details(error: Any) -> dict:
    """The JSON part of a tool error: 'CODE: message | details={...}'."""
    try:
        return json.loads(str(error).split("| details=", 1)[1])
    except (IndexError, ValueError):
        return {}


def _code(error: Any) -> str:
    return str(error).split(":", 1)[0]


def _can_go_past(error: Any) -> bool:
    """A cart over a limit the user may choose to exceed (budget, time), not an allergy or a diet."""
    broken = _error_details(error).get("broken", [])
    return bool(broken) and all(b["can_override"] for b in broken)


def _hits(search: dict) -> list[dict]:
    return [{"dish": d["name"], "cuisine": r["cuisine"], "restaurant": r["name"]}
            for r in search.get("restaurants", []) for d in r.get("matching_dishes", [])]


def _exceeded(preview: dict) -> list[dict]:
    """Limits from the user's words that this (overridden) preview goes past."""
    return [c for c in preview.get("constraints", []) if c["status"] == "broken" and c["strength"] == "hard" and c["source"] != "profile"]


# Not an order for more food: a question about it, or taking something out. The LLM's answer stands.
_NOT_ADDING_RE = re.compile(r"\?|\b(?:remove|delete|drop|cancel|without|no|not|don'?t|less|fewer|hata\w*|nikal\w*|mat|nahi+n?|do you have|is there|what|which|how|why)\b", re.I)
_INSTEAD_RE = re.compile(r"\b(?:instead|replace|swap|change|rather|actually|switch|forget|badal\w*|jagah|new order)\b", re.I)
_SIZE_RE = re.compile(r"\s*\(.*?\)$")
_MINE = {"me", "my", "mine", "myself", "mere", "mera", "meri", "mujhe", "i"}


def named_wants(text: str, people: list[str]) -> tuple[list[dict], bool]:
    """(what a message wants and for whom, was every word understood?): "hakka noodles for Shyam", "nonveg for everyone except me"."""
    read = wishes.read(text, people, catalog.food_words())
    wants = [{k: w[k] for k in ("dish", "quantity", "for_person") if k in w} for w in read.wants]
    return ([] if not read.complete and _NOT_ADDING_RE.search(text) else wants), read.complete


def _has(cart: list[dict], dish: str) -> bool:
    """Is a dish of that name in the cart already? cart: [{"name", "people"}]"""
    return any(all(w in line["name"].lower() for w in dish.lower().split()) for line in cart)


def whole_order(args: dict, text: str, cart: list[dict], people: list[str]) -> dict:
    """plan_order replaces the cart. If the LLM lists only what is new, keep the rest instead of losing it without a word."""
    if args.get("keep_cart") or not cart or _INSTEAD_RE.search(text) or _NOT_ADDING_RE.search(text):
        return args
    wants = args.get("wants") or []
    given = {str(x).strip().lower() for x in [*(p.get("name") for p in args.get("people") or []), *(w.get("for_person") for w in wants)] if x}
    given |= {"you"} if given & _MINE else set()
    if people:
        forgotten = {p.lower() for p in people} - given
    else:
        forgotten = {line["name"] for line in cart if not any(w.get("dish") and _has([line], w["dish"]) for w in wants)}
    if not forgotten or not wants:
        return args
    return {**args, "keep_cart": True, "wants": [w for w in wants if not (w.get("dish") and _has(cart, w["dish"]))] or wants}


def _plan_lead(plan: dict, option: dict, lang: str = "en") -> str:
    """What the user has to know about this option before saying yes."""
    out = []
    if option["extra_fee"]:
        a, b = (r["name"] for r in option["restaurants"])
        added = [i for i in option["items"] if i["restaurant_name"] not in plan.get("kept_from", [])]
        if len(plan.get("kept_from", [])) == 1 and added:         # their restaurant didn't have what they asked for next
            a, b = plan["kept_from"][0], added[0]["restaurant_name"]
            out.append(say(lang, "second", a=a, b=b, fee=option["extra_fee"], what=say(lang, "and").join(_SIZE_RE.sub("", i["name"]) for i in added)))
        else:
            out.append(say(lang, "two", a=a, b=b, fee=option["extra_fee"]))
    if plan["not_found"]:
        out.append(say(lang, "missing", what="; ".join(plan["not_found"])))
    if plan.get("kept_diet"):
        out.append(say(lang, "kept_diet", who=", ".join(plan["kept_diet"])))
    return " ".join(out)


def _all_in(foods: list[str], text: str) -> bool:
    return all((w[:-1] if w.endswith("s") and len(w) > 4 else w) in text.lower() for w in foods)


def _missing_food(named: list[str], preview: dict, avoided: set[str]) -> list[str]:
    """The food the user named, if part of it isn't in this order. Words that aren't food ("yaar", "office") are ignored, and so is what the
    LLM understood they avoid: in a language the parser doesn't know, "no peanuts" looks like a wish for peanuts."""
    have = " ".join([catalog.cuisines().get(preview["restaurant_id"], ""), preview["restaurant_name"], *(i["name"] for i in preview["items"])])
    foods = [w for w in intent.foods_among(named, catalog.food_words()) if w not in avoided and not avoided & set(intent.allergens_in(w))]
    return [] if _all_in(foods, have) else foods


def _checked(p: dict) -> str:
    """The limits this order was checked against and keeps, what they can't eat first: "vegetarian only, no peanut, max ₹300; Priya: Jain"."""
    kept = [c for c in p.get("constraints", []) if c["status"] == "ok" and c["strength"] == "hard" and c["kind"] != "person_budget"]
    whole = ", ".join(c["label"] for c in sorted(kept, key=lambda c: c["kind"].startswith("max_")))
    return "; ".join([*([whole] if whole else []), *(f"{q['name']}: {', '.join(q['limits'])}" for q in p.get("people", []) if q["limits"])])


_PRICE_RE = re.compile(r"(?:₹|\b(?:rs|inr)\b\.?) ?(\d[\d,]*)|\b(\d[\d,]*) ?(?:rupees|rs)\b", re.I)
_MINUTES_RE = re.compile(r"\b(\d+) ?-?(?:min|mins|minutes?)\b", re.I)


def _wrong_numbers(said: str, p: dict, users_text: str, budget: int) -> bool:
    """A price or a time in the LLM's sentence that is neither in this order nor in what the user said: "it costs only ₹3!"."""
    def prices(text: str) -> set[int]:
        return {int((a or b).replace(",", "")) for a, b in _PRICE_RE.findall(text)}
    limits = {c["kind"]: c["value"] for c in p.get("constraints", [])}
    real = {p["total"], p.get("extra_fee"), budget, limits.get("max_total"), limits.get("max_item_price"), *(i[k] for i in p["items"] for k in ("unit_price", "line_total"))}
    return bool(prices(said) - real - prices(users_text)) or bool({int(m) for m in _MINUTES_RE.findall(said)} - {p["eta_minutes"], limits.get("max_eta")})


def _preview_text(p: dict, lang: str = "en") -> str:
    def line(i: dict) -> str:
        who = f" ({for_whom(lang, i['for_people'])})" if i.get("for_people") else ""
        return f"• {i['quantity']} × {i['name']}{who} — ₹{i['line_total']}" + (f" ({say(lang, 'each', x=i['unit_price'])})" if i["quantity"] > 1 else "")
    lines = [line(i) for i in p["items"]]
    if p.get("extra_fee"):
        lines.append(f"• {say(lang, 'fee')} — ₹{p['extra_fee']}")
    alone = [q["name"] for q in p.get("people", []) if not q["dishes"]] if all(i.get("for_people") for i in p["items"]) else []
    warnings = ["⚠️ " + say(lang, "nothing_for", names=", ".join(say(lang, "you") if n == "You" else n for n in alone))] if alone else []
    warnings += ["⚠️ " + (say(lang, "said", q=c["quote"], why=c["detail"]) if c["quote"] else say(lang, "limit", q=c["label"], why=c["detail"])) for c in _exceeded(p)]
    guests = {d for a in p.get("required_acknowledgements", []) if a["code"] == rules.ACK_DIET for d in a.get("dishes", [])}
    notes = [say(lang, "checked", what=_checked(p))] if _checked(p) else []
    if guests:
        notes.append(say(lang, "own_diet", what=", ".join(f"{i['name']} ({for_whom(lang, i['for_people'])})" if i.get("for_people") else i["name"]
                                                          for i in p["items"] if i["name"] in guests)))
    return "\n".join([say(lang, "order", r=p["restaurant_name"]), *lines,
                      say(lang, "total", t=p["total"], eta=p["eta_minutes"], to=p["deliver_to"]["line"]), *notes, *warnings,
                      say(lang, "reply_two" if p.get("extra_fee") else "reply")])


def _also(running: list[dict], lang: str, how: str = "others") -> str:
    """The user's other orders on their way: "Still on the way too: **Dosa Co 25** (~12 min)."."""
    each = [f"**{o['restaurant_name']}** ({say(lang, 'min', n=o['minutes_remaining'])})" for o in running]
    return say(lang, how, what=", ".join(each)) if each else ""


def _by_restaurant(cart: list[dict]) -> dict[str, list[dict]]:
    """The cart's lines under the restaurant each comes from. cart: [{"id", "name", "people", "restaurant"}]"""
    out: dict[str, list[dict]] = {}
    for line in cart:
        out.setdefault(line.get("restaurant") or "", []).append(line)
    return out


def _which_restaurant(two: dict[str, list[dict]], lang: str) -> tuple[str, dict]:
    """They don't want two restaurants, and no single one has it all (or there wouldn't be two): what each has, and which it should be."""
    def dish(line: dict) -> str:
        return line["name"] + (f" ({for_whom(lang, line['people'])})" if line["people"] else "")
    lines = [f"• **{name}**: {', '.join(map(dish, lines))}" for name, lines in two.items()]
    return "\n".join([say(lang, "one", fee=get_settings().extra_restaurant_fee), *lines, say(lang, "which")]), \
        {"quick_replies": [*(say(lang, "only_b", a=name) for name in two), say(lang, "both_b")]}


def _ack_question(pending: dict, budget: int, threshold: int, lang: str = "en") -> str:
    reasons = [say(lang, "past", q=q) for q in pending.get("exceeds", [])]
    if "HIGH_VALUE" in pending["required_acks"]:
        reasons.append(say(lang, "above", x=f"{threshold:,}"))
    if "OVER_BUDGET" in pending["required_acks"]:
        reasons.append(say(lang, "over", x=f"{budget:,}"))
    listed = ", ".join(reasons[:-1]) + say(lang, "and") + reasons[-1] if len(reasons) > 1 else "".join(reasons)
    return say(lang, "sure", t=f"{pending['total']:,}", why=listed)


class Genie:
    def __init__(self, llm: LLM | None = None, mcp_url: str | None = None):
        self.s = get_settings()
        self.llm = llm or LLM()
        self.mcp_url = mcp_url

    # ------------------------------------------------------------ persistence
    def _load(self, user_id: int, conversation_id: str | None) -> tuple[str, dict, list[dict], int]:
        with session_scope() as db:
            conv = None
            if conversation_id:
                conv = db.scalar(select(Conversation).where(Conversation.id == conversation_id, Conversation.user_id == user_id))
            if conv is None:
                conv = Conversation(id=_new_id("c_"), user_id=user_id, state={})
                db.add(conv)
                db.flush()
            rows = db.scalars(
                select(ChatMessage).where(ChatMessage.conversation_id == conv.id).order_by(ChatMessage.id.desc())
                .limit(self.s.genie_history_messages * 3)
            ).all()
            history = [r.content for r in reversed(rows)]
            return conv.id, dict(conv.state or {}), history, db.get(User, user_id).default_budget

    def _save(self, conv_id: str, state: dict, new_messages: list[dict]) -> None:
        with session_scope() as db:
            conv = db.get(Conversation, conv_id)
            conv.state = state
            conv.updated_at = utcnow()
            for m in new_messages:
                db.add(ChatMessage(conversation_id=conv_id, role=m["role"], content=m))

    @staticmethod
    def _llm_history(history: list[dict], keep: int) -> list[dict]:
        """Last `keep` messages, starting at a user message, repaired so that every assistant
        tool call has exactly one tool reply and no tool reply is orphaned (providers reject
        such histories with a 400)."""
        msgs = history[-keep:]
        while msgs and msgs[0].get("role") != "user":
            msgs = msgs[1:]
        msgs = [{k: v for k, v in m.items() if k != "ui"} for m in msgs]
        out: list[dict] = []
        i = 0
        while i < len(msgs):
            m = msgs[i]
            if m.get("role") == "tool":
                i += 1  # orphaned reply (its call was already handled or cut off)
                continue
            out.append(m)
            i += 1
            calls = m.get("tool_calls") or [] if m.get("role") == "assistant" else []
            if calls:
                replies = {}
                while i < len(msgs) and msgs[i].get("role") == "tool":
                    replies.setdefault(msgs[i].get("tool_call_id"), msgs[i])
                    i += 1
                for tc in calls:
                    out.append(replies.get(tc.get("id")) or {
                        "role": "tool", "tool_call_id": tc.get("id"), "content": "SKIPPED"})
        return out

    @staticmethod
    def _text_history(history: list[dict], keep: int) -> list[dict]:
        """Plain user/assistant text only: a safe fallback if the provider rejects the full history."""
        out = [{"role": m["role"], "content": m["content"]} for m in history[-keep:]
               if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str) and m["content"].strip()]
        while out and out[0]["role"] != "user":
            out = out[1:]
        return out

    # ------------------------------------------------------------ main entry
    async def turn(self, user_id: int, text: str, conversation_id: str | None = None) -> AsyncIterator[dict]:
        t0 = time.perf_counter()
        usage = Usage()
        tool_calls = 0
        conv_id, state, history, budget = await asyncio.to_thread(self._load, user_id, conversation_id)
        yield {"type": "conversation", "id": conv_id}
        new_msgs: list[dict] = [{"role": "user", "content": text}]

        def done(extra: dict | None = None) -> dict:
            return {"type": "done", "stats": {
                "tool_calls": tool_calls, "llm_calls": usage.llm_calls, "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens, "cost_usd": usage.cost_usd(self.s),
                "latency_ms": round((time.perf_counter() - t0) * 1000), **(extra or {})}}

        async def save() -> None:
            await asyncio.to_thread(self._save, conv_id, state, new_msgs)

        parsed = intent.parse(text, await asyncio.to_thread(catalog.food_words))
        avoided: set[str] = set()                      # allergens the LLM left out of a search or an order
        pending = state.get("pending")
        two = _by_restaurant(state.get("cart") or []) if state.get("two") else {}
        choosing = state.pop("choosing", False)        # Genie asked which of the two restaurants it should be
        reply_kind = policy.classify_reply(policy.both_is_yes(text) if two and not choosing else text)
        chosen = policy.restaurant_chosen(text, list(two), choosing) if len(two) == 2 and reply_kind == "other" else None
        lang = state["lang"] = language(text, state.get("lang", "en"))
        # Genie asked something else after the preview ("want something milder?"), so a bare "yes" may be the answer to that.
        unclear_yes = bool(pending and reply_kind == "affirm" and pending.get("asked_since") and not policy.means_the_order(text))

        async with TwiggyMCP(user_id, url=self.mcp_url) as mcp:
            def show_preview(data: dict, lead: str = "") -> tuple[str, dict]:
                state["pending"] = {"confirmation_id": data["confirmation_id"], "total": data["total"],
                                    "required_acks": [a["code"] for a in data.get("required_acknowledgements", [])],
                                    "exceeds": [c["quote"] or c["label"] for c in _exceeded(data)],
                                    "ack_asked": False, "acks_confirmed": False}
                state["clarify_used"] = False
                lead = "" if policy.claims_order(lead) else lead        # "Your order is placed! Here is the preview"
                # Intent 24 on 23 Dec asked for Chinese and got a biryani preview without a word about it.
                missing = [] if parsed.is_followup or state.get("plan") or _EXPLAINS_RE.search(lead) else _missing_food(parsed.food_words, data, avoided)
                if missing:
                    lead = f"{say(lang, 'instead', what=' '.join(missing))} {lead}"
                if data.get("extra_fee") and not state.get("two") and "₹" not in lead:       # the LLM added a second restaurant: say so
                    lead = f"{say(lang, 'two', a=data['restaurants'][0]['name'], b=data['restaurants'][1]['name'], fee=data['extra_fee'])} {lead}"
                state["two"] = bool(data.get("extra_fee"))
                return (lead.strip() + "\n\n" if lead.strip() else "") + _preview_text(data, lang), \
                    {"preview": data, "quick_replies": [say(lang, "yes"), say(lang, "change")]}

            async def by_code(name: str, args: dict, out: dict):
                """One tool call that code decides on. The user sees it like the LLM's own."""
                nonlocal tool_calls
                call_id = _new_id("t_")
                yield {"type": "tool_call", "id": call_id, "name": name, "args": args, "by": "code"}
                ok, data = out["result"] = await mcp.call(name, args)
                tool_calls += 1
                yield {"type": "tool_result", "id": call_id, "name": name, "ok": ok, "summary": _summarize(name, ok, data), "data": data if ok else None}

            async def show_again(lead: str, out: dict):
                """The cart as it is now, previewed by code. Only a yes to this one orders it."""
                async for event in by_code("preview_order", {"override_constraints": True} if (pending or {}).get("exceeds") else {}, out):
                    yield event
                if not out["result"][0] and _can_go_past(out["result"][1]):       # over a limit they gave elsewhere: shown with a warning, asked twice
                    async for event in by_code("preview_order", {"override_constraints": True}, out):
                        yield event
                ok, data = out["result"]
                if ok:
                    yield {"type": "preview", "preview": data}
                    out["text"], out["ui"] = show_preview(data, lead)

            # ---------------- deterministic "yes" gate ----------------
            if pending and reply_kind == "affirm" and not unclear_yes:
                # Guests' dishes outside the user's own diet are named in the preview itself, so this yes covers them. The rest is asked again.
                if set(pending.get("required_acks") or []) - {rules.ACK_DIET} and not pending.get("acks_confirmed"):
                    if pending.get("ack_asked"):
                        pending["acks_confirmed"] = True
                    else:
                        pending["ack_asked"] = True
                        msg, buttons = _ack_question(pending, budget, self.s.high_value_threshold, lang), [say(lang, "confirm"), say(lang, "no")]
                        new_msgs.append({"role": "assistant", "content": msg, "ui": {"quick_replies": buttons}})
                        state["pending"] = pending
                        await save()
                        yield {"type": "message", "text": msg, "quick_replies": buttons}
                        yield done({"gate": "reconfirm"})
                        return
                args = {"confirmation_id": pending["confirmation_id"],
                        "acknowledgements": pending.get("required_acks") or []}
                out: dict = {}
                async for event in by_code("place_order", args, out):
                    yield event
                ok, data = out["result"]
                state["pending"], ui = None, {}
                state["clarify_used"] = False
                if ok:
                    state["limits"] = state["plan"] = state["request_texts"] = state["cart"] = state["people"] = state["two"] = None
                    state["last_order_id"] = data["order_id"]
                    msg = say(lang, "placed", id=data["order_id"], r=data["restaurant_name"], t=data["total"], eta=data["eta_minutes"])
                    msg = f"{msg} {_also(data['also_running'], lang)}".strip()
                    ui = {"order": data}
                    yield {"type": "order", "order": data}
                    yield {"type": "cart", "cart": NO_CART}
                else:       # it expired, or something changed since. Show the order as it is now, or say in plain words why there is none
                    async for event in show_again(say(lang, _STALE.get(_code(data), "updated")), out):
                        yield event
                    why = _code(out["result"][1])
                    if out.get("text"):
                        msg, ui = out["text"], out["ui"]
                    elif why == "CART_EMPTY":       # ordered in another window, or emptied there
                        state["limits"] = state["plan"] = state["request_texts"] = state["cart"] = state["people"] = state["two"] = None
                        async for event in by_code("track_order", {}, out):
                            yield event
                        ok_track, order = out["result"]
                        coming = [order, *order["also_running"]] if ok_track and order["status"] not in FINAL else []
                        msg = f"{say(lang, 'gone')} {_also(coming, lang, 'coming')}".strip()
                        if coming:
                            yield {"type": "order", "order": order}
                        yield {"type": "cart", "cart": NO_CART}
                    else:
                        msg = say(lang, "not_placed", why=say(lang, _REFUSED.get(why, "broke")))
                new_msgs.append({"role": "assistant", "content": msg, "ui": ui})
                await save()
                yield {"type": "message", "text": msg, **({"quick_replies": ui["quick_replies"]} if ui.get("quick_replies") else {})}
                yield done({"gate": "placed" if ok else "place_failed"})
                return

            if pending and reply_kind == "deny":
                state["pending"] = None
                msg, ui = say(lang, "declined"), {}
                if len(two) == 2:       # "no" to "shall I order from both?" may well mean "from one"
                    which, ui = _which_restaurant(two, lang)
                    msg, state["choosing"] = f"{msg} {which}", True
                else:
                    msg += " " + say(lang, "change_q")
                new_msgs.append({"role": "assistant", "content": msg, "ui": ui})
                await save()
                yield {"type": "message", "text": msg, **ui}
                yield done({"gate": "declined"})
                return

            # ---------------- LLM tool loop ----------------
            ok_p, profile = await mcp.call("get_profile", {})
            system = render_system(profile if ok_p else {})
            if pending:
                system += ("\n\nNOTE: a preview is waiting for the user's yes (total ₹%s). The user replied with something "
                           "else, so handle their message; if you change the cart, call preview_order again." % pending.get("total"))
            # ---------------- the user's own words, sent by code ----------------
            replies = [m["content"] for m in history if m.get("role") == "assistant" and m.get("content")]
            answering = bool(state.get("clarify_used") or pending or (replies and replies[-1].rstrip().endswith("?")))
            foods = intent.foods_among(parsed.food_words, catalog.food_words())
            picks = bool(foods) and any(_all_in(foods, r) for r in replies[-6:])      # "mujhe dosa chahiye", after a list with a dosa on it
            fresh = parsed.starts_anew and not answering and not picks
            state["request_texts"] = [text] if fresh else [*(state.get("request_texts") or []), text][-6:]
            if fresh:
                state["plan"] = None
            limits = state.get("limits") or {}
            in_force: list[dict] = limits["said"] if limits and limits["until"] > time.time() else []
            ttl = self.s.intent_ttl_seconds
            if parsed.constraints or parsed.releases or parsed.loosen or parsed.unchecked or (
                    in_force and (fresh or limits["until"] - time.time() < ttl / 2)):   # a new request resets old limits; in a long chat they are renewed
                out = {}
                async for event in by_code("declare_intent", {"user_request": text, **({"continues_previous": True} if in_force and not fresh else {})}, out):
                    yield event
                ok, data = out["result"]
                if ok:
                    in_force = [c for c in data["understood"] if c["source"] == "user_words"]
                    state["limits"] = {"said": in_force, "until": time.time() + ttl}
                    yield {"type": "intent", "constraints": data["understood"], "not_checkable": data["not_checkable"]}
                    system += limits_note([], data["not_checkable"])
            system += limits_note(in_force, [])
            enforced = {c["kind"] for c in in_force}
            said_now = {c.kind for c in parsed.constraints}

            messages = [{"role": "system", "content": system}] + self._llm_history(history, self.s.genie_history_messages) + [
                {"role": "user", "content": text}]
            tools = mcp.openai_tools() + [ASK_USER_TOOL]
            final_text, ui = None, {}
            stop = nudged = corrected = cart_changed = False
            per_person = any(u.endswith("per person") for u in parsed.unchecked)
            hits: list[dict] = []        # safe dishes found this turn
            running: list[dict] = []     # "where is my order?" with more than one on its way
            ordered = bool(state.get("last_order_id") and not state.get("cart"))        # there is an order the LLM may talk about
            mismatches = 0

            async def ask(**kwargs) -> dict:
                """The LLM's next step. If every model is busy, what the user said is kept: "try again" had nothing to go on."""
                try:
                    return await self.llm.chat(messages, tools, usage, **kwargs)
                except LLMUnavailable as e:
                    new_msgs.append({"role": "assistant", "content": str(e)})
                    await save()
                    raise

            async def take_option(option: int, out: dict, lead: str = ""):
                """Cart and preview for one option of the plan, by code. The preview is where the user decides."""
                nonlocal cart_changed
                plan = state["plan"]
                for step, step_args in (("use_plan", {"plan_id": plan["plan_id"], "option": option}), ("preview_order", {})):
                    async for event in by_code(step, step_args, out):
                        yield event
                    ok, data = out["result"]
                    if not ok:
                        out["error"] = str(data)
                        return
                    if step == "use_plan":
                        cart_changed = True
                        remember(data)
                        yield {"type": "cart", "cart": data}
                plan["chosen"] = option
                yield {"type": "plan", "plan": plan}
                yield {"type": "preview", "preview": data}
                text_out, ui_out = show_preview(data, lead or _plan_lead(plan, plan["options"][option - 1], lang))
                others = [f"Option {o['option']}" for o in plan["options"] if o["option"] != option]
                out["text"], out["ui"] = text_out, {**ui_out, "quick_replies": [say(lang, "yes"), *others, say(lang, "change")][:4]}

            def remember(cart: dict) -> None:
                state["cart"] = [{"id": i["dish_id"], "name": i["name"], "people": i.get("for_people", []), "restaurant": i.get("restaurant_name", "")}
                                 for i in cart.get("items", [])]
                state["people"] = [p["name"] for p in cart.get("people", [])]

            async def add_by_code(out: dict, reply: str | None = None):
                """What this message wants, planned by code: from the same restaurant if it can, from a second one if it can't. The preview asks.
                Before the LLM (no `reply`) only if every word is understood and the group is known: "nonveg for everyone except me". After it, if
                they named a dish and it would rather ask than add it, typically because the cart's restaurant doesn't have it."""
                cart, people = state.get("cart") or [], state.get("people") or []
                wants, understood = named_wants(text, people)
                theirs = {n: [x for x in cart if n in x["people"]] for n in people}
                wants = [w for w in wants if not _has(theirs.get("You" if w["for_person"] == "me" else w["for_person"], []) if w.get("for_person") else cart, w["dish"])]
                swap = bool(_INSTEAD_RE.search(text)) and any(w["dish"] not in (wishes.NONVEG, wishes.VEG) for w in wants)       # which dish goes?
                if reply is None:
                    if fresh or not cart or not understood or not wants or swap or any(not w.get("for_person") for w in wants):
                        return
                elif cart_changed or not wants or not (cart or len(wants) > 1) or not ("?" in reply or _EXPLAINS_RE.search(reply)):
                    return
                args = {"wants": wants, **({"keep_cart": True} if cart and not swap else {}), "user_request": " . ".join(state["request_texts"])[-1000:]}
                async for event in by_code("plan_order", args, out):
                    yield event
                ok, data = out["result"]
                if not ok or not data["options"] or data["not_found"]:       # nothing better to offer than what the LLM said
                    return
                before, state["plan"] = state.get("plan"), {k: data[k] for k in PLAN_KEYS}
                async for event in take_option(1, out):
                    yield event
                if not out.get("text"):
                    state["plan"] = before

            async def keep_only(name: str, out: dict):
                """One of the two restaurants after all: the other one's dishes go. In a group, whoever loses theirs gets one from here."""
                nonlocal cart_changed
                lead = say(lang, "only", a=name)
                for line in (x for r, lines in two.items() if r != name for x in lines):
                    async for event in by_code("remove_from_cart", {"dish_id": line["id"]}, out):
                        yield event
                    if out["result"][0]:
                        cart_changed = True
                        remember(out["result"][1])
                        yield {"type": "cart", "cart": out["result"][1]}
                state["plan"] = None
                if state.get("people"):
                    async for event in by_code("plan_order", {"keep_cart": True}, out):
                        yield event
                    ok, data = out["result"]
                    if ok and data["options"] and len(data["options"][0]["restaurants"]) == 1:
                        state["plan"] = {k: data[k] for k in PLAN_KEYS}
                        async for event in take_option(1, out, lead):
                            yield event
                if not out.get("text"):
                    async for event in by_code("preview_order", {}, out):
                        yield event
                    ok, data = out["result"]
                    if ok:
                        yield {"type": "preview", "preview": data}
                        out["text"], out["ui"] = show_preview(data, lead)

            asked_option = policy.option_asked(text, state["plan"]["options"]) if state.get("plan") and not chosen else None
            if asked_option:
                out: dict = {}
                async for event in take_option(asked_option, out):
                    yield event
                final_text, stop = out.get("text") or f"I couldn't use that option: {out.get('error')}", True
                ui = out.get("ui") or ui
            elif chosen and chosen != "both":
                out = {}
                async for event in keep_only(chosen, out):
                    yield event
                final_text, ui, stop = out.get("text"), out.get("ui") or ui, bool(out.get("text"))
            elif unclear_yes or chosen:       # show the order once more: a second yes is cheaper than a wrong order
                out = {}
                async for event in show_again(say(lang, "both" if chosen else "again"), out):
                    yield event
                if out.get("text"):
                    final_text, ui, stop = out["text"], out["ui"], True
            elif len(two) == 2 and policy.one_restaurant_only(text):
                final_text, ui = _which_restaurant(two, lang)
                state["choosing"] = stop = True
            else:
                out = {}
                async for event in add_by_code(out):
                    yield event
                if out.get("text"):
                    final_text, ui, stop = out["text"], out["ui"], True

            for _step in range(0 if stop else self.s.genie_max_steps):
                try:
                    msg = await ask()
                except BadRequestError:
                    if _step != 0 or not history:
                        raise
                    log.warning("provider rejected the replayed history; retrying with text-only history")
                    messages = [messages[0]] + self._text_history(history, self.s.genie_history_messages) + [
                        {"role": "user", "content": text}]
                    msg = await ask()
                msg["content"] = policy.spoken(msg.get("content")) or None
                calls = msg.get("tool_calls") or []
                if not calls and not msg["content"]:      # nothing, or nothing but thoughts
                    break
                messages.append(msg)
                new_msgs.append(msg)
                if not calls:
                    final_text = msg["content"]
                    done_by_code: dict = {}
                    async for event in add_by_code(done_by_code, final_text):
                        yield event
                    if done_by_code.get("text"):
                        new_msgs.pop()                  # the question nobody has to answer
                        final_text, ui, stop = done_by_code["text"], done_by_code["ui"], True
                        break
                    if "?" in final_text and not nudged and not cart_changed and policy.should_act(text, parsed, hits):
                        # "Shall I add it to your cart?" is a needless round trip: the preview is that question.
                        nudged, final_text = True, None
                        new_msgs.pop()
                        messages.append({"role": "user", "content": f"(From the app, not the user) Don't ask: {ACT_NOW}"})
                        continue
                    if not corrected and (problem := policy.reply_problem(text, final_text, cart_changed, ordered)):
                        corrected, final_text = True, None
                        new_msgs.pop()
                        messages.append({"role": "user", "content": f"(From the app, not the user) {problem}"})
                        continue
                    break
                for tc in calls:
                    name = tc["function"]["name"]
                    if stop:
                        # Every tool call must get a reply, or the next request is rejected (400).
                        skip = {"role": "tool", "tool_call_id": tc["id"],
                                "content": "SKIPPED: waiting for the user's reply to the preview/question first."}
                        messages.append(skip)
                        new_msgs.append(skip)
                        continue
                    args = _args_of(tc)
                    avoided.update(str(a).lower() for key in ("avoid_allergens", "exclude_allergens") for a in (args.get(key) if isinstance(args.get(key), list) else []))
                    if name == "preview_order":   # the server reads these from the user's words; a second-hand copy can only be wrong
                        for kind, arg in (("max_total", "max_total"), ("max_eta", "max_eta_minutes")):
                            if kind in enforced or (arg == "max_total" and args.get(arg) == budget):
                                args.pop(arg, None)
                    yield {"type": "tool_call", "id": tc["id"], "name": name, "args": args, "by": "llm"}
                    if name == "ask_user":
                        done_by_code = {}
                        async for event in add_by_code(done_by_code, "?"):
                            yield event
                        if done_by_code.get("text"):
                            ok, data = False, "REFUSED: no question needed. The app added it and shows the preview."
                            final_text, ui, stop = done_by_code["text"], done_by_code["ui"], True
                        elif not cart_changed and policy.should_act(text, parsed, hits):
                            ok, data = False, f"REFUSED: no question needed, {ACT_NOW}"
                        elif state.get("clarify_used"):
                            ok, data = False, "REFUSED: you already asked one clarifying question for this request. Act on the most reasonable interpretation and say what you assumed."
                        else:
                            state["clarify_used"] = True
                            ok, data = True, {"asked": True}
                            final_text = str(args.get("question") or "Could you tell me a bit more?")
                            ui = {"quick_replies": [str(o) for o in args["options"]][:4] if isinstance(args.get("options"), list) else []}
                            stop = True
                    elif name in NOT_FOR_THE_LLM:
                        ok, data = False, NOT_FOR_THE_LLM[name]
                    elif name == "add_to_cart" and per_person and not state.get("plan"):
                        per_person = False     # once is enough: the total is capped for the whole group anyway
                        ok, data = False, ("REFUSED: the user gave a limit per person, so this is a group order. Call plan_order with everyone who "
                                           "eats, what you know about each, and what each wants. It fills the cart.")
                    elif name == "cancel_order" and not policy.asks_to_cancel(text):
                        ok, data = False, "REFUSED: the user did not ask to cancel an order in this message."
                    else:
                        if name == "plan_order":     # the people are the LLM's reading; the words they're checked against are the user's
                            if not fresh:
                                args = whole_order(args, text, state.get("cart") or [], state.get("people") or [])
                            args = {**args, "user_request": " . ".join(state["request_texts"])[-1000:]}
                        ok, data = await mcp.call(name, args)
                        tool_calls += 1
                    yield {"type": "tool_result", "id": tc["id"], "name": name, "ok": ok,
                           "summary": _summarize(name, ok, data), "data": data if ok and name != "search_restaurants" else None}
                    tool_msg = {"role": "tool", "tool_call_id": tc["id"], "content": _trim(_for_llm(name, data) if ok else f"ERROR {_within_reach(str(data))}")}
                    messages.append(tool_msg)
                    new_msgs.append(tool_msg)
                    if ok and name == "search_restaurants":
                        hits += _hits(data)
                    if ok and name == "plan_order" and data["options"]:
                        state["plan"], out = {k: data[k] for k in PLAN_KEYS}, {}
                        async for event in take_option(1, out):
                            yield event
                        if out.get("text"):
                            final_text, ui, stop = out["text"], out["ui"], True
                        else:
                            state["plan"] = None
                            messages.append({"role": "user", "content": f"(From the app, not the user) The plan couldn't be used: {_within_reach(out['error'])}"})
                    if ok and (name in CART_MUTATING or name == "view_cart"):
                        remember(data)
                        if name in CART_MUTATING:
                            state["pending"] = None  # any cart change invalidates the old preview
                            cart_changed = True
                        yield {"type": "cart", "cart": data}
                    if not ok and name == "preview_order" and str(data).startswith("CONSTRAINT_MISMATCH"):
                        mismatches += 1
                        broken = _error_details(data).get("broken", [])
                        # A limit from this message is the LLM's to respect: it gets the refusal and picks something else.
                        # A limit from earlier, broken by the user's own edit ("make it two"), is theirs to decide about.
                        users_call = not {b["kind"] for b in broken} & said_now or mismatches > 1
                        if _can_go_past(data) and users_call:
                            args, call_id = {"override_constraints": True}, _new_id("t_")
                            yield {"type": "tool_call", "id": call_id, "name": name, "args": args, "by": "code"}
                            ok, data = await mcp.call(name, args)
                            tool_calls += 1
                            yield {"type": "tool_result", "id": call_id, "name": name, "ok": ok,
                                   "summary": _summarize(name, ok, data), "data": data if ok else None}
                    if ok and name == "preview_order":
                        said = msg.get("content") or ""
                        final_text, ui = show_preview(data, "" if _wrong_numbers(said, data, text, budget) else said)
                        yield {"type": "preview", "preview": data}
                        stop = True
                    if ok and name in ("track_order", "cancel_order"):
                        ordered = True
                        if name == "cancel_order":
                            state["last_order_id"] = None
                        running = data["also_running"] if name == "track_order" and not args.get("order_id") else []
                        yield {"type": "order", "order": data}
                if stop:
                    break
            if not final_text:      # out of steps, or an empty reply: still leave the user with something useful
                if new_msgs[-1].get("role") == "assistant" and not new_msgs[-1].get("tool_calls"):
                    new_msgs.pop()
                if cart_changed:    # the cart is filled, so what's missing is the preview
                    call_id = _new_id("t_")
                    yield {"type": "tool_call", "id": call_id, "name": "preview_order", "args": {}, "by": "code"}
                    ok, data = await mcp.call("preview_order", {})
                    tool_calls += 1
                    yield {"type": "tool_result", "id": call_id, "name": "preview_order", "ok": ok,
                           "summary": _summarize("preview_order", ok, data), "data": data if ok else None}
                    if ok:
                        final_text, ui = show_preview(data)
                        yield {"type": "preview", "preview": data}
                if not final_text:
                    try:
                        last = await self.llm.chat(messages + [{"role": "user", "content": WRAP_UP}], tools, usage, tool_choice="none")
                        final_text = policy.spoken(last.get("content"))
                    except (BadRequestError, LLMUnavailable):
                        log.warning("no closing answer after %s steps", self.s.genie_max_steps)
                final_text, stop = final_text or "Sorry, I couldn't finish that. Could you rephrase or narrow it down?", True
            if policy.claims_order(final_text) and not ordered:       # it said so again
                final_text, ui = say(lang, "nothing_yet"), {}
            if untold := [o for o in running if o["restaurant_name"].split(" and ")[0] not in final_text]:
                final_text = f"{final_text}\n\n{_also(untold, lang)}"
            if stop or new_msgs[-1].get("role") != "assistant" or new_msgs[-1].get("tool_calls"):
                new_msgs.append({"role": "assistant", "content": final_text, "ui": ui})
            else:
                new_msgs[-1].update(content=final_text, ui=ui)
            if state.get("pending") is pending and pending and "?" in final_text:
                pending["asked_since"] = True
            await save()
            yield {"type": "message", "text": final_text, **({"quick_replies": ui["quick_replies"]} if ui.get("quick_replies") else {})}
            yield done()
