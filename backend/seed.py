"""Idempotent database seeder for the Twiggy Genie v1 dataset and demo users."""

import json
import uuid
from pathlib import Path
import bcrypt
from sqlalchemy.orm import Session

from backend.config import BASE_DIR, CITY_COORDINATES
from backend.models import Dish, Restaurant, User


DATA_DIR = BASE_DIR / "data"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def seed_database(db: Session) -> dict[str, int]:
    """Load all 120 restaurants and 3,000 dishes preserving exact dataset IDs."""
    existing_rests = db.query(Restaurant).count()
    existing_dishes = db.query(Dish).count()

    inserted_rests = 0
    inserted_dishes = 0

    if existing_rests == 0:
        restaurants_path = DATA_DIR / "restaurants.json"
        restaurants_raw = json.loads(restaurants_path.read_text(encoding="utf-8"))
        rest_objs = [
            Restaurant(
                id=r["id"],
                name=r["name"],
                city=r["city"],
                cuisine=r["cuisine"],
                description=r["description"],
                lat=float(r["lat"]),
                lng=float(r["lng"]),
                rating=float(r["rating"]),
                open_hours=r["open_hours"],
                is_open=bool(r["is_open"]),
                price_band=int(r["price_band"]),
            )
            for r in restaurants_raw
        ]
        db.bulk_save_objects(rest_objs)
        db.commit()
        inserted_rests = len(rest_objs)

    if existing_dishes == 0:
        dishes_path = DATA_DIR / "dishes.json"
        dishes_raw = json.loads(dishes_path.read_text(encoding="utf-8"))
        dish_objs = [
            Dish(
                id=d["id"],
                restaurant_id=d["restaurant_id"],
                name=d["name"],
                veg_type=d["veg_type"],
                jain_friendly=bool(d["jain_friendly"]),
                spice_level=int(d["spice_level"]),
                allergens=list(d.get("allergens", [])),
                price=int(d["price"]),
                prep_minutes=int(d["prep_minutes"]),
                rating=float(d["rating"]),
            )
            for d in dishes_raw
        ]
        db.bulk_save_objects(dish_objs)
        db.commit()
        inserted_dishes = len(dish_objs)

    # Seed 3 clean demo accounts for easy testing in incognito / walkthrough
    demo_accounts = [
        {
            "email": "priya.veg@twiggy.demo",
            "password": "twiggy123",
            "name": "Priya (Veg · No Peanut)",
            "city": "Bengaluru",
            "address": "100 Feet Road, Indiranagar, Bengaluru",
            "diet": "veg",
            "allergens": ["peanut"],
            "default_budget": 400,
        },
        {
            "email": "aarav.jain@twiggy.demo",
            "password": "twiggy123",
            "name": "Aarav (Jain · No Gluten)",
            "city": "Mumbai",
            "address": "Linking Road, Bandra West, Mumbai",
            "diet": "jain",
            "allergens": ["gluten"],
            "default_budget": 500,
        },
        {
            "email": "rohan.nonveg@twiggy.demo",
            "password": "twiggy123",
            "name": "Rohan (Non-Veg · No Shellfish)",
            "city": "Chennai",
            "address": "Anna Nagar, Chennai",
            "diet": "nonveg",
            "allergens": ["shellfish"],
            "default_budget": 600,
        },
    ]

    for acc in demo_accounts:
        if not db.query(User).filter(User.email == acc["email"]).first():
            lat, lng = CITY_COORDINATES.get(acc["city"], (12.9716, 77.5946))
            db.add(
                User(
                    id=str(uuid.uuid4()),
                    email=acc["email"],
                    name=acc["name"],
                    password_hash=hash_password(acc["password"]),
                    city=acc["city"],
                    address=acc["address"],
                    lat=lat,
                    lng=lng,
                    diet=acc["diet"],
                    allergens=acc["allergens"],
                    default_budget=acc["default_budget"],
                    is_eval_user=False,
                )
            )
    db.commit()

    return {
        "restaurants": existing_rests or inserted_rests,
        "dishes": existing_dishes or inserted_dishes,
    }
