from datetime import date, timedelta

import target_upside as tu


def bars_up(n=260, start=10_000.0, step=10.0, volume=1_000_000.0, spread=0.01, low_spread=None):
    first = date(2026, 1, 1)
    out = []
    for i in range(n):
        c = start + step * i
        out.append((first + timedelta(days=i), c, c * (1 + spread), c * (1 - (low_spread or spread)), c, volume))
    return out


def with_old_high(bars, high):
    bars = list(bars)
    d, o, h, l, c, v = bars[-100]
    bars[-100] = (d, o, high, l, c, v)
    return bars


def test_uptrend_with_room_to_a_prior_high_is_a_candidate():
    bars = with_old_high(bars_up(), 14_000)
    pick, reason = tu.assess(bars, {"composite_score": 60}, floor=53)
    assert reason is None and pick["target"] == 14_000 and pick["upside_pct"] >= 5
    assert pick["stop_price"] == round(pick["close"] * 0.97)


def test_score_trend_volatility_and_turnover_floor_refusals():
    good = with_old_high(bars_up(), 14_000)
    assert tu.assess(good, {"composite_score": 50}, floor=53)[1] == "score_below_floor"
    assert tu.assess(good, None, floor=53)[1] == "score_below_floor"
    wild = with_old_high(bars_up(low_spread=0.08), 14_000)
    assert tu.assess(wild, {"composite_score": 60}, floor=53)[1] == "too_volatile_for_stop"
    thin = with_old_high(bars_up(volume=100), 14_000)
    assert tu.assess(thin, {"composite_score": 60}, floor=53)[1] == "below_turnover_floor"
    down = list(reversed(bars_up()))
    down = [(bars_up()[i][0],) + down[i][1:] for i in range(len(down))]
    assert tu.assess(down, {"composite_score": 60}, floor=53)[1] == "not_uptrend"


def test_forecast_base_price_caps_the_target():
    bars = with_old_high(bars_up(), 14_000)
    close = bars[-1][4]
    pick, _ = tu.assess(bars, {"composite_score": 60, "base_price": close * 1.06}, floor=53)
    assert pick["target"] == round(close * 1.06)
    assert tu.assess(bars, {"composite_score": 60, "base_price": close * 1.04}, floor=53)[1] == "upside_below_5pct"


def test_run_skips_stale_bars_and_repeats_and_alert_is_labelled():
    bars = with_old_high(bars_up(), 14_000)
    day = bars[-1][0]
    rows = [{"symbol": "000001.KS", "name": "가", "company_forecast": {"composite_score": 60}}]
    state = {}
    picks = tu.run(rows, {"000001.KS": bars}, day, state, lambda row: 53)
    assert [p["symbol"] for p in picks] == ["000001.KS"]
    assert tu.run(rows, {"000001.KS": bars}, day, state, lambda row: 53) == []  # sent within 14 days
    assert tu.run(rows, {"000001.KS": bars}, day + timedelta(days=1), {}, lambda row: 53) == []  # stale
    text = "\n".join(tu.alert_lines(picks))
    assert "목표가 상승 후보" in text and "기존 매수 전략과 별개" in text and "손절 -3%" in text


def test_a_big_up_day_is_kept_when_the_target_is_still_far_enough():
    bars = with_old_high(bars_up(n=261), 16_000)
    prev = bars[-2][4]
    bars[-1] = (bars[-1][0], prev, prev * 1.09, prev, prev * 1.09, 1_000_000.0)
    pick, reason = tu.assess(bars, {"composite_score": 60}, floor=53)
    assert reason != "surge_day"
    assert reason in (None, "too_volatile_for_stop")


def test_market_mood_classifies_from_the_index():
    import market_mood as mm
    up = bars_up(n=300)
    assert mm.classify(up) == mm.STRONG_UP
    down = [(b[0], b[1], b[2], b[3], 20_000 - b[4], b[5]) for b in up]
    assert mm.classify(down) == mm.DOWN
    flat = [(b[0], 100, 101, 99, 100 + (i % 2) * 0.1, 1) for i, b in enumerate(up)]
    assert mm.classify(flat, vix=30) == mm.VOLATILE and mm.classify(flat, vix=15) == mm.RANGE
    assert mm.index_key("035720.KQ", "KR") == "KQ" and mm.index_key("005930.KS", "KR") == "KS"
    assert mm.index_key("AAPL", "US") == "US"
    assert mm.current(["KS"], up[-1][0], history=lambda t, b: (_ for _ in ()).throw(OSError())) == {"KS": None}


def test_kr_target_is_sent_only_in_a_strong_uptrend_and_recorded_otherwise():
    bars = with_old_high(bars_up(), 14_000)
    day = bars[-1][0]
    rows = [{"symbol": "000001.KS", "name": "가", "company_forecast": {"composite_score": 60}}]
    state = {}
    assert tu.run(rows, {"000001.KS": bars}, day, state, lambda r: 53, moods={"KS": "횡보"}) == []
    assert state["log"][-1]["picks"][0]["send"] is False and "000001.KS" not in state["sent"]
    assert tu.run(rows, {"000001.KS": bars}, day, {}, lambda r: 53, moods={"KS": None}) == []
    sent = tu.run(rows, {"000001.KS": bars}, day, {}, lambda r: 53, moods={"KS": "강한 상승"})
    assert [p["symbol"] for p in sent] == ["000001.KS"]


def quiet_bars():
    bars = bars_up(n=60, step=0.0, spread=0.02, volume=1e7)
    d = bars[-1][0]
    closes = [100, 101, 102.5, 103, 104.2, 105]
    tail = [(d + timedelta(days=k + 1), c, c * 1.003, c * 0.997, c, 1e7) for k, c in enumerate(closes)]
    base = [(b[0], 100, 102, 98, 100, 1e7) for b in bars]
    return base + tail


def test_us_quiet_uptrend_is_sent_only_in_a_range_market_and_us_pause():
    bars = quiet_bars()
    pick, reason = tu.quiet_uptrend(bars)
    assert reason is None and pick["gain5_pct"] == 5.0
    rows = [{"symbol": "AAPL", "name": "애플", "company_forecast": {"composite_score": 10}}]
    day = bars[-1][0]
    sent = tu.run(rows, {"AAPL": bars}, day, {}, lambda r: 53, market="US", moods={"US": "횡보"})
    assert [(p["symbol"], p["strategy"]) for p in sent] == [("AAPL", "quiet")]
    for mood in ("강한 상승", "하락", "변동성 큼"):
        assert tu.run(rows, {"AAPL": bars}, day, {}, lambda r: 53, market="US", moods={"US": mood}) == []
    text = "\n".join(tu.alert_lines(sent))
    assert "조용한 상승 (미국)" in text and "$105.00" in text and "시장 분위기: 횡보" in text


def test_us_buy_alerts_pause_in_falling_or_volatile_market():
    import kis_intraday
    assert kis_intraday.US_MOOD is None
    assert kis_intraday.US_PAUSE_MOODS == {"하락", "변동성 큼"}
    assert "us_market_mood_pause" in kis_intraday.NO_SIGNAL_REASONS
