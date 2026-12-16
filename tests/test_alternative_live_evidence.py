from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from alternative_live_evidence import feed_observations, join

NY=ZoneInfo("America/New_York")
OPEN=datetime(2026,12,16,9,30,tzinfo=NY)
AT=OPEN+timedelta(minutes=25)


def observations(*, stale=False, partial=False, after_open=False, wrong_venue=False):
    code="DNASMMSI"
    return feed_observations(window="US-open",market="US",
        opens=OPEN+timedelta(minutes=10 if after_open else 0),at=AT,symbols=[code],
        bars={code:{0:{"open":100}}},
        quotes={code:{"bid":98.9,"ask":99,"exchange":"NYS" if wrong_venue else "NAS",
                      "event_time":(AT-timedelta(seconds=11 if stale else 1)).isoformat()}},
        gates={code:{"same_slot_baseline":True,"complete_bars":True,"same_slot_volume":1.72}},
        rejected=set(),incomplete={code} if partial else set(),
        companies={code:{"price_indicators":{"price":98,"data_date":"2026-12-15"}}},
        max_quote_age=10)


def archive(bump=0, marker="2026-12-16"):
    checked=OPEN+timedelta(minutes=-10+bump)
    return (101,dict(market="US",session_date=marker,checked_at=checked.isoformat()),
        dict(preopen_session=marker,buy_evaluation=dict(
            generated_at=(checked-timedelta(seconds=5)).isoformat(),strategy_shadow={"live":False}),
            results=[dict(market="US",symbol=t,preopen_shadow={"alternatives":["early_ma_alignment"]})
                     for t in ("MMSI","FOX")]))


def test_saves_derived_metrics_only_and_distinguishes_unsubscribed():
    observed=observations()
    record=observed["rows"]["DNASMMSI"]
    assert record["same_slot_ratio"]==1.72
    assert record["ask_vs_first_slot_trade_bps"]==-100
    assert record["ask_vs_prior_close_bps"]==102.04
    assert record["spread_bps"]==10.10
    assert not {"bid","ask","price","open","candles"}.intersection(record)
    out=join(observed,[archive()])
    assert out["counts"]=={"book_and_volume":1,"not_in_stream":1}
    assert out["no_orders"] and out["no_telegram"] and out["observation_only"]


def test_missing_mismatched_or_late_inputs_never_look_verified():
    for bad in (archive(20),archive(marker="2026-12-15")):
        assert join(observations(),[bad])["status"]=="same_session_preopen_shadow_missing"
    for sample in (observations(stale=True),observations(partial=True),observations(wrong_venue=True)):
        out=join(sample,[archive()])
        assert out["counts"]=={"partial_or_no_feed":1,"not_in_stream":1}
    assert "ask_vs_first_slot_trade_bps" not in observations(after_open=True)["rows"]["DNASMMSI"]
