"""
src/main.py
Entrypoint for TradeBot 1.0: builds the broker, starts the TradingEngine loop and the API/dashboard
in the same process.

  TRADE_MODE=PAPER : orders are simulated locally against LIVE market data (needs ANGELONE_* credentials
                     for the data feed - nothing is ever sent to the broker's order API).
  TRADE_MODE=LIVE  : real orders. Refuses to start unless CONFIRM_LIVE_TRADING_PHRASE matches.
"""
import asyncio
import logging
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uvicorn
from config.settings import global_settings, LIVE_CONFIRMATION_PHRASE
from src.core.clock import RealClock
from src.brokers.mock.paper_broker import PaperBrokerAdapter
from src.engine.registry import set_engine
from src.engine.trading_engine import TradingEngine
from src.notifications.telegram import TelegramNotifier

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s")
logger = logging.getLogger("TradeBot.Main")


def _angel(settings):
    from src.brokers.angelone.adapter import AngelOneBrokerAdapter
    return AngelOneBrokerAdapter(
        api_key=settings.ANGELONE_API_KEY, client_id=settings.ANGELONE_CLIENT_ID,
        password=settings.ANGELONE_PASSWORD, totp_secret=settings.ANGELONE_TOTP_SECRET)


def _kite(settings):
    from src.brokers.kite.adapter import KiteBrokerAdapter
    return KiteBrokerAdapter(
        api_key=settings.KITE_API_KEY, api_secret=settings.KITE_API_SECRET, user_id=settings.KITE_USER_ID,
        password=settings.KITE_PASSWORD, totp_key=settings.KITE_TOTP_KEY, access_token=settings.KITE_ACCESS_TOKEN)


def _kotakneo(settings):
    from src.brokers.kotakneo.adapter import KotakNeoBrokerAdapter
    api_key = (settings.KOTAKNEO_API_KEY or settings.KOTAKNEO_ACCESS_TOKEN).strip()
    return KotakNeoBrokerAdapter(
        api_key=api_key,
        ucc=settings.KOTAKNEO_UCC,
        mobile_number=settings.KOTAKNEO_MOBILE_NUMBER,
        mpin=settings.KOTAKNEO_MPIN,
        totp_secret=settings.KOTAKNEO_TOTP_SECRET,
        login_base_url=settings.KOTAKNEO_LOGIN_BASE_URL,
        use_websocket=settings.KOTAKNEO_WEBSOCKET_ENABLED,
        stream_max_age_seconds=settings.KOTAKNEO_STREAM_MAX_AGE_SECONDS,
    )


def engine_poll_interval(settings) -> float:
    broker_type = str(settings.BROKER_TYPE or "").upper()
    if broker_type == "ANGELONE" or (broker_type == "KOTAKNEO" and settings.KOTAKNEO_WEBSOCKET_ENABLED):
        return max(0.05, float(settings.system.ws_poll_interval_seconds))
    return max(0.05, float(settings.system.rest_poll_interval_seconds))


def create_broker_adapter(settings):
    broker_type, mode = settings.BROKER_TYPE.upper(), settings.TRADE_MODE.upper()
    if broker_type not in ("ANGELONE", "KITE", "KOTAKNEO"):
        raise SystemExit(f"Unsupported BROKER_TYPE {broker_type!r} (use ANGELONE, KOTAKNEO, or KITE)")
    if mode == "PAPER":
        logger.info("PAPER mode: simulated fills on live %s market data.", broker_type)
        data_source = (
            _angel(settings)
            if broker_type == "ANGELONE"
            else _kotakneo(settings)
            if broker_type == "KOTAKNEO"
            else _kite(settings)
        )
        if broker_type == "KOTAKNEO" and settings.KOTAKNEO_QUOTE_DIAGNOSTICS:
            from src.brokers.kotakneo.quote_diagnostics import QuoteDiagnostics
            data_source.quote_diagnostics = QuoteDiagnostics(
                settings.KOTAKNEO_DIAGNOSTIC_SYMBOLS, settings.KOTAKNEO_DIAGNOSTIC_DURATION_SECONDS,
                ROOT_DIR / "data" / "diagnostics")
            logger.info("PAPER quote diagnostics enabled for selected contracts; capture expires automatically.")
        from src.storage.session import AsyncSessionLocal
        import hashlib
        identity = (settings.ANGELONE_CLIENT_ID if broker_type == "ANGELONE" else
                    settings.KOTAKNEO_UCC if broker_type == "KOTAKNEO" else settings.KITE_USER_ID) or "UNCONFIGURED_ACCOUNT"
        account_key = f"{broker_type}:{hashlib.sha256(identity.encode('utf-8', 'ignore')).hexdigest()[:24]}"
        return PaperBrokerAdapter(settings.paper_engine, data_source=data_source,
                                  session_factory=AsyncSessionLocal, account_key=account_key)
    if mode == "LIVE":
        if broker_type == "ANGELONE":
            if not settings.ANGELONE_API_KEY or not settings.ANGELONE_CLIENT_ID or not settings.ANGELONE_PASSWORD or not settings.ANGELONE_TOTP_SECRET:
                raise SystemExit("Refusing LIVE mode: all ANGELONE_API_KEY, ANGELONE_CLIENT_ID, ANGELONE_PASSWORD, ANGELONE_TOTP_SECRET must be set.")
            if not settings.ANGELONE_STATIC_IP_REGISTERED or not settings.ANGELONE_REGISTERED_STATIC_IP.strip():
                raise SystemExit("Refusing LIVE mode: register a static IP with Angel One and set ANGELONE_STATIC_IP_REGISTERED=true plus ANGELONE_REGISTERED_STATIC_IP.")
            if not settings.ANGELONE_RETAIL_ALGO_UNDERTAKING_CONFIRMED:
                raise SystemExit("Refusing LIVE mode: confirm the applicable Angel One/NSE tech-savvy retail algo undertaking with your broker before enabling this flag.")
        elif broker_type == "KOTAKNEO":
            if not (settings.KOTAKNEO_API_KEY or settings.KOTAKNEO_ACCESS_TOKEN) or not settings.KOTAKNEO_UCC or not settings.KOTAKNEO_MOBILE_NUMBER or not settings.KOTAKNEO_MPIN or not settings.KOTAKNEO_TOTP_SECRET:
                raise SystemExit("Refusing LIVE mode: KOTAKNEO_API_KEY (or KOTAKNEO_ACCESS_TOKEN), KOTAKNEO_UCC, KOTAKNEO_MOBILE_NUMBER, KOTAKNEO_MPIN, and KOTAKNEO_TOTP_SECRET must be set.")
        elif broker_type == "KITE":
            if not settings.KITE_API_KEY or not settings.KITE_API_SECRET or not settings.KITE_USER_ID:
                raise SystemExit("Refusing LIVE mode: all KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID must be set.")
        if settings.CONFIRM_LIVE_TRADING_PHRASE != LIVE_CONFIRMATION_PHRASE:
            raise SystemExit(
                f"Refusing LIVE mode: set CONFIRM_LIVE_TRADING_PHRASE='{LIVE_CONFIRMATION_PHRASE}' "
                "in .env to acknowledge the risks of automated live trading."
            )
        logger.warning("🔴 LIVE TRADING MODE — real orders will be placed on %s.", broker_type)
        if broker_type == "ANGELONE":
            return _angel(settings)
        if broker_type == "KOTAKNEO":
            return _kotakneo(settings)
        return _kite(settings)
    raise SystemExit(f"Unsupported TRADE_MODE {mode!r} (use PAPER or LIVE)")


async def run_server():
    from src.api.app import app, broadcast_state
    from src.api.routes import monitor, settings as settings_routes, strikes
    from src.storage.session import init_db

    host = os.getenv("HOST", "0.0.0.0" if os.getenv("RENDER") else global_settings.API_HOST)
    port = int(os.getenv("PORT", str(global_settings.API_PORT)))
    public_bind = host not in ("127.0.0.1", "localhost", "::1")
    if global_settings.APP_ENV.lower() == "production" or public_bind:
        if len(global_settings.API_SECRET_KEY) < 32:
            raise SystemExit("Public/production binding requires API_SECRET_KEY with at least 32 characters for service authentication.")
        if len(global_settings.SESSION_SECRET_KEY) < 32 or global_settings.SESSION_SECRET_KEY == global_settings.API_SECRET_KEY:
            raise SystemExit("Public/production binding requires a separate SESSION_SECRET_KEY of at least 32 characters.")
        if global_settings.ADMIN_PASSWORD in {"admin", "change_me", "password"} or len(global_settings.ADMIN_PASSWORD) < 12:
            raise SystemExit("Public/production binding requires a unique ADMIN_PASSWORD of at least 12 characters.")
        if global_settings.ADMIN_USERNAME in {"admin", "change_me"}:
            logger.warning("Using the default admin username; set a unique ADMIN_USERNAME.")
    await init_db()
    from src.storage.session import AsyncSessionLocal
    from src.storage.safety import acquire_engine_lease, heartbeat_engine_lease, release_engine_lease
    owner_id = uuid.uuid4().hex
    account_identity = (
        global_settings.ANGELONE_CLIENT_ID
        if global_settings.BROKER_TYPE.upper() == "ANGELONE"
        else global_settings.KOTAKNEO_UCC
        if global_settings.BROKER_TYPE.upper() == "KOTAKNEO"
        else global_settings.KITE_USER_ID
    ) or "UNCONFIGURED_ACCOUNT"
    import hashlib
    account_fingerprint = hashlib.sha256(account_identity.encode("utf-8", "ignore")).hexdigest()[:24]
    lease_key = f"{global_settings.BROKER_TYPE.upper()}:{account_fingerprint}:{global_settings.TRADE_MODE.upper()}"
    acquired = False
    for _ in range(18):
        if await acquire_engine_lease(AsyncSessionLocal, lease_key, owner_id):
            acquired = True
            break
        logger.warning("Waiting for prior engine instance to release lease %s...", lease_key)
        await asyncio.sleep(2)
    if not acquired:
        raise SystemExit(f"Another TradeBot engine owns {lease_key}. Refusing to start a second trading loop.")
    from src.storage.safety import get_engine_fencing_token
    fencing_token = await get_engine_fencing_token(AsyncSessionLocal, lease_key, owner_id)
    if fencing_token is None:
        raise SystemExit("Engine lease acquisition did not yield a fencing token.")
    await settings_routes.load_from_db()
    await strikes.load_pool()
    await monitor.load_journal_from_db()

    engine = TradingEngine(
        settings=global_settings,
        broker=create_broker_adapter(global_settings),
        clock=RealClock(),
        notifier=TelegramNotifier(global_settings.TELEGRAM_BOT_TOKEN, global_settings.TELEGRAM_CHAT_ID),
        state=monitor.state_cache,
        get_params=settings_routes.get_params,
        get_pool=strikes.get_pool_config,
        log=monitor.append_event_log,
        broadcast=broadcast_state,
        poll_interval=engine_poll_interval(global_settings),
    )
    set_engine(engine)
    engine.configure_lease(lease_key, owner_id, fencing_token)
    await engine.initialize()

    # Record every process session so restarts and interrupted runs are auditable.
    from src.storage.models import TradingSessionRecord
    from src.storage.session import AsyncSessionLocal
    session_key = uuid.uuid4().hex
    now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
    async with AsyncSessionLocal() as db:
        db.add(TradingSessionRecord(
            session_key=session_key, trading_date=now_ist.date().isoformat(),
            mode=global_settings.TRADE_MODE, status="RUNNING"))
        await db.commit()

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))
    async def lease_heartbeat():
        while True:
            await asyncio.sleep(10)
            if not await heartbeat_engine_lease(AsyncSessionLocal, lease_key, owner_id, ttl_seconds=30,
                                                fencing_token=fencing_token):
                engine._lease_owned = False
                engine._health_entry_lock = True
                engine._manual_entry_lock = True
                engine._reconciliation_status = "LEASE_LOST"
                engine.stop()
                server.should_exit = True
                raise RuntimeError("Engine ownership lease lost; trading loop stopped fail-closed")

    lease_task = asyncio.create_task(lease_heartbeat(), name="tradebot-engine-lease")
    engine_task = asyncio.create_task(engine.run_forever(), name="tradebot-engine")
    server_task = asyncio.create_task(server.serve(), name="tradebot-api-dashboard")
    session_end_status = "STOPPED"
    try:
        # The engine is the primary workload. If it exits unexpectedly, stop the
        # API/dashboard too; never leave a healthy-looking dashboard with no engine.
        done, _pending = await asyncio.wait(
            {engine_task, server_task, lease_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if lease_task in done:
            exc = lease_task.exception()
            session_end_status = "FAILED"
            raise RuntimeError("Engine ownership lease heartbeat failed; trading stopped") from exc
        if engine_task in done:
            exc = engine_task.exception()
            session_end_status = "FAILED"
            if exc is not None:
                raise RuntimeError("Trading engine terminated unexpectedly") from exc
            raise RuntimeError("Trading engine stopped unexpectedly; API/dashboard will be stopped")
        # API/server exit (including a requested shutdown) also shuts down engine.
        await server_task
    except BaseException:
        session_end_status = "FAILED"
        raise
    finally:
        engine.stop()
        server.should_exit = True
        # Give Uvicorn a chance to finish in-flight HTTP/WebSocket shutdown before
        # cancelling tasks; bounded so a stuck broker call cannot hang deployment.
        if not server_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(server_task), timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                server_task.cancel()
        if not engine_task.done():
            engine_task.cancel()
        lease_task.cancel()
        for task in (engine_task, server_task, lease_task):
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Task failed during shutdown: %s", task.get_name())
        try:
            await release_engine_lease(AsyncSessionLocal, lease_key, owner_id)
        except Exception:
            logger.exception("Failed releasing engine lease during shutdown")
        try:
            async with AsyncSessionLocal() as db:
                from sqlalchemy import select
                record = (await db.execute(select(TradingSessionRecord).where(
                    TradingSessionRecord.session_key == session_key))).scalar_one_or_none()
                if record is not None:
                    record.status = session_end_status
                    record.stopped_at = datetime.now(ZoneInfo("Asia/Kolkata"))
                    await db.commit()
        except Exception:
            logger.exception("Failed updating trading session record during shutdown")
        from src.storage.session import close_database
        await close_database()


if __name__ == "__main__":
    asyncio.run(run_server())
