from datetime import date
from unittest.mock import Mock

import scanner
from sec_financials import financials


def test_latest_sec_revenue_concept_and_filed_q4():
    def fact(start, end, filed, form, accn, val):
        return dict(start=start,end=end,filed=filed,form=form,accn=accn,val=val)

    old = fact("2022-07-01", "2022-09-30", "2022-10-30", "10-Q", "old", 80)
    nine = fact("2026-01-01", "2026-09-30", "2026-10-29", "10-Q", "nine", 90)
    annual = fact("2026-01-01", "2026-12-31", "2027-02-01", "10-K", "annual", 130)
    q3 = fact("2026-07-01", "2026-09-30", "2026-10-29", "10-Q", "nine", 30)
    doc = {"facts":{"us-gaap":{
         "Revenues":{"units":{"USD":[old]}},
         "SalesRevenueNet":{"units":{"USD":[nine, annual, q3]}},
         "OperatingIncomeLoss":{"units":{"USD":[dict(r,val=r["val"]/5) for r in (old,nine,annual,q3)]}},
    }}}
    assert financials(doc, date(2027,1,31))["quarter"] == "2026-09"
    q4 = financials(doc, date(2027,2,1))
    assert q4["quarter"] == "2026-12"
    assert q4["revenue_amount"] == 40 and q4["operating_margin_pct"] == 20
    assert q4["financial_period_accessions"] == ["annual", "nine"]
    doc["facts"]["us-gaap"]["OperatingIncomeLoss"]["units"]["USD"][1]["accn"] = "different"
    assert financials(doc, date(2027,2,1))["quarter"] == "2026-09"


def test_brief_report_does_not_sell_simulation_or_equate_missing_with_zero():
    report = dict(
        preopen_session="2026-12-17",
        buy_evaluation=dict(decision_completed=27, data_excluded=26, previous_session="2026-12-16",
                            counts=dict(analysis_incomplete=22, analysis_stale_or_missing=3,
                                        inverse_underlying_unverified=1)),
        theme_sectors=[dict(market="US", data_date="2026-12-16", mode="previous",
                            rows=[dict(name="반도체", return_pct=4.0)])],
        results=[dict(symbol="CGNX", market="US", preopen_signal=dict(status="conditional_buy", track="rebound"))],
        premarket_watch=dict(checked_at="2026-12-17T09:19:00-05:00",
                             items=[dict(symbol="ARM", session="premarket", move_pct=8,
                                         as_of="2026-12-17T09:10:00-05:00"),
                                    dict(symbol="NVDA", session="premarket", move_pct=6,
                                         as_of="2026-12-16T09:10:00-05:00")]),
    )
    text = scanner.brief_preopen_message(report,"US")
    assert "직전 정규장 강세 테마" in text and "반도체 +4.00%" in text
    assert "오늘 강세 테마" not in text and "미확인" not in text and "자료 부족" not in text
    assert "기업 재무·공시 검증 보류 22종목" in text
    decision, observation = text.split("⑤ 관찰 대상")
    assert "CGNX" not in decision and "ARM" in observation and "CGNX" in observation
    assert "NVDA" not in observation
    assert scanner.brief_preopen_plans(report, "US") == []


def test_empty_unverified_brief_does_not_call_telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN","fake")
    monkeypatch.setenv("TELEGRAM_CHAT_ID","fake")
    monkeypatch.setenv("DELIVERY_MARKET","US")
    monkeypatch.setattr(scanner,"delivery_status",lambda *_:(True,"test"))
    post = Mock()
    monkeypatch.setattr(scanner.requests,"post",post)
    result=scanner.send_telegram_summary(dict(results=[],buy_evaluation=dict(
            completed=False, data_excluded=3, counts={"analysis_incomplete":3})), brief=True)
    assert not result["sent"] and result["reason"] == "no_verified_content"
    post.assert_not_called()
