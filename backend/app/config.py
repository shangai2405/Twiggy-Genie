"""All runtime settings, read from environment variables (or a .env file).

Every constant that affects behaviour (ETA maths, guardrail thresholds,
simulator speed) lives here so it is documented in one place and can be
changed without touching code.
"""
import logging
import os
import secrets
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
DEFAULT_JWT_SECRET = "dev-only-change-me"
PUBLISHED_SECRETS = (DEFAULT_JWT_SECRET, "change-me-to-a-long-random-string")      # here and in .env.example


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(BACKEND_DIR / ".env", BACKEND_DIR.parent / ".env"), extra="ignore")

    # --- infrastructure -------------------------------------------------
    database_url: str = f"sqlite:///{BACKEND_DIR / 'twiggy.db'}"
    jwt_secret: str = DEFAULT_JWT_SECRET
    jwt_ttl_minutes: int = 60 * 24 * 7
    public_base_url: str = "http://localhost:8000"
    extra_restaurant_fee: int = 40            # rupees, for a second restaurant in the same order
    max_restaurants_per_order: int = 2
    render_git_commit: str = ""   # set by Render; /api/health shows it so you can tell which version is live
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    # Comma-separated Host values for MCP DNS-rebinding protection. Empty = off
    # (every MCP call already needs a bearer token, see ARCHITECTURE.md).
    mcp_allowed_hosts: str = ""
    mcp_allowed_origins: str = ""
    frontend_dist: str = str(BACKEND_DIR.parent / "frontend" / "dist")

    # --- commerce rules -------------------------------------------------
    high_value_threshold: int = 2000          # ₹; above this an extra confirmation is required
    max_item_quantity: int = 20
    confirmation_ttl_seconds: int = 300       # preview → place window
    intent_ttl_seconds: int = 1800            # how long the limits in a request stay in force without an order
    rider_speed_kmph: float = 20.0            # average city rider speed
    handoff_minutes: int = 4                  # pickup + handover buffer
    delivery_radius_km: float = 25.0          # beyond this a restaurant can't deliver to you
    enforce_open_hours: bool = False          # is_open is always enforced; open_hours only if True
    sim_speed: float = 10.0                   # 10 = a 30-minute order finishes in 3 real minutes

    # --- rate limits (0 = off), see limits.py -----------------------------
    max_login_failures: int = 10              # per account and address, in 5 minutes
    max_signups_per_minute: int = 20          # per address
    max_eval_tokens_per_minute: int = 600     # per address; graders make one user per test case, perhaps many at once
    max_chat_messages_per_minute: int = 20    # per user; each one costs LLM quota
    max_voice_messages_per_minute: int = 10   # per user

    # --- eval / admin ---------------------------------------------------
    eval_token_enabled: bool = True
    admin_key: str = ""                       # enables /api/admin/* when set

    # --- Genie / LLM (any OpenAI-compatible endpoint) ------------------
    llm_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    llm_api_key: str = ""
    llm_model: str = "gemini-flash-latest"
    llm_fallback_models: str = ""             # comma-separated; tried in order on 429/5xx
    # A second provider, tried when no model of the first one answers. All models of one provider share a quota, and it runs out for all at once.
    llm2_base_url: str = ""
    llm2_api_key: str = ""
    llm2_models: str = ""                     # comma-separated
    llm_request_timeout_seconds: float = 25   # one HTTP call to the provider
    llm_hedge_seconds: float = 6              # no answer yet: start the next model alongside, first answer wins
    llm_call_budget_seconds: float = 60       # all retries/fallbacks for one model step
    transcribe_timeout_seconds: float = 9     # one model's try at turning a voice message into text
    voice_max_seconds: int = 45               # longest voice message
    llm_max_rounds: int = 3                   # passes over the model list per step
    llm_reasoning_effort: str = "low"         # "" to omit (needed for providers that reject it)
    llm_temperature: float = 0.2
    llm_price_in_per_m: float = 0.0           # USD per 1M input tokens, for eval cost reporting
    llm_price_out_per_m: float = 0.0
    genie_mcp_url: str = ""                   # default: this same server, http://127.0.0.1:$PORT/mcp
    genie_max_steps: int = 8
    genie_history_messages: int = 16

    @property
    def genie_mcp_endpoint(self) -> str:
        return self.genie_mcp_url or f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/mcp"

    @property
    def is_local(self) -> bool:
        return (urlsplit(self.public_base_url).hostname or "").lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0")

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.jwt_secret in PUBLISHED_SECRETS and not s.is_local:
        # Everyone can read these in the public code, and sign themselves in as anybody with one.
        logging.getLogger("twiggy").error("JWT_SECRET isn't set. Using a random one, so everybody has to log in again whenever the server restarts.")
        s.jwt_secret = secrets.token_urlsafe(48)
    return s
