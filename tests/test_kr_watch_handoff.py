from datetime import datetime
from zoneinfo import ZoneInfo

from kr_watch_handoff import allocate, compact, validated


SESSION = "2026-12-17"
PREVIOUS = "2026-12-16"
KST = ZoneInfo("Asia/Seoul")
AT = datetime(2026, 12, 17, 8, 50, tzinfo=KST)


def rows():
    return [{"symbol": f"{x:06d}.KS", "name": str(x), "source": "preopen"} for x in range(7)]


def test_existing_lanes_and_rank_head_keep_priority_and_overflow_rotates():
    base = [f"{x:06d}" for x in range(18, 35)] + ["000000"]
    out, audit = allocate(base, rows(), protected={"000034"})
    assert len(out) == 18 and out[:12] == base[:12]
    assert "000034" in out and "000000" in out
    assert audit["000000"]["status"] == "already_assigned"
    assert audit["000003"]["status"] == "reserved_for_recheck"
    assert audit["000004"]["status"] == "not_assigned"
    _, later = allocate(base, rows(), protected={"000034"}, wave=1)
    assert later["000004"]["status"] == "reserved_for_recheck"
    assert later["000001"]["status"] == "not_assigned"


def test_old_wrong_venue_unverified_after_close_and_future_rows_do_not_carry():
    r = lambda c: dict(symbol=c, market="KR", indicators={"data_date": PREVIOUS})
    watch = lambda c, at: dict(code=c, name="이름", observed_at=at)
    result = compact({
        "results": [r("005930.KS"), r("000660.KS"), r("000660.KQ")],
        "kr_premarket_watch": {"session": "nxt_premarket", "items": [
            watch("005930", "2026-12-17T08:44:00+09:00"),
            watch("000660", "2026-12-17T08:44:00+09:00"),
            watch("000001", "2026-12-17T08:44:00+09:00"),
            watch("005930", "2026-12-17T08:51:00+09:00"),
        ]},
        "after_close_watch": [{"symbol": "005930.KS", "status": "conditional_watch", "buy_eligible": True,
                               "previous_session": PREVIOUS, "target_session": SESSION, "market": "KR"}],
    }, SESSION, PREVIOUS, AT)
    assert result["rows"] == [{"symbol": "005930.KS", "name": "이름", "source": "preopen",
                               "observed_at": "2026-12-17T08:44:00+09:00"}]
    assert len(validated(result, SESSION, PREVIOUS, AT)) == 1
    assert validated(result, "2026-12-18", SESSION, AT) is None
    assert validated(result, SESSION, PREVIOUS, AT.replace(hour=7)) is None


def test_verified_after_close_items_are_rechecked_without_carrying_catalyst_or_price():
    report = {
        "results": [{"market": "KR", "symbol": "005930.KS", "indicators": {"data_date": PREVIOUS}}],
        "after_close_watch": [{"symbol": "005930.KS", "status": "conditional_watch", "buy_eligible": False,
                               "previous_session": PREVIOUS, "target_session": SESSION, "market": "KR",
                               "published_at": "2026-12-16T18:05:00+09:00", "entry": 42}],
    }
    snap = compact(report, SESSION, PREVIOUS, AT, include_preopen=False)
    assert validated(snap, SESSION, PREVIOUS, AT) == [
        {"symbol": "005930.KS", "name": "005930", "source": "after_close"}
    ]
