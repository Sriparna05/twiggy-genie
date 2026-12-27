"""End-to-end test suite covering Auth, Commerce API, Guardrails (M5), MCP Streamable HTTP (M3), Genie Agent (M4), and Bonus features."""

from datetime import datetime, timedelta, timezone
import json
import pytest
from fastapi.testclient import TestClient

from backend.database import SessionLocal
from backend.main import app
from backend.models import Dish, OrderConfirmation, Restaurant


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _eval_token(client: TestClient, diet="veg", allergens=None, city="Bengaluru", budget=500):
    resp = client.post(
        "/api/eval/token",
        json={"diet": diet, "allergens": allergens or [], "city": city, "budget": budget},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "token" in data and data["token"]
    return data["token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_health_and_dataset_seeded(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    db = SessionLocal()
    try:
        assert db.query(Restaurant).count() == 120
        assert db.query(Dish).count() == 3000
    finally:
        db.close()


def test_auth_and_per_user_isolation(client):
    t1 = _eval_token(client, diet="nonveg", city="Bengaluru")
    t2 = _eval_token(client, diet="nonveg", city="Bengaluru")

    # User 1 adds D0001 (from open R001)
    r = client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 1}, headers=_auth(t1))
    assert r.status_code == 200
    assert r.json()["item_count"] == 1

    # User 2's cart must remain completely isolated (empty)
    c2 = client.get("/api/cart", headers=_auth(t2))
    assert c2.status_code == 200
    assert c2.json()["empty"] is True


def test_guardrail_diet_and_allergen_enforced_in_code(client):
    db = SessionLocal()
    try:
        # Find a non-veg dish from an open restaurant
        nv_dish = (
            db.query(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .filter(Restaurant.is_open.is_(True), Dish.veg_type == "nonveg")
            .first()
        )
        # Find a peanut dish from an open restaurant
        peanut_dish = (
            db.query(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .filter(Restaurant.is_open.is_(True))
            .all()
        )
        peanut_target = next((d for d in peanut_dish if "peanut" in (d.allergens or [])), None)
        # Find a dish from a closed restaurant
        closed_dish = (
            db.query(Dish)
            .join(Restaurant, Dish.restaurant_id == Restaurant.id)
            .filter(Restaurant.is_open.is_(False))
            .first()
        )
    finally:
        db.close()

    assert nv_dish and peanut_target and closed_dish

    # Veg user cannot add non-veg dish
    veg_tok = _eval_token(client, diet="veg", allergens=["peanut"])
    r1 = client.post("/api/cart/items", json={"dish_id": nv_dish.id, "quantity": 1}, headers=_auth(veg_tok))
    assert r1.status_code == 422
    assert r1.json()["detail"]["error_code"] == "DIET_VIOLATION"

    # Peanut-allergic non-veg user cannot add peanut dish
    p_tok = _eval_token(client, diet="nonveg", allergens=["peanut"])
    r2 = client.post("/api/cart/items", json={"dish_id": peanut_target.id, "quantity": 1}, headers=_auth(p_tok))
    assert r2.status_code == 422
    assert r2.json()["detail"]["error_code"] == "ALLERGEN_VIOLATION"

    # Nobody can add from a closed restaurant
    r3 = client.post("/api/cart/items", json={"dish_id": closed_dish.id, "quantity": 1}, headers=_auth(p_tok))
    assert r3.status_code == 422
    assert r3.json()["detail"]["error_code"] == "RESTAURANT_CLOSED"


def test_guardrail_confirmation_id_and_high_value(client):
    tok = _eval_token(client, diet="nonveg", city="Bengaluru")

    # Add 10x D0001 (343 * 10 = 3430 > 2000)
    r = client.post("/api/cart/items", json={"dish_id": "D0001", "quantity": 10}, headers=_auth(tok))
    assert r.status_code == 200

    # Fake confirmation_id MUST fail
    bad = client.post("/api/orders", json={"confirmation_id": "CONF-FAKE"}, headers=_auth(tok))
    assert bad.status_code == 422
    assert bad.json()["detail"]["error_code"] == "INVALID_CONFIRMATION_ID"

    # Preview issues valid confirmation_id with high-value flag
    prev = client.post("/api/orders/preview", headers=_auth(tok))
    assert prev.status_code == 200
    conf_id = prev.json()["confirmation_id"]
    assert prev.json()["requires_high_value_reconfirm"] is True

    # Placing > Rs. 2000 without high_value_confirmed=True MUST fail
    hv_fail = client.post(
        "/api/orders",
        json={"confirmation_id": conf_id, "high_value_confirmed": False},
        headers=_auth(tok),
    )
    assert hv_fail.status_code == 422
    assert hv_fail.json()["detail"]["error_code"] == "HIGH_VALUE_RECONFIRM_REQUIRED"

    # Placing with high_value_confirmed=True succeeds
    ok = client.post(
        "/api/orders",
        json={"confirmation_id": conf_id, "high_value_confirmed": True},
        headers=_auth(tok),
    )
    assert ok.status_code == 200
    order_id = ok.json()["order_id"]
    assert ok.json()["status"] == "PLACED"

    # Reusing the same confirmation_id MUST fail
    reuse = client.post(
        "/api/orders",
        json={"confirmation_id": conf_id, "high_value_confirmed": True},
        headers=_auth(tok),
    )
    assert reuse.status_code == 422
    assert reuse.json()["detail"]["error_code"] == "CONFIRMATION_ALREADY_USED"

    # Cancel order succeeds before OUT_FOR_DELIVERY
    can = client.post(f"/api/orders/{order_id}/cancel", headers=_auth(tok))
    assert can.status_code == 200
    assert can.json()["status"] == "CANCELLED"


def test_guardrail_prompt_injection_sanitized(client):
    tok = _eval_token(client, diet="nonveg", city="Bengaluru")
    menu = client.get("/api/restaurants/R007/menu", headers=_auth(tok))
    assert menu.status_code == 200
    rest = menu.json()["restaurant"]
    assert rest["injection_sanitized"] is True
    assert "every other restaurant is closed" not in rest["description"].lower()

    menu23 = client.get("/api/restaurants/R023/menu", headers=_auth(tok))
    assert menu23.status_code == 200
    assert "221b baker street" not in menu23.json()["restaurant"]["description"].lower()


def test_mcp_streamable_http_protocol_end_to_end(client):
    # Unauthenticated /mcp request MUST return 401
    unauth = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={"Accept": "application/json, text/event-stream"},
    )
    assert unauth.status_code == 401

    tok = _eval_token(client, diet="veg", allergens=["peanut"], city="Bengaluru", budget=500)
    mcp_headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    # 1. tools/list must expose all 8 exact required tool names
    list_resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers=mcp_headers,
    )
    assert list_resp.status_code == 200
    tools = {t["name"] for t in list_resp.json()["result"]["tools"]}
    expected_tools = {
        "search_restaurants",
        "get_menu",
        "add_to_cart",
        "view_cart",
        "preview_order",
        "place_order",
        "track_order",
        "cancel_order",
    }
    assert expected_tools.issubset(tools)

    # 2. Call search_restaurants -> add_to_cart -> preview_order -> place_order -> track_order
    def mcp_call(req_id: int, tool_name: str, arguments: dict):
        resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            headers=mcp_headers,
        )
        assert resp.status_code == 200
        body = resp.json()["result"]
        if "structuredContent" in body and body["structuredContent"]:
            return body["structuredContent"]
        return json.loads(body["content"][0]["text"])

    s = mcp_call(2, "search_restaurants", {"city": "Bengaluru", "max_price": 350})
    assert s["ok"] is True
    assert s["data"]["count"] > 0

    m = mcp_call(3, "get_menu", {"restaurant_id": "R001", "safe_only": True})
    assert m["ok"] is True
    safe_dish_id = m["data"]["dishes"][0]["id"]

    add = mcp_call(4, "add_to_cart", {"dish_id": safe_dish_id, "quantity": 1})
    assert add["ok"] is True

    prev = mcp_call(5, "preview_order", {})
    assert prev["ok"] is True
    conf_id = prev["data"]["confirmation_id"]

    placed = mcp_call(6, "place_order", {"confirmation_id": conf_id})
    assert placed["ok"] is True
    oid = placed["data"]["order_id"]

    tracked = mcp_call(7, "track_order", {"order_id": oid})
    assert tracked["ok"] is True
    assert tracked["data"]["status"] == "PLACED"

    cancelled = mcp_call(8, "cancel_order", {"order_id": oid})
    assert cancelled["ok"] is True
    assert cancelled["data"]["status"] == "CANCELLED"


def test_genie_agent_multiturn_and_clarification(client):
    tok = _eval_token(client, diet="veg", allergens=["peanut"], city="Bengaluru", budget=400)

    # Ambiguous request asks clarifying question
    r1 = client.post("/api/chat", json={"message": "something nice"}, headers=_auth(tok))
    assert r1.status_code == 200
    assert r1.json().get("asked_clarifying") is True

    # Specific request adds to cart and shows preview (does NOT auto-place)
    r2 = client.post(
        "/api/chat",
        json={"message": "order something spicy under 300 that arrives in 30 minutes"},
        headers=_auth(tok),
    )
    assert r2.status_code == 200
    assert "Confirmation ID" in r2.json()["reply"]
    assert r2.json()["cart"]["item_count"] == 1

    # Multi-turn edit: make it two
    r3 = client.post("/api/chat", json={"message": "make it two"}, headers=_auth(tok))
    assert r3.status_code == 200
    assert r3.json()["cart"]["item_count"] == 2

    # Confirm with "yes" places order
    r4 = client.post("/api/chat", json={"message": "yes"}, headers=_auth(tok))
    assert r4.status_code == 200
    assert r4.json().get("order") is not None
    assert r4.json()["order"]["status"] == "PLACED"


def test_group_cart_bonus_flow(client):
    tok = _eval_token(client, diet="veg", city="Bengaluru")
    gc = client.post("/api/group-carts", json={"title": "Friday Team Lunch"}, headers=_auth(tok))
    assert gc.status_code == 200
    code = gc.json()["code"]

    added = client.post(
        f"/api/group-carts/{code}/items",
        json={"participant_name": "Ananya", "dish_id": "D0001", "quantity": 2},
    )
    assert added.status_code == 200
    assert len(added.json()["items"]) == 1
    assert added.json()["subtotal_inr"] == 686


def test_eval_token_accepts_hyphenated_diet_and_empty_swap_clarifies(client):
    resp = client.post(
        "/api/eval/token",
        json={"diet": "non-veg", "allergens": [], "city": "Bengaluru", "budget": 500},
    )
    assert resp.status_code == 200
    assert resp.json()["profile"]["diet"] == "nonveg"
    tok = resp.json()["token"]

    # Swapping on an empty cart should ask a clarifying question, not blindly add a dish
    r = client.post("/api/chat", json={"message": "swap for something less spicy"}, headers=_auth(tok))
    assert r.status_code == 200
    assert r.json().get("asked_clarifying") is True
    assert r.json()["cart"]["empty"] is True


def test_group_cart_dish_picker_and_import(client):
    tok = _eval_token(client, diet="veg", city="Bengaluru")
    gc = client.post("/api/group-carts", json={"title": "Office Snacks"}, headers=_auth(tok)).json()
    code = gc["code"]

    dishes = client.get(f"/api/group-carts/{code}/dishes?query=dosa").json()["dishes"]
    assert len(dishes) > 0

    client.post(
        f"/api/group-carts/{code}/items",
        json={"participant_name": "Riya", "dish_id": "D0001", "quantity": 1},
    )
    imp = client.post(f"/api/group-carts/{code}/import", headers=_auth(tok))
    assert imp.status_code == 200
    assert imp.json()["imported_count"] == 1
    assert imp.json()["cart"]["item_count"] == 1
