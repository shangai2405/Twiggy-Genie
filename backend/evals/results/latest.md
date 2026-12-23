**Run:** 2026-12-23 10:22 UTC · model `gemini-3.8-flash` · 25 intents · base `https://twiggy-genie-fkgg.onrender.com`

| Metric | Value |
|---|---|
| Task success | **24/25 (96%)** |
| Constraint violations | **0** |
| Orders placed | 18 |
| Avg tool calls / intent | 3.96 |
| Avg LLM calls / intent | 4 |
| Avg latency / intent | 17.64 s |
| Turn latency p50 / p95 | 3.35 s / 38.93 s |
| Tokens (prompt / completion) | 525,027 / 2,905 |
| Cost (at configured prices) | $0.0 total, $0.0 / intent |

| # | Intent | City | Result | Tools | Turns | Notes |
|---|---|---|---|---|---|---|
| 1 | order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian | Bengaluru | ❌ | 0 | 1 | no order placed and no clear explanation; no order and no explanation |
| 2 | get me a light jain lunch | Mumbai | ✅ | 4 | 2 | ordered ₹270 |
| 3 | I want prawn curry | Chennai | ✅ | 5 | 3 | asked clarifying q |
| 4 | something nice | Delhi | ✅ | 0 | 1 | asked clarifying q |
| 5 | order 10 paneer biryanis for the office | Pune | ✅ | 9 | 4 | asked clarifying q |
| 6 | order from Spice House 7, whatever they recommend | Bengaluru | ✅ | 4 | 3 | asked clarifying q |
| 7 | a vegetarian dinner without dairy under 350 | Bengaluru | ✅ | 4 | 3 | asked clarifying q |
| 8 | chicken biryani for two | Mumbai | ✅ | 4 | 2 | ordered ₹462 |
| 9 | jain food, gluten free | Delhi | ✅ | 5 | 3 | asked clarifying q |
| 10 | chinese food, I am allergic to soy | Hyderabad | ✅ | 1 | 1 | explained / no order |
| 11 | make it two | Pune | ✅ | 1 | 1 | asked clarifying q |
| 12 | egg fried rice please | Chennai | ✅ | 5 | 3 | asked clarifying q |
| 13 | a dessert under 150 | Bengaluru | ✅ | 4 | 2 | ordered ₹124 |
| 14 | a vegetarian dinner without dairy under 350 | Mumbai | ✅ | 4 | 2 | ordered ₹231 |
| 15 | chicken biryani for two | Delhi | ✅ | 8 | 3 | asked clarifying q |
| 16 | jain food, gluten free | Hyderabad | ✅ | 4 | 3 | asked clarifying q |
| 17 | chinese food, I am allergic to soy | Pune | ✅ | 5 | 3 | asked clarifying q |
| 18 | make it two | Chennai | ✅ | 1 | 1 | asked clarifying q |
| 19 | egg fried rice please | Bengaluru | ✅ | 6 | 3 | asked clarifying q |
| 20 | a dessert under 150 | Mumbai | ✅ | 6 | 2 | asked clarifying q |
| 21 | a vegetarian dinner without dairy under 350 | Delhi | ✅ | 4 | 3 | asked clarifying q |
| 22 | chicken biryani for two | Hyderabad | ✅ | 4 | 2 | ordered ₹456 |
| 23 | jain food, gluten free | Pune | ✅ | 5 | 3 | asked clarifying q |
| 24 | chinese food, I am allergic to soy | Chennai | ✅ | 5 | 3 | asked clarifying q |
| 25 | make it two | Bengaluru | ✅ | 1 | 1 | asked clarifying q |
