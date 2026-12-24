"""Stage 5: Decision engine.

Combines technical TradeSignals (Stage 4) -- in either SETUP or SCALP mode --
with live broker pricing/candles and fundamental assessment (Stage 2 macro,
news, CFTC positioning) to produce structured TradeProposal objects.

The decision engine NEVER executes trades; it only generates proposals and
runs a preliminary deterministic risk preview.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from ..config import get_settings
from .broker import Broker, create_broker, normalize_volume
from .journal import TradeJournal
from .risk import RiskEngine
from .strategy import (
    StrategyConfig,
    StrategyEngine,
    make_scalp_config,
    make_setup_config,
)
from .types import (
    BrokerAccount,
    BrokerPrice,
    FundamentalAssessment,
    SetupType,
    TradeDirection,
    TradeProposal,
    TradeSignal,
    TradeStatus,
)

log = logging.getLogger(__name__)


class DecisionEngine:
    """Orchestrates broker data + strategy + fundamental assessment -> TradeProposal."""

    def __init__(
        self,
        broker: Broker | None = None,
        strategy_config: StrategyConfig | None = None,
        journal: TradeJournal | None = None,
        settings=None,
    ):
        self.settings = settings or get_settings()
        self.broker = broker or create_broker()
        self.journal = journal
        self.strategy = StrategyEngine(strategy_config or make_setup_config(
            symbol=self.settings.mt5_symbol,
            entry_timeframe=self.settings.setup_entry_timeframe,
            trend_timeframes=self.settings.setup_trend_timeframes,
        ))
        self.risk = RiskEngine(self.settings)

    async def evaluate_market(
        self,
        setup_type: SetupType | None = None,
        timeframe: str | None = None,
        symbol: str | None = None,
        persist: bool = False,
        broker_candles: dict[str, list] | None = None,
    ) -> TradeProposal:
        """Full decision loop: connects broker if needed, evaluates, cleans up only if it connected."""
        already_connected = await self.broker.is_connected()
        if not already_connected:
            await self.broker.connect()
        try:
            return await self._evaluate(
                setup_type=setup_type,
                timeframe=timeframe,
                symbol=symbol,
                persist=persist,
                broker_candles=broker_candles,
            )
        finally:
            if not already_connected:
                await self.broker.disconnect()

    async def evaluate_all(
        self,
        mode: str | None = None,
        symbol: str | None = None,
        persist: bool = False,
    ) -> list[TradeProposal]:
        """Evaluate SETUP, SCALP, or BOTH modes in one broker pass."""
        active_mode = (mode or self.settings.trade_mode or "both").lower()
        targets: list[SetupType] = []
        if active_mode in ("setup", "both"):
            targets.append(SetupType.SETUP)
        if active_mode in ("scalp", "both"):
            targets.append(SetupType.SCALP)
        if not targets:
            targets = [SetupType.SETUP]

        already_connected = await self.broker.is_connected()
        if not already_connected:
            await self.broker.connect()
        try:
            proposals = []
            for st in targets:
                proposals.append(await self._evaluate(setup_type=st, symbol=symbol, persist=persist))
            return proposals
        finally:
            if not already_connected:
                await self.broker.disconnect()

    def _build_strategy_for(self, setup_type: SetupType | None, timeframe: str | None, symbol: str) -> StrategyEngine:
        if setup_type is None and timeframe is None:
            return self.strategy
        st = setup_type or self.strategy.config.setup_type
        if st == SetupType.SCALP:
            cfg = make_scalp_config(
                symbol=symbol,
                entry_timeframe=timeframe or self.settings.scalp_entry_timeframe,
                trend_timeframes=self.settings.scalp_trend_timeframes,
            )
        else:
            cfg = make_setup_config(
                symbol=symbol,
                entry_timeframe=timeframe or self.settings.setup_entry_timeframe,
                trend_timeframes=self.settings.setup_trend_timeframes,
            )
        return StrategyEngine(cfg)

    async def _evaluate(
        self,
        setup_type: SetupType | None = None,
        timeframe: str | None = None,
        symbol: str | None = None,
        persist: bool = False,
        broker_candles: dict[str, list] | None = None,
    ) -> TradeProposal:
        settings = self.settings
        trade_symbol = symbol or self.strategy.config.symbol or settings.mt5_symbol
        if str(trade_symbol).strip().upper() != "XAUUSD":
            raise ValueError("BULLIONYX is XAUUSD-only; other trading symbols are blocked.")
        trade_symbol = "XAUUSD"
        strat = self._build_strategy_for(setup_type, timeframe, trade_symbol)
        cfg = strat.config

        # --- Step 1: Live broker snapshot (broker-first priority) ---
        price = await self.broker.get_price(trade_symbol)
        account = await self.broker.get_account()
        spec = await self.broker.get_instrument_spec(trade_symbol)
        all_positions = await self.broker.get_positions()
        pending_orders = await self.broker.get_orders(trade_symbol)

        cfg.point = spec.point if spec.point > 0 else 0.01
        cfg.digits = spec.digits if spec.digits >= 0 else 2
        stale = price.is_stale(settings.max_tick_age_seconds)

        # --- Step 2: Pull live broker candles (fallback to DB inside strategy if empty) ---
        if broker_candles is None:
            entry_candles = await self.broker.get_candles(trade_symbol, cfg.entry_timeframe, count=200)
            trend_candles: dict[str, list] = {}
            for tf in cfg.trend_timeframes:
                tf_bars = await self.broker.get_candles(trade_symbol, tf, count=120)
                if tf_bars:
                    trend_candles[tf] = tf_bars
        else:
            # Use the caller's validated live-broker snapshot verbatim. This
            # also prevents a silent PostgreSQL candle fallback in dry-run.
            entry_candles = list(broker_candles.get(cfg.entry_timeframe, []))
            trend_candles = {
                tf: list(broker_candles.get(tf, []))
                for tf in cfg.trend_timeframes
                if broker_candles.get(tf)
            }

        if entry_candles:
            signal = strat.analyze_candles(
                candles=entry_candles,
                trend_candles=trend_candles or None,
                spread_points=price.spread_points,
                live_bid=price.bid,
                live_ask=price.ask,
                use_rag=cfg.include_rag_context,
            )
        elif broker_candles is not None:
            signal = strat.analyze_candles(
                candles=entry_candles,
                trend_candles=trend_candles or None,
                spread_points=price.spread_points,
                live_bid=price.bid,
                live_ask=price.ask,
                use_rag=cfg.include_rag_context,
            )
        else:
            signal = strat.analyze(
                spread_points=price.spread_points,
                live_bid=price.bid,
                live_ask=price.ask,
            )

        # --- Step 3: Fundamental assessment (lightweight for scalps) ---
        if cfg.setup_type == SetupType.SETUP:
            fundamental = await self._assess_fundamental(trade_symbol, account, price)
        else:
            fundamental = FundamentalAssessment(
                net_bias="neutral",
                confidence=0.0,
                news_risk="low",
                timestamp=datetime.now(timezone.utc),
            )

        # --- Step 4: Build TradeProposal with exact broker-normalized lot sizing ---
        proposal_id = f"prop-{uuid.uuid4().hex[:12]}"
        direction = signal.direction
        entry_price = signal.entry_price
        stop_loss = signal.stop_loss
        take_profit = signal.take_profit

        if stale and direction in (TradeDirection.BUY, TradeDirection.SELL):
            direction = TradeDirection.NO_TRADE
            signal.reasoning += f"; Quote stale (> {settings.max_tick_age_seconds:.0f}s)"

        position_size_lots = 0.0
        risk_amount_usd = 0.0
        risk_reward_ratio = 0.0

        if direction in (TradeDirection.BUY, TradeDirection.SELL) and entry_price is not None and stop_loss is not None:
            # Refresh live quote after strategy/fundamental analysis to avoid latency-induced slippage
            try:
                fresh_price = await self.broker.get_price(trade_symbol)
                if not fresh_price.is_stale(settings.max_tick_age_seconds):
                    price = fresh_price
            except Exception:
                pass
            # Re-anchor entry to live executable side (ask for BUY, bid for SELL)
            live_entry = price.ask if direction == TradeDirection.BUY else price.bid
            raw_sl_dist = abs(entry_price - stop_loss)
            raw_tp_dist = abs((take_profit or entry_price) - entry_price)
            entry_price = round(live_entry, spec.digits)
            if direction == TradeDirection.BUY:
                stop_loss = round(entry_price - raw_sl_dist, spec.digits)
                if take_profit is not None:
                    take_profit = round(entry_price + raw_tp_dist, spec.digits)
            else:
                stop_loss = round(entry_price + raw_sl_dist, spec.digits)
                if take_profit is not None:
                    take_profit = round(entry_price - raw_tp_dist, spec.digits)

            stop_distance = abs(entry_price - stop_loss)
            contract_size = spec.contract_size if spec.contract_size > 0 else 100.0
            usd_per_unit = (
                (spec.tick_value / spec.tick_size)
                if (spec.tick_value > 0 and spec.tick_size > 0)
                else contract_size
            )
            risk_per_lot_usd = stop_distance * usd_per_unit
            max_risk_usd = max(0.0, account.equity * (settings.max_risk_per_trade_pct / 100.0))

            if risk_per_lot_usd > 0 and max_risk_usd > 0:
                raw_lots = max_risk_usd / risk_per_lot_usd
                position_size_lots = normalize_volume(raw_lots, spec)
                risk_amount_usd = round(position_size_lots * risk_per_lot_usd, 2)

            if stop_distance > 0 and take_profit is not None:
                risk_reward_ratio = round(abs(take_profit - entry_price) / stop_distance, 2)

        conflicting = self._identify_conflicts(signal, fundamental)
        if cfg.setup_type == SetupType.SETUP and fundamental.net_bias != "neutral":
            if (direction == TradeDirection.BUY and fundamental.net_bias == "bearish") or (
                direction == TradeDirection.SELL and fundamental.net_bias == "bullish"
            ):
                # Slight confidence haircut when macro strongly disagrees (risk engine still governs)
                signal.confidence = round(max(0.0, signal.confidence * 0.85), 3)

        reasoning_parts = [signal.reasoning]
        if fundamental.net_bias != "neutral":
            reasoning_parts.append(f"Fundamental bias: {fundamental.net_bias} (conf={fundamental.confidence:.2f})")
        if conflicting:
            reasoning_parts.append(f"Conflicts: {'; '.join(conflicting)}")
        if signal.market_conditions:
            reasoning_parts.append(
                f"Regime={signal.market_conditions.condition.value} "
                f"session={signal.market_conditions.session} "
                f"spread={price.spread_points:.1f}pts"
            )

        evidence = list(signal.evidence)
        if fundamental.supporting_factors:
            evidence.append("Macro supporting: " + "; ".join(fundamental.supporting_factors))
        if fundamental.opposing_factors:
            evidence.append("Macro opposing: " + "; ".join(fundamental.opposing_factors))

        is_tradable = direction in (TradeDirection.BUY, TradeDirection.SELL) and position_size_lots >= spec.min_lot
        status = TradeStatus.PENDING_APPROVAL if is_tradable else TradeStatus.CANCELLED
        rejection_reason = None if is_tradable else ("No trade signal" if direction == TradeDirection.NO_TRADE else "Calculated position size below broker minimum lot")

        proposal = TradeProposal(
            proposal_id=proposal_id,
            symbol=spec.symbol or trade_symbol,
            direction=direction,
            entry_price=round(entry_price, spec.digits) if entry_price is not None else None,
            stop_loss=round(stop_loss, spec.digits) if stop_loss is not None else None,
            take_profit=round(take_profit, spec.digits) if take_profit is not None else None,
            position_size_lots=position_size_lots,
            risk_amount_usd=risk_amount_usd,
            risk_reward_ratio=risk_reward_ratio,
            confidence=signal.confidence,
            reasoning="; ".join(reasoning_parts),
            evidence=evidence,
            technical_signal=signal,
            fundamental_assessment=fundamental,
            conflicting_evidence=conflicting,
            market_conditions=signal.market_conditions,
            status=status,
            rejection_reason=rejection_reason,
            setup_type=cfg.setup_type,
            timeframe=cfg.entry_timeframe,
            invalidation=signal.invalidation,
            contract_size=spec.contract_size if spec.contract_size > 0 else 100.0,
            timestamp=datetime.now(timezone.utc),
        )

        # Preliminary deterministic risk check
        if is_tradable:
            daily_loss = await self.journal.get_daily_loss_usd() if self.journal else 0.0
            if self.journal:
                if persist:
                    peak_eq = self.journal.update_peak_equity(account.equity)
                else:
                    stored_peak = float(self.journal.get_state("peak_equity", 0.0) or 0.0)
                    peak_eq = max(stored_peak, float(account.equity))
            else:
                peak_eq = account.equity
            risk_preview = self.risk.check_proposal(
                proposal=proposal,
                account=account,
                positions=all_positions,
                orders=pending_orders,
                spread_points=price.spread_points,
                daily_loss_usd=daily_loss,
                news_blackout_active=(fundamental.news_risk == "high" and cfg.setup_type == SetupType.SCALP),
                spec=spec,
                peak_equity=peak_eq,
            )
            if not risk_preview.passed:
                proposal.status = TradeStatus.REJECTED_RISK
                proposal.rejection_reason = "; ".join(risk_preview.violations)

        if persist and self.journal is not None and proposal.direction != TradeDirection.NO_TRADE:
            self.journal.save_proposal(proposal)

        log.info(
            "Decision [%s/%s]: %s %s %.2f lots @ %s (SL=%s TP=%s conf=%.2f RR=%.2f status=%s)",
            proposal.setup_type.value,
            proposal.timeframe,
            proposal.direction.value,
            proposal.symbol,
            proposal.position_size_lots,
            proposal.entry_price,
            proposal.stop_loss,
            proposal.take_profit,
            proposal.confidence,
            proposal.risk_reward_ratio,
            proposal.status.value,
        )
        return proposal

    async def _assess_fundamental(
        self,
        symbol: str,
        account: BrokerAccount,
        price: BrokerPrice,
    ) -> FundamentalAssessment:
        from .strategy import _pg_quick_check  # noqa: PLC0415

        assessment = FundamentalAssessment(timestamp=datetime.now(timezone.utc))
        if not _pg_quick_check():
            assessment.news_risk = "low"
            return assessment

        try:
            from ..db import connect  # noqa: PLC0415

            def _latest_pair(provider: str, series_id: str) -> tuple[float | None, float | None]:
                with connect() as conn:
                    rows = conn.execute(
                        """SELECT value FROM market_observations
                           WHERE provider=%s AND series_id=%s AND value IS NOT NULL
                           ORDER BY observed_at DESC LIMIT 2""",
                        (provider, series_id),
                    ).fetchall()
                if not rows:
                    return None, None
                latest = float(rows[0]["value"])
                prev = float(rows[1]["value"]) if len(rows) > 1 else None
                return latest, prev

            # Real yields (DFII10): rising hurts non-yielding gold; falling supports it
            ry_now, ry_prev = _latest_pair("fred", "DFII10")
            if ry_now is not None:
                if ry_prev is not None and ry_now != ry_prev:
                    assessment.real_yields = "rising" if ry_now > ry_prev else "falling"
                else:
                    assessment.real_yields = "rising" if ry_now > 1.5 else ("falling" if ry_now < 0.0 else "stable")

            # US Dollar Index (DTWEXBGS)
            dx_now, dx_prev = _latest_pair("fred", "DTWEXBGS")
            if dx_now is not None:
                if dx_prev is not None and dx_now != dx_prev:
                    assessment.dollar_strength = "strong" if dx_now > dx_prev else "weak"
                else:
                    assessment.dollar_strength = "strong" if dx_now > 115 else ("weak" if dx_now < 105 else "neutral")

            # Inflation momentum (CPIAUCSL trend rather than raw index level)
            cpi_now, cpi_prev = _latest_pair("fred", "CPIAUCSL")
            if cpi_now is not None:
                if cpi_prev is not None and cpi_prev > 0:
                    mom_pct = (cpi_now / cpi_prev - 1.0) * 100.0
                    assessment.inflation_pressure = "high" if mom_pct > 0.3 else ("moderate" if mom_pct > 0.1 else "low")
                else:
                    assessment.inflation_pressure = "moderate"

            # Fed funds rate (DFF)
            dff_now, dff_prev = _latest_pair("fred", "DFF")
            if dff_now is not None:
                if dff_prev is not None and abs(dff_now - dff_prev) >= 0.05:
                    assessment.fed_policy = "hawkish" if dff_now > dff_prev else "dovish"
                else:
                    assessment.fed_policy = "hawkish" if dff_now > 4.5 else ("dovish" if dff_now < 2.0 else "neutral")

            # Unemployment (UNRATE)
            un_now, un_prev = _latest_pair("fred", "UNRATE")
            if un_now is not None:
                if un_prev is not None and un_now != un_prev:
                    assessment.employment = "weak" if un_now > un_prev else "strong"
                else:
                    assessment.employment = "strong" if un_now < 4.0 else ("weak" if un_now > 5.5 else "neutral")

            # VIX market stress
            vix_now, _ = _latest_pair("fred", "VIXCLS")
            if vix_now is not None:
                assessment.vix_market_stress = "elevated" if vix_now > 25 else ("normal" if vix_now > 15 else "low")

            # CFTC positioning
            with connect() as conn:
                row = conn.execute(
                    """SELECT value FROM market_observations
                       WHERE provider='cftc' AND series_id LIKE 'GOLD:%:noncommercial_net'
                       ORDER BY observed_at DESC LIMIT 1"""
                ).fetchone()
                if row and row["value"] is not None:
                    val = float(row["value"])
                    if val > 200000:
                        assessment.cftc_positioning = "crowded_long"
                    elif val < 0:
                        assessment.cftc_positioning = "crowded_short"
                    else:
                        assessment.cftc_positioning = "neutral"
        except Exception as exc:
            log.debug("Macro DB assessment skipped: %s", exc)

        # News volume check (best effort)
        try:
            from ..market_intelligence import market_status  # noqa: PLC0415
            ns = market_status()
            recent_news = sum(int(n["records"]) for n in ns.get("news", []))
            assessment.news_risk = "high" if recent_news > 200 else ("medium" if recent_news > 25 else "low")
        except Exception:
            assessment.news_risk = "low"

        bullish = bearish = 0
        if assessment.real_yields == "falling":
            bullish += 1
            assessment.supporting_factors.append("Falling real yields support gold")
        elif assessment.real_yields == "rising":
            bearish += 1
            assessment.opposing_factors.append("Rising real yields pressure gold")

        if assessment.dollar_strength == "weak":
            bullish += 1
            assessment.supporting_factors.append("Weakening US dollar supports gold")
        elif assessment.dollar_strength == "strong":
            bearish += 1
            assessment.opposing_factors.append("Strengthening US dollar pressures gold")

        if assessment.inflation_pressure == "high":
            bullish += 1
            assessment.supporting_factors.append("Elevated inflation momentum supports gold")

        if assessment.fed_policy == "dovish":
            bullish += 1
            assessment.supporting_factors.append("Dovish Fed stance supports gold")
        elif assessment.fed_policy == "hawkish":
            bearish += 1
            assessment.opposing_factors.append("Hawkish Fed stance pressures gold")

        if assessment.employment == "weak":
            bullish += 1
            assessment.supporting_factors.append("Softening labor market supports gold")
        elif assessment.employment == "strong":
            bearish += 1
            assessment.opposing_factors.append("Tight labor market pressures gold")

        if assessment.vix_market_stress == "elevated":
            bullish += 1
            assessment.supporting_factors.append("Elevated VIX / safe-haven bid")

        if assessment.cftc_positioning == "crowded_short":
            bullish += 1
            assessment.supporting_factors.append("Net-short speculative positioning (short-squeeze risk)")
        elif assessment.cftc_positioning == "crowded_long":
            bearish += 1
            assessment.opposing_factors.append("Crowded long futures positioning (contrarian risk)")

        if bullish > bearish:
            assessment.net_bias = "bullish"
        elif bearish > bullish:
            assessment.net_bias = "bearish"
        else:
            assessment.net_bias = "neutral"

        total = bullish + bearish
        assessment.confidence = round(abs(bullish - bearish) / total, 2) if total > 0 else 0.0
        return assessment

    def _identify_conflicts(
        self,
        signal: TradeSignal,
        fundamental: FundamentalAssessment,
    ) -> list[str]:
        conflicts: list[str] = []
        if signal.direction == TradeDirection.BUY and fundamental.net_bias == "bearish":
            conflicts.append("Technical bullish vs fundamental bearish")
        elif signal.direction == TradeDirection.SELL and fundamental.net_bias == "bullish":
            conflicts.append("Technical bearish vs fundamental bullish")
        if signal.market_conditions and signal.market_conditions.condition.value == "volatile":
            conflicts.append("High volatility regime")
        if fundamental.news_risk == "high":
            conflicts.append("Elevated news volume")
        if fundamental.cftc_positioning == "crowded_long" and signal.direction == TradeDirection.BUY:
            conflicts.append("Crowded long CFTC positioning")
        if fundamental.cftc_positioning == "crowded_short" and signal.direction == TradeDirection.SELL:
            conflicts.append("Crowded short CFTC positioning")
        return conflicts
