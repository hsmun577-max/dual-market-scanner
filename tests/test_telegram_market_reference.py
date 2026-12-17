from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import kis_intraday
import scanner
from telegram_text import market_reference_lines

AT = datetime(2026, 12, 7, 9, 25, tzinfo=kis_intraday.KST)
REGIME = {"header": ["📈 글로벌 자산 흐름(간밤): 금(+2.4%)",
                     "🌡️ 시장 분위기: 중립 · 이슈: Untranslated market headline"]}
KR_THEME = dict(market="KR", data_date="2026-12-07", checked_at=AT.isoformat(),
                intraday=True, mode="intraday", rows=[
                    dict(name=name, return_pct=2.0, total=6, up=5, turnover_ratio=1.7,
                         issue="Untranslated theme headline")
                    for name in ("반도체", "전력기기", "조선", "자동차")])
US_THEME = {**KR_THEME, "market": "US", "rows": [dict(name="미국 소프트웨어", return_pct=3.0)]}


def test_preopen_real_send_keeps_order_of_verified_sections(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "example")
    monkeypatch.setenv("DELIVERY_MARKET", "KRX")
    report = dict(asset_regime=REGIME, theme_sectors=[KR_THEME, US_THEME], results=[],
                  buy_evaluation=dict(completed=True), exit_watch_lines=["🔴 매도 신호 · 체결 미확인"])
    with patch.object(scanner, "delivery_status", return_value=(True, "ok")), \
         patch.object(scanner.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        assert scanner.send_telegram_summary(report, brief=True)["sent"]
    message = post.call_args.kwargs["json"]["text"]
    headings = ("① 자산 흐름", "② 오늘 강세 테마", "④ 매수 신호", "⑥ 보유/매도 종목")
    assert "③ 차기 강세 테마" not in message and "⑤ 관찰 대상" not in message
    assert [message.index(h) for h in headings] == sorted(message.index(h) for h in headings)
    assert message.index("매수 대기") < message.index("매도 신호")
    assert "반도체" in message and "장중 09:25 기준" in message
    assert message.index("투자에 유리한 자산") < message.index("시황 분석") < message.index("② 오늘 강세 테마")
    assert message.count("시장 분위기: 중립")==1
    assert "미국 소프트웨어" not in message and "자동차" not in message and "Untranslated" not in message


def test_intraday_send_has_reference_even_for_no_buy():
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (AT + timedelta(seconds=10)).astimezone(tz)

    with patch.object(kis_intraday, "datetime", Clock), \
         patch.object(kis_intraday, "SENT_INTRADAY", set()), \
         patch.object(kis_intraday.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        result = kis_intraday.notify("KRX", [], AT, "test", "example", {},
                                    themes=KR_THEME, regime=REGIME,
                                    counts={"no_confirmed_breakout": 3})
    assert result["sent"]
    message = post.call_args.kwargs["json"]["text"]
    assert message.startswith("① 자산 흐름")
    assert "🟡 국내 정규장 · 매수 조건 충족 없음" in message
    assert "오늘 강세 테마" in message and "반도체" in message


def test_bad_reference_cannot_block_an_alert():
    assert "자산 시세 미확인" in market_reference_lines(None, [])
    assert "강세테마 · 시세 미확인" in market_reference_lines({"header": [123]}, [{"rows": [{}]}])


def test_market_theme_collector_uses_previous_close_before_regular_open():
    destination = {}
    with patch.object(kis_intraday, "theme_sector_snapshot", return_value=KR_THEME) as provider:
        job = kis_intraday.start_intraday_theme_request("NXT", AT, destination)
        job.join(timeout=1)
    assert destination["themes"] == KR_THEME
    assert provider.call_args.kwargs["mode"] == "previous"
    assert provider.call_args.kwargs["with_news"] is False


def test_brief_pastes_early_candidates_after_strong_themes_with_evidence():
    early = dict(name="배터리 재활용", data_date="2026-12-07", return_pct=.8,
                 turnover_multiple=1.6, up=4, total=6, rising_demand_members=3)
    snapshot = dict(KR_THEME, benchmark_aligned=True, early_theme_watch=[early])
    lines = market_reference_lines(REGIME, [snapshot], "KR")
    text = "\n".join(lines)
    assert text.index("강세테마") < text.index("상승 조짐 · 관찰용")
    assert "배터리 재활용 +0.8% · 시간보정 거래대금 1.6배 · 상승 4/6 · 거래대금 동반 3종목" in text
    assert "상승 조짐 · 기준 충족 테마 없음" in market_reference_lines(
        REGIME, [dict(snapshot, early_theme_watch=[])], "KR")
    assert "상승 조짐 · 확인 자료 부족" in market_reference_lines(
        REGIME, [dict(snapshot, benchmark_aligned=False)], "KR")
