from starlette.requests import Request
from fastapi import HTTPException

from src.api.auth import verify_token, _valid_origin, is_session_valid
from config.settings import global_settings


def make_request(method="GET", headers=None, session=None, client="203.0.113.10"):
    scope = {
        "type": "http", "method": method, "path": "/api/control/pause",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": (client, 12345), "server": ("tradebot.example", 443),
        "scheme": "https", "query_string": b"", "session": session or {},
    }
    return Request(scope)


def test_remote_client_without_session_is_rejected(monkeypatch):
    monkeypatch.setattr(global_settings, "API_SECRET_KEY", "a" * 48)
    request = make_request()
    try:
        verify_token(request)
        assert False, "expected authentication rejection"
    except HTTPException as exc:
        assert exc.status_code == 401


def test_loopback_is_not_an_authentication_bypass(monkeypatch):
    monkeypatch.setattr(global_settings, "API_SECRET_KEY", "a" * 48)
    request = make_request(client="127.0.0.1")
    try:
        verify_token(request)
        assert False, "expected authentication rejection"
    except HTTPException as exc:
        assert exc.status_code == 401


def test_valid_browser_session_allows_read(monkeypatch):
    monkeypatch.setattr(global_settings, "API_SECRET_KEY", "a" * 48)
    request = make_request(session={"authenticated": True, "sid": "sid-1", "authenticated_at": __import__("time").time(), "csrf_token": "csrf-value"})
    assert verify_token(request) is True


def test_browser_session_requires_csrf_for_mutation(monkeypatch):
    monkeypatch.setattr(global_settings, "API_SECRET_KEY", "a" * 48)
    session = {"authenticated": True, "sid": "sid-2", "authenticated_at": __import__("time").time(), "csrf_token": "csrf-value"}
    try:
        verify_token(make_request("POST", session=session))
        assert False, "expected CSRF rejection"
    except HTTPException as exc:
        assert exc.status_code == 403
    request = make_request("POST", {"x-csrf-token": "csrf-value"}, session)
    assert verify_token(request) is True


def test_service_bearer_token_is_accepted(monkeypatch):
    secret = "b" * 48
    monkeypatch.setattr(global_settings, "API_SECRET_KEY", secret)
    request = make_request(headers={"Authorization": f"Bearer {secret}"})
    assert verify_token(request) is True


def test_origin_allowlist_and_same_origin(monkeypatch):
    monkeypatch.setattr(global_settings, "DASHBOARD_ALLOWED_ORIGINS", "https://dashboard.example")
    assert _valid_origin("https://dashboard.example")
    assert _valid_origin("https://tradebot.example", "tradebot.example", "https")
    assert not _valid_origin("https://evil.example", "tradebot.example", "https")


def test_session_expiry_is_enforced():
    assert not is_session_valid({"authenticated": True, "sid": "old", "authenticated_at": 1})
    assert is_session_valid({"authenticated": True, "sid": "fresh", "authenticated_at": __import__("time").time()})


def test_logout_revokes_session_and_closes_websocket():
    import asyncio
    from src.api.auth import register_websocket, revoke_session

    class FakeSocket:
        def __init__(self):
            self.scope = {"session": {"sid": "revoke-me"}}
            self.closed = False
        async def close(self, code, reason):
            self.closed = (code, reason)

    socket = FakeSocket()
    register_websocket(socket)
    asyncio.run(revoke_session("revoke-me"))
    assert socket.closed == (1008, "Session revoked")
    assert not is_session_valid({"authenticated": True, "sid": "revoke-me", "authenticated_at": __import__("time").time()})
