"""
src/brokers/kotakneo/auth.py
Automated authentication for Kotak Neo Trade API v2:
  1. POST /login/1.0/tradeApiLogin    (UCC + mobile number + TOTP)
  2. POST /login/1.0/tradeApiValidate (MPIN -> final session token, sid, baseUrl)
"""
from dataclasses import dataclass
import logging
from typing import Optional

import httpx
import pyotp

logger = logging.getLogger("TradeBot.KotakNeoAuth")

DEFAULT_LOGIN_BASE_URL = "https://mis.kotaksecurities.com"


@dataclass(frozen=True)
class KotakNeoSession:
    session_token: str
    session_sid: str
    base_url: str
    api_key: str
    ucc: str
    greeting_name: Optional[str] = None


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
            if not session_token or not session_sid or step2_json.get("stat") == "Not_Ok":
                msg = step2_json.get("emsg") or step2_json.get("message") or "Missing session token"
                raise RuntimeError(f"Kotak Neo tradeApiValidate failed: {msg}")

            logger.info("Authenticated Kotak Neo session (baseUrl=%s).", base_url)
            return KotakNeoSession(
                session_token=str(session_token),
                session_sid=str(session_sid),
                base_url=base_url,
                api_key=self.api_key,
                ucc=self.ucc,
                greeting_name=greeting_name,
            )
        finally:
            if own_client:
                await client.aclose()
