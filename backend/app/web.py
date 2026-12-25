"""What every HTTP response gets, whichever part of the app it comes from: security headers, a limit on the request's size, errors people can read."""
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from starlette.datastructures import Headers, MutableHeaders

from app.config import get_settings
from app.services.errors import BROKE, DomainError, from_database

log = logging.getLogger("twiggy")
MAX_BODY = 1_000_000               # bytes. A voice message may be longer; genie_routes checks that one itself.
VOICE = "/api/genie/transcribe"
DOCS = ("/docs", "/redoc")         # Swagger's own page loads its scripts from a CDN

# The page only runs its own scripts. blob: is the small audio worklet that voice.ts makes.
PAGE_POLICY = ("default-src 'self'; script-src 'self' blob:; worker-src 'self' blob:; img-src 'self' data:; connect-src 'self'; "
               "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
DATA_POLICY = "default-src 'none'; frame-ancestors 'none'"


def _headers(path: str, status: int) -> dict[str, str]:
    out = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
           "Permissions-Policy": "microphone=(self), camera=(), geolocation=()"}
    if not path.startswith(DOCS):
        out["Content-Security-Policy"] = PAGE_POLICY if path == "/" or path.startswith("/assets/") else DATA_POLICY
    if path == "/":                                             # after a deploy, an old page would ask for files that are gone
        out["Cache-Control"] = "no-cache"
    elif path.startswith("/assets/") and status == 200:         # their names change with their content
        out["Cache-Control"] = "public, max-age=31536000, immutable"
    if get_settings().public_base_url.startswith("https://"):
        out["Strict-Transport-Security"] = "max-age=31536000"
    return out


class Guard:
    """Plain ASGI, because Starlette's BaseHTTPMiddleware would hold back the event streams."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]

        async def start(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _headers(path, message["status"]).items():
                    headers.setdefault(name, value)
            await send(message)

        headers, early = Headers(scope=scope), []
        size = int(headers.get("content-length") or 0)             # the server has checked that this is a number, and holds the caller to it
        while path != VOICE and "transfer-encoding" in headers and size <= MAX_BODY:       # doesn't say how long it is, so it is read here
            early.append(await receive())
            size += len(early[-1].get("body") or b"")
            if not early[-1].get("more_body"):
                break
        if path != VOICE and size > MAX_BODY:
            refused = error(DomainError("REQUEST_TOO_LARGE", f"A request can be at most {MAX_BODY // 1_000_000} MB.", http_status=413))
            return await refused(scope, receive, start)

        async def body():
            return early.pop(0) if early else await receive()
        await self.app(scope, body, start)


def error(e: DomainError) -> JSONResponse:
    wait = e.details.get("retry_after_seconds")
    return JSONResponse(status_code=e.http_status, content={"error": {"code": e.code, "message": e.message, "details": e.details}},
                        headers={"Retry-After": str(wait)} if wait else None)


def install(app: FastAPI) -> None:
    app.add_middleware(Guard)

    @app.exception_handler(DomainError)
    async def domain_error(_: Request, exc: DomainError):
        return error(exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):        # without repeating what was sent: NaN can't be repeated, and passwords shouldn't be
        return JSONResponse(status_code=422, content={"detail": [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]})

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError):
        log.error("%s %s: %s", request.method, request.url.path, exc, exc_info=exc)
        return error(from_database(exc))

    @app.exception_handler(Exception)          # also logged, with its traceback, by the server
    async def anything_else(_: Request, exc: Exception):
        return error(DomainError("INTERNAL_ERROR", BROKE, http_status=500))
