import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from gie.trading.broker import MockBroker
from gie.trading.journal import TradeJournal
from gie.trading.mt5_sync import (
    MT5TradeSynchronizer,
    compute_mt5_metrics_from_deals,
)
from gie.trading.types import (
    BrokerDeal,
    TradeDirection,
    TradeRecord,
    TradeStatus,
)


def _deal(
    ticket,
    position_id,
    entry,
    deal_type,
    *,
    price,
    profit=0.0,
    swap=0.0,
    commission=0.0,
    fee=0.0,
    at=None,
    order=None,
):
    return BrokerDeal(
        ticket=ticket,
        order=order if order is not None else ticket,
        position_id=position_id,
        symbol="XAUUSD",
        type=deal_type,
        entry=entry,
        volume=0.01,
        price=price,
        profit=profit,
        swap=swap,
        commission=commission,
        fee=fee,
        time=at or datetime.now(timezone.utc),
        reason="TP" if entry in {"out", "inout", "out_by"} else "",
    )


def test_mt5_metrics_use_completed_broker_positions_and_all_deal_costs():
    now = datetime.now(timezone.utc)
    deals = [
        _deal(1, 101, "in", "buy", price=3000, commission=-0.30, at=now - timedelta(minutes=5)),
        _deal(2, 101, "out", "sell", price=3010, profit=10, swap=-0.10, commission=-0.30, at=now),
        _deal(3, 202, "in", "buy", price=3000, at=now - timedelta(minutes=4)),
        _deal(4, 202, "out", "sell", price=2990, profit=-10, at=now - timedelta(minutes=1)),
    ]

    metrics = compute_mt5_metrics_from_deals(
        deals,
        open_position_ids=["202"],
        initial_equity=10000,
        account_snapshot={"balance": 10009.30, "equity": 10009.30},
    )

    assert metrics.total_trades == 1
    assert metrics.winning_trades == 1
    assert metrics.losing_trades == 0
    assert metrics.total_pnl_usd == 9.30
    assert metrics.gross_profit_usd == 9.30
    assert metrics.metadata["source"] == "MT5 history_deals_get"
    assert metrics.metadata["open_broker_positions"] == 1
    assert metrics.metadata["equity_curve"][-1]["equity"] == 10009.30


def test_mt5_deal_persistence_is_idempotent(tmp_path):
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "mt5-deals.db",
    )
    now = datetime.now(timezone.utc)
    deals = [
        _deal(501, 700, "in", "buy", price=3000, at=now - timedelta(minutes=2)),
        _deal(502, 700, "out", "sell", price=3010, profit=10, at=now),
    ]

    assert journal.upsert_mt5_deals(deals) == 2
    assert journal.upsert_mt5_deals(deals) == 2
    persisted = journal.get_mt5_deals(symbol="XAUUSD")

    assert len(persisted) == 2
    assert {str(item.ticket) for item in persisted} == {"501", "502"}


def test_mt5_sync_imports_closed_trade_once_from_mock_history(tmp_path):
    async def scenario():
        broker = MockBroker()
        await broker.connect()
        journal = TradeJournal(
            backend="sqlite",
            sqlite_path=tmp_path / "mt5-sync.db",
        )
        settings = SimpleNamespace(
            broker_type="mock",
            mt5_server="",
            mt5_history_lookback_days=365,
        )
        order = await broker.place_order(
            symbol="XAUUSD",
            direction=TradeDirection.BUY,
            volume=0.01,
            comment="sync-test",
        )
        broker.set_price(2660.0)
        await broker.close_position(order.ticket, comment="TP")

        synchronizer = MT5TradeSynchronizer(broker, journal, settings=settings)
        first = await synchronizer.sync_once()
        second = await synchronizer.sync_once()

        records = await journal.get_all(limit=100)
        deals = journal.get_mt5_deals(symbol="XAUUSD")
        assert first["closed_positions_imported"] == 1
        assert second["closed_positions_imported"] == 0
        assert len(records) == 1
        assert records[0].status == TradeStatus.CLOSED
        assert records[0].close_price is not None
        assert records[0].pnl_usd is not None
        assert len(deals) == 2

        await broker.disconnect()

    asyncio.run(scenario())


def test_missing_mt5_history_marks_ghost_for_review_then_backfills(tmp_path):
    async def scenario():
        broker = MockBroker()
        await broker.connect()
        journal = TradeJournal(
            backend="sqlite",
            sqlite_path=tmp_path / "ghost-sync.db",
        )
        settings = SimpleNamespace(
            broker_type="mock",
            mt5_server="",
            mt5_history_lookback_days=365,
        )
        record = TradeRecord(
            trade_id="legacy-ghost",
            symbol="XAUUSD",
            direction=TradeDirection.BUY,
            entry_price=3000.0,
            position_size_lots=0.01,
            status=TradeStatus.OPEN,
            broker_position_ticket="700",
            open_order_id="700",
            created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        await journal.write(record)
        synchronizer = MT5TradeSynchronizer(broker, journal, settings=settings)

        await synchronizer.sync_once()
        ghost = await journal.get_by_id("legacy-ghost")
        assert ghost is not None
        assert ghost.status == TradeStatus.CLOSED
        assert ghost.pnl_usd is None
        assert ghost.metadata["mt5_reconciliation_status"] == "needs_review"

        close_time = datetime.now(timezone.utc)
        broker._deals.append(
            _deal(
                901,
                700,
                "out",
                "sell",
                price=2995.0,
                profit=-5.0,
                at=close_time,
                order=902,
            )
        )
        await synchronizer.sync_once()
        reconciled = await journal.get_by_id("legacy-ghost")
        assert reconciled is not None
        assert reconciled.status == TradeStatus.CLOSED
        assert reconciled.close_price == 2995.0
        assert reconciled.pnl_usd == -5.0
        assert reconciled.metadata["mt5_reconciliation_status"] == "complete"

        await broker.disconnect()

    asyncio.run(scenario())

def test_missing_position_uses_position_specific_mt5_history_fallback(tmp_path):
    async def scenario():
        class EmptyBulkHistoryBroker(MockBroker):
            async def get_history_deals(
                self,
                start_time,
                end_time=None,
                symbol=None,
                position_id=None,
            ):
                if position_id is None:
                    return []
                return await super().get_history_deals(
                    start_time=start_time,
                    end_time=end_time,
                    symbol=symbol,
                    position_id=position_id,
                )

        broker = EmptyBulkHistoryBroker()
        await broker.connect()
        journal = TradeJournal(
            backend="sqlite",
            sqlite_path=tmp_path / "position-filter.db",
        )
        settings = SimpleNamespace(
            broker_type="mock",
            mt5_server="",
            mt5_history_lookback_days=365,
        )
        record = TradeRecord(
            trade_id="position-filter-ghost",
            symbol="XAUUSD",
            direction=TradeDirection.BUY,
            entry_price=3000.0,
            position_size_lots=0.01,
            status=TradeStatus.OPEN,
            broker_position_ticket="701",
            open_order_id="701",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=20),
        )
        await journal.write(record)
        sync = MT5TradeSynchronizer(broker, journal, settings=settings)
        first = await sync.sync_once()
        ghost = await journal.get_by_id("position-filter-ghost")
        assert first["positions_missing_history"] == ["701"]
        assert ghost is not None
        assert ghost.status == TradeStatus.CLOSED
        assert ghost.pnl_usd is None
        assert ghost.metadata["mt5_reconciliation_status"] == "needs_review"

        # The next bulk history poll still returns nothing; the previously
        # marked row must be retried with history_deals_get(position=701).
        broker._deals.append(
            _deal(
                951,
                701,
                "out",
                "sell",
                price=3012.5,
                profit=12.5,
                at=datetime.now(timezone.utc),
                order=952,
            )
        )
        result = await sync.sync_once()
        reconciled = await journal.get_by_id("position-filter-ghost")

        assert result["positions_missing_history"] == []
        assert reconciled is not None
        assert reconciled.status == TradeStatus.CLOSED
        assert reconciled.close_price == 3012.5
        assert reconciled.pnl_usd == 12.5
        assert "951" in reconciled.metadata["mt5_close_deal_ids"]

        await broker.disconnect()

    asyncio.run(scenario())


def test_mt5_deal_fee_is_persisted_and_included_in_net_pnl(tmp_path):
    journal = TradeJournal(
        backend="sqlite",
        sqlite_path=tmp_path / "mt5-fee.db",
    )
    now = datetime.now(timezone.utc)
    deals = [
        _deal(601, 800, "in", "buy", price=3000, commission=-0.30, fee=-0.12, at=now - timedelta(minutes=1)),
        _deal(602, 800, "out", "sell", price=3010, profit=10, swap=-0.10, commission=-0.30, fee=-0.08, at=now),
    ]

    journal.upsert_mt5_deals(deals)
    persisted = journal.get_mt5_deals(symbol="XAUUSD")
    metrics = compute_mt5_metrics_from_deals(
        persisted,
        initial_equity=10000,
    )

    assert sum(item.fee for item in persisted) == -0.20
    assert metrics.total_pnl_usd == 9.10
    assert metrics.metadata["closing_deal_pnl_usd"] == 9.52
