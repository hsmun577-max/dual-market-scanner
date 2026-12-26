import re
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import continuation_model
from candidate_selection import MIN_AVERAGE_TURNOVER
from kis_intraday import exit_watch, format_exit_watch, protective_stop

KST = timezone(timedelta(hours=9))
T0 = datetime(2026, 11, 20, 9, 30, tzinfo=KST)
ROOT = Path(__file__).resolve().parent.parent


def bars(prices):
    return {slot: dict(high=price, low=price, close=price, volume=100)
            for slot, price in enumerate(prices)}


class ExitWatchWithoutAStop(unittest.TestCase):
    def test_a_row_without_a_usable_stop_is_not_read_as_the_fund_stop(self):
        opening = {"005930": bars([10000, 10000])}
        for stop in (None, 0, 10500.0, "9700"):
            candidate = ("005930", 2.0, 0.1, 10100.0, 10000.0, stop, None)
            decisions = exit_watch([candidate], opening, {"005930": bars([9750])}, T0)
            self.assertEqual(decisions[0]["decision"],
                             dict(action="unknown", reason="missing_fixed_stop"), stop)
            self.assertNotIn("stop_pct", decisions[0])
            self.assertIn("손절 기준 미확인", format_exit_watch("KRX", decisions, T0))

    def test_a_stock_stop_still_comes_from_the_signal(self):
        candidate = ("005930", 2.0, 0.1, 10100.0, 10000.0, 9700.0, (10600.0, "시나리오"))
        decisions = exit_watch([candidate], {"005930": bars([10000, 10000])},
                               {"005930": bars([9750])}, T0)
        self.assertEqual(decisions[0]["stop_pct"], 0.03)
        self.assertEqual(decisions[0]["decision"]["reason"], "fixed_hold")


class ProtectiveStopUsesTheInstrumentStop(unittest.TestCase):
    SUPPORT = {2: {"low": 9750}}

    def test_stop_pct_is_required(self):
        with self.assertRaises(TypeError):
            protective_stop(self.SUPPORT, 10000, 9990, False)

    def test_a_stock_accepts_support_between_two_and_three_percent(self):
        # support 9,750 -> stop 9,740 (-2.6%): inside the stock's -3%, outside a fund's -2%.
        self.assertEqual(protective_stop(self.SUPPORT, 10000, 9990, False, 0.03), 9740.0)
        self.assertIsNone(protective_stop(self.SUPPORT, 10000, 9990, False, 0.02))


class LiquidityFloorStaysOneNumber(unittest.TestCase):
    def test_closing_watch_reads_the_shared_floor(self):
        source = (ROOT / "closing_watch.py").read_text(encoding="utf-8")
        self.assertNotIn("4_000_000_000", source)
        self.assertIn('MIN_AVERAGE_TURNOVER["KR"]', source)

    def test_pinned_research_floors_equal_the_live_floor(self):
        # Research/backtest constants stay pinned so a live change cannot silently rewrite a
        # published model, but they must not drift unnoticed either.
        self.assertEqual(continuation_model.VOLUME_MIN, MIN_AVERAGE_TURNOVER["KR"])
        source = (ROOT / "backtest_prebreak.py").read_text(encoding="utf-8")
        literals = {int(v.replace("_", "")) for v in re.findall(r"<\s*(\d[\d_]{8,})", source)}
        self.assertEqual(literals, {MIN_AVERAGE_TURNOVER["KR"]})


if __name__ == "__main__":
    unittest.main()
