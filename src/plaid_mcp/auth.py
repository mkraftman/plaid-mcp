"""Bearer-token authentication for the HTTP transport.

``MCP_AUTH_TOKEN`` was documented as required for HTTP mode but was never
enforced. This module provides a small pure-ASGI middleware that rejects
every HTTP request lacking ``Authorization: Bearer <token>`` with a 401,
using a constant-time comparison.

It wraps the app *outside* any payment gate, so unauthenticated callers
never reach tool code, Plaid, or the local token store.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable
from typing import Any

MIN_TOKEN_LENGTH = 32

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


class BearerAuthMiddleware:
    """Reject HTTP/WebSocket requests that don't carry the expected bearer token."""

    def __init__(self, app: Any, token: str) -> None:
        if not token or len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(
                f"MCP_AUTH_TOKEN must be at least {MIN_TOKEN_LENGTH} characters."
            )
        self.app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Lifespan events carry no client request; let them through.
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        supplied = b""
        for name, value in scope.get("headers") or []:
            if name.lower() == b"authorization":
                supplied = value.strip()
                break

        if supplied and hmac.compare_digest(supplied, self._expected):
            await self.app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        body = json.dumps({"error": "unauthorized"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b'Bearer realm="plaid-mcp"'),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class PathSecretMiddleware:
    """Authenticate by a secret URL path segment: ``/mcp/<secret>``.

    This is the scheme that works with Claude's custom connectors on the
    always-available "No authentication" type: a wrong or missing secret
    gets a plain 404 (never 401), so Claude's connector never falls into
    OAuth discovery. Requests to ``/mcp/<secret>[/...]`` are rewritten to
    ``/mcp[/...]`` before reaching FastMCP. ``GET /health`` is open for
    load-balancer health checks and reveals nothing.
    """

    def __init__(self, app: Any, secret: str, mount: str = "/mcp") -> None:
        if not secret or len(secret) < MIN_TOKEN_LENGTH:
            raise ValueError(
                f"MCP_AUTH_TOKEN must be at least {MIN_TOKEN_LENGTH} characters."
            )
        if "/" in secret:
            raise ValueError("MCP_AUTH_TOKEN must not contain '/'.")
        self.app = app
        self._secret = secret.encode()
        self._prefix = mount.rstrip("/") + "/"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path") or ""
        if scope["type"] == "http" and path == "/health":
            await _json(send, 200, {"status": "ok"})
            return

        if path.startswith(self._prefix):
            rest = path[len(self._prefix):]
            segment, sep, tail = rest.partition("/")
            if hmac.compare_digest(segment.encode(), self._secret):
                new_path = self._prefix.rstrip("/") + (sep + tail if sep else "")
                scope = dict(scope)
                scope["path"] = new_path
                scope["raw_path"] = new_path.encode()
                await self.app(scope, receive, send)
                return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await _json(send, 404, {"error": "not found"})


async def _json(send: Send, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
