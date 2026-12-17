from datetime import datetime, timezone
from unittest.mock import Mock

import kis_intraday as k
from company_forecast import financial_period_missing

AT = datetime(2026, 12, 17, 14, 20, tzinfo=timezone.utc)
ACCESSION = "0000045012-26-000074"
LINK = f"https://www.sec.gov/Archives/edgar/data/45012/{ACCESSION.replace('-', '')}/example.htm"


def test_many_recent_forms_do_not_hide_a_known_fiscal_period():
    recent = dict(
        form=["8-K", "8-K", "8-K", "10-Q", "10-Q"],
        acceptanceDateTime=["2026-12-17T14:21:00Z", "2026-12-17T13:00:00Z",
                            "2026-12-16T14:00:00Z", "2026-10-23T14:58:22Z", "2026-07-24T14:59:20Z"],
        accessionNumber=[f"0000045012-26-00007{x}" for x in range(5)],
        primaryDocument=["example.htm"]*5,
        items=["1.03", "4.02", "", "", ""],
        reportDate=["2026-12-17","2026-12-17","2026-12-16","2026-09-30","2026-06-30"],
    )
    filings, risks = k.sec_submission_context(recent,45012,AT)
    assert [x["form"] for x in filings] == ["8-K", "8-K", "10-Q"]
    assert filings[-1]["report_period"] == "2026-09-30"
    assert [r["headline"] for r in risks] == [k.SEC_EVENT_ITEMS["4.02"]]


def test_delayed_filing_with_same_period_does_not_block_an_existing_statement():
    same = dict(form="20-F", accepted_at="2026-05-10T12:00:00Z", report_period="2025-12-31")
    assert not financial_period_missing(dict(quarter="2025-12",filings=[same]))
    assert financial_period_missing(dict(quarter="2025-09",filings=[same]))
    assert financial_period_missing(dict(quarter="2025-12",filings=[dict(same,report_period=None)]))
    assert not financial_period_missing(dict(quarter="2025-12",filings=[dict(same,report_period=None)]),
                                        explicit_only=True)


def test_companyfacts_rechecks_current_looking_statement_and_never_mixes_quarters(monkeypatch):
    snapshot=dict(quarter="2026-06",operating_margin_pct=5,revenue_yoy_pct=11,eps_source="prior",
                  filings=[dict(form="10-Q",accepted_at="2026-10-23T14:58:22Z",report_period="2026-09-30")])
    recover=Mock(side_effect=[
        dict(quarter="2026-06",operating_margin_pct=5),
        dict(quarter="2026-09",operating_margin_pct=7,financial_period_end="2026-09-30"),
    ])
    monkeypatch.setattr(k,"sec_company_financials",recover)
    assert not k.apply_sec_financial_recovery(snapshot,"HAL",AT)
    assert snapshot["sec_recovery_status"] == "latest_report_not_in_companyfacts"
    assert financial_period_missing(snapshot)
    assert k.apply_sec_financial_recovery(snapshot,"HAL",AT)
    assert snapshot["quarter"] == "2026-09"
    assert "eps_source" not in snapshot and "revenue_yoy_pct" not in snapshot
    assert not k.apply_sec_financial_recovery(snapshot,"HAL",AT)
    assert recover.call_count == 2


def test_only_official_issuer_links_and_matched_identity_enable_official_edgar(monkeypatch):
    assert k.sec_index_cik(LINK) == 45012
    assert k.sec_index_cik(LINK.replace("www.sec.gov","www.sec.gov.example.com")) is None
    ticker=Mock(ticker="HAL")
    ticker.get_sec_filings.return_value=[dict(edgarUrl=LINK, type="10-Q",date="2026-12-16")]
    get=Mock()
    get.return_value.json.return_value={"cik":"45012","tickers":["WRONG"]}
    monkeypatch.setattr(k.requests,"get",get)
    filings, risks=k.us_company_filings(ticker,AT)
    assert filings[0]["source"] == "Yahoo Finance SEC index"
    assert not risks and not filings[0].get("report_period")
    get.assert_called_once()
