"""Rate limits: a script shouldn't be able to guess passwords, fill the database with test users, or use up the free LLM quota for everybody.

The counts live in this process's memory, which is enough for one server, and that is how Twiggy is deployed. With several, each counts for itself."""
import math
import threading
import time
from collections import deque

from fastapi import Request

from app.services.errors import DomainError

MAX_KEYS = 10_000
_seen: dict[tuple[str, str], deque[float]] = {}
_lock = threading.Lock()


def address(request: Request) -> str:
    """Who is calling. Render sits behind Cloudflare, which sets its own header; X-Forwarded-For can be made up by the caller."""
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def _recent(what: str, who: str, seconds: float) -> deque[float]:
    now = time.monotonic()
    if len(_seen) > MAX_KEYS:
        for key in [k for k, times in _seen.items() if not times or times[-1] < now - 3600]:
            del _seen[key]
    times = _seen.setdefault((what, who), deque())
    while times and times[0] <= now - seconds:
        times.popleft()
    return times


def check(what: str, who: str, most: int, seconds: float = 60) -> None:
    """Refuse the call if `who` has used up what they may do. `most` = 0 switches the limit off."""
    with _lock:
        times = _recent(what, who, seconds)
        if most and len(times) >= most:
            wait = max(1, math.ceil(times[0] + seconds - time.monotonic()))
            raise DomainError("TOO_MANY_REQUESTS", f"That's a lot of {what} in a short time. Please try again in {wait} second{'s' if wait != 1 else ''}.",
                              {"retry_after_seconds": wait}, http_status=429)


def count(what: str, who: str, seconds: float = 60) -> None:
    with _lock:
        _recent(what, who, seconds).append(time.monotonic())


def use(what: str, who: str, most: int, seconds: float = 60) -> None:
    """Check, and count this call."""
    check(what, who, most, seconds)
    count(what, who, seconds)
