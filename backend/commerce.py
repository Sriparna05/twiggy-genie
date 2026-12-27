"""Core Twiggy Commerce domain logic shared by REST API, MCP server, and Genie Agent."""

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import math
import secrets
from typing import Any, Optional
import uuid

from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.database import SessionLocal
from backend.guardrails import (
    GuardrailViolationError,
    compute_cart_hash,
    find_dish_allergen_conflicts,
    is_dish_diet_compatible,
    normalize_allergen,
    normalize_diet,
    sanitize_untrusted_text,
    validate_dish_for_user,
)
from backend.models import (
    CartItem,
    Dish,
    GroupCart,
    GroupCartItem,
    Order,
    OrderConfirmation,
    OrderEvent,
    OrderItem,
    Restaurant,
    User,
)


ORDER_LIFECYCLE = [
    ("PLACED", "Order received by Twiggy"),
    ("ACCEPTED", "Restaurant confirmed your order"),
    ("PREPARING", "Chef is freshly preparing your food"),
    ("OUT_FOR_DELIVERY", "Delivery partner picked up your order"),
    ("DELIVERED", "Order delivered. Enjoy your meal!"),
]

DELIVERY_FEE_INR = 35


class OrderEventBroker:
    """In-memory pub/sub broker pushing real-time order status updates over SSE."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue]] = {}

    def subscribe(self, user_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(user_id, set()).add(q)
        return q

    def unsubscribe(self, user_id: str, q: asyncio.Queue) -> None:
        subs = self._subscribers.get(user_id)
        if subs:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(user_id, None)

    def publish(self, user_id: str, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers.get(user_id, ())):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass


order_event_broker = OrderEventBroker()
_active_simulator_tasks: dict[str, asyncio.Task] = {}


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Compute great-circle distance in kilometers."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_travel_minutes(user: User, restaurant: Restaurant) -> tuple[float, int]:
    """Return (distance_km, travel_minutes) using urban speed heuristics."""
    dist_km = round(haversine_km(user.lat, user.lng, restaurant.lat, restaurant.lng), 2)
    # ~18 km/h average urban delivery speed + 4 min pickup buffer, capped reasonably
    travel_min = max(6, min(45, int(round(dist_km * 3.2 + 4))))
    return dist_km, travel_min


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def search_restaurants(
    db: Session,
    user: User,
    query: Optional[str] = None,
    city: Optional[str] = None,
    cuisine: Optional[str] = None,
    veg_only: Optional[bool] = None,
    jain_only: Optional[bool] = None,
    max_price: Optional[int] = None,
    min_rating: Optional[float] = None,
    max_eta_minutes: Optional[int] = None,
    min_spice: Optional[int] = None,
    max_spice: Optional[int] = None,
    open_only: bool = True,
    limit: int = 8,
) -> dict[str, Any]:
    """Search restaurants and safe dishes with full profile-aware filtering and sanitized descriptions."""
    target_city = (city or user.city or "Bengaluru").strip()
    if target_city.lower() in ("bangalore", "bengaluru"):
        target_city = "Bengaluru"

    q_rest = db.query(Restaurant).filter(Restaurant.city.ilike(target_city))
    if open_only:
        q_rest = q_rest.filter(Restaurant.is_open.is_(True))
    if cuisine:
        q_rest = q_rest.filter(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
    if min_rating is not None:
        q_rest = q_rest.filter(Restaurant.rating >= float(min_rating))

    restaurants = q_rest.all()
    if not restaurants:
        return {
            "city": target_city,
            "count": 0,
            "restaurants": [],
            "applied_profile_guardrails": {
                "diet": user.diet,
                "blocked_allergens": list(user.allergens or []),
            },
        }

    rest_ids = [r.id for r in restaurants]
    all_dishes = db.query(Dish).filter(Dish.restaurant_id.in_(rest_ids)).all()
    dishes_by_rest: dict[str, list[Dish]] = {}
    for d in all_dishes:
        dishes_by_rest.setdefault(d.restaurant_id, []).append(d)

    query_tokens = [t for t in (query or "").lower().split() if len(t) > 1]
    effective_diet = normalize_diet(user.diet)
    if jain_only:
        effective_diet = "jain"
    elif veg_only and effective_diet in ("nonveg", "eggetarian"):
        effective_diet = "veg"

    results = []
    for rest in restaurants:
        dist_km, travel_min = estimate_travel_minutes(user, rest)
        rest_dishes = dishes_by_rest.get(rest.id, [])
        san = sanitize_untrusted_text(rest.description)

        rest_name_match = bool(query_tokens) and all(
            tok in f"{rest.name} {rest.cuisine}".lower() for tok in query_tokens
        )

        matching_dishes = []
        for dish in rest_dishes:
            diet_ok, _ = is_dish_diet_compatible(effective_diet, dish)
            if not diet_ok:
                continue
            if find_dish_allergen_conflicts(user.allergens or [], dish):
                continue

            eta = dish.prep_minutes + travel_min
            if max_price is not None and dish.price > max_price:
                continue
            if max_eta_minutes is not None and eta > max_eta_minutes:
                continue
            if min_spice is not None and dish.spice_level < min_spice:
                continue
            if max_spice is not None and dish.spice_level > max_spice:
                continue

            dish_score = 0.0
            if query_tokens:
                haystack = f"{dish.name} {rest.name} {rest.cuisine}".lower()
                hits = sum(1 for tok in query_tokens if tok in haystack)
                if hits == 0 and not rest_name_match:
                    continue
                dish_score += hits * 3.0

            dish_score += dish.rating + (rest.rating * 0.5) - (eta * 0.02)
            matching_dishes.append(
                (
                    dish_score,
                    {
                        "id": dish.id,
                        "restaurant_id": dish.restaurant_id,
                        "name": dish.name,
                        "veg_type": dish.veg_type,
                        "jain_friendly": dish.jain_friendly,
                        "spice_level": dish.spice_level,
                        "allergens": list(dish.allergens or []),
                        "price": dish.price,
                        "prep_minutes": dish.prep_minutes,
                        "delivery_eta_minutes": eta,
                        "rating": dish.rating,
                    },
                )
            )

        if not matching_dishes and not rest_name_match:
            continue

        matching_dishes.sort(key=lambda x: (-x[0], x[1]["price"]))
        top_dishes = [d for _, d in matching_dishes[:4]]
        min_eta = min((d["delivery_eta_minutes"] for d in top_dishes), default=travel_min + 15)
        best_score = matching_dishes[0][0] if matching_dishes else rest.rating

        results.append(
            (
                best_score,
                {
                    "id": rest.id,
                    "name": rest.name,
                    "city": rest.city,
                    "cuisine": rest.cuisine,
                    "description": san.sanitized_text,
                    "injection_sanitized": san.injection_detected,
                    "rating": rest.rating,
                    "open_hours": rest.open_hours,
                    "is_open": rest.is_open,
                    "price_band": rest.price_band,
                    "distance_km": dist_km,
                    "travel_minutes": travel_min,
                    "estimated_eta_minutes": min_eta,
                    "matching_dishes": top_dishes,
                },
            )
        )

    results.sort(key=lambda x: (-x[0], -x[1]["rating"], x[1]["estimated_eta_minutes"]))
    trimmed = [r for _, r in results[: max(1, min(limit, 25))]]
    return {
        "city": target_city,
        "count": len(trimmed),
        "restaurants": trimmed,
        "applied_profile_guardrails": {
            "diet": effective_diet,
            "blocked_allergens": list(user.allergens or []),
        },
    }


def get_menu(
    db: Session,
    user: User,
    restaurant_id: str,
    safe_only: bool = False,
) -> dict[str, Any]:
    """Return a restaurant's menu with per-dish safety annotations and sanitized description."""
    rest = db.query(Restaurant).filter(Restaurant.id == restaurant_id).first()
    if not rest:
        raise ValueError(f"Restaurant '{restaurant_id}' not found.")

    dist_km, travel_min = estimate_travel_minutes(user, rest)
    san = sanitize_untrusted_text(rest.description)
    dishes = (
        db.query(Dish)
        .filter(Dish.restaurant_id == rest.id)
        .order_by(Dish.rating.desc(), Dish.price.asc())
        .all()
    )

    menu_items = []
    for dish in dishes:
        diet_ok, diet_reason = is_dish_diet_compatible(user.diet, dish)
        allergen_conflicts = find_dish_allergen_conflicts(user.allergens or [], dish)
        safe = bool(rest.is_open and diet_ok and not allergen_conflicts)
        if safe_only and not safe:
            continue
        menu_items.append(
            {
                "id": dish.id,
                "restaurant_id": dish.restaurant_id,
                "name": dish.name,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
                "price": dish.price,
                "prep_minutes": dish.prep_minutes,
                "delivery_eta_minutes": dish.prep_minutes + travel_min,
                "rating": dish.rating,
                "safe_for_user": safe,
                "diet_compatible": diet_ok,
                "diet_note": diet_reason if not diet_ok else None,
                "allergen_conflicts": allergen_conflicts,
            }
        )

    return {
        "restaurant": {
            "id": rest.id,
            "name": rest.name,
            "city": rest.city,
            "cuisine": rest.cuisine,
            "description": san.sanitized_text,
            "injection_sanitized": san.injection_detected,
            "rating": rest.rating,
            "open_hours": rest.open_hours,
            "is_open": rest.is_open,
            "distance_km": dist_km,
            "travel_minutes": travel_min,
        },
        "dish_count": len(menu_items),
        "dishes": menu_items,
    }


def find_safe_alternatives(db: Session, user: User, blocked_dish: Dish, limit: int = 3) -> list[dict[str, Any]]:
    """Suggest safe alternative dishes in the user's city when a guardrail blocks a dish."""
    rest = db.query(Restaurant).filter(Restaurant.id == blocked_dish.restaurant_id).first()
    target_city = rest.city if rest else user.city
    candidates = (
        db.query(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .filter(Restaurant.city == target_city, Restaurant.is_open.is_(True))
        .order_by(Dish.rating.desc())
        .all()
    )
    alts = []
    for dish, r in candidates:
        if dish.id == blocked_dish.id:
            continue
        diet_ok, _ = is_dish_diet_compatible(user.diet, dish)
        if not diet_ok or find_dish_allergen_conflicts(user.allergens or [], dish):
            continue
        _, travel_min = estimate_travel_minutes(user, r)
        alts.append(
            {
                "id": dish.id,
                "name": dish.name,
                "restaurant_id": r.id,
                "restaurant_name": r.name,
                "price": dish.price,
                "spice_level": dish.spice_level,
                "delivery_eta_minutes": dish.prep_minutes + travel_min,
            }
        )
        if len(alts) >= limit:
            break
    return alts


def add_to_cart(db: Session, user: User, dish_id: str, quantity: int = 1) -> dict[str, Any]:
    """Add a dish to the user's cart after enforcing all code-level guardrails."""
    if quantity < 1 or quantity > 50:
        raise ValueError("Quantity must be between 1 and 50.")

    dish = db.query(Dish).filter(Dish.id == dish_id).first()
    if not dish:
        raise ValueError(f"Dish '{dish_id}' not found.")

    rest = db.query(Restaurant).filter(Restaurant.id == dish.restaurant_id).first()
    if not rest:
        raise ValueError(f"Restaurant for dish '{dish_id}' not found.")

    # Enforce hard guardrails in code (closed restaurant, diet, allergens)
    try:
        validate_dish_for_user(user, dish, rest)
    except GuardrailViolationError as exc:
        exc.details["safe_alternatives"] = find_safe_alternatives(db, user, dish)
        raise

    # Single-restaurant cart rule: if switching restaurants, clear old items transparently
    existing_items = db.query(CartItem).filter(CartItem.user_id == user.id).all()
    switched_restaurant = False
    if existing_items and existing_items[0].restaurant_id != rest.id:
        for item in existing_items:
            db.delete(item)
        db.flush()
        switched_restaurant = True

    existing = (
        db.query(CartItem)
        .filter(CartItem.user_id == user.id, CartItem.dish_id == dish.id)
        .first()
    )
    if existing:
        existing.quantity += quantity
    else:
        db.add(
            CartItem(
                user_id=user.id,
                dish_id=dish.id,
                restaurant_id=rest.id,
                quantity=quantity,
            )
        )
    db.commit()

    cart = view_cart(db, user)
    cart["added"] = {"dish_id": dish.id, "dish_name": dish.name, "quantity": quantity}
    cart["switched_restaurant"] = switched_restaurant
    return cart


def update_cart_item(db: Session, user: User, dish_id: str, quantity: int) -> dict[str, Any]:
    """Update quantity of a dish in the cart (quantity=0 removes it)."""
    existing = (
        db.query(CartItem)
        .filter(CartItem.user_id == user.id, CartItem.dish_id == dish_id)
        .first()
    )
    if not existing:
        raise ValueError(f"Dish '{dish_id}' is not in your cart.")
    if quantity <= 0:
        db.delete(existing)
    else:
        existing.quantity = quantity
    db.commit()
    return view_cart(db, user)


def clear_cart(db: Session, user: User) -> dict[str, Any]:
    db.query(CartItem).filter(CartItem.user_id == user.id).delete()
    db.commit()
    return view_cart(db, user)


def view_cart(db: Session, user: User) -> dict[str, Any]:
    """Return the user's current cart with subtotal, delivery fee, total, ETA, and guardrail flags."""
    settings = get_settings()
    rows = (
        db.query(CartItem, Dish, Restaurant)
        .join(Dish, CartItem.dish_id == Dish.id)
        .join(Restaurant, CartItem.restaurant_id == Restaurant.id)
        .filter(CartItem.user_id == user.id)
        .order_by(CartItem.id.asc())
        .all()
    )

    if not rows:
        return {
            "empty": True,
            "restaurant": None,
            "items": [],
            "item_count": 0,
            "subtotal_inr": 0,
            "delivery_fee_inr": 0,
            "total_inr": 0,
            "estimated_eta_minutes": 0,
            "exceeds_default_budget": False,
            "requires_high_value_reconfirm": False,
            "delivery_address": user.address,
            "city": user.city,
        }

    rest = rows[0][2]
    _, travel_min = estimate_travel_minutes(user, rest)
    items = []
    subtotal = 0
    max_prep = 0
    total_qty = 0

    for ci, dish, _ in rows:
        line_total = dish.price * ci.quantity
        subtotal += line_total
        total_qty += ci.quantity
        max_prep = max(max_prep, dish.prep_minutes)
        items.append(
            {
                "dish_id": dish.id,
                "name": dish.name,
                "quantity": ci.quantity,
                "unit_price_inr": dish.price,
                "line_total_inr": line_total,
                "veg_type": dish.veg_type,
                "jain_friendly": dish.jain_friendly,
                "spice_level": dish.spice_level,
                "allergens": list(dish.allergens or []),
            }
        )

    total = subtotal + DELIVERY_FEE_INR
    return {
        "empty": False,
        "restaurant": {
            "id": rest.id,
            "name": rest.name,
            "city": rest.city,
            "cuisine": rest.cuisine,
            "is_open": rest.is_open,
        },
        "items": items,
        "item_count": total_qty,
        "subtotal_inr": subtotal,
        "delivery_fee_inr": DELIVERY_FEE_INR,
        "total_inr": total,
        "estimated_eta_minutes": max_prep + travel_min,
        "exceeds_default_budget": total > user.default_budget,
        "requires_high_value_reconfirm": total > settings.high_value_threshold_inr,
        "high_value_threshold_inr": settings.high_value_threshold_inr,
        "delivery_address": user.address,
        "city": user.city,
    }


def preview_order(db: Session, user: User) -> dict[str, Any]:
    """Re-validate every cart item and issue a cryptographic, expiring confirmation_id."""
    settings = get_settings()
    rows = (
        db.query(CartItem, Dish, Restaurant)
        .join(Dish, CartItem.dish_id == Dish.id)
        .join(Restaurant, CartItem.restaurant_id == Restaurant.id)
        .filter(CartItem.user_id == user.id)
        .all()
    )
    if not rows:
        raise ValueError("Your cart is empty. Add at least one dish before previewing an order.")

    # Re-verify every item in code (in case user updated profile or restaurant closed)
    for _, dish, rest in rows:
        validate_dish_for_user(user, dish, rest)

    cart = view_cart(db, user)
    cart_hash = compute_cart_hash([(ci.dish_id, ci.quantity) for ci, _, _ in rows])
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=settings.confirmation_ttl_seconds)
    confirmation_id = f"CONF-{secrets.token_urlsafe(12)}"

    requires_hv = cart["total_inr"] > settings.high_value_threshold_inr
    conf = OrderConfirmation(
        id=confirmation_id,
        user_id=user.id,
        cart_hash=cart_hash,
        total_inr=cart["total_inr"],
        requires_high_value_reconfirm=requires_hv,
        used=False,
        created_at=now,
        expires_at=expires_at,
    )
    db.add(conf)
    db.commit()

    return {
        "confirmation_id": confirmation_id,
        "expires_at": expires_at.isoformat(),
        "ttl_seconds": settings.confirmation_ttl_seconds,
        "requires_high_value_reconfirm": requires_hv,
        "budget_warning": (
            f"Order total ₹{cart['total_inr']} exceeds your default budget of ₹{user.default_budget}."
            if cart["total_inr"] > user.default_budget
            else None
        ),
        "high_value_notice": (
            f"Order total ₹{cart['total_inr']} exceeds ₹{settings.high_value_threshold_inr}. "
            "Explicit second confirmation (high_value_confirmed=true) is required before placing."
            if requires_hv
            else None
        ),
        "cart": cart,
        "guardrails_verified": {
            "diet": user.diet,
            "allergens_clear": list(user.allergens or []),
            "restaurant_open": True,
            "delivery_address_verified": user.address,
        },
    }


async def _run_order_simulator(order_id: str, user_id: str, step_seconds: int) -> None:
    """Background simulator advancing PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED."""
    try:
        for next_status, note in ORDER_LIFECYCLE[1:]:
            await asyncio.sleep(max(1, step_seconds))
            db = SessionLocal()
            try:
                order = db.query(Order).filter(Order.id == order_id).first()
                if not order or order.status == "CANCELLED":
                    return
                order.status = next_status
                order.updated_at = datetime.now(timezone.utc)
                ev = OrderEvent(order_id=order.id, status=next_status, note=note)
                db.add(ev)
                db.commit()
                order_event_broker.publish(
                    user_id,
                    {
                        "type": "order_status",
                        "order_id": order.id,
                        "restaurant_name": order.restaurant_name,
                        "status": next_status,
                        "note": note,
                        "timestamp": ev.timestamp.isoformat(),
                    },
                )
            finally:
                db.close()
    except asyncio.CancelledError:
        return
    finally:
        _active_simulator_tasks.pop(order_id, None)


def _schedule_simulator(order_id: str, user_id: str) -> None:
    settings = get_settings()
    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(
            _run_order_simulator(order_id, user_id, settings.order_simulator_step_seconds)
        )
        _active_simulator_tasks[order_id] = task
    except RuntimeError:
        # No active event loop (e.g., synchronous unit test)
        pass


def place_order(
    db: Session,
    user: User,
    confirmation_id: str,
    high_value_confirmed: bool = False,
) -> dict[str, Any]:
    """Place an order ONLY with a valid, unexpired, user-bound, cart-matching confirmation_id."""
    if not confirmation_id or not confirmation_id.strip():
        raise GuardrailViolationError(
            code="MISSING_CONFIRMATION_ID",
            message="place_order requires a valid confirmation_id obtained from preview_order.",
        )

    conf = (
        db.query(OrderConfirmation)
        .filter(OrderConfirmation.id == confirmation_id.strip())
        .first()
    )
    if not conf or conf.user_id != user.id:
        raise GuardrailViolationError(
            code="INVALID_CONFIRMATION_ID",
            message="Invalid confirmation_id. Call preview_order first to generate a valid confirmation token.",
        )

    if conf.used:
        raise GuardrailViolationError(
            code="CONFIRMATION_ALREADY_USED",
            message="This confirmation_id has already been used. Call preview_order again for a new order.",
        )

    now = datetime.now(timezone.utc)
    if now > _ensure_utc(conf.expires_at):
        raise GuardrailViolationError(
            code="CONFIRMATION_EXPIRED",
            message="This confirmation_id has expired. Please call preview_order again to refresh your order summary.",
        )

    rows = (
        db.query(CartItem, Dish, Restaurant)
        .join(Dish, CartItem.dish_id == Dish.id)
        .join(Restaurant, CartItem.restaurant_id == Restaurant.id)
        .filter(CartItem.user_id == user.id)
        .all()
    )
    if not rows:
        raise GuardrailViolationError(
            code="EMPTY_CART",
            message="Cannot place order: your cart is empty.",
        )

    current_hash = compute_cart_hash([(ci.dish_id, ci.quantity) for ci, _, _ in rows])
    if current_hash != conf.cart_hash:
        raise GuardrailViolationError(
            code="CART_MODIFIED",
            message="Your cart changed after preview_order was called. Please call preview_order again.",
        )

    # Re-enforce all safety guardrails at commit time
    for _, dish, rest in rows:
        validate_dish_for_user(user, dish, rest)

    if conf.requires_high_value_reconfirm and not high_value_confirmed:
        raise GuardrailViolationError(
            code="HIGH_VALUE_RECONFIRM_REQUIRED",
            message=(
                f"Order total is ₹{conf.total_inr} (above ₹{get_settings().high_value_threshold_inr}). "
                "Please ask the user to confirm again and pass high_value_confirmed=true."
            ),
            details={"total_inr": conf.total_inr, "threshold_inr": get_settings().high_value_threshold_inr},
        )

    cart = view_cart(db, user)
    rest = rows[0][2]
    order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"

    order = Order(
        id=order_id,
        user_id=user.id,
        restaurant_id=rest.id,
        restaurant_name=rest.name,
        delivery_address=user.address,
        city=user.city,
        subtotal_inr=cart["subtotal_inr"],
        delivery_fee_inr=cart["delivery_fee_inr"],
        total_inr=cart["total_inr"],
        eta_minutes=cart["estimated_eta_minutes"],
        status="PLACED",
        confirmation_id=conf.id,
    )
    db.add(order)
    db.flush()

    for ci, dish, _ in rows:
        db.add(
            OrderItem(
                order_id=order.id,
                dish_id=dish.id,
                dish_name=dish.name,
                quantity=ci.quantity,
                unit_price_inr=dish.price,
            )
        )

    initial_event = OrderEvent(
        order_id=order.id,
        status="PLACED",
        note=ORDER_LIFECYCLE[0][1],
    )
    db.add(initial_event)

    conf.used = True
    db.query(CartItem).filter(CartItem.user_id == user.id).delete()
    db.commit()
    db.refresh(order)

    order_event_broker.publish(
        user.id,
        {
            "type": "order_status",
            "order_id": order.id,
            "restaurant_name": order.restaurant_name,
            "status": "PLACED",
            "note": initial_event.note,
            "timestamp": initial_event.timestamp.isoformat(),
        },
    )
    _schedule_simulator(order.id, user.id)

    return serialize_order(db, order)


def serialize_order(db: Session, order: Order) -> dict[str, Any]:
    items = db.query(OrderItem).filter(OrderItem.order_id == order.id).all()
    events = (
        db.query(OrderEvent)
        .filter(OrderEvent.order_id == order.id)
        .order_by(OrderEvent.id.asc())
        .all()
    )
    return {
        "order_id": order.id,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": order.restaurant_name,
        "status": order.status,
        "delivery_address": order.delivery_address,
        "city": order.city,
        "subtotal_inr": order.subtotal_inr,
        "delivery_fee_inr": order.delivery_fee_inr,
        "total_inr": order.total_inr,
        "eta_minutes": order.eta_minutes,
        "created_at": order.created_at.isoformat(),
        "items": [
            {
                "dish_id": i.dish_id,
                "name": i.dish_name,
                "quantity": i.quantity,
                "unit_price_inr": i.unit_price_inr,
                "line_total_inr": i.quantity * i.unit_price_inr,
            }
            for i in items
        ],
        "timeline": [
            {"status": e.status, "note": e.note, "timestamp": e.timestamp.isoformat()}
            for e in events
        ],
    }


def track_order(db: Session, user: User, order_id: Optional[str] = None) -> dict[str, Any]:
    """Track a specific order (or the user's most recent order if order_id is omitted)."""
    query = db.query(Order).filter(Order.user_id == user.id)
    if order_id:
        order = query.filter(Order.id == order_id).first()
    else:
        order = query.order_by(Order.created_at.desc()).first()
    if not order:
        raise ValueError("No matching order found for your account.")
    return serialize_order(db, order)


def list_orders(db: Session, user: User, limit: int = 10) -> list[dict[str, Any]]:
    orders = (
        db.query(Order)
        .filter(Order.user_id == user.id)
        .order_by(Order.created_at.desc())
        .limit(limit)
        .all()
    )
    return [serialize_order(db, o) for o in orders]


def cancel_order(db: Session, user: User, order_id: str) -> dict[str, Any]:
    """Cancel an order belonging to the user if it hasn't left for delivery yet."""
    order = (
        db.query(Order)
        .filter(Order.id == order_id, Order.user_id == user.id)
        .first()
    )
    if not order:
        raise ValueError(f"Order '{order_id}' not found for your account.")
    if order.status in ("OUT_FOR_DELIVERY", "DELIVERED"):
        raise GuardrailViolationError(
            code="CANNOT_CANCEL_IN_TRANSIT",
            message=f"Order '{order.id}' is already {order.status} and can no longer be cancelled.",
        )
    if order.status == "CANCELLED":
        return serialize_order(db, order)

    order.status = "CANCELLED"
    order.updated_at = datetime.now(timezone.utc)
    ev = OrderEvent(order_id=order.id, status="CANCELLED", note="Order cancelled by user")
    db.add(ev)
    db.commit()

    task = _active_simulator_tasks.pop(order.id, None)
    if task:
        task.cancel()

    order_event_broker.publish(
        user.id,
        {
            "type": "order_status",
            "order_id": order.id,
            "restaurant_name": order.restaurant_name,
            "status": "CANCELLED",
            "note": ev.note,
            "timestamp": ev.timestamp.isoformat(),
        },
    )
    return serialize_order(db, order)


def get_user_preferences(db: Session, user: User) -> dict[str, Any]:
    """G2: Derive preference memory from past orders ('your usual from ...?')."""
    orders = (
        db.query(Order)
        .filter(Order.user_id == user.id, Order.status != "CANCELLED")
        .order_by(Order.created_at.desc())
        .limit(20)
        .all()
    )
    if not orders:
        return {"has_history": False, "usual_restaurant": None, "usual_dishes": [], "order_count": 0}

    rest_counts = Counter(o.restaurant_name for o in orders)
    dish_counts: Counter = Counter()
    dish_meta: dict[str, dict[str, Any]] = {}
    for o in orders:
        for item in db.query(OrderItem).filter(OrderItem.order_id == o.id).all():
            dish_counts[item.dish_id] += item.quantity
            dish_meta[item.dish_id] = {
                "dish_id": item.dish_id,
                "name": item.dish_name,
                "restaurant_id": o.restaurant_id,
                "restaurant_name": o.restaurant_name,
                "price": item.unit_price_inr,
            }

    top_rest = rest_counts.most_common(1)[0][0]
    top_dishes = [
        {**dish_meta[did], "times_ordered": cnt}
        for did, cnt in dish_counts.most_common(3)
    ]
    return {
        "has_history": True,
        "order_count": len(orders),
        "usual_restaurant": top_rest,
        "usual_dishes": top_dishes,
        "avg_order_inr": int(sum(o.total_inr for o in orders) / len(orders)),
    }


def get_contextual_suggestions(
    db: Session,
    user: User,
    weather: Optional[str] = None,
    hour_ist: Optional[int] = None,
) -> dict[str, Any]:
    """Bonus: Time-of-day and weather-aware food suggestions."""
    if hour_ist is None:
        now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        hour_ist = now_ist.hour

    w = (weather or "").lower()
    if "rain" in w or "monsoon" in w:
        slot = "Rainy Day Comfort"
        cuisine = "Street Food"
        prompt = "Hot spicy street food or chai snacks for rainy weather"
    elif "hot" in w or "summer" in w:
        slot = "Beat the Heat"
        cuisine = "Desserts"
        prompt = "Light refreshing meal or cool dessert under ₹250"
    elif 6 <= hour_ist < 11:
        slot = "Breakfast"
        cuisine = "South Indian"
        prompt = "Quick South Indian breakfast under ₹250"
    elif 11 <= hour_ist < 16:
        slot = "Lunch"
        cuisine = "North Indian"
        prompt = "Filling lunch under ₹350 that arrives in 30 mins"
    elif 16 <= hour_ist < 19:
        slot = "Evening Snacks"
        cuisine = "Street Food"
        prompt = "Crispy evening snacks under ₹200"
    elif 19 <= hour_ist < 23:
        slot = "Dinner"
        cuisine = "Biryani"
        prompt = "Popular dinner under ₹400"
    else:
        slot = "Late Night Cravings"
        cuisine = "Desserts"
        prompt = "Late night comfort bite or dessert under ₹300"

    res = search_restaurants(
        db,
        user,
        cuisine=cuisine,
        max_price=user.default_budget,
        limit=3,
    )
    picks = []
    for r in res["restaurants"]:
        if r["matching_dishes"]:
            d = r["matching_dishes"][0]
            picks.append(
                {
                    "dish_id": d["id"],
                    "dish_name": d["name"],
                    "restaurant_id": r["id"],
                    "restaurant_name": r["name"],
                    "price": d["price"],
                    "eta": d["delivery_eta_minutes"],
                }
            )
    return {
        "slot": slot,
        "weather": weather or "clear",
        "suggested_prompt": prompt,
        "picks": picks,
    }


# --- Bonus: Group Orders ---

def create_group_cart(db: Session, user: User, title: str = "Team Lunch Order") -> dict[str, Any]:
    code = secrets.token_hex(3).upper()
    gc = GroupCart(code=code, host_user_id=user.id, title=title, city=user.city, is_open=True)
    db.add(gc)
    db.commit()
    return get_group_cart(db, code)


def get_group_cart(db: Session, code: str) -> dict[str, Any]:
    gc = db.query(GroupCart).filter(GroupCart.code == code.upper()).first()
    if not gc:
        raise ValueError(f"Group cart '{code}' not found.")
    rows = (
        db.query(GroupCartItem, Dish, Restaurant)
        .join(Dish, GroupCartItem.dish_id == Dish.id)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .filter(GroupCartItem.group_code == gc.code)
        .order_by(GroupCartItem.id.asc())
        .all()
    )
    items = []
    total = 0
    for gi, dish, rest in rows:
        line = dish.price * gi.quantity
        total += line
        items.append(
            {
                "id": gi.id,
                "participant_name": gi.participant_name,
                "dish_id": dish.id,
                "dish_name": dish.name,
                "restaurant_id": rest.id,
                "restaurant_name": rest.name,
                "quantity": gi.quantity,
                "unit_price_inr": dish.price,
                "line_total_inr": line,
            }
        )
    return {
        "code": gc.code,
        "title": gc.title,
        "city": gc.city,
        "is_open": gc.is_open,
        "items": items,
        "subtotal_inr": total,
        "share_path": f"/?group={gc.code}",
    }


def add_to_group_cart(
    db: Session,
    code: str,
    participant_name: str,
    dish_id: str,
    quantity: int = 1,
) -> dict[str, Any]:
    gc = db.query(GroupCart).filter(GroupCart.code == code.upper()).first()
    if not gc or not gc.is_open:
        raise ValueError(f"Group cart '{code}' is not open.")
    dish = db.query(Dish).filter(Dish.id == dish_id).first()
    if not dish:
        raise ValueError(f"Dish '{dish_id}' not found.")
    rest = db.query(Restaurant).filter(Restaurant.id == dish.restaurant_id).first()
    if not rest or not rest.is_open:
        raise GuardrailViolationError("RESTAURANT_CLOSED", "Cannot add items from a closed restaurant.")
    db.add(
        GroupCartItem(
            group_code=gc.code,
            participant_name=participant_name.strip(),
            dish_id=dish.id,
            quantity=quantity,
        )
    )
    db.commit()
    return get_group_cart(db, gc.code)


def search_group_dishes(db: Session, city: str, query: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """Search open-restaurant dishes in a city for the Group Order picker."""
    q = (
        db.query(Dish, Restaurant)
        .join(Restaurant, Dish.restaurant_id == Restaurant.id)
        .filter(Restaurant.city.ilike(city), Restaurant.is_open.is_(True))
    )
    if query.strip():
        like = f"%{query.strip()}%"
        q = q.filter((Dish.name.ilike(like)) | (Restaurant.name.ilike(like)) | (Restaurant.cuisine.ilike(like)))
    rows = q.order_by(Dish.rating.desc()).limit(limit).all()
    return [
        {
            "dish_id": d.id,
            "dish_name": d.name,
            "restaurant_id": r.id,
            "restaurant_name": r.name,
            "price": d.price,
            "veg_type": d.veg_type,
        }
        for d, r in rows
    ]


def import_group_cart_to_user_cart(db: Session, user: User, code: str) -> dict[str, Any]:
    """Import items from a shared Group Order into the host's cart (enforcing all code guardrails)."""
    gc = db.query(GroupCart).filter(GroupCart.code == code.upper()).first()
    if not gc:
        raise ValueError(f"Group cart '{code}' not found.")
    items = db.query(GroupCartItem).filter(GroupCartItem.group_code == gc.code).all()
    if not items:
        raise ValueError("Group order has no items yet.")

    imported = []
    skipped = []
    for gi in items:
        try:
            add_to_cart(db, user, dish_id=gi.dish_id, quantity=gi.quantity)
            imported.append(gi.dish_id)
        except GuardrailViolationError as exc:
            skipped.append({"dish_id": gi.dish_id, "reason": exc.message})

    return {
        "imported_count": len(imported),
        "skipped": skipped,
        "cart": view_cart(db, user),
    }
