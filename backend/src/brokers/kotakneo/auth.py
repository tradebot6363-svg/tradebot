"""
src/brokers/kotakneo/auth.py
Automated authentication for Kotak Neo Trade API v2:
  1. POST /login/1.0/tradeApiLogin    (UCC + mobile number + TOTP)
  2. POST /login/1.0/tradeApiValidate (MPIN -> final session token, sid, baseUrl)
"""
from dataclasses import dataclass
import logging
from typing import Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx
import pyotp

logger = logging.getLogger("TradeBot.KotakNeoAuth")

DEFAULT_LOGIN_BASE_URL = "https://mis.kotaksecurities.com"
DEFAULT_SFEED_WEBSOCKET_URL = "wss://sfeed.kotaksecurities.com/apifeed"
CONFIG_SERVICE_URL_PROD = "https://lapi.kotaksecurities.com/5config/config"
CONFIG_SERVICE_URL_UAT = "https://qapi.kotaksecurities.online/5config/config"
_WS_SCHEME = {"https": "wss", "http": "ws"}


@dataclass(frozen=True)
class KotakNeoSession:
    session_token: str
    session_sid: str
    base_url: str
    api_key: str
    ucc: str
    greeting_name: Optional[str] = None
    data_center: Optional[str] = None
    feed_url: Optional[str] = None
    rt_url: Optional[str] = None
    sfeed_websocket_url: Optional[str] = None
    order_feed_url: Optional[str] = None


def to_websocket_scheme(url: str) -> str:
    """Normalize an http(s) feed URL to ws(s), preserving host, path, and query."""
    parts = urlsplit(str(url).strip())
    scheme = _WS_SCHEME.get(parts.scheme.lower(), parts.scheme)
    return urlunsplit((scheme, parts.netloc, parts.path, parts.query, parts.fragment))


def resolve_sfeed_url(session: KotakNeoSession) -> str:
    """Pick the active SFeed WebSocket endpoint from dynamic config -> feedUrl -> default."""
    raw = (
        getattr(session, "sfeed_websocket_url", None)
        or getattr(session, "feed_url", None)
        or DEFAULT_SFEED_WEBSOCKET_URL
    )
    return to_websocket_scheme(raw)


def _normalize_mobile(mobile_number: str) -> str:
    cleaned = mobile_number.strip().replace(" ", "")
    if cleaned.isdigit() and len(cleaned) == 10:
        return f"+91{cleaned}"
    return cleaned


class KotakNeoAuthenticator:
    """Two-step TOTP + MPIN authentication for Kotak Neo Trade API v2."""

    def __init__(
        self,
        api_key: str,
        ucc: str,
        mobile_number: str,
        mpin: str,
        totp_secret: str,
        login_base_url: str = DEFAULT_LOGIN_BASE_URL,
    ):
        self.api_key = api_key.strip()
        self.ucc = ucc.strip()
        self.mobile_number = _normalize_mobile(mobile_number)
        self.mpin = mpin.strip()
        self.totp_secret = totp_secret.strip().replace(" ", "")
        self.login_base_url = login_base_url.rstrip("/")

    def validate_credentials(self) -> None:
        missing = []
        if not self.api_key:
            missing.append("api_key")
        if not self.ucc:
            missing.append("ucc")
        if not self.mobile_number:
            missing.append("mobile_number")
        if not self.mpin:
            missing.append("mpin")
        if not self.totp_secret:
            missing.append("totp_secret")
        if missing:
            raise ValueError(f"Missing Kotak Neo credentials: {', '.join(missing)}")

    def generate_totp(self) -> str:
        if not self.totp_secret:
            raise ValueError("KOTAKNEO_TOTP_SECRET is not configured")
        return pyotp.TOTP(self.totp_secret).now()

    async def _resolve_dynamic_urls(
        self, client: httpx.AsyncClient, data_center: Optional[str]
    ) -> Tuple[Optional[str], Optional[str]]:
        if not data_center:
            return None, None
        is_uat = "d-mis" in self.login_base_url.lower()
        cfg_url = CONFIG_SERVICE_URL_UAT if is_uat else CONFIG_SERVICE_URL_PROD
        env_name = "qa" if is_uat else "prod"
        try:
            resp = await client.get(
                cfg_url,
                params={"appVersion": "3.0.15", "platform": "api", "environment": env_name},
                timeout=5.0,
            )
            if resp.status_code >= 400:
                return None, None
            body = resp.json()
            configs = ((body.get("data") or {}).get("configs") or {}) if isinstance(body, dict) else {}
            source = configs.get(f"{data_center}_broadcast_source")
            if not source:
                return None, None
            sfeed_url = configs.get(f"{data_center}_{source}_broadcast_endpoint")
            order_url = configs.get(f"{data_center}_{source}_interactive_endpoint")
            return (
                str(sfeed_url).strip() if sfeed_url else None,
                str(order_url).strip() if order_url else None,
            )
        except Exception:
            return None, None

    async def create_session(self, client: Optional[httpx.AsyncClient] = None) -> KotakNeoSession:
        self.validate_credentials()
        totp_code = self.generate_totp()

        own_client = client is None
        if own_client:
            client = httpx.AsyncClient(timeout=20.0)

        try:
            step1_headers = {
                "Authorization": self.api_key,
                "neo-fin-key": "neotradeapi",
                "Content-Type": "application/json",
                "accept": "application/json",
            }
            step1_resp = await client.post(
                f"{self.login_base_url}/login/1.0/tradeApiLogin",
                headers=step1_headers,
                json={
                    "mobileNumber": self.mobile_number,
                    "ucc": self.ucc,
                    "totp": totp_code,
                },
            )
            if step1_resp.status_code >= 400:
                raise RuntimeError(
                    f"Kotak Neo tradeApiLogin HTTP {step1_resp.status_code}: {step1_resp.text[:300]}"
                )
            step1_json = step1_resp.json()
            step1_data = step1_json.get("data") if isinstance(step1_json, dict) else None
            if not isinstance(step1_data, dict):
                step1_data = step1_json if isinstance(step1_json, dict) else {}

            view_token = step1_data.get("token")
            view_sid = step1_data.get("sid")
            if not view_token or not view_sid or step1_json.get("stat") == "Not_Ok":
                msg = step1_json.get("emsg") or step1_json.get("message") or "Missing view token/sid"
                raise RuntimeError(f"Kotak Neo tradeApiLogin failed: {msg}")

            step2_headers = {
                "Authorization": self.api_key,
                "neo-fin-key": "neotradeapi",
                "sid": str(view_sid),
                "Auth": str(view_token),
                "Content-Type": "application/json",
                "accept": "application/json",
            }
            step2_resp = await client.post(
                f"{self.login_base_url}/login/1.0/tradeApiValidate",
                headers=step2_headers,
                json={"mpin": self.mpin},
            )
            if step2_resp.status_code >= 400:
                raise RuntimeError(
                    f"Kotak Neo tradeApiValidate HTTP {step2_resp.status_code}: {step2_resp.text[:300]}"
                )
            step2_json = step2_resp.json()
            step2_data = step2_json.get("data") if isinstance(step2_json, dict) else None
            if not isinstance(step2_data, dict):
                step2_data = step2_json if isinstance(step2_json, dict) else {}

            session_token = step2_data.get("token")
            session_sid = step2_data.get("sid") or view_sid
            base_url = str(step2_data.get("baseUrl") or self.login_base_url).rstrip("/")
            greeting_name = str(step2_data.get("greetingName") or "").strip() or None
            data_center = str(step2_data.get("dataCenter") or "").strip() or None
            feed_url = str(step2_data.get("feedUrl") or "").strip() or None
            rt_url = str(step2_data.get("rtUrl") or "").strip() or None
            resolved_ucc = str(step2_data.get("ucc") or self.ucc).strip() or self.ucc
            if not session_token or not session_sid or step2_json.get("stat") == "Not_Ok":
                msg = step2_json.get("emsg") or step2_json.get("message") or "Missing session token"
                raise RuntimeError(f"Kotak Neo tradeApiValidate failed: {msg}")

            sfeed_ws_url, order_ws_url = await self._resolve_dynamic_urls(client, data_center)
            logger.info(
                "Authenticated Kotak Neo session (baseUrl=%s, dataCenter=%s).",
                base_url,
                data_center or "unknown",
            )
            return KotakNeoSession(
                session_token=str(session_token),
                session_sid=str(session_sid),
                base_url=base_url,
                api_key=self.api_key,
                ucc=resolved_ucc,
                greeting_name=greeting_name,
                data_center=data_center,
                feed_url=feed_url,
                rt_url=rt_url,
                sfeed_websocket_url=sfeed_ws_url,
                order_feed_url=order_ws_url,
            )
        finally:
            if own_client:
                await client.aclose()
