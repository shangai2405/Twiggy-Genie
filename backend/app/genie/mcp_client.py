"""Genie talks to Twiggy exactly like Claude Desktop would: over MCP
(Streamable HTTP) with a bearer token scoped to one user."""
import json
from typing import Any

import httpx2
from mcp import Client

from app import security
from app.config import get_settings

# Tools the LLM may never call directly. Placing an order happens in code, only after the user says "yes" to
# a preview, and the user's words are sent by code, so the LLM can't reword them (see agent.py).
HIDDEN_FROM_LLM = {"place_order", "declare_intent", "use_plan"}
HIDDEN_PARAMS = {"user_request", "override_constraints"}


class _Bearer(httpx2.Auth):
    def __init__(self, token: str):
        self.token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        yield request


def _simplify_schema(schema: Any, defs: dict | None = None) -> Any:
    """Make JSON Schema palatable to every provider: inline $refs, turn
    Optional[X] (anyOf X|null) into X, drop titles/defaults that some
    OpenAI-compatible endpoints reject."""
    if isinstance(schema, dict):
        defs = defs if defs is not None else schema.get("$defs", {})
        if "$ref" in schema:
            name = schema["$ref"].split("/")[-1]
            return _simplify_schema(defs.get(name, {}), defs)
        if "anyOf" in schema:
            non_null = [s for s in schema["anyOf"] if s.get("type") != "null"]
            base = _simplify_schema(non_null[0], defs) if non_null else {"type": "string"}
            if "description" in schema:
                base = {**base, "description": schema["description"]}
            return base
        out = {}
        for k, v in schema.items():
            if k in ("title", "default", "$defs", "additionalProperties", "$schema"):
                continue
            out[k] = _simplify_schema(v, defs)
        return out
    if isinstance(schema, list):
        return [_simplify_schema(s, defs) for s in schema]
    return schema


class TwiggyMCP:
    def __init__(self, user_id: int, url: str | None = None, token: str | None = None):
        self.url = url or get_settings().genie_mcp_endpoint
        self.token = token or security.create_jwt(user_id, audience="twiggy-mcp", ttl_minutes=15)
        self._client: Client | None = None
        self.tools: list = []

    async def __aenter__(self) -> "TwiggyMCP":
        self._client = Client(self.url, auth=_Bearer(self.token))
        await self._client.__aenter__()
        self.tools = (await self._client.list_tools()).tools
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client:
            await self._client.__aexit__(*exc)

    def openai_tools(self) -> list[dict]:
        out = []
        for t in self.tools:
            if t.name in HIDDEN_FROM_LLM:
                continue
            params = _simplify_schema(t.input_schema or {"type": "object", "properties": {}})
            params.setdefault("type", "object")
            params["properties"] = {k: v for k, v in params.get("properties", {}).items() if k not in HIDDEN_PARAMS}
            out.append({"type": "function", "function": {"name": t.name, "description": (t.description or "")[:1000], "parameters": params}})
        return out

    async def call(self, name: str, args: dict) -> tuple[bool, Any]:
        """Returns (ok, structured data or error text)."""
        assert self._client is not None
        result = await self._client.call_tool(name, args)
        if result.is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content).strip()
            return False, text.replace(f"Error executing tool {name}: ", "")
        if result.structured_content is not None:
            return True, result.structured_content
        text = " ".join(getattr(c, "text", "") for c in result.content)
        try:
            return True, json.loads(text)
        except ValueError:
            return True, text
