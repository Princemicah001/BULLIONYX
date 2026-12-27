from __future__ import annotations

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from pydantic import AnyHttpUrl
from starlette.requests import Request

from gie.oauth import BULLIONYXOauthProvider
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull


def _post_form_request(values: dict[str, str]) -> Request:
    body = urlencode(values).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/login/callback",
        "raw_path": b"/login/callback",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 443),
    }
    return Request(scope, receive)


@pytest.mark.asyncio
async def test_oauth_pkce_login_exchange_persistence_rotation_and_revocation(tmp_path, monkeypatch):
    monkeypatch.setenv("BULLIONYX_OAUTH_USERNAME", "operator")
    monkeypatch.setenv("BULLIONYX_OAUTH_PASSWORD", "a-long-test-password")

    database = tmp_path / "oauth.sqlite3"
    provider = BULLIONYXOauthProvider(database)
    redirect_uri = AnyHttpUrl("https://chatgpt.com/connector/oauth/callback")
    resource = "https://bullionyx.example/mcp"
    client = OAuthClientInformationFull(
        client_id="chatgpt-test-client",
        redirect_uris=[redirect_uri],
        scope="trading offline_access",
        grant_types=["authorization_code", "refresh_token"],
    )
    await provider.register_client(client)

    params = AuthorizationParams(
        state="chatgpt-state-123",
        scopes=["trading", "offline_access"],
        code_challenge="pkce-challenge-placeholder",
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=True,
        resource=resource,
    )
    login_url = await provider.authorize(client, params)
    state = parse_qs(urlsplit(login_url).query)["state"][0]

    response = await provider.login_callback(
        _post_form_request(
            {"state": state, "username": "operator", "password": "a-long-test-password"}
        )
    )
    assert response.status_code == 303
    callback = parse_qs(urlsplit(response.headers["location"]).query)
    code = callback["code"][0]
    assert callback["state"] == [state]

    # Authorization codes are one-time and the issued access token survives a
    # provider/server object restart because all state is stored in SQLite.
    provider_after_restart = BULLIONYXOauthProvider(database)
    authorization_code = await provider_after_restart.load_authorization_code(client, code)
    assert authorization_code is not None
    assert authorization_code.resource == resource

    tokens = await provider_after_restart.exchange_authorization_code(client, authorization_code)
    assert tokens.token_type == "Bearer"
    assert tokens.refresh_token
    assert await provider_after_restart.load_authorization_code(client, code) is None

    access = await provider_after_restart.load_access_token(tokens.access_token)
    assert access is not None
    assert access.client_id == client.client_id
    assert access.scopes == ["trading", "offline_access"]
    assert access.resource == resource

    refresh = await provider_after_restart.load_refresh_token(client, tokens.refresh_token)
    assert refresh is not None
    rotated = await provider_after_restart.exchange_refresh_token(client, refresh, ["trading", "offline_access"])
    assert rotated.refresh_token
    assert await provider_after_restart.load_access_token(tokens.access_token) is None
    assert await provider_after_restart.load_access_token(rotated.access_token) is not None

    rotated_access = await provider_after_restart.load_access_token(rotated.access_token)
    assert rotated_access is not None
    await provider_after_restart.revoke_token(rotated_access)
    assert await provider_after_restart.load_access_token(rotated.access_token) is None
    assert await provider_after_restart.load_refresh_token(client, rotated.refresh_token) is None



def _load_mcp_server(tmp_path, monkeypatch):
    import importlib

    monkeypatch.setenv("BULLIONYX_OAUTH_DB_PATH", str(tmp_path / "mcp-oauth.sqlite3"))
    monkeypatch.setenv("BULLIONYX_MCP_PUBLIC_URL", "")
    monkeypatch.setenv("BULLIONYX_MCP_ISSUER_URL", "")
    monkeypatch.setenv("BULLIONYX_MCP_RESOURCE_URL", "")
    monkeypatch.setenv("BULLIONYX_MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*")
    import gie.mcp_server as server
    return importlib.reload(server)


def test_mcp_symbol_scope_cannot_be_expanded_by_mt5_symbols(tmp_path, monkeypatch):
    from types import SimpleNamespace

    server = _load_mcp_server(tmp_path, monkeypatch)
    monkeypatch.setattr(
        server,
        "get_settings",
        lambda: SimpleNamespace(mt5_symbol="XAUUSD", mt5_symbols=["XAUUSD", "EURUSD"]),
    )

    assert server._allowed_symbol(None) == "XAUUSD"
    assert server._allowed_symbol("XAU/USD") == "XAUUSD"
    with pytest.raises(ValueError, match="restricted to XAUUSD"):
        server._allowed_symbol("EURUSD")


def test_mcp_rejects_non_gold_primary_symbol_even_if_requested_gold(tmp_path, monkeypatch):
    from types import SimpleNamespace

    server = _load_mcp_server(tmp_path, monkeypatch)
    monkeypatch.setattr(
        server,
        "get_settings",
        lambda: SimpleNamespace(mt5_symbol="EURUSD", mt5_symbols=["EURUSD", "XAUUSD"]),
    )

    with pytest.raises(RuntimeError, match="MT5_SYMBOL=XAUUSD"):
        server._allowed_symbol("XAUUSD")


@pytest.mark.asyncio
async def test_mcp_position_management_requires_journal_ownership(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from gie.trading.types import TradeStatus

    server = _load_mcp_server(tmp_path, monkeypatch)
    position = SimpleNamespace(
        ticket="12345",
        position_id="777",
        symbol="XAUUSDm",
    )

    class FakeBroker:
        async def get_positions(self, symbol=None):
            assert symbol == "XAUUSD"
            return [position]

    class OwnedJournal:
        async def find_by_position(self, ticket):
            if ticket in {"12345", "777"}:
                return SimpleNamespace(symbol="XAUUSD", status=TradeStatus.OPEN)
            return None

    monkeypatch.setattr(server.trading_dashboard, "get_journal", lambda: OwnedJournal())
    found, record = await server._owned_xauusd_position(FakeBroker(), "12345")
    assert found is position
    assert record.symbol == "XAUUSD"

    class UnownedJournal:
        async def find_by_position(self, ticket):
            return None

    monkeypatch.setattr(server.trading_dashboard, "get_journal", lambda: UnownedJournal())
    with pytest.raises(RuntimeError, match="no BULLIONYX journal ownership record"):
        await server._owned_xauusd_position(FakeBroker(), "12345")


def test_mcp_pending_order_ownership_requires_xauusd_magic_and_byx_comment(tmp_path, monkeypatch):
    from types import SimpleNamespace

    server = _load_mcp_server(tmp_path, monkeypatch)
    owned = SimpleNamespace(symbol="XAUUSD", magic=202601, comment="BYX-ST-123456")
    wrong_magic = SimpleNamespace(symbol="XAUUSD", magic=0, comment="BYX-ST-123456")
    manual_order = SimpleNamespace(symbol="XAUUSD", magic=202601, comment="manual order")
    other_symbol = SimpleNamespace(symbol="EURUSD", magic=202601, comment="BYX-ST-123456")

    assert server._is_owned_xauusd_pending_order(owned) is True
    assert server._is_owned_xauusd_pending_order(wrong_magic) is False
    assert server._is_owned_xauusd_pending_order(manual_order) is False
    assert server._is_owned_xauusd_pending_order(other_symbol) is False


def test_mcp_default_host_allowlist_does_not_include_stale_tunnel(tmp_path, monkeypatch):
    server = _load_mcp_server(tmp_path, monkeypatch)
    assert server._mcp_public_url == "http://127.0.0.1:8765"
    assert all("ngrok-free.dev" not in host for host in server._allowed_hosts())
