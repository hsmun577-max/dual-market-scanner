from datetime import datetime, timedelta
from unittest.mock import Mock

import requests
from live_quote import NY
from us_overflow_watch import audit, sample

AT = datetime(2026,12,16,10,28,tzinfo=NY)
REGULAR = lambda *_: "open"


def packet():
    rows = [dict(venue=v,symbol=f"T{i:02d}",gain=2) for v,s in
            (("NAS",0),("NYS",25),("AMS",50)) for i in range(s,s+25)]
    return dict(rows=rows,stream_ids=["DNAST00"],completed_at=(AT-timedelta(hours=1)).isoformat())


def test_rotates_venues_and_never_requeries_existing_subscription():
    p=packet()
    n, first=sample(p["rows"],p["stream_ids"],AT.date(),"US-open")
    _, second=sample(p["rows"],p["stream_ids"],AT.date()+timedelta(days=1),"US-open")
    assert n==74 and len(first)==12
    assert all(x[0]!="DNAST00" for x in first+second)
    assert len({x[0][1:4] for x in first[:3]})==3
    assert not (set(first)&set(second))


def test_only_timestamped_matching_books_and_no_raw_prices_in_report():
    q=Mock(side_effect=[dict(bid=99.9,ask=100,exchange="NYS",event_time=AT.isoformat()),
                        dict(bid=99.9,ask=100,exchange="NYS",event_time=AT.isoformat())]+[None]*10)
    out=audit(packet(),"US-open",clock=lambda:AT,load_client=object,
              quote=q,wait=lambda _:None,state=REGULAR)
    assert out["attempted"]==12 and out["fresh"]==1 and out["not_sampled"]==62
    assert out["rows"][0]["status"]=="empty_stale_or_wrong_venue"
    assert out["rows"][1]["status"]=="fresh_tight_book"
    assert out["no_telegram"] and out["no_subscriptions"] and out["observation_only"]
    assert set(out["rows"][1])=={"code","original_rank","status"}


def test_stale_or_wrong_session_never_calls_broker_and_errors_are_bounded():
    q=Mock(side_effect=requests.Timeout)
    p=packet()
    loader=Mock()
    out=audit(p,"US-late",clock=lambda:AT,load_client=loader,quote=q,wait=lambda _:None,state=REGULAR)
    assert out["status"]=="outside_matching_session"
    out=audit(dict(p,completed_at=(AT-timedelta(hours=2)).isoformat()),"US-open",
              clock=lambda:AT,load_client=loader,quote=q,wait=lambda _:None,state=REGULAR)
    assert out["status"]=="rank_snapshot_missing_or_stale"
    loader.assert_not_called()
    q.assert_not_called()
    out=audit(p,"US-open",clock=lambda:AT,load_client=loader,quote=q,wait=lambda _:None,state=REGULAR)
    assert out["attempted"]==2 and out["outcomes"]=={"provider_error":2}
