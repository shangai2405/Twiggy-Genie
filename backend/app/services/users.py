from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import security
from app.models import Dish, Order, OrderItem, Restaurant, User
from app.schemas import Address, ProfileOut, ProfileUpdate, UsualOrder
from app.services import geo, rules
from app.services.errors import DomainError


def user_point(user: User) -> tuple[float, float]:
    if user.lat is not None and user.lng is not None:
        return user.lat, user.lng
    return geo.CITY_CENTERS[geo.normalize_city(user.city)]


def user_address(user: User) -> Address:
    lat, lng = user_point(user)
    line = user.address_line or f"{user.city} city centre (default delivery point)"
    return Address(line=line, city=user.city, lat=lat, lng=lng)


def create_user(
    db: Session,
    email: str,
    password: str,
    name: str = "",
    diet: str = "nonveg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    default_budget: int = 500,
    address_line: str = "",
    lat: float | None = None,
    lng: float | None = None,
    is_eval_user: bool = False,
) -> User:
    email = email.strip().lower()
    if db.scalar(select(User).where(User.email == email)):
        raise DomainError("EMAIL_TAKEN", "An account with this email already exists.", http_status=409)
    if len(password) < 8:
        raise DomainError("WEAK_PASSWORD", "Password must be at least 8 characters.")
    try:
        user = User(
            email=email,
            password_hash=security.hash_password(password),
            name=name.strip(),
            diet=rules.normalize_diet(diet),
            allergens=rules.normalize_allergens(allergens),
            city=geo.normalize_city(city),
            default_budget=int(default_budget),
            address_line=address_line,
            lat=lat,
            lng=lng,
            is_eval_user=is_eval_user,
        )
    except ValueError as e:
        raise DomainError("INVALID_PROFILE", str(e), http_status=422) from e
    db.add(user)
    db.flush()
    return user


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not user or not security.verify_password(password, user.password_hash):
        raise DomainError("INVALID_CREDENTIALS", "Email or password is incorrect.", http_status=401)
    return user


def update_profile(db: Session, user: User, upd: ProfileUpdate) -> User:
    try:
        if upd.name is not None:
            user.name = upd.name.strip()
        if upd.diet is not None:
            user.diet = rules.normalize_diet(upd.diet)
        if upd.allergens is not None:
            user.allergens = rules.normalize_allergens(upd.allergens)
        if upd.city is not None:
            new_city = geo.normalize_city(upd.city)
            if new_city != user.city and upd.lat is None:
                user.lat = user.lng = None  # old pin is in another city
            user.city = new_city
        if upd.address_line is not None:
            user.address_line = upd.address_line.strip()
        if upd.lat is not None and upd.lng is not None:
            centre = geo.CITY_CENTERS[user.city]
            if geo.haversine_km(upd.lat, upd.lng, *centre) > 40:
                raise ValueError(f"That location is not in {user.city}.")
            user.lat, user.lng = upd.lat, upd.lng
        if upd.default_budget is not None:
            user.default_budget = upd.default_budget
    except ValueError as e:
        raise DomainError("INVALID_PROFILE", str(e), http_status=422) from e
    db.flush()
    return user


def usual_orders(db: Session, user: User, limit: int = 3) -> list[UsualOrder]:
    rows = db.execute(
        select(Restaurant.id, Restaurant.name, OrderItem.dish_id, Dish.name, func.sum(OrderItem.quantity).label("n"))
        .select_from(Order)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(Dish, Dish.id == OrderItem.dish_id)
        .join(Restaurant, Restaurant.id == Dish.restaurant_id)      # not the order's: it may have used two
        .where(Order.user_id == user.id, Order.cancelled_at.is_(None))
        .group_by(Restaurant.id, Restaurant.name, OrderItem.dish_id, Dish.name)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(limit * 4)
    ).all()
    safe = {d.id for d in db.scalars(select(Dish).where(Dish.id.in_([r[2] for r in rows])))      # a friend's dish isn't "your usual"
            if rules.check_dish(user.diet, user.allergens or [], d.veg_type, d.jain_friendly, d.allergens or []).safe}
    rows = [r for r in rows if r[2] in safe][:limit]
    return [UsualOrder(restaurant_id=r[0], restaurant_name=r[1], dish_id=r[2], dish_name=r[3], times_ordered=int(r[4])) for r in rows]


def profile_out(db: Session, user: User, now: datetime | None = None) -> ProfileOut:
    now = now or datetime.now(geo.IST)
    return ProfileOut(
        name=user.name,
        email=user.email,
        diet=user.diet,
        allergens=list(user.allergens or []),
        city=user.city,
        address_line=user_address(user).line,
        lat=user.lat,
        lng=user.lng,
        default_budget=user.default_budget,
        local_time_ist=now.astimezone(geo.IST).strftime("%a %H:%M"),
        meal_slot=geo.meal_slot(now),
        usual_orders=usual_orders(db, user),
    )
