from datetime import datetime
from unittest.mock import patch

from telegram_symbol_analysis import KST, render


AT = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
ROW = {
    "symbol": "005930.KS", "name": "삼성전자", "market": "KR",
    "indicators": {"price": 99000, "data_date": "2026-12-04"},
    "preopen_signal": {"status": "conditional_buy", "strategy": "trend",
                       "expires_session": "2026-12-07", "entry_floor": 99000,
                       "entry_limit": 100000, "bull_target": 150000},
}
ENTRY = {
    "trade_ready": True, "indicative_entry": 100000,
    "take_profit_price": 106000, "stop_price": 97000,
    "valid_until": "2026-12-07T01:00:30+00:00",
}


def reply(row=ROW, entry=None, reason=None, state="open"):
    with patch("telegram_symbol_analysis.live_quote.session_state", return_value=state):
        return render(row, AT, entry=entry, reason=reason)


def test_confirmed_reply_puts_real_contract_first():
    text = reply(entry=ENTRY)
    assert text.splitlines()[:2] == [
        "🇰🇷 국장 · 🟢 매수 조건 충족 | 삼성전자 (005930)",
        "진입 확인가 100,000원 · 목표가 106,000원 · 손절가 97,000원",
    ]
    assert "10:00:30까지 유효" in text
    assert "150,000" not in text
    assert len(text.splitlines()) <= 6


def test_conditional_plan_cannot_inherit_unconfirmed_execution_prices():
    text = reply(entry={**ENTRY, "trade_ready": False}, reason="invalid_orderbook")
    assert text.startswith("🇰🇷 국장 · 🟡 조건부 관찰 (매수 확정 아님)")
    assert text.splitlines()[1] == "관찰 가격 99,000원~100,000원"
    assert "대기 이유: 매수·매도 호가 확인 불가" in text
    for excluded in ("106,000", "97,000", "150,000", "invalid_orderbook"):
        assert excluded not in text
    assert reply(entry=ENTRY, state="closed").startswith("🇰🇷 국장 · 🟡")


def test_english_provider_copy_is_rendered_as_a_korean_category():
    row = {**ROW, "name": "NVIDIA", "symbol": "NVDA", "market": "US",
           "preopen_signal": {**ROW["preopen_signal"],
                              "catalyst": {"summary": "ETF managers boost stakes in chip maker",
                                           "kind": "confirmed_news"}},
           "supply_line": "거래대금·OBV 자료만 확인"}
    text = reply(row)
    assert text.startswith("🇺🇸 미국장 · ")
    assert "NVIDIA (NVDA)" in text
    assert "재료: 확인된 뉴스" in text
    assert "거래대금·누적 거래량 지표" in text
    assert "managers" not in text and "OBV" not in text


def test_risk_takes_priority_over_plans_and_quotes():
    row = {**ROW, "nonchart_risk": {"title": "Unverified disclosure title", "label": "유상증자·CB·감자"}}
    text = reply(row, entry=ENTRY)
    assert text.startswith("🇰🇷 국장 · 🔴 위험 공시로 제외")
    assert "제외 이유: 유상증자·전환사채·감자" in text
    assert "진입 확인가" not in text and "관찰 가격" not in text


def test_rebound_contract_explicitly_has_no_fixed_levels():
    text = reply(entry={**ENTRY, "take_profit_price": None, "stop_price": None,
                        "exit_policy": {"mode": "time_only", "hold_sessions": 5}})
    assert "고정 목표·손절 없음 · 5거래일 보유 규칙" in text
    assert "목표가" not in text and "손절가" not in text
