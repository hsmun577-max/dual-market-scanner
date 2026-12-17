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


def test_recheck_uses_real_outcome_and_gives_unassigned_names_first_shot():
    from kr_watch_handoff import prioritize, read_progress

    opens = AT.replace(hour=9, minute=0)
    decision = opens.replace(minute=25)
    later = decision.replace(hour=10)
    source_rows = rows()
    prior = {
        "session": SESSION,
        "scheduled_at": opens.isoformat(),
        "decision_at": decision.isoformat(),
        "watch": {
            "000000": dict(source_rows[0], status="already_assigned", outcome="buy_signal"),
            "000001": dict(source_rows[1], status="reserved_for_recheck", outcome="no_confirmed_breakout"),
            "000002": dict(source_rows[2], status="not_assigned", outcome="not_evaluated"),
            "000003": dict(source_rows[3], status="already_assigned", outcome="stale_quote"),
        }
    }
    base = [f"{x:06d}" for x in range(100, 118)]
    progress = read_progress(prior, SESSION, later)
    chosen, audit = allocate(base, prioritize(source_rows, progress))
    assert chosen[:12] == base[:12]
    assert chosen[-3:] == ["000002", "000004", "000005"]
    assert audit["000001"]["previous_outcome"] == "no_confirmed_breakout"
    assert audit["000003"]["previous_decision_at"] == decision.isoformat()
    assert audit["000000"]["status"] == "not_assigned"
    assert read_progress({**prior, "decision_at": None}, SESSION, later) is None
    assert read_progress(prior, SESSION, decision) is None
    assert read_progress({**prior, "session": PREVIOUS}, SESSION, later) is None


def test_artifact_fetch_ignores_prep_only_and_non_krx(monkeypatch):
    import json
    import kr_watch_handoff as handoff

    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GH_TOKEN", "unit-test")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    calls = []
    runs = [
        dict(databaseId=i, displayTitle=f"Korea intraday {slot}", status="completed",
             createdAt="2026-12-17T07:20:00+09:00")
        for i, slot in [(7, "KRX"), (6, "NXT"), (5, "KRX-leaders"), (4, "KRX")]
    ]

    def fake_run(args, **kw):
        from pathlib import Path
        if args[2] == "list":
            assert args[args.index("--branch") + 1] == "main"
            return json.dumps(runs).encode()
        runid = args[3]
        calls.append(runid)
        path = Path(args[args.index("--dir") + 1])
        path.mkdir()
        snapshot = {
            "session": SESSION, "scheduled_at": "2026-12-17T09:00:00+09:00",
            "decision_at": "2026-12-17T09:25:00+09:00" if runid == "4" else None,
            "watch": {"000000": dict(rows()[0], status="already_assigned", outcome="no_confirmed_breakout")},
        }
        (path / "KRX-watch-recheck.json").write_text(json.dumps(snapshot))
        return b""

    monkeypatch.setattr(handoff.subprocess, "check_output", fake_run)
    decision, prior = handoff.fetch_progress(SESSION, AT.replace(hour=13))
    assert calls == ["5", "4"]
    assert decision.minute == 25
    assert prior["000000.KS"] == ("already_assigned", "no_confirmed_breakout", decision)



def test_published_but_unassigned_row_preserves_last_genuine_review_and_can_retry():
    from kr_watch_handoff import prioritize, read_progress

    opens = AT.replace(hour=10, minute=5)
    earlier = opens.replace(hour=9, minute=25)
    decision = opens.replace(minute=30)
    artifact = dict(session=SESSION, scheduled_at=opens.isoformat(), decision_at=decision.isoformat(),
                    watch={
                        "000000": dict(rows()[0], status="not_assigned", outcome="not_evaluated",
                                       previous_decision_at=earlier.isoformat(), previous_assignment="already_assigned",
                                       previous_outcome="buy_signal"),
                        "000001": dict(rows()[1], status="not_assigned", outcome="not_evaluated",
                                       previous_decision_at=earlier.isoformat(), previous_assignment="already_assigned",
                                       previous_outcome="missing_quote"),
                        "000002": dict(rows()[2], status="reserved_for_recheck", outcome="no_confirmed_breakout"),
                        "000003": dict(rows()[3], status="not_assigned", outcome="not_evaluated"),
                    })
    progress = read_progress(artifact, SESSION, decision.replace(hour=13))
    assert progress[1]["000000.KS"] == ("already_assigned", "buy_signal", earlier)
    assert [x["symbol"] for x in prioritize(rows()[:4], progress)] == [
        "000003.KS", "000001.KS", "000000.KS", "000002.KS"
    ]
