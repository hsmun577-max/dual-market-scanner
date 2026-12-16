from datetime import datetime, timezone
from same_session_screen import recover

NOW = datetime(2026,12,16,13,tzinfo=timezone.utc)
PREVIOUS = "2026-12-15"


def test_recovers_same_session_indicators_only_not_old_news_or_signals():
    row = dict(market="US", symbol="X", data_checked_at="2026-12-15T21:01:00+00:00",
               indicators={"price":10,"data_date":PREVIOUS,"market_lag_sessions":0},
               preopen_signal={"old":1},company_analysis={"old":1})
    archive = dict(full_market_scan=True,generated_at="2026-12-15T21:10:00+00:00",
                   price_freshness={"US":{"expected_session":PREVIOUS}},results=[row])
    result = recover([archive],"US",PREVIOUS,NOW,["X","Y"])
    assert result["X"]["price_source"] == "same_session_screen_reuse"
    assert "preopen_signal" not in result["X"] and "company_analysis" not in result["X"]
    assert not recover([dict(archive,generated_at="2026-12-16T15:00:00+00:00")],"US",PREVIOUS,NOW,["X"])
    assert not recover([dict(archive,results=[dict(row,data_checked_at="2026-12-15T20:59:00+00:00")])],
                       "US",PREVIOUS,NOW,["X"])


def test_index_date_lag_keeps_dated_price_but_never_certifies_relative_strength():
    row = dict(market="US", symbol="X", data_checked_at="2026-12-15T21:01:00+00:00",
               indicators={"price":10,"data_date":PREVIOUS,"market_lag_sessions":1,
                           "market_ma20_date":"2026-12-14","relative_strength":.3})
    archive = dict(full_market_scan=True,generated_at="2026-12-15T21:10:00+00:00",
                   price_freshness={"US":{"expected_session":PREVIOUS}},results=[row])
    result = recover([archive],"US",PREVIOUS,NOW,["X"])["X"]
    assert result["indicators"]["price"] == 10 and result["screen_context_unverified"]
    assert result["indicators"]["relative_strength"] is None
