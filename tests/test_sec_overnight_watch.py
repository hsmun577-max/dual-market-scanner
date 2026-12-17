from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from sec_overnight_watch import collect, filing_reviews, lines, source_cik

CLOSE = datetime(2026, 12, 16, 21, tzinfo=timezone.utc)
SCAN = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
PREVIOUS, TARGET = "2026-12-16", "2026-12-17"


def row(ticker, cik=None, avg=1e10):
    item = dict(symbol=ticker, name=ticker, market="US", indicators={
        "price": 40., "data_date": PREVIOUS, "average_turnover_20d": avg})
    if cik is not None:
        item["company_analysis"] = {"filings": [{"url": f"https://www.sec.gov/Archives/edgar/data/{cik}"
                                                        "/000032019326000001/primary.htm", "source": "SEC EDGAR"}]}
    return item


def submission(ticker, cik):
    return {"cik": str(cik), "tickers": [ticker], "filings": {"recent": {
        "form": ["8-K", "8-K", "8-K", "8-K", "8-K"],
        "acceptanceDateTime": ["2026-12-17T11:30:00Z", "2026-12-16T21:00:00Z", "2026-12-17T14:00:00Z",
                               "2026-12-17", "2026-12-17T11:00:00Z"],
        "accessionNumber": [f"0000320193-26-00000{i}" for i in range(5)],
        "primaryDocument": ["filing.htm"] * 4 + ["../unrelated.htm"],
        "items": ["1.01,4.02", "2.02", "", "2.02", ""],
    }}}


def ok(payload):
    return Mock(status_code=200, json=Mock(return_value=payload))


def test_acceptance_window_adverse_items_and_identity_never_signal():
    item = row("ACME", 123)
    doc = submission("ACME", 123)
    records = filing_reviews(doc, item, 123, CLOSE, SCAN, TARGET)
    assert len(records) == 1 and records[0]["accepted_at"] != records[0]["observed_at"]
    assert records[0]["adverse_item"] and not records[0]["buy_eligible"]
    assert records[0]["target_session"] == TARGET
    assert "위험 항목" in lines({"sec_overnight_watch": {"records": records}}, "US")[1]
    assert not lines({"sec_overnight_watch": {"records": records}}, "KR")
    with pytest.raises(ValueError, match="identity"):
        filing_reviews(doc, row("WRONG"), 123, CLOSE, SCAN, TARGET)
    doc["filings"]["recent"]["items"].pop()
    with pytest.raises(ValueError, match="Misaligned"):
        filing_reviews(doc, item, 123, CLOSE, SCAN, TARGET)


def test_read_only_fallback_reuses_official_hint_when_directory_times_out():
    import requests
    session = Mock()
    session.get.side_effect = [ok(submission("ACME", 123)), requests.Timeout()]
    report = collect([row("ACME", 123), row("OTHER"), row("ILLIQUID", 124, avg=1)],
                     PREVIOUS, CLOSE, SCAN, TARGET, session=session, wait=lambda _: None, utcnow=lambda: SCAN)
    assert report["planned"] == 2 and report["checked"] == report["filings_found"] == 1
    assert report["directory_status"] == "timeout" and report["counts"]["cik_unverified"] == 1
    assert report["complete_market_coverage"] is False
    assert session.get.call_args_list[0].args[0].endswith("CIK0000000123.json")
    assert all(c.kwargs["allow_redirects"] is False for c in session.get.call_args_list)


def test_fallback_stops_on_denied_or_rate_limited_request():
    for code in (403, 429):
        session = Mock()
        session.get.return_value = Mock(status_code=code)
        report = collect([row("ACME", 123), row("BBB", 124)], PREVIOUS, CLOSE, SCAN, TARGET,
                         session=session, wait=lambda _: None)
        assert session.get.call_count == 1
        assert report["checked"] == 0 and report["records"] == []
        assert report["counts"] == {f"http_{code}": 1, "access_stopped": 1}


def test_directory_supports_dynamic_candidates_without_preexisting_company_analysis():
    session = Mock()
    session.get.side_effect = [ok({"0": {"ticker": "ACME", "cik_str": 123}}), ok(submission("ACME", 123))]
    report = collect([row("ACME"), row("OTHER")], PREVIOUS, CLOSE, SCAN, TARGET, session=session,
                     wait=lambda _: None, utcnow=lambda: SCAN)
    assert report["checked"] == 1 and report["filings_found"] == 1
    assert report["directory_status"] == "ok"


def test_non_sec_prefix_cannot_supply_issuer_hint():
    item = row("ACME", 123)
    item["company_analysis"]["filings"][0]["url"] = item["company_analysis"]["filings"][0]["url"].replace(
        "www.sec.gov", "www.sec.gov.example.org")
    assert source_cik(item) is None


def test_daily_fallback_scans_fresh_issuer_with_unconfirmed_index_without_entering_buy_path(monkeypatch):
    from unittest.mock import patch
    import scanner

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return SCAN.astimezone(tz) if tz else SCAN.replace(tzinfo=None)

    monkeypatch.setattr(scanner, "datetime", Frozen)
    item = dict(row("ACME"), screen_context_unverified=True)
    report = dict(results=[item], sectors=[], full_market_scan=True,
                  price_freshness={"US": {"expected_session": PREVIOUS}})
    result = {"checked": 1, "records": filing_reviews(submission("ACME", 123), item, 123, CLOSE, SCAN, TARGET)}
    with patch("sec_overnight_watch.collect", return_value=result) as fallback, \
         patch("issuer_catalyst_discovery.discover", return_value={"items": [], "coverage": {"globenewswire": "unavailable"}}), \
         patch("kis_intraday.company_context") as context, \
         patch("event_impact_analysis.world_events", return_value=([], [])), \
         patch("economic_graph.load_profiles", return_value={}), \
         patch("sector_catalyst_watch.attach"), patch("scheduled_event_watch.attach"), \
         patch("scanner.quality_watch_research"), patch("mid_term_watch.attach"), \
         patch("nonchart_evidence.attach_candidate_evidence"), patch("nonchart_evidence.attach_supply_lead_watch"), \
         patch("live_quote.attach"):
        scanner.prepare_selected_analysis(report)
    assert fallback.call_args.args == ([item], PREVIOUS, CLOSE, SCAN, TARGET)
    context.assert_not_called()
    assert report["candidate_funnel"]["US"]["entry_research_pool"] == 0
    assert report["sec_overnight_watch"] == result and not report["after_close_watch"]
    assert "preopen_signal" not in item and "company_analysis" not in item
