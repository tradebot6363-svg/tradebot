"""
Local broker connection diagnostics.
Never returns credentials, tokens, PINs, or TOTP values to the browser.
The test performs authentication + a read-only market-data probe; it never places an order.
"""
import asyncio
import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException

from config.settings import global_settings
from src.api.auth import verify_token_durable as verify_token

logger = logging.getLogger("TradeBot.Broker")
router = APIRouter(prefix="/api/broker", tags=["Broker"], dependencies=[Depends(verify_token)])


def _credential_state() -> dict:
    s = global_settings
    required = {
        "api_key": bool(s.ANGELONE_API_KEY.strip()),
        "client_id": bool(s.ANGELONE_CLIENT_ID.strip()),
        "mpin": bool(s.ANGELONE_PASSWORD.strip()),
        "totp_secret": bool(s.ANGELONE_TOTP_SECRET.strip()),
    }
    return {
        "broker": s.BROKER_TYPE.upper(),
        "trade_mode": s.TRADE_MODE,
        "credentials_configured": all(required.values()) if s.BROKER_TYPE.upper() == "ANGELONE" else False,
        "credential_fields": required,
        "static_ip_registered": bool(s.ANGELONE_STATIC_IP_REGISTERED and s.ANGELONE_REGISTERED_STATIC_IP.strip()),
        "retail_algo_undertaking_confirmed": bool(s.ANGELONE_RETAIL_ALGO_UNDERTAKING_CONFIRMED),
        "secrets_returned": False,
        "note": "Credentials are loaded from the local .env file. Restart the bot after changing them.",
    }


@router.get("/status")
async def broker_status():
    """Safe account-setup status; no sensitive values are returned."""
    return _credential_state()


@router.post("/test-connection")
async def test_connection():
    """Authenticate and verify read-only quote access. Never sends an order."""
    if global_settings.BROKER_TYPE.upper() != "ANGELONE":
        raise HTTPException(status_code=400, detail="This diagnostic currently supports ANGELONE only.")
    state = _credential_state()
    if not state["credentials_configured"]:
        missing = [k for k, v in state["credential_fields"].items() if not v]
        raise HTTPException(status_code=400, detail="Complete these local .env settings first: " + ", ".join(missing))
    broker = None
    try:
        from src.brokers.angelone.adapter import AngelOneBrokerAdapter
        from src.data.index_spot import spot_instrument
        broker = AngelOneBrokerAdapter(
            api_key=global_settings.ANGELONE_API_KEY,
            client_id=global_settings.ANGELONE_CLIENT_ID,
            password=global_settings.ANGELONE_PASSWORD,
            totp_secret=global_settings.ANGELONE_TOTP_SECRET,
        )
        if not await broker.authenticate():
            raise HTTPException(status_code=502, detail="Angel One authentication failed. Check API key, Client ID, MPIN and TOTP secret; also verify broker-side app/IP settings.")
        spot = spot_instrument("NIFTY", "angel")
        if spot is None:
            raise HTTPException(status_code=500, detail="NIFTY spot instrument configuration is unavailable.")
        quote = None
        for attempt in range(12):
            quotes = await broker.get_quotes([spot])
            quote = quotes.get(spot.tradingsymbol)
            if quote is not None:
                break
            if attempt < 11:
                await asyncio.sleep(0.25)
        if quote is None:
            raise HTTPException(status_code=502, detail="Authentication succeeded, but the NIFTY quote probe failed. Check market hours, subscription and broker data permissions.")
        return {
            "status": "CONNECTED",
            "broker": "ANGELONE",
            "authentication": "SUCCESS",
            "market_data_probe": "SUCCESS",
            "instrument": spot.tradingsymbol,
            "ltp": str(quote.ltp),
            "tested_at": datetime.now().astimezone().isoformat(),
            "order_placed": False,
            "trade_mode": global_settings.TRADE_MODE,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Angel One connection diagnostic failed")
        raise HTTPException(status_code=502, detail=f"Connection test failed ({type(exc).__name__}). Check server logs; sensitive broker details are not returned.") from exc
    finally:
        # Close only the probe's temporary stream; never terminateSession (which can log out the live engine).
        stream = getattr(broker, "_market_stream", None) if broker is not None else None
        if stream is not None:
            stream.close()


@router.get("/market-data-status")
async def market_data_status():
    """Reports stream state without exposing session tokens."""
    from src.engine.registry import get_engine
    engine = get_engine()
    broker = getattr(engine, "broker", None) if engine else None
    status_fn = getattr(broker, "market_stream_status", None)
    if not callable(status_fn):
        return {"stream": "NOT_AVAILABLE", "detail": "Broker adapter has no stream status interface"}
    return {"stream": status_fn(), "note": "A connected socket is not proof that every subscribed instrument is fresh."}
