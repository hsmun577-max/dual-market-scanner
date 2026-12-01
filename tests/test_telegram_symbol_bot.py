"""텔레그램 종목 분석 답장: 요청 확인·응답·확인(ack) 순서를 검증한다.

다른 회귀 테스트와 같은 `unittest` 형식이어야 한다. CI(`complete-pipeline-check.yml`)는
`for test_file in tests/test_*.py; do PYTHONPATH=. python "$test_file"; done`으로 각 파일을
직접 실행하므로, `pytest`만 있으면 도는 이 파일은 import 단계에서 실패해 파이프라인 검증
전체를 죽였다(2026-11-28~29 7회 연속 실패). `pytest`가 설치된 환경에서도 그대로 수집된다.
"""
import json
import unittest
from datetime import datetime
from subprocess import TimeoutExpired
from unittest.mock import Mock, call, patch

import telegram_symbol_analysis as analysis
from telegram_symbol_analysis import KST, candidate_markets, lookup, matches, render
from telegram_symbol_bot import Telegram, TelegramError, handle_requests, has_requests, serve


def message(update_id, chat_id, text, chat_type="private"):
    return {"update_id": update_id, "message": {
        "message_id": update_id + 100, "text": text,
        "chat": {"id": chat_id, "type": chat_type},
    }}


class MatchingTests(unittest.TestCase):
    def test_exact_ticker_and_stock_name_precede_partial_name_matches(self):
        listings = {
            "KR": {"005930.KS": "삼성전자", "005935.KS": "삼성전자우"},
            "US": {"BRK-B": "버크셔 해서웨이 B", "NVDA": "엔비디아"},
        }
        self.assertEqual(matches("삼성전자", listings), [("KR", "005930.KS", "삼성전자")])
        self.assertEqual(matches("005930", listings), [("KR", "005930.KS", "삼성전자")])
        self.assertEqual(matches("BRK.B", listings), [("US", "BRK-B", "버크셔 해서웨이 B")])
        self.assertEqual(len(matches("삼성", listings)), 2)


class ListingScopeTests(unittest.TestCase):
    """한 시장 목록만 읽어 답하는 경로(2026-12-01 응답 지연)를 고정한다."""

    listings = {
        "KR": {"005930.KS": "삼성전자", "475350.KS": "RISE 버크셔포트폴리오TOP10"},
        "US": {"NVDA": "엔비디아", "BRK-B": "버크셔 해서웨이 B"},
    }

    def read(self, markets=("KR", "US")):
        return {market: self.listings[market] for market in markets}

    def test_a_code_or_a_korean_name_reads_only_the_korean_listing(self):
        self.assertEqual(candidate_markets("005930"), ("KR",))
        self.assertEqual(candidate_markets("삼성전자"), ("KR",))

    def test_a_ticker_reads_only_the_us_listing(self):
        self.assertEqual(candidate_markets("nvda"), ("US",))
        self.assertEqual(candidate_markets("$BRK.B"), ("US",))

    def test_a_narrowed_read_falls_back_to_every_listing(self):
        with patch.object(analysis, "universe", side_effect=self.read) as universe:
            self.assertEqual(lookup("NVDA"), [("US", "NVDA", "엔비디아")])
            self.assertEqual(universe.call_args_list, [call(("US",))])
        with patch.object(analysis, "universe", side_effect=self.read) as universe:
            # '버크셔'는 한글이라 국내 목록부터 읽지만, 부분 이름 일치만으로 답을 확정하지 않고
            # 예전처럼 두 시장을 모두 읽어 어느 종목인지 되물을 수 있어야 한다.
            found = lookup("버크셔")
            self.assertIn(("US", "BRK-B", "버크셔 해서웨이 B"), found)
            self.assertEqual([record.args for record in universe.call_args_list],
                             [(('KR',),), ()])

    def test_an_exact_name_reads_only_its_own_listing(self):
        with patch.object(analysis, "universe", side_effect=self.read) as universe:
            self.assertEqual(lookup("삼성전자"), [("KR", "005930.KS", "삼성전자")])
            self.assertEqual(universe.call_args_list, [call(("KR",))])


class ReplyTests(unittest.TestCase):
    def test_only_configured_chat_receives_one_analysis_result_before_acknowledgement(self):
        bot = Telegram("test", "10")
        bot.call = Mock(side_effect=[
            [message(4, 20, "다른 대화"), message(5, 10, "NVDA")], [], {}, [], [],
        ])
        analyse = Mock(return_value="관찰")
        self.assertEqual(handle_requests(bot, analyse), 1)
        analyse.assert_called_once_with("NVDA")
        self.assertEqual(bot.call.call_args_list, [
            call("getUpdates", http_timeout=12, timeout=0, limit=25, allowed_updates=["message"]),
            call("getUpdates", http_timeout=12, timeout=0, limit=1, allowed_updates=["message"],
                 offset=5),
            call("sendMessage", chat_id=10, text="관찰",
                 reply_parameters={"message_id": 105, "allow_sending_without_reply": True}),
            call("getUpdates", http_timeout=12, timeout=0, limit=1, allowed_updates=["message"],
                 offset=6),
        ])

    def test_failed_delivery_leaves_the_request_pending(self):
        bot = Telegram("test", "10")
        bot.call = Mock(side_effect=[[message(4, 10, "삼성전자")], TelegramError("unavailable")])
        with self.assertRaises(TelegramError):
            handle_requests(bot, Mock(return_value="관찰"))
        self.assertEqual([record.args[0] for record in bot.call.call_args_list],
                         ["getUpdates", "sendMessage"])

    def test_analysis_timeout_reports_status_before_acknowledgement(self):
        bot = Telegram("test", "10")
        bot.call = Mock(side_effect=[[message(4, 10, "삼성전자")], {}, []])
        analyse = Mock(side_effect=TimeoutExpired("analysis", 240))
        self.assertEqual(handle_requests(bot, analyse), 1)
        fallback, ack = bot.call.call_args_list[1:]
        self.assertIn("4분", fallback.kwargs["text"])
        self.assertEqual(ack.kwargs["offset"], 5)

    def test_a_question_that_takes_a_while_says_so_before_the_result(self):
        """3분 가까이 걸리는 질문에서 침묵하지 않는다(2026-12-01 "답장이 안 오네")."""
        bot = Telegram("test", "10")
        bot.call = Mock(side_effect=[[message(4, 10, "삼성전자")], {}, {}, []])
        analyse = Mock(side_effect=lambda query: (__import__("time").sleep(0.05), "관찰")[1])
        with patch("telegram_symbol_bot.ACK_DELAY_SECONDS", 0.001):
            self.assertEqual(handle_requests(bot, analyse), 1)
        texts = [record.kwargs["text"] for record in bot.call.call_args_list
                 if record.args[0] == "sendMessage"]
        self.assertEqual(len(texts), 2)
        self.assertIn("삼성전자 확인 중", texts[0])
        self.assertEqual(texts[1], "관찰")

    def test_check_does_not_acknowledge_an_authorized_pending_message(self):
        bot = Telegram("test", "10")
        bot.call = Mock(return_value=[message(4, 20, "NVDA"), message(5, 10, "삼성전자")])
        self.assertTrue(has_requests(bot))
        bot.call.assert_called_once_with("getUpdates", http_timeout=12, timeout=0, limit=25,
                                         allowed_updates=["message"])

    def test_a_long_poll_asks_telegram_to_hold_the_request_and_reads_for_longer(self):
        bot = Telegram("test", "10")
        payload = Mock(read=Mock(return_value=json.dumps({"ok": True, "result": []})))
        response = Mock(__enter__=Mock(return_value=payload), __exit__=Mock(return_value=False))
        with patch("telegram_symbol_bot.urlopen", return_value=response) as opened:
            self.assertEqual(bot.updates(timeout=25), [])
        request = opened.call_args.args[0]
        self.assertIn(b'"timeout": 25', request.data)
        self.assertEqual(opened.call_args.kwargs["timeout"], 35)


class Clock:
    """답장 창(window)이 실제로 기다리지 않고 끝나도록 시간을 앞으로만 민다."""

    def __init__(self, step=10.0):
        self.step = step
        self.now = 0.0

    def __call__(self):
        self.now += self.step
        return self.now


class ServeTests(unittest.TestCase):
    def test_a_message_that_arrives_during_the_window_is_answered_at_once(self):
        class Bot:
            def __init__(self):
                self.polls = []
                self.replies = []
                self.acknowledged = []

            def updates(self, offset=None, limit=25, timeout=0):
                self.polls.append(timeout)
                return [message(7, 10, "삼성전자")] if len(self.polls) == 1 else []

            def query(self, update):
                return "삼성전자"

            def acknowledge(self, update):
                self.acknowledged.append(update["update_id"])

            def reply(self, update, text):
                self.replies.append(text)

        bot = Bot()
        analyse = Mock(return_value="관찰")
        with patch("telegram_symbol_bot.time.monotonic", Clock()):
            self.assertEqual(serve(bot, analyse, window=30), 1)
        self.assertEqual(bot.replies, ["관찰"])
        self.assertEqual(bot.acknowledged, [7])
        # 창이 남은 시간만큼만 서버에 기다리게 한다(long polling).
        self.assertEqual(bot.polls, [20, 10])

    def test_the_window_closes_without_answering_when_nothing_arrives(self):
        class Bot:
            def __init__(self):
                self.polls = []

            def updates(self, offset=None, limit=25, timeout=0):
                self.polls.append(timeout)
                return []

        bot = Bot()
        with patch("telegram_symbol_bot.time.monotonic", Clock()):
            self.assertEqual(serve(bot, Mock(), window=30), 0)
        self.assertEqual(bot.polls, [20, 10])


class RenderTests(unittest.TestCase):
    def test_closed_market_plan_displays_yellow_and_verified_disclosure_displays_red(self):
        closed = datetime(2026, 11, 28, 14, tzinfo=KST)
        row = dict(market="KR", name="삼성전자", symbol="005930.KS",
                   indicators={"price": 179100, "data_date": "2026-11-27"},
                   preopen_signal={"strategy": "trend", "expires_session": "2026-11-30"})
        text = render(row, closed)
        self.assertTrue(text.startswith("🟡"))
        self.assertIn("정규장 종료·휴장", text)
        self.assertIn("2026-11-27", text)
        row["nonchart_risk"] = {"title": "유상증자 결정"}
        self.assertTrue(render(row, closed).startswith("🔴"))


if __name__ == "__main__":
    unittest.main()
