"""BULLIONYX Model Context Protocol server.

Exposes the existing GIE/MT5 trading engine to ChatGPT over Streamable HTTP.
The REST dashboard is deliberately not exposed by this service.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import get_settings
from .oauth import BULLIONYXOauthProvider
from .trading import dashboard as trading_dashboard
from .trading.broker import MT5Broker
from .trading.decision import DecisionEngine
from .trading.ai_analyst import AITradingAnalyst
from .trading.types import SetupType, TradeDirection, TradeStatus

load_dotenv()
log = logging.getLogger("bullionyx.mcp")

SERVER_INSTRUCTIONS = """
BULLIONYX provides broker-sourced MT5 DEMO tools only.
Always inspect connector_status before analysis. Require status=connected,
account_server_verified=true and market_data_verified=true; otherwise stop and
report that the configured MT5 demo account or market data is unverified. Never
reuse a prior or public quote as a substitute for current MT5 data. Use
get_market_snapshot, get_candles, get_account, get_positions and get_pending_orders
as needed. Use generate_trade_proposal for strategy/risk-engine analysis; do not
invent quotes, lot sizes, broker status or fills. A proposal is not an order.
For manual one-off trades, require explicit proposal approval and a separate
execution confirmation exactly as before.
An independent autonomous mode is permitted only when the user has explicitly
requested it, BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true, connector_status reports
autonomous_trading_ready=true, and start_autonomous_demo_trading succeeds.
During that explicitly started autonomous DEMO session, the runner may analyze
and execute eligible scalp/setup trades on XAUUSD only without per-order prompts.
It must obey the deterministic risk engine, mandatory
stop-loss, account/server checks, fresh quote/candle checks, exposure limits,
daily-loss/drawdown limits, spread/slippage limits, news filters and emergency
kill switch. Do not expand beyond XAUUSD or manage unrelated/manual positions. Stop autonomous operation when asked.
Demo-only. Never enable or route live-account trading.
"""

# Public HTTPS origin used to validate the hostname forwarded by the tunnel.
# OAuth issuer/resource metadata and the transport host allowlist use this origin.
_mcp_public_url = (
    os.getenv("BULLIONYX_MCP_PUBLIC_URL", "").strip().rstrip("/")
    or "http://127.0.0.1:8765"
)

_oauth_db_path = os.getenv(
    "BULLIONYX_OAUTH_DB_PATH",
    str(get_settings().data_dir / "bullionyx_oauth.sqlite3"),
)
_oauth_provider = BULLIONYXOauthProvider(_oauth_db_path)
_mcp_issuer_url = (
    os.getenv("BULLIONYX_MCP_ISSUER_URL", "").strip().rstrip("/")
    or _mcp_public_url
)
_mcp_resource_url = (
    os.getenv("BULLIONYX_MCP_RESOURCE_URL", "").strip().rstrip("/")
    or f"{_mcp_public_url}/mcp"
)

mcp = MCPServer(
    "BULLIONYX",
    instructions=SERVER_INSTRUCTIONS,
    log_level="INFO",
    auth_server_provider=_oauth_provider,
    auth=AuthSettings(
        issuer_url=_mcp_issuer_url,
        resource_server_url=_mcp_resource_url,
        required_scopes=["trading"],
        scopes_supported=["trading", "offline_access"],
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=["trading", "offline_access"],
            default_scopes=["trading", "offline_access"],
        ),
        revocation_options=RevocationOptions(enabled=True),
    ),
)

_execution_lock = asyncio.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _autonomous_demo_enabled() -> bool:
    return os.getenv("BULLIONYX_ENABLE_AUTONOMOUS_DEMO", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value is not None else None)


def _allowed_symbol(symbol: str | None) -> str:
    """Canonicalize the only permitted instrument, independent of env allowlists."""
    settings = get_settings()
    configured = str(settings.mt5_symbol or "").strip().upper().replace("/", "")
    if configured != "XAUUSD":
        raise RuntimeError(
            "BULLIONYX MCP requires MT5_SYMBOL=XAUUSD; configured symbols cannot expand product scope."
        )
    requested = str(symbol or "XAUUSD").strip().upper().replace("/", "")
    if requested != "XAUUSD":
        raise ValueError("BULLIONYX MCP is restricted to XAUUSD; other symbols are blocked.")
    return "XAUUSD"


async def _demo_broker() -> MT5Broker:
    """Return the exact configured demo server; never inherit an arbitrary terminal login."""
    settings = get_settings()
    if settings.broker_type != "mt5_demo":
        raise RuntimeError(
            f"Trading connector is configured as broker_type={settings.broker_type!r}; "
            "set broker_type=mt5_demo. Mock and live brokers are not accepted."
        )
    if not settings.mt5_server or not str(settings.mt5_server).strip():
        raise RuntimeError(
            "SAFETY BLOCK: MT5_SERVER is empty. Set the exact MT5 demo server "
            "shown in MT5; BULLIONYX will not silently use the terminal's default "
            "account. Configure the exact server of the demo account you want BULLIONYX to use."
        )
    broker = await trading_dashboard.get_broker()
    if not isinstance(broker, MT5Broker) or not bool(getattr(broker, "demo_only", False)):
        raise RuntimeError("SAFETY BLOCK: active broker is not an MT5 demo-only broker.")
    if not await broker.is_connected():
        detail = getattr(trading_dashboard, "_broker_last_error", None)
        raise RuntimeError(f"MT5 demo terminal is not connected: {detail or 'connection unavailable'}")
    account = await broker.get_account()
    expected_server = str(settings.mt5_server).strip()
    actual_server = str(account.server or "").strip()
    if actual_server.casefold() != expected_server.casefold():
        raise RuntimeError(
            "SAFETY BLOCK: MT5 account server mismatch. "
            f"Expected {expected_server!r}, received {actual_server!r}. "
            "No market analysis or trading operation is permitted on the wrong demo server."
        )
    return broker


def _require_demo_writes_enabled() -> None:
    settings = get_settings()
    # Check invariant violations before the optional write toggle so the
    # actual reason for a safety block is never hidden by a disabled-write flag.
    if settings.broker_type != "mt5_demo":
        raise RuntimeError("SAFETY BLOCK: only broker_type=mt5_demo is permitted.")
    if settings.allow_live_trading:
        raise RuntimeError("SAFETY BLOCK: ALLOW_LIVE_TRADING must remain false.")
    if not settings.require_human_approval:
        raise RuntimeError("SAFETY BLOCK: REQUIRE_HUMAN_APPROVAL must remain true.")
    if not settings.mt5_server or not str(settings.mt5_server).strip():
        raise RuntimeError("SAFETY BLOCK: MT5_SERVER must identify the intended demo server.")
    enabled = os.getenv("BULLIONYX_ENABLE_DEMO_TRADING", "false").strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        raise RuntimeError(
            "Demo order writes are disabled. Keep this disabled until account identity, "
            "live quotes, candles and all safety checks have been verified."
        )


def _account_dict(account: Any) -> dict[str, Any]:
    return {
        "login": str(account.login),
        "server": account.server,
        "currency": account.currency,
        "balance": account.balance,
        "equity": account.equity,
        "margin": account.margin,
        "free_margin": account.free_margin,
        "margin_level": account.margin_level,
        "leverage": account.leverage,
        "trade_allowed": account.trade_allowed,
        "updated_at": _iso(account.updated_at),
    }


def _price_dict(price: Any, spec: Any, max_age: float) -> dict[str, Any]:
    age_seconds = (datetime.now(timezone.utc) - price.timestamp).total_seconds()
    return {
        "symbol": price.symbol,
        "bid": price.bid,
        "ask": price.ask,
        "mid": price.mid,
        "spread_price": price.spread_price,
        "spread_points": price.spread_points,
        "point": price.point,
        "timestamp": _iso(price.timestamp),
        "age_seconds": round(age_seconds, 3),
        "stale": age_seconds > max_age,
        "spec": {
            "digits": spec.digits,
            "point": spec.point,
            "tick_size": spec.tick_size,
            "tick_value": spec.tick_value,
            "contract_size": spec.contract_size,
            "min_lot": spec.min_lot,
            "max_lot": spec.max_lot,
            "lot_step": spec.lot_step,
            "swap_long": spec.swap_long,
            "swap_short": spec.swap_short,
            "trade_allowed": spec.trade_allowed,
        },
    }


def _position_dict(p: Any) -> dict[str, Any]:
    return {
        "ticket": str(p.ticket),
        "symbol": p.symbol,
        "direction": p.type,
        "volume_lots": p.volume,
        "open_price": p.price_open,
        "current_price": p.price_current,
        "stop_loss": p.sl,
        "take_profit": p.tp,
        "floating_profit_usd": p.profit,
        "swap": p.swap,
        "comment": p.comment,
        "opened_at": _iso(p.time),
    }


def _order_dict(o: Any) -> dict[str, Any]:
    return {
        "ticket": str(o.ticket),
        "symbol": o.symbol,
        "type": o.type,
        "volume_lots": o.volume,
        "entry_price": o.price_open,
        "stop_loss": o.sl,
        "take_profit": o.tp,
        "state": o.state,
        "placed_at": _iso(o.time_setup),
        "comment": o.comment,
    }


def _deal_dict(d: Any) -> dict[str, Any]:
    return {
        "ticket": str(d.ticket),
        "order": str(d.order),
        "position_id": str(d.position_id),
        "symbol": d.symbol,
        "type": d.type,
        "entry": d.entry,
        "volume_lots": d.volume,
        "price": d.price,
        "profit_usd": d.profit,
        "swap": d.swap,
        "commission": d.commission,
        "time": _iso(d.time),
        "comment": d.comment,
        "reason": d.reason,
    }


def _proposal_dict(p: Any) -> dict[str, Any]:
    fundamental = p.fundamental_assessment
    conditions = p.market_conditions
    return {
        "proposal_id": p.proposal_id,
        "symbol": p.symbol,
        "setup_type": p.setup_type.value,
        "timeframe": p.timeframe,
        "direction": p.direction.value,
        "entry_price": p.entry_price,
        "stop_loss": p.stop_loss,
        "take_profit": p.take_profit,
        "position_size_lots": p.position_size_lots,
        "risk_amount_usd": p.risk_amount_usd,
        "risk_reward_ratio": p.risk_reward_ratio,
        "confidence_score": p.confidence,
        "confidence_is_not_win_probability": True,
        "status": p.status.value,
        "invalidation": p.invalidation,
        "reasoning": p.reasoning,
        "evidence": list(p.evidence or []),
        "conflicting_evidence": list(p.conflicting_evidence or []),
        "fundamental": {
            "net_bias": fundamental.net_bias,
            "confidence": fundamental.confidence,
            "real_yields": fundamental.real_yields,
            "dollar_strength": fundamental.dollar_strength,
            "news_risk": fundamental.news_risk,
            "supporting": list(fundamental.supporting_factors or []),
            "opposing": list(fundamental.opposing_factors or []),
        } if fundamental else None,
        "market_conditions": {
            "condition": conditions.condition.value,
            "trend_direction": conditions.trend_direction,
            "trend_strength": conditions.trend_strength,
            "session": conditions.session,
            "support_levels": list(conditions.support_levels or []),
            "resistance_levels": list(conditions.resistance_levels or []),
        } if conditions else None,
        "timestamp": _iso(p.timestamp),
        "rejection_reason": p.rejection_reason,
    }


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_request: Request):
    # Deliberately returns no account or trading information.
    return JSONResponse({"ok": True, "service": "bullionyx-mcp", "version": "1.0.0"})


@mcp.custom_route("/login", methods=["GET"])
async def oauth_login(request: Request):
    """Browser login page used by the MCP OAuth authorization-code flow."""
    return await _oauth_provider.login_page(request)


@mcp.custom_route("/login/callback", methods=["POST"])
async def oauth_login_callback(request: Request):
    """Complete browser login and return the one-time OAuth authorization code."""
    return await _oauth_provider.login_callback(request)


@mcp.tool()
async def connector_status() -> dict[str, Any]:
    """Verify MT5 demo identity, live broker data and independent execution safeguards."""
    settings = get_settings()
    demo_writes_enabled = os.getenv(
        "BULLIONYX_ENABLE_DEMO_TRADING", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    execution_safety_verified = (
        settings.broker_type == "mt5_demo"
        and not settings.allow_live_trading
        and settings.require_human_approval
    )
    result: dict[str, Any] = {
        "service": "BULLIONYX MCP",
        "checked_at": _now(),
        "broker_type_configured": settings.broker_type,
        "demo_only_required": True,
        "expected_demo_server": settings.mt5_server,
        "demo_server_configured": bool(settings.mt5_server and str(settings.mt5_server).strip()),
        "live_trading_allowed_setting": settings.allow_live_trading,
        "live_trading_supported_by_mcp": False,
        "human_approval_required": settings.require_human_approval,
        "execution_safety_verified": execution_safety_verified,
        "demo_writes_enabled": demo_writes_enabled,
        "autonomous_demo_enabled": _autonomous_demo_enabled(),
        "autonomous_trading_ready": False,
        "trading_ready": False,
        "broker_heartbeat_verified": False,
        "demo_mode_verified": False,
        "account_verified": False,
        "account_server_verified": False,
        "quote_verified": False,
        "candles_verified": False,
        "market_data_verified": False,
        "terminal_algo_trading_verified": False,
        "ai_trader_enabled": bool(settings.ai_trader_enabled),
        "ai_trader_configured": False,
        "groq_pool": {},
        "ai_trader_config_error": None,
    }
    analyst = AITradingAnalyst(settings)
    ai_pool_status = analyst.pool_status()
    result["ai_trader_configured"] = analyst.configured
    result["groq_pool"] = ai_pool_status
    result["ai_trader_config_error"] = ai_pool_status.get("configuration_error")
    if settings.broker_type != "mt5_demo":
        result.update({
            "status": "blocked",
            "connected": False,
            "reason": "broker_type must be mt5_demo; Mock and live accounts are blocked.",
            "failed_stage": "broker_configuration",
        })
        return result
    if not settings.mt5_server or not str(settings.mt5_server).strip():
        result.update({
            "status": "blocked",
            "connected": False,
            "reason": (
                "MT5_SERVER is empty. Configure the exact MT5 demo server from "
                "the MT5 account details. Any selected MT5 demo server is acceptable "
                "when its account identity and market data are verified."
            ),
            "failed_stage": "demo_server_configuration",
        })
        return result

    try:
        # Do not use _demo_broker() here: status needs to distinguish a healthy
        # demo terminal from a wrong/unconfigured account server.
        broker = await trading_dashboard.get_broker()
        if not isinstance(broker, MT5Broker) or not bool(getattr(broker, "demo_only", False)):
            raise RuntimeError("SAFETY BLOCK: active broker is not an MT5 demo-only broker.")
        if not await broker.is_connected():
            detail = getattr(trading_dashboard, "_broker_last_error", None)
            raise RuntimeError(f"MT5 demo terminal heartbeat failed: {detail or 'connection unavailable'}")
        result["broker_heartbeat_verified"] = True
        result["demo_mode_verified"] = True

        account = await broker.get_account()
        result["account_verified"] = True
        expected_server = str(settings.mt5_server or "").strip()
        actual_server = str(account.server or "").strip()
        if not expected_server:
            result.update({
                "status": "blocked",
                "connected": False,
                "account_server": actual_server,
                "reason": (
                    "MT5_SERVER is empty. The terminal's current demo login is not "
                    "accepted as the target account. Set the exact MT5 demo server "
                    "name in .env before requesting quotes or trading analysis."
                ),
                "failed_stage": "demo_server_configuration",
            })
            return result
        if actual_server.casefold() != expected_server.casefold():
            result.update({
                "status": "blocked",
                "connected": False,
                "account_server": actual_server,
                "reason": (
                    f"MT5 account server mismatch: expected {expected_server!r}, "
                    f"received {actual_server!r}. No market analysis or trading is permitted."
                ),
                "failed_stage": "demo_server_identity",
            })
            return result
        result["account_server_verified"] = True

        terminal = await broker.get_terminal_status()
        result["terminal_algo_trading_verified"] = bool(
            terminal.get("connected")
            and terminal.get("trade_allowed")
            and not terminal.get("tradeapi_disabled")
        )
        result["terminal"] = {
            "connected": bool(terminal.get("connected")),
            "trade_allowed": bool(terminal.get("trade_allowed")),
            "tradeapi_disabled": bool(terminal.get("tradeapi_disabled")),
        }
        if not result["terminal_algo_trading_verified"]:
            raise RuntimeError(
                "MT5 terminal Algo Trading/API permission is disabled or unverified."
            )

        symbol = _allowed_symbol(settings.mt5_symbol)
        price = await broker.get_price(symbol)
        spec = await broker.get_instrument_spec(symbol)
        market = _price_dict(price, spec, settings.max_tick_age_seconds)
        if market["stale"]:
            raise RuntimeError(
                f"MT5 quote is stale ({market['age_seconds']:.1f}s old); refusing to verify market data"
            )
        result["quote_verified"] = True

        candles = await broker.get_candles(symbol, timeframe="M1", count=3)
        if not candles:
            raise RuntimeError("MT5 returned no M1 candles.")
        latest_candle_age = (datetime.now(timezone.utc) - candles[-1].timestamp).total_seconds()
        result["candles_verified"] = True
        result["market_data_verified"] = True
        result.update({
            "status": "connected",
            "connected": True,
            "account": {
                "login_suffix": str(account.login)[-4:],
                "server": account.server,
                "currency": account.currency,
                "balance": account.balance,
                "equity": account.equity,
            },
            "market": market,
            "candles": {
                "source": "MT5 broker",
                "timeframe": "M1",
                "returned": len(candles),
                "latest_timestamp": _iso(candles[-1].timestamp),
                "latest_age_seconds": round(latest_candle_age, 3),
                "freshness_verified": True,
            },
        })
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        lower_error = error_text.lower()
        if "server mismatch" in lower_error:
            failed_stage = "demo_server_identity"
        elif "mt5_server" in lower_error:
            failed_stage = "demo_server_configuration"
        else:
            failed_stage = (
                "broker_heartbeat" if not result["broker_heartbeat_verified"] else
                "account" if not result["account_verified"] else
                "quote" if not result["quote_verified"] else
                "candles" if not result["candles_verified"] else
                "market_data"
            )
        result.update({
            "status": "disconnected",
            "connected": False,
            "error": error_text,
            "failed_stage": failed_stage,
        })

    result["trading_ready"] = bool(
        result["market_data_verified"]
        and result["account_server_verified"]
        and result["execution_safety_verified"]
        and result["demo_writes_enabled"]
        and not settings.emergency_shutdown
    )
    result["autonomous_trading_ready"] = bool(
        result["trading_ready"]
        and _autonomous_demo_enabled()
        and settings.ai_trader_enabled
        and analyst.configured
    )
    if not result["execution_safety_verified"]:
        result["execution_safety_block"] = (
            "Execution blocked: ALLOW_LIVE_TRADING must be false and "
            "REQUIRE_HUMAN_APPROVAL must be true."
        )
    elif not result["demo_writes_enabled"]:
        result["execution_safety_block"] = (
            "Execution blocked: BULLIONYX_ENABLE_DEMO_TRADING is false."
        )
    elif settings.emergency_shutdown:
        result["execution_safety_block"] = "Execution blocked by emergency shutdown."
    result["checked_at"] = _now()
    return result


@mcp.tool()
async def get_account() -> dict[str, Any]:
    """Read current MT5 demo balance, equity, margin and BULLIONYX daily-loss state."""
    broker = await _demo_broker()
    account = await broker.get_account()
    journal = trading_dashboard.get_journal()
    return {
        **_account_dict(account),
        "daily_realized_loss_usd": await journal.get_daily_loss_usd(),
        "journal_peak_equity": journal.update_peak_equity(account.equity),
        "journal_backend": journal.backend,
        "retrieved_at": _now(),
    }


@mcp.tool()
async def get_market_snapshot(symbol: str = "XAUUSD") -> dict[str, Any]:
    """Read a fresh bid/ask quote and MT5 contract specification for a XAUUSD."""
    broker = await _demo_broker()
    requested = _allowed_symbol(symbol)
    settings = get_settings()
    price = await broker.get_price(requested)
    spec = await broker.get_instrument_spec(requested)
    return _price_dict(price, spec, settings.max_tick_age_seconds)


@mcp.tool()
async def get_candles(symbol: str = "XAUUSD", timeframe: str = "M15", count: int = 120) -> dict[str, Any]:
    """Read broker OHLCV candles. Supported timeframes: M1, M5, M15, M30, H1, H4, D1."""
    broker = await _demo_broker()
    requested = _allowed_symbol(symbol)
    tf = timeframe.strip().upper()
    if tf not in {"M1", "M5", "M15", "M30", "H1", "H4", "D1"}:
        raise ValueError("Unsupported timeframe. Use M1, M5, M15, M30, H1, H4 or D1.")
    bounded = max(20, min(int(count), 500))
    bars = await broker.get_candles(requested, timeframe=tf, count=bounded)
    latest_age = (datetime.now(timezone.utc) - bars[-1].timestamp).total_seconds()
    if latest_age < -5:
        raise RuntimeError("MT5 returned candle data timestamped in the future.")
    return {
        "symbol": requested,
        "timeframe": tf,
        "count": len(bars),
        "source": "MT5 broker",
        "latest_timestamp": _iso(bars[-1].timestamp),
        "latest_age_seconds": round(latest_age, 3),
        "freshness_verified": True,
        "candles": [
            {"timestamp": _iso(c.timestamp), "open": c.open, "high": c.high,
             "low": c.low, "close": c.close, "volume": c.volume}
            for c in bars
        ],
    }


@mcp.tool()
async def get_positions(symbol: str = "") -> list[dict[str, Any]]:
    """Read currently open MT5 demo positions, including floating P/L and protective levels."""
    broker = await _demo_broker()
    requested = _allowed_symbol(symbol) if symbol.strip() else "XAUUSD"
    return [_position_dict(p) for p in await broker.get_positions(requested)]


@mcp.tool()
async def get_pending_orders(symbol: str = "") -> list[dict[str, Any]]:
    """Read pending MT5 demo orders without changing them."""
    broker = await _demo_broker()
    requested = _allowed_symbol(symbol) if symbol.strip() else "XAUUSD"
    return [_order_dict(o) for o in await broker.get_orders(requested)]


@mcp.tool()
async def get_trade_history(days: int = 7, symbol: str = "") -> list[dict[str, Any]]:
    """Read broker deal history for the last 1-90 days, with realised P/L and commissions."""
    broker = await _demo_broker()
    requested = _allowed_symbol(symbol) if symbol.strip() else "XAUUSD"
    bounded_days = max(1, min(int(days), 90))
    start = datetime.now(timezone.utc) - timedelta(days=bounded_days)
    deals = await broker.get_history_deals(start_time=start, symbol=requested)
    return [_deal_dict(d) for d in deals[-500:]]


@mcp.tool()
async def generate_trade_proposal(
    setup_type: str = "both",
    symbol: str = "XAUUSD",
    timeframe: str = "",
) -> dict[str, Any]:
    """Run the existing BULLIONYX strategy and deterministic risk preview; this never places an order."""
    broker = await _demo_broker()
    requested = _allowed_symbol(symbol)
    mode = setup_type.strip().lower()
    if mode not in {"setup", "scalp", "both"}:
        raise ValueError("setup_type must be setup, scalp or both.")
    journal = trading_dashboard.get_journal()
    engine = DecisionEngine(broker=broker, journal=journal, settings=get_settings())
    if mode == "both" and not timeframe.strip():
        proposals = await engine.evaluate_all(mode="both", symbol=requested, persist=True)
    elif mode == "both":
        proposals = []
        for item in (SetupType.SETUP, SetupType.SCALP):
            proposals.append(await engine.evaluate_market(
                setup_type=item, timeframe=timeframe.strip().upper(),
                symbol=requested, persist=True,
            ))
    else:
        kind = SetupType.SCALP if mode == "scalp" else SetupType.SETUP
        proposals = [await engine.evaluate_market(
            setup_type=kind,
            timeframe=timeframe.strip().upper() if timeframe.strip() else None,
            symbol=requested,
            persist=True,
        )]
    return {
        "generated_at": _now(),
        "execution_performed": False,
        "proposals": [_proposal_dict(p) for p in proposals],
    }


@mcp.tool()
async def list_trade_proposals(status: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """List saved BULLIONYX proposals. Optional status: pending_approval, approved, rejected_risk, filled, cancelled."""
    allowed_statuses = {s.value for s in TradeStatus}
    chosen = status.strip().lower() or None
    if chosen and chosen not in allowed_statuses:
        raise ValueError(f"Invalid status. Allowed: {', '.join(sorted(allowed_statuses))}")
    rows = trading_dashboard.get_journal().list_proposals(status=chosen, limit=max(1, min(int(limit), 100)))
    return [_proposal_dict(p) for p in rows]


@mcp.tool()
async def autonomous_demo_runner_status() -> dict[str, Any]:
    """Return the current autonomous MT5 demo runner status without changing account state."""
    runner = await trading_dashboard.get_runner()
    return {
        "enabled": _autonomous_demo_enabled(),
        "broker_type": get_settings().broker_type,
        "runner": runner.status.to_dict(),
    }


@mcp.tool()
async def start_autonomous_demo_trading(
    user_confirmed: bool,
    mode: str = "both",
    symbols: list[str] | None = None,
    poll_seconds: float = 10.0,
) -> dict[str, Any]:
    """Start autonomous scalp/setup analysis and execution on the explicitly XAUUSD only."""
    if user_confirmed is not True:
        raise RuntimeError("Autonomous trading was not started: explicit user authorization is required.")
    _require_demo_writes_enabled()
    if not _autonomous_demo_enabled():
        raise RuntimeError(
            "Autonomous demo mode is disabled. Set BULLIONYX_ENABLE_AUTONOMOUS_DEMO=true "
            "and restart BULLIONYX before starting it."
        )
    selected_mode = mode.strip().lower()
    if selected_mode not in {"setup", "scalp", "both"}:
        raise ValueError("mode must be one of: setup, scalp, both.")
    settings = get_settings()
    # Apply the same conservative autonomous-demo caps as the local trial launcher.
    settings.max_risk_per_trade_pct = min(float(settings.max_risk_per_trade_pct), 0.25)
    settings.max_daily_loss_pct = min(float(settings.max_daily_loss_pct), 1.0)
    settings.max_drawdown_pct = min(float(settings.max_drawdown_pct), 2.0)
    settings.max_simultaneous_positions = min(int(settings.max_simultaneous_positions), 1)
    settings.max_positions_per_symbol = min(int(settings.max_positions_per_symbol), 1)
    settings.max_total_exposure_pct = min(float(settings.max_total_exposure_pct), 10.0)
    broker = await _demo_broker()
    status = await connector_status()
    if not status.get("autonomous_trading_ready"):
        raise RuntimeError(
            "Autonomous trading preflight failed. connector_status must report "
            "autonomous_trading_ready=true before the runner can start."
        )

    if settings.ai_trader_enabled:
        analyst = AITradingAnalyst(settings, journal=trading_dashboard.get_journal())
        try:
            await analyst.preflight()
        except Exception as exc:
            raise RuntimeError(
                "Groq AI trader preflight failed; autonomous session was not started: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    requested_symbols = symbols if symbols else (settings.mt5_symbols or [settings.mt5_symbol])
    selected_symbols = list(dict.fromkeys(_allowed_symbol(s) for s in requested_symbols))
    if not selected_symbols:
        raise RuntimeError("No MT5 symbols are configured for autonomous analysis.")

    if await broker.get_positions("XAUUSD") or await broker.get_orders("XAUUSD"):
        raise RuntimeError(
            "Autonomous start blocked: existing XAUUSD positions or pending orders "
            "must be reconciled before an isolated demo session."
        )

    # Validate executable broker data for every selected symbol before starting.
    for symbol in selected_symbols:
        quote = await broker.get_price(symbol)
        spec = await broker.get_instrument_spec(symbol)
        if quote.is_stale(settings.max_tick_age_seconds):
            raise RuntimeError(f"Autonomous start blocked: {symbol} quote is stale.")
        if not spec.trade_allowed:
            raise RuntimeError(f"Autonomous start blocked: broker reports {symbol} is not tradable.")
        candles = await broker.get_candles(symbol, timeframe="M1", count=3)
        if not candles:
            raise RuntimeError(f"Autonomous start blocked: no fresh M1 candles for {symbol}.")

    runner = await trading_dashboard.get_runner()
    if runner.status.running:
        raise RuntimeError("Autonomous runner is already running. Stop it before changing its configuration.")
    if not runner.acquire_session_lock():
        raise RuntimeError(
            "Autonomous XAUUSD session lock is held by another BULLIONYX process. "
            "Stop or reconcile that runner before starting MCP autonomy."
        )
    try:
        runner.mode = selected_mode
        runner.symbols = ["XAUUSD"]
        runner.symbol = "XAUUSD"
        runner.poll_seconds = max(1.0, min(float(poll_seconds), 120.0))
        runner.auto_execute = True
        runner.status.mode = selected_mode
        runner.status.symbol = "XAUUSD"
        runner.status.symbols = ["XAUUSD"]
        runner.status.auto_execute = True
        runner.start_background()
    except Exception:
        runner.release_session_lock()
        raise
    return {
        "status": "starting",
        "mode": selected_mode,
        "symbols": selected_symbols,
        "poll_seconds": runner.poll_seconds,
        "auto_execute": True,
        "demo_only": True,
        "runner": runner.status.to_dict(),
        "message": "Autonomous MT5 demo runner started. It will apply the server risk engine to every proposed trade.",
    }


@mcp.tool()
async def stop_autonomous_demo_trading() -> dict[str, Any]:
    """Stop the autonomous MT5 demo runner. Existing open positions are not force-closed."""
    runner = await trading_dashboard.get_runner()
    runner.stop()
    return {
        "status": "stopping",
        "runner": runner.status.to_dict(),
        "message": "New autonomous cycles stopped. Existing positions remain protected by their broker-side SL/TP.",
    }


@mcp.tool()
async def approve_trade_proposal(proposal_id: str, user_confirmed: bool) -> dict[str, Any]:
    """Record the user's explicit approval of one pending proposal. Does not place an order."""
    if user_confirmed is not True:
        raise RuntimeError("Approval not recorded: user_confirmed must be true after explicit user approval.")
    _require_demo_writes_enabled()
    await _demo_broker()
    engine = await trading_dashboard.get_execution()
    proposal = engine.get_proposal(proposal_id)
    if proposal is None:
        raise ValueError(f"Proposal {proposal_id!r} was not found.")
    if proposal.status != TradeStatus.PENDING_APPROVAL:
        raise RuntimeError(f"Proposal is not pending approval (status={proposal.status.value}).")
    if proposal.direction not in {TradeDirection.BUY, TradeDirection.SELL} or proposal.stop_loss is None or proposal.take_profit is None:
        raise RuntimeError("Proposal is not executable: direction, stop-loss and take-profit are mandatory.")
    approved = engine.approve_proposal(proposal_id, approved_by="explicit ChatGPT user approval")
    if approved is None:
        raise RuntimeError("Proposal approval failed.")
    return _proposal_dict(approved)


@mcp.tool()
async def execute_approved_trade(proposal_id: str, user_confirmed: bool) -> dict[str, Any]:
    """Execute one approved proposal on MT5 DEMO only after a separate explicit user confirmation."""
    if user_confirmed is not True:
        raise RuntimeError("Execution cancelled: user_confirmed must be true after explicit user confirmation.")
    _require_demo_writes_enabled()
    broker = await _demo_broker()
    engine = await trading_dashboard.get_execution()
    journal = trading_dashboard.get_journal()
    proposal = engine.get_proposal(proposal_id)
    if proposal is None:
        raise ValueError(f"Proposal {proposal_id!r} was not found.")
    if proposal.status != TradeStatus.APPROVED:
        raise RuntimeError(f"Proposal must be approved first (current status={proposal.status.value}).")
    state_key = f"mcp_execution:{proposal_id}"
    async with _execution_lock:
        previous = journal.get_state(state_key)
        if previous:
            return {
                "status": "blocked_duplicate_attempt",
                "proposal_id": proposal_id,
                "previous_attempt": previous,
                "message": "This proposal has already entered the execution path. Inspect MT5 positions and history; do not retry it.",
            }
        journal.set_state(state_key, {"status": "in_progress", "started_at": _now()})
        record = await engine.execute_proposal(proposal=proposal)
        outcome = {
            "status": record.status.value,
            "trade_id": record.trade_id,
            "proposal_id": record.proposal_id,
            "broker_order_id": record.broker_order_id,
            "broker_position_ticket": record.broker_position_ticket,
            "symbol": record.symbol,
            "direction": record.direction.value,
            "entry_price": record.entry_price,
            "stop_loss": record.stop_loss,
            "take_profit": record.take_profit,
            "position_size_lots": record.position_size_lots,
            "risk_amount_usd": record.risk_amount_usd,
            "rejection_reason": record.rejection_reason,
        }
        journal.set_state(state_key, {"status": "attempted", "finished_at": _now(), "result": outcome})
        return outcome


async def _owned_xauusd_position(broker: MT5Broker, position_ticket: str):
    """Return an open XAUUSD position only when its ticket is journal-owned by BULLIONYX."""
    positions = await broker.get_positions("XAUUSD")
    position = next(
        (item for item in positions if str(item.ticket) == str(position_ticket)),
        None,
    )
    if position is None:
        raise ValueError(f"Open XAUUSD position {position_ticket!r} was not found.")

    journal = trading_dashboard.get_journal()
    record = await journal.find_by_position(str(position.ticket))
    if record is None and getattr(position, "position_id", None) is not None:
        record = await journal.find_by_position(str(position.position_id))
    if record is None:
        raise RuntimeError(
            "Refusing to manage this position: no BULLIONYX journal ownership record was found."
        )

    owned_symbol = str(record.symbol or "").strip().upper().replace("/", "")
    if owned_symbol != "XAUUSD" or record.status not in {
        TradeStatus.OPEN, TradeStatus.FILLED, TradeStatus.SUBMITTED,
    }:
        raise RuntimeError(
            "Refusing to manage this position: journal ownership or active XAUUSD status is not verified."
        )
    return position, record


def _is_owned_xauusd_pending_order(order: Any) -> bool:
    symbol = str(getattr(order, "symbol", "") or "").strip().upper().replace("/", "")
    comment = str(getattr(order, "comment", "") or "").strip().upper()
    magic = getattr(order, "magic", None)
    return (
        symbol == "XAUUSD"
        and magic in {202601, 202602}
        and comment.startswith("BYX-")
    )


@mcp.tool()
async def close_demo_position(position_ticket: str, user_confirmed: bool) -> dict[str, Any]:
    """Close the entire specified MT5 demo position after explicit user confirmation."""
    if user_confirmed is not True:
        raise RuntimeError("Close cancelled: explicit user confirmation is required.")
    _require_demo_writes_enabled()
    broker = await _demo_broker()
    position, record = await _owned_xauusd_position(broker, position_ticket)
    order = await broker.close_position(position_ticket, comment="BULLIONYX ChatGPT confirmed close")
    return {
        "status": order.state,
        "closed_position_ticket": str(position_ticket),
        "broker_order_ticket": str(order.ticket),
        "symbol": order.symbol,
        "volume_lots": order.volume,
        "close_price": order.price_open,
        "timestamp": _now(),
    }


@mcp.tool()
async def modify_demo_position(
    position_ticket: str,
    user_confirmed: bool,
    stop_loss: float | None = None,
    take_profit: float | None = None,
) -> dict[str, Any]:
    """Tighten or add protective levels on an MT5 demo position; never removes or loosens a stop-loss."""
    if user_confirmed is not True:
        raise RuntimeError("Modification cancelled: explicit user confirmation is required.")
    _require_demo_writes_enabled()
    if stop_loss is None and take_profit is None:
        raise ValueError("Provide a new stop_loss and/or take_profit.")
    broker = await _demo_broker()
    position, record = await _owned_xauusd_position(broker, position_ticket)
    symbol = position.symbol
    quote = await broker.get_price(symbol)
    if position.sl is None and stop_loss is None:
        raise RuntimeError("Position has no stop-loss. Set a protective stop-loss before any other modification.")
    if stop_loss is not None:
        if position.type == "buy":
            if stop_loss >= quote.bid:
                raise ValueError("A BUY stop-loss must remain below the current bid.")
            if position.sl is not None and stop_loss <= position.sl:
                raise ValueError("A BUY stop-loss may only be tightened upward; loosening it is blocked.")
        else:
            if stop_loss <= quote.ask:
                raise ValueError("A SELL stop-loss must remain above the current ask.")
            if position.sl is not None and stop_loss >= position.sl:
                raise ValueError("A SELL stop-loss may only be tightened downward; loosening it is blocked.")
    if take_profit is not None:
        if position.type == "buy" and take_profit <= quote.ask:
            raise ValueError("A BUY take-profit must be above the current ask.")
        if position.type == "sell" and take_profit >= quote.bid:
            raise ValueError("A SELL take-profit must be below the current bid.")
    updated = await broker.modify_position(
        position_ticket,
        stop_loss=stop_loss,
        take_profit=take_profit,
    )
    return {"status": "modified", "position": _position_dict(updated), "timestamp": _now()}


@mcp.tool()
async def cancel_demo_pending_order(order_ticket: str, user_confirmed: bool) -> dict[str, Any]:
    """Cancel the specified pending MT5 demo order after explicit user confirmation."""
    if user_confirmed is not True:
        raise RuntimeError("Cancellation requires explicit user confirmation.")
    _require_demo_writes_enabled()
    broker = await _demo_broker()
    found = next(
        (o for o in await broker.get_orders("XAUUSD") if str(o.ticket) == str(order_ticket)),
        None,
    )
    if found is None:
        raise ValueError(f"Pending XAUUSD order {order_ticket!r} was not found.")
    if not _is_owned_xauusd_pending_order(found):
        raise RuntimeError(
            "Refusing to cancel this order: both the BULLIONYX magic number and BYX comment must verify ownership."
        )
    cancelled = await broker.cancel_order(order_ticket)
    return {"status": "cancelled" if cancelled else "not_cancelled", "order_ticket": str(order_ticket)}


@mcp.tool()
async def set_trading_kill_switch(enabled: bool, user_confirmed: bool) -> dict[str, Any]:
    """Enable or disable the BULLIONYX emergency trading kill switch after explicit confirmation."""
    if user_confirmed is not True:
        raise RuntimeError("Kill-switch changes require explicit user confirmation.")
    if not enabled:
        _require_demo_writes_enabled()
    # Enabling the emergency stop is a protective action and must remain
    # available even when ordinary demo order writes are disabled.
    journal = trading_dashboard.get_journal()
    journal.set_state("emergency_shutdown", bool(enabled))
    return {"emergency_shutdown": bool(enabled), "updated_at": _now()}


@mcp.tool()
async def get_recent_trade_records(limit: int = 25) -> list[dict[str, Any]]:
    """Read recent records from the BULLIONYX trade journal."""
    await _demo_broker()
    records = await trading_dashboard.get_journal().get_all(limit=max(1, min(int(limit), 100)))
    return [{
        "trade_id": r.trade_id,
        "proposal_id": r.proposal_id,
        "symbol": r.symbol,
        "direction": r.direction.value,
        "status": r.status.value,
        "entry_price": r.entry_price,
        "stop_loss": r.stop_loss,
        "take_profit": r.take_profit,
        "position_size_lots": r.position_size_lots,
        "risk_amount_usd": r.risk_amount_usd,
        "broker_order_id": r.broker_order_id,
        "broker_position_ticket": r.broker_position_ticket,
        "pnl_usd": r.pnl_usd,
        "created_at": _iso(r.created_at),
        "closed_at": _iso(r.closed_at),
        "rejection_reason": r.rejection_reason,
    } for r in records]


def _allowed_hosts() -> list[str]:
    raw = os.getenv(
        "BULLIONYX_MCP_ALLOWED_HOSTS",
        "127.0.0.1:*,localhost:*",
    )
    hosts = [value.strip() for value in raw.split(",") if value.strip()]
    # Also trust the hostname from the configured public tunnel URL.
    public_host = urlparse(_mcp_public_url).netloc
    if public_host:
        hosts.extend([public_host, f"{public_host}:*"])
    return list(dict.fromkeys(hosts))


# OAuth protects all MCP protocol requests. The public health check and browser
# login routes are intentionally unauthenticated; account/trading tools are not.
_transport = TransportSecuritySettings(allowed_hosts=_allowed_hosts())
app = mcp.streamable_http_app(transport_security=_transport)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("gie.mcp_server:app", host="127.0.0.1", port=8765, reload=False)
