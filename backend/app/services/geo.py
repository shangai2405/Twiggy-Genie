"""Distance and delivery-time maths.

ETA = prep minutes + travel minutes, where
travel = handoff buffer + haversine(restaurant, user) / rider speed.
"""
import math
from datetime import datetime, time
from zoneinfo import ZoneInfo

from app.config import get_settings

IST = ZoneInfo("Asia/Kolkata")

# Default delivery point per city (the centroid of the dataset's restaurants in
# that city). Used when a profile has no lat/lng, e.g. eval users that only
# give a city.
CITY_CENTERS: dict[str, tuple[float, float]] = {
    "Bengaluru": (12.9680, 77.5871),
    "Mumbai": (19.0590, 72.8782),
    "Delhi": (28.6225, 77.2146),
    "Hyderabad": (17.3892, 78.4804),
    "Chennai": (13.0689, 80.2747),
    "Pune": (18.5116, 73.8745),
}
_CITY_ALIASES = {"bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi", "madras": "Chennai", "poona": "Pune"}


def normalize_city(city: str | None) -> str:
    c = (city or "").strip()
    if not c:
        return "Bengaluru"
    for known in CITY_CENTERS:
        if known.lower() == c.lower():
            return known
    if c.lower() in _CITY_ALIASES:
        return _CITY_ALIASES[c.lower()]
    raise ValueError(f"Twiggy doesn't deliver in '{city}' yet. Cities: {', '.join(CITY_CENTERS)}")


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p = math.pi / 180
    dlat, dlng = (lat2 - lat1) * p, (lng2 - lng1) * p
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin(dlng / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(h))


def travel_minutes(distance_km: float) -> int:
    s = get_settings()
    return math.ceil(s.handoff_minutes + distance_km / s.rider_speed_kmph * 60)


def eta_minutes(prep_minutes: int, distance_km: float) -> int:
    return prep_minutes + travel_minutes(distance_km)


def open_now(open_hours: str, now: datetime | None = None) -> bool:
    """'10:00-23:00' or overnight '18:00-02:00', evaluated in IST."""
    try:
        start_s, end_s = open_hours.split("-")
        start = time.fromisoformat(start_s.strip())
        end = time.fromisoformat(end_s.strip())
    except ValueError:
        return True
    t = (now or datetime.now(IST)).astimezone(IST).time()
    if start <= end:
        return start <= t < end
    return t >= start or t < end  # wraps past midnight


def meal_slot(now: datetime | None = None) -> str:
    h = (now or datetime.now(IST)).astimezone(IST).hour
    if 5 <= h < 11:
        return "breakfast"
    if 11 <= h < 16:
        return "lunch"
    if 16 <= h < 19:
        return "evening snacks"
    if 19 <= h < 23:
        return "dinner"
    return "late-night"
