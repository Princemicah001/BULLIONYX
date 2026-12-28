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
from .ai_analyst import AITradingAnalyst, summarize_candles
from .strategy import (
    StrategyConfig,
    StrategyEngine,
    make_scalp_config,
    make_setup_config,
)
from .strategy_performance import build_strategy_performance, rank_strategy_candidates
from .strategy_outcomes import summarize_shadow_strategy_outcomes
from .types import (
    BrokerAccount,
    BrokerPrice,
    FundamentalAssessment,
    MarketCondition,
    MarketConditions,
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
        self.ai_analyst = AITradingAnalyst(self.settings, journal=self.journal)

    @staticmethod
    def _matching_strategy_trigger(candidates: list[dict], direction: str) -> dict | None:
        """Return a current, direction-aligned deterministic Strategy Brain trigger."""
        expected = str(direction or "").strip().lower()
        if expected not in {"buy", "sell"}:
            return None
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if (
                str(candidate.get("state", "")).upper() == "TRIGGERED"
                and str(candidate.get("direction", "")).strip().lower() == expected
            ):
                return candidate
        return None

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
            trend_candles: dict[str, list] = {}
            try:
                entry_candles = await self.broker.get_candles(
                    trade_symbol, cfg.entry_timeframe, count=200
                )
            except Exception as exc:
                if not settings.ai_trader_enabled:
                    raise
                entry_candles = []
                log.warning(
                    "AI market review has no %s broker history: %s",
                    cfg.entry_timeframe, exc,
                )
            for tf in cfg.trend_timeframes:
                try:
                    tf_bars = await self.broker.get_candles(trade_symbol, tf, count=120)
                except Exception as exc:
                    if not settings.ai_trader_enabled:
                        raise
                    tf_bars = []
                    log.warning("AI market review has no %s broker history: %s", tf, exc)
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

        if settings.ai_trader_enabled:
            # Do not invoke the old hard-coded weighted strategy on the AI path.
            # The placeholder is replaced below by the Groq analyst result.
            signal = TradeSignal(
                signal_id=f"pending-ai-{uuid.uuid4().hex[:8]}",
                symbol=trade_symbol,
                direction=TradeDirection.NO_TRADE,
                entry_price=None,
                stop_loss=None,
                take_profit=None,
                confidence=0.0,
                reasoning="Awaiting the primary Groq XAUUSD analyst.",
                setup_type=cfg.setup_type,
                timeframe=cfg.entry_timeframe,
                source="awaiting_ai_analyst",
            )
        elif entry_candles:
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

        # Gather the broker's own multi-timeframe bars for the AI analyst.
        # A caller-supplied dry-run snapshot is used verbatim; no database candle
        # fallback is allowed to masquerade as live broker data.
        ai_candles: dict[str, list] = {}
        if settings.ai_trader_enabled:
            if broker_candles is not None:
                ai_candles = {tf: list(rows) for tf, rows in broker_candles.items()}
            else:
                ai_candles = {cfg.entry_timeframe: list(entry_candles or [])}
                ai_candles.update({tf: list(rows) for tf, rows in trend_candles.items()})
                for ai_tf in ("M1", "M5", "M15", "H1", "H4", "D1"):
                    if ai_tf not in ai_candles:
                        try:
                            ai_candles[ai_tf] = await self.broker.get_candles(
                                trade_symbol, ai_tf,
                                count=180 if ai_tf in {"M1", "M5"} else 150,
                            )
                        except Exception as exc:
                            ai_candles[ai_tf] = []
                            log.warning(
                                "AI market review cannot fetch optional/core %s history: %s",
                                ai_tf, exc,
                            )

        # --- Step 3: Fundamental assessment for both SETUP and SCALP ---
        fundamental = await self._assess_fundamental(trade_symbol, account, price)

        # Feed fresh deterministic radar evidence into the analyst. In the
        # aggressive autonomous demo profile, one aligned trigger is also a
        # mandatory entry gate; a model score alone can never authorise a trade.
        fresh_strategy_candidates: list[dict] = []
        if self.journal is not None:
            try:
                brain = self.journal.get_state("xau_strategy_brain_state", {})
                fresh = []
                for candidate in (brain.get("candidates", []) if isinstance(brain, dict) else []):
                    if not isinstance(candidate, dict) or candidate.get("state") != "TRIGGERED":
                        continue
                    try:
                        source_at = datetime.fromisoformat(
                            str(candidate.get("source_bar_at", "")).replace("Z", "+00:00")
                        )
                        if source_at.tzinfo is None:
                            source_at = source_at.replace(tzinfo=timezone.utc)
                        age = max(0.0, (datetime.now(timezone.utc) - source_at.astimezone(timezone.utc)).total_seconds())
                        from .strategy_brain import SECONDS as _BRAIN_SECONDS
                        ttl = 2 * _BRAIN_SECONDS.get(str(candidate.get("timeframe", "M15")), 900)
                    except (TypeError, ValueError):
                        continue
                    if age <= ttl:
                        fresh.append((age, candidate))
                fresh.sort(key=lambda item: item[0])
                fresh_strategy_candidates = [candidate for _, candidate in fresh]
                # Feed context-linked outcomes back to the analyst. Small samples
                # remain neutral and can never override the deterministic risk engine.
                try:
                    prior_records = await self.journal.get_all(limit=5000)
                    performance_rows = build_strategy_performance(prior_records, min_sample_size=30)
                    performance_by_id = {
                        row["strategy_id"]: row for row in performance_rows
                    }
                    shadow_state = self.journal.get_state("xau_strategy_outcomes", {})
                    shadow_closed = (
                        shadow_state.get("closed", [])
                        if isinstance(shadow_state, dict) else []
                    )
                    shadow_rows = summarize_shadow_strategy_outcomes(
                        shadow_closed,
                        min_sample_size=30,
                    )
                    shadow_by_id = {
                        row["strategy_id"]: row for row in shadow_rows
                    }
                    ranked_candidates = rank_strategy_candidates(
                        [candidate for _, candidate in fresh],
                        shadow_by_id,
                        min_sample_size=30,
                    )
                    for ranked_candidate in ranked_candidates:
                        ranked_candidate["executed_context_evidence"] = performance_by_id.get(
                            ranked_candidate.get("strategy_id"), {}
                        )
                    ranked_by_event = {
                        row.get("event_key"): row for row in ranked_candidates
                    }
                    fresh = [
                        (age, ranked_by_event.get(candidate.get("event_key"), candidate))
                        for age, candidate in fresh
                    ]
                    fresh.sort(key=lambda item: (
                        -float(item[1].get("performance_evidence", {}).get("ranking_score", 50.0)),
                        item[0],
                    ))
                except Exception as performance_exc:
                    log.warning("Strategy outcome context unavailable; candidates remain unranked: %s", performance_exc)
                for age, candidate in fresh[:8]:
                    factor = (
                        f"Deterministic strategy-radar candidate {candidate.get('strategy_id')} "
                        f"({candidate.get('strategy')}) suggests {candidate.get('direction')} "
                        f"on {candidate.get('timeframe')}; source bar={candidate.get('source_bar_at')}; "
                        f"age={age:.0f}s; reference entry/SL/TP="
                        f"{candidate.get('reference_entry')}/{candidate.get('reference_stop')}/"
                        f"{candidate.get('reference_target')}; R:R={candidate.get('reference_risk_reward')}. "
                        f"Rationale: {candidate.get('rationale')}. It is an unvalidated candidate, not an instruction. "
                        f"Independent shadow outcomes: {candidate.get('performance_evidence', {}).get('closed_trades', 0)} "
                        f"resolved candidate simulations; win rate={candidate.get('performance_evidence', {}).get('win_rate')}; "
                        f"expectancy_R={candidate.get('performance_evidence', {}).get('expectancy_r')}; "
                        f"profit_factor={candidate.get('performance_evidence', {}).get('profit_factor')}; "
                        f"evidence_state={candidate.get('performance_evidence', {}).get('state', 'unproven')}. "
                        f"Executed-trade context co-occurrence: "
                        f"{candidate.get('executed_context_evidence', {}).get('closed_trades', 0)} closed trades. "
                        "Shadow outcomes exclude commission, swap and broker slippage; context association is not causation."
                    )
                    if factor not in fundamental.supporting_factors:
                        fundamental.supporting_factors.append(factor)
                    fundamental.key_events.append(
                        f"Strategy radar {candidate.get('strategy_id')} {candidate.get('direction')} "
                        f"{candidate.get('timeframe')} at {candidate.get('source_bar_at')}"
                    )
                regime = brain.get("realized_volatility_regime", {}) if isinstance(brain, dict) else {}
                if isinstance(regime, dict) and regime.get("label"):
                    fundamental.opposing_factors.append(
                        f"Strategy radar volatility overlay: {regime.get('label')} "
                        f"(advisory multiplier={regime.get('risk_multiplier')}; "
                        "realized ATR proxy, not GVZ; do not treat as calibrated risk sizing)."
                    )
            except Exception as brain_exc:
                log.warning("Could not attach strategy-radar context: %s", brain_exc)


        # The Groq analyst is the primary decision-maker when enabled. The
        # original fixed-weight strategy remains available only as an explicitly
        # disabled-AI fallback; it is not used to veto or manufacture AI signals.
        ai_decision: dict | None = None
        if settings.ai_trader_enabled:
            ai_decision = await self.ai_analyst.analyze_market(
                price=price,
                spec=spec,
                candles=ai_candles,
                fundamental=fundamental,
            )
            if ai_decision.get("news_risk") in {"low", "medium", "high"}:
                fundamental.news_risk = str(ai_decision["news_risk"])
            action = str(ai_decision.get("action", "no_trade")).lower()
            ai_setup = SetupType(str(ai_decision.get("setup_type", "setup")))
            ai_timeframe = str(ai_decision.get("timeframe", "M15")).upper()
            if ai_timeframe not in {"M5", "M15"}:
                ai_timeframe = "M15"
            ai_summary = summarize_candles(ai_candles.get(ai_timeframe, []), ai_timeframe)
            ai_atr = float(ai_summary.get("atr14_usd") or 0.0)
            ai_confidence = max(0.0, min(1.0, float(ai_decision.get("confidence") or 0.0)))
            live_entry = price.ask if action == "buy" else price.bid
            valid_plan, plan_reason = self.ai_analyst.validate_trade_plan(
                decision=ai_decision,
                entry_price=live_entry,
                atr=ai_atr,
                minimum_rr=float(settings.min_risk_reward_ratio),
                minimum_confidence=float(settings.ai_min_confidence),
                maximum_stop_atr=float(settings.ai_max_stop_atr),
            )
            if stale:
                valid_plan, plan_reason = False, (
                    f"Broker quote is stale (> {settings.max_tick_age_seconds:.0f}s); no entry."
                )

            strategy_match = None
            if (
                bool(getattr(settings, "require_strategy_confirmation", False))
                and action in {"buy", "sell"}
            ):
                strategy_match = self._matching_strategy_trigger(
                    fresh_strategy_candidates, action
                )
                if strategy_match is None:
                    valid_plan, plan_reason = False, (
                        "No fresh deterministic Strategy Brain trigger agrees with the "
                        f"AI {action.upper()} direction; entry blocked."
                    )

            direction = (
                TradeDirection.BUY if action == "buy" and valid_plan
                else TradeDirection.SELL if action == "sell" and valid_plan
                else TradeDirection.NO_TRADE
            )
            entry_price = live_entry if direction != TradeDirection.NO_TRADE else None
            stop_loss = take_profit = None
            if direction == TradeDirection.BUY:
                stop_loss = round(live_entry - float(ai_decision["stop_distance_usd"]), spec.digits)
                take_profit = round(live_entry + float(ai_decision["target_distance_usd"]), spec.digits)
            elif direction == TradeDirection.SELL:
                stop_loss = round(live_entry + float(ai_decision["stop_distance_usd"]), spec.digits)
                take_profit = round(live_entry - float(ai_decision["target_distance_usd"]), spec.digits)

            regime_map = {
                "trending": MarketCondition.TRENDING,
                "ranging": MarketCondition.RANGING,
                "volatile": MarketCondition.VOLATILE,
                "unstable": MarketCondition.UNSTABLE,
            }
            market_conditions = MarketConditions(
                condition=regime_map.get(
                    str(ai_decision.get("market_regime", "unstable")).lower(),
                    MarketCondition.UNSTABLE,
                ),
                trend_direction=str(ai_decision.get("trend_direction", "neutral")),
                trend_strength=float(ai_decision.get("trend_strength") or 0.0),
                volatility=min(1.0, ai_atr / max(float(price.mid), 1.0)),
                session="unknown",
                spread=float(price.spread_points),
                timestamp=datetime.now(timezone.utc),
            )
            thesis = str(ai_decision.get("thesis") or "AI analyst supplied no thesis.")
            if action in {"buy", "sell"} and not valid_plan:
                thesis += f" AI plan rejected by deterministic pre-check: {plan_reason}"
            if direction == TradeDirection.NO_TRADE and action == "no_trade":
                plan_reason = thesis
            evidence = [
                f"AI model={self.ai_analyst.model}; conviction={ai_confidence:.2f} (not calibrated win probability)",
                f"Market regime={ai_decision.get('market_regime')}; trend={ai_decision.get('trend_direction')}",
                f"AI evidence quality={ai_decision.get('evidence_quality')}; news risk={ai_decision.get('news_risk')}",
                *[str(x) for x in ai_decision.get("supporting_factors", [])[:8]],
                *[f"Opposing: {x}" for x in ai_decision.get("opposing_factors", [])[:8]],
                *[f"Catalyst: {x}" for x in ai_decision.get("catalysts", [])[:6]],
            ]
            if bool(getattr(settings, "require_strategy_confirmation", False)):
                if strategy_match is not None:
                    evidence.append(
                        "Strategy trigger gate: PASS — "
                        f"{strategy_match.get('strategy_id')} {strategy_match.get('strategy')} "
                        f"{strategy_match.get('direction')} on {strategy_match.get('timeframe')}."
                    )
                else:
                    evidence.append("Strategy trigger gate: BLOCKED — no fresh direction-aligned trigger.")
            if direction == TradeDirection.NO_TRADE:
                evidence.append(f"No-entry reason: {plan_reason}")
            signal = TradeSignal(
                signal_id=f"ai-{uuid.uuid4().hex[:12]}",
                symbol="XAUUSD",
                direction=direction,
                entry_price=entry_price,
                stop_loss=stop_loss,
                take_profit=take_profit,
                confidence=ai_confidence,
                reasoning=thesis if direction != TradeDirection.NO_TRADE else f"{thesis} No-entry: {plan_reason}",
                evidence=evidence,
                market_conditions=market_conditions,
                timeframe_alignment={
                    tf: timeframe_summary.get("trend_hint")
                    for tf, timeframe_summary in ai_decision.get("_timeframes", {}).items()
                } if ai_decision.get("_timeframes") else {
                    tf: summarize_candles(rows, tf).get("trend_hint")
                    for tf, rows in ai_candles.items() if tf in {"M1", "M5", "M15", "H1", "H4"}
                },
                technical_score=ai_confidence,
                setup_type=ai_setup,
                timeframe=ai_timeframe,
                invalidation=str(ai_decision.get("invalidation") or "No active setup."),
                atr=ai_atr,
                timestamp=datetime.now(timezone.utc),
                source="groq_ai_analyst",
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
        if fundamental.net_bias != "neutral":
            if (direction == TradeDirection.BUY and fundamental.net_bias == "bearish") or (
                direction == TradeDirection.SELL and fundamental.net_bias == "bullish"
            ):
                signal.confidence = round(max(0.0, signal.confidence * 0.85), 3)

        # Macro conflict can reduce an AI proposal below its minimum conviction.
        if (
            settings.ai_trader_enabled
            and direction in (TradeDirection.BUY, TradeDirection.SELL)
            and signal.confidence < float(settings.ai_min_confidence)
        ):
            direction = TradeDirection.NO_TRADE
            signal.direction = TradeDirection.NO_TRADE
            signal.reasoning += "; No entry: macro conflict reduced conviction below the configured floor."
            entry_price = stop_loss = take_profit = None
            position_size_lots = risk_amount_usd = risk_reward_ratio = 0.0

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
            setup_type=signal.setup_type,
            timeframe=signal.timeframe,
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
                news_blackout_active=(
                    fundamental.news_risk == "high"
                    and (
                        settings.ai_trader_enabled
                        or signal.setup_type == SetupType.SCALP
                    )
                ),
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

    async def review_open_position(self, position, record) -> dict:
        """Gather broker-first context and request a structured AI hold/close review."""
        if not str(getattr(position, "symbol", "")).upper().replace("/", "").startswith("XAUUSD"):
            return {"action": "hold", "execution_eligible": False, "reason": "Non-XAUUSD position blocked."}
        price = await self.broker.get_price("XAUUSD")
        spec = await self.broker.get_instrument_spec("XAUUSD")
        account = await self.broker.get_account()
        candles = {}
        for tf, count in (
            ("M1", 180), ("M5", 180), ("M15", 150),
            ("H1", 120), ("H4", 120), ("D1", 120),
        ):
            try:
                candles[tf] = await self.broker.get_candles("XAUUSD", tf, count=count)
            except Exception as exc:
                candles[tf] = []
                log.warning("Position review has no %s candle history: %s", tf, exc)
        fundamental = await self._assess_fundamental("XAUUSD", account, price)
        return await self.ai_analyst.review_open_position(
            position=position,
            record=record,
            price=price,
            spec=spec,
            candles=candles,
            fundamental=fundamental,
        )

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
