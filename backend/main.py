"""FastAPI application entry point unifying Commerce API, Remote MCP Server (/mcp), SSE streams, and Genie Web App."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session

from backend import agent, commerce
from backend.auth import (
    create_access_token,
    create_eval_user_and_token,
    get_current_user,
    get_user_from_token,
    hash_password,
    serialize_user,
    verify_password,
)
from backend.config import BASE_DIR, CITY_COORDINATES, get_settings
from backend.database import Base, SessionLocal, engine, get_db
from backend.guardrails import GuardrailViolationError, normalize_allergen, normalize_diet
from backend.mcp_server import build_mcp_http_app, mcp_server
from backend.models import ChatMessage, User
from backend.schemas import (
    AddToCartRequest,
    ChatRequest,
    EvalTokenRequest,
    EvalTokenResponse,
    GroupCartAddRequest,
    GroupCartCreateRequest,
    LoginRequest,
    PlaceOrderRequest,
    ProfileUpdateRequest,
    SignupRequest,
    UpdateCartItemRequest,
)
from backend.seed import seed_database


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        seed_database(db)
    finally:
        db.close()

    async with mcp_server.session_manager.run():
        yield


app = FastAPI(
    title="Twiggy Genie — Commerce API & MCP Server",
    version="1.0.0",
    lifespan=lifespan,
)

@app.middleware("http")
async def normalize_mcp_path(request, call_next):
    if request.scope.get("path") == "/mcp":
        request.scope["path"] = "/mcp/"
    return await call_next(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Mcp-Session-Id"],
)


def _handle_domain_error(exc: Exception) -> HTTPException:
    if isinstance(exc, GuardrailViolationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error_code": exc.code, "message": exc.message, "details": exc.details},
        )
    if isinstance(exc, ValueError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


# --- Health & Required Eval Contract ---

@app.get("/api/health")
def health():
    return {"status": "ok", "service": "twiggy-genie", "mcp_endpoint": "/mcp"}


@app.post("/api/eval/token", response_model=EvalTokenResponse)
def issue_eval_token(payload: EvalTokenRequest, db: Session = Depends(get_db)):
    """Required India AI Open contract: creates a fresh isolated user and returns a Bearer token."""
    user, token = create_eval_user_and_token(
        db=db,
        diet=payload.diet,
        allergens=payload.allergens,
        city=payload.city,
        budget=payload.budget,
        address=payload.address,
    )
    return EvalTokenResponse(token=token, user_id=user.id, profile=serialize_user(user))


# --- M1: Auth & User Profile ---

@app.post("/api/auth/signup")
def signup(payload: SignupRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    lat, lng = CITY_COORDINATES.get(payload.city, CITY_COORDINATES["Bengaluru"])
    user = User(
        id=str(uuid.uuid4()),
        email=email,
        name=payload.name.strip(),
        password_hash=hash_password(payload.password),
        city=payload.city,
        address=payload.address.strip(),
        lat=lat,
        lng=lng,
        diet=normalize_diet(payload.diet),
        allergens=sorted({normalize_allergen(a) for a in payload.allergens if a.strip()}),
        default_budget=payload.default_budget,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": create_access_token(user.id), "user": serialize_user(user)}


@app.post("/api/auth/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == payload.email.strip().lower()).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return {"token": create_access_token(user.id), "user": serialize_user(user)}


@app.get("/api/profile")
def get_profile(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return {
        "user": serialize_user(user),
        "preferences": commerce.get_user_preferences(db, user),
    }


@app.patch("/api/profile")
def update_profile(
    payload: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.name is not None:
        user.name = payload.name.strip()
    if payload.city is not None:
        user.city = payload.city.strip()
        if payload.lat is None and payload.lng is None and user.city in CITY_COORDINATES:
            user.lat, user.lng = CITY_COORDINATES[user.city]
    if payload.address is not None:
        user.address = payload.address.strip()
    if payload.lat is not None:
        user.lat = payload.lat
    if payload.lng is not None:
        user.lng = payload.lng
    if payload.diet is not None:
        user.diet = normalize_diet(payload.diet)
    if payload.allergens is not None:
        user.allergens = sorted({normalize_allergen(a) for a in payload.allergens if a.strip()})
    if payload.default_budget is not None:
        user.default_budget = payload.default_budget
    db.commit()
    db.refresh(user)
    return {"user": serialize_user(user)}


# --- M2: Commerce API ---

@app.get("/api/restaurants")
def api_search_restaurants(
    query: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    veg_only: bool | None = None,
    jain_only: bool | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    open_only: bool = True,
    limit: int = 8,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return commerce.search_restaurants(
        db,
        user,
        query=query,
        city=city,
        cuisine=cuisine,
        veg_only=veg_only,
        jain_only=jain_only,
        max_price=max_price,
        min_rating=min_rating,
        max_eta_minutes=max_eta_minutes,
        min_spice=min_spice,
        max_spice=max_spice,
        open_only=open_only,
        limit=limit,
    )


@app.get("/api/restaurants/{restaurant_id}/menu")
def api_get_menu(
    restaurant_id: str,
    safe_only: bool = False,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.get_menu(db, user, restaurant_id=restaurant_id, safe_only=safe_only)
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.get("/api/cart")
def api_view_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return commerce.view_cart(db, user)


@app.post("/api/cart/items")
def api_add_to_cart(
    payload: AddToCartRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.add_to_cart(db, user, dish_id=payload.dish_id, quantity=payload.quantity)
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.patch("/api/cart/items")
def api_update_cart_item(
    payload: UpdateCartItemRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.update_cart_item(db, user, dish_id=payload.dish_id, quantity=payload.quantity)
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.delete("/api/cart")
def api_clear_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return commerce.clear_cart(db, user)


@app.post("/api/orders/preview")
def api_preview_order(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return commerce.preview_order(db, user)
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.post("/api/orders")
def api_place_order(
    payload: PlaceOrderRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.place_order(
            db,
            user,
            confirmation_id=payload.confirmation_id,
            high_value_confirmed=payload.high_value_confirmed,
        )
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.get("/api/orders")
def api_list_orders(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return {"orders": commerce.list_orders(db, user)}


@app.get("/api/orders/{order_id}")
def api_track_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.track_order(db, user, order_id=order_id)
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.post("/api/orders/{order_id}/cancel")
def api_cancel_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.cancel_order(db, user, order_id=order_id)
    except Exception as exc:
        raise _handle_domain_error(exc)


# --- G3: Live Order Tracking SSE Stream ---

@app.get("/api/stream/orders")
async def stream_orders(token: str = Query(...), db: Session = Depends(get_db)):
    """Push real-time order lifecycle transitions directly into the Genie web UI."""
    user = get_user_from_token(token, db)
    queue = commerce.order_event_broker.subscribe(user.id)

    async def event_gen():
        try:
            yield f"event: connected\ndata: {json.dumps({'user_id': user.id})}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=20.0)
                    yield f"event: order_status\ndata: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            commerce.order_event_broker.unsubscribe(user.id, queue)

    return StreamingResponse(event_gen(), media_type="text/event-stream")


# --- M4 & G1: Genie Agent Chat (JSON + Streaming SSE) ---

@app.get("/api/chat/history")
def api_chat_history(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    msgs = (
        db.query(ChatMessage)
        .filter(ChatMessage.user_id == user.id)
        .order_by(ChatMessage.id.asc())
        .limit(50)
        .all()
    )
    return {
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "tool_calls": m.tool_calls or [],
                "created_at": m.created_at.isoformat(),
            }
            for m in msgs
        ]
    }


@app.post("/api/chat")
def api_chat(
    payload: ChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return agent.run_agent_turn(db, user, payload.message, weather=payload.weather)


@app.post("/api/chat/stream")
async def api_chat_stream(
    payload: ChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return StreamingResponse(
        agent.stream_agent_turn(db, user, payload.message, weather=payload.weather),
        media_type="text/event-stream",
    )


# --- Bonus: Contextual Suggestions & Group Orders ---

@app.get("/api/suggestions")
def api_suggestions(
    weather: str | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return commerce.get_contextual_suggestions(db, user, weather=weather)


@app.post("/api/group-carts")
def api_create_group_cart(
    payload: GroupCartCreateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return commerce.create_group_cart(db, user, title=payload.title)


@app.get("/api/group-carts/{code}")
def api_get_group_cart(code: str, db: Session = Depends(get_db)):
    try:
        return commerce.get_group_cart(db, code)
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.post("/api/group-carts/{code}/items")
def api_add_group_cart_item(
    code: str,
    payload: GroupCartAddRequest,
    db: Session = Depends(get_db),
):
    try:
        return commerce.add_to_group_cart(
            db,
            code=code,
            participant_name=payload.participant_name,
            dish_id=payload.dish_id,
            quantity=payload.quantity,
        )
    except Exception as exc:
        raise _handle_domain_error(exc)



@app.get("/api/group-carts/{code}/dishes")
def api_group_dish_picker(code: str, query: str = "", db: Session = Depends(get_db)):
    try:
        gc = commerce.get_group_cart(db, code)
        return {"dishes": commerce.search_group_dishes(db, gc["city"], query=query)}
    except Exception as exc:
        raise _handle_domain_error(exc)


@app.post("/api/group-carts/{code}/import")
def api_import_group_cart(
    code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return commerce.import_group_cart_to_user_cart(db, user, code)
    except Exception as exc:
        raise _handle_domain_error(exc)

# --- M3: Mount Remote Streamable HTTP MCP Server at /mcp ---
app.mount("/mcp", build_mcp_http_app())


# --- Genie Frontend Static App ---
FRONTEND_DIR = BASE_DIR / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/")
    def serve_index():
        return FileResponse(str(FRONTEND_DIR / "index.html"))
