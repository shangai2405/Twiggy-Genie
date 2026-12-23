"""Genie chat endpoint: POST a message, receive Server-Sent Events
(conversation, intent, tool_call, tool_result, cart, preview, order, message, done).

Every stream ends with `done` or `error`. The turn runs in a task of its own and hands events over through a
queue, so an interrupted MCP connection can't cut the reply off without a word, and a browser that goes away
mid-order doesn't leave an order that is missing from the chat history."""
import asyncio
import json
import logging

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.db import get_db
from app.genie.agent import Genie
from app.genie.llm import LLMNotConfigured, LLMUnavailable
from app.models import ChatMessage, Conversation, User

log = logging.getLogger("twiggy.genie")


def _error_detail(exc: BaseException) -> str:
    """Provider errors (e.g. Gemini 400s) often hide the reason in the response body."""
    text = str(exc)
    resp = getattr(exc, "response", None)
    body = getattr(resp, "text", "") if resp is not None else ""
    if body and body[:200] not in text:
        text = f"{text} - {body}"
    return " ".join(text.split())


def _root_cause(exc: BaseException) -> BaseException:
    """The MCP client runs inside an anyio TaskGroup, which wraps errors in an ExceptionGroup."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


def _error_event(exc: BaseException) -> dict:
    root = _root_cause(exc)
    if isinstance(root, LLMUnavailable):
        log.warning("genie turn: all models busy (%s)", _error_detail(root.__cause__ or root))
        return {"type": "error", "message": str(root)}
    if isinstance(root, LLMNotConfigured):
        return {"type": "error", "message": str(root)}
    if not isinstance(root, Exception):   # cancelled from inside, e.g. by a dropped MCP connection
        log.error("genie turn interrupted: %r", exc, exc_info=exc)
        return {"type": "error", "message": "Genie was interrupted before finishing. Nothing new was ordered unless you saw a confirmation. Please try again."}
    detail = _error_detail(root)
    log.error("genie turn failed: %s", detail, exc_info=exc)
    return {"type": "error", "message": f"Genie hit an error: {type(root).__name__}: {detail[:300]}"}


KEEP_ALIVE_SECONDS = 10          # a comment line while the LLM is slow, so no proxy closes an idle stream
_running: set[asyncio.Task] = set()  # keeps a reference to turns whose browser has gone away
router = APIRouter(prefix="/api/genie", tags=["genie"])


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None


def _sse(event: dict) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


@router.post("/chat")
async def chat(body: ChatIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user_id = user.id
    db.commit()  # release the request's transaction before a long-lived stream starts

    events: asyncio.Queue[dict | None] = asyncio.Queue()

    async def run_turn():
        try:
            async for event in Genie().turn(user_id, body.message, body.conversation_id):
                events.put_nowait(event)
        except BaseException as e:  # noqa: BLE001 - whatever happened, the user gets told
            events.put_nowait(_error_event(e))
        finally:
            events.put_nowait(None)

    async def stream():
        task = asyncio.create_task(run_turn())
        _running.add(task)
        task.add_done_callback(_running.discard)
        while True:
            try:
                event = await asyncio.wait_for(events.get(), KEEP_ALIVE_SECONDS)
            except TimeoutError:
                yield ": still working\n\n"
                continue
            if event is None:
                break
            yield _sse(event)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/conversations/latest")
def latest_conversation(user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Visible chat history (user + assistant text, with preview/order cards) for reloading the page."""
    conv = db.scalar(select(Conversation).where(Conversation.user_id == user.id).order_by(Conversation.updated_at.desc()).limit(1))
    if not conv:
        return {"conversation_id": None, "messages": []}
    rows = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conv.id).order_by(ChatMessage.id)).all()
    msgs = []
    for r in rows:
        c = r.content
        if c.get("role") in ("user", "assistant") and c.get("content") and not c.get("tool_calls"):
            msgs.append({"role": c["role"], "text": c["content"], "ui": c.get("ui") or {}})
    return {"conversation_id": conv.id, "messages": msgs[-60:]}
