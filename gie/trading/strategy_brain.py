"""Deterministic XAUUSD strategy registry and opportunity state machine.

The brain is a scanner, not an execution adapter. It evaluates closed broker
candles, records missing inputs explicitly, emits stable idempotency keys, and
keeps unvalidated strategies in shadow mode. Every actual order must still pass
the separate AI proposal validator, RiskEngine and MT5 demo-only execution gate.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite, sqrt
from statistics import mean, pstdev
from typing import Any
from zoneinfo import ZoneInfo

TF_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: int
    name: str
    family: str
    timeframe: str
    evidence_grade: str
    required_inputs: tuple[str, ...]
    notes: str


STRATEGY_CATALOG: tuple[StrategySpec, ...] = (
    StrategySpec(1, "SMA 50/100 directional crossover", "trend", "D1", "research_candidate", ("D1:100+",), "Medium-term trend hypothesis; cross is evaluated on completed daily bars."),
    StrategySpec(2, "EMA 200 slope + EMA 50 pullback", "trend", "H1/H4", "research_candidate", ("H1/H4:200+",), "Trend-aligned pullback and rejection; no visual-slope judgement."),
    StrategySpec(3, "SMA 9 / EMA 20 ATR trail", "trend", "H4", "research_candidate", ("H4:30+",), "Confirmed cross; trailing rule belongs to the position manager."),
    StrategySpec(4, "Triple EMA 20/50/190 alignment", "trend", "H4/D1", "research_candidate", ("H4/D1:190+",), "Alignment filter plus completed-bar continuation trigger."),
    StrategySpec(5, "RSI 14 midline continuation", "momentum", "H4/D1", "research_candidate", ("H4/D1:210+",), "RSI 50 is treated as a momentum regime boundary, not a stand-alone signal."),
    StrategySpec(6, "Liquidity sweep + displacement + FVG", "price_action", "M5/M15", "discretionary_hypothesis", ("PDH/PDL", "M5/M15:4"), "Requires sweep, close back through level, displacement and a three-candle gap."),
    StrategySpec(7, "Higher-timeframe order-block + ChoCH", "price_action", "M5/M15/H4", "discretionary_hypothesis", ("H4 zone", "M5/M15 structure"), "Rule-based proxy only; order-block labels are not standardized exchange data."),
    StrategySpec(8, "London / New York session sweep reversal", "session", "M5/M15", "research_candidate", ("session range", "local timezone"), "Uses IANA time zones so daylight-saving transitions are not hard-coded."),
    StrategySpec(9, "78.6% Fibonacci structural retracement", "trend", "H4", "discretionary_hypothesis", ("H4 swing range",), "Requires a directional swing and a rejection near the retracement zone."),
    StrategySpec(10, "Weekly range liquidity / expansion", "session", "D1", "research_candidate", ("Monday D1 range",), "Tuesday/Wednesday expansion is a testable calendar effect, not a certainty."),
    StrategySpec(11, "Asian range breakout", "breakout", "M15", "research_candidate", ("Asia range", "London session"), "Uses a UTC Asia window proxy; validate broker/server session conventions."),
    StrategySpec(12, "Bollinger / Keltner squeeze expansion", "breakout", "M15/H1/H4", "research_candidate", ("ATR", "standard deviation", "tick volume"), "Tick volume is a broker activity proxy, not consolidated COMEX volume."),
    StrategySpec(13, "Horizontal level + trendline break/retest", "breakout", "H1/H4", "discretionary_hypothesis", ("confirmed swing pivots",), "Trendline is approximated by objective pivot slope; no hand-drawn-line inference."),
    StrategySpec(14, "EMA 190 + daily swing breakout", "breakout", "D1", "research_candidate", ("D1:210+",), "Requires a close beyond the prior range and RSI regime confirmation."),
    StrategySpec(15, "Broad USD / gold divergence", "macro", "H1/H4/D1", "context_only", ("broad USD index", "XAUUSD"), "FRED broad dollar is a proxy, not the ICE DXY index."),
    StrategySpec(16, "US real-yield reversal confirmation", "macro", "H1/H4/D1", "context_only", ("10Y TIPS real yield", "XAUUSD"), "Daily macro context; never infer an intraday yield tick from stale daily data."),
    StrategySpec(17, "Gold / silver confirmation", "intermarket", "H1/H4", "context_only", ("XAGUSD reference data", "XAUUSD"), "Silver is auxiliary context only and is never a tradable BULLIONYX instrument."),
    StrategySpec(18, "Post-CPI / NFP / FOMC second wave", "event", "M5/M15", "event_hypothesis", ("verified release time", "first print", "spread", "post-release bars"), "No trade on headline discovery alone; wait for verified facts and normalized spread."),
    StrategySpec(19, "Session VWAP mean reversion", "mean_reversion", "M5", "research_candidate", ("session tick volume", "spread"), "Broker tick-volume VWAP proxy; backtest separately from exchange VWAP."),
    StrategySpec(20, "Psychological round-number rejection", "mean_reversion", "H1", "research_candidate", ("round handle", "first-touch history", "RSI"), "First-touch rule requires persistent touch-history state."),
    StrategySpec(21, "Donchian / Turtle 20- or 55-day breakout", "trend", "D1", "research_candidate", ("D1:56+",), "Completed-bar channel breakout; entries are not pyramided by this scanner."),
    StrategySpec(22, "LBMA fix anomaly", "event", "M5/M15", "licensed_data_blocked", ("licensed LBMA benchmark feed",), "Disabled without a valid benchmark licence and official licensed feed."),
    StrategySpec(23, "NR7 daily range compression breakout", "breakout", "D1", "research_candidate", ("D1:8+",), "Narrowest range of seven completed days followed by a channel break."),
    StrategySpec(24, "XAU/XAG cointegration spread", "relative_value", "D1/H4", "statistical_validation_blocked", ("licensed/validated XAG data", "cointegration test", "hedge ratio"), "Blocked until rolling stationarity and hedge-ratio stability are demonstrated."),
    StrategySpec(25, "Volatility regime / risk allocator", "portfolio_overlay", "D1/H4", "risk_overlay", ("GVZ or realised-volatility proxy",), "Risk overlay only; it cannot independently generate a BUY or SELL."),
)


def _get(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _values(rows: list[Any], key: str) -> list[float]:
    out: list[float] = []
    for row in rows:
        try:
            value = float(_get(row, key))
            if isfinite(value):
                out.append(value)
        except (TypeError, ValueError):
            continue
    return out


def _sma(values: list[float], period: int) -> list[float | None]:
    if len(values) < period or period < 1:
        return [None] * len(values)
    out: list[float | None] = [None] * (period - 1)
    for i in range(period - 1, len(values)):
        out.append(sum(values[i - period + 1:i + 1]) / period)
    return out


def _ema(values: list[float], period: int) -> list[float | None]:
    if not values or period < 1:
        return [None] * len(values)
    alpha = 2.0 / (period + 1.0)
    out: list[float | None] = [values[0]]
    for value in values[1:]:
        out.append(alpha * value + (1.0 - alpha) * out[-1])
    return out


def _rsi(values: list[float], period: int = 14) -> list[float | None]:
    if len(values) < period + 1:
        return [None] * len(values)
    gains = [max(0.0, values[i] - values[i - 1]) for i in range(1, len(values))]
    losses = [max(0.0, values[i - 1] - values[i]) for i in range(1, len(values))]
    ag, al = mean(gains[:period]), mean(losses[:period])
    out: list[float | None] = [None] * period
    out.append(100.0 if al == 0 and ag > 0 else 50.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al))
    for i in range(period, len(gains)):
        ag = (ag * (period - 1) + gains[i]) / period
        al = (al * (period - 1) + losses[i]) / period
        out.append(100.0 if al == 0 and ag > 0 else 50.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al))
    return out


def _atr(rows: list[Any], period: int = 14) -> float | None:
    if len(rows) < period + 1:
        return None
    tr = []
    for i in range(1, len(rows)):
        high, low = float(_get(rows[i], "high")), float(_get(rows[i], "low"))
        prev_close = float(_get(rows[i - 1], "close"))
        tr.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return mean(tr[-period:]) if len(tr) >= period else None


def _bar_key(rows: list[Any]) -> str | None:
    return _utc(_get(rows[-1], "timestamp")).isoformat() if rows else None


def _closed_bars(candles: dict[str, list[Any]], now: datetime) -> tuple[dict[str, list[Any]], dict[str, Any]]:
    """Drop the still-forming MT5 bar; reject malformed/out-of-order data."""
    result: dict[str, list[Any]] = {}
    quality: dict[str, Any] = {}
    for tf, rows in candles.items():
        key = tf.upper()
        duration = TF_MINUTES.get(key)
        if not duration:
            continue
        valid = []
        last_ts = None
        malformed = 0
        for row in rows or []:
            ts = _utc(_get(row, "timestamp"))
            try:
                o, h, l, c = (float(_get(row, k)) for k in ("open", "high", "low", "close"))
                good = ts is not None and all(isfinite(x) and x > 0 for x in (o, h, l, c))
                good = good and h >= max(o, c) and l <= min(o, c) and h >= l
                good = good and (last_ts is None or ts > last_ts)
                if not good:
                    malformed += 1
                    continue
                last_ts = ts
                if ts + timedelta(minutes=duration) <= now:
                    valid.append(row)
            except (TypeError, ValueError):
                malformed += 1
        result[key] = valid
        age = (now - (_utc(_get(valid[-1], "timestamp")) + timedelta(minutes=duration))).total_seconds() if valid else None
        quality[key] = {
            "received": len(rows or []),
            "closed": len(valid),
            "malformed": malformed,
            "latest_closed_bar": _bar_key(valid),
            "latest_closed_age_seconds": round(max(0.0, age), 1) if age is not None else None,
        }
    return result, quality


def _candidate(strategy_id: int, status: str, timeframe: str, direction: str | None = None,
               trigger: str = "", invalidation: str = "", evidence: list[str] | None = None,
               required_inputs: list[str] | None = None, reason: str = "") -> dict[str, Any]:
    spec = STRATEGY_CATALOG[strategy_id - 1]
    return {
        "strategy_id": strategy_id,
        "strategy": spec.name,
        "family": spec.family,
        "evidence_grade": spec.evidence_grade,
        "timeframe": timeframe,
        "status": status,
        "direction": direction,
        "trigger": trigger,
        "invalidation": invalidation,
        "evidence": (evidence or [])[:8],
        "required_inputs": required_inputs or [],
        "reason": reason,
        "execution_eligible": False,
    }


def _detect(strategy_id: int, bars: dict[str, list[Any]], macro: dict[str, Any],
            events: dict[str, Any], spread_price: float, now: datetime) -> dict[str, Any]:
    m5, m15 = bars.get("M5", []), bars.get("M15", [])
    h1, h4, d1 = bars.get("H1", []), bars.get("H4", []), bars.get("D1", [])
    spec = STRATEGY_CATALOG[strategy_id - 1]

    def blocked(tf: str, needed: int, label: str = ""):
        rows = bars.get(tf, [])
        return _candidate(strategy_id, "BLOCKED_DATA", tf, required_inputs=[label or f"{tf} needs {needed} closed bars"],
                          reason=f"Insufficient validated {tf} history: {len(rows)}/{needed} closed bars.")

    def close_signal(tf: str, direction: str, trigger: str, invalidation: str,
                     evidence: list[str], ready: bool = True, reason: str = ""):
        return _candidate(strategy_id, "TRIGGERED" if ready else "ARMED", tf, direction,
                          trigger, invalidation, evidence, reason=reason)

    if strategy_id == 1:
        if len(d1) < 105: return blocked("D1", 105)
        c = _values(d1, "close"); fast, slow = _sma(c, 50), _sma(c, 100)
        cross_up = fast[-2] is not None and slow[-2] is not None and fast[-1] > slow[-1] and fast[-2] <= slow[-2]
        cross_dn = fast[-2] is not None and slow[-2] is not None and fast[-1] < slow[-1] and fast[-2] >= slow[-2]
        if cross_up or cross_dn:
            d = "BUY" if cross_up else "SELL"
            return close_signal(1, d, "Completed D1 SMA(50)/SMA(100) cross; evaluate next executable quote.",
                                "Opposite D1 cross or 2.5 x D1 ATR catastrophe boundary.",
                                [f"SMA50={fast[-1]:.3f}", f"SMA100={slow[-1]:.3f}"])
        return _candidate(1, "IDLE", "D1", reason="No completed daily 50/100 crossover.")
    if strategy_id == 2:
        rows = h4 if len(h4) >= 220 else h1
        tf = "H4" if rows is h4 else "H1"
        if len(rows) < 220: return blocked(tf, 220)
        c = _values(rows, "close"); e50, e200 = _ema(c, 50), _ema(c, 200)
        last = rows[-1]; atr = _atr(rows) or 0.0
        up = e200[-1] > e200[-11] and c[-1] > e200[-1]
        dn = e200[-1] < e200[-11] and c[-1] < e200[-1]
        near = atr > 0 and abs(c[-1] - e50[-1]) <= 0.35 * atr
        bull = float(_get(last, "close")) > float(_get(last, "open")) and float(_get(last, "low")) <= e50[-1]
        bear = float(_get(last, "close")) < float(_get(last, "open")) and float(_get(last, "high")) >= e50[-1]
        if up and near:
            return close_signal(2, "BUY", "H4/H1 EMA50 pullback rejection in rising EMA200 regime.",
                                "Close below EMA200 or below pullback swing low.",
                                [f"EMA200 slope up={e200[-1]-e200[-11]:.3f}", f"EMA50={e50[-1]:.3f}"], bull)
        if dn and near:
            return close_signal(2, "SELL", "H4/H1 EMA50 pullback rejection in falling EMA200 regime.",
                                "Close above EMA200 or above pullback swing high.",
                                [f"EMA200 slope down={e200[-1]-e200[-11]:.3f}", f"EMA50={e50[-1]:.3f}"], bear)
        return _candidate(2, "IDLE", tf, reason="No trend-aligned EMA50 pullback zone.")
    if strategy_id == 3:
        if len(h4) < 30: return blocked("H4", 30)
        c = _values(h4, "close"); a, b = _sma(c, 9), _ema(c, 20)
        up = a[-1] > b[-1] and a[-2] <= b[-2] and c[-1] > max(a[-1], b[-1])
        dn = a[-1] < b[-1] and a[-2] >= b[-2] and c[-1] < min(a[-1], b[-1])
        if up or dn:
            d = "BUY" if up else "SELL"
            return close_signal(3, d, "Completed H4 SMA9/EMA20 cross with close confirmation.",
                                "Initial 2 x ATR stop; trail using EMA20 and ATR after validation.",
                                [f"SMA9={a[-1]:.3f}", f"EMA20={b[-1]:.3f}"])
        return _candidate(3, "IDLE", "H4", reason="No confirmed H4 9/20 cross.")
    if strategy_id == 4:
        rows = h4 if len(h4) >= 200 else d1
        tf = "H4" if rows is h4 else "D1"
        if len(rows) < 200: return blocked(tf, 200)
        c = _values(rows, "close"); e20, e50, e190 = _ema(c, 20), _ema(c, 50), _ema(c, 190)
        up = c[-1] > e20[-1] > e50[-1] > e190[-1]
        dn = c[-1] < e20[-1] < e50[-1] < e190[-1]
        expanding = abs(e20[-1]-e50[-1]) > abs(e20[-2]-e50[-2])
        if up and expanding:
            return close_signal(4, "BUY", "EMA20 > EMA50 > EMA190 and spread expanding.",
                                "EMA20 loses EMA50 or structure invalidates.", [f"close={c[-1]:.3f}", "bullish stack"])
        if dn and expanding:
            return close_signal(4, "SELL", "EMA20 < EMA50 < EMA190 and spread expanding.",
                                "EMA20 reclaims EMA50 or structure invalidates.", [f"close={c[-1]:.3f}", "bearish stack"])
        return _candidate(4, "ARMED" if up or dn else "IDLE", tf,
                          "BUY" if up else "SELL" if dn else None,
                          "Wait for pullback or continuation close." if up or dn else "",
                          reason="EMA stack is not fully aligned and expanding." if not (up or dn) else "Trend alignment present; waiting for executable pullback.")
    if strategy_id == 5:
        rows = h4 if len(h4) >= 210 else d1
        tf = "H4" if rows is h4 else "D1"
        if len(rows) < 210: return blocked(tf, 210)
        c = _values(rows, "close"); e200 = _ema(c, 200); rs = _rsi(c, 14)
        if rs[-2] is None or rs[-1] is None: return blocked(tf, 210)
        if c[-1] > e200[-1] and 45 <= rs[-2] <= 52 and rs[-1] > 50:
            return close_signal(5, "BUY", "RSI14 reclaims 50 after pullback while price is above EMA200.",
                                "Pullback low or EMA200 break.", [f"RSI14={rs[-1]:.1f}", "price>EMA200"])
        if c[-1] < e200[-1] and 48 <= rs[-2] <= 55 and rs[-1] < 50:
            return close_signal(5, "SELL", "RSI14 loses 50 after bounce while price is below EMA200.",
                                "Pullback high or EMA200 reclaim.", [f"RSI14={rs[-1]:.1f}", "price<EMA200"])
        return _candidate(5, "IDLE", tf, reason="No RSI50 continuation reclaim/loss.")
    if strategy_id in (6, 7, 8):
        tf = "M5" if len(m5) >= 60 else "M15"
        rows = m5 if tf == "M5" else m15
        if len(rows) < 60: return blocked(tf, 60)
        atr = _atr(rows) or 0.0
        last = rows[-1]; prior = rows[-2]
        o, h, l, c = (float(_get(last, x)) for x in ("open", "high", "low", "close"))
        body = abs(c-o)
        range_ = max(0.000001, h-l)
        day_rows = d1[-2:-1]
        if strategy_id == 6:
            if len(day_rows) < 1: return blocked("D1", 2, "previous completed D1 high/low")
            pdh, pdl = float(_get(day_rows[-1],"high")), float(_get(day_rows[-1],"low"))
            swept_high = h > pdh and c < pdh
            swept_low = l < pdl and c > pdl
            displacement = atr > 0 and body >= 0.65 * atr and body/range_ >= 0.60
            fvg_bear = len(rows) >= 3 and float(_get(rows[-3],"low")) > h
            fvg_bull = len(rows) >= 3 and float(_get(rows[-3],"high")) < l
            if swept_low:
                return close_signal(6, "BUY", "PDL sweep, close back above PDL, displacement and FVG confirmation.",
                                    "Below sweep wick; cancel if price accepts below PDL.",
                                    [f"PDL={pdl:.3f}", f"displacement={displacement}", f"FVG={fvg_bull}"], displacement and fvg_bull)
            if swept_high:
                return close_signal(6, "SELL", "PDH sweep, close back below PDH, displacement and FVG confirmation.",
                                    "Above sweep wick; cancel if price accepts above PDH.",
                                    [f"PDH={pdh:.3f}", f"displacement={displacement}", f"FVG={fvg_bear}"], displacement and fvg_bear)
            return _candidate(6, "IDLE", tf, reason="No confirmed previous-day high/low sweep.")
        if strategy_id == 7:
            prior_bear = next((x for x in reversed(rows[-8:-2]) if float(_get(x,"close")) < float(_get(x,"open"))), None)
            prior_bull = next((x for x in reversed(rows[-8:-2]) if float(_get(x,"close")) > float(_get(x,"open"))), None)
            swing_high = max(float(_get(x,"high")) for x in rows[-12:-2])
            swing_low = min(float(_get(x,"low")) for x in rows[-12:-2])
            long = prior_bear is not None and c > swing_high and atr > 0 and body > 0.5*atr
            short = prior_bull is not None and c < swing_low and atr > 0 and body > 0.5*atr
            if long or short:
                d = "BUY" if long else "SELL"
                return close_signal(7, d, "Opposing candle zone plus completed internal structure break (ChoCH proxy).",
                                    "Beyond refinement-zone extreme / last confirmed swing.",
                                    ["H4 context must agree before promotion", "ChoCH is an objective swing-break proxy"])
            if prior_bear or prior_bull:
                return _candidate(7, "ARMED", tf, reason="Potential opposite-candle zone identified; waiting for structural break.")
            return _candidate(7, "IDLE", tf, reason="No candidate refinement zone.")
        local_london = now.astimezone(ZoneInfo("Europe/London"))
        local_ny = now.astimezone(ZoneInfo("America/New_York"))
        killzone = (local_london.hour in (8, 9, 10)) or (local_ny.hour in (8, 9, 10))
        prior_high = max(float(_get(x,"high")) for x in rows[-13:-1])
        prior_low = min(float(_get(x,"low")) for x in rows[-13:-1])
        if killzone and h > prior_high and c < prior_high:
            return close_signal(8, "SELL", "Kill-zone sweep above recent session highs and close back below.",
                                "Above sweep high.", ["London/New York local time handled by IANA timezone"])
        if killzone and l < prior_low and c > prior_low:
            return close_signal(8, "BUY", "Kill-zone sweep below recent session lows and close back above.",
                                "Below sweep low.", ["London/New York local time handled by IANA timezone"])
        return _candidate(8, "ARMED" if killzone else "IDLE", tf, reason="Waiting for a session-window sweep/reversal.")
    if strategy_id == 9:
        if len(h4) < 60: return blocked("H4", 60)
        rows = h4[-60:]; high_i = max(range(len(rows)), key=lambda i: float(_get(rows[i],"high")))
        low_i = min(range(len(rows)), key=lambda i: float(_get(rows[i],"low")))
        if low_i < high_i:
            lo = float(_get(rows[low_i],"low")); hi = float(_get(rows[high_i],"high"))
            level = hi - 0.786*(hi-lo); direction = "BUY"
            near = abs(float(_get(rows[-1],"close"))-level) <= max(_atr(rows) or 0.0, 0.01)*0.25
            reject = float(_get(rows[-1],"close")) > float(_get(rows[-1],"open"))
        else:
            hi = float(_get(rows[high_i],"high")); lo = float(_get(rows[low_i],"low"))
            level = lo + 0.786*(hi-lo); direction = "SELL"
            near = abs(float(_get(rows[-1],"close"))-level) <= max(_atr(rows) or 0.0, 0.01)*0.25
            reject = float(_get(rows[-1],"close")) < float(_get(rows[-1],"open"))
        if near:
            return close_signal(9, direction, f"Price tests 78.6% retracement near {level:.3f} with rejection.",
                                "Beyond the originating swing extreme.", [f"78.6% level={level:.3f}"], reject)
        return _candidate(9, "IDLE", "H4", reason="Price is not at a 78.6% swing retracement.")
    if strategy_id == 10:
        if len(d1) < 8: return blocked("D1", 8)
        last_ts = _utc(_get(d1[-1],"timestamp"))
        if last_ts is None: return blocked("D1", 8)
        if last_ts.weekday() not in (1,2): return _candidate(10, "IDLE", "D1", reason="Weekly expansion window is not active (Tuesday/Wednesday UTC).")
        monday = [x for x in d1[-7:] if (_utc(_get(x,"timestamp")) or now).weekday() == 0]
        if not monday: return blocked("D1", 8, "Monday high/low")
        mh = max(float(_get(x,"high")) for x in monday); ml = min(float(_get(x,"low")) for x in monday)
        close = float(_get(d1[-1],"close"))
        if close > mh: return close_signal(10, "BUY", "Completed daily close above Monday range high.", "Return into Monday range.", [f"Monday high={mh:.3f}"])
        if close < ml: return close_signal(10, "SELL", "Completed daily close below Monday range low.", "Return into Monday range.", [f"Monday low={ml:.3f}"])
        return _candidate(10, "ARMED", "D1", reason="Inside Monday range; watching Tuesday/Wednesday expansion.")
    if strategy_id == 11:
        if len(m15) < 40: return blocked("M15", 40)
        session = [x for x in m15[-40:] if (_utc(_get(x,"timestamp")) or now).hour < 7]
        if len(session) < 4: return _candidate(11, "ARMED", "M15", reason="Waiting for a usable Asia-session range.")
        ah = max(float(_get(x,"high")) for x in session); al = min(float(_get(x,"low")) for x in session)
        latest = m15[-1]; close = float(_get(latest,"close"))
        vol = float(_get(latest,"volume") or 0.0)
        prior_vol = [float(_get(x,"volume") or 0.0) for x in m15[-21:-1]]
        vol_ratio = vol/mean(prior_vol) if prior_vol and mean(prior_vol)>0 else 0.0
        london = 7 <= now.hour < 12
        if london and close > ah and vol_ratio >= 1.2:
            return close_signal(11, "BUY", "M15 close above Asia range with tick-volume confirmation.", "Inside Asia range midpoint.", [f"Asia high={ah:.3f}", f"tick volume ratio={vol_ratio:.2f}"])
        if london and close < al and vol_ratio >= 1.2:
            return close_signal(11, "SELL", "M15 close below Asia range with tick-volume confirmation.", "Inside Asia range midpoint.", [f"Asia low={al:.3f}", f"tick volume ratio={vol_ratio:.2f}"])
        return _candidate(11, "ARMED", "M15", reason="Asia range is defined; waiting for London close outside range.")
    if strategy_id == 12:
        rows = m15 if len(m15) >= 60 else h1
        tf = "M15" if rows is m15 else "H1"
        if len(rows) < 60: return blocked(tf, 60)
        c = _values(rows, "close"); atr = _atr(rows) or 0.0
        sample = c[-20:]; std = pstdev(sample) if len(sample)>1 else 0.0
        mid = mean(sample); upper, lower = mid+2*std, mid-2*std
        last = rows[-1]; close = c[-1]
        body = abs(float(_get(last,"close"))-float(_get(last,"open")))
        volume = float(_get(last,"volume") or 0.0)
        prior_vol = [float(_get(x,"volume") or 0.0) for x in rows[-21:-1]]
        vr = volume/mean(prior_vol) if prior_vol and mean(prior_vol)>0 else 0.0
        squeeze = atr>0 and 2*std < 1.5*atr
        if squeeze and close > upper and vr >= 1.2:
            return close_signal(12, "BUY", "Bollinger width compressed versus ATR, then close above upper band.", "Close back below 20-period mean.", [f"BB std={std:.3f}", f"ATR={atr:.3f}", f"tick-volume ratio={vr:.2f}"])
        if squeeze and close < lower and vr >= 1.2:
            return close_signal(12, "SELL", "Bollinger width compressed versus ATR, then close below lower band.", "Close back above 20-period mean.", [f"BB std={std:.3f}", f"ATR={atr:.3f}", f"tick-volume ratio={vr:.2f}"])
        return _candidate(12, "ARMED" if squeeze else "IDLE", tf, reason="Squeeze compression detected; waiting for confirmed expansion." if squeeze else "No qualifying squeeze.")
    if strategy_id == 13:
        rows = h1 if len(h1) >= 80 else h4
        tf = "H1" if rows is h1 else "H4"
        if len(rows) < 80: return blocked(tf, 80)
        prior = rows[-21:-1]
        high = max(float(_get(x,"high")) for x in prior); low = min(float(_get(x,"low")) for x in prior)
        close = float(_get(rows[-1],"close"))
        atr = _atr(rows) or 0.0
        if close > high + 0.05*atr:
            return close_signal(13, "BUY", "Completed close through a multi-touch horizontal resistance proxy; trendline slope test remains approximate.", "Retest close back inside former range.", [f"resistance={high:.3f}"])
        if close < low - 0.05*atr:
            return close_signal(13, "SELL", "Completed close through a multi-touch horizontal support proxy; trendline slope test remains approximate.", "Retest close back inside former range.", [f"support={low:.3f}"])
        return _candidate(13, "IDLE", tf, reason="No close outside the objective pivot range.")
    if strategy_id == 14:
        if len(d1) < 215: return blocked("D1", 215)
        c = _values(d1, "close"); e190 = _ema(c,190); rs = _rsi(c,14)
        prior_high = max(float(_get(x,"high")) for x in d1[-21:-1])
        prior_low = min(float(_get(x,"low")) for x in d1[-21:-1])
        last = d1[-1]
        if c[-1] > prior_high and c[-1] > e190[-1] and rs[-1] is not None and 50 <= rs[-1] <= 70:
            return close_signal(14, "BUY", "D1 close breaks prior 20-day high above EMA190 with RSI in 50-70.", "Close back below broken range / ATR stop.", [f"RSI14={rs[-1]:.1f}", f"EMA190={e190[-1]:.3f}"])
        if c[-1] < prior_low and c[-1] < e190[-1] and rs[-1] is not None and 30 <= rs[-1] <= 50:
            return close_signal(14, "SELL", "D1 close breaks prior 20-day low below EMA190 with RSI in 30-50.", "Close back above broken range / ATR stop.", [f"RSI14={rs[-1]:.1f}", f"EMA190={e190[-1]:.3f}"])
        return _candidate(14, "IDLE", "D1", reason="No EMA190-aligned daily swing breakout.")
    if strategy_id == 15:
        values = macro.get("broad_usd_index")
        prev = macro.get("broad_usd_index_previous")
        if values is None or prev is None: return _candidate(15, "BLOCKED_DATA", "H4", required_inputs=["FRED DTWEXBGS latest + prior observation"], reason="Broad USD proxy is unavailable; do not substitute an unverified DXY quote.")
        xau = h4[-1] if h4 else None
        if xau is None: return blocked("H4", 20)
        gold_move = float(_get(xau,"close")) - float(_get(h4[-2],"close"))
        usd_move = float(values)-float(prev)
        if usd_move < 0 and gold_move > 0:
            return close_signal(15, "BUY", "Broad USD proxy falls while XAUUSD H4 structure rises.", "Gold breaks its latest confirmed H4 swing low.", [f"broad USD change={usd_move:.4f}", f"gold change={gold_move:.3f}"])
        if usd_move > 0 and gold_move < 0:
            return close_signal(15, "SELL", "Broad USD proxy rises while XAUUSD H4 structure falls.", "Gold breaks its latest confirmed H4 swing high.", [f"broad USD change={usd_move:.4f}", f"gold change={gold_move:.3f}"])
        return _candidate(15, "IDLE", "H4", reason="No aligned broad-dollar / gold divergence.")
    if strategy_id == 16:
        current = macro.get("real_yield_10y")
        previous = macro.get("real_yield_10y_previous")
        if current is None or previous is None: return _candidate(16, "BLOCKED_DATA", "D1", required_inputs=["FRED DFII10 latest + prior observations"], reason="10Y TIPS real yield is unavailable.")
        if len(h4) < 20: return blocked("H4", 20)
        d_yield = float(current)-float(previous)
        closes = _values(h4, "close")
        last = h4[-1]
        if d_yield < 0 and closes[-1] > closes[-2] and float(_get(last,"close")) > float(_get(last,"open")):
            return close_signal(16, "BUY", "Real-yield proxy declines and XAUUSD confirms a bullish H4 close.", "Break below last H4 swing low.", [f"DFII10 delta={d_yield:.4f}"])
        if d_yield > 0 and closes[-1] < closes[-2] and float(_get(last,"close")) < float(_get(last,"open")):
            return close_signal(16, "SELL", "Real-yield proxy rises and XAUUSD confirms a bearish H4 close.", "Break above last H4 swing high.", [f"DFII10 delta={d_yield:.4f}"])
        return _candidate(16, "IDLE", "H4", reason="No real-yield direction plus gold-structure confirmation.")
    if strategy_id == 17:
        flag = macro.get("silver_breakout_confirmed")
        if flag is None: return _candidate(17, "BLOCKED_DATA", "H1", required_inputs=["XAGUSD reference series and synchronized timestamps"], reason="No free, validated XAGUSD reference feed configured; this strategy stays blocked.")
        if len(h1)<25: return blocked("H1",25)
        if flag and float(_get(h1[-1],"close"))>float(_get(h1[-2],"high")):
            return close_signal(17,"BUY","XAG confirmation flag plus XAUUSD H1 breakout.","H1 close back below breakout pivot.",["XAGUSD is context only; it is never traded by BULLIONYX."])
        if flag and float(_get(h1[-1],"close"))<float(_get(h1[-2],"low")):
            return close_signal(17,"SELL","XAG confirmation flag plus XAUUSD H1 breakdown.","H1 close back above breakdown pivot.",["XAGUSD is context only; it is never traded by BULLIONYX."])
        return _candidate(17,"IDLE","H1",reason="No parallel gold/silver structural confirmation.")
    if strategy_id == 18:
        elapsed = events.get("minutes_since_tier1_release")
        bias = str(events.get("verified_release_bias") or "").lower()
        spread_ok = bool(events.get("spread_normalized"))
        if elapsed is None or not bias: return _candidate(18, "BLOCKED_DATA", "M5", required_inputs=["official event timestamp", "verified actual/consensus", "release direction"], reason="No verified Tier-1 event snapshot; headline-only trading is blocked.")
        if not 15 <= float(elapsed) <= 45 or not spread_ok: return _candidate(18, "ARMED", "M5", reason="Event tracked; waiting for 15-45 minute confirmation and normalized spread.")
        if len(m5)<20: return blocked("M5",20)
        close = float(_get(m5[-1],"close")); prev = float(_get(m5[-2],"close"))
        if bias == "bullish" and close > prev and close > float(_get(m5[-1],"open")):
            return close_signal(18,"BUY","Post-release second-wave bullish M5 close after verified event and spread normalization.","Break below post-release swing low.",[f"minutes since release={elapsed}"])
        if bias == "bearish" and close < prev and close < float(_get(m5[-1],"open")):
            return close_signal(18,"SELL","Post-release second-wave bearish M5 close after verified event and spread normalization.","Break above post-release swing high.",[f"minutes since release={elapsed}"])
        return _candidate(18,"ARMED","M5",reason="Verified event exists; second-wave price confirmation has not occurred.")
    if strategy_id == 19:
        if len(m5)<40: return blocked("M5",40)
        today = now.date()
        rows = [x for x in m5 if (_utc(_get(x,"timestamp")) or now).date()==today]
        if len(rows)<10: return _candidate(19,"ARMED","M5",reason="Building current UTC-session VWAP.")
        vols = [max(0.0,float(_get(x,"volume") or 0.0)) for x in rows]
        if sum(vols)<=0: return _candidate(19,"BLOCKED_DATA","M5",required_inputs=["MT5 tick_volume"],reason="No broker tick-volume available for VWAP proxy.")
        typical = [(float(_get(x,"high"))+float(_get(x,"low"))+float(_get(x,"close")))/3 for x in rows]
        vwap = sum(p*v for p,v in zip(typical,vols))/sum(vols)
        dev = sqrt(sum(v*(p-vwap)**2 for p,v in zip(typical,vols))/sum(vols))
        close = float(_get(rows[-1],"close")); z=(close-vwap)/dev if dev>0 else 0.0
        last = rows[-1]; lower_wick = min(float(_get(last,"open")),close)-float(_get(last,"low"))
        upper_wick = float(_get(last,"high"))-max(float(_get(last,"open")),close)
        if z <= -2.5 and lower_wick > upper_wick and spread_price <= 0.20:
            return close_signal(19,"BUY",f"M5 tick-volume VWAP z-score {z:.2f}, lower-wick rejection, spread within cap.","Close below session low / VWAP extension.",[f"VWAP={vwap:.3f}",f"z={z:.2f}"])
        if z >= 2.5 and upper_wick > lower_wick and spread_price <= 0.20:
            return close_signal(19,"SELL",f"M5 tick-volume VWAP z-score {z:.2f}, upper-wick rejection, spread within cap.","Close above session high / VWAP extension.",[f"VWAP={vwap:.3f}",f"z={z:.2f}"])
        return _candidate(19,"IDLE","M5",reason="No 2.5-sigma VWAP rejection within the spread cap.")
    if strategy_id == 20:
        if len(h1)<40: return blocked("H1",40)
        c = _values(h1,"close"); rs=_rsi(c,14)
        if rs[-1] is None: return blocked("H1",40)
        price=float(_get(h1[-1],"close")); handle=round(price/100.0)*100.0
        dist=abs(price-handle); rsi=rs[-1]
        recent_test=any(float(_get(x,"low"))<=handle<=float(_get(x,"high")) for x in h1[-25:-1])
        if dist<=max(_atr(h1) or 0.0,0.01)*0.20 and not recent_test and rsi<25:
            return close_signal(20,"BUY",f"First-touch rejection at {handle:.0f} handle with RSI14 oversold.","Stop beyond handle and rejection wick.",[f"RSI14={rsi:.1f}"])
        if dist<=max(_atr(h1) or 0.0,0.01)*0.20 and not recent_test and rsi>75:
            return close_signal(20,"SELL",f"First-touch rejection at {handle:.0f} handle with RSI14 overbought.","Stop beyond handle and rejection wick.",[f"RSI14={rsi:.1f}"])
        return _candidate(20,"IDLE","H1",reason="No fresh first-touch $100 handle rejection.")
    if strategy_id == 21:
        if len(d1)<56: return blocked("D1",56)
        prior=d1[-56:-1]; last=d1[-1]
        hh20=max(float(_get(x,"high")) for x in prior[-20:]); ll20=min(float(_get(x,"low")) for x in prior[-20:])
        hh55=max(float(_get(x,"high")) for x in prior); ll55=min(float(_get(x,"low")) for x in prior)
        close=float(_get(last,"close"))
        if close>hh20 or close>hh55:
            level=hh55 if close>hh55 else hh20
            return close_signal(21,"BUY",f"Completed D1 close above prior Donchian channel {level:.3f}.","Exit below 10/20-day low or 2 x ATR initial stop.",[f"20d high={hh20:.3f}",f"55d high={hh55:.3f}"])
        if close<ll20 or close<ll55:
            level=ll55 if close<ll55 else ll20
            return close_signal(21,"SELL",f"Completed D1 close below prior Donchian channel {level:.3f}.","Exit above 10/20-day high or 2 x ATR initial stop.",[f"20d low={ll20:.3f}",f"55d low={ll55:.3f}"])
        return _candidate(21,"IDLE","D1",reason="No 20/55-day Donchian breakout.")
    if strategy_id == 22:
        return _candidate(22,"BLOCKED_DATA","M15",required_inputs=["licensed LBMA auction benchmark feed"],reason="LBMA Gold Price data requires appropriate IBA licensing; not used in the free-only runtime.")
    if strategy_id == 23:
        if len(d1)<8: return blocked("D1",8)
        ranges=[float(_get(x,"high"))-float(_get(x,"low")) for x in d1[-8:]]
        if ranges[-2] < min(ranges[-8:-2]):
            prev=d1[-2]; last=d1[-1]; hi=float(_get(prev,"high")); lo=float(_get(prev,"low"))
            c=float(_get(last,"close"))
            if c>hi: return close_signal(23,"BUY","Day after NR7 closes above the NR7 high.","Below NR7 low.",[f"NR7 range={ranges[-2]:.3f}"])
            if c<lo: return close_signal(23,"SELL","Day after NR7 closes below the NR7 low.","Above NR7 high.",[f"NR7 range={ranges[-2]:.3f}"])
            return _candidate(23,"ARMED","D1",reason="NR7 compression found; waiting for next daily close outside its range.")
        return _candidate(23,"IDLE","D1",reason="No valid NR7 compression.")
    if strategy_id == 24:
        valid = bool(macro.get("xau_xag_cointegration_valid"))
        z = macro.get("xau_xag_zscore")
        if not valid or z is None:
            return _candidate(24,"BLOCKED_DATA","D1",required_inputs=["XAU/XAG synchronized history", "rolling cointegration/stationarity test", "stable hedge ratio"],reason="Pair strategy blocked: no verified stationary spread or hedge ratio.")
        return _candidate(24,"BLOCKED_DATA","D1",required_inputs=["paired execution and hedge-ratio risk model"],reason=f"Cointegration gate currently valid (z={float(z):.2f}) but this XAUUSD-only engine does not execute a silver leg.")
    if strategy_id == 25:
        gvz=macro.get("gvz")
        if gvz is None:
            rv=_atr(h4) if len(h4)>=20 else None
            c=_values(h4,"close")
            proxy=(rv/c[-1]*100.0) if rv and c and c[-1]>0 else None
            return _candidate(25,"ARMED","H4",reason=f"GVZ unavailable; using H4 ATR/price realised-volatility proxy={proxy:.3f}%." if proxy is not None else "GVZ unavailable and realised-volatility proxy cannot be calculated.")
        g=float(gvz)
        factor=1.0 if g<16 else 0.85 if g<24 else 0.60 if g<32 else 0.30
        return _candidate(25,"ARMED","D1",reason=f"GVZ={g:.2f}; proposed risk multiplier={factor:.2f}. Overlay only; no order direction.")
    return _candidate(strategy_id, "BLOCKED_DATA", spec.timeframe, required_inputs=list(spec.required_inputs), reason="Strategy has no registered evaluator.")


class StrategyBrain:
    """Scans the XAUUSD catalogue and persists state transitions outside this class."""

    def scan(self, candles: dict[str, list[Any]], quote: Any | None = None,
             macro: dict[str, Any] | None = None, events: dict[str, Any] | None = None,
             prior_states: dict[str, Any] | None = None,
             now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        now = _utc(now) or datetime.now(timezone.utc)
        macro, events, prior_states = macro or {}, events or {}, prior_states or {}
        bars, quality = _closed_bars(candles, now)
        bid = float(_get(quote, "bid", 0.0) or 0.0)
        ask = float(_get(quote, "ask", 0.0) or 0.0)
        spread_price = max(0.0, ask-bid) if bid and ask else 0.0
        results: list[dict[str, Any]] = []
        transitions: list[dict[str, Any]] = []
        for spec in STRATEGY_CATALOG:
            candidate = _detect(spec.strategy_id, bars, macro, events, spread_price, now)
            tf = candidate["timeframe"]
            bar_key = _bar_key(bars.get(tf, [])) or "no-bar"
            key = str(spec.strategy_id)
            event_key = f"XAUUSD:{spec.strategy_id}:{tf}:{bar_key}:{candidate.get('direction') or 'NA'}"
            candidate.update({
                "symbol": "XAUUSD",
                "event_key": event_key,
                "bar_key": bar_key,
                "scanned_at": now.isoformat(),
                "catalog_timeframe": spec.timeframe,
                "notes": spec.notes,
            })
            previous = prior_states.get(key, {}) if isinstance(prior_states, dict) else {}
            old_status = str(previous.get("status") or "IDLE") if isinstance(previous, dict) else "IDLE"
            old_key = str(previous.get("event_key") or "") if isinstance(previous, dict) else ""
            new_status = candidate["status"]
            if new_status == "TRIGGERED" and old_status == "TRIGGERED" and old_key == event_key:
                candidate["transition"] = "UNCHANGED"
            elif new_status != old_status:
                candidate["transition"] = f"{old_status}->{new_status}"
                transitions.append({
                    "strategy_id": spec.strategy_id,
                    "strategy": spec.name,
                    "from": old_status,
                    "to": new_status,
                    "event_key": event_key,
                    "direction": candidate.get("direction"),
                    "timeframe": tf,
                })
            else:
                candidate["transition"] = "UNCHANGED"
            results.append(candidate)
        triggered = [x for x in results if x["status"] == "TRIGGERED"]
        armed = [x for x in results if x["status"] == "ARMED"]
        blocked = [x for x in results if x["status"] == "BLOCKED_DATA"]
        new_states = {
            str(x["strategy_id"]): {
                "status": x["status"],
                "event_key": x["event_key"],
                "bar_key": x["bar_key"],
                "direction": x.get("direction"),
                "updated_at": now.isoformat(),
                "transition": x["transition"],
            } for x in results
        }
        # No signal from this scanner is independently executable. It supplies
        # candidates to the analyst; broker/risk/approval layers remain mandatory.
        return {
            "symbol": "XAUUSD",
            "generated_at": now.isoformat(),
            "catalog_size": len(STRATEGY_CATALOG),
            "triggered_count": len(triggered),
            "armed_count": len(armed),
            "blocked_data_count": len(blocked),
            "candidates": results,
            "triggered": triggered,
            "armed": armed,
            "transitions": transitions,
            "data_quality": quality,
            "states": new_states,
            "execution_policy": "SHADOW_CANDIDATES_ONLY; RiskEngine and demo-only execution remain mandatory",
        }
