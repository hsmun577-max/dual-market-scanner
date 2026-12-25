from datetime import datetime, timedelta

import provider_retry
import replay_rolling_entries as r


def bar(start, o, h, l, c, v=1000):
    return dict(start=start, open=o, high=h, low=l, close=c, volume=v, trade_value=v * c)


def test_judged_symbols_reads_krx_verdicts_by_seoul_session():
    log = ("2026-12-22T01:30:00.0157196Z KRX 034020 판정 no_confirmed_breakout\n"
           "2026-12-22T01:30:00.0157196Z NXT 000660 판정 no_confirmed_breakout\n"
           "\ufeff2026-12-21T23:30:00.0000000Z KRX 011070 판정 stale_quote\n")
    found = r.judged_symbols(log)
    assert found[datetime(2026, 12, 22).date()] == {"034020": "no_confirmed_breakout",
                                                     "011070": "stale_quote"}


def test_stop_wins_when_one_bar_reaches_both_levels():
    t = datetime(2026, 12, 22, 9, 30, tzinfo=r.SEOUL)
    path = [bar(t, 100, 107, 96, 101)]
    price, _, reason = r.simulate(path, 100.0, 0.03, "fixed_6pct")
    assert reason == "stop" and price == 97.0


def test_fixed_target_and_time_exit():
    t = datetime(2026, 12, 22, 9, 30, tzinfo=r.SEOUL)
    path = [bar(t, 100, 103, 99, 102), bar(t + r.BAR, 102, 106.5, 101, 105)]
    assert r.simulate(path, 100.0, 0.03, "fixed_6pct")[2] == "target"
    assert r.simulate(path[:1], 100.0, 0.03, "fixed_6pct") == (102, t, "time")


def test_atr_trail_raises_the_stop_after_one_atr():
    t = datetime(2026, 12, 22, 9, 30, tzinfo=r.SEOUL)
    path = [bar(t, 100, 104, 100, 103), bar(t + r.BAR, 103, 103, 100.5, 102)]
    price, _, reason = r.simulate(path, 100.0, 0.03, "atr", atr_value=3.0)
    assert reason == "stop" and price == 101.0


def test_leader_lookup_retries_a_connect_timeout():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise type("ConnectTimeout", (Exception,), {})("timed out")
        return {"005930": "삼성전자"}

    assert provider_retry.call(flaky, attempts=3, backoff=(0, 0)) == {"005930": "삼성전자"}
    assert len(calls) == 2
