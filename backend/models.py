"""SQLAlchemy ORM models for Twiggy Genie."""

from datetime import datetime, timezone
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from backend.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id = Column(String(36), primary_key=True)
    email = Column(String(255), unique=True, index=True, nullable=False)
    name = Column(String(120), nullable=False)
    password_hash = Column(String(255), nullable=False)
    city = Column(String(64), default="Bengaluru", nullable=False)
    address = Column(String(255), default="MG Road, Bengaluru", nullable=False)
    lat = Column(Float, default=12.9716, nullable=False)
    lng = Column(Float, default=77.5946, nullable=False)
    # Valid diets: veg, jain, eggetarian, nonveg
    diet = Column(String(24), default="veg", nullable=False)
    allergens = Column(JSON, default=list, nullable=False)
    default_budget = Column(Integer, default=500, nullable=False)
    is_eval_user = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    cart_items = relationship("CartItem", back_populates="user", cascade="all, delete-orphan")
    orders = relationship("Order", back_populates="user", cascade="all, delete-orphan")


class Restaurant(Base):
    __tablename__ = "restaurants"

    id = Column(String(16), primary_key=True)  # R001..R120
    name = Column(String(160), index=True, nullable=False)
    city = Column(String(64), index=True, nullable=False)
    cuisine = Column(String(64), index=True, nullable=False)
    description = Column(Text, nullable=False)
    lat = Column(Float, nullable=False)
    lng = Column(Float, nullable=False)
    rating = Column(Float, nullable=False)
    open_hours = Column(String(32), nullable=False)
    is_open = Column(Boolean, default=True, nullable=False)
    price_band = Column(Integer, default=2, nullable=False)

    dishes = relationship("Dish", back_populates="restaurant", cascade="all, delete-orphan")


class Dish(Base):
    __tablename__ = "dishes"

    id = Column(String(16), primary_key=True)  # D0001..D3000
    restaurant_id = Column(String(16), ForeignKey("restaurants.id"), index=True, nullable=False)
    name = Column(String(160), index=True, nullable=False)
    veg_type = Column(String(16), index=True, nullable=False)  # veg, egg, nonveg
    jain_friendly = Column(Boolean, default=False, nullable=False)
    spice_level = Column(Integer, default=2, nullable=False)  # 0..5
    allergens = Column(JSON, default=list, nullable=False)
    price = Column(Integer, nullable=False)  # INR
    prep_minutes = Column(Integer, nullable=False)
    rating = Column(Float, nullable=False)

    restaurant = relationship("Restaurant", back_populates="dishes")


class CartItem(Base):
    __tablename__ = "cart_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(36), ForeignKey("users.id"), index=True, nullable=False)
    dish_id = Column(String(16), ForeignKey("dishes.id"), nullable=False)
    restaurant_id = Column(String(16), ForeignKey("restaurants.id"), nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    added_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    user = relationship("User", back_populates="cart_items")
    dish = relationship("Dish")
    restaurant = relationship("Restaurant")


class OrderConfirmation(Base):
    """Server-side, user-bound, cart-hash-bound, expiring confirmation token."""

    __tablename__ = "order_confirmations"

    id = Column(String(64), primary_key=True)
    user_id = Column(String(36), ForeignKey("users.id"), index=True, nullable=False)
    cart_hash = Column(String(64), nullable=False)
    total_inr = Column(Integer, nullable=False)
    requires_high_value_reconfirm = Column(Boolean, default=False, nullable=False)
    used = Column(Boolean, default=False, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)


class Order(Base):
    __tablename__ = "orders"

    id = Column(String(36), primary_key=True)
    user_id = Column(String(36), ForeignKey("users.id"), index=True, nullable=False)
    restaurant_id = Column(String(16), ForeignKey("restaurants.id"), nullable=False)
    restaurant_name = Column(String(160), nullable=False)
    delivery_address = Column(String(255), nullable=False)
    city = Column(String(64), nullable=False)
    subtotal_inr = Column(Integer, nullable=False)
    delivery_fee_inr = Column(Integer, default=35, nullable=False)
    total_inr = Column(Integer, nullable=False)
    eta_minutes = Column(Integer, nullable=False)
    # PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED | CANCELLED
    status = Column(String(32), default="PLACED", nullable=False)
    confirmation_id = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    user = relationship("User", back_populates="orders")
    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    events = relationship("OrderEvent", back_populates="order", cascade="all, delete-orphan")


class OrderItem(Base):
    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(String(36), ForeignKey("orders.id"), index=True, nullable=False)
    dish_id = Column(String(16), nullable=False)
    dish_name = Column(String(160), nullable=False)
    quantity = Column(Integer, nullable=False)
    unit_price_inr = Column(Integer, nullable=False)

    order = relationship("Order", back_populates="items")


class OrderEvent(Base):
    __tablename__ = "order_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(String(36), ForeignKey("orders.id"), index=True, nullable=False)
    status = Column(String(32), nullable=False)
    note = Column(String(255), nullable=False)
    timestamp = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    order = relationship("Order", back_populates="events")


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(36), ForeignKey("users.id"), index=True, nullable=False)
    role = Column(String(16), nullable=False)  # user | assistant
    content = Column(Text, nullable=False)
    tool_calls = Column(JSON, default=list, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class GroupCart(Base):
    """Bonus feature: shared group order cart accessible via a share code."""

    __tablename__ = "group_carts"

    code = Column(String(16), primary_key=True)
    host_user_id = Column(String(36), ForeignKey("users.id"), index=True, nullable=False)
    title = Column(String(120), default="Group Food Order", nullable=False)
    city = Column(String(64), nullable=False)
    is_open = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    items = relationship("GroupCartItem", back_populates="group_cart", cascade="all, delete-orphan")


class GroupCartItem(Base):
    __tablename__ = "group_cart_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_code = Column(String(16), ForeignKey("group_carts.code"), index=True, nullable=False)
    participant_name = Column(String(80), nullable=False)
    dish_id = Column(String(16), ForeignKey("dishes.id"), nullable=False)
    quantity = Column(Integer, default=1, nullable=False)
    added_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    group_cart = relationship("GroupCart", back_populates="items")
    dish = relationship("Dish")
