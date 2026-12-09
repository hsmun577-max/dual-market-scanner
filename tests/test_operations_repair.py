from datetime import date, datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pandas as pd

import daily_price_retry
import kr_index_prices
import scanner
import us_premarket_context as pre

KST = ZoneInfo("Asia/Seoul")


def test_korean_index_lag_counts_sessions_and_never_looks_ahead(monkeypatch):
    scanner._market_index_refresh_cache.clear()
    prices = pd.DataFrame({"Close": range(100, 130)}, index=pd.bdate_range(end="2026-12-08", periods=30))
    monkeypatch.setattr(scanner, "download_prices", lambda *a, **k: prices)
    monkeypatch.setattr(kr_index_prices, "naver_closes", lambda *a: pd.DataFrame())
    dated = ["2026-12-09"] * 30 + ["2026-12-08", "2026-12-07", "2026-12-10"]
    report = {"results": [{"market": "KR", "symbol": f"{i:06}.KS",
                           "indicators": {"data_date": d}}
                          for i, d in enumerate(dated)]}
    result = scanner.refresh_market_index(report, "KR", datetime(2026, 12, 10, 8, 50, tzinfo=KST))
    assert result[0]["index_date"] == "2026-12-08"
    assert result[0]["lag_sessions"] == 1
    indicators = [r["indicators"] for r in report["results"]]
    assert indicators[0]["market_lag_sessions"] == 1
    assert indicators[-3]["market_lag_sessions"] == 0
    assert indicators[-2]["market_ma20_date"] == "2026-12-07"
    assert "market_ma20_date" not in indicators[-1]


def test_korean_secondary_ignores_live_and_future_bar():
    rows = [{"localTradedAt": str(day.date()), "openPrice": "1,250", "highPrice": "1,300",
             "lowPrice": "1,240", "closePrice": "1,290"}
            for day in pd.bdate_range(end="2026-12-10", periods=26)]
    response = Mock()
    response.json.return_value = rows
    request = Mock(return_value=response)
    prices = kr_index_prices.naver_closes("^KQ11", date(2026, 12, 8), request=request)
    assert prices.index[-1].date() == date(2026, 12, 8)
    assert prices.Close.iloc[-1] == 1290
    assert "KOSDAQ" in request.call_args.args[0]


def test_yahoo_alternate_rejects_mismatched_symbol_and_adjusts_prices():
    response = Mock()
    stamp = datetime(2026, 12, 9, 9, 30, tzinfo=pre.ET).timestamp()
    row = {"meta": {"symbol": "TEST", "dataGranularity": "1d"}, "timestamp": [stamp],
           "indicators": {"quote": [{"open": [100], "high": [106], "low": [99], "close": [104],
                                     "volume": [10000]}], "adjclose": [{"adjclose": [52]}]}}
    response.json.return_value = {"chart": {"result": [row]}}
    request = Mock(return_value=response)
    assert daily_price_retry.load("WRONG", "US", request=request) is None
    assert daily_price_retry.load("TEST", "US", request=request).iloc[0].to_dict() == {
        "Open": 50, "High": 53, "Low": 49.5, "Close": 52, "Volume": 10000}
    picked = daily_price_retry.choose(list("abcdefgh"), list("ABCDEFGH"), date(2026, 12, 9), limit=8)
    assert sum(s.islower() for s in picked) == 4
    assert sum(s.isupper() for s in picked) == 4


def test_premarket_requires_fresh_completed_bar_and_regular_close():
    before = datetime(2026, 12, 8, 16, tzinfo=pre.ET)
    at = datetime(2026, 12, 9, 4, 13, tzinfo=pre.ET)
    times = [before - timedelta(minutes=5), before + timedelta(hours=2),
             at.replace(hour=3, minute=55), at.replace(minute=5), at.replace(minute=10)]
    frame = pd.DataFrame({"Close": [100, 110, 112, 103, 118]}, index=pd.DatetimeIndex(times))
    result = pre._return(frame, before, at)
    assert round(result["return_pct"], 2) == 3
    assert result["observed_at"][11:16] == "04:10"
    assert pre._return(frame.iloc[:3], before, at) is None
    assert pre._return(frame.iloc[1:], before, at) is None
    assert pre._return(frame.iloc[:4], before, at.replace(minute=29)) is None


def test_premarket_peer_readings_do_not_count_the_symbol_itself():
    themes = [("보안", list(zip("ABCDE", "abcde")))]
    quote = {s: {"return_pct": pct} for s, pct in zip("ABCD", (25, -1, 2, 4))}
    reading = pre.theme_readings(themes, quote, exclude="A")
    assert reading == [{"name": "보안", "return_pct": 2, "up": 2, "total": 3, "expected": 4}]
    assert pre.theme_readings(themes, {"A": quote["A"], "B": quote["B"]}) == []


def test_premarket_missing_volume_is_not_reported_as_no_rising_themes():
    from telegram_text import market_reference_lines

    output = "\n".join(market_reference_lines(None, [{"market": "US", "mode": "premarket",
        "checked_at": "2026-12-09T04:30:00-05:00", "rows": [
            {"name": "반도체", "return_pct": 1, "up": 4, "total": 5}],
        "benchmarks": {}, "quoted": 15, "members": 30}], "US"))
    assert "반도체 +1.0%" in output
    assert "비교 자료 미확인" in output
    assert "기준 충족 테마 없음" not in output
