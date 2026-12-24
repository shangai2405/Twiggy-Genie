"""Create tables and load the Twiggy dataset (idempotent).

Run:  python -m app.seed            # create + seed if empty
      python -m app.seed --reset    # drop everything and reseed
"""
import argparse
import json
from pathlib import Path

from sqlalchemy import func, select

from app import db as dbmod
from app.db import Base, session_scope
from app.models import Dish, Restaurant
from app.services.rules import listed, scrub_merchant_text

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def create_tables() -> None:
    Base.metadata.create_all(dbmod.engine)


def seed(force: bool = False) -> dict:
    create_tables()
    with session_scope() as db:
        if not force and db.scalar(select(func.count()).select_from(Restaurant)):
            return {"seeded": False}
        restaurants = json.loads((DATA_DIR / "restaurants.json").read_text())
        dishes = json.loads((DATA_DIR / "dishes.json").read_text())
        flagged = []
        for r in restaurants:
            clean, was_flagged = scrub_merchant_text(r.get("description", ""))
            if was_flagged:
                flagged.append(r["id"])
            db.add(Restaurant(
                id=r["id"], name=r["name"], city=r["city"], cuisine=r["cuisine"],
                description_raw=r.get("description", ""), description_safe=clean, injection_flagged=was_flagged,
                lat=r["lat"], lng=r["lng"], rating=r["rating"], open_hours=r["open_hours"],
                is_open=bool(r["is_open"]), price_band=r["price_band"],
            ))
        db.flush()
        for d in dishes:
            db.add(Dish(
                id=d["id"], restaurant_id=d["restaurant_id"], name=d["name"], veg_type=d["veg_type"],
                jain_friendly=bool(d["jain_friendly"]), spice_level=int(d["spice_level"]),
                allergens=listed(d.get("allergens")), price=int(d["price"]),
                prep_minutes=int(d["prep_minutes"]), rating=float(d["rating"]),
            ))
        return {"seeded": True, "restaurants": len(restaurants), "dishes": len(dishes), "injection_flagged": flagged}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--reset", action="store_true", help="drop all tables first")
    args = p.parse_args()
    if args.reset:
        Base.metadata.drop_all(dbmod.engine)
    print(seed())


if __name__ == "__main__":
    main()
