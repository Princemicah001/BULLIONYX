"""Stage 5: Independent risk management engine.

This layer enforces risk rules deterministically, independent of any LLM.
Even if the strategy or AI recommends an oversized or invalid trade, the risk
engine rejects it.  No component may bypass these controls.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

from ..config import get_settings
from .types import (
    BrokerAccount,
    BrokerPosition,
    InstrumentSpec,
    RiskCheckResult,
    SetupType,
    TradeDirection,
    TradeProposal,
)

log = logging.getLogger(__name__)


class RiskEngine:
    """Deterministic risk management engine.

    Enforces:
      * Emergency shutdown (kill switch)
      * Broker trade_allowed & positive equity
      * Mandatory stop-loss & valid SL/TP orientation
      * Maximum risk per trade (% of account risk capital), recomputed from entry/SL/volume
      * Maximum daily loss (% of the configured reference capital)
      * Configured drawdown gate (disabled in the autonomous demo balance profile)
      * Maximum simultaneous positions (global & per-symbol)
      * Maximum total exposure (margin-based or notional-based)
      * Minimum risk/reward ratio (recomputed from entry/SL/TP)
      * Maximum spread (tighter limit for SCALP mode)
      * Maximum slippage
      * Broker InstrumentSpec lot min/max/step limits
      * News blackout windows
      * Duplicate pending-order protection

    All methods are synchronous and deterministic.  No LLM is consulted.
    """

    def __init__(self, settings=None):
        self.settings = settings or get_settings()

    def check_proposal(
        self,
        proposal: TradeProposal,
        account: BrokerAccount,
        positions: list[BrokerPosition] | None = None,
        orders: list | None = None,
        spread_points: float | None = None,
        daily_loss_usd: float = 0.0,
        daily_loss_reference_equity: float | None = None,
        news_blackout_active: bool = False,
        existing_proposal_for_symbol: bool = False,
        spec: InstrumentSpec | None = None,
        peak_equity: float | None = None,
    ) -> RiskCheckResult:
        settings = self.settings
        positions = positions or []
        orders = orders or []
        violations: list[str] = []
        warnings: list[str] = []

        # Normalize daily loss to positive magnitude representing loss incurred
        daily_loss_mag = max(0.0, abs(daily_loss_usd)) if daily_loss_usd < 0 else max(0.0, daily_loss_usd)
        equity = float(account.equity)
        balance = float(account.balance)
        autonomous_balance_profile = (
            str(getattr(settings, "broker_type", "")).lower() == "mt5_demo"
            and bool(getattr(settings, "autonomous_strategy_radar_execution", False))
        )
        balance_capital = (
            balance
            if math.isfinite(balance) and balance > 0
            else (0.0 if autonomous_balance_profile else equity)
        )
        if autonomous_balance_profile:
            # Report current floating loss relative to today's live broker balance.
            # Never consult a persisted historical peak for the autonomous demo profile.
            current_dd_pct = (
                max(0.0, balance_capital - equity) / balance_capital * 100.0
                if balance_capital > 0 else 0.0
            )
            max_dd_pct = 0.0
            risk_capital = balance_capital
        else:
            ref_peak = max(float(peak_equity or equity), equity, 0.0)
            current_dd_pct = ((ref_peak - equity) / ref_peak * 100.0) if ref_peak > 0 else 0.0
            max_dd_pct = float(getattr(settings, "max_drawdown_pct", 10.0))
            risk_capital = equity
        loss_reference_equity = (
            balance_capital
            if autonomous_balance_profile
            else (
                float(daily_loss_reference_equity)
                if daily_loss_reference_equity is not None and float(daily_loss_reference_equity) > 0
                else risk_capital
            )
        )
        daily_loss_limit_usd = (
            loss_reference_equity * (settings.max_daily_loss_pct / 100.0)
            if loss_reference_equity > 0 else 0.0
        )

        # --- Emergency shutdown (kill switch) ---
        if settings.emergency_shutdown:
            violations.append("Emergency shutdown is active -- all trading blocked")
            return self._result(
                passed=False,
                violations=violations,
                daily_loss_usd=daily_loss_mag,
                daily_loss_limit_usd=daily_loss_limit_usd,
                open_positions_count=len(positions),
                max_positions=settings.max_simultaneous_positions,
                current_drawdown_pct=current_dd_pct,
                max_drawdown_pct=max_dd_pct,
            )

        # --- Account permissions ---
        if not account.trade_allowed:
            violations.append("Broker account trading is disabled")
        if equity <= 0:
            violations.append("Insufficient account equity (<= 0)")
        if autonomous_balance_profile and balance_capital <= 0:
            violations.append("Current MT5 account balance is unavailable for autonomous risk sizing.")

        # --- Product scope is an invariant at the final risk boundary ---
        trade_symbol = str(proposal.symbol or "").strip().upper().replace("/", "")
        if trade_symbol != "XAUUSD":
            violations.append(
                f"BULLIONYX is XAUUSD-only; {proposal.symbol!r} is not an executable symbol."
            )
            return self._result(
                passed=False,
                violations=violations,
                daily_loss_usd=daily_loss_mag,
                daily_loss_limit_usd=daily_loss_limit_usd,
                open_positions_count=len(positions),
                max_positions=settings.max_simultaneous_positions,
                current_drawdown_pct=current_dd_pct,
                max_drawdown_pct=max_dd_pct,
            )

        # --- Trade direction must be tradable ---
        if proposal.direction not in (TradeDirection.BUY, TradeDirection.SELL):
            violations.append(f"Direction '{proposal.direction.value}' is not a tradable direction")
            return self._result(
                passed=False,
                violations=violations,
                daily_loss_usd=daily_loss_mag,
                daily_loss_limit_usd=daily_loss_limit_usd,
                open_positions_count=len(positions),
                max_positions=settings.max_simultaneous_positions,
                current_drawdown_pct=current_dd_pct,
                max_drawdown_pct=max_dd_pct,
            )

        # --- Entry price required ---
        if proposal.entry_price is None or proposal.entry_price <= 0:
            violations.append("No valid entry price specified")
            return self._result(
                passed=False,
                violations=violations,
                daily_loss_usd=daily_loss_mag,
                daily_loss_limit_usd=daily_loss_limit_usd,
                open_positions_count=len(positions),
                max_positions=settings.max_simultaneous_positions,
                current_drawdown_pct=current_dd_pct,
                max_drawdown_pct=max_dd_pct,
            )

        contract_size = float(spec.contract_size if spec else (proposal.contract_size or 100.0))
        usd_per_unit = (
            float(spec.tick_value / spec.tick_size)
            if (spec is not None and spec.tick_value > 0 and spec.tick_size > 0)
            else contract_size
        )
        spec_min = float(spec.min_lot if spec else 0.01)
        spec_max = float(spec.max_lot if spec else 500.0)
        lot_step = float(spec.lot_step if spec and spec.lot_step > 0 else 0.01)
        leverage = float(account.leverage if account.leverage and account.leverage > 0 else 100.0)

        if spec is not None and not spec.trade_allowed:
            violations.append(f"Trading disabled by broker for {proposal.symbol}")

        # --- Mandatory stop-loss & SL/TP orientation ---
        stop_distance = 0.0
        if settings.mandatory_stop_loss and proposal.stop_loss is None:
            violations.append("Stop-loss is mandatory but none was provided")
        elif proposal.stop_loss is not None:
            stop_distance = abs(proposal.entry_price - proposal.stop_loss)
            if stop_distance <= 0:
                violations.append("Stop-loss distance is zero or invalid")
            elif proposal.direction == TradeDirection.BUY and proposal.stop_loss >= proposal.entry_price:
                violations.append(
                    f"Invalid BUY stop-loss ({proposal.stop_loss}) >= entry ({proposal.entry_price})"
                )
            elif proposal.direction == TradeDirection.SELL and proposal.stop_loss <= proposal.entry_price:
                violations.append(
                    f"Invalid SELL stop-loss ({proposal.stop_loss}) <= entry ({proposal.entry_price})"
                )

        if proposal.take_profit is not None:
            if proposal.direction == TradeDirection.BUY and proposal.take_profit <= proposal.entry_price:
                violations.append(
                    f"Invalid BUY take-profit ({proposal.take_profit}) <= entry ({proposal.entry_price})"
                )
            elif proposal.direction == TradeDirection.SELL and proposal.take_profit >= proposal.entry_price:
                violations.append(
                    f"Invalid SELL take-profit ({proposal.take_profit}) >= entry ({proposal.entry_price})"
                )

        # --- Deterministic risk & R:R recomputation ---
        actual_risk_usd = (
            stop_distance * proposal.position_size_lots * usd_per_unit
            if stop_distance > 0 and proposal.position_size_lots > 0
            else float(proposal.risk_amount_usd or 0.0)
        )
        computed_rr = proposal.risk_reward_ratio
        if stop_distance > 0 and proposal.take_profit is not None:
            reward_distance = abs(proposal.take_profit - proposal.entry_price)
            computed_rr = reward_distance / stop_distance

        # --- Position size limits ---
        max_lot = self._max_lot_from_risk(
            equity=risk_capital,
            stop_distance=stop_distance,
            contract_size=usd_per_unit,
            lot_step=lot_step,
            spec_max=spec_max,
        )
        if autonomous_balance_profile:
            configured_lot_ceiling = float(
                getattr(settings, "autonomous_demo_max_lot_per_trade", 0.50)
            )
            if math.isfinite(configured_lot_ceiling) and configured_lot_ceiling > 0:
                max_lot = min(max_lot, configured_lot_ceiling)
        adjusted_size = proposal.position_size_lots
        if max_lot <= 0:
            violations.append("Insufficient account equity or invalid stop distance for any position")
            adjusted_size = 0.0
        elif proposal.position_size_lots > max_lot:
            # Hard violation if grossly oversized (> 1 lot_step above cap)
            if proposal.position_size_lots > max_lot + lot_step:
                violations.append(
                    f"Position size {proposal.position_size_lots:.2f} lots exceeds max "
                    f"{max_lot:.2f} lots allowed by risk-per-trade limit"
                )
            else:
                warnings.append(
                    f"Position size adjusted from {proposal.position_size_lots:.2f} to {max_lot:.2f} lots"
                )
                adjusted_size = max_lot
                actual_risk_usd = stop_distance * adjusted_size * usd_per_unit

        # --- Instrument lot limits ---
        if proposal.position_size_lots < spec_min:
            violations.append(f"Position size {proposal.position_size_lots:.2f} below minimum lot {spec_min:.2f}")
        if proposal.position_size_lots > spec_max:
            violations.append(f"Position size {proposal.position_size_lots:.2f} exceeds maximum lot {spec_max:.2f}")

        # --- Maximum simultaneous positions (global & per-symbol) ---
        total_open = len(positions)
        symbol_open = len([p for p in positions if p.symbol == proposal.symbol])
        max_positions = settings.max_simultaneous_positions
        max_per_symbol = int(getattr(settings, "max_positions_per_symbol", 2))
        if total_open >= max_positions:
            violations.append(
                f"Maximum {max_positions} simultaneous positions reached ({total_open} open)"
            )
        elif symbol_open >= max_per_symbol:
            violations.append(
                f"Maximum {max_per_symbol} positions already open for {proposal.symbol}"
            )
        elif symbol_open > 0:
            warnings.append(f"{symbol_open} position(s) already open for {proposal.symbol}")

        # --- Broker-margin allocation for autonomous demo orders ---
        exposure_mode = str(getattr(settings, "exposure_mode", "margin")).lower()
        if exposure_mode == "notional":
            existing_exposure = sum(
                float(p.volume) * float(p.price_current or p.price_open) * usd_per_unit
                for p in positions
            )
            new_exposure = adjusted_size * proposal.entry_price * usd_per_unit
        else:
            existing_exposure = sum(
                (float(p.volume) * float(p.price_open) * usd_per_unit) / leverage
                for p in positions
            )
            new_exposure = (adjusted_size * proposal.entry_price * usd_per_unit) / leverage

        if autonomous_balance_profile and exposure_mode == "margin":
            # MT5 free_margin is already net of existing positions and pending
            # broker reservations. Allocate at most 80% of that live amount to
            # this order, preserving the remainder as a margin buffer.
            free_margin = float(account.free_margin)
            utilization_pct = float(
                getattr(settings, "autonomous_demo_max_free_margin_utilization_pct", 80.0)
            )
            utilization_pct = min(max(utilization_pct, 0.0), 80.0)
            margin_budget = (
                free_margin * utilization_pct / 100.0
                if math.isfinite(free_margin) and free_margin > 0 else 0.0
            )
            broker_used_margin = float(account.margin or 0.0)
            if not math.isfinite(broker_used_margin) or broker_used_margin < 0:
                broker_used_margin = 0.0
            used_margin = max(broker_used_margin, existing_exposure)
            exposure_limit_usd = used_margin + margin_budget
            total_exposure_usd = used_margin + new_exposure
            if margin_budget <= 0 or new_exposure > margin_budget + 0.01:
                violations.append(
                    f"New XAUUSD margin requirement {new_exposure:.2f} USD exceeds "
                    f"{utilization_pct:.1f}% of available MT5 free margin "
                    f"({margin_budget:.2f} USD); at least "
                    f"{100.0 - utilization_pct:.1f}% is reserved."
                )
        else:
            exposure_limit_usd = (
                risk_capital * (settings.max_total_exposure_pct / 100.0)
                if risk_capital > 0 else 0.0
            )
            total_exposure_usd = existing_exposure + new_exposure
            if exposure_limit_usd > 0 and total_exposure_usd > exposure_limit_usd:
                violations.append(
                    f"Total {exposure_mode} exposure ({total_exposure_usd:.2f} USD) "
                    f"would exceed {settings.max_total_exposure_pct}% of risk balance "
                    f"({exposure_limit_usd:.2f} USD)"
                )

        # --- Maximum risk per trade ---
        risk_pct = (actual_risk_usd / risk_capital * 100.0) if risk_capital > 0 else 0.0
        if risk_pct > settings.max_risk_per_trade_pct + 1e-6:
            violations.append(
                f"Risk per trade {risk_pct:.2f}% exceeds maximum {settings.max_risk_per_trade_pct:.2f}%"
            )

        # --- Maximum daily loss ---
        if daily_loss_limit_usd > 0:
            if daily_loss_mag >= daily_loss_limit_usd:
                violations.append(
                    f"Daily loss limit already reached ({daily_loss_mag:.2f} >= {daily_loss_limit_usd:.2f} USD)"
                )
            elif daily_loss_mag + actual_risk_usd > daily_loss_limit_usd:
                violations.append(
                    f"Trade risk would exceed daily loss limit "
                    f"({daily_loss_mag + actual_risk_usd:.2f} > {daily_loss_limit_usd:.2f} USD)"
                )

        # --- Maximum drawdown ---
        if max_dd_pct > 0 and current_dd_pct >= max_dd_pct:
            violations.append(
                f"Max drawdown limit reached ({current_dd_pct:.2f}% >= {max_dd_pct:.2f}%)"
            )

        # --- Spread limit (stricter for scalping) ---
        is_scalp = getattr(proposal, "setup_type", SetupType.SETUP) == SetupType.SCALP
        max_spread = (
            float(getattr(settings, "max_scalp_spread_points", settings.max_spread_points))
            if is_scalp
            else float(settings.max_spread_points)
        )
        if spread_points is not None and max_spread > 0 and spread_points > max_spread:
            violations.append(
                f"Spread {spread_points:.1f} points exceeds maximum {max_spread:.1f} points"
                + (" (scalp limit)" if is_scalp else "")
            )

        # --- Slippage limit ---
        prop_slippage = float(getattr(proposal, "slippage_points", 0.0) or 0.0)
        if settings.max_slippage_points > 0 and prop_slippage > settings.max_slippage_points:
            violations.append(
                f"Slippage {prop_slippage:.1f} points exceeds maximum {settings.max_slippage_points:.1f} points"
            )

        # --- Risk/reward ratio ---
        if computed_rr < settings.min_risk_reward_ratio - 1e-6:
            violations.append(
                f"Risk/reward {computed_rr:.2f} below minimum {settings.min_risk_reward_ratio:.2f}"
            )

        # --- News blackout ---
        if news_blackout_active:
            violations.append("High-impact news blackout window is active")

        # --- Duplicate order protection ---
        if existing_proposal_for_symbol:
            violations.append(f"An active proposal already exists for {proposal.symbol}")
        for order in orders:
            if getattr(order, "symbol", None) == proposal.symbol:
                violations.append(f"Pending order already exists for {proposal.symbol}")
                break

        passed = len(violations) == 0
        final_adj = min(adjusted_size, max_lot) if max_lot > 0 else 0.0
        final_risk = stop_distance * final_adj * usd_per_unit if stop_distance > 0 else actual_risk_usd

        return self._result(
            passed=passed,
            violations=violations,
            warnings=warnings,
            max_position_size_lots=max_lot,
            adjusted_position_size_lots=round(final_adj, 4),
            risk_amount_usd=round(final_risk, 2),
            daily_loss_usd=round(daily_loss_mag, 2),
            daily_loss_limit_usd=round(daily_loss_limit_usd, 2),
            total_exposure_usd=round(total_exposure_usd, 2),
            exposure_limit_usd=round(exposure_limit_usd, 2),
            open_positions_count=total_open,
            max_positions=max_positions,
            current_drawdown_pct=round(current_dd_pct, 2),
            max_drawdown_pct=round(max_dd_pct, 2),
        )

    def _max_lot_from_risk(
        self,
        equity: float,
        stop_distance: float,
        contract_size: float = 100.0,
        lot_step: float = 0.01,
        spec_max: float = 500.0,
    ) -> float:
        if equity <= 0 or stop_distance <= 0 or contract_size <= 0:
            return 0.0
        max_risk_usd = equity * (self.settings.max_risk_per_trade_pct / 100.0)
        risk_per_lot = stop_distance * contract_size
        raw_lot = max_risk_usd / risk_per_lot
        step = lot_step if lot_step > 0 else 0.01
        floored = math.floor((raw_lot + 1e-12) / step) * step
        return max(0.0, min(round(floored, 4), spec_max))

    def _result(
        self,
        *,
        passed: bool,
        violations: list[str],
        warnings: list[str] | None = None,
        max_position_size_lots: float = 0.0,
        adjusted_position_size_lots: float = 0.0,
        risk_amount_usd: float = 0.0,
        daily_loss_usd: float = 0.0,
        daily_loss_limit_usd: float = 0.0,
        total_exposure_usd: float = 0.0,
        exposure_limit_usd: float = 0.0,
        open_positions_count: int = 0,
        max_positions: int = 0,
        current_drawdown_pct: float = 0.0,
        max_drawdown_pct: float = 0.0,
    ) -> RiskCheckResult:
        return RiskCheckResult(
            passed=passed,
            violations=violations,
            warnings=warnings or [],
            max_position_size_lots=max_position_size_lots,
            adjusted_position_size_lots=adjusted_position_size_lots,
            risk_amount_usd=risk_amount_usd,
            daily_loss_used_usd=daily_loss_usd,
            daily_loss_limit_usd=daily_loss_limit_usd,
            exposure_used_usd=total_exposure_usd,
            exposure_limit_usd=exposure_limit_usd,
            open_positions_count=open_positions_count,
            max_positions=max_positions,
            current_drawdown_pct=current_drawdown_pct,
            max_drawdown_pct=max_drawdown_pct,
            timestamp=datetime.now(timezone.utc),
        )

    def can_trade_today(
        self,
        account: BrokerAccount,
        daily_loss_usd: float = 0.0,
        peak_equity: float | None = None,
        daily_loss_reference_equity: float | None = None,
    ) -> tuple[bool, str | None]:
        settings = self.settings
        if settings.emergency_shutdown:
            return False, "Emergency shutdown active"
        if not account.trade_allowed:
            return False, "Account trading is disabled by broker"
        if account.equity <= 0:
            return False, "Account equity is zero or negative"
        loss_mag = max(0.0, abs(daily_loss_usd)) if daily_loss_usd < 0 else max(0.0, daily_loss_usd)
        balance = float(account.balance)
        autonomous_balance_profile = (
            str(getattr(settings, "broker_type", "")).lower() == "mt5_demo"
            and bool(getattr(settings, "autonomous_strategy_radar_execution", False))
        )
        balance_capital = (
            balance if math.isfinite(balance) and balance > 0
            else (0.0 if autonomous_balance_profile else float(account.equity))
        )
        if autonomous_balance_profile and balance_capital <= 0:
            return False, "Current MT5 account balance is unavailable for autonomous risk sizing."
        loss_reference_equity = (
            balance_capital
            if autonomous_balance_profile
            else (
                float(daily_loss_reference_equity)
                if daily_loss_reference_equity is not None and float(daily_loss_reference_equity) > 0
                else float(account.equity)
            )
        )
        daily_loss_limit = loss_reference_equity * (settings.max_daily_loss_pct / 100.0)
        if daily_loss_limit > 0 and loss_mag >= daily_loss_limit:
            return False, f"Daily loss limit reached ({loss_mag:.2f} >= {daily_loss_limit:.2f} USD)"

        if autonomous_balance_profile:
            # This profile deliberately has no historical peak-equity order pause.
            # Current floating loss is measured from current balance for telemetry only.
            dd_pct = (
                max(0.0, balance_capital - float(account.equity)) / balance_capital * 100.0
                if balance_capital > 0 else 0.0
            )
            max_dd = 0.0
        else:
            ref_peak = max(float(peak_equity or account.equity), account.equity)
            dd_pct = ((ref_peak - account.equity) / ref_peak * 100.0) if ref_peak > 0 else 0.0
            max_dd = float(getattr(settings, "max_drawdown_pct", 10.0))
        if max_dd > 0 and dd_pct >= max_dd:
            return False, f"Max drawdown limit reached ({dd_pct:.2f}% >= {max_dd:.2f}%)"
        return True, None