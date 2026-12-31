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
    headings = ("① 자산 흐름", "④ 매수 신호", "⑥ 보유/매도 종목")
    assert "③ 차기 강세 테마" not in message and "⑤ 관찰 대상" not in message
    assert [message.index(h) for h in headings] == sorted(message.index(h) for h in headings)
    assert message.index("매수 대기") < message.index("매도 신호")
    assert "반도체" not in message and "장중 09:25 기준" not in message
    assert "오늘 강세 테마" not in message
    assert message.index("투자에 유리한 자산") < message.index("시황 분석") < message.index("④ 매수 신호")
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
    assert message.startswith("🇰🇷 국장 · KRX 정규장\n━━━━━━━━━━━━━━━━━━━━\n\n① 자산 흐름")
    assert "🟡 🇰🇷 국장 · KRX 정규장 · 매수 조건 충족 없음" in message
    assert "오늘 강세 테마" in message and "반도체" in message
    assert result["accepted_theme_sections"] == [{"section": "regular", "part": 1}]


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


def test_nxt_report_labels_archived_entertainment_sample_as_premarket():
    # Exact public 08:25 decision-replay theme aggregate from run 50173135569.
    at = datetime(2026, 12, 18, 8, 25, tzinfo=kis_intraday.KST)
    nxt = dict(market="KR", venue="NXT", intraday=True, data_date="2026-12-18",
               checked_at=at.isoformat(), sample_size=9, rows=[
                   dict(name="엔터·미디어", return_pct=.23068050749712743,
                        up=3, total=3, turnover=1209094100)], futures=[])

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (at + timedelta(seconds=10)).astimezone(tz)

    with patch.object(kis_intraday, "datetime", Clock), \
         patch.object(kis_intraday, "SENT_INTRADAY", set()), \
         patch.object(kis_intraday.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        result = kis_intraday.notify("NXT", [], at, "test", "example", {},
                                    themes=nxt, counts={"no_confirmed_breakout": 3})
    assert result["sent"]
    message = post.call_args.kwargs["json"]["text"]
    assert "② 프리장 강세테마" in message and "② 오늘 강세 테마" not in message
    assert "NXT 08:25" in message and "시장 전체 아님" in message
    assert "엔터·미디어" in message and "상승 3/3" in message
    assert result["accepted_theme_sections"] == [{"section": "premarket", "part": 1}]


def test_nxt_cannot_replace_regular_strength_or_leak_into_a_later_date():
    from telegram_text import ordered_report
    nxt = dict(KR_THEME, venue="NXT", checked_at=AT.replace(hour=8).isoformat(), sample_size=3,
               rows=[dict(name="엔터·미디어", return_pct=.23, up=3, total=3)])
    krx = dict(KR_THEME, venue="KRX", rows=[dict(name="반도체", return_pct=2)])
    got = ordered_report(None, [nxt, krx], "KR", decision=[], at=AT, concise_gaps=True)
    regular, premarket = got.split("② 프리장 강세테마")
    assert "오늘 강세 테마" in regular and "반도체" in regular and "엔터·미디어" not in regular
    assert "엔터·미디어" in premarket
    later = ordered_report(None, [nxt], "KR", decision=[], at=AT + timedelta(days=1))
    assert "엔터·미디어" not in later and "프리장 강세테마" not in later


def test_regular_strength_rejects_premarket_stale_and_narrow_positive_samples():
    from telegram_text import ordered_report
    nxt = dict(KR_THEME, venue="NXT", checked_at=AT.replace(hour=8).isoformat(), sample_size=3,
               rows=[dict(name="엔터·미디어", return_pct=.23, up=3, total=3)])
    stale = dict(KR_THEME, checked_at=(AT - timedelta(hours=2)).isoformat(),
                 rows=[dict(name="이른 표본", return_pct=7, up=5, total=6)])
    daily = dict(KR_THEME, intraday=False, rows=[dict(name="종가 자료", return_pct=7, up=5, total=6)])
    fresh = dict(KR_THEME, venue="KRX", rows=[
        dict(name="일부만 상승", return_pct=2.5, up=1, total=6),
        dict(name="등락 표본수 없음", return_pct=3),
        dict(name="반도체", return_pct=2, up=4, total=6)])
    got = ordered_report(None, [nxt, stale, daily, fresh], "KR", decision=["스캔 완료"],
                         at=AT, concise_gaps=True, theme_window="regular")
    assert "② 오늘 강세 테마" in got and "반도체" in got
    assert all(word not in got for word in (
        "프리장 강세테마", "엔터·미디어", "이른 표본", "종가 자료", "일부만 상승", "등락 표본수 없음"))


def test_telegram_rejected_part_does_not_count_a_theme_section(tmp_path, monkeypatch):
    import json
    import pytest
    monkeypatch.chdir(tmp_path)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (AT + timedelta(seconds=10)).astimezone(tz)

    with patch.object(kis_intraday, "datetime", Clock),          patch.object(kis_intraday, "SENT_INTRADAY", set()),          patch.object(kis_intraday.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": False})) as post:
        with pytest.raises(RuntimeError):
            kis_intraday.notify("KRX", [], AT, "test", "example", {}, themes=KR_THEME,
                                counts={"no_confirmed_breakout": 3})
    assert "② 오늘 강세 테마" in post.call_args.kwargs["json"]["text"]
    record = json.loads((tmp_path / "KRX-delivery.json").read_text())
    assert record["accepted_theme_sections"] == [] and record["parts_sent"] == 0
    assert "반도체" not in str(record)
