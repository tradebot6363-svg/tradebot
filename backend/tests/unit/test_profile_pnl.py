"""Unit tests for permanent PnLDaily ledger, Daily/Weekly/Monthly P&L aggregation,
retention preservation, and /api/profile/overview endpoint."""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config.settings import global_settings
from src.api.routes import profile as profile_routes
from src.core.clock import IST
from src.storage.models import Base, PnLDaily, Position
from src.storage.repository import PnLDailyRepository, PositionRepository
from src.storage.retention import purge_all_closed_history, purge_old_history


async def test_pnl_daily_records_on_close_and_survives_retention_purge(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'pnl_profile.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    now = datetime(2026, 12, 29, 12, 0, tzinfo=IST)
    old_dt = now - timedelta(days=20)
    old_date = old_dt.date().isoformat()
    recent_date = (now - timedelta(days=2)).date().isoformat()

    try:
        async with Session() as s:
            # 1) Pre-existing closed position older than 15 days (backfilled during purge)
            s.add(Position(
                trading_date=old_date, symbol="NIFTYOLDCE", quantity=65,
                entry_price=Decimal("100.00"), entry_time=old_dt,
                current_stop_loss=Decimal("85.00"), target_price=Decimal("125.00"),
                highest_ltp_seen=Decimal("126.00"), status="CLOSED",
                exit_price=Decimal("125.00"), exit_time=old_dt + timedelta(minutes=5),
                exit_reason="TARGET_HIT", gross_pnl=Decimal("1625.00"),
                charges=Decimal("70.00"), net_pnl=Decimal("1555.00"),
            ))
            await s.commit()

            # 2) Position closed via PositionRepository.close_position (auto-records PnLDaily)
            p2 = await PositionRepository.open_position(
                s, trading_date=recent_date, symbol="NIFTYRECENTPE", quantity=65,
                entry_price=Decimal("150.00"), entry_time=now - timedelta(days=2),
                current_stop_loss=Decimal("135.00"), target_price=Decimal("175.00"),
                highest_ltp_seen=Decimal("150.00"),
            )
            await PositionRepository.close_position(
                s, p2.id, Decimal("135.00"), now - timedelta(days=2, minutes=-5),
                "STOP_LOSS_HIT", Decimal("-975.00"), Decimal("65.00"),
            )

            # 3) Run 15-day retention purge: old Position deleted, but PnLDaily preserved!
            counts = await purge_old_history(s, retain_days=15, now=now)
            assert counts["positions"] == 1
            assert counts["pnl_daily"] == 0

            # 4) Run full closed-history delete: all closed positions cleared, PnLDaily still intact!
            all_counts = await purge_all_closed_history(s)
            assert all_counts["positions"] == 1
            assert all_counts["pnl_daily"] == 0

            pnl_rows = await PnLDailyRepository.list_all(s)
            assert len(pnl_rows) == 2
            by_date = {r.trading_date: r for r in pnl_rows}
            assert Decimal(by_date[old_date].net_pnl) == Decimal("1555.00")
            assert Decimal(by_date[recent_date].net_pnl) == Decimal("-1040.00")
    finally:
        await engine.dispose()


def test_summarize_pnl_periods_groups_daily_weekly_monthly():
    daily_rows = [
        {"date": "2026-11-30", "trades": 1, "gross_pnl": 500.0, "charges": 50.0, "net_pnl": 450.0},
        {"date": "2026-12-22", "trades": 2, "gross_pnl": 1000.0, "charges": 100.0, "net_pnl": 900.0},
        {"date": "2026-12-28", "trades": 1, "gross_pnl": -600.0, "charges": 60.0, "net_pnl": -660.0},
        {"date": "2026-12-29", "trades": 1, "gross_pnl": 1200.0, "charges": 70.0, "net_pnl": 1130.0},
    ]
    summary = profile_routes.summarize_pnl_periods(daily_rows, date(2026, 12, 29))

    assert summary["cards"]["today"]["net_pnl"] == 1130.0
    assert summary["cards"]["today"]["trades"] == 1
    assert summary["cards"]["this_week"]["net_pnl"] == 470.0   # Dec 28 (-660) + Dec 29 (+1130)
    assert summary["cards"]["this_week"]["trades"] == 2
    assert summary["cards"]["this_month"]["net_pnl"] == 1370.0 # Dec 22 + 28 + 29
    assert summary["cards"]["all_time"]["net_pnl"] == 1820.0
    assert summary["cards"]["all_time"]["winning_days"] == 3
    assert summary["cards"]["all_time"]["losing_days"] == 1
    assert [m["month_key"] for m in summary["monthly"]] == ["2026-12", "2026-11"]
    assert summary["weekly"][0]["week_start"] == "2026-12-28"


async def test_profile_overview_route_masks_account_id_and_returns_periods(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'profile_api.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)

    async with Session() as s:
        s.add(PnLDaily(
            trading_date="2026-12-29", total_trades=2,
            gross_pnl=Decimal("1000.00"), total_charges=Decimal("80.00"), net_pnl=Decimal("920.00"),
        ))
        await s.commit()

    from types import SimpleNamespace
    from src.brokers.kotakneo.auth import KotakNeoSession

    fake_engine = SimpleNamespace(
        broker=SimpleNamespace(
            data_source=SimpleNamespace(
                _session=KotakNeoSession("t", "s", "https://neo.example.com", "k", "SECRETUCC99", greeting_name="KAVIN KUMAR")
            )
        )
    )
    monkeypatch.setattr(profile_routes, "AsyncSessionLocal", Session)
    monkeypatch.setattr(profile_routes, "get_engine", lambda: fake_engine)
    orig_ucc, orig_mpin = global_settings.KOTAKNEO_UCC, global_settings.KOTAKNEO_MPIN
    orig_broker, orig_mobile = global_settings.BROKER_TYPE, global_settings.KOTAKNEO_MOBILE_NUMBER
    global_settings.BROKER_TYPE = "KOTAKNEO"
    global_settings.KOTAKNEO_UCC = "SECRETUCC99"
    global_settings.KOTAKNEO_MPIN = "999999"
    global_settings.KOTAKNEO_MOBILE_NUMBER = "+919876543210"

    try:
        scope = {"type": "http", "session": {"username": "trader_one"}}
        req = Request(scope)
        res = await profile_routes.get_profile_overview(req)
        assert res["profile"]["username"] == "trader_one"
        assert res["profile"]["client_name"] == "KAVIN KUMAR"
        assert res["profile"]["mobile_masked"] == "+91******3210"
        assert res["profile"]["broker"] == "KOTAKNEO"
        assert "SECRETUCC99" not in str(res)
        assert "9876543210" not in str(res)
        assert "999999" not in str(res)
        assert res["profile"]["account_id_masked"].endswith("99")
        assert res["pnl"]["daily"][0]["net_pnl"] == 920.0

        # PDF backup generation contains valid PDF header/footer
        pdf_resp = await profile_routes.export_pnl_pdf(req)
        assert pdf_resp.media_type == "application/pdf"
        assert pdf_resp.body.startswith(b"%PDF-1.4")
        assert pdf_resp.body.rstrip().endswith(b"%%EOF")

        # Delete older than 15 days keeps today's PnLDaily, while Delete All clears it
        async with Session() as s:
            s.add(PnLDaily(
                trading_date="2026-11-01", total_trades=1,
                gross_pnl=Decimal("500.00"), total_charges=Decimal("40.00"), net_pnl=Decimal("460.00"),
            ))
            await s.commit()
        del_15 = await profile_routes.delete_pnl_ledger(profile_routes.DeletePnlRequest(mode="older_than_15_days"))
        assert del_15["deleted"]["pnl_daily"] == 1
        async with Session() as s:
            assert len(await PnLDailyRepository.list_all(s)) == 1

        del_all = await profile_routes.delete_pnl_ledger(profile_routes.DeletePnlRequest(mode="all"))
        assert del_all["deleted"]["pnl_daily"] == 1
        async with Session() as s:
            assert await PnLDailyRepository.list_all(s) == []
    finally:
        global_settings.BROKER_TYPE = orig_broker
        global_settings.KOTAKNEO_UCC = orig_ucc
        global_settings.KOTAKNEO_MPIN = orig_mpin
        global_settings.KOTAKNEO_MOBILE_NUMBER = orig_mobile
        await engine.dispose()
