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
    event = dict(source="globenewswire",market="US",symbol="ACME",url="https://www.globenewswire.com/filing",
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


def test_feed_body_confirmation_is_bounded_and_does_not_leak_to_shared_company():
    from after_close_watch import read_seed_bodies

    item = dict(row(), market="KR", symbol="000001.KS", name="가나다")
    item["indicators"]["price"] = 10000
    url = "https://www.thebionews.net/news/contract"
    evt = dict(source="thebionews", market="KR", symbol=item["symbol"], url=url,
               available_at=(CLOSE + timedelta(hours=1)).isoformat(),
               headline="가나다, 500억원 공급계약 체결")
    at_order = seeds([item], [evt, dict(evt, url="https://example.org/third-party")],
                     "KR", PREVIOUS, CLOSE, AT)
    assert at_order == [(item, [evt])]
    with patch("event_impact_analysis._read_article_text", return_value=("short", "public_body")) as read:
        statuses = read_seed_bodies(at_order)
        read.assert_called_once_with(url, domains=("www.thebionews.net", "thebionews.net"))
    assert statuses == {url: "body_too_short"}
    assert attest(item, [evt], "KR", PREVIOUS, CLOSE, "2026-12-16", AT, body_checks=statuses) is None

    with patch("event_impact_analysis._read_article_text", return_value=("가나다는 500억원 공급계약을 체결했다. " * 40, "public_body")):
        statuses = read_seed_bodies(at_order)
    watch = attest(item, [evt], "KR", PREVIOUS, CLOSE, "2026-12-16", AT, body_checks=statuses)
    assert watch["status"] == "conditional_watch"
    assert not watch["buy_eligible"]
    assert item["company_analysis"] == {}
    assert attest(dict(item, nonchart_risk={"kind": "dilution"}), [evt], "KR", PREVIOUS, CLOSE,
                  "2026-12-16", AT, body_checks=statuses) is None


def test_missing_indicators_do_not_abort_overnight_seed_discovery():
    item = row()
    item["indicators"] = {"data_date": PREVIOUS, "volume_ratio": 1.2}
    assert seeds([item], [], "US", PREVIOUS, CLOSE, AT) == []


def test_full_scan_sends_low_volume_new_catalyst_to_handoff_not_entry(monkeypatch):
    import scanner
    from kr_watch_handoff import compact

    actual_at = datetime(2026, 12, 17, 11, tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return actual_at.astimezone(tz) if tz else actual_at.replace(tzinfo=None)

    monkeypatch.setattr(scanner, "datetime", Frozen)
    monkeypatch.delenv("SCANNER_CANDIDATE_BUDGET_SHADOW", raising=False)
    ticker, prior, nxt = "012300.KS", "2026-12-17", "2026-12-18"
    item = dict(market="KR", symbol=ticker, name="가나다", indicators={
        # No MA/relative strength; 0.05x previous volume.
        "data_date": prior, "price": 10000, "volume": 1, "volume_ratio": .05,
        "average_turnover_20d": 7e9}, signal={"score": 1})
    url = "https://www.thebionews.net/news/signed-contract"
    event = dict(symbol=ticker, market="KR", available_at="2026-12-17T09:00:00+00:00",
                 source="thebionews", headline="가나다, 500억원 공급계약 체결", url=url)
    report = dict(results=[item], sectors=[], full_market_scan=True,
                  generated_at=actual_at.isoformat(), price_freshness={"KR": {"expected_session": prior}})
    with patch("issuer_catalyst_discovery.discover", return_value={"items": [], "timed_news": [event]}), \
         patch("event_impact_analysis._read_article_text", return_value=("가나다 500억 계약 체결. " * 50, "public_body")), \
         patch("kis_intraday.company_context", return_value=({"012300": {}}, [])) as context, \
         patch("event_impact_analysis.world_events", return_value=([], [])), \
         patch("economic_graph.load_profiles", return_value={}), \
         patch("sector_catalyst_watch.attach"), patch("scheduled_event_watch.attach"), \
         patch("scanner.quality_watch_research"), patch("mid_term_watch.attach"), \
         patch("nonchart_evidence.attach_candidate_evidence"), patch("nonchart_evidence.attach_supply_lead_watch"), \
         patch("issuer_surge_watch.attach"), \
         patch("thematic_evidence.collect", return_value={"requested":0,"checked":0,"verified":[],"unavailable":0}), \
         patch("live_quote.attach"), patch("supply_flow.evidence_for", return_value={}), \
         patch("issuer_consensus.consensus_for", return_value={}):
        scanner.prepare_selected_analysis(report)
        assert context.call_args.args[1] == ["012300"]
        assert report["candidate_funnel"]["KR"]["after_close_watch_audit"] == {
            "seeded": 1, "body_status": {"public_body": 1}, "confirmed": 1}
        first = report["after_close_watch"][0].copy()
        actual_at += timedelta(hours=12)
        # The official publisher feed is missing during the next preopen pass.
        with patch("issuer_catalyst_discovery.discover", return_value={"items": [], "timed_news": [], "coverage": {}}):
            scanner.prepare_selected_analysis(report)
            assert context.call_args.args[1] == ["012300"]
            assert report["candidate_funnel"]["KR"]["after_close_watch_audit"]["retained"] == 1
            assert report["after_close_watch"][0]["published_at"] == first["published_at"]
            assert report["after_close_watch"][0]["verified_at"] == first["verified_at"]
            assert "이전 확인 근거" in scanner.brief_preopen_message(report, "KR")
            snap = {**report, "after_close_watch": list(report["after_close_watch"])}
            with patch("nonchart_evidence.attach_candidate_evidence", side_effect=lambda *_: item.update(
                    nonchart_risk={"kind":"dilution"})):
                scanner.prepare_selected_analysis(report)
                assert report["after_close_watch"] == []
                assert report["candidate_funnel"]["KR"]["after_close_watch_audit"]["later_risk_block"] == 1
            report = snap
    assert context.call_args.args[1] == ["012300"]
    assert item["after_close_research_only"] and not item.get("preopen_signal")
    assert report["after_close_watch"][0]["buy_eligible"] is False
    preopen = datetime(2026, 12, 17, 23, 50, tzinfo=timezone.utc)
    assert compact(report, nxt, prior, preopen)["rows"][0]["symbol"] == ticker


def test_carry_provenance_stays_within_same_window_and_exact_source():
    from after_close_watch import prior_observations

    target = "2026-12-16"
    src = "https://www.globenewswire.com/news/company"
    published = CLOSE + timedelta(hours=1)
    base = dict(market="US", symbol="ACME", source=src, summary="Contract",
                published_at=published.isoformat(), verified_at=(published+timedelta(minutes=5)).isoformat(),
                previous_session=PREVIOUS, target_session=target, status="conditional_watch",
                buy_eligible=False)

    def read(obs):
        return prior_observations([row()], [obs], "US", PREVIOUS, CLOSE, target, AT,
                                  generated_at=(published+timedelta(minutes=6)).isoformat())
    assert read(base)["ACME"][1]["retained"]
    assert not read(dict(base,target_session="2026-12-17"))
    assert not read(dict(base,verified_at=(AT+timedelta(seconds=1)).isoformat()))
    assert not read(dict(base,source="https://www.globenewswire.com.example.org/news/company"))
    assert not read(dict(base,source="https://www.sec.gov/careers"))
    assert not read(dict(base,buy_eligible=True))
