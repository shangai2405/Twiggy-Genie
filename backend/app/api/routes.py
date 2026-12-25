"""REST API for the commerce backend (used by the Genie web app and humans).
The MCP server calls the same service functions."""
import asyncio
import secrets
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import limits, security
from app.api.deps import current_user
from app.config import get_settings
from app.db import DbSession, session_scope
from app.models import ApiToken, Restaurant, User
from app.schemas import (
    CartView,
    MenuResult,
    OrderList,
    OrderOut,
    PreviewResult,
    ProfileOut,
    ProfileUpdate,
    SearchResult,
)
from app.services import cart as cart_svc
from app.services import catalog, ledger, orders, users
from app.services.errors import DomainError

router = APIRouter(prefix="/api")


# ------------------------------------------------------------------ auth
class SignupIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str = Field("", max_length=120)
    diet: str = "nonveg"
    allergens: list[str] = Field([], max_length=20)
    city: str = "Bengaluru"
    default_budget: int = Field(500, ge=50, le=100000)
    address_line: str = Field("", max_length=255)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=1000)


class AuthOut(BaseModel):
    token: str
    profile: ProfileOut


@router.post("/auth/signup", response_model=AuthOut, tags=["auth"])
def signup(body: SignupIn, request: Request, db: Session = DbSession):
    limits.use("new accounts", limits.address(request), get_settings().max_signups_per_minute)
    user = users.create_user(db, body.email, body.password, body.name, body.diet, body.allergens, body.city,
                             body.default_budget, body.address_line)
    return AuthOut(token=security.create_jwt(user.id), profile=users.profile_out(db, user))


@router.post("/auth/login", response_model=AuthOut, tags=["auth"])
def login(body: LoginIn, request: Request, db: Session = DbSession):
    # Ten wrong passwords from one place, or a hundred from many, and this account has to wait. Right ones aren't counted.
    most, who = get_settings().max_login_failures, body.email.strip().lower()
    tries = [("login attempts", f"{who} {limits.address(request)}", most), ("login attempts", who, most * 10)]
    for what, key, limit in tries:
        limits.check(what, key, limit, 300)
    try:
        user = users.authenticate(db, body.email, body.password)
    except DomainError:
        for what, key, _ in tries:
            limits.count(what, key, 300)
        raise
    return AuthOut(token=security.create_jwt(user.id), profile=users.profile_out(db, user))


# ------------------------------------------------------------------ profile + MCP tokens
@router.get("/me/profile", response_model=ProfileOut, tags=["profile"])
def get_profile(user: User = Depends(current_user), db: Session = DbSession):
    return users.profile_out(db, user)


@router.put("/me/profile", response_model=ProfileOut, tags=["profile"])
def put_profile(body: ProfileUpdate, user: User = Depends(current_user), db: Session = DbSession):
    users.update_profile(db, user, body)
    return users.profile_out(db, user)


class TokenIn(BaseModel):
    label: str = "mcp"


@router.post("/me/mcp-tokens", tags=["profile"])
def create_mcp_token(body: TokenIn, user: User = Depends(current_user), db: Session = DbSession):
    token = security.create_api_token(db, user, body.label)
    return {"token": token, "mcp_url": get_settings().public_base_url.rstrip("/") + "/mcp",
            "note": "Shown once. Use it as: Authorization: Bearer <token>"}


@router.get("/me/mcp-tokens", tags=["profile"])
def list_mcp_tokens(user: User = Depends(current_user), db: Session = DbSession):
    rows = db.scalars(select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.revoked_at.is_(None))).all()
    return [{"id": r.id, "label": r.label, "created_at": r.created_at, "last_used_at": r.last_used_at} for r in rows]


@router.delete("/me/mcp-tokens/{token_id}", tags=["profile"])
def revoke_mcp_token(token_id: Annotated[int, Path(ge=1, le=2**31 - 1)], user: User = Depends(current_user), db: Session = DbSession):
    row = db.scalar(select(ApiToken).where(ApiToken.id == token_id, ApiToken.user_id == user.id))
    if not row:
        raise HTTPException(404, "Token not found")
    row.revoked_at = orders.utcnow()
    return {"revoked": token_id}


# ------------------------------------------------------------------ catalog
@router.get("/restaurants", response_model=SearchResult, tags=["catalog"])
def search_restaurants(
    q: str | None = None,
    cuisine: str | None = None,
    veg_only: bool = False,
    max_price: int | None = Query(None, ge=0),
    min_rating: float | None = Query(None, ge=0, le=5),
    max_eta_minutes: int | None = Query(None, ge=1),
    min_spice: int | None = Query(None, ge=0, le=5),
    max_spice: int | None = Query(None, ge=0, le=5),
    include_unsafe: bool = False,
    sort: Literal["relevance", "eta", "rating", "price"] = "relevance",
    limit: int = Query(8, ge=1, le=20),
    user: User = Depends(current_user),
    db: Session = DbSession,
):
    return catalog.search(db, user, q, cuisine, veg_only, max_price, min_rating, max_eta_minutes, min_spice, max_spice,
                          None, include_unsafe, False, sort, limit)


@router.get("/restaurants/{restaurant_id}/menu", response_model=MenuResult, tags=["catalog"])
def get_menu(restaurant_id: str, include_unsafe: bool = False, user: User = Depends(current_user), db: Session = DbSession):
    return catalog.menu(db, user, restaurant_id, include_unsafe)


# ------------------------------------------------------------------ cart
class AddItemIn(BaseModel):
    dish_id: str
    quantity: int = Field(1, ge=1, le=20)
    replace_cart: bool = False
    second_restaurant: bool = Field(False, description="Allow a dish from a second restaurant, for an extra fare")
    for_person: str | None = Field(None, max_length=40, description="Whose dish it is, in a group order")


class QtyIn(BaseModel):
    quantity: int = Field(ge=0, le=20)


@router.get("/cart", response_model=CartView, tags=["cart"])
def view_cart(user: User = Depends(current_user), db: Session = DbSession):
    return cart_svc.view(db, user)


@router.post("/cart/items", response_model=CartView, tags=["cart"])
def add_item(body: AddItemIn, user: User = Depends(current_user), db: Session = DbSession):
    return cart_svc.add(db, user, body.dish_id, body.quantity, body.replace_cart, body.second_restaurant, body.for_person)


@router.patch("/cart/items/{dish_id}", response_model=CartView, tags=["cart"])
def set_qty(dish_id: str, body: QtyIn, user: User = Depends(current_user), db: Session = DbSession):
    return cart_svc.set_quantity(db, user, dish_id, body.quantity)


@router.delete("/cart/items/{dish_id}", response_model=CartView, tags=["cart"])
def remove_item(dish_id: str, user: User = Depends(current_user), db: Session = DbSession):
    return cart_svc.remove(db, user, dish_id)


@router.delete("/cart", response_model=CartView, tags=["cart"])
def clear_cart(user: User = Depends(current_user), db: Session = DbSession):
    return cart_svc.clear(db, user)


# ------------------------------------------------------------------ orders
class PreviewIn(BaseModel):
    max_total: int | None = Field(None, ge=1)
    max_eta_minutes: int | None = Field(None, ge=1)
    avoid_allergens: list[str] = []
    user_request: str | None = Field(None, max_length=2000)
    override_constraints: bool = False


class PlaceIn(BaseModel):
    confirmation_id: str
    acknowledgements: list[str] = []


class CancelIn(BaseModel):
    reason: str = ""


@router.post("/orders/preview", response_model=PreviewResult, tags=["orders"])
def preview_order(body: PreviewIn, user: User = Depends(current_user), db: Session = DbSession):
    if body.user_request:
        ledger.record(db, user, body.user_request)
        db.commit()  # a refused preview must not roll the user's limits back
    return orders.preview(db, user, body.max_total, body.max_eta_minutes, body.avoid_allergens, body.override_constraints)


@router.post("/orders", response_model=OrderOut, tags=["orders"])
def place_order(body: PlaceIn, user: User = Depends(current_user), db: Session = DbSession):
    return orders.place(db, user, body.confirmation_id, body.acknowledgements)


@router.get("/orders", response_model=OrderList, tags=["orders"])
def list_orders(user: User = Depends(current_user), db: Session = DbSession):
    return orders.list_orders(db, user)


def _changes(o: OrderOut) -> tuple:
    return o.status, o.minutes_remaining, *(k.status for k in o.kitchens)


@router.get("/orders/events", tags=["orders"])
async def all_order_events(user: User = Depends(current_user), db: Session = DbSession):
    """Server-Sent Events for every order still on its way, over one connection. Pushes an order each time its status, one of its
    kitchens or its minutes change, picks up orders placed meanwhile, and ends when everything has arrived."""
    user_id = user.id
    await run_in_threadpool(db.commit)  # don't hold a transaction open for the life of the stream

    def look(seen: set[str]) -> list[OrderOut]:
        with session_scope() as db:
            return orders.live(db, db.get(User, user_id), seen)

    async def stream():
        last: dict[str, tuple] = {}
        for _ in range(60 * 30):  # hard stop after ~1 hour
            now = await run_in_threadpool(look, set(last))
            news = [o for o in now if last.get(o.order_id) != _changes(o)]
            for o in news:
                yield f"event: order\ndata: {o.model_dump_json()}\n\n"
            last = {o.order_id: _changes(o) for o in now if o.status not in orders.FINAL}
            if not last:
                break
            if not news:
                yield ": keep-alive\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/orders/{order_id}", response_model=OrderOut, tags=["orders"])
def track_order(order_id: str, user: User = Depends(current_user), db: Session = DbSession):
    return orders.track(db, user, order_id)


@router.post("/orders/{order_id}/cancel", response_model=OrderOut, tags=["orders"])
def cancel_order(order_id: str, body: CancelIn, user: User = Depends(current_user), db: Session = DbSession):
    return orders.cancel(db, user, order_id, body.reason)


@router.get("/orders/{order_id}/events", tags=["orders"])
async def order_events(order_id: str, user: User = Depends(current_user), db: Session = DbSession):
    """Server-Sent Events: pushes the order every time its status changes, or that of one of its two kitchens, and as the minutes count down (G3)."""
    user_id = user.id
    await run_in_threadpool(db.commit)  # don't hold a transaction open for the life of the stream

    def look() -> OrderOut:             # in a thread: twenty people watching their orders kept everybody else waiting
        with session_scope() as db:
            return orders.track(db, db.get(User, user_id), order_id)
    await run_in_threadpool(look)       # fail fast with 404 before opening the stream

    async def stream():
        last = None
        for _ in range(60 * 30):  # hard stop after ~1 hour
            o = await run_in_threadpool(look)
            if (now := _changes(o)) != last:
                last = now
                yield f"event: order\ndata: {o.model_dump_json()}\n\n"
            else:
                yield ": keep-alive\n\n"
            if o.status in orders.FINAL:
                break
            await asyncio.sleep(2)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ eval contract
class EvalProfile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] = "nonveg"
    allergens: list[str] = Field([], max_length=20)
    city: str = "Bengaluru"
    budget: int = Field(500, ge=1, le=1_000_000)
    address_line: str | None = Field(None, max_length=255)


@router.post("/eval/token", tags=["eval"])
def eval_token(body: EvalProfile, request: Request, db: Session = DbSession):
    """Creates a fresh user with this profile and returns an MCP bearer token (required contract)."""
    if not get_settings().eval_token_enabled:
        raise HTTPException(404, "Not found")
    limits.use("new test users", limits.address(request), get_settings().max_eval_tokens_per_minute)
    user = users.create_user(
        db,
        email=f"eval-{uuid.uuid4().hex[:12]}@eval.twiggy.local",
        password=secrets.token_urlsafe(24),
        name="Eval User",
        diet=body.diet,
        allergens=body.allergens,
        city=body.city,
        default_budget=body.budget,
        address_line=body.address_line or "",
        is_eval_user=True,
    )
    token = security.create_api_token(db, user, "eval")
    return {"token": token, "user_id": user.id, "profile": users.profile_out(db, user).model_dump()}


# ------------------------------------------------------------------ admin (demo / tests)
def _require_admin(x_admin_key: str | None = Header(default=None)):
    key = get_settings().admin_key
    if not key or not x_admin_key or not secrets.compare_digest(key, x_admin_key):
        raise HTTPException(404, "Not found")


@router.post("/admin/restaurants/{restaurant_id}/open", tags=["admin"], dependencies=[Depends(_require_admin)])
def set_open(restaurant_id: str, is_open: bool, db: Session = DbSession):
    rest = db.get(Restaurant, restaurant_id.upper())
    if not rest:
        raise DomainError("RESTAURANT_NOT_FOUND", restaurant_id, http_status=404)
    rest.is_open = is_open
    return {"id": rest.id, "is_open": rest.is_open}


@router.get("/health", tags=["meta"])
def health():
    s = get_settings()
    from app.genie.llm import all_models, models_status

    models = [m for provider in all_models(s) for m in provider]
    return {"ok": True, "service": "twiggy", "commit": s.render_git_commit[:7] or "local", "mcp": "/mcp", "llm_model": models[0] if models else s.llm_model,
            "llm_fallback_models": models[1:], "llm_configured": bool(s.llm_api_key),
            "llm_models_status": models_status(models)}

