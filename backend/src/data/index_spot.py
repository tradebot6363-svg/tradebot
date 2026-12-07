"""
src/data/index_spot.py
Spot-index instrument definitions (the 'market open price' the strategy keys off).
Tokens are the broker-published index tokens; they rarely change.
"""
from decimal import Decimal
from typing import Optional
from src.brokers.models import InstrumentInfo

# underlying -> (exchange, tradingsymbol for Kite/paper, angel_symbol, angel_token, kite_token)
_INDEX_TABLE = {
    "NIFTY":      ("NSE", "NIFTY 50",           "Nifty 50",           99926000, 256265),
    "BANKNIFTY":  ("NSE", "NIFTY BANK",         "Nifty Bank",         99926009, 260105),
    "FINNIFTY":   ("NSE", "NIFTY FIN SERVICE",  "Nifty Fin Service",  99926037, 257801),
    "MIDCPNIFTY": ("NSE", "NIFTY MID SELECT",   "NIFTY MID SELECT",   99926074, 288009),
    "SENSEX":     ("BSE", "SENSEX",             "SENSEX",             99919000, 265),
}


def spot_instrument(underlying: str, flavour: str = "angel") -> Optional[InstrumentInfo]:
    row = _INDEX_TABLE.get(underlying.upper())
    if row is None:
        return None
    exchange, kite_symbol, angel_symbol, angel_token, kite_token = row
    symbol, token = (angel_symbol, angel_token) if flavour in ("angel", "kotakneo") else (kite_symbol, kite_token)
    return InstrumentInfo(
        instrument_token=token, exchange_token=token, tradingsymbol=symbol, name=underlying.upper(),
        last_price=Decimal("0"), expiry=None, strike=None, tick_size=Decimal("0.05"), lot_size=1,
        instrument_type="INDEX", segment="INDICES", exchange=exchange,
    )
