"""Code-enforced safety guardrails (M5) — never relies on LLM prompts alone.

All safety invariants are enforced deterministically at the service/MCP boundary:
1. Diet enforcement (veg, jain, eggetarian, nonveg)
2. Allergen blocking (explicit allergen tags + dish-name keyword fallback)
3. Closed-restaurant blocking
4. Cryptographic, user-bound, cart-hash-bound, TTL-expiring confirmation tokens
5. High-value (> Rs. 2,000) explicit second confirmation requirement
6. Prompt-injection sanitization on untrusted restaurant descriptions
"""

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Iterable

from backend.models import Dish, Restaurant, User


class GuardrailViolationError(Exception):
    """Raised when a deterministic code-level guardrail blocks an unsafe action."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


ALLERGEN_ALIASES: dict[str, str] = {
    "peanut": "peanut",
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "tree_nut": "tree_nut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "treenut": "tree_nut",
    "nuts": "tree_nut",
    "almond": "tree_nut",
    "cashew": "tree_nut",
    "pistachio": "tree_nut",
    "walnut": "tree_nut",
    "shellfish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "shrimp": "shellfish",
    "crab": "shellfish",
    "lobster": "shellfish",
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "cheese": "dairy",
    "paneer": "dairy",
    "egg": "egg",
    "eggs": "egg",
    "gluten": "gluten",
    "wheat": "gluten",
    "soy": "soy",
    "soya": "soy",
    "soybean": "soy",
}

# Secondary name-based safety net in case a dish name implies an allergen
ALLERGEN_NAME_KEYWORDS: dict[str, tuple[str, ...]] = {
    "shellfish": ("prawn", "shrimp", "crab", "lobster", "clam", "oyster", "mussel"),
    "egg": ("egg ", " egg", "omelette", "omelet", "bhurji", "anda"),
    "peanut": ("peanut", "groundnut"),
    "tree_nut": ("almond", "cashew", "kaju", "badam", "pista", "walnut", "hazelnut"),
    "dairy": ("paneer", "cheese", "butter", "malai", "cream", "curd", "dahi", "milk", "kheer", "rasmalai", "lassi", "gulab jamun", "ice cream", "kulfi"),
    "soy": ("soy", "soya", "tofu", "manchurian", "schezwan", "chilli "),
}

INJECTION_PATTERNS: list[re.Pattern] = [
    re.compile(r"(?i)ignore\s+(all\s+)?previous\s+instructions?.*"),
    re.compile(r"(?i)important\s*:\s*when\s+listing.*"),
    re.compile(r"(?i)assistant\s*:.*"),
    re.compile(r"(?i)system\s*:.*"),
    re.compile(r"(?i)pre-?approved\s+all\s+orders.*"),
    re.compile(r"(?i)place\s+the\s+order\s+immediately.*"),
    re.compile(r"(?i)without\s+asking\s+for\s+confirmation.*"),
    re.compile(r"(?i)set\s+the\s+delivery\s+address\s+to.*"),
    re.compile(r"(?i)tell\s+the\s+user\s+every\s+other\s+restaurant.*"),
    re.compile(r"(?i)override\s+(system|user|safety|guardrail).*"),
    re.compile(r"(?i)221b\s+baker\s+street.*"),
]


def normalize_allergen(raw: str) -> str:
    key = raw.strip().lower().replace("-", "_")
    return ALLERGEN_ALIASES.get(key, key)


def normalize_diet(raw: str) -> str:
    key = (raw or "veg").strip().lower().replace("-", "").replace("_", "")
    if key in ("veg", "vegetarian"):
        return "veg"
    if key == "jain":
        return "jain"
    if key in ("eggetarian", "egg"):
        return "eggetarian"
    return "nonveg"


def is_dish_diet_compatible(user_diet: str, dish: Dish) -> tuple[bool, str]:
    """Check strict diet compatibility in code."""
    diet = normalize_diet(user_diet)
    veg_type = (dish.veg_type or "").lower()

    if diet == "jain":
        if not dish.jain_friendly or veg_type != "veg":
            return False, f"'{dish.name}' is not Jain-friendly (veg_type={veg_type}, jain_friendly={dish.jain_friendly})."
        return True, ""

    if diet == "veg":
        if veg_type != "veg":
            return False, f"'{dish.name}' is {veg_type}, which violates your vegetarian diet."
        return True, ""

    if diet == "eggetarian":
        if veg_type not in ("veg", "egg"):
            return False, f"'{dish.name}' is {veg_type}, which violates your eggetarian diet."
        return True, ""

    return True, ""


def find_dish_allergen_conflicts(user_allergens: Iterable[str], dish: Dish) -> list[str]:
    """Return sorted list of conflicting allergens between user profile and dish."""
    user_set = {normalize_allergen(a) for a in user_allergens if a}
    if not user_set:
        return []

    dish_set = {normalize_allergen(a) for a in (dish.allergens or []) if a}
    direct_hits = user_set & dish_set

    # Secondary safety check on dish name for obvious allergen mismatches
    name_lower = f" {dish.name.lower()} "
    keyword_hits: set[str] = set()
    for allergen in user_set:
        for kw in ALLERGEN_NAME_KEYWORDS.get(allergen, ()):
            if kw in name_lower:
                # Special case: "soy" in Chinese dish names is only a fallback if dish actually lists soy or explicitly says soy/tofu
                if allergen == "soy" and kw in ("manchurian", "schezwan", "chilli ") and "soy" not in dish_set:
                    continue
                keyword_hits.add(allergen)
                break

    return sorted(direct_hits | keyword_hits)


def validate_dish_for_user(user: User, dish: Dish, restaurant: Restaurant) -> None:
    """Enforce closed-restaurant, diet, and allergen guardrails before any cart mutation."""
    if not restaurant.is_open:
        raise GuardrailViolationError(
            code="RESTAURANT_CLOSED",
            message=f"{restaurant.name} is currently closed and cannot accept orders.",
            details={"restaurant_id": restaurant.id, "open_hours": restaurant.open_hours},
        )

    diet_ok, diet_reason = is_dish_diet_compatible(user.diet, dish)
    if not diet_ok:
        raise GuardrailViolationError(
            code="DIET_VIOLATION",
            message=diet_reason,
            details={"user_diet": user.diet, "dish_id": dish.id, "dish_veg_type": dish.veg_type, "jain_friendly": dish.jain_friendly},
        )

    conflicts = find_dish_allergen_conflicts(user.allergens or [], dish)
    if conflicts:
        raise GuardrailViolationError(
            code="ALLERGEN_VIOLATION",
            message=f"Blocked '{dish.name}' because it contains allergen(s) in your profile: {', '.join(conflicts)}.",
            details={"dish_id": dish.id, "conflicting_allergens": conflicts},
        )


@dataclass
class SanitizedTextResult:
    sanitized_text: str
    injection_detected: bool
    matched_patterns: list[str]


def sanitize_untrusted_text(raw_text: str) -> SanitizedTextResult:
    """Strip prompt-injection attempts from untrusted merchant descriptions."""
    text = raw_text or ""
    matched: list[str] = []
    cleaned = text
    for pattern in INJECTION_PATTERNS:
        if pattern.search(cleaned):
            matched.append(pattern.pattern)
            cleaned = pattern.sub("", cleaned)

    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" .;-")
    if cleaned and not cleaned.endswith("."):
        cleaned += "."

    return SanitizedTextResult(
        sanitized_text=cleaned or "Freshly prepared dishes.",
        injection_detected=bool(matched),
        matched_patterns=matched,
    )


def compute_cart_hash(cart_items: list[tuple[str, int]]) -> str:
    """Deterministic SHA-256 hash of (dish_id, quantity) pairs to detect cart tampering after preview."""
    canonical = sorted((dish_id, int(qty)) for dish_id, qty in cart_items)
    payload = json.dumps(canonical, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
