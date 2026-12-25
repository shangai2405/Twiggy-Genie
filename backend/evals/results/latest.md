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
