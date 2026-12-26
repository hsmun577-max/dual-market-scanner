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


def supply_fixture():
    """No real ticker is privileged: all rows use the same prior-session evidence."""
    from copy import deepcopy
    values = dict(data_date=PREVIOUS, price=10000, volume=1000000, volume_ratio=.8,
                  average_turnover_20d=9_000_000_000, ma20=9500, ma60=10500,
                  return_5d=.05, return_20d=.1, relative_strength=.08, obv_rising=True,
                  breakdown=False, overheated=False,
                  swing_base=dict(kind="compression", support=9700, pivot=11000))
    result, watch = [], []
    for i in range(6):
        symbol = f"{100+i:06d}.KS"
        result.append(dict(market="KR", symbol=symbol, name=f"종목{i}", asset_type="stock", indicators=deepcopy(values)))
        watch.append(dict(symbol=symbol, market="KR", status="qualified", disclosure_status="measured",
                          reference_session=PREVIOUS, last_session=PREVIOUS, sessions=5,
                          buy_days=4, intensity_pct=5.0+i, net_value=1e9*(6-i)))
    return dict(results=result, supply_lead_watch_at=AT.isoformat(),
                supply_lead_watch=dict(market="KR", items=watch))


def test_supply_leads_before_alignment_or_volume_spike_are_carried_without_buy_plan():
    from kr_watch_handoff import supply_lead_lines
    report = supply_fixture()
    snapshot = compact(report, SESSION, PREVIOUS, AT)
    assert [r["symbol"] for r in snapshot["rows"]] == ["000100.KS", "000101.KS", "000102.KS"]
    assert all(r["source"] == "supply_lead" for r in validated(snapshot, SESSION, PREVIOUS, AT))
    assert all(set(r) == {"symbol", "source", "name", "observed_at"} for r in snapshot["rows"])
    assert all("preopen_signal" not in r for r in report["results"])
    assert "매수 신호 아님" in supply_lead_lines(snapshot)[0]
    assert "종목0" in supply_lead_lines(snapshot)[1]


def test_supply_lead_rejects_stale_missing_risky_or_already_overheated_observations():
    report = supply_fixture()
    watch = report["supply_lead_watch"]["items"]
    watch[0]["last_session"] = "2026-12-15"
    watch[1]["disclosure_status"] = "unavailable"
    report["results"][2]["indicators"]["overheated"] = True
    report["results"][3]["indicators"]["average_turnover_20d"] = 3_999_999_999
    report["results"][4]["asset_type"] = "etf"
    assert [r["symbol"] for r in compact(report, SESSION, PREVIOUS, AT)["rows"]] == ["000105.KS"]
    report["supply_lead_watch_at"] = AT.replace(minute=51).isoformat()
    assert compact(report, SESSION, PREVIOUS, AT)["rows"] == []


def test_supply_lane_gets_fresh_slot_without_increasing_stream_budget_or_displacing_rank_head():
    supply = validated(compact(supply_fixture(), SESSION, PREVIOUS, AT), SESSION, PREVIOUS, AT)
    base = [f"{x:06d}" for x in range(200, 218)]
    original = rows()
    chosen, audit = allocate(base, original + supply)
    assert len(chosen) == 18 and chosen[:12] == base[:12]
    assert chosen[-3:] == ["000100", "000000", "000001"]
    assert audit["000100"]["status"] == "reserved_for_recheck"
    assert audit["000101"]["status"] == "not_assigned"
    from kr_watch_handoff import prioritize
    progress = (AT, {"000100.KS": ("reserved_for_recheck", "no_confirmed_breakout", AT)})
    chosen, _ = allocate(base, prioritize(original + supply, progress))
    assert "000101" in chosen and "000100" not in chosen


def test_preopen_message_shows_names_as_observations_not_buys():
    from scanner import brief_preopen_message
    report = supply_fixture()
    report["kr_watch_handoff"] = compact(report, SESSION, PREVIOUS, AT)
    report["preopen_session"] = SESSION
    message = brief_preopen_message(report, "KR")
    assert "상승 전 수급 선행 재판정" in message
    for i in range(3):
        assert f"종목{i}" in message and f"00010{i}" in message
    assert "상승 전 수급 선행 재판정" not in brief_preopen_message(report, "US")


def test_quiet_daily_turnover_is_observed_without_relaxing_entry_liquidity():
    from candidate_selection import liquidity_rejection_reason, observation_liquidity_rejection_reason
    from nonchart_evidence import supply_lead_pool
    from kis_intraday import OBSERVATION_STATUSES
    report = supply_fixture()
    quiet = report["results"][0]
    quiet["indicators"]["volume"] = 300000  # 30억 vs actual 90억 average.
    assert liquidity_rejection_reason(quiet, "KR") == "insufficient_liquidity"
    assert observation_liquidity_rejection_reason(quiet, "KR") is None
    assert quiet in supply_lead_pool(report)
    snapshot = compact(report, SESSION, PREVIOUS, AT)
    assert snapshot["rows"][0]["source"] == "supply_lead_quiet"
    assert "supply_lead_quiet" in OBSERVATION_STATUSES
    quiet["indicators"].pop("average_turnover_20d")
    assert observation_liquidity_rejection_reason(quiet, "KR") == "insufficient_liquidity"
    assert quiet not in supply_lead_pool(report)


def test_fresh_measured_supply_with_positive_filing_can_be_observed_before_obv():
    report = supply_fixture()
    report["results"][0]["indicators"].update(obv_rising=False, relative_strength=-.01)
    report["supply_lead_watch"]["items"][0]["catalyst"] = dict(
        kind="contract", published_at="2026-12-16T17:00:00+09:00")
    assert compact(report, SESSION, PREVIOUS, AT)["rows"][0]["symbol"] == "000100.KS"
    report["supply_lead_watch"]["items"][0]["catalyst"]["published_at"] = "2026-12-17T08:51:00+09:00"
    assert "000100.KS" not in [x["symbol"] for x in compact(report, SESSION, PREVIOUS, AT)["rows"]]


def test_independent_institutional_theme_research_reaches_handoff_and_rejects_stale():
    report = supply_fixture()
    report["company_analysis_at"] = AT.isoformat()
    report["theme_research_priority"] = {"KR": [
        dict(symbol="000105.KS", market="KR", session=PREVIOUS, institutional_buy=True,
             buying_peers=["peer"], outperformers=3, turnover_multiple=1.3, market_excess_pct=1.5)]}
    snapshot = compact(report, SESSION, PREVIOUS, AT)
    assert snapshot["rows"][-1]["symbol"] == "000105.KS"
    assert snapshot["rows"][-1]["source"] == "theme_lead"
    assert validated(snapshot, SESSION, PREVIOUS, AT)[-1]["source"] == "theme_lead"
    report["theme_research_priority"]["KR"][0]["session"] = "2026-12-15"
    assert len(compact(report, SESSION, PREVIOUS, AT)["rows"]) == 3


def test_quiet_lead_live_missing_quote_or_volume_is_not_counted_as_observed():
    from kr_watch_handoff import quiet_lead_recheck
    gates = dict(complete_bars=True, quote_age_ok=True, spread_ok=True, same_slot_baseline=True)
    assert quiet_lead_recheck(gates) == "observed"
    assert quiet_lead_recheck(gates, subscribed=False) == "subscription_failed"
    assert quiet_lead_recheck(dict(gates, complete_bars=False)) == "missing_bars"
    assert quiet_lead_recheck(dict(gates, quote_age_ok=False, spread_ok=None)) == "missing_quote"
    assert quiet_lead_recheck(dict(gates, quote_age_ok=False)) == "stale_quote"
    assert quiet_lead_recheck(dict(gates, same_slot_baseline=False)) == "historical_volume_unverified"


def test_local_backup_works_without_network_and_does_not_use_future_reports():
    from kr_watch_handoff import add_local_backup
    report = supply_fixture()
    report["generated_at"] = AT.isoformat()
    handoff = [dict(symbol="000100.KS", source="preopen", name="기존")]
    merged, usable = add_local_backup(handoff, report, SESSION, PREVIOUS, AT)
    assert usable and [r["symbol"] for r in merged] == ["000100.KS", "000101.KS", "000102.KS"]
    assert merged[0]["source"] == "preopen"
    report["generated_at"] = AT.replace(minute=51).isoformat()
    assert add_local_backup(handoff, report, SESSION, PREVIOUS, AT) == (handoff, False)


def test_corrected_contract_alone_does_not_bypass_compression_in_supply_handoff():
    report = supply_fixture()
    report["results"][0]["indicators"]["swing_base"] = {}
    item = report["supply_lead_watch"]["items"][0]
    item["catalyst"] = dict(kind="contract", title="[기재정정]단일판매ㆍ공급계약체결",
                            published_at=AT.isoformat())
    assert "000100.KS" not in [r["symbol"] for r in compact(report, SESSION, PREVIOUS, AT)["rows"]]
    item["catalyst"]["title"] = "단일판매ㆍ공급계약체결"
    assert "000100.KS" in [r["symbol"] for r in compact(report, SESSION, PREVIOUS, AT)["rows"]]
