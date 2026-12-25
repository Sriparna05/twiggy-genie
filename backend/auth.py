"""JWT authentication, password verification, and /api/eval/token user provisioning."""

from datetime import datetime, timedelta, timezone
import uuid
import bcrypt
import jwt
from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from backend.config import CITY_COORDINATES, get_settings
from backend.database import get_db
from backend.guardrails import normalize_allergen, normalize_diet
from backend.models import User


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except ValueError:
        return False


def create_access_token(user_id: str) -> str:
    settings = get_settings()
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "iat": now,
        "exp": now + timedelta(hours=settings.jwt_expire_hours),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> str:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")
        return str(user_id)
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired") from exc
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid bearer token") from exc


def extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header (expected: Bearer <token>)",
        )
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Malformed Authorization header (expected: Bearer <token>)",
        )
    return parts[1]


def get_user_from_token(token: str, db: Session) -> User:
    user_id = decode_token(token)
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user


def get_current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> User:
    token = extract_bearer_token(authorization)
    return get_user_from_token(token, db)


def serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "city": user.city,
        "address": user.address,
        "lat": user.lat,
        "lng": user.lng,
        "diet": user.diet,
        "allergens": list(user.allergens or []),
        "default_budget": user.default_budget,
    }


def create_eval_user_and_token(
    db: Session,
    diet: str = "veg",
    allergens: list[str] | None = None,
    city: str = "Bengaluru",
    budget: int = 500,
    address: str | None = None,
) -> tuple[User, str]:
    """Create a fresh, isolated user for automated tests and return (user, jwt_token)."""
    clean_city = city.strip().title() if city else "Bengaluru"
    if clean_city.lower() in ("bangalore", "bengaluru"):
        clean_city = "Bengaluru"
    lat, lng = CITY_COORDINATES.get(clean_city, CITY_COORDINATES["Bengaluru"])
    user_id = str(uuid.uuid4())
    clean_allergens = sorted({normalize_allergen(a) for a in (allergens or []) if a and a.strip()})
    user = User(
        id=user_id,
        email=f"eval-{user_id[:12]}@twiggy.eval",
        name=f"Eval User ({clean_city})",
        password_hash=hash_password(uuid.uuid4().hex),
        city=clean_city,
        address=address or f"Central {clean_city}, India",
        lat=lat,
        lng=lng,
        diet=normalize_diet(diet),
        allergens=clean_allergens,
        default_budget=int(budget),
        is_eval_user=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user, create_access_token(user.id)
