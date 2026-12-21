"""Passwords, web session JWTs and opaque MCP API tokens."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import ApiToken, User

JWT_ALG = "HS256"
API_TOKEN_PREFIX = "twg_"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode()[:72], hashed.encode())
    except ValueError:
        return False


# ---------------------------------------------------------------- JWTs
def create_jwt(user_id: int, audience: str = "twiggy-web", ttl_minutes: int | None = None) -> str:
    s = get_settings()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "aud": audience,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes or s.jwt_ttl_minutes),
    }
    return jwt.encode(payload, s.jwt_secret, algorithm=JWT_ALG)


def decode_jwt(token: str, audiences: tuple[str, ...] = ("twiggy-web",)) -> int | None:
    try:
        payload = jwt.decode(token, get_settings().jwt_secret, algorithms=[JWT_ALG], audience=list(audiences))
        return int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


# ---------------------------------------------------------------- API tokens
def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_api_token(db: Session, user: User, label: str = "mcp") -> str:
    """Returns the plaintext token once; only its hash is stored."""
    token = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    db.add(ApiToken(user_id=user.id, token_hash=_sha256(token), label=label[:80]))
    db.flush()
    return token


def user_id_for_api_token(db: Session, token: str) -> int | None:
    if not token.startswith(API_TOKEN_PREFIX):
        return None
    row = db.scalar(select(ApiToken).where(ApiToken.token_hash == _sha256(token), ApiToken.revoked_at.is_(None)))
    if not row:
        return None
    now = datetime.now(timezone.utc)
    last = row.last_used_at.replace(tzinfo=timezone.utc) if row.last_used_at and row.last_used_at.tzinfo is None else row.last_used_at
    if last is None or now - last > timedelta(minutes=5):
        row.last_used_at = now
    return row.user_id


def resolve_bearer(db: Session, token: str) -> int | None:
    """MCP accepts either an opaque API token (external clients, eval tests) or a
    short-lived JWT minted for Genie (audience twiggy-mcp)."""
    if token.startswith(API_TOKEN_PREFIX):
        return user_id_for_api_token(db, token)
    return decode_jwt(token, audiences=("twiggy-mcp",))
