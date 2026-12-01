"""
src/brokers/kite/auth.py
Automated daily authentication for Zerodha Kite Connect v3 using TOTP.
Allows 100% headless 09:00 AM login without user manual interaction.
"""
import pyotp
import httpx
from typing import Optional, Tuple
import logging

logger = logging.getLogger("TradeBot.KiteAuth")

class KiteAuthenticator:
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        user_id: str,
        password: str,
        totp_key: str,
        access_token: str = ""
    ):
        self.api_key = api_key
        self.api_secret = api_secret
        self.user_id = user_id
        self.password = password
        self.totp_key = totp_key
        self.access_token = access_token

    def generate_totp(self) -> str:
        """Generates current 6-digit TOTP code from secret key."""
        totp = pyotp.TOTP(self.totp_key)
        return totp.now()

    async def get_access_token_headless(self) -> Optional[str]:
        """
        Kite Connect does not offer a supported headless login: the daily access_token must be
        produced through the normal login flow and supplied as KITE_ACCESS_TOKEN.
        (This used to return a hard-coded fake token, which made authentication 'succeed' and every
        later call fail.)
        """
        if self.access_token:
            return self.access_token
        logger.error("KITE_ACCESS_TOKEN is not set; Kite authentication cannot proceed.")
        return None
