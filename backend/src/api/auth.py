"""Browser session and service-token authentication for TradeBot.

Browser sessions are signed, HttpOnly cookies. State-changing cookie-authenticated
requests require a CSRF token. The permanent API secret is accepted only as a
server-to-server Bearer credential and is never emitted to the dashboard.
"""
import hmac
import secrets
import time
from urllib.parse import urlsplit
from collections import defaultdict, deque
from typing import Optional

from fastapi import HTTPException, Request, WebSocket, status
from config.settings import global_settings

_LOGIN_ATTEMPTS: dict[str, deque[float]] = defaultdict(deque)
_LOGIN_WINDOW_SECONDS = 900
_LOGIN_MAX_ATTEMPTS = 5
_REVOKED_SESSIONS: set[str] = set()
_ACTIVE_WEBSOCKETS: dict[str, set[WebSocket]] = defaultdict(set)


def _bearer(request: Request) -> Optional[str]:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header.lower().startswith("bearer ") else None


def _authorised(client_host: str, supplied_token: Optional[str]) -> bool:
    """Compatibility authorization helper: loopback is local; remote callers need the service token."""
    if client_host in {"127.0.0.1", "::1", "localhost"}:
        return True
    expected = global_settings.API_SECRET_KEY
    return bool(supplied_token and expected and hmac.compare_digest(supplied_token, expected))


def _valid_origin(origin: Optional[str], host: Optional[str] = None, forwarded_proto: Optional[str] = None) -> bool:
    if not origin:
        return True
    allowed = {x.strip().rstrip("/") for x in global_settings.DASHBOARD_ALLOWED_ORIGINS.split(",") if x.strip()}
    allowed.update({"http://localhost:8000", "http://127.0.0.1:8000", "http://localhost:5173", "http://127.0.0.1:5173"})
    candidate = origin.rstrip("/")
    if candidate in allowed:
        return True
    if host:
        parsed = urlsplit(candidate)
        expected_scheme = (forwarded_proto or "").split(",")[0].strip() or parsed.scheme
        return parsed.netloc.lower() == host.lower() and parsed.scheme in {"http", "https"} and parsed.scheme == expected_scheme
    return False


def issue_csrf(request: Request) -> str:
    token = secrets.token_urlsafe(32)
    request.session["csrf_token"] = token
    return token


def _is_service_token(request: Request) -> bool:
    supplied = _bearer(request)
    expected = global_settings.API_SECRET_KEY
    return bool(supplied and expected and hmac.compare_digest(supplied, expected))


def is_session_valid(session: dict) -> bool:
    session_id = str(session.get("sid", ""))
    authenticated_at = session.get("authenticated_at")
    return bool(session.get("authenticated") and session_id and session_id not in _REVOKED_SESSIONS
                and isinstance(authenticated_at, (int, float)) and time.time() - authenticated_at <= 8 * 60 * 60)


def verify_token(request: Request) -> bool:
    if not _valid_origin(request.headers.get("origin"), request.headers.get("host"), request.headers.get("x-forwarded-proto")):
        raise HTTPException(status_code=403, detail="Untrusted request origin")
    if _is_service_token(request):
        return True
    if not is_session_valid(request.session):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        supplied = request.headers.get("x-csrf-token", "")
        expected = request.session.get("csrf_token", "")
        if not supplied or not expected or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
    return True


def login_allowed(client_host: str) -> bool:
    now = time.monotonic()
    attempts = _LOGIN_ATTEMPTS[client_host]
    while attempts and now - attempts[0] > _LOGIN_WINDOW_SECONDS:
        attempts.popleft()
    return len(attempts) < _LOGIN_MAX_ATTEMPTS


def record_login_failure(client_host: str) -> None:
    _LOGIN_ATTEMPTS[client_host].append(time.monotonic())


def clear_login_failures(client_host: str) -> None:
    _LOGIN_ATTEMPTS.pop(client_host, None)


def register_websocket(ws: WebSocket) -> None:
    session_id = str(ws.scope.get("session", {}).get("sid", ""))
    if session_id:
        _ACTIVE_WEBSOCKETS[session_id].add(ws)


def unregister_websocket(ws: WebSocket) -> None:
    for session_id, sockets in list(_ACTIVE_WEBSOCKETS.items()):
        sockets.discard(ws)
        if not sockets:
            _ACTIVE_WEBSOCKETS.pop(session_id, None)


async def revoke_session(session_id: str) -> None:
    if not session_id:
        return
    _REVOKED_SESSIONS.add(session_id)
    sockets = list(_ACTIVE_WEBSOCKETS.pop(session_id, set()))
    for ws in sockets:
        try:
            await ws.close(code=1008, reason="Session revoked")
        except Exception:
            pass


def websocket_allowed(ws: WebSocket) -> bool:
    if not _valid_origin(ws.headers.get("origin"), ws.headers.get("host"), ws.headers.get("x-forwarded-proto")):
        return False
    return is_session_valid(ws.scope.get("session", {}))

# Durable checks are used by HTTP and WebSocket paths. The in-memory set above is only
# an immediate same-process socket-close optimization, never the source of truth.
async def is_session_valid_durable(session: dict) -> bool:
    if not is_session_valid(session):
        return False
    from src.storage.session import AsyncSessionLocal
    from src.storage.safety import auth_session_valid
    return await auth_session_valid(AsyncSessionLocal, str(session.get("sid", "")))

async def verify_token_durable(request: Request) -> bool:
    if not _valid_origin(request.headers.get("origin"), request.headers.get("host"), request.headers.get("x-forwarded-proto")):
        raise HTTPException(status_code=403, detail="Untrusted request origin")
    if _is_service_token(request):
        return True
    if not await is_session_valid_durable(request.session):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        supplied = request.headers.get("x-csrf-token", "")
        expected = request.session.get("csrf_token", "")
        if not supplied or not expected or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
    return True

async def revoke_session_durable(session_id: str) -> None:
    if session_id:
        from src.storage.session import AsyncSessionLocal
        from src.storage.safety import revoke_auth_session
        await revoke_auth_session(AsyncSessionLocal, session_id)
    await revoke_session(session_id)
