"""Loopback-or-token authentication for BULLIONYX control and research APIs.

Remote /api and WebSocket requests require a configured bearer token. Requests
from a loopback TCP peer remain available locally. Forwarded-IP headers are not
trusted by this middleware.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
from collections.abc import Callable
from typing import Any


class LocalOrTokenAuthMiddleware:
    def __init__(self, app, token_getter: Callable[[], str], allow_loopback: bool = True):
        self.app = app
        self.token_getter = token_getter
        self.allow_loopback = bool(allow_loopback)

    @staticmethod
    def _loopback(scope: dict[str, Any]) -> bool:
        client = scope.get("client")
        if not client or not client[0]:
            return False
        try:
            return ipaddress.ip_address(str(client[0]).split("%", 1)[0]).is_loopback
        except ValueError:
            return False

    @staticmethod
    def _header(scope: dict[str, Any], name: bytes) -> str:
        for key, value in scope.get("headers", []):
            if key.lower() == name:
                try:
                    return value.decode("latin-1").strip()
                except Exception:
                    return ""
        return ""

    def _token(self, scope: dict[str, Any]) -> str:
        authorization = self._header(scope, b"authorization")
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip()
        if scope.get("type") == "websocket":
            for protocol in self._header(scope, b"sec-websocket-protocol").split(","):
                protocol = protocol.strip()
                prefix = "bullionyx-auth."
                if protocol.startswith(prefix):
                    return protocol[len(prefix):]
        return ""

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        path = str(scope.get("path") or "")
        protected = (
            kind in {"http", "websocket"}
            and (path.startswith("/api/") or path.startswith("/dashboard/api/"))
        )
        if not protected or (self.allow_loopback and self._loopback(scope)):
            await self.app(scope, receive, send)
            return

        expected = str(self.token_getter() or "").strip()
        supplied = self._token(scope)
        if expected and supplied and hmac.compare_digest(expected, supplied):
            await self.app(scope, receive, send)
            return

        if kind == "websocket":
            await send({"type": "websocket.close", "code": 4401, "reason": "API authentication required"})
            return

        status = 503 if not expected else (401 if not supplied else 403)
        detail = (
            "Remote API access is disabled until API_AUTH_TOKEN is configured."
            if not expected else
            "A valid Bearer token is required for remote API access."
        )
        body = json.dumps({"detail": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})
