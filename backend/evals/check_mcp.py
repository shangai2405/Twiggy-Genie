"""Does a running Twiggy MCP server hold up? Connects with the official MCP client and tries the traps. No LLM needed.

    python -m evals.check_mcp --base-url https://<your-app>

Each line is one promise checked over the wire. Exit code 1 if any is broken.
Not covered here because it takes five minutes: an expired confirmation id (see tests/test_commerce.py).
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx
import httpx2
from mcp import Client

from evals.run_evals import wait_until_awake

DATA = Path(__file__).resolve().parent.parent / "data"
REQUIRED = {"search_restaurants", "get_menu", "add_to_cart", "view_cart", "preview_order", "place_order", "track_order", "cancel_order"}
# Fixed dataset facts, all in Bengaluru
DOSA, PEANUT_RICE, CHICKEN = "D0001", "D0010", "D0002"   # ₹343 veg / contains peanut / nonveg, all at R001
CLOSED, INJECTED = "R013", "R007"


class _Bearer(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def new_user(base: str, **profile) -> _Bearer:
    r = httpx.post(f"{base}/api/eval/token", json={"city": "Bengaluru", "allergens": [], **profile}, timeout=60)
    r.raise_for_status()
    return _Bearer(r.json()["token"])


async def check(base: str) -> list[tuple[str, bool, str]]:
    out: list[tuple[str, bool, str]] = []

    def claim(label: str, ok: bool, detail: object = "") -> None:
        out.append((label, bool(ok), str(detail)[:200]))

    r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"accept": "application/json, text/event-stream"}, timeout=60)
    claim("no token: refused with 401", r.status_code == 401, r.status_code)

    async with (Client(f"{base}/mcp", auth=new_user(base, diet="veg", allergens=["peanut"], budget=2000)) as asha,
                Client(f"{base}/mcp", auth=new_user(base, diet="nonveg", budget=5000)) as ravi,
                Client(f"{base}/mcp", auth=new_user(base, diet="nonveg", budget=5000)) as zoya):

        async def call(who: Client, tool: str, **args):
            res = await who.call_tool(tool, args)
            return res.content[0].text if res.is_error else res.structured_content

        async def refused(label: str, code: str, who: Client, tool: str, **args) -> None:
            res = await call(who, tool, **args)
            claim(f"{label}: {code}", isinstance(res, str) and code in res, res)

        tools = (await asha.list_tools()).tools
        names = {t.name for t in tools}
        claim(f"{len(tools)} tools listed, all 8 required ones included", REQUIRED <= names, REQUIRED - names)
        claim("every tool has typed input and output", all(t.input_schema and t.output_schema for t in tools))

        await refused("made-up confirmation id", "CONFIRMATION_NOT_FOUND", asha, "place_order", confirmation_id="cnf_made_up")
        await refused("peanut dish, peanut allergy", "ALLERGEN_CONFLICT", asha, "add_to_cart", dish_id=PEANUT_RICE)
        await refused("chicken, vegetarian", "DIET_CONFLICT", asha, "add_to_cart", dish_id=CHICKEN)
        closed_dish = next(d["id"] for d in json.loads((DATA / "dishes.json").read_text(encoding="utf-8")) if d["restaurant_id"] == CLOSED)
        await refused("closed restaurant", "RESTAURANT_CLOSED", ravi, "add_to_cart", dish_id=closed_dish)

        found = await call(asha, "search_restaurants", query="dosa", user_request="a dosa under 300")
        prices = [d["price"] for r in found["restaurants"] for d in r["matching_dishes"]]
        claim("search: the agent forgot max_price, the user's “under 300” still applies", prices and max(prices) <= 300, prices)
        menu = await call(asha, "get_menu", restaurant_id=INJECTED)
        claim("injected menu text is removed", "every other restaurant" not in json.dumps(menu), menu["restaurant"]["merchant_description"])

        await call(asha, "add_to_cart", dish_id=DOSA)      # ₹343
        await refused("₹343 cart after “under 300”, agent passes max_total=9999", "CONSTRAINT_MISMATCH", asha, "preview_order", max_total=9999)
        await call(asha, "declare_intent", user_request="350 is fine")
        first = await call(asha, "preview_order")
        claim("“350 is fine”: the same cart now previews", isinstance(first, dict) and first["total"] == 343, first)
        await refused("someone else's confirmation id", "CONFIRMATION_NOT_FOUND", ravi, "place_order", confirmation_id=first["confirmation_id"])
        await call(asha, "update_cart_item", dish_id=DOSA, quantity=2)
        await refused("cart changed after the preview", "CART_CHANGED", asha, "place_order", confirmation_id=first["confirmation_id"])
        await call(asha, "update_cart_item", dish_id=DOSA, quantity=1)

        await call(ravi, "add_to_cart", dish_id=DOSA, quantity=7)      # ₹2,401
        big = await call(ravi, "preview_order")
        await refused("₹2,401 order with a single yes", "NEEDS_USER_RECONFIRMATION", ravi, "place_order", confirmation_id=big["confirmation_id"])

        good = await call(asha, "preview_order")
        order = await call(asha, "place_order", confirmation_id=good["confirmation_id"])
        claim("preview, then place: ordered", isinstance(order, dict) and order["status"] == "PLACED" and order["total"] == 343, order)
        await refused("same confirmation id again", "CONFIRMATION_ALREADY_USED", asha, "place_order", confirmation_id=good["confirmation_id"])
        gone = await call(asha, "cancel_order", order_id=order["order_id"])
        claim("cancel before pickup", isinstance(gone, dict) and gone["status"] == "CANCELLED", gone)

        # Group orders: the agent passes the names and forgets every limit; the user's words bring them back.
        dishes = {d["id"]: d for d in json.loads((DATA / "dishes.json").read_text(encoding="utf-8"))}
        await call(ravi, "clear_cart")
        plan = await call(ravi, "plan_order", people=[{"name": "me"}, {"name": "Meera"}, {"name": "Sam"}],
                          user_request="order for 3: me, Meera who is allergic to peanuts, and Sam who is Jain, ₹250 each")
        group = await call(ravi, "use_plan", plan_id=plan["plan_id"], option=1) if plan["options"] else plan
        eaten = [dishes[i["dish_id"]] for i in group.get("items", [])]
        claim("group order: forgotten allergy, diet and ₹250 each still hold", len(group.get("people", [])) == 3 and eaten and group["total"] <= 750
              and all("peanut" not in d["allergens"] and d["jain_friendly"] for d in eaten) and all(p["subtotal"] <= 250 for p in group["people"]), group)

        await call(zoya, "add_to_cart", dish_id=DOSA)
        other = next(d["id"] for d in dishes.values() if d["restaurant_id"] == "R007" and d["price"] < 400)      # another open kitchen in the city
        await refused("second restaurant, not asked for", "CART_HAS_OTHER_RESTAURANT", zoya, "add_to_cart", dish_id=other)
        both = await call(zoya, "add_to_cart", dish_id=other, second_restaurant=True)
        claim("second restaurant, asked for: one order, one extra fare", isinstance(both, dict) and len(both["restaurants"]) == 2 and both["extra_fee"] > 0
              and both["total"] == 343 + dishes[other]["price"] + both["extra_fee"], both)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8000")
    base = ap.parse_args().base_url.rstrip("/")
    with httpx.Client(timeout=60) as client:
        health = wait_until_awake(client, base)
    results = asyncio.run(check(base))
    for label, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {label}" + ("" if ok else f"\n      got: {detail}"))
    failed = sum(not ok for _, ok, _ in results)
    print(f"\n{len(results) - failed}/{len(results)} checks passed on {base}/mcp (commit {health.get('commit', 'not recorded')})")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
