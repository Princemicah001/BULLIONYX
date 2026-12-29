"""Deterministic XAUUSD strategy radar.

This module evaluates completed broker candles and emits auditable candidates;
it never submits broker orders. In the autonomous MT5 demo profile, the runner
may convert fresh triggers into deterministic proposals, which still pass the
independent execution, risk, demo-only and account-owner controls. Missing
external inputs are reported rather than guessed.
"""
from __future__ import annotations

import math
from datetime import datetime, time, timedelta, timezone
from statistics import mean, pstdev
from typing import Any
from zoneinfo import ZoneInfo

from .strategy_s27_expert_wager import evaluate_s27

SECONDS = {"M1":60,"M5":300,"M15":900,"H1":3600,"H4":14400,"D1":86400}
CATALOG = (
 {"id":"S01","name":"50/100 SMA crossover","status":"active","tf":"D1"},
 {"id":"S02","name":"200 EMA slope + 50 EMA pullback","status":"active","tf":"H4"},
 {"id":"S03","name":"9 SMA / 20 EMA momentum","status":"active","tf":"H4"},
 {"id":"S04","name":"20/50/190 EMA alignment","status":"active","tf":"H1"},
 {"id":"S05","name":"RSI 50-line continuation","status":"active","tf":"H4"},
 {"id":"S06","name":"Liquidity sweep + displacement + FVG","status":"active","tf":"M5"},
 {"id":"S07","name":"Displacement + later order-block retest","status":"active","tf":"H1"},
 {"id":"S08","name":"London / New York kill-zone reversal","status":"active","tf":"M5"},
 {"id":"S09","name":"78.6% trend retracement","status":"active","tf":"H4"},
 {"id":"S10","name":"Monday range / mid-week expansion","status":"active","tf":"D1"},
 {"id":"S11","name":"Asian session range breakout","status":"active","tf":"M15"},
 {"id":"S12","name":"Bollinger / ATR squeeze expansion","status":"active","tf":"H1"},
 {"id":"S13","name":"Trendline + horizontal confluence","status":"research_only","tf":"H4"},
 {"id":"S14","name":"190 EMA + daily swing breakout","status":"active","tf":"D1"},
 {"id":"S15","name":"DXY / gold divergence","status":"data_dependent","tf":"H1"},
 {"id":"S16","name":"10Y real-yield rejection","status":"context_only","tf":"D1"},
 {"id":"S17","name":"Gold / silver confirmation","status":"data_dependent","tf":"H1"},
 {"id":"S18","name":"Post-CPI / NFP second wave","status":"data_dependent","tf":"M5"},
 {"id":"S19","name":"Session VWAP mean reversion","status":"active","tf":"M5"},
 {"id":"S20","name":"Psychological handle rejection","status":"active","tf":"H1"},
 {"id":"S21","name":"Donchian / Turtle 20- and 55-day breakout","status":"active","tf":"D1"},
 {"id":"S22","name":"LBMA auction-fix anomaly","status":"data_dependent","tf":"M5"},
 {"id":"S23","name":"NR7 daily compression breakout","status":"active","tf":"D1"},
 {"id":"S24","name":"XAU/XAG cointegration / OU spread","status":"data_dependent","tf":"D1"},
 {"id":"S25","name":"Volatility-adaptive allocator","status":"context_only","tf":"H4"},
 {"id":"S26","name":"20/50/190 EMA aligned pullback continuation","status":"active","tf":"H1"},
 {"id":"S27","name":"Expert Wager Daily Fibonacci Continuation","status":"shadow_only","tf":"M15"},
)
CATALOG_BY_ID = {x["id"]: x for x in CATALOG}

# Minimum *completed* broker candles required by each active rule. A rule can
# be data-ready even when another rule sharing its timeframe needs more history.
STRATEGY_MINIMUM_BARS = {
    "S01": {"D1": 105},
    "S02": {"H4": 215},
    "S03": {"H4": 30},
    "S04": {"H1": 205},
    "S05": {"H4": 210},
    "S26": {"H1": 205},
    "S27": {"D1": 244, "M15": 5},
    "S06": {"M5": 20, "D1": 2},
    "S07": {"H1": 30},
    "S08": {"M5": 25},
    "S09": {"H4": 55},
    "S10": {"D1": 8},
    "S11": {"M15": 40},
    "S12": {"H1": 45},
    "S14": {"D1": 205},
    "S19": {"M5": 65},
    "S20": {"H1": 35},
    "S21": {"D1": 60},
    "S23": {"D1": 8, "M15": 30},
}

STRATEGY_NO_SETUP_REASONS = {
    "S01": "The latest completed D1 bar did not produce a 50/100 SMA directional crossover.",
    "S02": "No H4 EMA200-slope and EMA50 pullback/rejection condition is currently complete.",
    "S03": "The latest completed H4 bar did not confirm a 9 SMA / 20 EMA momentum crossover.",
    "S04": "No new H1 20/50/190 EMA alignment transition occurred. An existing alignment does not retrigger by itself.",
    "S05": "The latest H4 RSI did not reclaim or lose 50 with the required EMA200 direction and rejection candle.",
    "S06": "No completed previous-day high/low sweep, displacement and matching three-candle FVG combination was found.",
    "S07": "No completed structure displacement followed by the required opposite-candle-zone retest was found.",
    "S08": "No qualifying stop-run reversal was confirmed inside the New York-local kill zone.",
    "S09": "No aligned H4 78.6% impulse retracement rejection was confirmed.",
    "S10": "No completed Tuesday/Wednesday close expanded beyond the current Monday range.",
    "S11": "No Asian-range breakout with the required London window and tick-volume confirmation was completed.",
    "S12": "No H1 volatility squeeze followed by a volume-confirmed 20-bar range break was found.",
    "S14": "No D1 swing breakout met the EMA190 and RSI direction filters.",
    "S19": "No M5 VWAP-proxy extreme beyond 2.5 weighted deviations produced the required rejection candle.",
    "S20": "No completed H1 rejection of a 50/100 psychological handle was confirmed with directional candle and RSI-slope support.",
    "S21": "The latest completed D1 close did not break either the prior 20-day or 55-day Donchian range.",
    "S23": "No narrowest-of-seven D1 range was followed by a completed M15 breakout.",
    "S26": "No completed H1 pullback to EMA20/EMA50 produced a bullish/bearish rejection while the prior 20/50/190 EMA stack remained aligned.",
    "S27": "No complete Expert Wager D1 LWMA240 breakout, 0.75 rejection, confirmed swing break and M15 stop-hunt sequence is currently active.",
}

# Gold normally has a weekend closure and occasional multi-day holidays.
# Intraday bars remain strictly fresh; D1 history gets a five-calendar-day
# grace period so a valid Friday close is not erased on Monday/holiday sessions.
D1_HISTORY_MAX_AGE_SECONDS = 5 * SECONDS["D1"] + 90
# Candidate eligibility must use the same holiday-aware D1 window as candle
# validation. Otherwise a Friday setup would be discarded on Monday even
# though its D1 source candle was correctly retained.
SIGNAL_MAX_AGE_SECONDS = {
    timeframe: 2 * seconds for timeframe, seconds in SECONDS.items()
}
SIGNAL_MAX_AGE_SECONDS["D1"] = D1_HISTORY_MAX_AGE_SECONDS
SPREAD_GATED_STRATEGY_IDS = {"S06", "S08", "S11", "S19"}

# S07 is a sequence, not a single-candle coincidence: allow a retest for up to
# twelve completed H1 bars after the displacement candle.
S07_MAX_RETEST_BARS = 12


def _utc(value: datetime | None) -> datetime:
    if value is None: return datetime.now(timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def timeframe_bucket(
    now: datetime,
    timeframe: str,
    server_utc_offset_hours: float = 0.0,
) -> int:
    """Return the current MT5 bar bucket using the broker's configured clock."""
    tf = str(timeframe).upper()
    if tf not in SECONDS:
        raise ValueError(f"Unsupported XAUUSD radar timeframe: {timeframe}")
    offset = float(server_utc_offset_hours)
    if not math.isfinite(offset) or not -14.0 <= offset <= 14.0:
        raise ValueError("MT5 server UTC offset must be finite and between -14 and +14 hours")
    server_epoch = _utc(now).timestamp() + offset * 3600.0
    return int(server_epoch // SECONDS[tf])


def _bars(rows: list[Any] | None, tf: str, now: datetime) -> list[dict[str, Any]]:
    """Drop the forming candle (MT5 bar index 0) and reject malformed OHLC."""
    result=[]
    for row in rows or []:
        stamp=getattr(row,"timestamp",None)
        if stamp is None and isinstance(row,dict): stamp=row.get("timestamp") or row.get("time")
        if stamp is None: continue
        stamp=_utc(stamp)
        if stamp+timedelta(seconds=SECONDS[tf])>now: continue
        try:
            bar={"time":stamp,"open":float(row.get("open") if isinstance(row,dict) else row.open),
                 "high":float(row.get("high") if isinstance(row,dict) else row.high),
                 "low":float(row.get("low") if isinstance(row,dict) else row.low),
                 "close":float(row.get("close") if isinstance(row,dict) else row.close),
                 "volume":float((row.get("volume") if isinstance(row,dict) else getattr(row,"volume",0)) or 0)}
        except (TypeError,ValueError,AttributeError): continue
        if not all(math.isfinite(bar[k]) and bar[k]>0 for k in ("open","high","low","close")): continue
        if bar["high"]<max(bar["open"],bar["close"]) or bar["low"]>min(bar["open"],bar["close"]) or bar["low"]>bar["high"]: continue
        result.append(bar)
    result.sort(key=lambda x:x["time"])
    if any(b["time"]<=a["time"] for a,b in zip(result,result[1:])):
        raise ValueError(f"Duplicate/non-monotonic {tf} candle timestamps")
    # A stale cached series must not create a fresh trigger after a terminal gap.
    # Daily candles need a wider grace period for weekends and public holidays.
    maximum_age = (
        D1_HISTORY_MAX_AGE_SECONDS if tf == "D1"
        else 2 * SECONDS[tf] + 90
    )
    if result and (now - result[-1]["time"]).total_seconds() > maximum_age:
        return []
    return result


def _sma(v:list[float],n:int)->float|None:
    return sum(v[-n:])/n if n>0 and len(v)>=n else None


def _ema_series(v:list[float],n:int)->list[float]:
    if not v:return []
    a=2/(n+1);out=[v[0]]
    for x in v[1:]:out.append(a*x+(1-a)*out[-1])
    return out


def _ema(v:list[float],n:int)->float|None:
    return _ema_series(v,n)[-1] if len(v)>=n else None


def _rsi(v:list[float],n:int=14)->float|None:
    if len(v)<=n:return None
    d=[v[i]-v[i-1] for i in range(len(v)-n,len(v))]
    g=sum(max(x,0) for x in d)/n;l=sum(max(-x,0) for x in d)/n
    return 100.0 if l==0 and g>0 else (50.0 if l==0 else 100-100/(1+g/l))


def _atr(b:list[dict[str,Any]],n:int=14)->float|None:
    if len(b)<n+1:return None
    tr=[max(x["high"]-x["low"],abs(x["high"]-p["close"]),abs(x["low"]-p["close"])) for p,x in zip(b[-n-1:-1],b[-n:])]
    return sum(tr)/len(tr) if tr else None


def _reject(x:dict[str,Any],side:str)->bool:
    span=max(x["high"]-x["low"],1e-9);body=abs(x["close"]-x["open"])
    lw=min(x["open"],x["close"])-x["low"];uw=x["high"]-max(x["open"],x["close"])
    return x["close"]>x["open"] and lw>=max(body*.7,span*.2) if side=="buy" else x["close"]<x["open"] and uw>=max(body*.7,span*.2)


def _armed(sid:str,side:str,tf:str,bar:dict[str,Any],level:float,reason:str)->dict[str,Any]:
    return {"strategy_id":sid,"strategy":CATALOG_BY_ID[sid]["name"],"direction":side,"timeframe":tf,
            "state":"ARMED","source_bar_at":bar["time"].isoformat(),"reference_entry":None,
            "reference_stop":None,"reference_target":None,"reference_risk_reward":None,
            "trigger_level":round(float(level),2),"rationale":reason[:800],
            "invalidation":"The market closes through the setup's structural invalidation boundary.",
            "data_source":"MT5 broker XAUUSD completed OHLC","is_order":False}


def _signal(sid:str,side:str,tf:str,bar:dict[str,Any],entry:float,stop:float,reason:str,rr:float=2.0,level:float|None=None)->dict[str,Any]|None:
    risk=abs(entry-stop)
    if not math.isfinite(risk) or risk<=0:return None
    target=entry+risk*rr if side=="buy" else entry-risk*rr
    return {"strategy_id":sid,"strategy":CATALOG_BY_ID[sid]["name"],"direction":side,"timeframe":tf,
            "state":"TRIGGERED","source_bar_at":bar["time"].isoformat(),"reference_entry":round(entry,2),
            "reference_stop":round(stop,2),"reference_target":round(target,2),"reference_risk_reward":rr,
            "trigger_level":round(level,2) if level is not None else None,"rationale":reason[:800],
            "invalidation":f"Price invalidates the setup beyond {stop:.2f}.","data_source":"MT5 broker XAUUSD completed OHLC",
            "is_order":False}


def _detect(
    b:dict[str,list[dict[str,Any]]],
    now:datetime,
    spread:float,
    max_scalp_spread:float,
    server_utc_offset_hours:float=0.0,
    point_size:float=0.01,
    previous_strategy_states:dict[str,Any]|None=None,
)->tuple[list[dict[str,Any]],dict[str,Any]]:
    out=[];notes=[]
    previous_strategy_states = (
        previous_strategy_states if isinstance(previous_strategy_states, dict) else {}
    )
    server_offset=timedelta(hours=float(server_utc_offset_hours))
    server_now=now+server_offset
    m5,m15,h1,h4,d1=(b.get(x,[]) for x in ("M5","M15","H1","H4","D1"))
    s27_candidate = evaluate_s27(
        d1, m15, previous_strategy_states.get("S27", {}),
        now=now, point_size=point_size,
    )
    if s27_candidate is not None:
        out.append(s27_candidate)
    # S01: daily 50/100 SMA directional cross.
    if len(d1)>=105:
        c=[x["close"] for x in d1];f0,f1=_sma(c[:-1],50),_sma(c,50);s0,s1=_sma(c[:-1],100),_sma(c,100);a=_atr(d1)
        if a and None not in (f0,f1,s0,s1):
            if f0<=s0 and f1>s1:
                q=_signal("S01","buy","D1",d1[-1],d1[-1]["close"],d1[-1]["close"]-2.5*a,"Completed D1 50 SMA crossed above 100 SMA.",2.5)
                if q:out.append(q)
            elif f0>=s0 and f1<s1:
                q=_signal("S01","sell","D1",d1[-1],d1[-1]["close"],d1[-1]["close"]+2.5*a,"Completed D1 50 SMA crossed below 100 SMA.",2.5)
                if q:out.append(q)
    # S02: H4 200 EMA slope + 50 EMA touch/rejection.
    if len(h4)>=215:
        c=[x["close"] for x in h4];e50=_ema(c,50);e200=_ema_series(c,200);a=_atr(h4);z=h4[-1]
        if a and e50 and len(e200)>=11 and abs(z["close"]-e50)<=.55*a:
            if e200[-1]>e200[-11] and z["close"]>e200[-1] and _reject(z,"buy"):
                q=_signal("S02","buy","H4",z,z["close"],z["low"]-.5*a,"Rising H4 EMA200; pullback touched EMA50 and bullishly rejected.",2.5)
                if q:out.append(q)
            elif e200[-1]<e200[-11] and z["close"]<e200[-1] and _reject(z,"sell"):
                q=_signal("S02","sell","H4",z,z["close"],z["high"]+.5*a,"Falling H4 EMA200; pullback touched EMA50 and bearishly rejected.",2.5)
                if q:out.append(q)
            elif e200[-1]>e200[-11] and z["close"]>e200[-1]:
                out.append(_armed("S02","buy","H4",z,e50,"Bullish H4 200 EMA slope and price is retesting the 50 EMA; waiting for a completed bullish rejection candle."))
            elif e200[-1]<e200[-11] and z["close"]<e200[-1]:
                out.append(_armed("S02","sell","H4",z,e50,"Bearish H4 200 EMA slope and price is retesting the 50 EMA; waiting for a completed bearish rejection candle."))
    # S03: H4 9 SMA / 20 EMA cross.
    if len(h4)>=30:
        c=[x["close"] for x in h4];f0,f1=_sma(c[:-1],9),_sma(c,9);e0,e1=_ema(c[:-1],20),_ema(c,20);a=_atr(h4);z=h4[-1]
        if a and None not in (f0,f1,e0,e1):
            if f0<=e0 and f1>e1 and z["close"]>max(f1,e1):
                q=_signal("S03","buy","H4",z,z["close"],z["close"]-2*a,"H4 9 SMA crossed above 20 EMA; confirmation closed above both.",2.5)
                if q:out.append(q)
            elif f0>=e0 and f1<e1 and z["close"]<min(f1,e1):
                q=_signal("S03","sell","H4",z,z["close"],z["close"]+2*a,"H4 9 SMA crossed below 20 EMA; confirmation closed below both.",2.5)
                if q:out.append(q)
    # S04: 20/50/190 EMA alignment. Trigger only when the alignment is newly
    # established; do not create another trade on every H1 close while the
    # same trend stack remains in place.
    if len(h1)>=205:
        c=[x["close"] for x in h1]
        e20,e50,e190=(_ema(c,n) for n in (20,50,190))
        p20,p50,p190=(_ema(c[:-1],n) for n in (20,50,190))
        a=_atr(h1);z=h1[-1];previous_close=c[-2]
        if a and None not in (e20,e50,e190,p20,p50,p190):
            bullish_now=z["close"]>e20>e50>e190
            bearish_now=z["close"]<e20<e50<e190
            bullish_before=previous_close>p20>p50>p190
            bearish_before=previous_close<p20<p50<p190
            if bullish_now and not bullish_before:
                q=_signal("S04","buy","H1",z,z["close"],min(e50,z["low"])-.5*a,"H1 price and EMAs have newly aligned 20 > 50 > 190.",2.5)
                if q:out.append(q)
            elif bearish_now and not bearish_before:
                q=_signal("S04","sell","H1",z,z["close"],max(e50,z["high"])+.5*a,"H1 price and EMAs have newly aligned 20 < 50 < 190.",2.5)
                if q:out.append(q)
    # S05: RSI reclaim of 50 in direction of H4 EMA200.
    if len(h4)>=210:
        c=[x["close"] for x in h4];e200=_ema(c,200);r0,r1=_rsi(c[:-1]),_rsi(c);a=_atr(h4);z=h4[-1]
        if a and e200 and r0 is not None and r1 is not None:
            if z["close"]>e200 and r0<=50<r1 and _reject(z,"buy"):
                q=_signal("S05","buy","H4",z,z["close"],z["low"]-a,"H4 price above EMA200; RSI crossed back above 50 after a pullback.",2.25)
                if q:out.append(q)
            elif z["close"]<e200 and r0>=50>r1 and _reject(z,"sell"):
                q=_signal("S05","sell","H4",z,z["close"],z["high"]+a,"H4 price below EMA200; RSI crossed back below 50 after a bounce.",2.25)
                if q:out.append(q)
    # S26: continuation pullbacks after an H1 EMA stack is already
    # established. S04 remains the one-time alignment transition; S26 is the
    # separate recurring setup requiring a later EMA20/EMA50 retest/rejection.
    if len(h1)>=205:
        c=[x["close"] for x in h1]
        e20,e50,e190=(_ema(c,n) for n in (20,50,190))
        p20,p50,p190=(_ema(c[:-1],n) for n in (20,50,190))
        a=_atr(h1);z=h1[-1];previous_close=c[-2]
        if a and None not in (e20,e50,e190,p20,p50,p190):
            bullish_now=z["close"]>e20>e50>e190
            bearish_now=z["close"]<e20<e50<e190
            bullish_before=p20>p50>p190 and previous_close>p50
            bearish_before=p20<p50<p190 and previous_close<p50
            touch_buffer=0.20*a
            bullish_ema_touch=any(
                z["low"]<=level+touch_buffer and z["high"]>=level-touch_buffer
                for level in (e20,e50)
            )
            bearish_ema_touch=any(
                z["high"]>=level-touch_buffer and z["low"]<=level+touch_buffer
                for level in (e20,e50)
            )
            if (
                bullish_now and bullish_before and bullish_ema_touch
                and z["close"]>e20 and z["close"]>e50 and _reject(z,"buy")
            ):
                stop=min(z["low"],e50)-0.25*a
                q=_signal(
                    "S26","buy","H1",z,z["close"],stop,
                    "Existing H1 20>50>190 EMA stack held; a later pullback touched EMA20/EMA50 and a completed bullish rejection reclaimed both.",
                    2.5,min(e20,e50),
                )
                if q and abs(q["reference_entry"]-q["reference_stop"])<=3.5*a:
                    q["event_identity"]=f"{z['time'].isoformat()}|bullish-ema-pullback"
                    out.append(q)
            elif (
                bearish_now and bearish_before and bearish_ema_touch
                and z["close"]<e20 and z["close"]<e50 and _reject(z,"sell")
            ):
                stop=max(z["high"],e50)+0.25*a
                q=_signal(
                    "S26","sell","H1",z,z["close"],stop,
                    "Existing H1 20<50<190 EMA stack held; a later pullback touched EMA20/EMA50 and a completed bearish rejection reclaimed neither.",
                    2.5,max(e20,e50),
                )
                if q and abs(q["reference_entry"]-q["reference_stop"])<=3.5*a:
                    q["event_identity"]=f"{z['time'].isoformat()}|bearish-ema-pullback"
                    out.append(q)
    # S06: previous-day liquidity sweep, displacement and FVG.
    if len(m5)>=20 and len(d1)>=2 and spread<=max_scalp_spread:
        pdh,pdl=d1[-2]["high"],d1[-2]["low"];a,b0,c=m5[-3:];atr=_atr(m5)
        if atr:
            low_sweep_bar=next(
                (x for x in reversed(m5[-8:-1]) if x["low"]<pdl),None
            )
            high_sweep_bar=next(
                (x for x in reversed(m5[-8:-1]) if x["high"]>pdh),None
            )
            swept_low=low_sweep_bar is not None and c["close"]>pdl
            swept_high=high_sweep_bar is not None and c["close"]<pdh
            bull_gap=c["low"]>a["high"] and b0["close"]>b0["open"] and abs(b0["close"]-b0["open"])>=.65*atr
            bear_gap=c["high"]<a["low"] and b0["close"]<b0["open"] and abs(b0["close"]-b0["open"])>=.65*atr
            if swept_low and bull_gap:
                entry=(c["low"]+a["high"])/2;sl=min(x["low"] for x in m5[-8:])-.15*atr
                if abs(c["close"]-entry)<=1.25*atr:
                    q=_signal("S06","buy","M5",c,entry,sl,"PDL swept/reclaimed; bullish displacement left a three-candle FVG. Entry reference is its midpoint.",3.0)
                    if q:
                        q["event_identity"]=(
                            f"{low_sweep_bar['time'].isoformat()}|PDL:{pdl:.2f}"
                        )
                        out.append(q)
            elif swept_high and bear_gap:
                entry=(c["high"]+a["low"])/2;sl=max(x["high"] for x in m5[-8:])+.15*atr
                if abs(c["close"]-entry)<=1.25*atr:
                    q=_signal("S06","sell","M5",c,entry,sl,"PDH swept/rejected; bearish displacement left a three-candle FVG. Entry reference is its midpoint.",3.0)
                    if q:
                        q["event_identity"]=(
                            f"{high_sweep_bar['time'].isoformat()}|PDH:{pdh:.2f}"
                        )
                        out.append(q)
            elif swept_low:
                out.append(_armed("S06","buy","M5",c,pdl,"PDL has been swept and reclaimed; waiting for bullish displacement and a three-candle FVG before the setup triggers."))
            elif swept_high:
                out.append(_armed("S06","sell","M5",c,pdh,"PDH has been swept and rejected; waiting for bearish displacement and a three-candle FVG before the setup triggers."))
    # S07: stateful order-block sequence. First record a completed
    # displacement and its last opposing candle. Only a later H1 candle can
    # retest and reject that zone; the displacement candle cannot trigger it.
    if len(h1)>=30:
        z=h1[-1]
        atr=_atr(h1)
        prior_setup = previous_strategy_states.get("S07", {})
        prior_setup = prior_setup if isinstance(prior_setup, dict) else {}
        setup = prior_setup.get("setup", {})
        setup = setup if isinstance(setup, dict) else {}
        active_setup = prior_setup.get("state") == "ARMED" and bool(setup)
        handled_active_setup = False

        if atr and active_setup:
            try:
                displacement_at = datetime.fromisoformat(
                    str(setup.get("displacement_at", "")).replace("Z", "+00:00")
                )
                if displacement_at.tzinfo is None:
                    displacement_at = displacement_at.replace(tzinfo=timezone.utc)
                else:
                    displacement_at = displacement_at.astimezone(timezone.utc)
                displacement_indexes = [
                    index for index, bar in enumerate(h1)
                    if bar["time"] == displacement_at
                ]
                # Count actual completed broker bars, not wall-clock hours;
                # weekends and market closures must not expire a setup early.
                age_bars = (
                    len(h1) - 1 - displacement_indexes[-1]
                    if displacement_indexes
                    else (z["time"] - displacement_at).total_seconds() / SECONDS["H1"]
                )
                zone_low = float(setup["zone_low"])
                zone_high = float(setup["zone_high"])
                side = str(setup["direction"])
                if zone_low < zone_high and age_bars == 0:
                    # Keep the displacement armed during every scan of the
                    # same completed H1 bar. Never allow the displacement bar
                    # itself to count as its own later retest.
                    handled_active_setup = True
                    q = _armed(
                        "S07", side, "H1", z,
                        zone_high if side == "buy" else zone_low,
                        "Displacement is confirmed and its order-block zone is armed; waiting for a later completed H1 candle to retest and reject the zone.",
                    )
                    q["event_identity"] = str(setup.get("event_identity") or "")
                    q["setup"] = dict(setup)
                    q["setup_bars_elapsed"] = 0
                    out.append(q)
                elif zone_low < zone_high and 0 < age_bars <= S07_MAX_RETEST_BARS:
                    handled_active_setup = True
                    invalidated = (
                        z["close"] < zone_low if side == "buy"
                        else z["close"] > zone_high
                    )
                    if invalidated:
                        q = _armed(
                            "S07", side, "H1", z,
                            zone_high if side == "buy" else zone_low,
                            "The completed H1 close crossed the far edge of the recorded order-block zone; setup invalidated.",
                        )
                        q["state"] = "REJECTED"
                        q["reason_code"] = "ORDER_BLOCK_INVALIDATED"
                        q["event_identity"] = str(setup.get("event_identity") or "")
                        q["setup"] = dict(setup)
                        out.append(q)
                    else:
                        if side == "buy":
                            touched = z["low"] <= zone_high and z["high"] >= zone_low
                            rejected = (
                                touched and z["close"] > zone_high and z["close"] > z["open"]
                                and (
                                    _reject(z, "buy")
                                    or z["close"] - z["open"] >= 0.45 * atr
                                )
                            )
                            entry_level = zone_high
                            stop = zone_low - 0.25 * atr
                            rationale = (
                                "A later completed H1 candle retested the last bearish candle zone "
                                "after bullish range displacement, then reclaimed and rejected above it."
                            )
                        else:
                            touched = z["high"] >= zone_low and z["low"] <= zone_high
                            rejected = (
                                touched and z["close"] < zone_low and z["close"] < z["open"]
                                and (
                                    _reject(z, "sell")
                                    or z["open"] - z["close"] >= 0.45 * atr
                                )
                            )
                            entry_level = zone_low
                            stop = zone_high + 0.25 * atr
                            rationale = (
                                "A later completed H1 candle retested the last bullish candle zone "
                                "after bearish range displacement, then rejected and closed below it."
                            )
                        if rejected:
                            q = _signal(
                                "S07", side, "H1", z, z["close"], stop,
                                rationale, 2.5, entry_level,
                            )
                            if q and abs(q["reference_entry"] - q["reference_stop"]) <= 3.5 * atr:
                                q["event_identity"] = str(setup.get("event_identity") or "")
                                q["setup"] = dict(setup)
                                out.append(q)
                            else:
                                q = _armed(
                                    "S07", side, "H1", z, entry_level,
                                    "The retest candle formed but its structural risk is outside the permitted 3.5 ATR setup range.",
                                )
                                q["state"] = "REJECTED"
                                q["reason_code"] = "INVALID_STRUCTURAL_RISK"
                                q["event_identity"] = str(setup.get("event_identity") or "")
                                q["setup"] = dict(setup)
                                out.append(q)
                        else:
                            q = _armed(
                                "S07", side, "H1", z, entry_level,
                                "Displacement zone remains valid; waiting for a later completed H1 retest and rejection.",
                            )
                            q["event_identity"] = str(setup.get("event_identity") or "")
                            q["setup"] = dict(setup)
                            q["setup_bars_elapsed"] = int(age_bars)
                            out.append(q)
                elif zone_low < zone_high and age_bars > S07_MAX_RETEST_BARS:
                    handled_active_setup = True
                    q = _armed(
                        "S07", side, "H1", z,
                        zone_high if side == "buy" else zone_low,
                        f"The recorded order-block zone expired after {S07_MAX_RETEST_BARS} completed H1 bars without a valid retest.",
                    )
                    q["state"] = "REJECTED"
                    q["reason_code"] = "ORDER_BLOCK_EXPIRED"
                    q["event_identity"] = str(setup.get("event_identity") or "")
                    q["setup"] = dict(setup)
                    out.append(q)
                else:
                    handled_active_setup = False
            except (KeyError, TypeError, ValueError, OverflowError):
                handled_active_setup = False

        if atr and not handled_active_setup:
            prior_bars = h1[-12:-1]
            bearish_origin = next(
                (x for x in reversed(h1[-8:-1]) if x["close"] < x["open"]),
                None,
            )
            bullish_origin = next(
                (x for x in reversed(h1[-8:-1]) if x["close"] > x["open"]),
                None,
            )
            bullish_displacement = bool(
                bearish_origin
                and prior_bars
                and max(x["high"] for x in prior_bars) < z["close"]
                and z["close"] - z["open"] >= 1.2 * atr
            )
            bearish_displacement = bool(
                bullish_origin
                and prior_bars
                and min(x["low"] for x in prior_bars) > z["close"]
                and z["open"] - z["close"] >= 1.2 * atr
            )
            origin = bearish_origin if bullish_displacement else (
                bullish_origin if bearish_displacement else None
            )
            if origin is not None:
                side = "buy" if bullish_displacement else "sell"
                zone_low, zone_high = float(origin["low"]), float(origin["high"])
                direction_name = "bullish" if side == "buy" else "bearish"
                origin_name = "last bearish" if side == "buy" else "last bullish"
                identity = (
                    f"{z['time'].isoformat()}|{direction_name}-zone:"
                    f"{zone_low:.5f}:{zone_high:.5f}"
                )
                setup = {
                    "direction": side,
                    "displacement_at": z["time"].isoformat(),
                    "origin_candle_at": origin["time"].isoformat(),
                    "zone_low": zone_low,
                    "zone_high": zone_high,
                    "expires_after_completed_h1_bars": S07_MAX_RETEST_BARS,
                    "event_identity": identity,
                }
                q = _armed(
                    "S07", side, "H1", z,
                    zone_high if side == "buy" else zone_low,
                    f"Completed {direction_name} H1 displacement broke the prior 11-bar range. "
                    f"The {origin_name} candle zone is recorded; waiting for a later retest "
                    f"within {S07_MAX_RETEST_BARS} completed H1 bars.",
                )
                q["event_identity"] = identity
                q["setup"] = setup
                q["setup_bars_elapsed"] = 0
                out.append(q)
    # S08: stop-run reversal only inside NY-local kill zones (DST-aware).
    if len(m5)>=25 and spread<=max_scalp_spread:
        z=m5[-1];local=now.astimezone(ZoneInfo("America/New_York"));t=local.time()
        active=time(2,0)<=t<time(5,0) or time(8,30)<=t<time(11,30)
        if active:
            prior=m5[-21:-1];hi=max(x["high"] for x in prior);lo=min(x["low"] for x in prior);a=_atr(m5)
            if a and z["high"]>hi and z["close"]<hi and _reject(z,"sell"):
                q=_signal("S08","sell","M5",z,z["close"],z["high"]+.35*a,"During New York-local kill zone, price swept recent M5 highs and closed back below.",2.5)
                if q:out.append(q)
            elif a and z["low"]<lo and z["close"]>lo and _reject(z,"buy"):
                q=_signal("S08","buy","M5",z,z["close"],z["low"]-.35*a,"During New York-local kill zone, price swept recent M5 lows and closed back above.",2.5)
                if q:out.append(q)
    # S09: 78.6% H4 impulse retracement + aligned EMA trend.
    if len(h4)>=55:
        w=h4[-40:];hb=max(w,key=lambda x:x["high"]);lb=min(w,key=lambda x:x["low"]);c=[x["close"] for x in h4]
        e20,e50=_ema(c,20),_ema(c,50);a=_atr(h4);z=h4[-1]
        if a and e20 and e50 and hb["high"]>lb["low"]:
            if lb["time"]<hb["time"] and e20>e50:
                level=hb["high"]-(hb["high"]-lb["low"])*.786
                if abs(z["low"]-level)<=.25*a and _reject(z,"buy"):
                    q=_signal("S09","buy","H4",z,z["close"],lb["low"]-.25*a,"Aligned H4 uptrend rejected its 78.6% impulse retracement.",2.5,level)
                    if q:
                        q["event_identity"]=(
                            f"{lb['time'].isoformat()}|{hb['time'].isoformat()}|{level:.2f}"
                        )
                        out.append(q)
            elif hb["time"]<lb["time"] and e20<e50:
                level=lb["low"]+(hb["high"]-lb["low"])*.786
                if abs(z["high"]-level)<=.25*a and _reject(z,"sell"):
                    q=_signal("S09","sell","H4",z,z["close"],hb["high"]+.25*a,"Aligned H4 downtrend rejected its 78.6% impulse retracement.",2.5,level)
                    if q:
                        q["event_identity"]=(
                            f"{lb['time'].isoformat()}|{hb['time'].isoformat()}|{level:.2f}"
                        )
                        out.append(q)
    # S10: Tuesday/Wednesday close beyond Monday's range.
    if len(d1)>=8:
        z=d1[-1]
        z_server_time=z["time"]+server_offset
        week=z_server_time.isocalendar()[:2]
        monday=next((
            x for x in d1[:-1]
            if (x["time"]+server_offset).isocalendar()[:2]==week
            and (x["time"]+server_offset).weekday()==0
        ),None)
        a=_atr(d1)
        if monday and a and z_server_time.weekday() in (1,2):
            previous=d1[-2]
            previous_is_same_week=(
                (previous["time"]+server_offset).isocalendar()[:2] == week
            )
            already_expanded_up=previous_is_same_week and previous["close"]>monday["high"]
            already_expanded_down=previous_is_same_week and previous["close"]<monday["low"]
            if z["close"]>monday["high"] and z["close"]>z["open"] and not already_expanded_up:
                q=_signal("S10","buy","D1",z,z["close"],monday["high"]-.25*a,"First completed Tuesday/Wednesday close to expand above Monday's weekly range.",2.0)
                if q:out.append(q)
            elif z["close"]<monday["low"] and z["close"]<z["open"] and not already_expanded_down:
                q=_signal("S10","sell","D1",z,z["close"],monday["low"]+.25*a,"First completed Tuesday/Wednesday close to expand below Monday's weekly range.",2.0)
                if q:out.append(q)
    # S11: Asian range breakout on M15 (UTC window; documented as a configurable proxy).
    if len(m15)>=40 and spread<=max_scalp_spread:
        z=m15[-1];asia=[x for x in m15 if x["time"].date()==z["time"].date() and time(0,0)<=x["time"].time()<time(7,0)];a=_atr(m15)
        vol=[x["volume"] for x in m15[-21:-1] if x["volume"]>0];vr=z["volume"]/mean(vol) if vol and z["volume"]>0 else 0
        london_local=now.astimezone(ZoneInfo("Europe/London")).time()
        if a and len(asia)>=12 and time(7,0)<=london_local<time(12,0):
            hi=max(x["high"] for x in asia);lo=min(x["low"] for x in asia)
            previous_close=m15[-2]["close"]
            if z["close"]>hi and previous_close<=hi and z["close"]>z["open"] and vr>=1.2:
                q=_signal("S11","buy","M15",z,z["close"],(hi+lo)/2,"First completed M15 close through the UTC Asian high with tick-volume at least 1.2x its prior-20-bar average.",2.0)
                if q:out.append(q)
            elif z["close"]<lo and previous_close>=lo and z["close"]<z["open"] and vr>=1.2:
                q=_signal("S11","sell","M15",z,z["close"],(hi+lo)/2,"First completed M15 close through the UTC Asian low with tick-volume at least 1.2x its prior-20-bar average.",2.0)
                if q:out.append(q)
            elif abs(z["close"]-hi)<=.25*a and z["close"]<=hi:
                out.append(_armed("S11","buy","M15",z,hi,"Price is approaching the UTC Asian high; waiting for a completed M15 close above range with tick-volume confirmation."))
            elif abs(z["close"]-lo)<=.25*a and z["close"]>=lo:
                out.append(_armed("S11","sell","M15",z,lo,"Price is approaching the UTC Asian low; waiting for a completed M15 close below range with tick-volume confirmation."))
    # S12: Bollinger width / ATR compression then range break.
    if len(h1)>=45:
        z=h1[-1];c=[x["close"] for x in h1];sd=pstdev(c[-21:-1]) if len(c[-21:-1])==20 else None;mid=_sma(c[:-1],20);a=_atr(h1)
        vol=[x["volume"] for x in h1[-21:-1] if x["volume"]>0];vr=z["volume"]/mean(vol) if vol and z["volume"]>0 else 0
        if a and sd is not None and mid and 2*sd<1.5*a and vr>=1.2:
            hi=max(x["high"] for x in h1[-21:-1]);lo=min(x["low"] for x in h1[-21:-1])
            previous_window=h1[-22:-2]
            previous_hi=max(x["high"] for x in previous_window)
            previous_lo=min(x["low"] for x in previous_window)
            previous_close=h1[-2]["close"]
            if z["close"]>hi and previous_close<=previous_hi:
                q=_signal("S12","buy","H1",z,z["close"],z["close"]-1.5*a,"First H1 close through the 20-bar range after a Bollinger-width/ATR squeeze, with volume confirmation.",2.5)
                if q:out.append(q)
            elif z["close"]<lo and previous_close>=previous_lo:
                q=_signal("S12","sell","H1",z,z["close"],z["close"]+1.5*a,"First H1 close through the 20-bar range after a Bollinger-width/ATR squeeze, with volume confirmation.",2.5)
                if q:out.append(q)
    notes.append("S13 diagonal trendline logic remains research-only until pivot/line-fit parameters are frozen and validated.")
    # S14: 190 EMA + D1 20-day level breakout + RSI band.
    if len(d1)>=205:
        z=d1[-1];c=[x["close"] for x in d1];e190=_ema(c,190);r=_rsi(c);a=_atr(d1)
        hi=max(x["high"] for x in d1[-21:-1]);lo=min(x["low"] for x in d1[-21:-1])
        previous_window=d1[-22:-2]
        previous_hi=max(x["high"] for x in previous_window)
        previous_lo=min(x["low"] for x in previous_window)
        previous_close=d1[-2]["close"]
        if a and e190 and r is not None:
            if z["close"]>hi and previous_close<=previous_hi and z["close"]>e190 and 50<=r<=70:
                q=_signal("S14","buy","D1",z,z["close"],hi-1.5*a,"First completed D1 close through the 20-day high, above EMA190, RSI 50-70.",2.5)
                if q:out.append(q)
            elif z["close"]<lo and previous_close>=previous_lo and z["close"]<e190 and 30<=r<=50:
                q=_signal("S14","sell","D1",z,z["close"],lo+1.5*a,"First completed D1 close through the 20-day low, below EMA190, RSI 30-50.",2.5)
                if q:out.append(q)
    # S19: M5 session VWAP; broker tick volume is not consolidated exchange volume.
    if len(m5)>=65 and spread<=max_scalp_spread:
        session_date=server_now.date()
        today=[
            x for x in m5
            if (x["time"]+server_offset).date()==session_date
        ]
        sample=today[-60:]
        if len(sample)>=25 and all(x["volume"]>0 for x in sample):
            w=[x["volume"] for x in sample];p=[(x["high"]+x["low"]+x["close"])/3 for x in sample];total=sum(w)
            vwap=sum(x*y for x,y in zip(p,w))/total if total else 0
            sd=math.sqrt(sum(y*(x-vwap)**2 for x,y in zip(p,w))/total) if total else 0
            z=sample[-1];a=_atr(sample)
            if sd>0 and a:
                if z["close"]<vwap-2.5*sd and _reject(z,"buy"):
                    q=_signal("S19","buy","M5",z,z["close"],z["low"]-.5*a,"M5 price extended below VWAP-2.5 weighted SD and printed bullish rejection; tick-volume VWAP proxy.",max(.8,(vwap-z["close"])/a))
                    if q and q["reference_target"]<=vwap+0.1*a:out.append(q)
                elif z["close"]>vwap+2.5*sd and _reject(z,"sell"):
                    q=_signal("S19","sell","M5",z,z["close"],z["high"]+.5*a,"M5 price extended above VWAP+2.5 weighted SD and printed bearish rejection; tick-volume VWAP proxy.",max(.8,(z["close"]-vwap)/a))
                    if q and q["reference_target"]>=vwap-0.1*a:out.append(q)
    # S20: completed H1 rejection at a $50/$100 psychological handle.
    # The candle must actually trade through the handle and close back on the
    # rejecting side. RSI direction is confluence; an extreme RSI is not required.
    if len(h1)>=35:
        z=h1[-1]
        closes=[x["close"] for x in h1]
        r0,r1=_rsi(closes[:-1]),_rsi(closes)
        a=_atr(h1)
        if a and r0 is not None and r1 is not None:
            proposed=[round(z["close"]/step)*step for step in (100.0,50.0)]
            levels=sorted(set(proposed),key=lambda level:abs(z["close"]-level))
            for level in levels:
                touched=z["low"]<=level<=z["high"]
                if not touched:
                    continue
                if z["close"]>level and _reject(z,"buy") and r1>=30 and r1>=r0:
                    q=_signal(
                        "S20","buy","H1",z,z["close"],
                        min(z["low"],level-.35*a),
                        "Completed H1 candle swept a $50/$100 psychological handle, closed bullishly back above it, and RSI was recovering without requiring an extreme reading.",
                        2.5,level,
                    )
                    if q:out.append(q)
                elif z["close"]<level and _reject(z,"sell") and r1<=70 and r1<=r0:
                    q=_signal(
                        "S20","sell","H1",z,z["close"],
                        max(z["high"],level+.35*a),
                        "Completed H1 candle swept a $50/$100 psychological handle, closed bearishly back below it, and RSI was weakening without requiring an extreme reading.",
                        2.5,level,
                    )
                    if q:out.append(q)
                break
    # S21: Donchian/Turtle close beyond previous 20/55 D1 range.
    if len(d1)>=60:
        z=d1[-1];a=_atr(d1)
        if a:
            for n in (20,55):
                w=d1[-n-1:-1];hi=max(x["high"] for x in w);lo=min(x["low"] for x in w)
                previous_window=d1[-n-2:-2]
                previous_hi=max(x["high"] for x in previous_window)
                previous_lo=min(x["low"] for x in previous_window)
                previous_close=d1[-2]["close"]
                if z["close"]>hi and previous_close<=previous_hi:
                    q=_signal("S21","buy","D1",z,z["close"],z["close"]-2*a,f"First completed D1 close through the prior {n}-day Donchian high; initial stop reference 2 ATR.",3.0)
                    if q:out.append(q)
                elif z["close"]<lo and previous_close>=previous_lo:
                    q=_signal("S21","sell","D1",z,z["close"],z["close"]+2*a,f"First completed D1 close through the prior {n}-day Donchian low; initial stop reference 2 ATR.",3.0)
                    if q:out.append(q)
    # S23: NR7 daily compression followed by an M15 breakout.
    if len(d1)>=8 and len(m15)>=30:
        nr=d1[-1];ranges=[x["high"]-x["low"] for x in d1[-8:-1]];z=m15[-1]
        if ranges and nr["high"]-nr["low"]<min(ranges):
            previous_close=m15[-2]["close"]
            if z["close"]>nr["high"] and previous_close<=nr["high"]:
                q=_signal("S23","buy","M15",z,z["close"],nr["low"],"First completed M15 close through the NR7 daily high.",2.5)
                if q:out.append(q)
            elif z["close"]<nr["low"] and previous_close>=nr["low"]:
                q=_signal("S23","sell","M15",z,z["close"],nr["high"],"First completed M15 close through the NR7 daily low.",2.5)
                if q:out.append(q)
    notes.extend([
      "S15 needs a current DXY/valid proxy series; FRED broad-dollar index is not ICE DXY and is not used as an intraday trigger.",
      "S16 FRED real yields are slow macro context, not a real-time yield-sweep trigger.",
      "S17/S24 are disabled until a permitted XAGUSD reference series and cointegration validation exist; BULLIONYX execution remains XAUUSD-only.",
      "S18 needs scheduled event times, first-print actual/consensus and verified release data; headline text alone cannot trigger it.",
      "S22 needs official LBMA auction benchmark values; broker spot candles alone are insufficient."
    ])
    atrs=[_atr(h4[:i]) for i in range(25,len(h4)+1)] if len(h4)>=40 else []
    atrs=[x for x in atrs if x is not None];current=_atr(h4) if h4 else None
    pct=sum(x<=current for x in atrs)/len(atrs) if atrs and current is not None else None
    regime=("extreme_realized_volatility",.25) if pct is not None and pct>=.95 else (("elevated_realized_volatility",.5) if pct is not None and pct>=.8 else (("compressed_realized_volatility",.75) if pct is not None and pct<=.2 else ("normal_realized_volatility",1.0)))
    coverage={tf:{"closed_bars":len(b.get(tf,[])),"required":n,"ready":len(b.get(tf,[]))>=n} for tf,n in {"M5":30,"M15":30,"H1":30,"H4":215,"D1":205}.items()}
    return out,{"coverage":coverage,"regime":{"label":regime[0],"risk_multiplier":regime[1],"atr_percentile":round(pct,3) if pct is not None else None,"source":"XAUUSD H4 ATR percentile; realized-volatility proxy, NOT GVZ"},"notes":notes}


def scan_strategy_brain(
    candles:dict[str,list[Any]],
    previous_state:dict[str,Any]|None=None,
    *,
    now:datetime|None=None,
    spread_price:float=0.0,
    max_scalp_spread_price:float=.20,
    server_utc_offset_hours:float=0.0,
    point_size:float=0.01,
)->dict[str,Any]:
    """Evaluate the catalogue; emit one state transition per source candle."""
    now=_utc(now)
    previous_state=previous_state if isinstance(previous_state,dict) else {}
    server_offset=float(server_utc_offset_hours)
    if not math.isfinite(server_offset) or not -14.0<=server_offset<=14.0:
        raise ValueError("MT5 server UTC offset must be finite and between -14 and +14 hours")
    point_value = float(point_size)
    if not math.isfinite(point_value) or point_value <= 0:
        raise ValueError("XAUUSD point size must be a finite positive number")
    bars={tf:_bars(candles.get(tf),tf,now) for tf in SECONDS if tf in candles}
    spread_value=max(0.0,float(spread_price))
    scalp_spread_ceiling=max(0.0,float(max_scalp_spread_price))
    old=previous_state.get("strategy_states",{}) if isinstance(previous_state.get("strategy_states"),dict) else {}
    raw,detail=_detect(
        bars,now,spread_value,scalp_spread_ceiling,
        server_utc_offset_hours=server_offset,
        point_size=point_value,
        previous_strategy_states=old,
    )
    detected={x["strategy_id"]:x for x in raw};states={};transitions=[];visible=[]
    for definition in CATALOG:
        sid=definition["id"];prior=old.get(sid,{}) if isinstance(old.get(sid),dict) else {};candidate=detected.get(sid)
        if candidate:
            if sid=="S20" and candidate.get("state")=="TRIGGERED":
                daily_bars=bars.get("D1",[])
                daily_session=(
                    (daily_bars[-1]["time"]+timedelta(hours=server_offset)).date().isoformat()
                    if daily_bars else (
                        datetime.fromisoformat(
                            str(candidate["source_bar_at"]).replace("Z","+00:00")
                        )+timedelta(hours=server_offset)
                    ).date().isoformat()
                )
                key="|".join((
                    sid,candidate["timeframe"],str(candidate.get("trigger_level")),
                    daily_session,"FIRST_TOUCH",
                ))
            elif candidate.get("event_identity"):
                key="|".join((
                    sid,candidate["direction"],candidate["timeframe"],
                    str(candidate["event_identity"]),str(candidate.get("state","TRIGGERED")),
                ))
            elif candidate.get("state") == "ARMED":
                key="|".join((sid,candidate["direction"],candidate["timeframe"],str(candidate.get("trigger_level")),"ARMED"))
            else:
                key="|".join((sid,candidate["direction"],candidate["timeframe"],candidate["source_bar_at"],"TRIGGERED"))
            current={**candidate,"event_key":key,"last_transition_at":now.isoformat()}
            if prior.get("event_key")!=key:
                transitions.append({**candidate,"transition":f"{prior.get('state','IDLE')}->{candidate.get('state','TRIGGERED')}","event_key":key})
            states[sid]=current;visible.append(current);continue
        pstate=str(prior.get("state","IDLE"));stamp=None
        try:stamp=datetime.fromisoformat(str(prior.get("source_bar_at","")).replace("Z","+00:00"))
        except (TypeError,ValueError):pass
        tf=str(prior.get("timeframe") or definition.get("tf") or "M15")
        max_age=(7 * 86400 if sid == "S27" and pstate == "ARMED"
                 else SIGNAL_MAX_AGE_SECONDS.get(tf,2*SECONDS.get(tf,900)))
        expired=bool(stamp and (now-stamp).total_seconds()>max_age)
        if pstate in {"ARMED","TRIGGERED"} and expired:
            current={**prior,"state":"INVALIDATED","last_transition_at":now.isoformat(),"rationale":"Signal source bar expired without a new confirming trigger."}
            if pstate=="ARMED":transitions.append({**current,"transition":"ARMED->INVALIDATED"})
            states[sid]=current
        elif pstate=="TRIGGERED" and stamp and (now-stamp).total_seconds()<=max_age:
            states[sid]=prior;visible.append(prior)
        else:
            states[sid]={"strategy_id":sid,"strategy":definition["name"],"state":"IDLE","timeframe":definition["tf"]}
    visible_by_id={item["strategy_id"]:item for item in visible}
    evaluations={}
    for definition in CATALOG:
        sid=definition["id"]
        rule_status=definition["status"]
        requirements=STRATEGY_MINIMUM_BARS.get(sid,{})
        missing={
            tf: {
                "required": minimum,
                "available": len(bars.get(tf,[])),
            }
            for tf,minimum in requirements.items()
            if len(bars.get(tf,[])) < minimum
        }
        candidate=visible_by_id.get(sid)
        if rule_status == "shadow_only" and missing:
            state="DATA_UNAVAILABLE"
            reason="S27 shadow scanner needs " + ", ".join(
                f'{tf} needs {item["required"]}, has {item["available"]}'
                for tf,item in missing.items()
            )
        elif rule_status == "shadow_only":
            state=str(candidate.get("state")) if candidate else "SHADOW_ONLY"
            reason=(
                str(candidate.get("rationale"))
                if candidate else
                "S27 is implemented for shadow evaluation only; autonomous execution is disabled."
            )
        elif rule_status != "active":
            state=rule_status.upper()
            reason={
                "research_only":"Rule is not implemented for deterministic entry detection.",
                "data_dependent":"Required external reference data is not configured and validated.",
                "context_only":"Contextual regime input only; not an independent entry trigger.",
            }.get(rule_status,"Rule is not enabled for autonomous entry detection.")
        elif missing:
            state="DATA_UNAVAILABLE"
            reason="Insufficient fresh completed candles: " + ", ".join(
                f"{tf} needs {item['required']}, has {item['available']}"
                for tf,item in missing.items()
            )
        elif candidate:
            state=str(candidate.get("state","IDLE"))
            reason=str(candidate.get("rationale") or "Candidate state reported by the strategy rule.")
        elif sid in SPREAD_GATED_STRATEGY_IDS and spread_value > scalp_spread_ceiling:
            state="BLOCKED_SPREAD"
            reason=(
                f"Current XAUUSD spread {spread_value:.3f} exceeds this strategy's "
                f"configured radar ceiling {scalp_spread_ceiling:.3f}; the entry pattern "
                "was not evaluated for a new executable trigger on this scan."
            )
        else:
            state="NO_SETUP"
            reason=STRATEGY_NO_SETUP_REASONS.get(
                sid,
                "Required candle history is available, but no complete trigger or armed condition matched the latest completed bars.",
            )
        source_bars={
            tf: bars[tf][-1]["time"].isoformat()
            for tf in requirements
            if bars.get(tf)
        }
        evaluation_sources=";".join(
            f"{tf}:{source_bars.get(tf, 'unavailable')}"
            for tf in sorted(requirements)
        )
        # Candidate event keys are stable across subsequent polls/candles while
        # the same ARMED/TRIGGERED event remains current. For no-setup and data
        # states, key the evaluation to the latest required source bars.
        evaluation_identity=(
            str(candidate.get("event_key") or candidate.get("source_bar_at") or evaluation_sources)
            if candidate else evaluation_sources
        )
        evaluation_key="|".join((sid,state,evaluation_identity))
        evaluations[sid]={
            "strategy_id":sid,
            "strategy":definition["name"],
            "catalogue_status":rule_status,
            "state":state,
            "timeframe":definition["tf"],
            "data_ready":rule_status in {"active", "shadow_only"} and not missing,
            "execution_eligible":rule_status=="active" and not missing,
            "missing_data":missing,
            "source_bars":source_bars,
            "evaluation_key":evaluation_key,
            "direction":candidate.get("direction") if candidate else None,
            "source_bar_at":candidate.get("source_bar_at") if candidate else None,
            "event_key":candidate.get("event_key") if candidate else None,
            "reason_code":candidate.get("reason_code") if candidate else None,
            "reason":reason,
        }
    return {"version":"1.1.0","symbol":"XAUUSD","updated_at":now.isoformat(),"mode":"shadow_strategy_radar",
            "orders_submitted":False,"catalogue_size":len(CATALOG),
            "active_rule_count":sum(x["status"]=="active" for x in CATALOG),
            "strategy_states":states,"strategy_evaluations":evaluations,
            "candidates":visible,"transitions":transitions,
            "realized_volatility_regime":detail["regime"],"data_coverage":detail["coverage"],"notes":detail["notes"]}
