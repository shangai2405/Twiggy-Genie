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


@lru_cache(maxsize=1)
def _menu_words() -> str:
    with session_scope() as db:
        words = " ".join([*db.scalars(select(Dish.name).distinct()), *db.scalars(select(Restaurant.cuisine).distinct()), *_OTHER_FOODS])
    return re.sub(r"\(.*?\)|\bstreet\b", "", words.lower())    # "(Large)", "(Special)" and "Street Food" don't name a food




def _plan_lead(plan: dict, option: dict, lang: str = "en") -> str:
    """What the user has to know about this option before saying yes."""
    out = []
    if option["extra_fee"]:
        out.append(say(lang, "two", a=option["restaurants"][0]["name"], b=option["restaurants"][1]["name"], fee=option["extra_fee"]))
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
    warnings = ["⚠️ " + (say(lang, "said", q=c["quote"], why=c["detail"]) if c["quote"] else say(lang, "limit", q=c["label"], why=c["detail"])) for c in _exceeded(p)]
    return "\n".join([say(lang, "order", r=p["restaurant_name"]), *lines,
                      say(lang, "total", t=p["total"], eta=p["eta_minutes"], to=p["deliver_to"]["line"]), *warnings, say(lang, "reply")])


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
        reply_kind = policy.classify_reply(text)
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
                    state["limits"] = state["plan"] = state["request_texts"] = None
                    state["last_order_id"] = data["order_id"]
                    msg = say(lang, "placed", id=data["order_id"], r=data["restaurant_name"], t=data["total"], eta=data["eta_minutes"])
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
                msg = say(lang, "declined")
                new_msgs.append({"role": "assistant", "content": msg})
                self._save(conv_id, state, new_msgs)
                yield {"type": "message", "text": msg}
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
                return (lead.strip() + "\n\n" if lead.strip() else "") + _preview_text(data, lang), \
                    {"preview": data, "quick_replies": [say(lang, "yes"), say(lang, "change")]}

            async def take_option(option: int, out: dict):
                """Cart and preview for one option of the plan, by code. The preview is where the user decides."""
                nonlocal tool_calls, cart_changed
                plan = state["plan"]
                for step, step_args in (("use_plan", {"plan_id": plan["plan_id"], "option": option}), ("preview_order", {})):
                    call_id = _new_id("t_")
                    yield {"type": "tool_call", "id": call_id, "name": step, "args": step_args, "by": "code"}
                    ok, data = await mcp.call(step, step_args)
                    tool_calls += 1
                    yield {"type": "tool_result", "id": call_id, "name": step, "ok": ok, "summary": _summarize(step, ok, data), "data": data if ok else None}
                    if not ok:
                        out["error"] = str(data)
                        return
                    if step == "use_plan":
                        cart_changed = True
                        yield {"type": "cart", "cart": data}
                plan["chosen"] = option
                yield {"type": "plan", "plan": plan}
                yield {"type": "preview", "preview": data}
                text_out, ui_out = show_preview(data, _plan_lead(plan, plan["options"][option - 1], lang))
                others = [f"Option {o['option']}" for o in plan["options"] if o["option"] != option]
                out["text"], out["ui"] = text_out, {**ui_out, "quick_replies": [say(lang, "yes"), *others, say(lang, "change")][:4]}

            asked_option = policy.option_asked(text, state["plan"]["options"]) if state.get("plan") else None
            if asked_option:
                out: dict = {}
                async for event in take_option(asked_option, out):
                    yield event
                final_text, stop = out.get("text") or f"I couldn't use that option: {out.get('error')}", True
                ui = out.get("ui") or ui
            elif unclear_yes:       # show the order once more: a second yes is cheaper than a wrong order
                call_id = _new_id("t_")
                yield {"type": "tool_call", "id": call_id, "name": "preview_order", "args": {}, "by": "code"}
                ok, data = await mcp.call("preview_order", {"override_constraints": True} if pending.get("exceeds") else {})
                tool_calls += 1
                yield {"type": "tool_result", "id": call_id, "name": "preview_order", "ok": ok, "summary": _summarize("preview_order", ok, data), "data": data if ok else None}
                if ok:
                    final_text, ui = show_preview(data, say(lang, "again"))
                    yield {"type": "preview", "preview": data}
                    stop = True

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
                messages.append(msg)
                new_msgs.append(msg)
                calls = msg.get("tool_calls") or []
                if not calls:
                    final_text = msg.get("content") or ""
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
                        if not cart_changed and policy.should_act(text, parsed, hits):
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
                        state["plan"], out = {k: data[k] for k in ("plan_id", "options", "not_found", "people", "note")}, {}
                        async for event in take_option(1, out):
                            yield event
                        if out.get("text"):
                            final_text, ui, stop = out["text"], out["ui"], True
                        else:
                            state["plan"] = None
                            messages.append({"role": "user", "content": f"(From the app, not the user) The plan couldn't be used: {out['error']}"})
                    if ok and (name in CART_MUTATING or name == "view_cart"):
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
                        final_text = last.get("content")
                    except (BadRequestError, LLMUnavailable):
                        log.warning("no closing answer after %s steps", self.s.genie_max_steps)
                final_text, stop = final_text or "Sorry, I couldn't finish that. Could you rephrase or narrow it down?", True
            if stop or new_msgs[-1].get("role") != "assistant" or new_msgs[-1].get("tool_calls"):
                new_msgs.append({"role": "assistant", "content": final_text, "ui": ui})
            else:
                new_msgs[-1]["ui"] = ui
            if state.get("pending") is pending and pending and "?" in final_text:
                pending["asked_since"] = True
            self._save(conv_id, state, new_msgs)
            yield {"type": "message", "text": final_text, **({"quick_replies": ui["quick_replies"]} if ui.get("quick_replies") else {})}
            yield done()
