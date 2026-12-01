# Angel One account connection setup

## Credentials to configure locally
Copy `.env.example` to `.env` in the project root and set:
- `BROKER_TYPE=ANGELONE`
- `TRADE_MODE=PAPER`
- `ANGELONE_API_KEY`
- `ANGELONE_CLIENT_ID`
- `ANGELONE_PASSWORD` (Angel One MPIN/password as required by SmartAPI)
- `ANGELONE_TOTP_SECRET` (Base32 TOTP secret from enrollment; not the changing six-digit OTP)

Never paste credentials into chat or commit `.env`. Restart the backend after changing `.env`.

## Read-only connection check
Start the backend and open `http://127.0.0.1:8000/docs`.
- `GET /api/broker/status` reports whether required fields are configured. It never returns their values.
- `POST /api/broker/test-connection` attempts SmartAPI authentication and a read-only NIFTY quote request. It never submits an order.

A successful connection check does not prove continuous streaming, order placement, fills, stop-loss protection, or production readiness. The engine in this build still uses periodic REST quote polling. Keep PAPER mode until a separate end-to-end broker market-data and paper-execution validation is completed.

## Common failures
- `Invalid TOTP`: use the Base32 secret, synchronize phone/device time, and ensure TOTP is enabled.
- `Invalid API key/client`: check the API app and Client ID.
- `IP not whitelisted / static IP`: check current SmartAPI app/network requirements with Angel One.
- Auth succeeds but quote fails: verify market hours, NIFTY instrument mapping and market-data permissions.
