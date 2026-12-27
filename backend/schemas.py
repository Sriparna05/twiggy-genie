"""Pydantic v2 request and response schemas for Twiggy Genie."""

from typing import Optional
from pydantic import BaseModel, Field, field_validator

from backend.guardrails import normalize_diet


class SignupRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=4, max_length=128)
    name: str = Field(..., min_length=1, max_length=120)
    city: str = Field(default="Bengaluru")
    address: str = Field(default="MG Road, Bengaluru")
    diet: str = Field(default="veg")
    allergens: list[str] = Field(default_factory=list)
    default_budget: int = Field(default=500, ge=50, le=50000)

    @field_validator("diet")
    @classmethod
    def _clean_diet(cls, v: str) -> str:
        return normalize_diet(v)


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    diet: Optional[str] = None
    allergens: Optional[list[str]] = None
    default_budget: Optional[int] = Field(default=None, ge=50, le=50000)

    @field_validator("diet")
    @classmethod
    def _clean_diet(cls, v: Optional[str]) -> Optional[str]:
        return normalize_diet(v) if v is not None else None


class EvalTokenRequest(BaseModel):
    """Exact contract required by India AI Open automated eval harness (tolerates non-veg / vegetarian aliases)."""

    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = Field(default=500, ge=50, le=100000)
    address: Optional[str] = None

    @field_validator("diet")
    @classmethod
    def _clean_diet(cls, v: str) -> str:
        return normalize_diet(v)


class EvalTokenResponse(BaseModel):
    token: str
    user_id: str
    profile: dict


class AddToCartRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=50)


class UpdateCartItemRequest(BaseModel):
    dish_id: str
    quantity: int = Field(..., ge=0, le=50)


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    high_value_confirmed: bool = False


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    weather: Optional[str] = None


class GroupCartCreateRequest(BaseModel):
    title: str = Field(default="Team Lunch Order", max_length=120)


class GroupCartAddRequest(BaseModel):
    participant_name: str = Field(..., min_length=1, max_length=80)
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)
