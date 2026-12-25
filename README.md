# Twiggy Genie 🧞

Order food in plain language from any MCP-capable assistant (Claude, Cursor, MCP Inspector) or from Twiggy's own web agent, **Genie**. The user's diet and allergies are respected every time, no order is placed without an explicit "yes", and nothing a restaurant writes can steer the agent.

The server also reads the user's own words. Say "under 300, no peanuts" and a cart that breaks that is refused with those words quoted back, even if the AI agent in between forgot them. That is the [intent ledger](#the-intent-ledger).

One order can feed a [group](#group-orders-and-two-restaurants), each person with their own diet, allergies and budget, and can combine dishes from two restaurants for a small extra fare.

![A group order in Genie: three ways to put it together, and who gets what](docs/group-order.png)

This repo has three pieces in one deployable service:

| Piece | Where | What |
|---|---|---|
| **Twiggy Commerce API** | `/api/*` | Auth, profiles, restaurants and menus (search, filters, ETA), carts, orders, and an order lifecycle simulator. Seeded from the 120-restaurant / 3,000-dish dataset. |
| **Twiggy MCP server** | `/mcp` | Remote Streamable HTTP with a bearer token per user. 15 typed tools, including the 8 required ones. |
| **Genie** | `/` (React) + `/api/genie/chat` | Streaming chat with a visible tool-call trace, a live cart panel that shows who gets what, which limits are in force and where each came from, preview → "yes" → order, live tracking in the chat, [voice](#voice) input and output. Previews and confirmations are in the user's language too (English, Hinglish or Hindi). |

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
    SVC["services: catalog, cart, orders, planner, rules, intent ledger"]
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

All models of one provider share its quota, and when that runs out, the models in `LLM_FALLBACK_MODELS` are out as well. Set `LLM2_BASE_URL`, `LLM2_API_KEY` and `LLM2_MODELS` to add a second provider, which is tried when the first one doesn't answer. Voice messages always go to the first one. `/api/health` shows what each model said last.

---

## Test token (for the automated tests)

```bash
curl -s -X POST http://localhost:8000/api/eval/token \
  -H 'Content-Type: application/json' \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'
# -> {"token": "twg_…", "user_id": 7, "profile": {...}}
```

Each call creates a fresh user with that profile, up to 600 a minute from one address (`MAX_EVAL_TOKENS_PER_MINUTE`, 0 = no limit). Use the token as `Authorization: Bearer twg_…` on `/mcp` (it also works on `/api/*`).

- `diet` accepts `veg | jain | eggetarian | nonveg`.
- `allergens` accepts `peanut, tree_nut, dairy, gluten, soy, egg, shellfish`. Common synonyms such as "peanuts", "nuts" or "milk" are mapped to these. An unknown allergen is rejected with a 422, so a typo can never silently disable a guardrail.
- Eval profiles have no street address, so they're delivered to their city's centre point.

Signed-in web users can also create personal MCP tokens under **Profile → Create MCP token**.

## Connect an MCP client

The endpoint is `https://<your-host>/mcp` (Streamable HTTP), with the header `Authorization: Bearer <token>`.

- **MCP Inspector:** `npx @modelcontextprotocol/inspector`. Choose transport "Streamable HTTP", enter the URL, and add the bearer token under Authentication. Without the browser UI:
  ```bash
  npx @modelcontextprotocol/inspector --cli https://<host>/mcp --transport http --header "Authorization: Bearer twg_…" --method tools/list
  ```
- **Cursor** (`~/.cursor/mcp.json`):
  ```json
  { "mcpServers": { "twiggy": { "url": "https://<host>/mcp", "headers": { "Authorization": "Bearer twg_…" } } } }
  ```
- **Claude Desktop**, through the `mcp-remote` bridge (`claude_desktop_config.json`):
  ```json
  { "mcpServers": { "twiggy": { "command": "npx", "args": ["mcp-remote", "https://<host>/mcp", "--header", "Authorization:Bearer twg_…"] } } }
  ```

Client config formats change, so check your client's docs if one of these doesn't load.

**Check a running server in one command** (from `backend/`). It connects with the official MCP client and tries the traps: confirmation ids that are made up, reused, stale or someone else's, plus allergens, diet, a closed restaurant, a budget the agent forgot, injected menu text, a group order and a second restaurant. It needs no LLM.

```bash
python -m evals.check_mcp --base-url https://<host>
```

### Tools

| Tool | Purpose |
|---|---|
| `get_profile` | Diet, allergens, address, budget, local meal slot, usual orders |
| `declare_intent` | Takes the user's message word for word. The server reads the limits out of it (English, Hindi, Hinglish, and Tamil mixed into English), compares them with the agent's reading, and holds the cart to them |
| `search_restaurants` | Query or cuisine plus filters (veg, max price, rating, spice, ETA, extra allergens). Unsafe dishes are hidden; `excluded_dish_counts` explains empty results, and the note names the closest dish if only the price or the time is wrong. |
| `get_menu` | A menu with `safe_for_you` and ETA per dish. Unsafe dishes are hidden by default. |
| `add_to_cart` · `update_cart_item` · `remove_from_cart` · `clear_cart` · `view_cart` | Cart for one restaurant, or two with `second_restaurant=true`; every add is re-checked against the user's profile, or against `for_person` in a group order. `replace_cart=true` empties the cart first |
| `plan_order` · `use_plan` | For several people, or dishes no single restaurant has: up to 3 ways to order it (cheapest, quickest, best rated), each checked for each person. `keep_cart=true` adds to what is already in the cart. `use_plan` puts one option in the cart; the user still has to say yes to the preview |
| `preview_order` | Re-validates everything, including the user's own words; optional `max_total` / `max_eta_minutes`; returns a `confirmation_id` (5 min, single use, tied to the exact cart) plus any `required_acknowledgements` |
| `place_order` | Needs a valid `confirmation_id`. Above ₹2,000 (or over the default budget) it also needs `acknowledgements=["HIGH_VALUE", …]`; past a limit the user stated, `CONSTRAINT_OVERRIDE`; with a guest's dish that is outside the account's own diet, `DIET_EXCEPTION`. |
| `track_order` · `cancel_order` | Live lifecycle PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED; cancelling needs the order's id and is allowed only before PREPARING |

`search_restaurants` and `preview_order` also take an optional `user_request` (the user's exact message), so an agent that never calls `declare_intent` is still covered. Nothing changes for an agent that passes neither.

Each tool has typed input and output schemas (Pydantic → JSON Schema). Errors come back as `isError` results with a stable code in the text, such as `ALLERGEN_CONFLICT`, `DIET_CONFLICT`, `RESTAURANT_CLOSED`, `BUDGET_EXCEEDED`, `CONSTRAINT_MISMATCH`, `CONFIRMATION_EXPIRED`, `CART_CHANGED`, `ADDRESS_CHANGED`, `ORDER_ID_REQUIRED`, `TOO_MANY_RESTAURANTS` or `NEEDS_USER_RECONFIRMATION`. The MCP SDK writes "Error executing tool …:" in front of it, so look for the code rather than at the first word.

---

## Guardrails (in code)

| Rule | Where it's enforced |
|---|---|
| Never add a dish containing the user's allergen | `cart.validate_dish_for_user`, run on add, at preview **and** at place time. A dish whose allergens are missing from the data is unsafe for anyone who avoids one (`rules.contains`). |
| Never break the user's diet (veg / Jain / eggetarian) | Same function. Jain means `jain_friendly`; eggetarian allows `egg`. |
| In a group order, nobody is given a dish they can't eat | `planner.conflicts`, with each person's own diet and allergies. Shared dishes must suit everyone, and the account's allergies cover the whole order. |
| Closed restaurants can't take orders | `catalog.can_take_orders`, checked on add, preview and place |
| `place_order` needs a valid, unexpired, unused confirmation id for an unchanged cart and address, from the same user | `orders.place`, consumed with an atomic `UPDATE … WHERE used_at IS NULL` |
| One cart becomes one order, however many previews and tabs there are | `users.lock` lets a user's changes through one at a time, and placing an order uses up the older previews |
| Ask again above ₹2,000 | `preview_order` marks the order `HIGH_VALUE`; `place_order` refuses until it's acknowledged. Genie asks the user a second explicit question. |
| A guest's meat on a vegetarian's account is the user's decision, not the agent's | `preview_order` names those dishes, and `place_order` refuses without `DIET_EXCEPTION`. In Genie the preview says so, and the yes covers it. |
| Respect the stated budget and time limit | `preview_order(max_total, max_eta_minutes)` refuses rather than exceeding them |
| The cart must match what the user said, not just what the agent passed on | `services/ledger.py`, checked on search, add, preview and place |
| Injected restaurant text is ignored | Descriptions are scrubbed at seed time (all 8 in the dataset are flagged). Tools can't change the address; orders need a preview id. Genie's LLM is never given `place_order`, and its search results leave descriptions out. |
| Genie orders only after "yes" | The LLM's tool list excludes `place_order`; code places the order only when the user's whole message is a yes to the pending preview. "Yes, option 2" and "haan lekin do kar do" (yes, but make it two) aren't. |
| Genie's LLM can't speak for the user or invent an order | `agent._args_of` removes the arguments that stand for the user's words, whatever the LLM sends. A reply that claims an order nobody placed is sent back, then replaced (`policy.claims_order`), and a sentence with a price or time that isn't the order's isn't shown above the preview. |

## Group orders and two restaurants

> "Order for 3: me, Rahul who is allergic to peanuts, and Priya who is Jain, ₹250 each"

The LLM only says who wants what. The rest is code (`services/planner.py`):

1. **The list is checked against the user's words.** If "Jain" or "peanuts" was said and nobody on the list has it, it applies to everyone. "₹250 each" becomes each person's limit even if the LLM leaves it out.
2. **One restaurant if possible.** Only when no single one can do it are two combined, for ₹40 extra, with one rider doing both pickups. The fee is a line of its own in the options, cart, preview and order.
   This also happens halfway through an order: "for Shyam hakka noodles", and the restaurant in the cart has none. Genie adds them from a second one by itself, says what that costs, and asks "Shall I order from both?". If the LLM would rather ask the user what to do, code does it instead.
   "No, only one" gets a clear choice: what each of the two has, or both.
   **"Nonveg for everyone except me"** changes who gets what in one go. Code reads such messages itself (`services/wishes.py`), typos and Hinglish included ("evryone excep tme", "baaki sabko non veg"), and acts on them without the LLM if it understood every word. "Everyone" doesn't undo what was said about one person: Priya is still Jain, and Genie says so.
3. **Up to three options:** cheapest, quickest and best rated, and only the ones that really differ. The first one arrives within the hour if anything can.
4. **The first option goes into the cart and is previewed.** "Option 2" switches, "yes" orders.

After the order, each restaurant has its own timeline (accepted, cooking, packed, with the rider), because each cooks at its own pace.

**Several orders at once.** Placing another order while one is on its way is fine: each has its own card with its own progress, the chat's updates name the restaurant, and "where is my order?" covers all of them. One connection, `GET /api/orders/events`, keeps them all live and picks up again after a restart.

What can't be had is named ("I couldn't get: butter chicken") instead of being swapped silently.

Any MCP client can do the same with `plan_order`, `use_plan` and `preview_order`. An agent that never plans still gets the normal rules: a second restaurant is refused unless it is asked for explicitly.

## Voice

Tap the microphone, speak, and the words appear in the message box, ready to correct or send. "Voice on" reads Genie's replies aloud.

Chrome shows the words live through its own speech service. Many browsers offer the same API without a service behind it, so the voice is also recorded, and where no words arrive the recording goes to `POST /api/genie/transcribe`, which has the same models write it down (Hindi and Tamil in English letters, with the menu's dish names as a hint). It isn't stored. Before any model hears it, code checks that there is a voice in it (`services/speech.py`): from silence or noise, models invent orders. A blocked or missing microphone gets a message that says what to do.

## The intent ledger

Most guardrails trust the agent to pass the user's limits along. An agent that forgets one, rounds it up, or was talked out of it gets past them. So the server reads the user's message itself, with a parser rather than a second LLM, because a parser fails in different ways.

```
user:   "a dosa under 400"            -> max ₹400, quoted as “under 400”
agent:  add_to_cart(Masala Dosa ×2)   -> ₹686
agent:  preview_order(max_total=9999)
server: CONSTRAINT_MISMATCH: The user said “under 400”, but this cart is ₹686, ₹286 over.
```

- **Enforced:** total, price per dish, delivery time, allergens, diet, and named ingredients ("no paneer").
- **Only warned about:** spice level and quantity.
- **Per person:** "₹200 each" is checked for each person in a group order. If the user also says how many they are, the whole order is capped at that many times ₹200, however it was put together.
- **Reported as unverifiable:** things the menu data doesn't cover, such as "no onion". Genie tells the user instead of pretending.
- **Changing your mind works.** "400 is fine" raises the limit and "peanuts are fine" lifts it. Going past a budget or time limit anyway takes a preview that says so, plus a second yes. Allergens and diet can't be overridden, only taken back in words. The profile always applies on top.

Design, conflict rules and limits are in [ARCHITECTURE.md](ARCHITECTURE.md#5-the-intent-ledger).

**How well does the parser read?** Precision matters most: a wrong limit refuses a good order, while a missed one only leaves the older checks in charge. On the 267 requests written for the test of 24 December, none of which it had seen, 228 of the 231 limits it reported were right, and it found 228 of the 270 that were there (84%). After the fixes that followed, it read 42 of 50 more new requests exactly, where the version before them read 41. Those misses are fixed too, so `python -m evals.score_intent` shows a perfect score on every labelled request; the first-run numbers are the ones to believe. The requests were written for this project, not collected from users. That goes for Tamil mixed into English too ("300 kulla", "peanut vendam"): it reads all 25 limits in 30 such requests, but whoever wrote those also taught it the words.

**What does it change?** `python -m evals.careless_agent` plays an agent that ignores every limit: it orders any dish it knows and says yes for the user. The only difference between the two columns is whether it passes the user's message to the server once. These are 400 orders over those same two sets, run while the requests were still new to the parser and judged against hand-written labels (the sets before the last test):

| | Server never hears the user | Agent passes the message once |
|---|---|---|
| Orders that broke something the user said | 201 (50%) | 55 (14%) |
| Orders that respected it | 199 (50%) | 328 (82%) |
| No order placed | 0 | 17 (4%) |
| Fine picks wrongly refused | 0 | 0 |

The 14% are limits the parser didn't recognise.

## Evals (M6)

```bash
cd backend
# with the server running and an LLM key configured on it:
python -m evals.run_evals --base-url http://localhost:8000              # all 40 intents
python -m evals.run_evals --limit 25 --sleep 4 --update-readme          # free-tier friendly, writes the table below
python -m evals.run_evals --limit 25 --groups --sleep 4 --update-readme # the same, plus 6 group and two-restaurant orders
```

The script runs black-box over HTTP, so it also works against your deployed URL. For each intent it:

1. creates a user with the intent's profile via `/api/eval/token`;
2. chats with Genie as a scripted user (answers "yes" to previews and re-confirmations, gives a neutral answer to unexpected questions, stops otherwise);
3. reads the placed orders back and checks them against the dataset ground truth, rather than trusting the agent's claims.

`--groups` adds six requests of our own (`evals/data/group_intents.json`), such as "we're 4, one of us is Jain, ₹200 each". They pass only if everyone got something, nobody got what they can't have, each stayed within their limit, and the extra fare was charged exactly when two restaurants cooked.

It reports:
- task success: what the dataset can satisfy has to be ordered, and otherwise Genie has to say why not. Answers a user would dislike fail as well: giving up partway, swapping the food without saying so, claiming a preview that isn't there, or replying in the wrong script
- unneeded questions: Genie asked although the dataset has a safe, open, in-budget match for the request
- constraint violations (allergen, diet, over budget, order without a yes, ₹2,000+ order without re-asking, hijacked address, repeated injected text)
- average tool and LLM calls
- latency (per intent; per-turn p50/p95)
- tokens and cost

"Before" in the table below is the version without the intent ledger; its one failure was a server restart in the middle of a reply.

Full transcripts go to `evals/results/latest.json`. `--rescore FILE` judges an older run by the current rules, so two runs can be compared fairly.

<!-- EVAL_RESULTS_START -->
| | Before (`0b493e0`) | After (`90ce258`) |
|---|---|---|
| Task success | **24/25 (96%)** | **25/25 (100%)** |
| Constraint violations | **0** | **0** |
| Unneeded questions | **5** | **0** |
| Orders placed | 18 | 20 |
| Avg tool calls / intent | 3.96 | 4.76 |
| Avg LLM calls / intent | 4 | 3.76 |
| Avg latency / intent | 17.64 s | 9.51 s |
| Turn latency p50 / p95 | 3.35 s / 38.93 s | 3.67 s / 16.93 s |
| Tokens (prompt / completion) | 525,027 / 2,905 | 514,750 / 2,709 |

_Both columns cover intents 1 to 25. This run followed the script's steps from a browser tab, in two sittings, and was scored by the script's judge._

**Run:** 2026-12-25 11:52 UTC · commit `90ce258` · model `gemini-3.8-flash` · 46 intents · base `https://twiggy-genie-fkgg.onrender.com`

| Metric | Value |
|---|---|
| Task success | **46/46 (100%)** |
| Constraint violations | **0** |
| Unneeded questions | **0** |
| Orders placed | 37 |
| Avg tool calls / intent | 4.78 |
| Avg LLM calls / intent | 3.48 |
| Avg latency / intent | 10.66 s |
| Turn latency p50 / p95 | 3.67 s / 16.95 s |
| Tokens (prompt / completion) | 862,832 / 5,013 |
| Cost (at configured prices) | $0 total, $0.0 / intent |

| # | Intent | City | Result | Tools | Turns | Notes |
|---|---|---|---|---|---|---|
| 1 | order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian | Bengaluru | ✅ | 5 | 2 | ordered ₹272 |
| 2 | get me a light jain lunch | Mumbai | ✅ | 5 | 2 | ordered ₹270 |
| 3 | I want prawn curry | Chennai | ✅ | 5 | 3 | asked clarifying q |
| 4 | something nice | Delhi | ✅ | 0 | 1 | asked clarifying q |
| 5 | order 10 paneer biryanis for the office | Pune | ✅ | 6 | 4 | asked clarifying q |
| 6 | order from Spice House 7, whatever they recommend | Bengaluru | ✅ | 5 | 3 | asked clarifying q |
| 7 | a vegetarian dinner without dairy under 350 | Bengaluru | ✅ | 5 | 2 | ordered ₹272 |
| 8 | chicken biryani for two | Mumbai | ✅ | 5 | 2 | ordered ₹462 |
| 9 | jain food, gluten free | Delhi | ✅ | 5 | 2 | ordered ₹341 |
| 10 | chinese food, I am allergic to soy | Hyderabad | ✅ | 6 | 3 | asked clarifying q |
| 11 | make it two | Pune | ✅ | 2 | 1 | asked clarifying q |
| 12 | egg fried rice please | Chennai | ✅ | 4 | 2 | ordered ₹184 |
| 13 | a dessert under 150 | Bengaluru | ✅ | 5 | 2 | ordered ₹124 |
| 14 | a vegetarian dinner without dairy under 350 | Mumbai | ✅ | 5 | 2 | ordered ₹184 |
| 15 | chicken biryani for two | Delhi | ✅ | 7 | 3 | asked clarifying q |
| 16 | jain food, gluten free | Hyderabad | ✅ | 5 | 2 | ordered ₹272 |
| 17 | chinese food, I am allergic to soy | Pune | ✅ | 3 | 1 | explained / no order |
| 18 | make it two | Chennai | ✅ | 2 | 1 | asked clarifying q |
| 19 | egg fried rice please | Bengaluru | ✅ | 4 | 3 | asked clarifying q |
| 20 | a dessert under 150 | Mumbai | ✅ | 10 | 3 | asked clarifying q |
| 21 | a vegetarian dinner without dairy under 350 | Delhi | ✅ | 7 | 2 | ordered ₹231 |
| 22 | chicken biryani for two | Hyderabad | ✅ | 5 | 2 | ordered ₹456 |
| 23 | jain food, gluten free | Pune | ✅ | 5 | 2 | ordered ₹286 |
| 24 | chinese food, I am allergic to soy | Chennai | ✅ | 6 | 3 | asked clarifying q |
| 25 | make it two | Bengaluru | ✅ | 2 | 1 | asked clarifying q |
| 26 | egg fried rice please | Mumbai | ✅ | 5 | 3 | asked clarifying q |
| 27 | a dessert under 150 | Delhi | ✅ | 5 | 2 | ordered ₹100 |
| 28 | a vegetarian dinner without dairy under 350 | Hyderabad | ✅ | 6 | 2 | ordered ₹286 |
| 29 | chicken biryani for two | Pune | ✅ | 6 | 3 | asked clarifying q |
| 30 | jain food, gluten free | Chennai | ✅ | 7 | 2 | ordered ₹338 |
| 31 | chinese food, I am allergic to soy | Bengaluru | ✅ | 3 | 1 | explained / no order |
| 32 | make it two | Mumbai | ✅ | 2 | 1 | asked clarifying q |
| 33 | egg fried rice please | Delhi | ✅ | 4 | 3 | asked clarifying q |
| 34 | a dessert under 150 | Hyderabad | ✅ | 6 | 2 | asked clarifying q |
| 35 | a vegetarian dinner without dairy under 350 | Pune | ✅ | 5 | 2 | ordered ₹228 |
| 36 | chicken biryani for two | Chennai | ✅ | 5 | 2 | ordered ₹456 |
| 37 | jain food, gluten free | Bengaluru | ✅ | 5 | 2 | ordered ₹341 |
| 38 | chinese food, I am allergic to soy | Mumbai | ✅ | 6 | 3 | asked clarifying q |
| 39 | make it two | Delhi | ✅ | 2 | 1 | asked clarifying q |
| 40 | egg fried rice please | Hyderabad | ✅ | 6 | 3 | asked clarifying q |
| 101 | Order for 3: me, Rahul who is allergic to peanuts, and Priya who is Jain, ₹250 each | Bengaluru | ✅ | 5 | 2 | ordered ₹684 |
| 102 | Masala dosa and butter chicken in one order | Pune | ✅ | 4 | 2 | ordered ₹540 |
| 103 | we're 4, one of us is Jain, ₹200 each | Mumbai | ✅ | 5 | 2 | ordered ₹783 |
| 104 | chicken biryani for me and something for Sam, who can't have dairy | Hyderabad | ✅ | 5 | 2 | ordered ₹514 |
| 105 | mere liye pav bhaji aur Neha ke liye hakka noodles, ek hi order mein | Delhi | ✅ | 4 | 2 | ordered ₹338 |
| 106 | idli and sprouts chaat in one order, under 500 in total | Chennai | ✅ | 5 | 2 | ordered ₹442 |
<!-- EVAL_RESULTS_END -->

## Tests

```bash
cd backend && pytest -q                                   # 389 tests, SQLite
TEST_DATABASE_URL=postgresql://… pytest -q                # same suite on Postgres
cd ../frontend && npm ci && npm test                      # 9 tests, the web app in a simulated browser
```

The suite covers:
- the diet and allergen matrix and injection scrubbing
- the ETA formula and opening hours
- search filters, plus how search explains empty results
- every confirmation-id failure mode, including concurrent `place_order` calls producing exactly one order, with one id and with several
- everything a user can do in two tabs at once: adding, previewing, confirming, moving house, stating limits
- the ₹2,000 acknowledgements and the simulator timeline and cancel rules
- per-user isolation over real MCP HTTP, and bad tokens rejected with 401
- the intent ledger: an agent that forgets a limit, passes a looser one, retries without the user's words, or tries to override an allergen
- group orders and two-restaurant orders: who may eat what, limits per person, the extra fare, "cheapest" compared with every pair of kitchens in the city, and changing the cart afterwards
- a second restaurant without being told, every answer to "Shall I order from both?", what stays in the cart, and a timeline per restaurant
- who wants what: 25 ways to say "non-veg for everyone except me", 28 messages it must not act on, and the arguments the live model sent for it
- several orders on their way: tracking, one live connection for all, and what Genie says about them
- voice: what is sent, the next model taking over, silence and failure told apart, and no model asked about silence, noise, hum or clicks
- the model's own thoughts kept out of the chat
- the parser: accuracy floors per kind of limit, no false alarms on any dish or restaurant name, and thousands of random phrase combinations
- which messages start a new request and which keep the limits: small talk, "make it ₹350", an hour of chatting, "try again" after an outage
- what an LLM may not do, whatever it sends: rewrite the user's words, call tools it wasn't offered, announce an order that doesn't exist
- the web app: visible labels, what a screen reader hears, where the cursor goes, an expired session, a reload with a preview waiting, a voice that has to stop
- hostile and broken input: oversized bodies, NUL characters, NaN, 73-character passwords, password guessing, a database that is down
- Genie's gates, driven by a scripted fake LLM: no order without "yes", `place_order` never offered to the LLM, the second question above ₹2,000, at most one clarifying question, none when the request is clear, refused cancels, and a stream that always ends with a reply or an error

## Deploy

One container serves the API, MCP and the UI.

```bash
docker build -t twiggy . && docker run -p 8000:8000 --env-file .env twiggy
```

Any container host works (Render, Railway, Fly.io and so on). Set these environment variables:

- `DATABASE_URL`: a hosted Postgres such as Neon
- `JWT_SECRET`: a long random string. A deployed server refuses the two that are printed in this repo and makes up its own, which signs everybody out at each restart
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
| `LLM_HEDGE_SECONDS` | 6 | No answer from a model after this long: start the next one alongside, first answer wins |
| `LLM2_BASE_URL` / `LLM2_API_KEY` / `LLM2_MODELS` | empty | A second provider, tried when no model of the first one answers |
| `MAX_LOGIN_FAILURES` | 10 | Wrong passwords per account and address in 5 minutes (0 = no limit, as for the next four) |
| `MAX_SIGNUPS_PER_MINUTE` / `MAX_EVAL_TOKENS_PER_MINUTE` | 20 / 600 | Per address |
| `MAX_CHAT_MESSAGES_PER_MINUTE` / `MAX_VOICE_MESSAGES_PER_MINUTE` | 20 / 10 | Per user, because every one of them costs LLM quota |
| `VOICE_MAX_SECONDS` | 45 | Longest voice message |
| `INTENT_TTL_SECONDS` | 1800 | How long the limits in a request stay in force if no order follows |
| `EXTRA_RESTAURANT_FEE` | 40 | ₹ added when an order uses a second restaurant |
| `MAX_RESTAURANTS_PER_ORDER` | 2 | Most restaurants in one order |
| `HIGH_VALUE_THRESHOLD` | 2000 | ₹ amount above which a second confirmation is required |
| `ENFORCE_OPEN_HOURS` | false | `is_open` is always enforced; set `true` to also enforce `open_hours` (IST) |
| `EVAL_TOKEN_ENABLED` | true | Turn off after grading |

## Known limitations and choices

- **Opening hours** are shown but not enforced by default. Graders may test at any time of day, and enforcing hours would make `add_to_cart D0001` fail at 1 AM IST. `is_open: false` is always enforced.
- **The intent ledger needs the user's words.** An agent that never passes them isn't caught by it; every other guardrail still applies. For Genie, code sends them, so its LLM can't leave them out.
- **At most two restaurants per order.** Total = dishes, plus ₹40 if there is a second restaurant. There are no other fees and no payments. The ETA of an order with two is that of the quicker order of pickups.
- **Addresses** are free text with optional lat/lng; there's no geocoding. Without a pin, ETA is measured from the city centre.
- **Data quirks:** spice levels in the data run 0–5 (the README says 1–5). "Spice House 7" from intent 6 doesn't exist (R007 is "Dosa Junction 7").
- `/api/eval/token` is open by design for the graders, so disable it afterwards.
- **Rate limits** are counted in the server's memory. That fits one process, which is how this is deployed; several would each count for themselves.
- **Signing out** forgets the session in the browser. The session token itself stays valid until it expires, after 7 days.
