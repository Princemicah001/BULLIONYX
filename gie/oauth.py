"""OAuth 2.1 authorization provider for the BULLIONYX MCP resource server.

Uses the MCP Python SDK's authorization-code + PKCE flow and a persistent
SQLite token/client store. Trading tools remain subject to the independent
demo-only and human-confirmation controls in mcp_server.py.
"""
from __future__ import annotations

import html
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken


class BULLIONYXOauthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """Persistent MCP OAuth provider with username/password browser login."""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path).expanduser().resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_database()

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(str(self.database_path), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _initialize_database(self) -> None:
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS oauth_clients (
                    client_id TEXT PRIMARY KEY,
                    model_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_states (
                    state TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    code_challenge TEXT NOT NULL,
                    redirect_uri_explicit INTEGER NOT NULL,
                    resource TEXT,
                    scopes_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_codes (
                    code TEXT PRIMARY KEY,
                    model_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    token TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    client_id TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    resource TEXT,
                    subject TEXT,
                    family_id TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_oauth_tokens_family
                    ON oauth_tokens(family_id);
                """
            )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT model_json FROM oauth_clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["model_json"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise ValueError("OAuth client registration did not return a client_id.")
        with self._connection() as db:
            db.execute(
                """
                INSERT INTO oauth_clients(client_id, model_json, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET model_json=excluded.model_json
                """,
                (client_info.client_id, client_info.model_dump_json(), time.time()),
            )

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        state = params.state or secrets.token_urlsafe(32)
        scopes = params.scopes or ["trading", "offline_access"]
        with self._connection() as db:
            db.execute(
                """
                INSERT INTO oauth_states(
                    state, client_id, redirect_uri, code_challenge,
                    redirect_uri_explicit, resource, scopes_json, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state,
                    client.client_id,
                    str(params.redirect_uri),
                    params.code_challenge,
                    1 if params.redirect_uri_provided_explicitly else 0,
                    params.resource,
                    json.dumps(scopes),
                    time.time() + 600,
                ),
            )
        return f"/login?{urlencode({'state': state})}"

    async def login_page(self, request: Request) -> Response:
        state = request.query_params.get("state", "")
        if not state:
            return HTMLResponse("Missing login state.", status_code=400)
        with self._connection() as db:
            row = db.execute(
                "SELECT expires_at FROM oauth_states WHERE state = ?",
                (state,),
            ).fetchone()
        if not row or row["expires_at"] < time.time():
            return HTMLResponse("This login request has expired. Reconnect BULLIONYX in ChatGPT.", status_code=400)

        safe_state = html.escape(state, quote=True)
        page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>BULLIONYX authorization</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f4f6f8;color:#17202b;font:15px/1.5 system-ui,-apple-system,sans-serif}}
main{{width:min(420px,calc(100% - 32px));background:#fff;border:1px solid #e2e7ed;border-radius:16px;padding:30px;box-shadow:0 16px 48px #14203312}}
h1{{font-size:23px;letter-spacing:-.5px;margin:0 0 8px}}p{{color:#5b6673;margin:0 0 22px}}
label{{display:block;font-size:13px;font-weight:600;margin:15px 0 6px}}input{{width:100%;height:46px;border:1px solid #cbd3dc;border-radius:9px;padding:0 12px;font:inherit}}
button{{width:100%;height:46px;margin-top:22px;border:0;border-radius:9px;background:#123d67;color:#fff;font:600 15px system-ui;cursor:pointer}}
small{{display:block;margin-top:18px;color:#697482}}
</style>
</head>
<body><main>
<h1>Authorize BULLIONYX</h1>
<p>Sign in to authorize ChatGPT to access your BULLIONYX MCP tools. Trading actions remain subject to your demo-account and confirmation controls.</p>
<form method="post" action="/login/callback">
<input type="hidden" name="state" value="{safe_state}">
<label for="username">Username</label><input id="username" name="username" autocomplete="username" required>
<label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Authorize connection</button>
</form>
<small>Only authorize this connection on your own BULLIONYX server.</small>
</main></body></html>"""
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    async def login_callback(self, request: Request) -> Response:
        form = await request.form()
        state = form.get("state")
        username = form.get("username")
        password = form.get("password")
        if not all(isinstance(value, str) and value for value in (state, username, password)):
            return HTMLResponse("Username, password and login state are required.", status_code=400)

        expected_username = os.getenv("BULLIONYX_OAUTH_USERNAME", "admin")
        # The old MCP key is accepted only as a migration fallback for the browser
        # password. A dedicated BULLIONYX_OAUTH_PASSWORD should be configured.
        expected_password = (
            os.getenv("BULLIONYX_OAUTH_PASSWORD", "").strip()
            or os.getenv("BULLIONYX_MCP_API_KEY", "").strip()
        )
        if not expected_password:
            return HTMLResponse(
                "OAuth login is not configured. Set BULLIONYX_OAUTH_PASSWORD on the BULLIONYX host.",
                status_code=503,
            )
        if not secrets.compare_digest(username, expected_username) or not secrets.compare_digest(password, expected_password):
            return HTMLResponse("Invalid BULLIONYX username or password.", status_code=401)

        with self._connection() as db:
            state_row = db.execute(
                "SELECT * FROM oauth_states WHERE state = ?",
                (state,),
            ).fetchone()
            if not state_row or state_row["expires_at"] < time.time():
                if state_row:
                    db.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
                return HTMLResponse("This login request has expired. Start again in ChatGPT.", status_code=400)

            client_row = db.execute(
                "SELECT client_id FROM oauth_clients WHERE client_id = ?",
                (state_row["client_id"],),
            ).fetchone()
            if not client_row:
                return HTMLResponse("OAuth client registration expired. Reconnect BULLIONYX in ChatGPT.", status_code=400)

            code = secrets.token_urlsafe(40)
            auth_code = AuthorizationCode(
                code=code,
                client_id=state_row["client_id"],
                redirect_uri=AnyHttpUrl(state_row["redirect_uri"]),
                redirect_uri_provided_explicitly=bool(state_row["redirect_uri_explicit"]),
                expires_at=time.time() + 300,
                scopes=json.loads(state_row["scopes_json"]),
                code_challenge=state_row["code_challenge"],
                resource=state_row["resource"],
                subject=username,
            )
            db.execute(
                "INSERT INTO oauth_codes(code, model_json, expires_at) VALUES (?, ?, ?)",
                (code, auth_code.model_dump_json(), auth_code.expires_at),
            )
            redirect_uri = state_row["redirect_uri"]
            db.execute("DELETE FROM oauth_states WHERE state = ?", (state,))

        target = construct_redirect_uri(redirect_uri, code=code, state=state)
        return RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})

    async def load_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: str,
    ) -> AuthorizationCode | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT model_json, expires_at FROM oauth_codes WHERE code = ?",
                (authorization_code,),
            ).fetchone()
            if row and row["expires_at"] < time.time():
                db.execute("DELETE FROM oauth_codes WHERE code = ?", (authorization_code,))
                row = None
        if not row:
            return None
        result = AuthorizationCode.model_validate_json(row["model_json"])
        return result if result.client_id == client.client_id else None

    def _store_token_pair(
        self,
        db: sqlite3.Connection,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
        family_id: str | None = None,
    ) -> OAuthToken:
        family = family_id or secrets.token_urlsafe(24)
        access = secrets.token_urlsafe(48)
        refresh = secrets.token_urlsafe(48)
        now = int(time.time())
        db.executemany(
            """
            INSERT INTO oauth_tokens(
                token, kind, client_id, scopes_json, expires_at, resource, subject, family_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (access, "access", client_id, json.dumps(scopes), now + 3600, resource, subject, family),
                (refresh, "refresh", client_id, json.dumps(scopes), now + 30 * 24 * 3600, resource, subject, family),
            ],
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=3600,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        if authorization_code.client_id != client.client_id:
            raise TokenError(error="invalid_grant", error_description="Authorization code belongs to another client.")
        with self._connection() as db:
            row = db.execute(
                "SELECT expires_at FROM oauth_codes WHERE code = ?",
                (authorization_code.code,),
            ).fetchone()
            if not row or row["expires_at"] < time.time():
                raise TokenError(error="invalid_grant", error_description="Authorization code is expired or already used.")
            db.execute("DELETE FROM oauth_codes WHERE code = ?", (authorization_code.code,))
            return self._store_token_pair(
                db,
                client_id=client.client_id,
                scopes=authorization_code.scopes,
                resource=authorization_code.resource,
                subject=authorization_code.subject,
            )

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM oauth_tokens WHERE token = ? AND kind = 'access'",
                (token,),
            ).fetchone()
            if row and row["expires_at"] < time.time():
                db.execute("DELETE FROM oauth_tokens WHERE token = ?", (token,))
                row = None
        if not row:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def load_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: str,
    ) -> RefreshToken | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM oauth_tokens WHERE token = ? AND kind = 'refresh'",
                (refresh_token,),
            ).fetchone()
            if row and row["expires_at"] < time.time():
                db.execute("DELETE FROM oauth_tokens WHERE family_id = ?", (row["family_id"],))
                row = None
        if not row or row["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if refresh_token.client_id != client.client_id:
            raise TokenError(error="invalid_grant", error_description="Refresh token belongs to another client.")
        with self._connection() as db:
            row = db.execute(
                "SELECT * FROM oauth_tokens WHERE token = ? AND kind = 'refresh'",
                (refresh_token.token,),
            ).fetchone()
            if not row or row["expires_at"] < time.time():
                raise TokenError(error="invalid_grant", error_description="Refresh token is expired or revoked.")
            previous_scopes = json.loads(row["scopes_json"])
            granted_scopes = scopes or previous_scopes
            if not set(granted_scopes).issubset(set(previous_scopes)):
                raise TokenError(error="invalid_scope", error_description="Refresh cannot increase granted scopes.")
            db.execute("DELETE FROM oauth_tokens WHERE family_id = ?", (row["family_id"],))
            return self._store_token_pair(
                db,
                client_id=client.client_id,
                scopes=granted_scopes,
                resource=row["resource"],
                subject=row["subject"],
                family_id=row["family_id"],
            )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_value = token.token
        with self._connection() as db:
            row = db.execute(
                "SELECT family_id FROM oauth_tokens WHERE token = ?",
                (token_value,),
            ).fetchone()
            if row:
                db.execute("DELETE FROM oauth_tokens WHERE family_id = ?", (row["family_id"],))
