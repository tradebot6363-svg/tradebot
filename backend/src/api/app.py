"""
src/api/app.py
FastAPI Application Entry Point with WebSocket Telemetry & React Production Frontend Integration.
"""
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware
from pathlib import Path
import asyncio
import json
import logging

from src.api.auth import websocket_allowed, register_websocket, unregister_websocket, is_session_valid_durable
from src.api.routes import monitor, settings, control, orders, reports, strikes, broker, profile
from src.api.routes import auth as auth_routes

logger = logging.getLogger("TradeBot.App")

_production = __import__("config.settings", fromlist=["global_settings"]).global_settings.APP_ENV.lower() == "production"
app = FastAPI(
    title="TradeBot 1.0 - Algorithmic Options Trading Gateway",
    version="1.0.0",
    docs_url=None if _production else "/docs",
    redoc_url=None if _production else "/redoc",
    openapi_url=None if _production else "/openapi.json",
)

app.add_middleware(
    SessionMiddleware, secret_key=__import__("config.settings", fromlist=["global_settings"]).global_settings.SESSION_SECRET_KEY,
    session_cookie="tradebot_session", max_age=8 * 60 * 60, same_site="strict",
    https_only=__import__("config.settings", fromlist=["global_settings"]).global_settings.APP_ENV.lower() == "production",
)

_settings = __import__("config.settings", fromlist=["global_settings"]).global_settings
_ALLOWED_ORIGINS = ["http://127.0.0.1:8000", "http://localhost:8000", "http://127.0.0.1:5173", "http://localhost:5173"]
_ALLOWED_ORIGINS.extend(x.strip().rstrip("/") for x in _settings.DASHBOARD_ALLOWED_ORIGINS.split(",") if x.strip())
app.add_middleware(
    CORSMiddleware,
    # Explicit allowlist only; "*" with credentials would let any site drive the bot.
    allow_origins=sorted(set(_ALLOWED_ORIGINS)),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_routes.router)
app.include_router(monitor.router)
app.include_router(settings.router)
app.include_router(control.router)
app.include_router(orders.router)
app.include_router(reports.router)
app.include_router(strikes.router)
app.include_router(broker.router)
app.include_router(profile.router)

# Mount Vite React build assets if present
FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"
if (FRONTEND_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets")

# Active WebSocket clients list
connected_clients: list[WebSocket] = []
MAX_WS_CLIENTS = 5

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if (
        not websocket_allowed(websocket)
        or len(connected_clients) >= MAX_WS_CLIENTS
        or not await is_session_valid_durable(websocket.scope.get("session", {}))
    ):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    connected_clients.append(websocket)
    register_websocket(websocket)
    try:
        # Send initial full state snapshot using the same safe serializer as broadcasts.
        initial_payload = monitor.safe_state_json({"type": "STATE_UPDATE", "data": monitor.state_cache})
        await websocket.send_text(initial_payload)
        while True:
            if not await is_session_valid_durable(websocket.scope.get("session", {})):
                await websocket.close(code=1008, reason="Session expired or revoked")
                break
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=30)
            except asyncio.TimeoutError:
                continue
            try:
                msg = json.loads(data)
                if msg.get("action") == "PING":
                    await websocket.send_json({"type": "PONG"})
            except Exception:
                pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if websocket in connected_clients:
            connected_clients.remove(websocket)
        unregister_websocket(websocket)

async def broadcast_state():
    """Broadcasts current state cache concurrently to all connected WebSocket clients."""
    if not connected_clients:
        return
    payload = monitor.safe_state_json({"type": "STATE_UPDATE", "data": monitor.state_cache})
    clients = list(connected_clients)
    results = await asyncio.gather(
        *(asyncio.wait_for(client.send_text(payload), timeout=0.5) for client in clients),
        return_exceptions=True,
    )
    for client, res in zip(clients, results):
        if isinstance(res, Exception):
            if client in connected_clients:
                connected_clients.remove(client)
            unregister_websocket(client)

@app.get("/api/health/live")
async def health_live():
    """Process liveness only; does not imply that trading is safe."""
    return {"status": "alive", "api": "ok"}


async def _readiness_payload():
    from sqlalchemy import text
    from src.engine.registry import get_engine
    from src.storage.session import AsyncSessionLocal, DATABASE_URL
    engine = get_engine()
    frontend_ready = (FRONTEND_DIST / "index.html").is_file()
    database_ready = False
    database_error = None
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
        database_ready = True
    except Exception as exc:
        logger.exception("Readiness database probe failed")
        database_error = type(exc).__name__
    try:
        engine_health = engine.health_snapshot() if engine and hasattr(engine, "health_snapshot") else {}
    except Exception as exc:
        logger.exception("Engine health snapshot failed")
        engine_health = {"running": False, "loop_healthy": False, "health_error_type": type(exc).__name__}
    engine_ready = bool(engine and getattr(engine, "_initialized", False) and engine_health.get("loop_healthy") and engine_health.get("consecutive_failures", 0) < 3)
    ready = bool(frontend_ready and database_ready and engine_ready)
    return {
        "status": "ready" if ready else "not_ready",
        "api": "ok",
        "database": "ok" if database_ready else "error",
        "database_error": database_error,
        "database_backend": "sqlite" if "sqlite" in DATABASE_URL else "sql",
        "engine_registered": engine is not None,
        "engine": engine_health,
        "frontend_built": frontend_ready,
        "trade_mode": __import__("config.settings", fromlist=["global_settings"]).global_settings.TRADE_MODE,
        "trading_ready": bool(engine_health.get("trading_ready", False)),
    }, ready


@app.get("/api/health/ready")
@app.get("/api/health")
async def health_ready():
    payload, ready = await _readiness_payload()
    return JSONResponse(payload, status_code=200 if ready else 503)


@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    if full_path.startswith(("api/", "ws")):
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Not found")
    """Serves the compiled React Vite production application."""
    index_file = FRONTEND_DIST / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return HTMLResponse(
        """<!doctype html><html><head><title>TradeBot dashboard unavailable</title></head>
        <body style="font-family:system-ui;padding:2rem;max-width:760px;margin:auto">
        <h1>TradeBot dashboard has not been built</h1>
        <p>The API process is running, but the React production bundle is missing.</p>
        <p>From the project root run <code>setup_windows.bat</code>, then
        <code>run_bot.bat</code>. Do not use the API-only launch command to start
        the full dashboard.</p><p>API diagnostics: <a href="/api/health">/api/health</a></p>
        </body></html>""",
        status_code=503,
    )
