import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import pytest
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from src.storage.models import Base, Position
from src.storage.safety import (acquire_engine_lease, heartbeat_engine_lease,
    release_engine_lease, store_broker_event, apply_partial_exit,
    create_auth_session, auth_session_valid, revoke_auth_session,
    login_rate_allowed, record_login_failure_db, consume_login_attempt)

@pytest.fixture
async def db_factory():
    path = Path(tempfile.gettempdir()) / f"tradebot-safety-{__import__('uuid').uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()
    path.unlink(missing_ok=True)

@pytest.mark.asyncio
async def test_engine_lease_excludes_second_owner_and_allows_release(db_factory):
    assert await acquire_engine_lease(db_factory, "ANGEL:acct:PAPER", "owner-a")
    assert not await acquire_engine_lease(db_factory, "ANGEL:acct:PAPER", "owner-b")
    assert await heartbeat_engine_lease(db_factory, "ANGEL:acct:PAPER", "owner-a")
    await release_engine_lease(db_factory, "ANGEL:acct:PAPER", "owner-a")
    assert await acquire_engine_lease(db_factory, "ANGEL:acct:PAPER", "owner-b")

@pytest.mark.asyncio
async def test_broker_event_is_idempotent(db_factory):
    kwargs = dict(broker_name="ANGELONE", account_key="acct", event_id="trade-1",
        event_type="TRADE", occurred_at=datetime.now(timezone.utc), payload={"qty": 2},
        broker_order_id="ord-1", broker_trade_id="trade-1")
    assert await store_broker_event(db_factory, **kwargs)
    assert not await store_broker_event(db_factory, **kwargs)

@pytest.mark.asyncio
async def test_partial_exit_is_allocated_once_and_preserves_residual(db_factory):
    async with db_factory() as db:
        row = Position(trading_date="2026-11-28", symbol="NIFTYTEST", quantity=50,
            entry_price=Decimal("100"), entry_time=datetime.now(timezone.utc),
            current_stop_loss=Decimal("90"), target_price=Decimal("120"),
            highest_ltp_seen=Decimal("100"), status="OPEN", trading_mode="PAPER")
        db.add(row); await db.commit(); await db.refresh(row); pid = row.id
    kwargs = dict(position_id=pid, broker_name="PAPER", account_key="acct",
        broker_trade_id="exit-fill-1", quantity=20, fill_price=Decimal("110"),
        charges=Decimal("2"), occurred_at=datetime.now(timezone.utc))
    first = await apply_partial_exit(db_factory, **kwargs)
    second = await apply_partial_exit(db_factory, **kwargs)
    assert first["applied"] and first["remaining_quantity"] == 30
    assert second["duplicate"] and not second["applied"]
    async with db_factory() as db:
        saved = await db.get(Position, pid)
        assert saved.quantity == 30
        assert saved.gross_pnl == Decimal("200.00")
        assert saved.net_pnl == Decimal("198.00")

@pytest.mark.asyncio
async def test_durable_session_revocation_and_rate_limit(db_factory):
    sid = "session-abc"
    await create_auth_session(db_factory, sid, "admin", datetime.now(timezone.utc) + timedelta(hours=1))
    assert await auth_session_valid(db_factory, sid)
    await revoke_auth_session(db_factory, sid)
    assert not await auth_session_valid(db_factory, sid)
    for _ in range(5):
        await record_login_failure_db(db_factory, "192.0.2.10")
    assert not await login_rate_allowed(db_factory, "192.0.2.10")


@pytest.mark.asyncio
async def test_atomic_login_attempt_bucket_enforces_limit(db_factory):
    # Five attempts are reserved; the sixth and subsequent attempts are denied.
    results = []
    for _ in range(7):
        results.append(await consume_login_attempt(db_factory, "192.0.2.20:admin", max_attempts=5))
    assert results == [True, True, True, True, True, False, False]
