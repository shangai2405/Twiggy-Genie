from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import security
from app.models import Dish, Order, OrderItem, Restaurant, User
from app.schemas import Address, ProfileOut, ProfileUpdate, UsualOrder
from app.services import geo, rules
from app.services.errors import DomainError


def lock(db: Session, user: User) -> None:
    """One change at a time per user, held until the transaction ends. Two previews of the same cart, confirmed in the same moment, each
    found the cart full, and each became an order. Updating a column to its own value takes the row's lock on Postgres and the write lock
    on SQLite. Everything read before may be out of date by then, so it is read again."""
    db.execute(update(User).where(User.id == user.id).values(default_budget=User.default_budget).execution_options(synchronize_session=False))
    db.expire_all()


def user_point(user: User) -> tuple[float, float]:
    if user.lat is not None and user.lng is not None:
        return user.lat, user.lng
    return geo.CITY_CENTERS[geo.normalize_city(user.city)]


def default_address(city: str) -> str:
    return f"{city} city centre (default delivery point)"


def _own_address(line: str) -> str:
    """What to store. A form that shows the default sends it back like an address, and "Bengaluru city centre" then stayed after a move to Mumbai."""
    line = line.strip()
    return "" if line in {default_address(c) for c in geo.CITY_CENTERS} else line


def user_address(user: User) -> Address:
    lat, lng = user_point(user)
    return Address(line=user.address_line or default_address(user.city), city=user.city, lat=lat, lng=lng)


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
    taken = DomainError("EMAIL_TAKEN", "An account with this email already exists.", http_status=409)
    if db.scalar(select(User).where(User.email == email)):
        raise taken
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
            address_line=_own_address(address_line),
            lat=lat,
            lng=lng,
            is_eval_user=is_eval_user,
        )
    except ValueError as e:
        raise DomainError("INVALID_PROFILE", str(e), http_status=422) from e
    db.add(user)
    try:
        db.flush()
    except IntegrityError as e:         # signed up twice in the same moment
        raise taken from e
    return user


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not security.verify_password(password, user.password_hash if user else security.no_password()) or not user:
        raise DomainError("INVALID_CREDENTIALS", "Email or password is incorrect.", http_status=401)
    return user


def update_profile(db: Session, user: User, upd: ProfileUpdate) -> User:
    lock(db, user)
    try:
        if upd.name is not None:
            user.name = upd.name.strip()
        if upd.diet is not None:
            user.diet = rules.normalize_diet(upd.diet)
        if upd.allergens is not None:
            user.allergens = rules.normalize_allergens(upd.allergens)
        if upd.city is not None:
            new_city = geo.normalize_city(upd.city)
            if new_city != user.city:       # the old street and pin are in another city
                user.lat = user.lng = None
                user.address_line = ""
            user.city = new_city
        if upd.address_line is not None:
            user.address_line = _own_address(upd.address_line)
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
            if rules.check_dish(user.diet, user.allergens or [], d.veg_type, d.jain_friendly, d.allergens).safe}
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
        address_is_default=not user.address_line,
        lat=user.lat,
        lng=user.lng,
        default_budget=user.default_budget,
        local_time_ist=now.astimezone(geo.IST).strftime("%a %H:%M"),
        meal_slot=geo.meal_slot(now),
        usual_orders=usual_orders(db, user),
    )
