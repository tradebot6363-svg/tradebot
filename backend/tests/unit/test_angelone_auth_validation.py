import pytest
from src.brokers.angelone.auth import AngelOneAuthenticator


def test_missing_angelone_credentials_are_reported_by_setting_name():
    auth = AngelOneAuthenticator("", "", "", "")
    with pytest.raises(ValueError, match="ANGELONE_API_KEY"):
        auth.validate_credentials()


def test_totp_secret_must_be_base32_not_six_digit_code():
    auth = AngelOneAuthenticator("api", "client", "1234", "123456")
    with pytest.raises(ValueError, match="Base32 secret"):
        auth.validate_credentials()
