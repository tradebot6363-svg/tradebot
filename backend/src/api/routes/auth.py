"""Dashboard login/session endpoints. No broker secrets are returned."""
import hmac
from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field
from config.settings import global_settings
from src.api.auth import issue_csrf, _valid_origin, is_session_valid_durable, revoke_session_durable
from src.storage.session import AsyncSessionLocal
from src.storage.safety import consume_login_attempt, clear_login_failures_db, create_auth_session

router = APIRouter(prefix="/api/auth", tags=["Authentication"])

class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)

@router.get("/csrf")
async def csrf_token(request: Request):
    return {"csrf_token": issue_csrf(request)}

@router.post("/login")
async def login(payload: LoginPayload, request: Request):
    if not _valid_origin(request.headers.get("origin"), request.headers.get("host"), request.headers.get("x-forwarded-proto")):
        raise HTTPException(status_code=403, detail="Untrusted request origin")
    host = request.client.host if request.client else "unknown"
    csrf = request.headers.get("x-csrf-token", "")
    expected_csrf = request.session.get("csrf_token", "")
    if not csrf or not expected_csrf or not hmac.compare_digest(csrf, expected_csrf):
        raise HTTPException(status_code=403, detail="CSRF validation failed")
    # Reserve the attempt atomically before checking credentials. This closes the
    # concurrent-request race across API workers sharing the same SQL database.
    bucket = f"{host}:{payload.username.strip().lower()}"
    if not await consume_login_attempt(AsyncSessionLocal, bucket):
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again later.")
    ok_user = hmac.compare_digest(payload.username, global_settings.ADMIN_USERNAME)
    ok_pass = hmac.compare_digest(payload.password, global_settings.ADMIN_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")
    await clear_login_failures_db(AsyncSessionLocal, bucket)
    request.session.clear()
    import secrets
    request.session["authenticated"] = True
    request.session["sid"] = secrets.token_urlsafe(32)
    import time
    request.session["authenticated_at"] = time.time()
    from datetime import datetime, timedelta, timezone
    await create_auth_session(AsyncSessionLocal, request.session["sid"], global_settings.ADMIN_USERNAME, datetime.now(timezone.utc) + timedelta(hours=8))
    request.session["username"] = global_settings.ADMIN_USERNAME
    new_csrf = issue_csrf(request)
    return {"authenticated": True, "username": global_settings.ADMIN_USERNAME, "csrf_token": new_csrf}

@router.get("/me")
async def me(request: Request, optional: bool = False):
    if not await is_session_valid_durable(request.session):
        if optional:
            return {"authenticated": False}
        raise HTTPException(status_code=401, detail="Authentication required")
    return {"authenticated": True, "username": request.session.get("username", "admin"), "csrf_token": request.session.get("csrf_token")}

@router.post("/logout")
async def logout(request: Request):
    if not _valid_origin(request.headers.get("origin"), request.headers.get("host"), request.headers.get("x-forwarded-proto")):
        raise HTTPException(status_code=403, detail="Untrusted request origin")
    csrf = request.headers.get("x-csrf-token", "")
    expected = request.session.get("csrf_token", "")
    if not request.session.get("authenticated") or not csrf or not expected or not hmac.compare_digest(csrf, expected):
        raise HTTPException(status_code=403, detail="CSRF validation failed")
    session_id = str(request.session.get("sid", ""))
    await revoke_session_durable(session_id)
    request.session.clear()
    return {"authenticated": False}
