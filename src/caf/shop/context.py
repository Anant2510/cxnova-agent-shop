"""The customer behind the current request, for code that has no request object (MCP tools, A2A handlers)."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

current_customer: ContextVar[dict[str, Any] | None] = ContextVar("caf_shop_customer", default=None)
current_role: ContextVar[str] = ContextVar("caf_shop_role", default="local")   # local | admin | customer
# the person signed in (a session), when the caller is a person and not a key or the operator token
current_user: ContextVar[dict[str, Any] | None] = ContextVar("caf_shop_user", default=None)
# who is acting, as the audit log names them, and from where: {"actor": "user:rina@acme.example", "ip": "203.0.113.7"}
current_actor: ContextVar[dict[str, Any] | None] = ContextVar("caf_shop_actor", default=None)


def customer() -> dict[str, Any] | None:
    return current_customer.get()


def user() -> dict[str, Any] | None:
    return current_user.get()


def actor() -> str:
    """Who is acting, in the words the audit log and the approvals ledger use; "" outside a request."""
    return str((current_actor.get() or {}).get("actor") or "")
