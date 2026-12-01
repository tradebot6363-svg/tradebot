from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.brokers.models import BrokerPosition
from src.execution.reconciler import StartupReconciler
from src.storage.repository import OrderRepository


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Result:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def scalars(self):
        return _Scalars(self._rows)


class _Session:
    async def execute(self, _query):
        return _Result()


class _Broker:
    def __init__(self, positions=(), orders=()):
        self.positions = list(positions)
        self.orders = list(orders)

    async def get_positions(self):
        return self.positions

    async def get_order_book(self):
        return self.orders


@pytest.mark.asyncio
async def test_flat_account_reconciliation_returns_empty_canonical_positions(monkeypatch):
    async def count_entries(_session, _date):
        return 0

    monkeypatch.setattr(OrderRepository, "count_entry_orders", count_entries)
    result = await StartupReconciler(_Broker()).reconcile(_Session(), "2026-11-28")

    assert result["status"] == "RECONCILED_FLAT"
    assert result["broker_positions"] == []
    assert result["raw_broker_positions"] == []


@pytest.mark.asyncio
async def test_broker_position_is_returned_in_canonical_position_list(monkeypatch):
    async def count_entries(_session, _date):
        return 0

    monkeypatch.setattr(OrderRepository, "count_entry_orders", count_entries)
    broker_position = BrokerPosition(
        tradingsymbol="NIFTY26NOV25000CE", exchange="NFO", instrument_token=123,
        quantity=50, average_price=Decimal("100"), last_price=Decimal("105"), pnl=Decimal("250"),
    )
    result = await StartupReconciler(_Broker([broker_position])).reconcile(
        _Session(), "2026-11-28"
    )

    assert result["status"] == "RECONCILIATION_MISMATCH"  # broker position has no local DB owner
    assert len(result["broker_positions"]) == 1
    assert result["broker_positions"][0].tradingsymbol == broker_position.tradingsymbol
    assert result["broker_positions"][0].quantity == 50
    assert result["untracked_broker_positions"] == result["broker_positions"]


@pytest.mark.asyncio
async def test_duplicate_broker_rows_are_aggregated_not_overwritten(monkeypatch):
    async def count_entries(_session, _date):
        return 0

    monkeypatch.setattr(OrderRepository, "count_entry_orders", count_entries)
    rows = [
        BrokerPosition("NIFTY26NOV25000CE", "NFO", 123, 50, Decimal("100"), Decimal("105"), Decimal("250")),
        BrokerPosition("NIFTY26NOV25000CE", "NFO", 123, -10, Decimal("110"), Decimal("105"), Decimal("-50")),
    ]
    result = await StartupReconciler(_Broker(rows)).reconcile(_Session(), "2026-11-28")

    assert len(result["broker_positions"]) == 1
    assert result["broker_positions"][0].quantity == 40
    assert len(result["raw_broker_positions"]) == 2
