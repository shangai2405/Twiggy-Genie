"""Genie chat endpoint: POST a message, receive Server-Sent Events
(conversation, tool_call, tool_result, cart, preview, order, message, done)."""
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
from app.genie.llm import LLMNotConfigured
from app.models import ChatMessage, Conversation, User

log = logging.getLogger("twiggy.genie")
router = APIRouter(prefix="/api/genie", tags=["genie"])


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None


def _sse(event: dict) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


def _root_cause(exc: BaseException) -> BaseException:
    """Errors raised inside the MCP client's connection arrive wrapped in an
    ExceptionGroup; dig out the first real exception so the message is useful."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc


@router.post("/chat")
async def chat(body: ChatIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    user_id = user.id
    db.commit()  # release the request's transaction before a long-lived stream starts

    async def stream():
        try:
            genie = Genie()
            async for event in genie.turn(user_id, body.message, body.conversation_id):
                yield _sse(event)
        except Exception as e:  # surface the real cause in the chat, not the TaskGroup wrapper
            root = _root_cause(e)
            if isinstance(root, LLMNotConfigured):
                yield _sse({"type": "error", "message": str(root)})
                return
            log.exception("genie turn failed")
            yield _sse({"type": "error", "message": f"Genie hit an error: {type(root).__name__}: {str(root)[:300]}"})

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