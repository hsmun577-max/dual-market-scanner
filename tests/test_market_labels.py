"""시장 구분 배지 — 사용자가 받는 텔레그램 메시지 첫 줄에서 국장·미국장을 구분한다.

2026-12-31 지시: 미국장·국장 구분이 더 눈에 띄게. 종목 코드(`003670.KS` vs `BH`)만으로
어느 시장인지 헷갈리지 않도록, 모든 주요 메시지의 첫 줄에 `🇰🇷 국장` / `🇺🇸 미국장`
(두 시장이 함께면 `🇰🇷 국장 · 🇺🇸 미국장`) 배지를 둔다.
"""
from datetime import datetime
from unittest.mock import Mock, patch

import exit_watch
import headwind_watch
import kis_intraday
import nonchart_evidence
import scanner
import telegram_holdings
import telegram_symbol_analysis
import tradable_signal
import urgent_issues
from market_labels import (DIVIDER, MIXED_BADGE, badge, header, market_of, section, strip_header,
                           tag, title, venue_label)
from telegram_text import ordered_report

KST = kis_intraday.KST
AT = datetime(2026, 12, 31, 9, 25, tzinfo=KST)


# ---------------------------------------------------------------- market_labels
def test_market_and_venue_names():
    assert market_of("KR") == "KR" and market_of("KRX") == "KR" and market_of("NXT") == "KR"
    assert market_of("KRX-leaders") == "KR"
    assert market_of("US") == "US" and market_of("US_PRE") == "US"
    assert market_of("US-early") == "US" and market_of("US-open") == "US"
    assert market_of(None) is None and market_of("") is None
    assert badge("KR") == "🇰🇷 국장" and badge("NXT") == "🇰🇷 국장"
    assert badge("US") == "🇺🇸 미국장" and badge("US-early") == "🇺🇸 미국장"
    assert badge(None) == MIXED_BADGE == "🇰🇷 국장 · 🇺🇸 미국장"
    assert tag("KR") == "🇰🇷" and tag("US-open") == "🇺🇸" and tag(None) == ""
    assert venue_label("KRX", "KR") == "KRX 정규장"
    assert venue_label("NXT", "KR") == "NXT 프리마켓"
    assert venue_label("US_PRE", "US") == "프리장"
    assert venue_label("US-open", "US") == "정규장"
    assert venue_label("NXT", "US") == ""  # 다른 시장의 거래소 이름은 붙이지 않는다
    assert venue_label(None) == ""


def test_title_and_header_put_the_market_first():
    assert title("KR", "🟢 매수 신호", venue="KRX") == "🇰🇷 국장 · KRX 정규장 · 🟢 매수 신호"
    assert title("US", "🟡 분석 결과", venue="US-early") == "🇺🇸 미국장 · 프리장 · 🟡 분석 결과"
    assert title(None, "전체") == "🇰🇷 국장 · 🇺🇸 미국장 · 전체"
    assert header("KR", "KRX") == ["🇰🇷 국장 · KRX 정규장", DIVIDER]
    assert header("US") == ["🇺🇸 미국장", DIVIDER]
    assert section("KR") == "━━ 🇰🇷 국장 ━━"
    assert section("US") == "━━ 🇺🇸 미국장 ━━"
    assert strip_header("🇰🇷 국장 · KRX 정규장\n" + DIVIDER + "\n\n① 자산") == "① 자산"
    assert strip_header("🇺🇸 미국장\n" + DIVIDER + "\n\n④ 매수") == "④ 매수"
    assert strip_header("① 자산") == "① 자산"


# ---------------------------------------------------------------- 주문형/장중 요약 (ordered_report)
def test_ordered_report_starts_with_the_market_badge_and_divider():
    kr = ordered_report(None, [], "KR", decision=["확정 신호 없음"], concise_gaps=True, venue="KRX")
    assert kr.startswith("🇰🇷 국장 · KRX 정규장\n" + DIVIDER + "\n\n")
    assert "④ 매수 신호" in kr
    us = ordered_report(None, [], "US", decision=["확정 신호 없음"], concise_gaps=True, venue="US-open")
    assert us.startswith("🇺🇸 미국장 · 정규장\n" + DIVIDER + "\n\n")
    both = ordered_report(None, [], None, decision=["확정 신호 없음"], concise_gaps=True)
    assert both.startswith(MIXED_BADGE + "\n" + DIVIDER)
    # 거래소를 모르면 배지 한 줄만 — 지어내지 않는다.
    plain = ordered_report(None, [], "KR", decision=["확정 신호 없음"], concise_gaps=True)
    assert plain.startswith("🇰🇷 국장\n" + DIVIDER + "\n\n④ 매수 신호")


def test_intraday_no_signal_and_buy_messages_carry_market_and_venue():
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (AT + __import__("datetime").timedelta(seconds=10)).astimezone(tz)

    no_buy = kis_intraday.brief_intraday_message("KRX", [], AT, {}, {"no_confirmed_breakout": 3})
    assert no_buy.splitlines()[0] == "🟡 🇰🇷 국장 · KRX 정규장 · 매수 조건 충족 없음"
    us = kis_intraday.brief_intraday_message("US-early", [], AT, {}, {"no_confirmed_breakout": 1})
    assert us.splitlines()[0] == "🟡 🇺🇸 미국장 · 프리장 · 매수 조건 충족 없음"
    nxt = kis_intraday.brief_intraday_message("NXT", [], AT, {}, {"no_confirmed_breakout": 1})
    assert nxt.splitlines()[0] == "🟡 🇰🇷 국장 · NXT 프리마켓 · 매수 조건 충족 없음"
    expired = kis_intraday.brief_intraday_message("KRX", [], AT, {}, {}, expired=True)
    assert expired.startswith("🟡 🇰🇷 국장 · KRX 정규장 · 매수 보류")


def test_intraday_notify_message_top_line_is_the_market_badge():
    at = datetime(2026, 12, 7, 9, 25, tzinfo=KST)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (at + __import__("datetime").timedelta(seconds=10)).astimezone(tz)

    with patch.object(kis_intraday, "datetime", Clock), \
         patch.object(kis_intraday, "SENT_INTRADAY", set()), \
         patch.object(kis_intraday.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        result = kis_intraday.notify("KRX", [], at, "test", "example", {}, counts={"no_confirmed_breakout": 3})
    assert result["sent"]
    text = post.call_args.kwargs["json"]["text"]
    assert text.startswith("🇰🇷 국장 · KRX 정규장\n" + DIVIDER + "\n\n")
    assert "🟡 🇰🇷 국장 · KRX 정규장 · 매수 조건 충족 없음" in text


def test_intraday_us_open_notify_is_labelled_us_regular():
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (AT + __import__("datetime").timedelta(seconds=10)).astimezone(tz)

    at = datetime(2026, 12, 31, 10, 5, tzinfo=kis_intraday.ZoneInfo("America/New_York")) \
        if hasattr(kis_intraday, "ZoneInfo") else AT
    # US-open 판정 시각은 뉴욕 09:45 부근 — notify의 게이트는 시각 인자와 세션만 본다.
    closes = datetime.fromisoformat("2026-12-31T09:45:00-05:00")
    with patch.object(kis_intraday, "datetime", Clock), \
         patch.object(kis_intraday, "SENT_INTRADAY", set()), \
         patch.object(kis_intraday.requests, "post", return_value=Mock(status_code=200, json=lambda: {"ok": True})) as post:
        # US-open은 정규 세션 시각이 아니면 게이트에 막히므로 렌더러를 직접 확인한다.
        text = kis_intraday.format_notification("US-open", [], closes, None, [], None)
    assert text.startswith("🇺🇸 미국장 · 정규장 · 🟡 분석 결과 · 12/31 09:45 ET")


# ---------------------------------------------------------------- 매도 감시 / 종목 분석 / 요청 리포트
def test_notification_and_exit_watch_headings_have_badges():
    text = kis_intraday.format_notification("KRX", [], AT, None, [])
    assert text.startswith("🇰🇷 국장 · KRX 정규장 · 🟡 분석 결과")
    us = kis_intraday.format_notification("US-late", [], AT, None, [])
    assert us.startswith("🇺🇸 미국장 · 프리장 · 🟡 분석 결과")
    full = kis_intraday.format_exit_watch("KRX", [], AT)
    assert full.startswith("🇰🇷 국장 · KRX 정규장 · 매도 규칙 점검")
    brief = kis_intraday.format_exit_watch("US-open", [
        dict(symbol="DNASBH", entry=10.0, last_price=9.5, return_pct=-5.0,
             decision={"action": "exit", "reason": "stop_loss", "exit_price": 9.7}),
    ], datetime(2026, 12, 31, 10, 0, tzinfo=kis_intraday.ZoneInfo("America/New_York")), brief=True)
    assert brief.startswith("🇺🇸 미국장 · 🔴 매도 신호 1건")


def test_holdings_and_exit_block_tags_rows_when_markets_are_mixed():
    kr = dict(market="KR", symbol="005930.KS", name="삼성전자", status="open",
              current_price=105000, target_price=106000, stop_price=97000,
              exit_mode="instrument_policy", entry_session="2026-12-30")
    us = dict(market="US", symbol="BH", name="비글래리 홀딩스 B", status="open",
              current_price=12.5, target_price=13.0, stop_price=11.0,
              exit_mode="instrument_policy", entry_session="2026-12-30")
    mixed = "\n".join(exit_watch.format_block([kr, us], AT))
    assert mixed.startswith(MIXED_BADGE + " · [보유·매도 감시]")
    assert "━━ 🇰🇷 국장 ━━" in mixed and "━━ 🇺🇸 미국장 ━━" in mixed
    assert "🇰🇷 삼성전자 (005930)" in mixed and "🇺🇸 비글래리 홀딩스 B (BH)" in mixed
    # 시장별 섹션 아래에 그 시장 종목만 온다.
    assert mixed.index("━━ 🇰🇷 국장 ━━") < mixed.index("삼성전자 (005930)") < mixed.index("━━ 🇺🇸 미국장 ━━") < mixed.index("비글래리 홀딩스 B (BH)")
    single_kr = "\n".join(exit_watch.format_block([kr], AT))
    assert single_kr.startswith("🇰🇷 국장 · [보유·매도 감시]")
    assert "• 삼성전자 (005930)" in single_kr and "🇺🇸" not in single_kr
    single_us = "\n".join(exit_watch.format_block([us], AT))
    assert single_us.startswith("🇺🇸 미국장 · [보유·매도 감시]")
    assert "비글래리 홀딩스 B (BH)" in single_us and "🇰🇷" not in single_us


def test_symbol_reply_names_the_market_its_ticker_belongs_to():
    kr_row = dict(market="KR", symbol="003670.KS", name="포스코퓨처엠", indicators={"price": 200000, "data_date": "2026-12-30"},
                  preopen_signal={"status": "conditional_buy", "strategy": "trend", "expires_session": "2026-12-31",
                                  "entry_limit": 200000, "entry_floor": 195000})
    us_row = dict(market="US", symbol="BH", name="비글래리 홀딩스 B", indicators={"price": 12.5, "data_date": "2026-12-30"},
                  preopen_signal={"status": "conditional_buy", "strategy": "trend", "expires_session": "2026-12-31",
                                  "entry_limit": 12.5, "entry_floor": 12.0})
    with patch("telegram_symbol_analysis.live_quote.session_state", return_value="open"):
        kr_text = telegram_symbol_analysis.render(kr_row, AT)
        us_text = telegram_symbol_analysis.render(us_row, AT)
    assert kr_text.startswith("🇰🇷 국장 · ")
    assert "포스코퓨처엠 (003670)" in kr_text
    assert us_text.startswith("🇺🇸 미국장 · ")
    assert "비글래리 홀딩스 B (BH)" in us_text


def test_requested_report_infers_the_market_and_prefixes_its_heading():
    kr = tradable_signal.format_requested_report([], [], dict(completed=True), AT)
    assert kr.startswith("🇰🇷 국장 · 🟡 분석 결과")
    us = tradable_signal.format_requested_report([], [], dict(completed=True), AT, market="US")
    assert us.startswith("🇺🇸 미국장 · 🟡 분석 결과")
    ready = dict(symbol="BH", name="비글래리 홀딩스 B", trade_ready=True, strategy="trend", track="trend",
                 entry_limit=12.5, stop_pct=0.03, take_profit_pct=0.06, take_profit_price=13.25,
                 valid_until="2026-12-31T15:00:00+00:00", score=57.6)
    text = tradable_signal.format_requested_report([], [ready], dict(completed=True), AT)
    assert text.startswith("🇺🇸 미국장 · 🟢 매수 신호")


# ---------------------------------------------------------------- 혼합 목록 블록
def test_urgent_and_watch_blocks_use_badges_instead_of_bare_brackets():
    issues = {"KR": [dict(market="KR", symbol="003670.KS", name="포스포퓨처엠", change_pct=8.0,
                          reason_labels=["시장 역풍"])],
              "US": [dict(market="US", symbol="BH", name="비글래리 홀딩스 B", change_pct=9.0,
                          reason_labels=["시장 역풍"])]}
    lines = urgent_issues.format_urgent_block(issues)
    assert "🇰🇷 국장" in lines and "🇺🇸 미국장" in lines
    assert "[국내]" not in lines and "[미국]" not in lines
    assert any(line.startswith("• 포스포퓨처엠 (003670)") for line in lines)
    assert any(line.startswith("• 비글래리 홀딩스 B (BH)") for line in lines)


def test_watch_blocks_split_mixed_markets_with_sections_and_flag_tags():
    kr_item = dict(market="KR", symbol="352820.KS", name="하이브", change_pct=3.2,
                   relative_strength=0.124, volume_ratio=2.4, reference_price=10000,
                   reference_session="2026-11-18")
    us_item = dict(market="US", symbol="NVDA", name="NVIDIA", change_pct=4.1,
                   relative_strength=0.15, volume_ratio=2.2, reference_price=180.0,
                   reference_session="2026-11-18")
    lines = headwind_watch.format_block({"KR": [kr_item], "US": [us_item]}, None)
    text = "\n".join(lines)
    assert "━━ 🇰🇷 국장 ━━" in text and "━━ 🇺🇸 미국장 ━━" in text
    assert "• 🇰🇷 하이브 (352820)" in text and "• 🇺🇸 NVIDIA (NVDA)" in text
    kr_only = "\n".join(headwind_watch.format_block({"KR": [kr_item], "US": [us_item]}, "KR"))
    assert "🇺🇸" not in kr_only and "• 하이브 (352820)" in kr_only

    watch = dict(items=[
        dict(market="KR", symbol="005500.KS", name="삼진제약", intensity_pct=30.0, net_value=1e8,
             reference_price=19470, reference_session="2026-11-26"),
        dict(market="US", symbol="BH", name="비글래리 홀딩스 B", intensity_pct=21.0, net_value=2e7,
             reference_price=12.5, reference_session="2026-11-26"),
    ])
    mixed = "\n".join(nonchart_evidence.format_block(watch))
    assert "━━ 🇰🇷 국장 ━━" in mixed and "━━ 🇺🇸 미국장 ━━" in mixed
    assert "• 🇰🇷 삼진제약 (005500)" in mixed and "• 🇺🇸 비글래리 홀딩스 B (BH)" in mixed


# ---------------------------------------------------------------- 장전 사전 시그널 · 보유 답장 · 통합 요약
def test_premarket_blocks_put_their_market_badge_on_the_heading():
    from kr_premarket import format_block as kr_block
    from premarket_signals import format_block as us_block
    kr = kr_block([dict(code="005930", name="삼성전자", session="nxt_premarket", move_pct=2.0)], "nxt_premarket")
    assert kr[0].startswith("🇰🇷 국장 · NXT 프리마켓 · ")
    us = us_block([dict(symbol="NVDA", name="엔비디아", session="premarket", move_pct=5.0)])
    assert us[0].startswith("🇺🇸 미국장 · 프리장 · ")


def test_holdings_reply_badges_and_tags_mixed_markets():
    at = datetime(2026, 12, 31, 10, 0, tzinfo=kis_intraday.ZoneInfo("Asia/Seoul"))
    rows = [
        dict(market="KR", symbol="005930.KS", name="삼성전자", entry=10000.0,
             entry_session="2026-12-30", entry_at="2026-12-30T09:30:00+09:00", stop_pct=0.03, take_profit_pct=0.06,
             entry_assumption="signal_limit_not_confirmed_fill",
             hold_sessions=5, exit_contract={"mode": "instrument_policy", "stop_pct": 0.03,
                                             "take_profit_pct": 0.06, "hold_sessions": 5}),
        dict(market="US", symbol="BH", name="비글래리 홀딩스 B", entry=12.0,
             entry_session="2026-12-30", entry_at="2026-12-30T10:00:00-05:00", stop_pct=0.03, take_profit_pct=0.06,
             entry_assumption="signal_limit_not_confirmed_fill",
             hold_sessions=5, exit_contract={"mode": "instrument_policy", "stop_pct": 0.03,
                                             "take_profit_pct": 0.06, "hold_sessions": 5}),
    ]
    with patch.object(telegram_holdings, "load_states", return_value=(states_for(rows), at, True)):
        text = telegram_holdings.reply(at, load=lambda at: (states_for(rows), at, True),
                                       lookup=lambda r, a: [None, None],
                                       manual=lambda market, at, compact: [])
    assert text.startswith(MIXED_BADGE + " · 스캐너 보유 감시 2건")
    assert "🇰🇷 삼성전자 (005930)" in text
    assert "🇺🇸 비글래리 홀딩스 B (BH)" in text


def states_for(rows):
    return [dict(positions=rows, sent_exits={})]


def test_preopen_brief_shows_the_venue_of_the_delivery_window(monkeypatch):
    report = dict(preopen_session="2026-12-31",
                  buy_evaluation=dict(completed=True, decision_completed=3, previous_session="2026-12-30"),
                  results=[])
    monkeypatch.setenv("DELIVERY_MARKET", "US_PRE")
    us = scanner.brief_preopen_message(report, "US")
    assert us.startswith("🇺🇸 미국장 · 프리장\n" + DIVIDER + "\n\n")
    monkeypatch.setenv("DELIVERY_MARKET", "NXT")
    kr = scanner.brief_preopen_message(report, "KR")
    assert kr.startswith("🇰🇷 국장 · NXT 프리마켓\n" + DIVIDER + "\n\n")
    assert "🟡 장전 · 매수 대기" in kr
    monkeypatch.delenv("DELIVERY_MARKET", raising=False)
    plain = scanner.brief_preopen_message(report, "KR")
    assert plain.startswith("🇰🇷 국장\n" + DIVIDER)
