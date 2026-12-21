"""One ASGI app, three faces: REST (/api), MCP (/mcp) and the Genie web UI (/)."""
import contextlib
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import genie_routes, routes
from app.config import get_settings
from app.mcp_server import mcp, mcp_http_app
from app.seed import seed
from app.services.errors import DomainError

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("twiggy")
settings = get_settings()
if settings.jwt_secret == "dev-only-change-me":
    log.warning("JWT_SECRET is the development default. Set a long random JWT_SECRET in production.")

mcp_app = mcp_http_app()


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    log.info("seed: %s", seed())
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Twiggy Commerce API", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)


@app.exception_handler(DomainError)
async def domain_error_handler(_: Request, exc: DomainError):
    return JSONResponse(status_code=exc.http_status, content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}})


app.include_router(routes.router)
app.include_router(genie_routes.router)

# Genie web UI (built React app), if present.
dist = Path(settings.frontend_dist)
if (dist / "index.html").exists():
    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(dist / "index.html")
else:
    @app.get("/", include_in_schema=False)
    def index_placeholder():
        return {"service": "twiggy", "docs": "/docs", "mcp": "/mcp", "ui": "build the frontend (see README)"}

# MCP Streamable HTTP lives at /mcp (plus /.well-known/oauth-protected-resource).
# Mounted last so the routes above take precedence.
app.mount("/", mcp_app)
