"""당일 매수 종목 표시(2026-12-01 지시: "당일매수한종목은 메세지에 눈에잘띄게").

이 저장소는 계좌를 읽지 않으므로 '샀다'는 사실을 모른다. 그래서 '당일 매수 종목'은 오늘
세션에 매수하라고 나간 계획·신호다: 계획의 `expires_session`이 오늘인 조건부 매수, 장중
매수 신호, 그리고 진입 세션이 오늘인 보유·매도 감시 줄. 배지는 그 셋에만 붙고, 사전 관찰·
관찰 후보·수급 선행 같은 '매수 신호 아님' 블록에는 붙지 않는다.
"""
import unittest
from datetime import datetime
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import exit_watch
import kis_intraday
import scanner
import today_buy

KST = ZoneInfo("Asia/Seoul")
NY = ZoneInfo("America/New_York")
# 한국장 오전 8시 = 뉴욕 전날 저녁. 미국 계획의 '오늘'과 한국 계획의 '오늘'이 갈리는 시각이다.
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=KST)

# `send_telegram_summary`는 그 순간의 시각으로 '오늘'을 계산한다(주입할 인자가 없다). 그래서
# 스캐너 메시지를 만드는 테스트는 기준 시각 NOW의 날짜를 쓰게 고정해야 한다 — 고정하지 않으면
# 실행 날짜가 2026-12-02로 넘어간 2026-12-02 05:35 CI에서 2026-12-01 계획이 '오늘 것'이 아니게
# 되어 배지·요약 줄이 사라졌다(run 46739425544).
REAL_TODAY = today_buy.today


def at_now(market=None, now=None):
    """실행 날짜 대신 기준 시각 NOW로 그 시장의 '오늘'을 돌려준다."""
    return REAL_TODAY(market, NOW)


def row(symbol="009150.KS", name="삼성전기", market="KR", session="2026-12-01",
        status="conditional_buy", score=65.2):
    return dict(market=market, symbol=symbol, name=name,
                signal=dict(confirmed=False),
                indicators=dict(price=760000.0, volume_ratio=1.9, ma20=700000.0,
                                data_date="2026-11-28"),
                company_forecast=dict(composite_score=score, base_price=850000.0,
                                      bull_price=960000.0, caveats=[]),
                preopen_signal=dict(status=status, strategy="trend",
                                    entry_limit=778000, entry_floor=732000,
                                    reference_date="2026-11-28",
                                    expires_session=session,
                                    take_profit_pct=0.06, stop_pct=0.03))


def report(*rows, **extra):
    base = dict(results=list(rows), sectors=[], preopen_session="2026-12-01",
                buy_evaluation=dict(completed=True))
    base.update(extra)
    return base


def message(report_obj, market="KRX"):
    with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "fake",
                                   "TELEGRAM_CHAT_ID": "fake",
                                   "DELIVERY_MARKET": market}), \
            patch("scanner.delivery_status", return_value=(True, "test")), \
            patch("today_buy.today", at_now), \
            patch("scanner.requests.post") as post:
        post.return_value = Mock(status_code=200, json=lambda: {"ok": True})
        scanner.send_telegram_summary(report_obj)
    return post.call_args.kwargs["json"]["text"]


class TodayTests(unittest.TestCase):
    def test_the_us_day_is_the_new_york_date_not_the_seoul_date(self):
        self.assertEqual(today_buy.today("KR", NOW).isoformat(), "2026-12-01")
        self.assertEqual(today_buy.today("US", NOW).isoformat(), "2026-11-30")

    def test_a_code_without_an_exchange_suffix_is_kept_for_us_symbols(self):
        self.assertEqual(today_buy.code_for("009150.KS", "KR"), "009150")
        self.assertEqual(today_buy.code_for("036570.KQ", "KR"), "036570")
        self.assertEqual(today_buy.code_for("AAPL", "US"), "AAPL")


class EntryTests(unittest.TestCase):
    def test_only_a_plan_for_todays_session_counts(self):
        entries = today_buy.entries(report(row(), row(symbol="036570.KS", name="NC",
                                                     session="2026-11-28")), "KR", NOW)
        self.assertEqual([entry["name"] for entry in entries], ["삼성전기"])
        self.assertEqual([entry["code"] for entry in entries], ["009150"])

    def test_the_us_plan_counts_until_the_new_york_day_turns(self):
        plan = row(symbol="AAPL", name="애플", market="US", session="2026-11-30")
        self.assertEqual(len(today_buy.entries(report(plan), "US", NOW)), 1)
        self.assertEqual(today_buy.entries(report(dict(
            plan, preopen_signal=dict(plan["preopen_signal"], expires_session="2026-12-01"))),
            "US", NOW), [])

    def test_a_watch_row_that_is_not_a_buy_plan_is_not_a_today_buy(self):
        entries = today_buy.entries(report(row(status="watch"), row(symbol="000660.KS",
                                                                    name="SK하이닉스",
                                                                    status="advance_candidate")),
                                    "KR", NOW)
        self.assertEqual(entries, [])

    def test_the_other_markets_plan_is_left_out(self):
        entries = today_buy.entries(report(row(), row(symbol="AAPL", name="애플",
                                                     market="US", session="2026-11-30")),
                                    "KR", NOW)
        self.assertEqual([entry["symbol"] for entry in entries], ["009150.KS"])

    def test_the_report_session_is_used_when_the_plan_carries_no_session(self):
        plan = row()
        plan["preopen_signal"].pop("expires_session")
        self.assertEqual(len(today_buy.entries(report(plan), "KR", NOW)), 1)
        self.assertEqual(today_buy.entries(dict(report(plan), preopen_session="2026-11-28"),
                                           "KR", NOW), [])


class SummaryTests(unittest.TestCase):
    def test_one_line_says_how_many_and_which(self):
        entries = [dict(name="삼성전기", code="009150"), dict(name="NC", code="036570")]
        self.assertEqual(today_buy.summary_line(entries), "📌 오늘 매수 계획·신호 2종목 · 삼성전기 · NC")

    def test_a_long_list_says_how_many_are_cut(self):
        entries = [dict(name=f"종목{index}", code=f"00000{index}") for index in range(8)]
        self.assertEqual(today_buy.summary_line(entries),
                         "📌 오늘 매수 계획·신호 8종목 · 종목0 · 종목1 · 종목2 · 종목3 · 종목4 · 외 3종목")

    def test_no_entry_is_no_line(self):
        self.assertEqual(today_buy.summary_line([]), "")


class BadgeTests(unittest.TestCase):
    def test_the_badge_goes_in_front_of_the_name_not_the_price_line(self):
        lines = today_buy.mark_lines(
            ["🟡 조건부 매수 계획", "• 삼성전기 (009150) · 조건부 매수 · 종합 65.2",
             "  매수 상한 778,000원 · 목표 +6%"],
            [dict(name="삼성전기", code="009150")])
        self.assertEqual(lines[1], "• 📌 [오늘 계획·신호] 삼성전기 (009150) · 조건부 매수 · 종합 65.2")
        self.assertEqual(lines[2], "  매수 상한 778,000원 · 목표 +6%")

    def test_another_symbol_keeps_its_line(self):
        lines = today_buy.mark_lines(["• NC (036570) · 5일 수급 +6.5%"],
                                     [dict(name="삼성전기", code="009150")])
        self.assertEqual(lines, ["• NC (036570) · 5일 수급 +6.5%"])

    def test_a_badge_is_never_added_twice(self):
        once = today_buy.mark_lines(["• 삼성전기 (009150) · 계획"], [dict(code="009150")])
        twice = today_buy.mark_lines(once, [dict(code="009150")])
        self.assertEqual(once, twice)
        self.assertEqual(once[0].count(today_buy.BADGE), 1)

    def test_a_multi_line_block_is_marked_line_by_line(self):
        lines = today_buy.mark_lines(["• 삼성전기 (009150) · 조건부 매수\n  매수 상한 778,000원"],
                                     [dict(code="009150")])
        self.assertEqual(lines, ["• 📌 [오늘 계획·신호] 삼성전기 (009150) · 조건부 매수",
                                 "  매수 상한 778,000원"])

    def test_a_line_without_a_code_is_left_alone(self):
        lines = today_buy.mark_lines(["• 삼성전기 · 종합 65.2"], [dict(code="009150")])
        self.assertEqual(lines, ["• 삼성전기 · 종합 65.2"])


class ScannerMessageTests(unittest.TestCase):
    def test_the_message_opens_the_plan_block_with_the_today_buy_summary(self):
        text = message(report(row()))
        self.assertIn("📌 오늘 매수 계획·신호 1종목 · 삼성전기", text)
        self.assertIn("• 📌 [오늘 계획·신호] 삼성전기 (009150)", text)

    def test_a_plan_from_a_previous_session_carries_no_badge(self):
        text = message(report(row(session="2026-11-28")))
        self.assertNotIn("당일매수", text)
        self.assertNotIn("당일 매수", text)

    def test_the_sell_watch_block_of_todays_entry_is_marked(self):
        today = today_buy.today("KR", datetime.now(KST)).isoformat()
        lines = exit_watch.format_block([dict(
            symbol="009150.KS", name="삼성전기", market="KR", entry=778000,
            entry_session=today, status="open", current_price=800000,
            current_return_pct=2.8, sessions_held=1, target_price=824680,
            stop_price=754660, stop_pct=0.03, take_profit_pct=0.06)])
        self.assertIn("체결 미확인", lines[0])
        self.assertIn("📌 오늘 매수 계획·신호 1종목 · 삼성전기", lines[1])
        self.assertTrue(any(line.startswith("• 📌 [오늘 계획·신호] 삼성전기") for line in lines))

    def test_todays_entry_is_listed_before_an_older_open_position(self):
        today = today_buy.today("KR", datetime.now(KST)).isoformat()
        older = dict(symbol="036570.KS", name="NC", market="KR", entry=180000,
                     entry_session="2026-11-28", status="open", current_price=190000,
                     current_return_pct=5.6, sessions_held=2, target_price=190800,
                     stop_price=174600)
        newer = dict(symbol="009150.KS", name="삼성전기", market="KR", entry=778000,
                     entry_session=today, status="open", current_price=780000,
                     current_return_pct=0.3, sessions_held=0, target_price=824680,
                     stop_price=754660)
        lines = exit_watch.format_block([older, newer])
        self.assertTrue(lines[2].startswith("• 📌 [오늘 계획·신호] 삼성전기"))


class IntradayMessageTests(unittest.TestCase):
    def test_the_sell_rule_check_marks_the_signals_of_that_session(self):
        decisions = [dict(symbol="005930", entry=70000, stop_pct=0.03, last_price=71400,
                          return_pct=2.0, volume_baseline=1000.0,
                          decision=dict(action="hold", reason="fixed", mode="fixed",
                                        target_price=74200, stop_price=67900, peak=71400))]
        text = kis_intraday.format_exit_watch("KRX", decisions, NOW)
        self.assertIn("📌 오늘 매수 계획·신호 1종목 · 삼성전자", text)
        self.assertIn("• 📌 [오늘 계획·신호] 삼성전자 (005930)", text)

    def test_the_intraday_buy_signal_block_names_the_today_buy(self):
        candidate = ("005930", 0.05, 0.001, 70000, 70500, 68000, None)
        company = {"forecast": dict(composite_score=61.0, bull_price=80000,
                                    assessment_status="complete"),
                   "name": "삼성전자"}
        text = kis_intraday.format_notification("KRX", [candidate], NOW,
                                                {"005930": company}, None, None)
        self.assertIn("📌 오늘 매수 계획·신호 1종목 · 삼성전자", text)
        self.assertIn("• 📌 [오늘 계획·신호] 삼성전자 (005930)", text)


class SymbolReplyTests(unittest.TestCase):
    def test_the_single_symbol_reply_carries_the_badge_when_the_plan_is_for_today(self):
        import telegram_symbol_analysis

        def reply(session):
            row = dict(market="KR", symbol="009150.KS", name="삼성전기",
                       indicators=dict(price=760000.0, data_date="2026-11-28"),
                       company_forecast=dict(composite_score=65.2),
                       preopen_signal=dict(status="conditional_buy", strategy="trend",
                                           expires_session=session, entry_limit=778000))
            at = datetime.now(KST)
            with patch.object(telegram_symbol_analysis.live_quote, "session_state",
                              return_value="preopen"):
                return telegram_symbol_analysis.render(row, at)

        today = today_buy.today("KR", datetime.now(KST)).isoformat()
        self.assertIn("오늘 조건부 계획", reply(today))
        self.assertNotIn("오늘 조건부 계획", reply("2026-11-28"))


if __name__ == "__main__":
    unittest.main()