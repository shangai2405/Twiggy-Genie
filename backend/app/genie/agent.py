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
  * cancel_order runs only if the user's current message asks to cancel.
"""
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Any

from openai import BadRequestError
from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.genie import policy
from app.genie.llm import LLM, LLMUnavailable, Usage
from app.genie.mcp_client import TwiggyMCP
from app.genie.phrases import for_whom, language, say
from app.genie.prompts import ASK_USER_TOOL, limits_note, render_system
from app.models import ChatMessage, Conversation, Dish, Restaurant, User, utcnow
from app.services import intent

log = logging.getLogger("twiggy.genie")

CART_MUTATING = {"add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"}
MAX_TOOL_TEXT = 6000
PLAN_KEYS = ("plan_id", "options", "not_found", "people", "note", "kept_from")
ACT_NOW = ("the request says enough and you found dishes that fit. Pick the best one that matches what they asked for, add it and "
           "call preview_order. The preview already lets the user say yes or change it.")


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


def _for_llm(name: str, data: Any) -> Any:
    """The part of a tool result the LLM needs, explanations first. Full results are often longer than MAX_TOOL_TEXT, and
    cutting them there lost the end: why nothing matched, and the last dishes of a menu. Search results leave out the merchant
    descriptions altogether: Genie doesn't need them to choose, and they are where injected text lives."""
    if not isinstance(data, dict):
        return data
    dish = ("id", "name", "price", "eta_minutes", "spice_level", "rating", "veg_type")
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


def _hits(search: dict) -> list[dict]:
    return [{"dish": d["name"], "cuisine": r["cuisine"], "restaurant": r["name"]}
            for r in search.get("restaurants", []) for d in r.get("matching_dishes", [])]


def _exceeded(preview: dict) -> list[dict]:
    """Limits from the user's words that this (overridden) preview goes past."""
    return [c for c in preview.get("constraints", []) if c["status"] == "broken" and c["strength"] == "hard" and c["source"] != "profile"]


# Foods people ask for that aren't on Twiggy at all, so "is it a food word?" can't be answered from the menu alone.
_OTHER_FOODS = ("pizza burger pasta sushi momo sandwich shawarma taco fries soup coffee tea chai juice coke cola naan roti bread "
                "chips popcorn pav vadapav poha maggi ramen waffle pancake croissant steak kebab").split()


# Not an order for more food: a question about it, or taking something out. The LLM's answer stands.
_NOT_ADDING_RE = re.compile(r"\?|\b(?:remove|delete|drop|cancel|without|no|not|don'?t|less|fewer|hata\w*|nikal\w*|mat|nahi+n?|do you have|is there|what|which|how|why)\b", re.I)
_PARTS_RE = re.compile(r"[,;.&+\n]|\b(?:and|aur|plus|also|along with)\b", re.I)
_INSTEAD_RE = re.compile(r"\b(?:instead|replace|swap|change|rather|actually|switch|forget|badal\w*|jagah|new order)\b", re.I)
_SIZE_RE = re.compile(r"\s*\(.*?\)$")
_MINE = {"me", "my", "mine", "myself", "mere", "mera", "meri", "mujhe", "i"}


def named_wants(text: str, people: list[str]) -> list[dict]:
    """The foods a message names, and for whom: "hakka noodles for Shyam and biryani for Raj". Only words from the menus count."""
    if _NOT_ADDING_RE.search(text):
        return []
    wants, whose = [], None
    first = {p.split()[0].lower(): p for p in people if p != "You"}
    for part in _PARTS_RE.split(text):
        read = intent.parse(part)
        words = read.food_words
        said = set(re.findall(r"\w+", part.lower()))
        whose = next((first[w] for w in first if w in said), None) or ("me" if people and said & _MINE else None) or whose
        food = [w for w in words if w not in first and re.search(rf"\b{re.escape(w[:-1] if w.endswith('s') and len(w) > 4 else w)}s?\b", _menu_words())]
        if food:
            count = min([c.value for c in read.get("quantity")] or [1])
            wants.append({"dish": " ".join(food), "quantity": count, **({"for_person": whose} if whose else {})})
    return wants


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


@lru_cache(maxsize=1)
def _menu_words() -> str:
    with session_scope() as db:
        words = " ".join([*db.scalars(select(Dish.name).distinct()), *db.scalars(select(Restaurant.cuisine).distinct()), *_OTHER_FOODS])
    return re.sub(r"\(.*?\)|\bstreet\b", "", words.lower())    # "(Large)", "(Special)" and "Street Food" don't name a food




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
    return " ".join(out)


def _missing_food(named: list[str], preview: dict) -> list[str]:
    """The food the user named, if part of it isn't in this order. Words that aren't food ("yaar", "office") are ignored."""
    with session_scope() as db:
        cuisine = db.get(Restaurant, preview["restaurant_id"]).cuisine
    have = " ".join([cuisine, preview["restaurant_name"], *(i["name"] for i in preview["items"])]).lower()
    stems = {w: w[:-1] if w.endswith("s") and len(w) > 4 else w for w in named}
    foods = [w for w, stem in stems.items() if re.search(rf"\b{re.escape(stem)}s?\b", _menu_words())]
    return foods if any(stems[w] not in have for w in foods) else []


def _preview_text(p: dict, lang: str = "en") -> str:
    lines = [f"• {i['quantity']} × {i['name']}{f' ({for_whom(lang, i["for_people"])})' if i.get('for_people') else ''} — ₹{i['line_total']}" for i in p["items"]]
    if p.get("extra_fee"):
        lines.append(f"• {say(lang, 'fee')} — ₹{p['extra_fee']}")
    alone = [q["name"] for q in p.get("people", []) if not q["dishes"]] if all(i.get("for_people") for i in p["items"]) else []
    warnings = ["⚠️ " + say(lang, "nothing_for", names=", ".join(say(lang, "you") if n == "You" else n for n in alone))] if alone else []
    warnings += ["⚠️ " + (say(lang, "said", q=c["quote"], why=c["detail"]) if c["quote"] else say(lang, "limit", q=c["label"], why=c["detail"])) for c in _exceeded(p)]
    return "\n".join([say(lang, "order", r=p["restaurant_name"]), *lines,
                      say(lang, "total", t=p["total"], eta=p["eta_minutes"], to=p["deliver_to"]["line"]), *warnings,
                      say(lang, "reply_two" if p.get("extra_fee") else "reply")])


def _also(running: list[dict], lang: str) -> str:
    """The user's other orders on their way: "Still on the way too: **Dosa Co 25** (~12 min)."."""
    each = [f"**{o['restaurant_name']}** ({say(lang, 'min', n=o['minutes_remaining'])})" for o in running]
    return say(lang, "others", what=", ".join(each)) if each else ""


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
    def _load(self, user_id: int, conversation_id: str | None) -> tuple[str, dict, list[dict]]:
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
            return conv.id, dict(conv.state or {}), history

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
        conv_id, state, history = self._load(user_id, conversation_id)
        yield {"type": "conversation", "id": conv_id}
        new_msgs: list[dict] = [{"role": "user", "content": text}]

        def done(extra: dict | None = None) -> dict:
            return {"type": "done", "stats": {
                "tool_calls": tool_calls, "llm_calls": usage.llm_calls, "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens, "cost_usd": usage.cost_usd(self.s),
                "latency_ms": round((time.perf_counter() - t0) * 1000), **(extra or {})}}

        with session_scope() as db:
            user = db.get(User, user_id)
            budget = user.default_budget

        pending = state.get("pending")
        two = _by_restaurant(state.get("cart") or []) if state.get("two") else {}
        choosing = state.pop("choosing", False)        # Genie asked which of the two restaurants it should be
        reply_kind = policy.classify_reply(policy.both_is_yes(text) if two and not choosing else text)
        chosen = policy.restaurant_chosen(text, list(two), choosing) if len(two) == 2 and reply_kind == "other" else None
        lang = state["lang"] = language(text, state.get("lang", "en"))
        # Genie asked something else after the preview ("want something milder?"), so a bare "yes" may be the answer to that.
        unclear_yes = bool(pending and reply_kind == "affirm" and pending.get("asked_since") and not policy.means_the_order(text))

        async with TwiggyMCP(user_id, url=self.mcp_url) as mcp:
            # ---------------- deterministic "yes" gate ----------------
            if pending and reply_kind == "affirm" and not unclear_yes:
                if pending.get("required_acks") and not pending.get("acks_confirmed"):
                    if pending.get("ack_asked"):
                        pending["acks_confirmed"] = True
                    else:
                        pending["ack_asked"] = True
                        msg, buttons = _ack_question(pending, budget, self.s.high_value_threshold, lang), [say(lang, "confirm"), say(lang, "no")]
                        new_msgs.append({"role": "assistant", "content": msg, "ui": {"quick_replies": buttons}})
                        state["pending"] = pending
                        self._save(conv_id, state, new_msgs)
                        yield {"type": "message", "text": msg, "quick_replies": buttons}
                        yield done({"gate": "reconfirm"})
                        return
                args = {"confirmation_id": pending["confirmation_id"],
                        "acknowledgements": pending["required_acks"] if pending.get("acks_confirmed") else []}
                call_id = _new_id("t_")
                yield {"type": "tool_call", "id": call_id, "name": "place_order", "args": args, "by": "code"}
                ok, data = await mcp.call("place_order", args)
                tool_calls += 1
                yield {"type": "tool_result", "id": call_id, "name": "place_order", "ok": ok,
                       "summary": _summarize("place_order", ok, data), "data": data if ok else None}
                state["pending"] = None
                state["clarify_used"] = False
                if ok:
                    state["limits"] = state["plan"] = state["request_texts"] = state["cart"] = state["people"] = state["two"] = None
                    state["last_order_id"] = data["order_id"]
                    msg = say(lang, "placed", id=data["order_id"], r=data["restaurant_name"], t=data["total"], eta=data["eta_minutes"])
                    msg = f"{msg} {_also(data['also_running'], lang)}".strip()
                    new_msgs.append({"role": "assistant", "content": msg, "ui": {"order": data}})
                    yield {"type": "order", "order": data}
                    yield {"type": "cart", "cart": {"is_empty": True, "items": [], "total": 0, "item_count": 0, "warnings": []}}
                else:
                    msg = say(lang, "not_placed", why=data)
                    new_msgs.append({"role": "assistant", "content": msg})
                self._save(conv_id, state, new_msgs)
                yield {"type": "message", "text": msg}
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
                self._save(conv_id, state, new_msgs)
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
            parsed = intent.parse(text)
            last_reply = next((m.get("content") or "" for m in reversed(history) if m.get("role") == "assistant" and m.get("content")), "")
            answering = bool(state.get("clarify_used") or pending or last_reply.rstrip().endswith("?"))
            fresh = not (answering or parsed.is_followup)
            state["request_texts"] = [text] if fresh else [*(state.get("request_texts") or []), text][-6:]
            if fresh:
                state["plan"] = None
            limits = state.get("limits") or {}
            in_force: list[dict] = limits["said"] if limits and limits["until"] > time.time() else []
            if parsed.constraints or parsed.releases or parsed.loosen or parsed.unchecked or (
                    in_force and not parsed.is_followup and not answering):   # a new request resets old limits
                args = {"user_request": text, **({"continues_previous": True} if answering else {})}
                call_id = _new_id("t_")
                yield {"type": "tool_call", "id": call_id, "name": "declare_intent", "args": args, "by": "code"}
                ok, data = await mcp.call("declare_intent", args)
                tool_calls += 1
                yield {"type": "tool_result", "id": call_id, "name": "declare_intent", "ok": ok,
                       "summary": _summarize("declare_intent", ok, data), "data": data if ok else None}
                if ok:
                    in_force = [c for c in data["understood"] if c["source"] == "user_words"]
                    state["limits"] = {"said": in_force, "until": time.time() + self.s.intent_ttl_seconds}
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
            mismatches = 0

            def show_preview(data: dict, lead: str = "") -> tuple[str, dict]:
                state["pending"] = {"confirmation_id": data["confirmation_id"], "total": data["total"],
                                    "required_acks": [a["code"] for a in data.get("required_acknowledgements", [])],
                                    "exceeds": [c["quote"] or c["label"] for c in _exceeded(data)],
                                    "ack_asked": False, "acks_confirmed": False}
                state["clarify_used"] = False
                # Intent 24 on 23 Dec asked for Chinese and got a biryani preview without a word about it.
                missing = [] if parsed.is_followup or state.get("plan") or _EXPLAINS_RE.search(lead) else _missing_food(parsed.food_words, data)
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

            async def add_by_code(out: dict, reply: str):
                """They named a dish, and the LLM would rather ask than add it (typically because the cart's restaurant doesn't have it).
                Plan it by code: from the same restaurant if it can, from a second one if it can't. The preview asks them."""
                cart, people = state.get("cart") or [], state.get("people") or []
                wants = [w for w in named_wants(text, people) if not _has(cart, w["dish"])]
                if cart_changed or not wants or not (cart or len(wants) > 1) or not ("?" in reply or _EXPLAINS_RE.search(reply)):
                    return
                args = {"wants": wants, **({"keep_cart": True} if cart and not _INSTEAD_RE.search(text) else {}), "user_request": " . ".join(state["request_texts"])[-1000:]}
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
                async for event in by_code("preview_order", {"override_constraints": True} if (pending or {}).get("exceeds") else {}, out):
                    yield event
                ok, data = out["result"]
                if ok:
                    final_text, ui = show_preview(data, say(lang, "both" if chosen else "again"))
                    yield {"type": "preview", "preview": data}
                    stop = True
            elif len(two) == 2 and policy.one_restaurant_only(text):
                final_text, ui = _which_restaurant(two, lang)
                state["choosing"] = stop = True

            for _step in range(0 if stop else self.s.genie_max_steps):
                try:
                    msg = await self.llm.chat(messages, tools, usage)
                except BadRequestError:
                    if _step != 0 or not history:
                        raise
                    log.warning("provider rejected the replayed history; retrying with text-only history")
                    messages = [messages[0]] + self._text_history(history, self.s.genie_history_messages) + [
                        {"role": "user", "content": text}]
                    msg = await self.llm.chat(messages, tools, usage)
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
                    if not corrected and (problem := policy.reply_problem(text, final_text, cart_changed)):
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
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except ValueError:
                        args = {}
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
                            final_text = args.get("question", "Could you tell me a bit more?")
                            ui = {"quick_replies": [str(o) for o in (args.get("options") or [])][:4]}
                            stop = True
                    elif name == "place_order":
                        ok, data = False, "REFUSED: orders are placed by the app only after the user says yes to a preview. Call preview_order."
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
                    tool_msg = {"role": "tool", "tool_call_id": tc["id"], "content": _trim(_for_llm(name, data) if ok else f"ERROR {data}")}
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
                            messages.append({"role": "user", "content": f"(From the app, not the user) The plan couldn't be used: {out['error']}"})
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
                        if broken and all(b["can_override"] for b in broken) and users_call:
                            args, call_id = {"override_constraints": True}, _new_id("t_")
                            yield {"type": "tool_call", "id": call_id, "name": name, "args": args, "by": "code"}
                            ok, data = await mcp.call(name, args)
                            tool_calls += 1
                            yield {"type": "tool_result", "id": call_id, "name": name, "ok": ok,
                                   "summary": _summarize(name, ok, data), "data": data if ok else None}
                    if ok and name == "preview_order":
                        final_text, ui = show_preview(data, msg.get("content") or "")
                        yield {"type": "preview", "preview": data}
                        stop = True
                    if ok and name in ("track_order", "cancel_order"):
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
            if untold := [o for o in running if o["restaurant_name"].split(" and ")[0] not in final_text]:
                final_text = f"{final_text}\n\n{_also(untold, lang)}"
            if stop or new_msgs[-1].get("role") != "assistant" or new_msgs[-1].get("tool_calls"):
                new_msgs.append({"role": "assistant", "content": final_text, "ui": ui})
            else:
                new_msgs[-1].update(content=final_text, ui=ui)
            if state.get("pending") is pending and pending and "?" in final_text:
                pending["asked_since"] = True
            self._save(conv_id, state, new_msgs)
            yield {"type": "message", "text": final_text, **({"quick_replies": ui["quick_replies"]} if ui.get("quick_replies") else {})}
            yield done()
