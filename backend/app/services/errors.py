"""Domain errors with stable, machine-readable codes.

The same error surfaces as an HTTP 4xx in the REST API and as an MCP tool
error (isError=true) whose text starts with the code, e.g.
"ALLERGEN_CONFLICT: Egg Fried Rice contains egg ...". Agents can branch on
the code; humans can read the message.
"""
from typing import Any

from sqlalchemy.exc import DataError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout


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


BROKE = "Something went wrong on our side. Nothing was changed. Please try again."


def from_database(e: SQLAlchemyError) -> DomainError:
    """What a caller may know about a database error. The details, SQL included, go to the log."""
    if isinstance(e, DataError):       # too long, too large a number, or a NUL character
        return DomainError("INVALID_INPUT", "A value in this request is too long, too large, or has characters that can't be stored.", http_status=422)
    if isinstance(e, OperationalError | InterfaceError | PoolTimeout):
        return DomainError("DATABASE_UNAVAILABLE", "Twiggy can't reach its database right now. Nothing was changed. Please try again in a moment.", http_status=503)
    return DomainError("INTERNAL_ERROR", BROKE, http_status=500)


def not_found(code: str, message: str) -> DomainError:
    return DomainError(code, message, http_status=404)
