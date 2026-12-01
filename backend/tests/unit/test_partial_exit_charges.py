from decimal import Decimal

from config.settings import PaperEngineConfig
from src.core.charges import partial_exit_charges


def test_partial_exit_allocates_entry_brokerage_and_charges_exit_order_once():
    cfg = PaperEngineConfig()
    first = partial_exit_charges(Decimal("100"), Decimal("110"), 10, 20, cfg, True)
    second = partial_exit_charges(Decimal("100"), Decimal("112"), 10, 20, cfg, False)

    # The entry-side brokerage is split over the original 20 units, while exit
    # brokerage is charged only on the first observed fill of this exit order.
    assert first.brokerage == Decimal("30.00")
    assert second.brokerage == Decimal("10.00")
    assert first.stt > 0
    assert second.stt > 0
