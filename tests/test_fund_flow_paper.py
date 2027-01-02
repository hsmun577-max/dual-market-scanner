from datetime import date

import numpy as np
import pandas as pd
import pytest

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


def test_empty_investor_group_is_unverified_not_zero():
    calls = []
    def fetch(form):
        calls.append(form["invstTpCd"])
        return [] if form["invstTpCd"] == "3000" else [
            {"ISU_SRT_CD": "000001", "NETBID_TRDVAL": "1,000"}]
    assert ff.fund_session(date(2026, 12, 30), fetch) is None
    assert calls == ["6000", "3000"]


def test_nonempty_verified_groups_allow_individual_absence_to_be_zero():
    def fetch(form):
        return [{"ISU_SRT_CD": "000002" if form["invstTpCd"] == "3000" else "000001",
                 "NETBID_TRDVAL": "1000"}]
    result = ff.fund_session(date(2026, 12, 30), fetch)
    assert result[ff.VERIFIED].all()
    assert result.loc[result.code == "000001", "trust"].item() == 0
    assert result.loc[result.code == "000002", "trust"].item() == 1000


def test_malformed_group_is_not_complete():
    assert ff.fund_session(date(2026, 12, 30), lambda _: [
        {"ISU_SRT_CD": "000001", "NETBID_TRDVAL": "bad"}]) is None


def test_legacy_cache_is_unverified_and_replaced_by_whole_day(tmp_path, monkeypatch):
    P = _panel(n=20)
    f = _funds(P)
    path = tmp_path / "fund.csv"
    f.to_csv(path, index=False)
    old = ff.load_funds(path)
    assert not ff.complete_fund_days(old)
    days = [d.date() for d in sorted(P.date.unique())]
    monkeypatch.setattr(ff.ap, "previous_sessions", lambda *_: days)
    def fetch(day):
        return f[(f.date == pd.Timestamp(day)) & (f.code == "000001")].copy()
    result = ff.update_funds(old, days[-1], fetch)
    last = result[result.date == pd.Timestamp(days[-1])]
    assert last.code.tolist() == ["000001"]
    assert last[ff.VERIFIED].all()
    assert pd.Timestamp(days[-1]) in ff.complete_fund_days(result)
    assert pd.Timestamp(days[0]) not in ff.complete_fund_days(result)


def test_late_funds_replay_prior_missing_day_and_later_day_in_order():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)))
    funds = _funds(P)
    sessions =(sorted(P.date.unique()))
    a, b, c = [pd.Timestamp(d) for d in sessions[-3:]]
    state = {"trades": [], "evenings": {}}
    ff.run_evening(a.date(), P, funds, state)
    missing = funds[funds.date != b]
    ff.run_evening(c.date(), P, missing, state)
    assert state["evenings"][b.date().isoformat()]["status"] == "pending"
    assert state["evenings"][c.date().isoformat()]["reason"] == "earlier_session_pending"
    ff.run_evening(c.date(), P, funds, state)
    assert [state["evenings"][d.date().isoformat()]["status"] for d in (a,b,c)] == ["complete"] * 3
    assert state["evenings"][b.date().isoformat()]["retrospective"] is True
    assert [t["signal_date"] for t in state["trades"] if t["code"] == "000001"] == [a.date().isoformat()]
    before = len(state["superseded"])
    ff.run_evening(c.date(), P, funds, state)
    assert len(state["superseded"]) == before


def test_existing_legacy_gap_is_recovered_and_future_cooldown_does_not_leak():
    P = _panel(codes=tuple(f"{i:06d}" for i in range(1, 41)))
    funds = _funds(P)
    a,b,c = [pd.Timestamp(d) for d in sorted(P.date.unique())[-3:]]
    state = {"trades": [], "evenings": {
        a.date().isoformat(): {"status": "complete", "base": [], "recorded": []},
        c.date().isoformat(): {"base": ["000001"], "recorded": []}}}
    ff.run_evening(c.date(), P, funds, state)
    assert state["evenings"][b.date().isoformat()]["status"] == "complete"
    assert state["evenings"][c.date().isoformat()]["status"] == "complete"
    assert [t["signal_date"] for t in state["trades"] if t["code"] == "000001"] == [b.date().isoformat()]


def test_missing_calendar_session_cannot_look_like_zero_signals():
    P = _panel()
    sessions = sorted(P.date.unique())
    day = pd.Timestamp(sessions[-2])
    missing = P[P.date != day]
    state = {"trades": [], "evenings": {}}
    ff.run_evening(pd.Timestamp(sessions[-1]).date(), missing, _funds(P), state, sessions=sessions)
    rec = state["evenings"][pd.Timestamp(sessions[-1]).date().isoformat()]
    assert rec["status"] == "pending"
    assert day.date().isoformat() in rec["missing_prices"]


def test_final_release_boundary(monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(ff.ap, "previous_sessions", lambda end, count: [end])
    assert ff.final_session(datetime(2026, 12, 30, 19, 59)) == date(2026, 12, 29)
    assert ff.final_session(datetime(2026, 12, 30, 20, 0)) == date(2026, 12, 30)


def test_pending_days_are_not_presented_as_completed_signals():
    state = {"evenings": {"2026-12-29": {"status": "pending"}}, "trades": [
        {"signal_date": "2026-12-29", "code": "000001", "name": "가", "limit": 100, "status": "대기"}]}
    result = "\n".join(ff.summary_lines(state, date(2026, 12, 30)))
    assert "이번 주 신호 0건" in result
    assert "미판정 1거래일" in result
    assert "000001" not in result


def test_summary_zero_acceptance_remains_retryable(monkeypatch):
    monkeypatch.setattr(ff.ap, "ends_week", lambda _: True)
    state = {"trades": [], "evenings": {}}
    day = date(2026, 12, 30)
    assert not ff.maybe_send_summary(state, day, "pending", lambda _: 1)
    assert not ff.maybe_send_summary(state, day, "complete", lambda _: 0)
    assert not state.get("summaries")
    assert ff.maybe_send_summary(state, day, "complete", lambda _: 1)
    assert state["summaries"][day.isoformat()]
    assert not ff.maybe_send_summary(state, day, "complete", lambda _: 1)


def test_initial_empty_prices_and_funds_are_pending_not_exception():
    panel = _panel(n=1).iloc[:0]
    funds = pd.DataFrame(columns=[*ff.FUND_COLUMNS, ff.VERIFIED])
    state = {"trades": [], "evenings": {}}
    day = date(2026, 12, 30)
    ff.run_evening(day, panel, funds, state, sessions=[day])
    assert state["evenings"][day.isoformat()]["status"] == "pending"
    assert state["evenings"][day.isoformat()]["missing_prices"] == [day.isoformat()]
    assert state["evenings"][day.isoformat()]["missing_funds"] == [day.isoformat()]


def _price_row():
    return dict(ISU_SRT_CD="000001", ISU_ABBRV="가", MKT_ID="STK",
                TDD_OPNPRC="10000", TDD_HGPRC="10100", TDD_LWPRC="9900",
                TDD_CLSPRC="10050", ACC_TRDVAL="5000000000", MKTCAP="100000000000")


def test_final_price_cache_rejects_empty_foreign_group():
    def fetch(form):
        return [_price_row()] if "trdDd" in form else []
    assert ff.final_price_session(date(2026, 12, 30), fetch) is None


def test_final_price_cache_uses_final_price_and_valid_foreign_flow(tmp_path):
    def fetch(form):
        return [_price_row()] if "trdDd" in form else [
            {"ISU_SRT_CD": "000001", "NETBID_TRDVAL": "200000000"}]
    result = ff.final_price_session(date(2026, 12, 30), fetch)
    assert result[ff.FINAL_PRICE_VERIFIED].all()
    assert result.close.tolist() == [10050]
    assert result.frgn.tolist() == [2e8]
    path = tmp_path / "panel.csv"
    result.drop(columns=[ff.FINAL_PRICE_VERIFIED]).to_csv(path, index=False)
    with pytest.raises(ValueError, match="separate --panel"):
        ff.load_final_panel(path)
    result.to_csv(path, index=False)
    assert len(ff.load_final_panel(path)) == 1


def test_price_window_requires_21_verified_sessions_for_20_daily_returns():
    P = _panel(n=30)
    sessions = sorted(P.date.unique())
    missing = pd.Timestamp(sessions[-15])
    state = {"trades": [], "evenings": {}}
    last = pd.Timestamp(sessions[-1]).date()
    ff.run_evening(last, P[P.date != missing], _funds(P), state, sessions=sessions)
    assert state["evenings"][last.isoformat()]["status"] == "pending"
    assert missing.date().isoformat() in state["evenings"][last.isoformat()]["missing_prices"]


def test_settlement_does_not_skip_missing_exchange_session():
    P = _trade_panel([(100,100,100,100),(100,100,97.5,99),(99,99,95,96)])
    sessions = sorted(P.date.unique())
    state = {"trades": [dict(code="000001",name="가",signal_date="2026-11-02",limit=98.0)]}
    ff.settle(state, P[P.date != sessions[1]], sessions=sessions)
    assert state["trades"][0]["status"] == "경로 미확인"
    assert "ret" not in state["trades"][0]
    ff.settle(state, P, sessions=sessions)
    assert state["trades"][0]["status"] == "끝"
    assert state["trades"][0]["why"] == "손절"


def test_steady_gain_is_tagged_not_filtered():
    codes = tuple(f"{i:06d}" for i in range(1, 41))
    P = _panel(n=80, codes=codes)
    state = {"trades": [], "evenings": {}}
    ff.run_evening(P.date.max().date(), P, _funds(P), state)
    assert [(t["code"], t["steady"]) for t in state["trades"]] == [("000001", True)]   # every day up
    short = _panel(n=40, codes=codes)                    # under 61 closes: unknown, still recorded
    state = {"trades": [], "evenings": {}}
    ff.run_evening(short.date.max().date(), short, _funds(short), state)
    assert [(t["code"], t["steady"]) for t in state["trades"]] == [("000001", None)]


def test_weekly_summary_compares_steady_and_other_records():
    jumpy = dict(code="000002", name="나", signal_date="2026-12-01", limit=1.0, status="끝", ret=-3.3,
                 exit_date="2026-12-29", why="손절", days=2, steady=False)
    steady = dict(jumpy, code="000003", ret=4.0, why="20거래일", days=20, steady=True)
    text = "\n".join(ff.summary_lines({"trades": [jumpy, steady], "evenings": {}}, date(2026, 12, 31)))
    assert "꾸준한 상승: 끝난 기록 1건, 평균 +4.00%" in text and "그 밖: 끝난 기록 1건, 평균 -3.30%" in text
    assert "표시 미확인" not in text
