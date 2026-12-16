from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from after_close_watch import attest, seeds, window

CLOSE = datetime(2026, 12, 15, 21, tzinfo=timezone.utc)
AT = CLOSE + timedelta(hours=5)
PREVIOUS = "2026-12-15"


def row(turnover=10**10):
    return dict(market="US", symbol="ACME", name="Acme", indicators={
        "data_date":PREVIOUS, "price":20, "volume":1, "volume_ratio":.05,
        "average_turnover_20d":turnover}, company_analysis={})


def test_after_close_lane_reserves_despite_low_prior_volume_but_not_low_average():
    item = row()
    event = dict(source="globenewswire",market="US",symbol="ACME",url="https://example.org/filing",
                 available_at=(CLOSE+timedelta(hours=1)).isoformat())
    assert window("US",PREVIOUS,AT) == (CLOSE,"2026-12-16")
    assert seeds([item],[event],"US",PREVIOUS,CLOSE,AT) == [(item,[event])]
    assert not seeds([row(1)],[event],"US",PREVIOUS,CLOSE,AT)
    assert not seeds([item],[dict(event,available_at=CLOSE.isoformat())],"US",PREVIOUS,CLOSE,AT)
    assert not seeds([item],[dict(event,source="dart")],"US",PREVIOUS,CLOSE,AT)
    assert attest(item,[event],"US",PREVIOUS,CLOSE,"2026-12-16",AT) is None
    proof = dict(eligible=True, source=event["url"], summary="Verified", observed_at=event["available_at"])
    with patch("after_close_watch.confirmed_catalyst",return_value=proof):
        watch = attest(item,[event],"US",PREVIOUS,CLOSE,"2026-12-16",AT)
    assert watch["status"] == "conditional_watch" and watch["buy_eligible"] is False
