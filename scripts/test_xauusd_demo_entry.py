#!/usr/bin/env python3
"""Explicit, one-shot 0.01-lot XAUUSD MT5 demo execution smoke test.

This test bypasses strategy analysis to isolate broker order submission. It
requires an explicit confirmation flag and attaches both SL and TP. It is not
part of the autonomous runner and does not run automatically.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gie.config import get_settings
from gie.trading.broker import MT5Broker, create_broker
from gie.trading.journal import TradeJournal
from gie.trading.order_test import execute_xauusd_demo_entry_test


async def run(direction: str, stop_distance: float, target_distance: float) -> int:
    settings = get_settings()
    broker = create_broker(symbol="XAUUSD")
    if not isinstance(broker, MT5Broker) or not broker.demo_only:
        raise RuntimeError("A demo-only MT5 broker is required; no order was submitted.")

    result = await execute_xauusd_demo_entry_test(
        broker=broker,
        journal=TradeJournal(),
        settings=settings,
        direction=direction.lower(),
        user_confirmed=True,
        volume_lots=0.01,
        stop_loss_distance_usd=stop_distance,
        take_profit_distance_usd=target_distance,
    )
    print(json.dumps(result, indent=2, default=str))
    if result.get("status") != "filled" or not result.get("position_verified"):
        print(
            "The broker did not provide a verified filled position. "
            "Do not retry automatically; inspect MT5 orders, positions and history.",
            file=sys.stderr,
        )
        return 2
    print(
        "DEMO ENTRY VERIFIED. This one-shot test position remains open with its "
        "broker-side SL/TP. Close it manually in MT5 before starting the isolated trial."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Submit one explicitly confirmed 0.01-lot XAUUSD demo market order."
    )
    parser.add_argument("--direction", choices=["BUY", "SELL"], required=True)
    parser.add_argument("--stop-distance-usd", type=float, default=5.0)
    parser.add_argument("--target-distance-usd", type=float, default=7.5)
    parser.add_argument(
        "--confirm-demo-order",
        action="store_true",
        help="Required: confirms one demo market order will be submitted.",
    )
    args = parser.parse_args()
    if not args.confirm_demo_order:
        parser.error("No order is sent without --confirm-demo-order.")
    return asyncio.run(
        run(args.direction, args.stop_distance_usd, args.target_distance_usd)
    )


if __name__ == "__main__":
    raise SystemExit(main())
