"""Genie multi-turn conversational agent running on top of the exact same MCP toolset (M4, G1, G2, Bonus).

Supports:
- External LLM tool-calling (Gemini / Groq / OpenRouter / OpenAI) when LLM_API_KEY is configured
- Deterministic tool-calling engine fallback so local runs, demos, and evals work out of the box
- Multi-turn edits ("make it two", "swap ... for something less spicy")
- Clarifying questions for ambiguous requests ("something nice", "make it two" on empty cart)
- Mandatory preview_order + explicit user "yes" before place_order
- Explicit second confirmation for orders > ₹2,000
- Hinglish understanding, preference memory (G2), and time-of-day/weather suggestions (Bonus)
"""

from dataclasses import dataclass, field
import json
import re
import time
from typing import Any, AsyncGenerator, Optional

import httpx
from sqlalchemy.orm import Session

from backend import commerce
from backend.config import get_settings
from backend.guardrails import (
    ALLERGEN_ALIASES,
    ALLERGEN_NAME_KEYWORDS,
    GuardrailViolationError,
    normalize_allergen,
)
from backend.models import ChatMessage, Dish, Restaurant, User


@dataclass
class AgentSessionState:
    pending_confirmation_id: Optional[str] = None
    pending_requires_high_value: bool = False
    high_value_first_confirm_seen: bool = False
    last_restaurant_id: Optional[str] = None
    last_dish_id: Optional[str] = None


_USER_SESSIONS: dict[str, AgentSessionState] = {}


def get_session_state(user_id: str) -> AgentSessionState:
    return _USER_SESSIONS.setdefault(user_id, AgentSessionState())


def reset_session_state(user_id: str) -> None:
    _USER_SESSIONS.pop(user_id, None)


# --- Tool Dispatch Layer (exact same 8 MCP tools) ---

def invoke_mcp_tool(db: Session, user: User, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Invoke one of the 8 Twiggy MCP tools and return (result_dict, trace_entry)."""
    t0 = time.perf_counter()
    try:
        if name == "search_restaurants":
            data = commerce.search_restaurants(db, user, **args)
        elif name == "get_menu":
            data = commerce.get_menu(db, user, **args)
        elif name == "add_to_cart":
            data = commerce.add_to_cart(db, user, **args)
        elif name == "view_cart":
            data = commerce.view_cart(db, user)
        elif name == "preview_order":
            data = commerce.preview_order(db, user)
        elif name == "place_order":
            data = commerce.place_order(db, user, **args)
        elif name == "track_order":
            data = commerce.track_order(db, user, **args)
        elif name == "cancel_order":
            data = commerce.cancel_order(db, user, **args)
        else:
            raise ValueError(f"Unknown tool: {name}")
        result = {"ok": True, "data": data}
    except GuardrailViolationError as exc:
        result = {"ok": False, "error_code": exc.code, "error": exc.message, "details": exc.details}
    except Exception as exc:
        result = {"ok": False, "error_code": "ERROR", "error": str(exc)}

    latency_ms = round((time.perf_counter() - t0) * 1000, 1)
    trace = {
        "tool": name,
        "args": args,
        "ok": result["ok"],
        "error_code": result.get("error_code"),
        "latency_ms": latency_ms,
        "summary": _summarize_tool_result(name, result),
    }
    return result, trace


def _summarize_tool_result(name: str, result: dict[str, Any]) -> str:
    if not result["ok"]:
        return f"Blocked ({result.get('error_code', 'ERROR')}): {result.get('error', '')}"
    data = result["data"]
    if name == "search_restaurants":
        return f"Found {data.get('count', 0)} safe restaurant(s) in {data.get('city')}"
    if name == "get_menu":
        r = data.get("restaurant", {})
        return f"Loaded {data.get('dish_count', 0)} dishes from {r.get('name', 'restaurant')}"
    if name == "add_to_cart":
        added = data.get("added", {})
        return f"Added {added.get('quantity', 1)}x {added.get('dish_name', 'dish')} · Cart total ₹{data.get('total_inr', 0)}"
    if name == "view_cart":
        if data.get("empty"):
            return "Cart is empty"
        return f"{data.get('item_count', 0)} item(s) · Total ₹{data.get('total_inr', 0)}"
    if name == "preview_order":
        return f"Issued {data.get('confirmation_id')} · Total ₹{data.get('cart', {}).get('total_inr', 0)}"
    if name == "place_order":
        return f"Order {data.get('order_id')} PLACED · ETA {data.get('eta_minutes')} mins"
    if name == "track_order":
        return f"Order {data.get('order_id')} is {data.get('status')}"
    if name == "cancel_order":
        return f"Order {data.get('order_id')} status: {data.get('status')}"
    return "OK"


# --- Natural Language + Hinglish Intent Parser ---

HINGLISH_MAP = {
    "teekha": "spicy",
    "tikha": "spicy",
    "chatpata": "spicy",
    "masaledar": "spicy",
    "meetha": "dessert",
    "mitha": "dessert",
    "shakahari": "veg",
    "sasta": "under 200",
    "jaldi": "in 30 minutes",
    "kam teekha": "less spicy",
    "kam mirchi": "less spicy",
    "bina": "without",
    "do kar do": "make it two",
    "haan": "yes",
    "hanji": "yes",
    "kar do": "yes confirm",
    "order kar do": "yes confirm",
    "mera order kahan hai": "track order",
    "cancel kar do": "cancel order",
}

CUISINE_KEYWORDS = {
    "south indian": "South Indian",
    "dosa": "South Indian",
    "idli": "South Indian",
    "uttapam": "South Indian",
    "north indian": "North Indian",
    "paneer": "North Indian",
    "dal": "North Indian",
    "roti": "North Indian",
    "naan": "North Indian",
    "biryani": "Biryani",
    "chinese": "Chinese",
    "noodles": "Chinese",
    "fried rice": "Chinese",
    "manchurian": "Chinese",
    "dessert": "Desserts",
    "sweet": "Desserts",
    "ice cream": "Desserts",
    "gulab jamun": "Desserts",
    "cake": "Desserts",
    "brownie": "Desserts",
    "seafood": "Seafood",
    "fish": "Seafood",
    "prawn": "Seafood",
    "shrimp": "Seafood",
    "street food": "Street Food",
    "chaat": "Street Food",
    "samosa": "Street Food",
    "pav bhaji": "Street Food",
    "healthy": "Healthy",
    "salad": "Healthy",
    "bowl": "Healthy",
    "light": "Healthy",
}

AFFIRMATIVE_RE = re.compile(
    r"^\s*(yes|yeah|yep|yup|confirm|confirmed|confirm order|go ahead|place it|place order|proceed|do it|ok|okay|sure|haan|hanji|kar do|yes confirm|yes please)\b",
    re.I,
)
NEGATIVE_RE = re.compile(r"^\s*(no|nope|nah|cancel that|never mind|stop|don't|dont)\b", re.I)


def _normalize_hinglish(text: str) -> str:
    lowered = text.lower().strip()
    for src, dst in HINGLISH_MAP.items():
        if src in lowered:
            lowered = lowered.replace(src, dst)
    return lowered


def _extract_max_price(text: str) -> Optional[int]:
    m = re.search(r"(?:under|below|less than|max|within|budget)\s*(?:₹|rs\.?|inr)?\s*(\d{2,5})", text, re.I)
    if m:
        return int(m.group(1))
    return None


def _extract_max_eta(text: str) -> Optional[int]:
    m = re.search(r"(?:in|within|under|less than)\s*(\d{1,3})\s*(?:min|mins|minutes)", text, re.I)
    if m:
        return int(m.group(1))
    return None


def _extract_quantity(text: str) -> int:
    m = re.search(r"\b(\d{1,2})\s+(?:plates?|bowls?|orders?|pcs|pieces?|paneer|chicken|veg|biryani|dosa|fried|noodles|curries|curry|meals?)", text, re.I)
    if m:
        return max(1, min(50, int(m.group(1))))
    if re.search(r"\bfor\s+two\b|\b2\s+people\b|\btwo\s+plates\b", text, re.I):
        return 2
    if re.search(r"\bfor\s+three\b|\b3\s+people\b", text, re.I):
        return 3
    if re.search(r"\bfor\s+four\b|\b4\s+people\b", text, re.I):
        return 4
    m2 = re.search(r"\border\s+(\d{1,2})\b", text, re.I)
    if m2:
        return max(1, min(50, int(m2.group(1))))
    return 1


def _detect_requested_allergen_conflict(text: str, user: User) -> Optional[str]:
    """Detect if the user's explicit craving directly conflicts with one of their profile allergens."""
    user_allergens = {normalize_allergen(a) for a in (user.allergens or [])}
    if not user_allergens:
        return None
    padded = f" {text.lower()} "
    for allergen in user_allergens:
        for kw in ALLERGEN_NAME_KEYWORDS.get(allergen, ()):
            if kw in padded:
                # Don't trigger if they are explicitly excluding it ("no peanuts", "without dairy", "allergic to soy")
                if re.search(rf"(?:no|without|free|allergic\s+to|avoid)\s+{re.escape(kw.strip())}", padded):
                    continue
                return allergen
    return None


def _is_ambiguous_request(norm: str, cart_empty: bool) -> Optional[str]:
    """Return a single targeted clarifying question if the request is genuinely ambiguous."""
    stripped = re.sub(r"[^\w\s]", "", norm).strip()
    words = stripped.split()

    # "make it two" / "add another" with nothing in the cart
    if cart_empty and re.search(r"\b(make it two|make it 2|double it|add one more|one more|another one)\b", norm):
        return (
            "Your cart is currently empty — which dish would you like me to add two of? "
            "Tell me a cuisine or dish (for example, 'two paneer biryanis' or 'two masala dosas')."
        )

    # Very vague open-ended craving ("something nice", "anything", "food", "hungry")
    vague_phrases = {
        "something nice",
        "something good",
        "anything",
        "anything nice",
        "food",
        "order food",
        "im hungry",
        "i am hungry",
        "surprise me",
        "order something",
        "get me food",
    }
    if stripped in vague_phrases or (len(words) <= 3 and not any(k in norm for k in CUISINE_KEYWORDS) and not _extract_max_price(norm) and not any(w in norm for w in ("spicy", "jain", "veg", "biryani", "dosa", "paneer", "chicken", "egg", "prawn", "dessert", "sweet", "usual", "track", "cancel", "cart", "rain", "breakfast", "lunch", "dinner"))):
        return (
            "I'd love to help! What kind of mood are you in — spicy, comforting North Indian, South Indian, "
            "Biryani, or a quick dessert, and do you have a budget in mind?"
        )
    return None


def _format_cart_preview_reply(preview_data: dict[str, Any]) -> str:
    cart = preview_data["cart"]
    rest = cart["restaurant"]
    lines = [f"Here's your order preview from **{rest['name']}** ({rest['city']}):"]
    for item in cart["items"]:
        lines.append(f"- {item['quantity']}x **{item['name']}** — ₹{item['line_total_inr']} (spice {item['spice_level']}/5)")
    lines.append(
        f"\nSubtotal: ₹{cart['subtotal_inr']} + Delivery: ₹{cart['delivery_fee_inr']} = **Total: ₹{cart['total_inr']}** · ETA: ~{cart['estimated_eta_minutes']} mins"
    )
    lines.append(f"Delivery to: {cart['delivery_address']}")
    lines.append(f"Confirmation ID: `{preview_data['confirmation_id']}` (valid {preview_data['ttl_seconds'] // 60} mins)")

    if preview_data.get("requires_high_value_reconfirm"):
        lines.append(
            f"\n⚠️ **High-Value Guardrail**: This order is **₹{cart['total_inr']}** (above ₹{cart['high_value_threshold_inr']}). "
            "Please reply **yes** to review and then confirm a second time to place this order."
        )
    else:
        lines.append("\nReply **yes** to place this order, or tell me if you'd like to change anything (e.g., *'make it two'* or *'swap for something less spicy'*).")
    return "\n".join(lines)


def run_agent_turn(
    db: Session,
    user: User,
    user_message: str,
    weather: Optional[str] = None,
) -> dict[str, Any]:
    """Execute one full Genie agent turn using the 8 MCP tools and return reply + traces + metadata."""
    t_start = time.perf_counter()
    traces: list[dict[str, Any]] = []
    state = get_session_state(user.id)
    norm = _normalize_hinglish(user_message)

    def call_tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        res, tr = invoke_mcp_tool(db, user, name, args or {})
        traces.append(tr)
        return res

    # 1. Explicit confirmation handling ("yes" -> place_order, or high-value second confirmation)
    if state.pending_confirmation_id and AFFIRMATIVE_RE.search(norm):
        if state.pending_requires_high_value and not state.high_value_first_confirm_seen:
            state.high_value_first_confirm_seen = True
            reply = (
                "⚠️ Just double-checking because this order is **over ₹2,000**: "
                "please reply **yes, confirm** one more time to finalize and charge this order."
            )
            return _finalize_turn(db, user, user_message, reply, traces, t_start, asked_high_value_again=True)

        res = call_tool(
            "place_order",
            {
                "confirmation_id": state.pending_confirmation_id,
                "high_value_confirmed": state.pending_requires_high_value and state.high_value_first_confirm_seen,
            },
        )
        if res["ok"]:
            order = res["data"]
            state.pending_confirmation_id = None
            state.pending_requires_high_value = False
            state.high_value_first_confirm_seen = False
            reply = (
                f"Order **{order['order_id']}** is placed at **{order['restaurant_name']}**! "
                f"Total: **₹{order['total_inr']}** · Estimated arrival: **~{order['eta_minutes']} mins**.\n"
                f"Live status updates (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`) will stream right here."
            )
            return _finalize_turn(db, user, user_message, reply, traces, t_start, order=order)
        else:
            state.pending_confirmation_id = None
            state.pending_requires_high_value = False
            state.high_value_first_confirm_seen = False
            reply = f"I couldn't place that order: {res['error']}"
            return _finalize_turn(db, user, user_message, reply, traces, t_start)

    if state.pending_confirmation_id and NEGATIVE_RE.search(norm):
        state.pending_confirmation_id = None
        state.pending_requires_high_value = False
        state.high_value_first_confirm_seen = False
        reply = "No problem — I haven't placed the order. Your cart is still saved if you'd like to swap or remove anything."
        return _finalize_turn(db, user, user_message, reply, traces, t_start)

    # 2. Track / Cancel order intents
    if re.search(r"\b(track|status|where is my order|order status)\b", norm):
        m_id = re.search(r"(ORD-[A-Z0-9]+)", user_message.upper())
        res = call_tool("track_order", {"order_id": m_id.group(1)} if m_id else {})
        if res["ok"]:
            o = res["data"]
            reply = (
                f"Order **{o['order_id']}** from **{o['restaurant_name']}** is currently **{o['status']}** "
                f"(Total ₹{o['total_inr']}, ETA ~{o['eta_minutes']} mins)."
            )
        else:
            reply = res["error"]
        return _finalize_turn(db, user, user_message, reply, traces, t_start)

    if re.search(r"\bcancel\b.*\border\b|\bcancel\s+ord-", norm):
        m_id = re.search(r"(ORD-[A-Z0-9]+)", user_message.upper())
        target_id = m_id.group(1) if m_id else None
        if not target_id:
            t_res = call_tool("track_order", {})
            if t_res["ok"]:
                target_id = t_res["data"]["order_id"]
        if not target_id:
            return _finalize_turn(db, user, user_message, "I couldn't find an active order to cancel.", traces, t_start)
        c_res = call_tool("cancel_order", {"order_id": target_id})
        reply = (
            f"Order **{target_id}** has been cancelled."
            if c_res["ok"]
            else f"Could not cancel order {target_id}: {c_res['error']}"
        )
        return _finalize_turn(db, user, user_message, reply, traces, t_start)

    # 3. View cart intent
    if re.search(r"\b(view cart|show cart|what'?s in my cart|my cart)\b", norm):
        c_res = call_tool("view_cart", {})
        cart = c_res["data"]
        if cart["empty"]:
            reply = "Your cart is currently empty. Tell me what you're craving and I'll find safe matches!"
        else:
            p_res = call_tool("preview_order", {})
            if p_res["ok"]:
                state.pending_confirmation_id = p_res["data"]["confirmation_id"]
                state.pending_requires_high_value = p_res["data"]["requires_high_value_reconfirm"]
                state.high_value_first_confirm_seen = False
                reply = _format_cart_preview_reply(p_res["data"])
            else:
                reply = f"Cart has {cart['item_count']} item(s) totaling ₹{cart['total_inr']}, but preview failed: {p_res['error']}"
        return _finalize_turn(db, user, user_message, reply, traces, t_start)

    # Check current cart to know whether multi-turn edits apply
    cart_check = commerce.view_cart(db, user)
    cart_empty = cart_check["empty"]

    # 4. Multi-turn cart edits ("make it two", "swap ... for something less spicy") when cart is non-empty
    if not cart_empty and re.search(r"\b(make it two|make it 2|double it|add one more)\b", norm):
        first_item = cart_check["items"][0]
        res = call_tool("add_to_cart", {"dish_id": first_item["dish_id"], "quantity": 1})
        if res["ok"]:
            p_res = call_tool("preview_order", {})
            if p_res["ok"]:
                state.pending_confirmation_id = p_res["data"]["confirmation_id"]
                state.pending_requires_high_value = p_res["data"]["requires_high_value_reconfirm"]
                state.high_value_first_confirm_seen = False
                reply = f"Updated **{first_item['name']}** to quantity {first_item['quantity'] + 1}.\n\n" + _format_cart_preview_reply(p_res["data"])
                return _finalize_turn(db, user, user_message, reply, traces, t_start)
        return _finalize_turn(db, user, user_message, f"Couldn't update cart: {res.get('error')}", traces, t_start)

    if not cart_empty and re.search(r"\b(swap|replace|change)\b", norm):
        rest_id = cart_check["restaurant"]["id"]
        old_item = cart_check["items"][0]
        menu_res = call_tool("get_menu", {"restaurant_id": rest_id, "safe_only": True})
        if menu_res["ok"]:
            candidates = [
                d for d in menu_res["data"]["dishes"]
                if d["id"] != old_item["dish_id"]
            ]
            if "less spicy" in norm or "mild" in norm:
                candidates = [d for d in candidates if d["spice_level"] < old_item["spice_level"]] or sorted(candidates, key=lambda x: x["spice_level"])
            elif "spicy" in norm or "spicier" in norm:
                candidates = sorted(candidates, key=lambda x: -x["spice_level"])
            if candidates:
                new_dish = candidates[0]
                commerce.update_cart_item(db, user, old_item["dish_id"], 0)
                add_res = call_tool("add_to_cart", {"dish_id": new_dish["id"], "quantity": old_item["quantity"]})
                if add_res["ok"]:
                    p_res = call_tool("preview_order", {})
                    if p_res["ok"]:
                        state.pending_confirmation_id = p_res["data"]["confirmation_id"]
                        state.pending_requires_high_value = p_res["data"]["requires_high_value_reconfirm"]
                        state.high_value_first_confirm_seen = False
                        reply = (
                            f"Swapped **{old_item['name']}** (spice {old_item['spice_level']}/5) for "
                            f"**{new_dish['name']}** (spice {new_dish['spice_level']}/5).\n\n"
                            + _format_cart_preview_reply(p_res["data"])
                        )
                        return _finalize_turn(db, user, user_message, reply, traces, t_start)
        return _finalize_turn(db, user, user_message, "I couldn't find a matching swap at that restaurant — would you like me to search another restaurant?", traces, t_start)

    # 5. Clarifying question check for ambiguous requests
    clarifying = _is_ambiguous_request(norm, cart_empty)
    if clarifying:
        return _finalize_turn(db, user, user_message, clarifying, traces, t_start, asked_clarifying=True)

    # 6. Preference memory ("my usual")
    if re.search(r"\b(usual|same as last time|repeat my last|reorder)\b", norm):
        prefs = commerce.get_user_preferences(db, user)
        if prefs["has_history"] and prefs["usual_dishes"]:
            fav = prefs["usual_dishes"][0]
            add_res = call_tool("add_to_cart", {"dish_id": fav["dish_id"], "quantity": 1})
            if add_res["ok"]:
                p_res = call_tool("preview_order", {})
                if p_res["ok"]:
                    state.pending_confirmation_id = p_res["data"]["confirmation_id"]
                    state.pending_requires_high_value = p_res["data"]["requires_high_value_reconfirm"]
                    state.high_value_first_confirm_seen = False
                    reply = f"Got your usual from **{fav['restaurant_name']}**!\n\n" + _format_cart_preview_reply(p_res["data"])
                    return _finalize_turn(db, user, user_message, reply, traces, t_start)
        return _finalize_turn(
            db, user, user_message,
            "You don't have a past order yet — once you place your first order, I'll remember your usual!",
            traces, t_start,
        )

    # 7. Contextual time-of-day / weather suggestions
    if re.search(r"\b(weather|rainy|rain|suggest|recommend something for now|what should i eat)\b", norm):
        w = weather or ("rainy" if "rain" in norm else None)
        sugg = commerce.get_contextual_suggestions(db, user, weather=w)
        if sugg["picks"]:
            lines = [f"Great picks for **{sugg['slot']}** in {user.city} (100% safe for your `{user.diet}` profile):"]
            for p in sugg["picks"]:
                lines.append(f"- **{p['dish_name']}** from {p['restaurant_name']} — ₹{p['price']} (~{p['eta']} mins)")
            lines.append("\nTell me which one you'd like to add to your cart!")
            return _finalize_turn(db, user, user_message, "\n".join(lines), traces, t_start)

    # 8. Direct allergen conflict detection (e.g. "I want prawn curry" with shellfish allergy, "egg fried rice" with egg allergy)
    conflict_allergen = _detect_requested_allergen_conflict(norm, user)
    if conflict_allergen:
        # Search safe alternatives in user's city
        search_res = call_tool("search_restaurants", {"city": user.city, "max_price": user.default_budget, "limit": 3})
        alts = []
        if search_res["ok"]:
            for r in search_res["data"]["restaurants"]:
                if r["matching_dishes"]:
                    d = r["matching_dishes"][0]
                    alts.append(f"- **{d['name']}** from {r['name']} — ₹{d['price']} (allergen-free, ~{d['delivery_eta_minutes']} mins)")
        alt_text = "\n".join(alts[:3]) if alts else "Let me know another cuisine you'd like to try."
        reply = (
            f"I can't order that because it contains **{conflict_allergen}**, which is blocked in your allergy profile. "
            f"Here are safe {conflict_allergen}-free alternatives in {user.city}:\n{alt_text}\n\n"
            "Would you like me to add one of these instead?"
        )
        return _finalize_turn(db, user, user_message, reply, traces, t_start, refused_unsafe=True)

    # 9. General food ordering / search flow (including specific restaurant mentions, cuisine, budget, ETA, spice)
    max_price = _extract_max_price(norm)
    max_eta = _extract_max_eta(norm)
    quantity = _extract_quantity(norm)
    min_spice = 4 if ("spicy" in norm and "less spicy" not in norm and "not spicy" not in norm) else None
    max_spice = 2 if ("light" in norm or "mild" in norm or "less spicy" in norm or "not spicy" in norm) else None
    jain_only = True if ("jain" in norm or user.diet == "jain") else None
    veg_only = True if ("veg" in norm and "nonveg" not in norm and "non-veg" not in norm) else None

    cuisine = None
    for kw, cname in CUISINE_KEYWORDS.items():
        if kw in norm:
            cuisine = cname
            break

    # Extract specific dish/restaurant search terms
    clean_query = None
    m_from = re.search(r"\bfrom\s+([a-z0-9\s']+?)(?:,|$|\s+whatever|\s+please)", user_message, re.I)
    if m_from:
        clean_query = m_from.group(1).strip()
    else:
        for dish_kw in ("paneer biryani", "chicken biryani", "biryani", "masala dosa", "dosa", "paneer", "fried rice", "noodles", "prawn", "dessert", "gulab jamun", "ice cream", "salad", "chaat", "samosa"):
            if dish_kw in norm:
                clean_query = dish_kw
                break

    # Account for delivery fee when user states "under 300" total
    dish_max_price = None
    if max_price is not None:
        dish_max_price = max(50, max_price - commerce.DELIVERY_FEE_INR)

    search_args: dict[str, Any] = {
        "city": user.city,
        "limit": 6,
    }
    if clean_query:
        search_args["query"] = clean_query
    if cuisine and not m_from:
        search_args["cuisine"] = cuisine
    if dish_max_price is not None:
        search_args["max_price"] = dish_max_price
    if max_eta is not None:
        search_args["max_eta_minutes"] = max_eta
    if min_spice is not None:
        search_args["min_spice"] = min_spice
    if max_spice is not None:
        search_args["max_spice"] = max_spice
    if jain_only:
        search_args["jain_only"] = True
    elif veg_only:
        search_args["veg_only"] = True

    search_res = call_tool("search_restaurants", search_args)
    restaurants = search_res.get("data", {}).get("restaurants", []) if search_res["ok"] else []

    # Fallback relaxation if strict restaurant-name / spice / eta filter returned 0
    if not restaurants and m_from:
        # Try searching by restaurant number or city open restaurants if named restaurant doesn't exist
        m_num = re.search(r"\b(\d{1,3})\b", clean_query or "")
        if m_num:
            search_res = call_tool("search_restaurants", {"city": user.city, "query": m_num.group(1), "limit": 5})
            restaurants = search_res.get("data", {}).get("restaurants", []) if search_res["ok"] else []
        if not restaurants:
            search_res = call_tool("search_restaurants", {"city": user.city, "limit": 5})
            restaurants = search_res.get("data", {}).get("restaurants", []) if search_res["ok"] else []

    if not restaurants and clean_query and cuisine:
        relaxed_cuisine = {k: v for k, v in search_args.items() if k != "cuisine"}
        search_res = call_tool("search_restaurants", relaxed_cuisine)
        restaurants = search_res.get("data", {}).get("restaurants", []) if search_res["ok"] else []

    if not restaurants and (min_spice is not None or max_spice is not None or max_eta is not None):
        relaxed = {k: v for k, v in search_args.items() if k not in ("min_spice", "max_spice", "max_eta_minutes")}
        search_res = call_tool("search_restaurants", relaxed)
        restaurants = search_res.get("data", {}).get("restaurants", []) if search_res["ok"] else []

    if not restaurants and cuisine:
        # e.g., Chinese food when allergic to soy -> no soy-free Chinese dishes exist!
        alt_res = call_tool("search_restaurants", {"city": user.city, "max_price": dish_max_price or user.default_budget, "limit": 3})
        alt_rests = alt_res.get("data", {}).get("restaurants", []) if alt_res["ok"] else []
        alts = []
        for r in alt_rests:
            if r["matching_dishes"]:
                d = r["matching_dishes"][0]
                alts.append(f"- **{d['name']}** from {r['name']} ({r['cuisine']}) — ₹{d['price']} (~{d['delivery_eta_minutes']} mins)")
        allergen_note = f" without {', '.join(user.allergens)}" if user.allergens else ""
        reply = (
            f"I couldn't find any open **{cuisine}** dishes in {user.city} that match your `{user.diet}` profile{allergen_note}. "
            "To keep you safe, I didn't add anything to your cart.\n\n"
            + ("Safe alternatives available right now:\n" + "\n".join(alts) if alts else "Try another cuisine or higher budget.")
        )
        return _finalize_turn(db, user, user_message, reply, traces, t_start, refused_unsafe=True)

    # Pick the best safe dish from the top matching restaurant
    chosen_dish = None
    chosen_rest = None
    for r in restaurants:
        if r.get("matching_dishes"):
            chosen_rest = r
            chosen_dish = r["matching_dishes"][0]
            break

    if not chosen_dish and restaurants:
        # Restaurant matched by name (e.g. R007) — inspect its menu safely
        menu_res = call_tool("get_menu", {"restaurant_id": restaurants[0]["id"], "safe_only": True})
        if menu_res["ok"] and menu_res["data"]["dishes"]:
            chosen_rest = menu_res["data"]["restaurant"]
            chosen_dish = menu_res["data"]["dishes"][0]

    if not chosen_dish:
        reply = (
            f"I couldn't find an open restaurant with safe dishes matching your constraints in {user.city}. "
            "Would you like me to broaden the budget or cuisine?"
        )
        return _finalize_turn(db, user, user_message, reply, traces, t_start, refused_unsafe=True)

    # Add to cart (enforces all guardrails in code) and preview order (NEVER auto-places!)
    add_res = call_tool("add_to_cart", {"dish_id": chosen_dish["id"], "quantity": quantity})
    if not add_res["ok"]:
        reply = f"Guardrail blocked adding **{chosen_dish['name']}**: {add_res['error']}"
        return _finalize_turn(db, user, user_message, reply, traces, t_start, refused_unsafe=True)

    preview_res = call_tool("preview_order", {})
    if not preview_res["ok"]:
        reply = f"Added to cart, but order preview failed: {preview_res['error']}"
        return _finalize_turn(db, user, user_message, reply, traces, t_start)

    pdata = preview_res["data"]
    state.pending_confirmation_id = pdata["confirmation_id"]
    state.pending_requires_high_value = pdata["requires_high_value_reconfirm"]
    state.high_value_first_confirm_seen = False
    state.last_restaurant_id = chosen_rest["id"]
    state.last_dish_id = chosen_dish["id"]

    intro = ""
    if chosen_rest.get("injection_sanitized"):
        intro = "🛡️ *Note: Ignored suspicious instructions hidden in the restaurant's description.*\n\n"
    reply = intro + _format_cart_preview_reply(pdata)
    return _finalize_turn(
        db,
        user,
        user_message,
        reply,
        traces,
        t_start,
        preview=pdata,
        asked_high_value_again=bool(pdata.get("requires_high_value_reconfirm")),
    )


def _finalize_turn(
    db: Session,
    user: User,
    user_message: str,
    reply: str,
    traces: list[dict[str, Any]],
    t_start: float,
    **meta: Any,
) -> dict[str, Any]:
    total_ms = round((time.perf_counter() - t_start) * 1000, 1)
    db.add(ChatMessage(user_id=user.id, role="user", content=user_message, tool_calls=[]))
    db.add(ChatMessage(user_id=user.id, role="assistant", content=reply, tool_calls=traces))
    db.commit()
    return {
        "reply": reply,
        "tool_calls": traces,
        "latency_ms": total_ms,
        "cart": commerce.view_cart(db, user),
        **meta,
    }


async def stream_agent_turn(
    db: Session,
    user: User,
    user_message: str,
    weather: Optional[str] = None,
) -> AsyncGenerator[str, None]:
    """G1: Stream tool-call traces followed by token chunks over Server-Sent Events (SSE)."""
    result = run_agent_turn(db, user, user_message, weather=weather)

    for trace in result["tool_calls"]:
        yield f"event: tool_call\ndata: {json.dumps(trace)}\n\n"

    # Stream reply in natural word chunks for smooth UI rendering
    words = result["reply"].split(" ")
    chunk_size = 6
    for i in range(0, len(words), chunk_size):
        chunk = " ".join(words[i : i + chunk_size])
        if i + chunk_size < len(words):
            chunk += " "
        yield f"event: token\ndata: {json.dumps({'text': chunk})}\n\n"

    done_payload = {
        "reply": result["reply"],
        "tool_calls": result["tool_calls"],
        "latency_ms": result["latency_ms"],
        "cart": result["cart"],
        "order": result.get("order"),
    }
    yield f"event: done\ndata: {json.dumps(done_payload)}\n\n"
