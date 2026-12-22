#!/usr/bin/env python3
"""Read-only live connection check for the configured BULLIONYX MT5 demo broker."""
from __future__ import annotations
import asyncio, json, sys
from datetime import datetime, timezone
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0,str(ROOT))
from gie.config import get_settings
from gie.trading.broker import create_broker

async def run_check():
    settings=get_settings()
    if settings.broker_type!="mt5_demo":
        raise RuntimeError("Set BROKER_TYPE=mt5_demo first. The project default is the safe mock broker.")
    broker=create_broker("mt5_demo",symbol=settings.mt5_symbol)
    try:
        await broker.connect()
        account=await broker.get_account()
        symbol=await broker.resolve_symbol(settings.mt5_symbol)
        quote=await broker.get_price(settings.mt5_symbol)
        spec=await broker.get_instrument_spec(settings.mt5_symbol)
        candles=await broker.get_candles(settings.mt5_symbol,timeframe="M1",count=10)
        positions=await broker.get_positions()
        orders=await broker.get_orders()
        if quote.bid<=0 or quote.ask<=0 or quote.ask<quote.bid:
            raise RuntimeError("Invalid MT5 quote returned for "+symbol)
        quote_age=(datetime.now(timezone.utc)-quote.timestamp).total_seconds()
        if quote_age < -5:
            raise RuntimeError(
                f"MT5 quote timestamp is {abs(quote_age):.0f}s in the future. "
                "Verify MT5_SERVER_UTC_OFFSET_HOURS and the host system clock."
            )
        if quote_age > settings.max_tick_age_seconds:
            raise RuntimeError("MT5 quote is stale; check terminal connection and Market Watch.")
        if not candles: raise RuntimeError("No M1 candles returned for "+symbol)
        return {
          "status":"connected","broker":"mt5_demo","backend":getattr(broker,"_backend",None),
          "demo_mode_verified":True,
          "server_utc_offset_hours":broker.server_utc_offset_hours,
          "account":{"login_suffix":str(account.login)[-4:],"server":account.server,
                     "currency":account.currency,"balance":account.balance,"equity":account.equity,
                     "trade_allowed":account.trade_allowed},
          "market":{"symbol":symbol,"bid":quote.bid,"ask":quote.ask,
                    "spread_price":quote.spread_price,"spread_points":quote.spread_points,
                    "point":spec.point,"digits":spec.digits,"tick_size":spec.tick_size,
                    "contract_size":spec.contract_size,"min_lot":spec.min_lot,
                    "max_lot":spec.max_lot,"lot_step":spec.lot_step,
                    "quote_time":quote.timestamp.isoformat(),"m1_candles":len(candles)},
          "open_positions":len(positions),"pending_orders":len(orders),
          "execution":"NOT TESTED — this diagnostic is read-only"
        }
    finally: await broker.disconnect()

def main():
    try: result=asyncio.run(run_check())
    except Exception as exc:
        print(json.dumps({"status":"failed","error_type":type(exc).__name__,"error":str(exc),
          "hint":"Check MT5 terminal login, bridge status, .env broker settings and XAUUSD symbol."},indent=2))
        return 1
    print(json.dumps(result,indent=2)); return 0
if __name__=="__main__": raise SystemExit(main())
