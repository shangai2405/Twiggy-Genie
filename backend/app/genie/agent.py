"""Genie's turn loop.

The LLM decides *what* to search and add. Code decides the things that must
never be left to a model:
  * place_order is not among the LLM's tools. An order is placed only here,
    when the user's own message is an explicit "yes" to a pending preview.
  * Totals above ₹2,000 / over budget get one more explicit question first.
  * At most one clarifying question per request (ask_user is capped).
  * cancel_order runs only if the user's current message asks to cancel.
"""
import json
import logging
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

from openai import BadRequestError
from sqlalchemy import select

from app.config import get_settings
from app.db import session_scope
from app.genie import policy
from app.genie.llm import LLM, Usage
from app.genie.mcp_client import TwiggyMCP
from app.genie.prompts import ASK_USER_TOOL, render_system
from app.models import ChatMessage, Conversation, User, utcnow

log = logging.getLogger("twiggy.genie")

CART_MUTATING = {"add_to_cart", "update_cart_item", "remove_from_cart", "clear_cart"}
MAX_TOOL_TEXT = 6000


def _new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(8)


def _trim(data: Any, limit: int = MAX_TOOL_TEXT) -> str:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


def _summarize(name: str, ok: bool, data: Any) -> str:
    if not ok:
        return str(data)[:240]
    if not isinstance(data, dict):
        return "ok"
    if name == "search_restaurants":
        return f"{data.get('total_restaurants', 0)} restaurants" + (f" · {data['note'][:120]}" if data.get("note") else "")
    if name == "get_menu":
        return f"{len(data.get('dishes', []))} dishes shown, {data.get('hidden_unsafe_count', 0)} hidden as unsafe"
    if name in CART_MUTATING or name == "view_cart":
        return "cart empty" if data.get("is_empty") else f"{data.get('item_count')} items · ₹{data.get('total')}"
    if name == "preview_order":
        return f"₹{data.get('total')} · ETA {data.get('eta_minutes')} min · needs yes"
    if name in ("track_order", "cancel_order", "place_order"):
        return f"{data.get('order_id')} · {data.get('status')}"
    return "ok"


def _preview_text(p: dict) -> str:
    lines = [f"• {i['quantity']} × {i['name']} — ₹{i['line_total']}" for i in p["items"]]
    text = (
        f"Here's your order from **{p['restaurant_name']}**:\n" + "\n".join(lines)
        + f"\n**Total ₹{p['total']}** · arrives in ~{p['eta_minutes']} min · to {p['deliver_to']['line']}\n"
        "Reply **yes** to place it, or tell me what to change."
    )
    return text


def _ack_question(pending: dict, budget: int, threshold: int) -> str:
    reasons = []
    if "HIGH_VALUE" in pending["required_acks"]:
        reasons.append(f"above ₹{threshold:,}")
    if "OVER_BUDGET" in pending["required_acks"]:
        reasons.append(f"over your usual budget of ₹{budget:,}")
    return (f"Just to double-check: this order is **₹{pending['total']:,}**, {' and '.join(reasons)}. "
            "Reply **yes** again to confirm you want to spend that, or tell me what to change.")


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

        async with TwiggyMCP(user_id, url=self.mcp_url) as mcp:
            # ---------------- deterministic "yes" gate ----------------
            if pending and reply_kind == "affirm":
                if pending.get("required_acks") and not pending.get("acks_confirmed"):
                    if pending.get("ack_asked"):
                        pending["acks_confirmed"] = True
                    else:
                        pending["ack_asked"] = True
                        msg = _ack_question(pending, budget, self.s.high_value_threshold)
                        new_msgs.append({"role": "assistant", "content": msg, "ui": {"quick_replies": ["Yes, confirm", "No"]}})
                        state["pending"] = pending
                        self._save(conv_id, state, new_msgs)
                        yield {"type": "message", "text": msg, "quick_replies": ["Yes, confirm", "No"]}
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
                    state["last_order_id"] = data["order_id"]
                    msg = (f"Order placed! 🎉 **{data['order_id']}** from {data['restaurant_name']} · ₹{data['total']} · "
                           f"arriving in ~{data['eta_minutes']} min. I'll keep you posted here.")
                    new_msgs.append({"role": "assistant", "content": msg, "ui": {"order": data}})
                    yield {"type": "order", "order": data}
                    yield {"type": "cart", "cart": {"is_empty": True, "items": [], "total": 0, "item_count": 0, "warnings": []}}
                else:
                    msg = f"I couldn't place that order: {data}. Want me to refresh the preview?"
                    new_msgs.append({"role": "assistant", "content": msg})
                self._save(conv_id, state, new_msgs)
                yield {"type": "message", "text": msg}
                yield done({"gate": "placed" if ok else "place_failed"})
                return

            if pending and reply_kind == "deny":
                state["pending"] = None
                msg = "No problem, nothing was ordered. Want me to change something?"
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
            messages = [{"role": "system", "content": system}] + self._llm_history(history, self.s.genie_history_messages) + [
                {"role": "user", "content": text}]
            tools = mcp.openai_tools() + [ASK_USER_TOOL]
            final_text, ui = None, {}
            stop = False
            for _step in range(self.s.genie_max_steps):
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
                    yield {"type": "tool_call", "id": tc["id"], "name": name, "args": args, "by": "llm"}
                    if name == "ask_user":
                        if state.get("clarify_used"):
                            ok, data = False, "REFUSED: you already asked one clarifying question for this request. Act on the most reasonable interpretation and say what you assumed."
                        else:
                            state["clarify_used"] = True
                            ok, data = True, {"asked": True}
                            final_text = args.get("question", "Could you tell me a bit more?")
                            ui = {"quick_replies": [str(o) for o in (args.get("options") or [])][:4]}
                            stop = True
                    elif name == "place_order":
                        ok, data = False, "REFUSED: orders are placed by the app only after the user says yes to a preview. Call preview_order."
                    elif name == "cancel_order" and not policy.asks_to_cancel(text):
                        ok, data = False, "REFUSED: the user did not ask to cancel an order in this message."
                    else:
                        ok, data = await mcp.call(name, args)
                        tool_calls += 1
                    yield {"type": "tool_result", "id": tc["id"], "name": name, "ok": ok,
                           "summary": _summarize(name, ok, data), "data": data if ok and name != "search_restaurants" else None}
                    tool_msg = {"role": "tool", "tool_call_id": tc["id"], "content": _trim(data if ok else f"ERROR {data}")}
                    messages.append(tool_msg)
                    new_msgs.append(tool_msg)
                    if ok and (name in CART_MUTATING or name == "view_cart"):
                        if name in CART_MUTATING:
                            state["pending"] = None  # any cart change invalidates the old preview
                        yield {"type": "cart", "cart": data}
                    if ok and name == "preview_order":
                        state["pending"] = {"confirmation_id": data["confirmation_id"], "total": data["total"],
                                            "required_acks": [a["code"] for a in data.get("required_acknowledgements", [])],
                                            "ack_asked": False, "acks_confirmed": False}
                        state["clarify_used"] = False
                        final_text = ((msg.get("content") or "").strip() + "\n\n" if msg.get("content") else "") + _preview_text(data)
                        ui = {"preview": data, "quick_replies": ["Yes, place it", "Change something"]}
                        yield {"type": "preview", "preview": data}
                        stop = True
                    if ok and name in ("track_order", "cancel_order"):
                        yield {"type": "order", "order": data}
                if stop:
                    break
            if final_text is None:
                final_text = "Sorry, I couldn't finish that. Could you rephrase or narrow it down?"
            if stop or new_msgs[-1].get("role") != "assistant" or new_msgs[-1].get("tool_calls"):
                new_msgs.append({"role": "assistant", "content": final_text, "ui": ui})
            else:
                new_msgs[-1]["ui"] = ui
            self._save(conv_id, state, new_msgs)
            yield {"type": "message", "text": final_text, **({"quick_replies": ui["quick_replies"]} if ui.get("quick_replies") else {})}
            yield done()
