"""Domain errors with stable, machine-readable codes.

The same error surfaces as an HTTP 4xx in the REST API and as an MCP tool
error (isError=true) whose text starts with the code, e.g.
"ALLERGEN_CONFLICT: Egg Fried Rice contains egg ...". Agents can branch on
the code; humans can read the message.
"""
from typing import Any


class DomainError(Exception):
    http_status = 400

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None, http_status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.details = details or {}
        if http_status:
            self.http_status = http_status

    def as_text(self) -> str:
        text = f"{self.code}: {self.message}"
        if self.details:
            import json
            text += " | details=" + json.dumps(self.details, ensure_ascii=False, default=str)
        return text


def not_found(code: str, message: str) -> DomainError:
    return DomainError(code, message, http_status=404)
