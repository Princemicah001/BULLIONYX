"""Stage 7: Backtesting, out-of-sample, and walk-forward evaluation engine.

Uses the exact same ``StrategyEngine.analyze_candles()`` logic as live
trading (no lookahead, no duplicated rules), applies realistic spread,
slippage, commission, and swap costs, enforces deterministic daily-loss and
drawdown controls, and resolves ambiguous intrabar SL/TP hits conservatively
(SL first).
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any

from ..config import get_settings
from .broker import normalize_volume
from .journal import _safe_pf
from .strategy import (
    StrategyConfig,
    StrategyEngine,
    _load_candles,
    make_scalp_config,
    make_setup_config,
)
from .types import (
    Candle,
    InstrumentSpec,
    PerformanceMetrics,
    SetupType,
    TradeDirection,
)

log = logging.getLogger(__name__)


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class BacktestEngine:
    """Realistic historical simulator supporting SETUP and SCALP strategies."""

    def __init__(
        self,
        symbol: str = "XAUUSD",
        timeframe: str = "H1",
        initial_equity: float = 10000.0,
        commission_per_lot: float = 7.0,
        slippage_points: float = 1.0,
        spread_points: float = 20.0,
        risk_per_trade_pct: float = 1.0,
        max_daily_loss_pct: float = 5.0,
        max_drawdown_pct: float = 10.0,
        setup_type: SetupType | str = SetupType.SETUP,
        swap_long_per_lot_day: float = 0.0,
        swap_short_per_lot_day: float = 0.0,
        contract_size: float = 100.0,
        point: float = 0.01,
        max_scalp_hold_minutes: int = 30,
        strategy_config: StrategyConfig | None = None,
    ):
        settings = get_settings()
        self.symbol = symbol
        self.timeframe = timeframe
        self.initial_equity = float(initial_equity)
        self.commission_per_lot = float(commission_per_lot)
        self.slippage_points = float(slippage_points)
        self.spread_points = float(spread_points)
        self.risk_per_trade_pct = float(risk_per_trade_pct)
        self.max_daily_loss_pct = float(max_daily_loss_pct)
        self.max_drawdown_pct = float(max_drawdown_pct)
        self.setup_type = SetupType(setup_type) if isinstance(setup_type, str) else setup_type
        self.swap_long_per_lot_day = float(swap_long_per_lot_day)
        self.swap_short_per_lot_day = float(swap_short_per_lot_day)
        self.contract_size = float(contract_size)
        self.point = float(point)
        self.max_scalp_hold_minutes = int(max_scalp_hold_minutes if max_scalp_hold_minutes else settings.scalp_max_hold_minutes)
        self._spec = InstrumentSpec(
            symbol=symbol,
            contract_size=self.contract_size,
            point=self.point,
            min_lot=0.01,
            max_lot=500.0,
            lot_step=0.01,
        )

        if strategy_config is not None:
            self.config = strategy_config
        elif self.setup_type == SetupType.SCALP:
            self.config = make_scalp_config(symbol=symbol, entry_timeframe=timeframe, trend_timeframes=[])
        else:
            self.config = make_setup_config(symbol=symbol, entry_timeframe=timeframe, trend_timeframes=[])
        self.config.include_rag_context = False
        self.config.require_trend_alignment = False
        self.config.point = self.point

        self.strategy = StrategyEngine(self.config)
        self.reset()

    def reset(self) -> None:
        self.equity = self.initial_equity
        self.peak_equity = self.initial_equity
        self.daily_loss = 0.0  # positive USD loss magnitude for current UTC day
        self.last_date = None
        self.trades: list[dict[str, Any]] = []
        self.open_trade: dict[str, Any] | None = None
        self.equity_curve: list[dict[str, Any]] = []

    def _load_history(self, limit: int = 5000) -> list[Candle]:
        return _load_candles(self.symbol, self.timeframe, limit=limit)

    def run(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        candles: list[Candle] | None = None,
    ) -> PerformanceMetrics:
        """Run single-pass historical backtest with zero lookahead."""
        self.reset()
        history = list(candles) if candles is not None else self._load_history()
        if start_date:
            sd = _parse_iso(start_date)
            history = [c for c in history if _aware(c.timestamp) >= sd]
        if end_date:
            ed = _parse_iso(end_date)
            history = [c for c in history if _aware(c.timestamp) <= ed]

        min_bars = 65
        if len(history) < min_bars:
            log.warning("Insufficient candles for backtest: %d (need >= %d)", len(history), min_bars)
            return PerformanceMetrics(
                metadata={
                    "initial_equity": self.initial_equity,
                    "final_equity": self.initial_equity,
                    "reason": f"insufficient_candles ({len(history)} < {min_bars})",
                }
            )

        half_spread = (self.spread_points * self.point) / 2.0
        slip = self.slippage_points * self.point

        for i in range(60, len(history)):
            bar = history[i]
            bar_ts = _aware(bar.timestamp)
            bar_date = bar_ts.date()

            if self.last_date != bar_date:
                # Apply overnight swap on day rollover for open trade
                if self.open_trade is not None and self.last_date is not None:
                    rate = (
                        self.swap_long_per_lot_day
                        if self.open_trade["direction"] == TradeDirection.BUY
                        else self.swap_short_per_lot_day
                    )
                    self.open_trade["swap"] += rate * self.open_trade["lots"]
                self.daily_loss = 0.0
                self.last_date = bar_date

            # Check open trade exit on current bar
            if self.open_trade is not None:
                self._check_exit(bar, half_spread, slip)
                self.equity_curve.append({"t": bar_ts.isoformat(), "equity": round(self.equity, 2)})
                continue

            # Risk halts
            if self.equity <= 0:
                break
            dd_pct = ((self.peak_equity - self.equity) / self.peak_equity * 100.0) if self.peak_equity > 0 else 0.0
            if self.max_drawdown_pct > 0 and dd_pct >= self.max_drawdown_pct:
                break
            daily_limit = self.equity * (self.max_daily_loss_pct / 100.0)
            if daily_limit > 0 and self.daily_loss >= daily_limit:
                self.equity_curve.append({"t": bar_ts.isoformat(), "equity": round(self.equity, 2)})
                continue

            # Evaluate strictly on history[:i+1] (no lookahead)
            window = history[max(0, i - 199) : i + 1]
            bid = bar.close - half_spread
            ask = bar.close + half_spread
            signal = self.strategy.analyze_candles(
                candles=window,
                spread_points=self.spread_points,
                live_bid=bid,
                live_ask=ask,
                use_rag=False,
            )

            if signal.direction in (TradeDirection.BUY, TradeDirection.SELL) and signal.stop_loss is not None:
                if signal.direction == TradeDirection.BUY:
                    entry_price = ask + slip
                else:
                    entry_price = bid - slip
                sl_dist = abs((signal.entry_price or bar.close) - signal.stop_loss)
                tp_dist = abs((signal.take_profit or bar.close) - (signal.entry_price or bar.close))
                if sl_dist <= 0:
                    continue
                if signal.direction == TradeDirection.BUY:
                    sl_price = round(entry_price - sl_dist, 2)
                    tp_price = round(entry_price + tp_dist, 2) if signal.take_profit is not None else None
                else:
                    sl_price = round(entry_price + sl_dist, 2)
                    tp_price = round(entry_price - tp_dist, 2) if signal.take_profit is not None else None

                max_risk_usd = self.equity * (self.risk_per_trade_pct / 100.0)
                risk_per_lot = sl_dist * self.contract_size
                lots = normalize_volume(max_risk_usd / risk_per_lot, self._spec) if risk_per_lot > 0 else 0.0
                if lots < self._spec.min_lot:
                    continue

                self.open_trade = {
                    "direction": signal.direction,
                    "entry_price": entry_price,
                    "stop_loss": sl_price,
                    "take_profit": tp_price,
                    "lots": lots,
                    "entry_time": bar_ts,
                    "commission": lots * self.commission_per_lot,
                    "swap": 0.0,
                    "setup_type": self.setup_type.value,
                    "market_condition": signal.market_conditions.condition.value if signal.market_conditions else "unknown",
                }

            self.equity_curve.append({"t": bar_ts.isoformat(), "equity": round(self.equity, 2)})

        # Close any open trade at the end of the dataset
        if self.open_trade is not None:
            last = history[-1]
            exit_px = (last.close - half_spread) if self.open_trade["direction"] == TradeDirection.BUY else (last.close + half_spread)
            self._close_trade(exit_px, _aware(last.timestamp), "end_of_backtest")

        return self._compute_metrics(self.trades, _aware(history[0].timestamp), _aware(history[-1].timestamp))

    def run_out_of_sample(
        self,
        candles: list[Candle] | None = None,
        train_ratio: float = 0.7,
    ) -> dict[str, PerformanceMetrics]:
        """Split history chronologically into in-sample and out-of-sample tests."""
        history = list(candles) if candles is not None else self._load_history()
        split = max(65, min(len(history) - 65, int(len(history) * train_ratio)))
        if len(history) < 130:
            empty = PerformanceMetrics(metadata={"reason": "insufficient_candles_for_oos"})
            return {"in_sample": empty, "out_of_sample": empty}

        in_sample = self.run(candles=history[:split])
        out_of_sample = self.run(candles=history[split:])
        return {"in_sample": in_sample, "out_of_sample": out_of_sample}

    def run_walk_forward(
        self,
        candles: list[Candle] | None = None,
        windows: int = 3,
        train_ratio: float = 0.65,
    ) -> dict[str, Any]:
        """Run rolling walk-forward evaluation across multiple OOS segments."""
        history = list(candles) if candles is not None else self._load_history()
        n = len(history)
        min_test = 65
        min_train = 65
        if windows < 2 or n < min_train + min_test:
            single = self.run(candles=history)
            return {"windows": [single.to_dict()], "aggregate_oos": single.to_dict()}

        # Compute non-overlapping OOS test slices with expanding/rolling train history
        total_oos = max(min_test, int(n * (1.0 - train_ratio)))
        test_size = max(min_test, total_oos // windows)
        actual_windows = max(1, total_oos // test_size)
        if actual_windows < 2 and n >= min_train + min_test * 2:
            test_size = max(min_test, (n - min_train) // windows)
            actual_windows = max(1, (n - min_train) // test_size)

        if actual_windows < 2:
            single = self.run(candles=history)
            return {"windows": [single.to_dict()], "aggregate_oos": single.to_dict()}

        fold_reports: list[dict[str, Any]] = []
        oos_trades_all: list[dict[str, Any]] = []
        oos_start_base = n - actual_windows * test_size
        for w in range(actual_windows):
            test_start = oos_start_base + w * test_size
            test_end = n if w == actual_windows - 1 else (test_start + test_size)
            train_slice = history[:test_start]
            # Include 60 warm-up bars strictly before test_start so indicator warm-up has no lookahead
            test_slice = history[max(0, test_start - 60) : test_end]
            if len(train_slice) < min_train or len(test_slice) < 65:
                continue
            is_metrics = self.run(candles=train_slice)
            oos_metrics = self.run(candles=test_slice)
            oos_trades_all.extend(self.trades)
            fold_reports.append({
                "window": w + 1,
                "train_bars": len(train_slice),
                "test_bars": test_end - test_start,
                "in_sample": is_metrics.to_dict(),
                "out_of_sample": oos_metrics.to_dict(),
            })

        agg = self._compute_metrics(
            oos_trades_all,
            _aware(history[0].timestamp),
            _aware(history[-1].timestamp),
        ) if oos_trades_all else PerformanceMetrics(metadata={"initial_equity": self.initial_equity, "final_equity": self.initial_equity})
        return {"windows": fold_reports, "aggregate_oos": agg.to_dict()}

    # ------------------------------------------------------------------
    # Internal simulation helpers
    # ------------------------------------------------------------------
    def _check_exit(self, bar: Candle, half_spread: float, slip: float) -> None:
        trade = self.open_trade
        if trade is None:
            return
        bar_ts = _aware(bar.timestamp)
        exit_price: float | None = None
        exit_reason: str | None = None

        # Conservative intrabar rule: check SL before TP
        if trade["direction"] == TradeDirection.BUY:
            bid_low = bar.low - half_spread
            bid_high = bar.high - half_spread
            if bid_low <= trade["stop_loss"]:
                exit_price = trade["stop_loss"] - slip
                exit_reason = "stop_loss"
            elif trade["take_profit"] is not None and bid_high >= trade["take_profit"]:
                exit_price = trade["take_profit"]
                exit_reason = "take_profit"
        else:
            ask_high = bar.high + half_spread
            ask_low = bar.low + half_spread
            if ask_high >= trade["stop_loss"]:
                exit_price = trade["stop_loss"] + slip
                exit_reason = "stop_loss"
            elif trade["take_profit"] is not None and ask_low <= trade["take_profit"]:
                exit_price = trade["take_profit"]
                exit_reason = "take_profit"

        # Scalp max hold time check
        if exit_price is None and trade["setup_type"] == SetupType.SCALP.value:
            age_min = (bar_ts - trade["entry_time"]).total_seconds() / 60.0
            if age_min >= self.max_scalp_hold_minutes:
                exit_price = (bar.close - half_spread) if trade["direction"] == TradeDirection.BUY else (bar.close + half_spread)
                exit_reason = "scalp_max_hold_timeout"

        if exit_price is not None and exit_reason is not None:
            self._close_trade(exit_price, bar_ts, exit_reason)

    def _close_trade(self, exit_price: float, exit_time: datetime, reason: str) -> None:
        trade = self.open_trade
        if trade is None:
            return
        if trade["direction"] == TradeDirection.BUY:
            diff = exit_price - trade["entry_price"]
        else:
            diff = trade["entry_price"] - exit_price
        gross_pnl = diff * trade["lots"] * self.contract_size
        net_pnl = gross_pnl - trade["commission"] + trade["swap"]
        self.equity = round(self.equity + net_pnl, 2)
        self.peak_equity = max(self.peak_equity, self.equity)
        if net_pnl < 0:
            self.daily_loss += abs(net_pnl)

        self.trades.append({
            "direction": trade["direction"],
            "entry_price": round(trade["entry_price"], 2),
            "exit_price": round(exit_price, 2),
            "stop_loss": trade["stop_loss"],
            "take_profit": trade["take_profit"],
            "lots": trade["lots"],
            "commission": round(trade["commission"], 2),
            "swap": round(trade["swap"], 2),
            "pnl_usd": round(net_pnl, 2),
            "status": "closed",
            "exit_reason": reason,
            "setup_type": trade["setup_type"],
            "market_condition": trade["market_condition"],
            "entry_time": trade["entry_time"],
            "exit_time": exit_time,
        })
        self.open_trade = None

    def _compute_metrics(self, closed: list[dict[str, Any]], start: datetime, end: datetime) -> PerformanceMetrics:
        total = len(closed)
        winning = [t for t in closed if t["pnl_usd"] > 0]
        losing = [t for t in closed if t["pnl_usd"] < 0]
        breakeven = [t for t in closed if t["pnl_usd"] == 0]

        total_pnl = sum(t["pnl_usd"] for t in closed)
        gross_profit = sum(t["pnl_usd"] for t in winning)
        gross_loss = abs(sum(t["pnl_usd"] for t in losing))
        win_rate = len(winning) / total if total else 0.0
        profit_factor = _safe_pf(gross_profit, gross_loss)
        avg_win = gross_profit / len(winning) if winning else 0.0
        avg_loss = gross_loss / len(losing) if losing else 0.0
        avg_pnl = total_pnl / total if total else 0.0

        running = self.initial_equity
        peak = self.initial_equity
        max_dd_usd = 0.0
        max_dd_pct = 0.0
        for t in closed:
            running += t["pnl_usd"]
            peak = max(peak, running)
            dd = peak - running
            dd_pct = (dd / peak * 100.0) if peak > 0 else 0.0
            max_dd_usd = max(max_dd_usd, dd)
            max_dd_pct = max(max_dd_pct, dd_pct)

        expectancy = (win_rate * avg_win) - ((1.0 - win_rate) * avg_loss) if total else 0.0

        rr_values = []
        by_direction: dict[str, int] = {}
        by_condition: dict[str, int] = {}
        max_cons_win = max_cons_loss = cw = cl = 0

        for t in closed:
            sl = t.get("stop_loss")
            tp = t.get("take_profit")
            if sl is not None and tp is not None:
                risk = abs(t["entry_price"] - sl)
                reward = abs(tp - t["entry_price"])
                if risk > 0:
                    rr_values.append(reward / risk)
            if t["pnl_usd"] > 0:
                cw += 1; cl = 0; max_cons_win = max(max_cons_win, cw)
            elif t["pnl_usd"] < 0:
                cl += 1; cw = 0; max_cons_loss = max(max_cons_loss, cl)
            else:
                cw = cl = 0

            dk = t["direction"].value if hasattr(t["direction"], "value") else str(t["direction"])
            by_direction[dk] = by_direction.get(dk, 0) + 1
            ck = str(t.get("market_condition") or "unknown")
            by_condition[ck] = by_condition.get(ck, 0) + 1

        avg_rr = sum(rr_values) / len(rr_values) if rr_values else 0.0
        returns = [t["pnl_usd"] for t in closed]
        if len(returns) > 1:
            mean_r = sum(returns) / len(returns)
            std_r = math.sqrt(sum((x - mean_r) ** 2 for x in returns) / len(returns))
            sharpe = (mean_r / std_r * math.sqrt(len(returns))) if std_r > 0 else None
        else:
            sharpe = None

        # Downsample equity curve for dashboard payloads
        step = max(1, len(self.equity_curve) // 100)
        sampled_curve = self.equity_curve[::step]

        return PerformanceMetrics(
            period_start=start,
            period_end=end,
            total_trades=total,
            winning_trades=len(winning),
            losing_trades=len(losing),
            breakeven_trades=len(breakeven),
            win_rate=round(win_rate, 4),
            total_pnl_usd=round(total_pnl, 2),
            gross_profit_usd=round(gross_profit, 2),
            gross_loss_usd=round(gross_loss, 2),
            profit_factor=profit_factor,
            average_win_usd=round(avg_win, 2),
            average_loss_usd=round(avg_loss, 2),
            average_pnl_usd=round(avg_pnl, 2),
            max_drawdown_usd=round(max_dd_usd, 2),
            max_drawdown_pct=round(max_dd_pct, 2),
            expectancy_usd=round(expectancy, 2),
            average_rr_ratio=round(avg_rr, 4),
            sharpe_ratio=round(sharpe, 4) if sharpe is not None else None,
            max_consecutive_losses=max_cons_loss,
            max_consecutive_wins=max_cons_win,
            trades_by_direction=by_direction,
            trades_by_condition=by_condition,
            metadata={
                "initial_equity": self.initial_equity,
                "final_equity": round(self.initial_equity + total_pnl, 2),
                "commission_per_lot": self.commission_per_lot,
                "slippage_points": self.slippage_points,
                "spread_points": self.spread_points,
                "setup_type": self.setup_type.value,
                "equity_curve": sampled_curve,
            },
        )
