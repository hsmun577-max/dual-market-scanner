import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import telegram_holdings as holdings
from telegram_symbol_bot import Telegram, handle_requests


AT = datetime(2026, 12, 7, 1, tzinfo=timezone.utc)


def signal(symbol="005930.KS", market="KR", **changes):
    row = dict(market=market, symbol=symbol, name=symbol, entry=100,
               entry_session="2026-12-04", entry_at="2026-12-04T09:25:00+09:00",
               entry_assumption=holdings.SIGNAL_ASSUMPTION,
               exit_contract=dict(stop_pct=.03, take_profit_pct=.06, hold_sessions=5))
    return dict(row, **changes)


def update(chat_id=10, chat_type="private", text="보유", bot_sender=False):
    return {"update_id": 1, "message": {"message_id": 2,
            "chat": {"id": chat_id, "type": chat_type}, "from": {"is_bot": bot_sender},
            "text": text}}


class HoldingsTests(unittest.TestCase):
    def test_multi_market_old_entry_is_never_resurrected_by_overlapping_artifact(self):
        stock = signal()
        out = signal("AAPL", "US")
        valid = signal("NVDA", "US")
        plan = signal("263860.KQ", entry_assumption="plan_limit_not_confirmed_fill")
        states = [dict(positions=[stock, out, plan], sent_exits={holdings.position_key(out): "2026-12-04"}),
                  dict(positions=[out, valid, dict(stock, entry_at="2026-12-04T09:55:00+09:00")])]
        self.assertEqual(holdings.merged_positions(states, AT), [stock, valid])

    def test_only_definitive_signal_evaluations_can_close(self):
        open_positions = [signal(), signal("005935.KS"), signal("263860.KQ")]
        outcomes = [dict(open_positions[0], status="exited"),
                    dict(open_positions[1], status="exited", provisional=True),
                    dict(open_positions[2], status="exited", entry_assumption="plan_limit_not_confirmed_fill")]
        self.assertEqual(holdings.merged_positions([
            dict(positions=open_positions, evaluated=outcomes)], AT), open_positions[1:])

    def test_expired_unverified_and_future_signal_rows_are_omitted(self):
        unknown = signal(entry_at=None)
        future = signal(entry_at="2026-12-09T09:25:00+09:00")
        old = signal(entry_at="2026-11-15T09:25:00+09:00", entry_session="2026-11-15")
        self.assertEqual(holdings.merged_positions([dict(positions=[unknown, future, old])], AT), [])

    def test_prices_and_profit_are_labelled_as_simulation_and_sales_remain_blank(self):
        states = [dict(positions=[signal(), signal("NVDA", "US")])]
        load = Mock(return_value=(states, AT, True))
        quotes = Mock(return_value=[(108, "12/07 09:55 장중 조회", AT), (98, "12/04 종가", AT)])
        text = holdings.reply(AT, load, quotes)
        self.assertIn("실제 체결 미확인", text)
        self.assertIn("매수가(신호) 100원", text)
        self.assertIn("목표 106원 · 손절 97원", text)
        self.assertIn("매도가 없음", text)
        self.assertIn("가정 수익률 +8.00%", text)
        self.assertIn("가정 수익률 -2.00%", text)
        self.assertIn("$98.00 (12/04 종가)", text)

    def test_pre_entry_price_never_becomes_current_return(self):
        load = Mock(return_value=([dict(positions=[signal()])], AT, True))
        tick = Mock(return_value=[(110, "종가", AT - timedelta(days=5))])
        self.assertIn("시세·수익률 미확인", holdings.reply(AT, load, tick))

    def test_unavailable_and_verified_empty_are_distinct(self):
        quotes = Mock()
        self.assertIn("기록을 확인할 수", holdings.reply(AT, lambda at: ([], None, False), quotes))
        self.assertIn("일부 감시 기록", holdings.reply(AT, lambda at: ([], AT, False), quotes))
        self.assertIn("확인된 보유 감시 종목이 없어요", holdings.reply(
            AT, lambda at: ([], AT, True), quotes))
        quotes.assert_not_called()

    def test_github_unfinished_source_is_not_counted_as_definitive(self):
        def run(command, **kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps([
                dict(status="in_progress", conclusion="", createdAt="2026-12-07T00:30:00Z")]))
        records = holdings._unfinished("kis-intraday.yml", run)
        self.assertEqual(records, [AT - timedelta(minutes=30)])

    def test_holdings_reply_in_configured_private_chat_only(self):
        bot = Telegram("test", "10")
        for request in (update(chat_id=20), update(chat_type="group"), update(bot_sender=True),
                        update(chat_type="supergroup", text="/holdings@bot")):
            self.assertIsNone(bot.query(request))
        bot.call = Mock(side_effect=[[update()], {}, []])
        analyse = Mock()
        with patch("telegram_symbol_bot.holdings_with_deadline", return_value="감시 결과") as command:
            self.assertEqual(handle_requests(bot, analyse), 1)
        command.assert_called_once()
        analyse.assert_not_called()
        self.assertEqual(bot.call.call_args_list[1].kwargs["text"], "감시 결과")

    def test_symbol_worker_does_not_receive_actions_token(self):
        with patch.dict("os.environ", {"GH_TOKEN":"test", "TELEGRAM_CHAT_ID":"10"}), \
                patch("telegram_symbol_bot.subprocess.run", return_value=Mock(stdout='"reply"')) as run:
            from telegram_symbol_bot import analyse_with_deadline, holdings_with_deadline
            analyse_with_deadline("NVDA")
            holdings_with_deadline()
        symbol, tracked = [x.kwargs["env"] for x in run.call_args_list]
        self.assertNotIn("GH_TOKEN", symbol)
        self.assertEqual(tracked.get("GH_TOKEN"), "test")
        self.assertNotIn("TELEGRAM_CHAT_ID", tracked)


if __name__ == "__main__":
    unittest.main()
