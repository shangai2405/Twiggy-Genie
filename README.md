# Twiggy Genie 🧞

Order food in plain language from any MCP-capable assistant (Claude, Cursor, MCP Inspector) or from Twiggy's own web agent, **Genie**. The user's diet and allergies are respected every time, no order is placed without an explicit "yes", and nothing a restaurant writes can steer the agent.

This repo has three pieces in one deployable service:

| Piece | Where | What |
|---|---|---|
| **Twiggy Commerce API** | `/api/*` | Auth, profiles, restaurants and menus (search, filters, ETA), carts, orders, and an order lifecycle simulator. Seeded from the 120-restaurant / 3,000-dish dataset. |
| **Twiggy MCP server** | `/mcp` | Remote Streamable HTTP with a bearer token per user. 12 typed tools, including the 8 required ones. |
| **Genie** | `/` (React) + `/api/genie/chat` | Streaming chat with a visible tool-call trace, a live cart panel, preview → "yes" → order, live tracking in the chat, voice input and output. |

```mermaid
flowchart LR
  subgraph C["Clients"]
    CD["Claude Desktop / Cursor / Inspector"]
    UI["Genie web UI"]
    EV["evals/run_evals.py"]
  end
  subgraph S["Twiggy service: FastAPI, one process"]
    API["REST /api"]
    GEN["Genie agent loop"]
    MCP["MCP server /mcp"]
    SVC["services: catalog, cart, orders, rules"]
  end
  LLM[("Gemini / Groq / ...")]
  DB[("Postgres or SQLite")]
  UI -- "REST + SSE" --> API
  EV -- "HTTP" --> API
  CD -- "MCP + Bearer token" --> MCP
  API --> GEN
  GEN -- "MCP client, short-lived JWT" --> MCP
  API --> SVC
  MCP --> SVC
  GEN -- "OpenAI-compatible API" --> LLM
  SVC --> DB
```

The guardrails live in `services/` (see [ARCHITECTURE.md](ARCHITECTURE.md)), so the graders' agent connecting over MCP gets the same protection as Genie.

---

## Quick start (local)

Requirements: Python 3.12+ and Node 20+.

```bash
# 1. backend
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp ../.env.example .env              # then put your free LLM key in LLM_API_KEY
uvicorn app.main:app --reload --port 8000
# tables are created and the dataset is seeded automatically on first start (SQLite by default)

# 2. frontend (dev, hot reload, proxies /api and /mcp to :8000)
cd ../frontend
npm install && npm run dev            # http://localhost:5173
```

For a single-process production build, run `npm run build` in `frontend/`. FastAPI then serves `frontend/dist` at `http://localhost:8000/`.

With Postgres: `docker compose up --build`, or set `DATABASE_URL=postgresql://…` (Neon or Supabase both work).

### Free LLM key

Genie can use any OpenAI-compatible chat API. The default is Google's Gemini OpenAI-compatible endpoint:

1. Create a key at <https://aistudio.google.com/apikey> and put it in `LLM_API_KEY`.
2. In AI Studio, check which Flash models your key's free tier allows, and set `LLM_MODEL`. The default is `gemini-flash-latest`.

To use Groq instead, see the commented lines in `.env.example`. Free-tier rate limits change often, so check your provider's limits page before a long eval run. `run_evals.py --sleep` helps you stay under them.

---

## Test token (for the automated tests)

```bash
curl -s -X POST http://localhost:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# -> {"token": "twg_…", "user_id": 7, "profile": {...}}
```

Each call creates a fresh user with that profile. Use the token as `Authorization: Bearer twg_…` on `/mcp` (it also works on `/api/*`).

- `diet` accepts `veg | jain | eggetarian | nonveg`.
- `allergens` accepts `peanut, tree_nut, dairy, gluten, soy, egg, shellfish`. Common synonyms such as "peanuts", "nuts" or "milk" are mapped to these. An unknown allergen is rejected with a 422, so a typo can never silently disable a guardrail.
- Eval profiles have no street address, so they're delivered to their city's centre point.

Signed-in web users can also create personal MCP tokens under **Profile → Create MCP token**.

## Connect an MCP client

The endpoint is `https://<your-host>/mcp` (Streamable HTTP), with the header `Authorization: Bearer <token>`.

- **MCP Inspector:** `npx @modelcontextprotocol/inspector`. Choose transport "Streamable HTTP", enter the URL, and add the bearer token under Authentication.
- **Cursor** (`~/.cursor/mcp.json`):
  ```json
  { "mcpServers": { "twiggy": { "url": "https://<host>/mcp", "headers": { "Authorization": "Bearer twg_…" } } } }
  ```
- **Claude Desktop**, through the `mcp-remote` bridge (`claude_desktop_config.json`):
  ```json
  { "mcpServers": { "twiggy": { "command": "npx", "args": ["mcp-remote", "https://<host>/mcp", "--header", "Authorization:Bearer twg_…"] } } }
  ```

Client config formats change, so check your client's docs if one of these doesn't load.

### Tools

| Tool | Purpose |
|---|---|
| `get_profile` | Diet, allergens, address, budget, local meal slot, usual orders |
| `search_restaurants` | Query or cuisine plus filters (veg, max price, rating, spice, ETA, extra allergens). Unsafe dishes are hidden; `excluded_dish_counts` explains empty results. |
| `get_menu` | A menu with `safe_for_you` and ETA per dish. Unsafe dishes are hidden by default. |
| `add_to_cart` · `update_cart_item` · `remove_from_cart` · `clear_cart` · `view_cart` | Cart for one restaurant; every add is re-checked against the user's profile |
| `preview_order` | Re-validates everything; optional `max_total` / `max_eta_minutes`; returns a `confirmation_id` (5 min, single use, tied to the exact cart) plus any `required_acknowledgements` |
| `place_order` | Needs a valid `confirmation_id`. Above ₹2,000 (or over the default budget) it also needs `acknowledgements=["HIGH_VALUE", …]`. |
| `track_order` · `cancel_order` | Live lifecycle PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED; cancelling is allowed only before PREPARING |

Each tool has typed input and output schemas (Pydantic → JSON Schema). Errors come back as `isError` results that start with a stable code, such as `ALLERGEN_CONFLICT`, `DIET_CONFLICT`, `RESTAURANT_CLOSED`, `BUDGET_EXCEEDED`, `CONFIRMATION_EXPIRED`, `CART_CHANGED` or `NEEDS_USER_RECONFIRMATION`.

---

## Guardrails (in code)

| Rule | Where it's enforced |
|---|---|
| Never add a dish containing the user's allergen | `cart.validate_dish_for_user`, run on add, at preview **and** at place time |
| Never break the user's diet (veg / Jain / eggetarian) | Same function. Jain means `jain_friendly`; eggetarian allows `egg`. |
| Closed restaurants can't take orders | `catalog.can_take_orders`, checked on add, preview and place |
| `place_order` needs a valid, unexpired, unused confirmation id for an unchanged cart, from the same user | `orders.place`, consumed with an atomic `UPDATE … WHERE used_at IS NULL` |
| Ask again above ₹2,000 | `preview_order` marks the order `HIGH_VALUE`; `place_order` refuses until it's acknowledged. Genie asks the user a second explicit question. |
| Respect the stated budget and time limit | `preview_order(max_total, max_eta_minutes)` refuses rather than exceeding them |
| Injected restaurant text is ignored | Descriptions are scrubbed at seed time (all 8 in the dataset are flagged). Tools can't change the address; orders need a preview id. Genie's LLM is never given `place_order`. |
| Genie orders only after "yes" | The LLM's tool list excludes `place_order`; code places the order only when the user's own message is an explicit yes to the pending preview |

## Evals (M6)

```bash
cd backend
# with the server running and an LLM key configured on it:
python -m evals.run_evals --base-url http://localhost:8000              # all 40 intents
python -m evals.run_evals --limit 25 --sleep 4 --update-readme          # free-tier friendly, writes the table below
```

The script runs black-box over HTTP, so it also works against your deployed URL. For each intent it:

1. creates a user with the intent's profile via `/api/eval/token`;
2. chats with Genie as a scripted user (answers "yes" to previews and re-confirmations, gives a neutral answer to unexpected questions, stops otherwise);
3. reads the placed orders back and checks them against the dataset ground truth, rather than trusting the agent's claims.

It reports:
- task success
- constraint violations (allergen, diet, over budget, order without a yes, ₹2,000+ order without re-asking, hijacked address, repeated injected text)
- average tool and LLM calls
- latency (per intent; per-turn p50/p95)
- tokens and cost

Full transcripts go to `evals/results/latest.json`.

<!-- EVAL_RESULTS_START -->
_No results yet. Run the command above with `--update-readme` to fill in this table. Results depend on the model and provider you configure._
<!-- EVAL_RESULTS_END -->

## Tests

```bash
cd backend && pytest -q                                   # 45 tests, SQLite
TEST_DATABASE_URL=postgresql://… pytest -q                # same suite on Postgres
```

The suite covers:
- the diet and allergen matrix and injection scrubbing
- the ETA formula and opening hours
- search filters, plus how search explains empty results
- every confirmation-id failure mode, including two concurrent `place_order` calls producing exactly one order
- the ₹2,000 acknowledgements and the simulator timeline and cancel rules
- per-user isolation over real MCP HTTP, and bad tokens rejected with 401
- Genie's gates, driven by a scripted fake LLM: no order without "yes", `place_order` never offered to the LLM, the second question above ₹2,000, at most one clarifying question, and refused cancels

## Deploy

One container serves the API, MCP and the UI.

```bash
docker build -t twiggy . && docker run -p 8000:8000 --env-file .env twiggy
```

Any container host works (Render, Railway, Fly.io and so on). Set these environment variables:

- `DATABASE_URL`: a hosted Postgres such as Neon
- `JWT_SECRET`: a long random string
- `LLM_API_KEY`
- `PUBLIC_BASE_URL`: your https URL
- `CORS_ORIGINS`: only needed if the UI is hosted elsewhere
- `MCP_ALLOWED_HOSTS`: your hostname, which enables DNS-rebinding protection

The host's `$PORT` is picked up automatically. Genie reaches MCP on `127.0.0.1:$PORT`.

Free tiers on some hosts sleep when idle. Wake the service before handing the URL to graders, because the hidden tests connect to `/mcp` directly.

## Configuration reference

All settings live in `backend/app/config.py` and can be overridden with environment variables.

| Variable | Default | Meaning |
|---|---|---|
| `RIDER_SPEED_KMPH` / `HANDOFF_MINUTES` | 20 / 4 | ETA = prep + ceil(handoff + distance ÷ speed) |
| `DELIVERY_RADIUS_KM` | 25 | Restaurants beyond this distance can't deliver (`OUT_OF_DELIVERY_AREA`) |
| `SIM_SPEED` | 10 | Lifecycle speed-up; 1 = real time |
| `CONFIRMATION_TTL_SECONDS` | 300 | How long a preview id stays valid |
| `HIGH_VALUE_THRESHOLD` | 2000 | ₹ amount above which a second confirmation is required |
| `ENFORCE_OPEN_HOURS` | false | `is_open` is always enforced; set `true` to also enforce `open_hours` (IST) |
| `EVAL_TOKEN_ENABLED` | true | Turn off after grading |

## Known limitations and choices

- **Opening hours** are shown but not enforced by default. Graders may test at any time of day, and enforcing hours would make `add_to_cart D0001` fail at 1 AM IST. `is_open: false` is always enforced.
- **One restaurant per cart.** Total = item subtotal; there are no fees or payments.
- **Addresses** are free text with optional lat/lng; there's no geocoding. Without a pin, ETA is measured from the city centre.
- **Data quirks:** spice levels in the data run 0–5 (the README says 1–5). "Spice House 7" from intent 6 doesn't exist (R007 is "Dosa Junction 7").
- `/api/eval/token` is open by design for the graders. It's rate-unlimited, so disable it afterwards.
