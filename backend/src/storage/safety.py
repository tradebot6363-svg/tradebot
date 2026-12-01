"""Durable safety primitives for single-engine ownership, broker replay and exit accounting.

These helpers intentionally do not guess broker state. Callers must reconcile broker snapshots
before treating replayed local state as tradable.
"""
from __future__ import annotations
import hashlib, json, uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from sqlalchemy import select, update, func
from sqlalchemy.exc import IntegrityError
from src.storage.models import (EngineLease, BrokerEvent, Position, PositionExitAllocation,
                                AuthSessionRecord, LoginAttemptRecord)

UTC = timezone.utc

def utcnow() -> datetime:
    return datetime.now(UTC)

def _db_datetime(value: datetime, reference: datetime) -> datetime:
    if value is None:
        return reference.replace(tzinfo=None)
    if value.tzinfo is None:
        return value
    ref = reference.replace(tzinfo=None) if reference.tzinfo is not None else reference
    return value.astimezone(UTC).replace(tzinfo=None)

def client_bucket(value: str) -> str:
    # Do not persist raw IP addresses in the login limiter.
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()

async def acquire_engine_lease(session_factory, lease_key: str, owner_id: str,
                               ttl_seconds: int = 30) -> bool:
    """Atomically claim an absent/expired lease; a live foreign owner always wins."""
    from sqlalchemy import or_
    now = utcnow()
    async with session_factory() as db:
        try:
            async with db.begin():
                existing = await db.execute(select(EngineLease).where(
                    EngineLease.lease_key == lease_key).with_for_update())
                row = existing.scalar_one_or_none()
                if row is not None:
                    expires = _db_datetime(row.expires_at, now)
                    comparable_now = now.replace(tzinfo=None)
                    if expires > comparable_now and row.owner_id != owner_id:
                        return False
                    owner_changed = row.owner_id != owner_id
                    expired = expires <= comparable_now
                    row.owner_id = owner_id
                    row.fencing_token = int(row.fencing_token) + (1 if owner_changed or expired else 0)
                    row.acquired_at = now
                    row.heartbeat_at = now
                    row.expires_at = now + timedelta(seconds=ttl_seconds)
                    await db.flush()
                    return True
                db.add(EngineLease(lease_key=lease_key, owner_id=owner_id,
                    fencing_token=1, acquired_at=now, heartbeat_at=now,
                    expires_at=now + timedelta(seconds=ttl_seconds)))
            return True
        except IntegrityError:
            return False

async def heartbeat_engine_lease(session_factory, lease_key: str, owner_id: str,
                                 ttl_seconds: int = 30, fencing_token: int | None = None) -> bool:
    now = utcnow()
    async with session_factory() as db, db.begin():
        row = (await db.execute(select(EngineLease).where(
            EngineLease.lease_key == lease_key).with_for_update())).scalar_one_or_none()
        expires = _db_datetime(row.expires_at, now) if row else now.replace(tzinfo=None)
        if row is None or row.owner_id != owner_id or expires <= now.replace(tzinfo=None):
            return False
        if fencing_token is not None and int(row.fencing_token) != int(fencing_token):
            return False
        row.heartbeat_at = now
        row.expires_at = now + timedelta(seconds=ttl_seconds)
        return True

async def validate_engine_lease(session_factory, lease_key: str, owner_id: str,
                                fencing_token: int) -> bool:
    now = utcnow()
    async with session_factory() as db:
        row = await db.get(EngineLease, lease_key)
        expires = _db_datetime(row.expires_at, now) if row else now.replace(tzinfo=None)
        return bool(row and row.owner_id == owner_id and int(row.fencing_token) == int(fencing_token)
                    and expires > now.replace(tzinfo=None))

async def release_engine_lease(session_factory, lease_key: str, owner_id: str) -> None:
    async with session_factory() as db, db.begin():
        row = await db.get(EngineLease, lease_key)
        if row and row.owner_id == owner_id:
            await db.delete(row)

async def get_engine_fencing_token(session_factory, lease_key: str, owner_id: str) -> int | None:
    async with session_factory() as db:
        row = await db.get(EngineLease, lease_key)
        if row and row.owner_id == owner_id:
            return int(row.fencing_token)
        return None

async def store_broker_event(session_factory, *, broker_name: str, account_key: str,
        event_id: str, event_type: str, occurred_at: datetime, payload: dict,
        broker_order_id: str | None = None, broker_trade_id: str | None = None) -> bool:
    """Insert event exactly once. Returns False for a duplicate event identity."""
    from sqlalchemy import select
    async with session_factory() as db:
        existing = await db.execute(select(BrokerEvent.id).where(
            BrokerEvent.broker_name == broker_name, BrokerEvent.account_key == account_key,
            BrokerEvent.event_id == event_id))
        if existing.scalar_one_or_none() is not None:
            return False
        db.add(BrokerEvent(broker_name=broker_name, account_key=account_key,
            event_id=event_id, event_type=event_type, broker_order_id=broker_order_id,
            broker_trade_id=broker_trade_id, occurred_at=occurred_at,
            payload_json=json.dumps(payload, sort_keys=True, separators=(",", ":"))))
        try:
            await db.commit()
            return True
        except IntegrityError:
            await db.rollback()
            return False

async def replay_broker_trade_history(session_factory, broker, *, broker_name: str,
                                      account_key: str) -> dict:
    """Ingest and replay individual broker trades; broker/API failures leave replay incomplete."""
    trades = await broker.get_trade_history()
    ingested = 0
    for trade in trades:
        payload = dict(trade.raw_response)
        payload["_identity_is_fallback"] = trade.identity_is_fallback
        payload["_secrets_removed"] = True
        payload["filled_quantity"] = trade.filled_quantity
        payload["fill_price"] = str(trade.fill_price)
        payload["product_type"] = trade.product_type
        created = await store_broker_event(
            session_factory, broker_name=broker_name, account_key=account_key,
            event_id=trade.broker_trade_id, event_type="TRADE_FILL",
            occurred_at=trade.fill_timestamp, payload=payload,
            broker_order_id=trade.broker_order_id, broker_trade_id=trade.broker_trade_id,
        )
        ingested += int(created)

    from src.storage.models import Fill, Order, Position
    applied = 0
    async with session_factory() as db:
        async with db.begin():
            pending = list((await db.execute(
                select(BrokerEvent).where(
                    BrokerEvent.broker_name == broker_name,
                    BrokerEvent.account_key == account_key,
                    BrokerEvent.processed_at.is_(None),
                ).order_by(BrokerEvent.occurred_at, BrokerEvent.id)
            )).scalars().all())
            for event in pending:
                duplicate = await db.execute(select(Fill.id).where(Fill.broker_fill_id == event.broker_trade_id))
                if event.broker_trade_id and duplicate.scalar_one_or_none() is not None:
                    event.processed_at = utcnow()
                    continue
                order = (await db.execute(select(Order).where(
                    Order.broker_order_id == event.broker_order_id).with_for_update()
                )).scalar_one_or_none()
                if order is not None:
                    payload = json.loads(event.payload_json)
                    qty = int(payload.get("filled_quantity") or payload.get("filledshares") or 0)
                    price_raw = payload.get("fill_price") or payload.get("fillprice") or payload.get("average_price") or payload.get("averageprice") or "0"
                    price = Decimal(str(price_raw))
                    if qty <= 0 or price <= 0:
                        event.processing_error = "Fill quantity or price is unavailable"
                        continue
                    trade_fill = Fill(
                        order_id=order.id, broker_fill_id=event.broker_trade_id,
                        broker_name=broker_name, account_key=account_key,
                        fill_time=event.occurred_at, filled_quantity=qty, fill_price=price,
                        side=order.side, product_type=payload.get("product_type") or payload.get("product") or "UNKNOWN",
                        charge_source="PROVISIONAL",
                    )
                    db.add(trade_fill)
                    old_qty = int(order.filled_quantity or 0)
                    new_qty = min(order.quantity, old_qty + qty)
                    order.average_fill_price = price if old_qty == 0 else (
                        (Decimal(order.average_fill_price or price) * old_qty + price * qty)
                        / new_qty
                    )
                    order.filled_quantity = new_qty
                    if order.order_purpose == "EXIT":
                        pos = (await db.execute(select(Position).where(
                            Position.exit_order_id == order.id).with_for_update())).scalar_one_or_none()
                        if pos is not None:
                            existing_alloc = await db.execute(select(PositionExitAllocation.id).where(
                                PositionExitAllocation.broker_name == broker_name,
                                PositionExitAllocation.account_key == account_key,
                                PositionExitAllocation.broker_trade_id == event.broker_trade_id))
                            if existing_alloc.scalar_one_or_none() is None:
                                if qty > int(pos.quantity):
                                    event.processing_error = "Exit fill exceeds confirmed residual quantity"
                                    continue
                                gross = (price - Decimal(pos.entry_price)) * qty
                                db.add(PositionExitAllocation(
                                    position_id=pos.id, broker_name=broker_name, account_key=account_key,
                                    broker_trade_id=event.broker_trade_id, quantity=qty, fill_price=price,
                                    charges=Decimal("0"), realized_gross=gross, realized_net=gross,
                                    occurred_at=event.occurred_at,
                                ))
                                pos.quantity -= qty
                                pos.gross_pnl = Decimal(pos.gross_pnl or 0) + gross
                                pos.net_pnl = Decimal(pos.net_pnl or 0) + gross
                                if pos.quantity == 0:
                                    pos.status = "CLOSED"
                                    pos.exit_price = price
                                    pos.exit_time = event.occurred_at
                                    pos.exit_reason = "BROKER_FILLED_EXIT"
                if event.event_type == "TRADE_FILL":
                    event.processed_at = utcnow()
                    applied += 1
    return {"ingested": ingested, "applied": applied, "pending": await count_pending_broker_events(
        session_factory, broker_name, account_key)}

async def count_pending_broker_events(session_factory, broker_name: str, account_key: str) -> int:
    async with session_factory() as db:
        result = await db.execute(select(func.count()).select_from(BrokerEvent).where(
            BrokerEvent.broker_name == broker_name, BrokerEvent.account_key == account_key,
            BrokerEvent.processed_at.is_(None)))
        return int(result.scalar_one())

async def apply_partial_exit(session_factory, *, position_id: int, broker_name: str,
        account_key: str, broker_trade_id: str, quantity: int, fill_price: Decimal,
        charges: Decimal, occurred_at: datetime) -> dict:
    """Atomically allocate an exit fill and decrement residual quantity exactly once.

    Average entry cost is used for realized P&L. The caller must pass the broker's unique
    trade ID and reconcile the resulting residual against the broker position snapshot.
    """
    if quantity <= 0 or fill_price <= 0 or charges < 0:
        raise ValueError("Exit quantity/price must be positive and charges non-negative")
    async with session_factory() as db:
        try:
            async with db.begin():
                dup = await db.execute(select(PositionExitAllocation.id).where(
                    PositionExitAllocation.broker_name == broker_name,
                    PositionExitAllocation.account_key == account_key,
                    PositionExitAllocation.broker_trade_id == broker_trade_id))
                if dup.scalar_one_or_none() is not None:
                    return {"applied": False, "duplicate": True}
                pos = await db.get(Position, position_id, with_for_update=True)
                if pos is None or pos.status != "OPEN":
                    raise ValueError("Position is not open")
                if quantity > pos.quantity:
                    raise ValueError("Exit fill exceeds local residual quantity; reconciliation required")
                gross = (Decimal(str(fill_price)) - Decimal(str(pos.entry_price))) * quantity
                net = gross - Decimal(str(charges))
                db.add(PositionExitAllocation(position_id=position_id, broker_name=broker_name,
                    account_key=account_key, broker_trade_id=broker_trade_id, quantity=quantity,
                    fill_price=fill_price, charges=charges, realized_gross=gross,
                    realized_net=net, occurred_at=occurred_at))
                pos.quantity -= quantity
                pos.gross_pnl = Decimal(str(pos.gross_pnl or 0)) + gross
                pos.charges = Decimal(str(pos.charges or 0)) + charges
                pos.net_pnl = Decimal(str(pos.net_pnl or 0)) + net
                if pos.quantity == 0:
                    pos.status = "CLOSED"
                    pos.exit_price = fill_price
                    pos.exit_time = occurred_at
                    pos.exit_reason = "BROKER_FILLED_EXIT"
                return {"applied": True, "duplicate": False, "remaining_quantity": pos.quantity,
                        "realized_gross": str(gross), "realized_net": str(net)}
        except IntegrityError:
            return {"applied": False, "duplicate": True}

async def create_auth_session(session_factory, session_id: str, username: str,
                              expires_at: datetime) -> None:
    async with session_factory() as db, db.begin():
        db.add(AuthSessionRecord(session_id=session_id, username=username, expires_at=expires_at))

async def auth_session_valid(session_factory, session_id: str, now: datetime | None = None) -> bool:
    now = now or utcnow()
    async with session_factory() as db:
        row = await db.get(AuthSessionRecord, session_id)
        expires = _db_datetime(row.expires_at, now) if row else now.replace(tzinfo=None)
        comparable_now = now.replace(tzinfo=None) if now.tzinfo else now
        return bool(row and row.revoked_at is None and expires > comparable_now)

async def revoke_auth_session(session_factory, session_id: str) -> None:
    async with session_factory() as db, db.begin():
        row = await db.get(AuthSessionRecord, session_id)
        if row and row.revoked_at is None:
            row.revoked_at = utcnow()

async def consume_login_attempt(session_factory, client_id: str, max_attempts: int = 5,
                                window_seconds: int = 900) -> bool:
    """Atomically reserve a login attempt across workers/processes.

    Attempts are consumed before password verification. This prevents parallel
    requests from all passing a read-only pre-check before failures are recorded.
    The caller must clear the bucket after successful authentication.
    """
    from sqlalchemy import case, select
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    now = utcnow()
    key = client_bucket(client_id)
    async with session_factory() as db:
        async with db.begin():
            dialect = db.bind.dialect.name
            values = {
                "bucket_key": key,
                "window_started_at": now,
                "attempts": 1,
                "blocked_until": None,
            }
            if dialect == "sqlite":
                stmt = sqlite_insert(LoginAttemptRecord).values(**values)
            elif dialect == "postgresql":
                stmt = pg_insert(LoginAttemptRecord).values(**values)
            else:
                # Do not silently fall back to a racy read-then-write limiter on
                # an unsupported production database.
                raise RuntimeError(f"Atomic login limiter is unsupported for database dialect: {dialect}")

            expired = LoginAttemptRecord.window_started_at <= now - timedelta(seconds=window_seconds)
            stmt = stmt.on_conflict_do_update(
                index_elements=[LoginAttemptRecord.bucket_key],
                set_={
                    "window_started_at": case((expired, now), else_=LoginAttemptRecord.window_started_at),
                    "attempts": case((expired, 1), else_=LoginAttemptRecord.attempts + 1),
                    "blocked_until": case((expired, None), else_=LoginAttemptRecord.blocked_until),
                },
            )
            await db.execute(stmt)
            row = (await db.execute(select(LoginAttemptRecord).where(
                LoginAttemptRecord.bucket_key == key))).scalar_one()
            if row.attempts > max_attempts:
                row.blocked_until = now + timedelta(seconds=window_seconds)
                return False
            blocked = _db_datetime(row.blocked_until, now) if row.blocked_until else None
            if blocked and blocked > now.replace(tzinfo=None):
                return False
            return True


async def login_rate_allowed(session_factory, client_id: str, max_attempts: int = 5,
                             window_seconds: int = 900) -> bool:
    """Compatibility read-only check. New login handlers should consume atomically."""
    now = utcnow(); key = client_bucket(client_id)
    async with session_factory() as db:
        row = await db.get(LoginAttemptRecord, key)
        if row is None:
            return True
        blocked = _db_datetime(row.blocked_until, now) if row.blocked_until else None
        comparable_now = now.replace(tzinfo=None)
        if blocked and blocked > comparable_now:
            return False
        started = _db_datetime(row.window_started_at, now)
        if comparable_now - started >= timedelta(seconds=window_seconds):
            return True
        return row.attempts < max_attempts


async def record_login_failure_db(session_factory, client_id: str, max_attempts: int = 5,
                                  window_seconds: int = 900) -> None:
    """Legacy API; prefer consume_login_attempt before verifying credentials."""
    await consume_login_attempt(session_factory, client_id, max_attempts, window_seconds)

async def clear_login_failures_db(session_factory, client_id: str) -> None:
    async with session_factory() as db, db.begin():
        row = await db.get(LoginAttemptRecord, client_bucket(client_id))
        if row:
            await db.delete(row)
