import asyncio
from decimal import Decimal
from types import SimpleNamespace

from src.engine.trading_engine import TradingEngine


def test_missing_fill_price_does_not_fabricate_position():
    async def run():
        engine = TradingEngine.__new__(TradingEngine)
        engine.ctx = SimpleNamespace(untracked_position=False)
        engine._manual_entry_lock = False
        engine._uncertain_positions = set()
        events = []
        engine._log = lambda *args: events.append(args)
        pending = SimpleNamespace(instrument=SimpleNamespace(tradingsymbol="NIFTYCE"), qty=65,
                                  trigger_ltp=Decimal("100"))
        await engine._open_position(None, None, pending, None, 65)
        assert engine._manual_entry_lock and engine.ctx.untracked_position
        assert engine._reconciliation_status == "FILL_DETAILS_UNKNOWN"
        assert events[0][2] == "FILL_DETAILS_UNKNOWN"
    asyncio.run(run())
