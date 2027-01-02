"""보유 종목 직접 등록(2026-12-29): 명령 해석, 암호화 저장, 손절·20일선 표시를 고정한다."""
import base64
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

import manual_holdings as mh
from telegram_symbol_bot import HoldingCommand, Telegram
import telegram_holdings
from telegram_text import ordered_report

AT = datetime(2026, 12, 29, 1, 30, tzinfo=timezone.utc)
LISTING = ("KR", "237690.KQ", "에스티팜")
KEY = mh.key_from_token("123:test-token")


def memory_store(rows=None):
    box = dict(rows=list(rows or []), sha=None, saves=0)

    def read():
        return list(box["rows"]), box["sha"]

    def write(rows, sha):
        box.update(rows=list(rows), sha="next", saves=box["saves"] + 1)
    return box, (read, write)


def one_listing(query):
    return [LISTING] if query in {"에스티팜", "237690"} else []


class ParseTests(unittest.TestCase):
    def test_buy_with_price_forms(self):
        self.assertEqual(mh.parse_command("매수 에스티팜 84348"), ("add", "에스티팜", 84348.0))
        self.assertEqual(mh.parse_command("매수 에스티팜 84,348원"), ("add", "에스티팜", 84348.0))
        self.assertEqual(mh.parse_command("/buy NVDA $182.5"), ("add", "NVDA", 182.5))
        self.assertEqual(mh.parse_command("매수 삼성전자 우 61000"), ("add", "삼성전자 우", 61000.0))

    def test_missing_or_bad_price_asks_for_the_form(self):
        for text in ("매수", "매수 에스티팜", "매수 에스티팜 싸게", "매수 에스티팜 0"):
            self.assertEqual(mh.parse_command(text), ("help", None, None))

    def test_sell_and_ordinary_text(self):
        self.assertEqual(mh.parse_command("매도 에스티팜"), ("remove", "에스티팜", None))
        self.assertIsNone(mh.parse_command("에스티팜"))
        self.assertIsNone(mh.parse_command("매수신호 왜 없어"))


class StorageTests(unittest.TestCase):
    def test_round_trip_is_not_plain_text(self):
        rows = [mh.holding_row(LISTING, 84348, AT)]
        blob = mh.encrypt(rows, KEY)
        self.assertNotIn("에스티팜".encode(), blob)
        self.assertNotIn(b"84348", blob)
        self.assertEqual(mh.decrypt(blob, KEY), rows)
        with self.assertRaises(mh.HoldingsError):
            mh.decrypt(blob, mh.key_from_token("other"))

    def test_load_missing_file_is_empty_and_save_sends_sha(self):
        calls = []

        def runner(args, **kw):
            calls.append((args, kw.get("input")))
            if "PUT" in args:
                return SimpleNamespace(returncode=0, stdout="{}", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
        self.assertEqual(mh.load(KEY, runner), ([], None))
        mh.save([mh.holding_row(LISTING, 84348, AT)], "abc", KEY, runner)
        body = json.loads(calls[-1][1])
        self.assertEqual((body["branch"], body["sha"]), (mh.BRANCH, "abc"))
        self.assertEqual(mh.decrypt(base64.b64decode(body["content"]), KEY)[0]["symbol"], "237690.KQ")

    def test_load_other_failure_raises(self):
        runner = lambda args, **kw: SimpleNamespace(returncode=1, stdout="", stderr="HTTP 500")
        with self.assertRaises(mh.HoldingsError):
            mh.load(KEY, runner)


class CommandTests(unittest.TestCase):
    def test_register_uses_stock_stop_and_replaces_price(self):
        box, store = memory_store()
        text = mh.run_command("add", "에스티팜", 84348, AT, store=store, lookup=one_listing)
        self.assertIn("손절 81,818원 (−3%)", text)
        self.assertEqual(box["rows"][0]["stop_pct"], 0.03)
        text = mh.run_command("add", "237690", 85000, AT, store=store, lookup=one_listing)
        self.assertIn("매수가를 바꿨어요", text)
        self.assertEqual([r["entry"] for r in box["rows"]], [85000.0])

    def test_fund_uses_two_percent(self):
        box, store = memory_store()
        lookup = lambda q: [("KR", "069500.KS", "KODEX 200")]
        mh.run_command("add", "KODEX 200", 40000, AT, store=store, lookup=lookup)
        self.assertEqual(box["rows"][0]["stop_pct"], 0.02)

    def test_unknown_name_saves_nothing(self):
        box, store = memory_store()
        self.assertIn("찾지 못했어요", mh.run_command("add", "없는회사", 1000, AT, store=store, lookup=one_listing))
        self.assertEqual(box["saves"], 0)

    def test_remove_by_name_or_code(self):
        box, store = memory_store([mh.holding_row(LISTING, 84348, AT)])
        self.assertIn("해제했어요", mh.run_command("remove", "237690", None, AT, store=store, lookup=one_listing))
        self.assertEqual(box["rows"], [])
        self.assertIn("없어요", mh.run_command("remove", "에스티팜", None, AT, store=store, lookup=one_listing))


class EvaluationTests(unittest.TestCase):
    def rows(self, price, ma20):
        rows = [mh.holding_row(LISTING, 84348, AT)]
        quotes = lambda rows, at: [(price, "12/29 10:30 장중 조회", at)]
        return mh.evaluate(rows, AT, quotes=quotes, averages=lambda row, at: ma20)

    def test_holding_above_stop_has_no_alert(self):
        line, = mh.compact_lines(self.rows(85600, 83000))
        self.assertTrue(line.startswith("• 에스티팜 (237690) · 직접 등록"))
        self.assertIn("+1.48%", line)

    def test_stop_and_ma20_break_raise_an_alert_at_the_top(self):
        rows = self.rows(81500, 83000)
        line, = mh.compact_lines(rows)
        self.assertTrue(line.startswith("🚨"))
        self.assertIn("손절가 81,818원 도달", line)
        self.assertIn("20일선 83,000원 아래", line)
        text = ordered_report(None, [], "KR", decision=["확정 신호 없음"], positions=[line], concise_gaps=True)
        # 첫 줄은 시장 배지, 그 아래 첫 섹션이 매도 검토 경고다.
        self.assertTrue(text.startswith("🇰🇷 국장"))
        self.assertIn("🚨 보유 종목 매도 검토", text)
        self.assertLess(text.index("🚨 보유 종목 매도 검토"), text.index("④ 매수 신호"))
        self.assertIn("🚨 손절가", "\n".join(mh.detail_lines(rows)).replace("🚨 에스티팜", ""))

    def test_reply_shows_own_holdings_even_without_scanner_records(self):
        text = telegram_holdings.reply(AT, load=lambda at: ([], None, False), lookup=lambda r, a: [],
                                       manual=lambda market, at, compact: ["직접 등록한 보유 1건"])
        self.assertTrue(text.startswith("직접 등록한 보유 1건"))
        self.assertIn("스캐너 보유 기록을 확인할 수 없어요", text)

    def test_intraday_rows_put_own_holdings_first(self):
        rows = telegram_holdings.compact_report_rows(
            "KR", AT, load=lambda at: ([], None, False), manual=lambda market, at, compact: ["• 에스티팜"])
        self.assertEqual(rows, ["• 에스티팜"])


class BotTests(unittest.TestCase):
    def update(self, text, chat_type="private"):
        return {"update_id": 1, "message": {"message_id": 2, "text": text,
                                            "chat": {"id": 7, "type": chat_type}, "from": {}}}

    def test_private_commands_only(self):
        bot = Telegram("token", "7")
        query = bot.query(self.update("매수 에스티팜 84348"))
        self.assertIsInstance(query, HoldingCommand)
        self.assertEqual(tuple(query), ("add", "에스티팜", 84348.0))
        self.assertIsNone(bot.query(self.update("매수 에스티팜 84348", "group")))
        self.assertEqual(bot.query(self.update("에스티팜")), "에스티팜")


class AfterHoursQuoteTests(unittest.TestCase):
    """NXT 애프터장(15:40–20:00) 시세로 보유 수익률을 본다(2026-12-29 요청)."""
    AFTER = datetime(2026, 12, 29, 7, 10, tzinfo=timezone.utc)   # 16:10 KST, a KRX session day

    def test_window(self):
        self.assertTrue(telegram_holdings.nxt_after_hours("KR", self.AFTER))
        self.assertFalse(telegram_holdings.nxt_after_hours("KR", datetime(2026, 12, 29, 6, 35, tzinfo=timezone.utc)))
        self.assertFalse(telegram_holdings.nxt_after_hours("KR", datetime(2026, 12, 29, 11, 5, tzinfo=timezone.utc)))
        self.assertFalse(telegram_holdings.nxt_after_hours("US", self.AFTER))
        self.assertFalse(telegram_holdings.nxt_after_hours("KR", datetime(2026, 12, 27, 7, 10, tzinfo=timezone.utc)))

    def test_after_hours_uses_the_nxt_book(self):
        from unittest.mock import patch
        book = dict(bid=79300, ask=79400, price=79400, spread_pct=0.13)
        with patch("rest_fallback.domestic_quote", return_value=book) as quote:
            value, label, _ = telegram_holdings.quote_for("KR", "272210.KS", self.AFTER, client=object())
        self.assertEqual(quote.call_args.kwargs["market"], "NXT")
        self.assertEqual(value, 79400)
        self.assertIn("NXT 애프터장", label)


if __name__ == "__main__":
    unittest.main()
