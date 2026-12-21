from fastapi import Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app import security
from app.db import get_db
from app.models import User


def bearer_token(authorization: str | None = Header(default=None)) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    return authorization.split(" ", 1)[1].strip()


def current_user(token: str = Depends(bearer_token), db: Session = Depends(get_db)) -> User:
    """Web JWT (from /api/auth/login) or an MCP API token both work for REST."""
    if token.startswith(security.API_TOKEN_PREFIX):
        uid = security.user_id_for_api_token(db, token)
    else:
        uid = security.decode_jwt(token, audiences=("twiggy-web",))
    user = db.get(User, uid) if uid else None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"})
    return user
