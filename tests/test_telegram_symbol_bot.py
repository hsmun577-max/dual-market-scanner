"""텔레그램 종목 분석 답장: 요청 확인·응답·확인(ack) 순서를 검증한다.

다른 회귀 테스트와 같은 `unittest` 형식이어야 한다. CI(`complete-pipeline-check.yml`)는
`for test_file in tests/test_*.py; do PYTHONPATH=. python "$test_file"; done`으로 각 파일을
직접 실행하므로, `pytest`만 있으면 도는 이 파일은 import 단계에서 실패해 파이프라인 검증
전체를 죽였다(2026-11-28~29 7회 연속 실패). `pytest`가 설치된 환경에서도 그대로 수집된다.
"""
import unittest
from datetime import datetime
from subprocess import TimeoutExpired
from unittest.mock import Mock, call

from telegram_symbol_analysis import KST, matches, render
from telegram_symbol_bot import Telegram, TelegramError, handle_requests, has_requests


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


class ReplyTests(unittest.TestCase):
    def test_only_configured_chat_receives_one_analysis_result_before_acknowledgement(self):
        bot = Telegram("test", "10")
        bot.call = Mock(side_effect=[
            [message(4, 20, "다른 대화"), message(5, 10, "NVDA")], [], {}, [],
        ])
        analyse = Mock(return_value="관찰")
        self.assertEqual(handle_requests(bot, analyse), 1)
        analyse.assert_called_once_with("NVDA")
        self.assertEqual(bot.call.call_args_list, [
            call("getUpdates", timeout=0, limit=25, allowed_updates=["message"]),
            call("getUpdates", timeout=0, limit=1, allowed_updates=["message"], offset=5),
            call("sendMessage", chat_id=10, text="관찰",
                 reply_parameters={"message_id": 105, "allow_sending_without_reply": True}),
            call("getUpdates", timeout=0, limit=1, allowed_updates=["message"], offset=6),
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

    def test_check_does_not_acknowledge_an_authorized_pending_message(self):
        bot = Telegram("test", "10")
        bot.call = Mock(return_value=[message(4, 20, "NVDA"), message(5, 10, "삼성전자")])
        self.assertTrue(has_requests(bot))
        bot.call.assert_called_once_with("getUpdates", timeout=0, limit=25,
                                         allowed_updates=["message"])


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
