from datetime import date

import numpy as np
import pandas as pd

import fund_flow_paper as ff


def _panel(n=40, codes=("000001", "000002"), calm=True):
    days = pd.bdate_range("2026-10-01", periods=n)
    rows = []
    for k, code in enumerate(codes):
        price = 10000.0
        for i, d in enumerate(days):
            step = 1.004 if calm else (1.06 if i % 2 else 0.95)
            price *= step
            rows.append(dict(date=d, code=code, name=f"종목{k}", mkt="STK", open=price, high=price * 1.01,
                             low=price * 0.995, close=price, value=6e9, cap=1e11, inst=1e8, frgn=1e8))
    return pd.DataFrame(rows)


def _funds(panel, buyer="000001"):
    f = panel[["date", "code"]].copy()
    f["pen"] = np.where(f.code == buyer, 5e8, -1e8)
    f["trust"] = 0.0
    f["pef"] = 0.0
    return f


def test_signal_needs_top_fund_buying_calm_trend_and_foreign_buying():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)))
    F = ff.signal_frame(P, _funds(P))
    hit = ff.signals(F, P.date.max())
    assert hit.code.tolist() == ["000001"]
    P2 = P.copy(); P2["frgn"] = -1e8          # foreigners selling: no signal
    assert ff.signals(ff.signal_frame(P2, _funds(P2)), P2.date.max()).empty


def test_jumpy_stocks_are_left_out():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)), calm=False)
    F = ff.signal_frame(P, _funds(P))
    assert ff.signals(F, P.date.max()).empty


def test_low_turnover_and_missing_fund_days_are_left_out():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)))
    low = P.copy(); low["value"] = 1e9
    assert ff.signals(ff.signal_frame(low, _funds(low)), low.date.max()).empty
    funds = _funds(P)
    funds = funds[funds.date >= P.date.max() - pd.Timedelta(days=5)]
    assert ff.signals(ff.signal_frame(P, funds), P.date.max()).empty


def _trade_panel(path):
    days = pd.bdate_range("2026-11-02", periods=len(path))
    return pd.DataFrame([dict(date=d, code="000001", name="가", open=o, high=h, low=l, close=c)
                         for d, (o, h, l, c) in zip(days, path)])


def test_limit_fill_then_stop_from_the_fill_price():
    P = _trade_panel([(100, 100, 100, 100), (100, 100, 97.5, 99), (99, 99, 95, 96)])
    st = {"trades": [dict(code="000001", name="가", signal_date="2026-11-02", limit=98.0)]}
    t = ff.settle(st, P)["trades"][0]
    assert t["entry"] == 98.0 and t["fill_date"] == "2026-11-03"
    assert t["why"] == "손절" and t["exit"] == 98.0 * 0.97 and t["status"] == "끝"


def test_gap_down_fills_at_the_open_and_closes_after_20_sessions():
    path = [(100, 100, 100, 100), (97, 99, 96.9, 98)] + [(99, 101, 98, 100)] * 19
    st = {"trades": [dict(code="000001", name="가", signal_date="2026-11-02", limit=98.0)]}
    t = ff.settle(st, _trade_panel(path))["trades"][0]
    assert t["entry"] == 97 and t["why"] == "20거래일" and t["days"] == 20
    assert t["ret"] == round((100 / 97 - 1 - 0.003) * 100, 2)


def test_unfilled_after_five_sessions_and_settle_is_repeatable():
    path = [(100, 100, 100, 100)] + [(101, 102, 99, 101)] * 6
    st = {"trades": [dict(code="000001", name="가", signal_date="2026-11-02", limit=98.0)]}
    ff.settle(st, _trade_panel(path)); first = dict(st["trades"][0])
    ff.settle(st, _trade_panel(path))
    assert st["trades"][0] == first and first["status"] == "미체결"


def test_run_evening_records_each_session_once_and_catches_up():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)))
    funds = _funds(P)
    state = {"trades": [], "evenings": {}}
    last = P.date.max().date()
    ff.run_evening(last, P, funds, state)
    assert list(state["evenings"]) == [last.isoformat()]
    n = len(state["trades"])
    ff.run_evening(last, P, funds, state)          # the 18:30 backup run
    assert len(state["trades"]) == n
    extra = P[P.date == P.date.max()].copy(); extra["date"] = extra.date + pd.Timedelta(days=3)
    P2 = pd.concat([P, extra]); f2 = pd.concat([funds, _funds(extra)])
    ff.run_evening(extra.date.max().date(), P2, f2, state)
    assert len(state["evenings"]) == 2
    assert all(t["code"] != "000001" or t["signal_date"] == last.isoformat() for t in state["trades"])  # 20-session cooldown


def test_summary_says_paper_only():
    st = {"trades": [dict(code="000001", name="가", signal_date="2026-12-28", limit=98.0, status="대기")]}
    text = "\n".join(ff.summary_lines(st, date(2026, 12, 31)))
    assert "[모의]" in text and "실제 매수 신호가 아니에요" in text and "손절 -3%" in text


def test_a_jumpy_base_signal_still_starts_the_wait():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)))
    F = ff.signal_frame(P, _funds(P))
    last = P.date.max()
    state = {"trades": [], "evenings": {(last - pd.Timedelta(days=7)).date().isoformat(): {"base": ["000001"], "recorded": []}}}
    assert "000001" in ff.recent_codes(state, F, last)
    assert ff.signals(F, last, ff.recent_codes(state, F, last)).empty


def test_steady_gain_is_tagged_not_filtered():
    P = _panel(n=80, codes=tuple(f"{i:06d}" for i in range(1, 41)))
    F = ff.signal_frame(P, _funds(P))
    row = F[(F.code == "000001") & (F.date == P.date.max())].iloc[0]
    assert row.id60 < 0                                   # every day up: steady
    state = {"trades": [], "evenings": {}}
    ff.run_evening(P.date.max().date(), P, _funds(P), state)
    assert [t["steady"] for t in state["trades"]] == [True]
    jumpy = dict(code="000002", name="나", signal_date="2026-12-01", limit=1.0, status="끝", ret=-3.3,
                 exit_date="2026-12-29", why="손절", days=2, steady=False)
    steady = dict(jumpy, code="000003", ret=4.0, why="20거래일", days=20, steady=True)
    text = "\n".join(ff.summary_lines({"trades": [jumpy, steady]}, date(2026, 12, 31)))
    assert "꾸준한 상승: 끝난 기록 1건, 평균 +4.00%" in text and "그 밖: 끝난 기록 1건, 평균 -3.30%" in text
