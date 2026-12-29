import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import rest_fallback
from rest_fallback import bars_from_rows
from provider_retry import call, transient
from sec_financials import financials

KST = ZoneInfo("Asia/Seoul")
OPENS = datetime(2026, 11, 20, 9, 0, tzinfo=KST)
CLOSES = OPENS + timedelta(minutes=15)


def domestic_row(day, clock, price, volume, high=None, low=None):
    return {"stck_bsop_date": day, "stck_cntg_hour": clock, "stck_prpr": str(price),
            "cntg_vol": str(volume), "stck_hgpr": str(high or price),
            "stck_lwpr": str(low or price)}


class RestFallbackTests(unittest.TestCase):
    def test_one_minute_rows_become_three_five_minute_bars(self):
        rows = [domestic_row("20261120", "090001", 100, 10, high=101, low=99),
                domestic_row("20261120", "090400", 103, 20, high=104, low=100),
                domestic_row("20261120", "090501", 99, 30, high=100, low=98),
                domestic_row("20261120", "091001", 105, 40),
                domestic_row("20261120", "091501", 120, 50)]
        bars = bars_from_rows(list(reversed(rows)) + [rows[1]], OPENS, CLOSES, KST,
                              date_keys=("stck_bsop_date",), time_keys=("stck_cntg_hour",),
                              price_keys=("stck_prpr",), volume_keys=("cntg_vol",),
                              high_keys=("stck_hgpr",), low_keys=("stck_lwpr",))
        self.assertEqual(sorted(bars), [0, 1, 2])
        self.assertEqual(bars[0]["high"], 104)
        self.assertEqual(bars[0]["low"], 99)
        self.assertEqual(bars[0]["close"], 103)
        self.assertEqual(bars[0]["volume"], 30)
        self.assertEqual(bars[2]["volume"], 40)
        # 09:15 is the decision time, not part of the three opening bars.
        self.assertEqual([row for row, bar in bars.items() if bar["close"] == 120], [])

    def test_rows_outside_the_window_and_without_values_are_dropped(self):
        rows = [domestic_row("20261120", "085900", 100, 10),
                domestic_row("20261120", "090100", 0, 10),
                domestic_row("20261120", "090200", 100, 10)]
        bars = bars_from_rows(rows, OPENS, CLOSES, KST,
                              date_keys=("stck_bsop_date",), time_keys=("stck_cntg_hour",),
                              price_keys=("stck_prpr",), volume_keys=("cntg_vol",),
                              high_keys=("stck_hgpr",), low_keys=("stck_lwpr",))
        self.assertEqual(sorted(bars), [0])

    def test_domestic_minute_request_includes_exchange_and_decision_time(self):
        with patch("rest_fallback._get", return_value={}) as get:
            for market, code in (("KRX", "J"), ("NXT", "NX")):
                rest_fallback.domestic_bars(Mock(), "005930", OPENS, CLOSES, market=market)
                self.assertEqual(get.call_args.args[-1]["FID_COND_MRKT_DIV_CODE"], code)
                self.assertEqual(get.call_args.args[-1]["FID_INPUT_HOUR_1"], "091500")

    def test_domestic_quote_reads_the_order_book_endpoint(self):
        client = Mock(headers={})
        book = {"output1": {"askp1": "79200", "bidp1": "79100"}, "output2": {"stck_prpr": "79100"}}
        with patch("rest_fallback._get", return_value=book) as get:
            quote = rest_fallback.domestic_quote(client, "272210")
        self.assertEqual(get.call_args.args[2], "FHKST01010200")
        self.assertEqual((quote["ask"], quote["bid"], quote["price"]), (79200, 79100, 79100))
        self.assertAlmostEqual(quote["spread_pct"], 100 * 200 / 158300, places=4)

    def test_inquire_price_alone_has_no_book_and_gives_no_quote(self):
        # The real FHKST01010100 output: a last price but no askp1/bidp1.
        price_only = {"output": {"stck_prpr": "79100", "prdy_vrss": "9000"}}
        with patch("rest_fallback._get", return_value=price_only):
            self.assertIsNone(rest_fallback.domestic_quote(Mock(headers={}), "272210"))

    def test_last_price_falls_back_to_inquire_price(self):
        responses = {"FHKST01010200": {"output1": {"askp1": "101", "bidp1": "100"}, "output2": {}},
                     "FHKST01010100": {"output": {"stck_prpr": "100"}}}
        with patch("rest_fallback._get", side_effect=lambda c, path, tr, params, **kw: responses[tr]):
            self.assertEqual(rest_fallback.domestic_quote(Mock(headers={}), "005930")["price"], 100)

    def test_domestic_quote_requires_a_real_ask_and_bid(self):
        with _patched_get({"output1": {"askp1": "0", "bidp1": "0"}, "output2": {"stck_prpr": "100"}}):
            self.assertIsNone(rest_fallback.domestic_quote(Mock(headers={}), "005930"))


class _patched_get:
    """Patch the REST request inside rest_fallback for one call."""

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        import rest_fallback as module
        self._original = module._get
        self.response = Mock(status_code=200)
        module._get = lambda *args, **kwargs: self.body
        return self.body

    def __exit__(self, *args):
        import rest_fallback as module
        module._get = self._original
        return False


class ValuationTests(unittest.TestCase):
    def frame(self, values):
        import pandas as pd
        columns = pd.to_datetime(["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"])
        return pd.DataFrame([values], index=["DilutedEPS"], columns=columns)

    def test_four_reported_quarters_give_trailing_eps(self):
        import kis_intraday as k
        frame = self.frame([1.4, 1.2, 1.0, 0.8])
        frame.loc["TotalRevenue"] = [100, 90, 80, 70]
        frame.loc["OperatingIncome"] = [15, 12, 10, 8]
        self.assertAlmostEqual(k.trailing_eps(frame, datetime(2026, 11, 20).date()), 4.4)
        result = k.company_financials(frame, datetime(2026, 11, 20).date())
        self.assertAlmostEqual(result["trailing_eps"], 4.4)
        self.assertIn("four quarters", result["eps_source"])

    def test_three_quarters_or_a_loss_never_become_a_trailing_multiple(self):
        import kis_intraday as k
        import pandas as pd
        frame = pd.DataFrame([[1.0, None, None, None]], index=["DilutedEPS"],
                             columns=pd.to_datetime(["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"]))
        self.assertIsNone(k.trailing_eps(frame, datetime(2026, 11, 20).date()))
        loss = self.frame([-3.0, 1.0, 1.0, 1.0])
        self.assertIsNone(k.trailing_eps(loss, datetime(2026, 11, 20).date()))

    def test_the_last_close_fills_a_missing_multiple(self):
        import kis_intraday as k
        from zoneinfo import ZoneInfo
        snapshot = dict(trailing_eps=4.4, price_indicators=dict(price=56.0),
                        valuation_observed_at=None)
        k.apply_derived_valuation(snapshot, datetime(2026, 11, 20, 9, tzinfo=ZoneInfo("Asia/Seoul")))
        self.assertAlmostEqual(snapshot["trailing_pe"], 56 / 4.4)
        self.assertIn("reported four-quarter EPS", snapshot["valuation_source"])
        kept = dict(trailing_pe=20.0, trailing_eps=4.4, price_indicators=dict(price=56.0))
        k.apply_derived_valuation(kept, datetime(2026, 11, 20, 9, tzinfo=ZoneInfo("Asia/Seoul")))
        self.assertEqual(kept["trailing_pe"], 20.0)

    def test_an_empty_quote_summary_is_asked_again(self):
        import kis_intraday as k
        answers = [{}, dict(trailingPE=20.0)]
        ticker = Mock()
        ticker.get_info.side_effect = lambda: answers.pop(0)
        info = k.observed_info(ticker)
        self.assertEqual(info["trailingPE"], 20.0)
        self.assertEqual(ticker.get_info.call_count, 2)


class ProviderRetryTests(unittest.TestCase):
    def test_a_throttle_is_retried_and_the_second_answer_is_used(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("YFRateLimitError: too many requests")
            return "ok"

        self.assertEqual(call(flaky, attempts=3, backoff=(0, 0)), "ok")
        self.assertEqual(len(calls), 2)

    def test_a_missing_symbol_is_not_retried(self):
        calls = []

        def missing():
            calls.append(1)
            raise RuntimeError('HTTP Error 404: No fundamentals data found for symbol: FLIN')

        with self.assertRaises(RuntimeError):
            call(missing, attempts=3, backoff=(0, 0))
        self.assertEqual(len(calls), 1)

    def test_a_locked_cache_is_transient(self):
        self.assertTrue(transient(Exception("OperationalError('database is locked')")))
        self.assertFalse(transient(ValueError("empty download")))


def companyfacts():
    us = "USD"

    def duration(start, end, value):
        return {"start": start, "end": end, "val": value, "filed": "2026-11-01", "fy": 2026, "fp": "Q3", "form": "10-Q"}

    def instant(end, value):
        return {"end": end, "val": value, "filed": "2026-11-01", "fy": 2026, "fp": "Q3", "form": "10-Q"}

    return {"facts": {"us-gaap": {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {us: [
            duration("2025-07-01", "2025-09-30", 1000),
            duration("2026-07-01", "2026-09-30", 1200)]}},
        "OperatingIncomeLoss": {"units": {us: [
            duration("2025-07-01", "2025-09-30", 100),
            duration("2026-07-01", "2026-09-30", 180)]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {us: [
            duration("2026-07-01", "2026-09-30", 220)]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {us: [
            duration("2026-07-01", "2026-09-30", 40)]}},
        "StockholdersEquity": {"units": {us: [instant("2026-09-30", 2000)]}},
        "LongTermDebtNoncurrent": {"units": {us: [instant("2026-09-30", 600)]}},
        "LongTermDebtCurrent": {"units": {us: [instant("2026-09-30", 100)]}},
        "CashAndCashEquivalentsAtCarryingValue": {"units": {us: [instant("2026-09-30", 300)]}},
        "EarningsPerShareDiluted": {"units": {"USD/shares": [
            duration("2025-10-01", "2025-12-31", 0.8),
            duration("2025-12-31", "2026-03-31", 1),
            duration("2026-04-01", "2026-06-30", 1.2),
            duration("2026-07-01", "2026-09-30", 1.4)]}},
    }}}


class SecFinancialsTests(unittest.TestCase):
    def test_reported_quarter_is_read_with_its_comparative_period(self):
        result = financials(companyfacts(), datetime(2026, 11, 20).date())
        self.assertEqual(result["quarter"], "2026-09")
        self.assertEqual(result["revenue_amount"], 1200)
        self.assertEqual(result["operating_margin_pct"], 15)
        self.assertAlmostEqual(result["revenue_yoy_pct"], 20)
        self.assertAlmostEqual(result["operating_margin_yoy_pp"], 5)
        self.assertAlmostEqual(result["operating_cash_conversion"], 220 / 180)
        self.assertAlmostEqual(result["free_cash_flow_margin_pct"], 100 * 180 / 1200)
        self.assertAlmostEqual(result["net_debt_to_equity"], (700 - 300) / 2000)
        self.assertEqual(result["financial_source"], "SEC XBRL companyfacts")

    def test_missing_statement_is_not_invented(self):
        document = companyfacts()
        document["facts"]["us-gaap"].pop("OperatingIncomeLoss")
        self.assertEqual(financials(document, datetime(2026, 11, 20).date()), {})

    def test_a_period_that_has_not_ended_is_not_used(self):
        document = companyfacts()
        for row in document["facts"]["us-gaap"]["RevenueFromContractWithCustomerExcludingAssessedTax"]["units"]["USD"]:
            row["end"] = "2027-01-31"
            row["start"] = "2026-11-01"
        self.assertEqual(financials(document, datetime(2026, 11, 20).date()), {})

    def test_trailing_four_quarter_eps_uses_only_reported_quarters(self):
        result = financials(companyfacts(), datetime(2026, 11, 20).date(), price=56.0)
        self.assertEqual(result["trailing_eps"], 4.4)
        self.assertAlmostEqual(result["trailing_pe"], 56 / 4.4)
        self.assertIn("four-quarter EPS", result["valuation_source"])


if __name__ == "__main__":
    unittest.main()


def test_us_one_level_book_uses_correct_request_and_preserves_provider_time():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now=datetime(2026,12,9,4,50,4,tzinfo=ZoneInfo("America/New_York"))
    body={"output1":{"rsym":"DAMSSOXS","last":"56","dymd":"20261209","dhms":"045002"},
          "output2":[{"pbid1":"55.99","pask1":"56.01"}]}
    book=rest_fallback.parse_overseas_quote(body,"SOXS","AMS",now)
    assert book["price"]==56 and book["bid"]==55.99 and book["ask"]==56.01
    assert book["event_time"]==now.replace(second=2).isoformat()
    assert rest_fallback.fresh_quote(book,now)
    assert not rest_fallback.fresh_quote(book,now.replace(second=20))
    with patch("rest_fallback._get",return_value=body) as request:
        assert rest_fallback.overseas_quote(Mock(),"SOXS","AMS") is not None
        assert request.call_args.args[1:]==(
          "/uapi/overseas-price/v1/quotations/inquire-asking-price","HHDFS76200100",
          {"AUTH":"","EXCD":"AMS","SYMB":"SOXS"})


def test_us_quote_missing_or_wrong_timestamp_is_not_fresh():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now=datetime(2026,12,9,4,50,4,tzinfo=ZoneInfo("America/New_York"))
    body={"output1":{"rsym":"DNASNVDA","dymd":"20261208","dhms":"045002"},
          "output2":{"pask1":"129.19","pbid1":"129.18"}}
    result=rest_fallback.parse_overseas_quote(body,"NVDA","NAS",now)
    assert result["ask"]==129.19
    assert not rest_fallback.fresh_quote(result,now)
    assert rest_fallback.parse_overseas_quote(
        {"output2":{"rsym":"DNASAAPL","pask1":"129.19","pbid1":"129.18"}},"NVDA","NAS",now) is None
