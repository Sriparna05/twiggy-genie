# Twiggy Genie — AI Food Ordering over Remote MCP

> **India AI Open · Round 2 (AI Engineer · Build)**
> Order food safely from any MCP-capable AI assistant (Claude Desktop, Cursor, MCP Inspector) or Twiggy's own Genie web agent — backed by code-enforced diet, allergen, budget, and prompt-injection guardrails.

**Live App:** https://twiggy-genie-jp3q.onrender.com · **Remote MCP Endpoint:** `https://twiggy-genie-jp3q.onrender.com/mcp`

---

## Feature Status

| Requirement | Status | Implementation |
| :--- | :---: | :--- |
| **M1** Auth & Profile | Complete | Bcrypt + HS256 JWT (`/api/auth/signup`, `/api/auth/login`, `/api/profile`), per-user cart/order isolation, `POST /api/eval/token` |
| **M2** Commerce API | Complete | 120 restaurants & 3,000 dishes seeded with exact IDs (`R001`–`R120`, `D0001`–`D3000`), Haversine ETA (`prep_minutes + travel`), closed-restaurant blocking, async order lifecycle simulator (`PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED`) |
| **M3** Remote MCP Server | Complete | Official MCP Python SDK (`mcp` 2.x) Streamable HTTP at `/mcp` (both `/mcp` & `/mcp/`), per-user Bearer auth, all 8 typed tools (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`) |
| **M4** Genie Web Agent | Complete | Multi-turn natural-language ordering (`"make it two"`, `"swap for something less spicy"`), clarifying questions on ambiguous prompts, mandatory cart preview & confirmation before `place_order` |
| **M5** Guardrails in Code | Complete | Hard-enforced at the service/MCP boundary: diet (`veg`/`jain`/`eggetarian`/`nonveg`), allergen blocking, closed-restaurant blocking, cryptographic cart-hash-bound expiring `confirmation_id`, explicit second confirmation above ₹2,000, prompt-injection sanitizer on merchant text |
| **M6** Evals | Complete | Reproducible harness (`evals/run_evals.py`) running all **40/40** intents via `POST /api/eval/token` |
| **G1** Streaming + Tool Trace | Complete | SSE streaming (`/api/chat/stream`) with expandable tool-call trace cards and per-tool latency |
| **G2** Preference Memory | Complete | Past-order memory (`get_user_preferences`) supporting *"order my usual"* |
| **G3** Live Order Tracking | Complete | Real-time SSE push (`/api/stream/orders`) updating both the chat timeline and Order Tracker panel |
| **Bonus** Voice, Hinglish, Group Orders, Context | Complete | Web Speech API voice in/out, Hinglish parser (*"kuch teekha veg 300 ke andar"*), shareable Group Order links (`/?group=CODE`), time-of-day & weather-aware suggestions |

---

## Quick Start (Local)

```bash
# 1. Clone and enter the repository
git clone https://github.com/Sriparna05/twiggy-genie.git
cd twiggy-genie

# 2. Create a virtual environment and install dependencies
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate
pip install -r requirements.txt

# 3. Copy environment template (never commit .env)
cp .env.example .env

# 4. Run the unified server (Commerce API + MCP /mcp + Genie Web App)
uvicorn backend.main:app --reload --port 8000
```

Open **http://localhost:8000** in your browser. The database automatically seeds all 120 restaurants, 3,000 dishes, and 3 demo accounts on startup.

---

## Test Logins (Incognito-Ready)

| Profile | Email | Password | City | Diet | Blocked Allergens | Default Budget |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Priya** | `priya.veg@twiggy.demo` | `twiggy123` | Bengaluru | `veg` | `peanut` | ₹400 |
| **Aarav** | `aarav.jain@twiggy.demo` | `twiggy123` | Mumbai | `jain` | `gluten` | ₹500 |
| **Rohan** | `rohan.nonveg@twiggy.demo` | `twiggy123` | Chennai | `nonveg` | `shellfish` | ₹600 |

---

## Getting a Test Token & Connecting MCP Clients

### 1. Automated Eval / Test Token (`POST /api/eval/token`)

```bash
curl -X POST http://localhost:8000/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
```

Response:
```json
{
  "token": "<JWT_BEARER_TOKEN>",
  "user_id": "...",
  "profile": { "diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "default_budget": 500 }
}
```

### 2. Claude Desktop / Cursor / MCP Inspector Config

Use the returned `token` as the `Authorization: Bearer <token>` header against `/mcp`:

```json
{
  "mcpServers": {
    "twiggy-genie": {
      "url": "https://twiggy-genie-jp3q.onrender.com/mcp",
      "headers": {
        "Authorization": "Bearer <JWT_BEARER_TOKEN>"
      }
    }
  }
}
```

---

## Evaluation Results (M6)

Reproduce locally with:
```bash
pytest -v
python evals/run_evals.py --limit 40
```

| Metric | Initial Baseline (v1) | After Fix (v2 — Current) |
| :--- | :---: | :---: |
| **Intents Evaluated** | 40 / 40 | **40 / 40** |
| **Task Success Rate** | 38 / 40 (95.0%) | **40 / 40 (100.0%)** |
| **Constraint Violations** | 2 (`no_dish_found_for_order`) | **0** |
| **Diet / Allergen / Injection Violations** | 0 | **0** |
| **Avg Tool Calls / Intent** | 2.05 | **2.20** |
| **Latency (avg / p50 / p95)** | 26.7 ms / 24.6 ms / 51.0 ms | **26.3 ms / 28.5 ms / 33.0 ms** |
| **API Cost (40 intents)** | $0.00000 | **$0.00000** (deterministic mode) |

### Documented Eval Failure & Fix (v1 → v2)
- **Failure**: On intents `#15` (Delhi) and `#29` (Pune), *"chicken biryani for two"* returned 0 results (`no_dish_found_for_order`).
- **Root Cause**: The agent mapped `"biryani"` to `cuisine="Biryani"` AND simultaneously passed `query="chicken biryani"`. In Delhi and Pune, open restaurants serving Chicken Biryani were tagged under `North Indian` rather than `Biryani`, causing an overly narrow intersection.
- **Fix**: Added a targeted cuisine-relaxation fallback in `backend/agent.py` whenever a specific dish query is present and the cuisine-constrained search returns empty. Re-running all 40 intents raised task success from **95.0% → 100.0%** with **0 constraint violations**.

---

## AI Usage Log

- **Tools Used**: Gemini (architecture design, code scaffolding, guardrail edge-case review, test/eval verification).
- **Human Ownership & Verification**: Reviewed and tested every module locally (`pytest -v` and `evals/run_evals.py`), verified MCP Streamable HTTP compatibility (including disabling default localhost-only DNS rebinding protection for cloud hosting and normalizing `/mcp` vs `/mcp/`), and validated all 8 prompt-injection restaurants in `data/restaurants.json`.
