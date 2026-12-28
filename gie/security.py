"""Loopback/admin/read-only token authentication for BULLIONYX APIs."""
from __future__ import annotations

import hmac
import ipaddress
import json
from collections.abc import Callable
from typing import Any


class LocalOrTokenAuthMiddleware:
    def __init__(self, app, token_getter: Callable[[], Any], allow_loopback: bool = True):
        self.app = app
        self.token_getter = token_getter
        self.allow_loopback = bool(allow_loopback)

    @staticmethod
    def _loopback(scope: dict[str, Any]) -> bool:
        # Require BOTH a loopback TCP peer and a loopback Host header. A local
        # tunnel/proxy may connect from 127.0.0.1 while forwarding a public Host;
        # that request must not inherit the local bypass.
        client = scope.get("client")
        if not client or not client[0]:
            return False
        host_header = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"host":
                host_header = value.decode("latin-1").strip()
                break
        if not host_header:
            return False
        hostname = host_header.split(":", 1)[0].strip("[]").casefold()
        host_is_loopback = hostname == "localhost"
        try:
            host_is_loopback = host_is_loopback or ipaddress.ip_address(hostname).is_loopback
            peer_is_loopback = ipaddress.ip_address(str(client[0]).split("%", 1)[0]).is_loopback
            return bool(host_is_loopback and peer_is_loopback)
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

    def _supplied_token(self, scope: dict[str, Any]) -> str:
        auth = self._header(scope, b"authorization")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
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
        protected = kind in {"http", "websocket"} and (
            path.startswith("/api/") or path.startswith("/dashboard/api/")
        )
        if not protected or (self.allow_loopback and self._loopback(scope)):
            await self.app(scope, receive, send)
            return

        configured = self.token_getter() or {}
        if isinstance(configured, dict):
            admin_token = str(configured.get("admin") or "").strip()
            read_token = str(configured.get("read") or "").strip()
        else:
            admin_token = str(configured or "").strip()
            read_token = ""
        supplied = self._supplied_token(scope)
        admin_ok = bool(admin_token and supplied and hmac.compare_digest(admin_token, supplied))
        read_ok = bool(read_token and supplied and hmac.compare_digest(read_token, supplied))
        if admin_ok or (read_ok and (kind == "websocket" or scope.get("method") in {"GET", "HEAD", "OPTIONS"})):
            await self.app(scope, receive, send)
            return

        if kind == "websocket":
            await send({"type": "websocket.close", "code": 4401, "reason": "API authentication/authorization required"})
            return
        if not admin_token and not read_token:
            status = 503
            detail = "Remote API access is disabled until API_AUTH_TOKEN or API_READ_TOKEN is configured."
        elif read_ok:
            status = 403
            detail = "Read-only API credentials cannot access control or write endpoints."
        elif not supplied:
            status = 401
            detail = "A valid Bearer token is required for remote API access."
        else:
            status = 403
            detail = "API token is invalid or lacks the required permission."
        body = json.dumps({"detail": detail}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})
