from datetime import datetime, timedelta, timezone

from src.api.routes.orders import _order_time_ist


def test_order_submission_time_is_shown_in_ist():
    assert _order_time_ist(datetime(2026, 12, 8, 7, 0, 3, tzinfo=timezone.utc)) == "12:30:03"
    assert _order_time_ist(datetime(2026, 12, 8, 7, 0, 3)) == "12:30:03"
    assert _order_time_ist(datetime(2026, 12, 8, 12, 30, 3, tzinfo=timezone(timedelta(hours=5, minutes=30)))) == "12:30:03"
    assert _order_time_ist(None) == ""
