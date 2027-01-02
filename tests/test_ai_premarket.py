from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd

import ai_premarket as ap


def panel(n=260, code="000001", start=1000.0, step=0.0, value=5e9, nf=1e8, name="가나다"):
    days = pd.bdate_range("2026-01-02", periods=n)
    close = start + step * np.arange(n)
    return pd.DataFrame(dict(date=days, code=code, name=name, mkt="KSQ", open=close, high=close * 1.01,
                             low=close * .99, close=close, value=value, cap=1e12, inst=nf, frgn=0.0))


def test_trend_theme_needs_new_high_theme_and_flows():
    base = panel(step=0.0)
    rising = base.copy()
    rising.loc[rising.index[-25:], "close"] = np.linspace(1000, 1400, 25)
    rising["high"] = rising.close * 1.01
    rising.loc[rising.index[-1], "value"] = 2e10
    F = ap.features(rising)
    asof = F.date.max()
    picks = ap.rule_candidates(F, asof, {"KSQ": True}, {"000001": .2})
    assert [p["rule"] for p in picks] == ["trend_theme"]
    assert not [p for p in ap.rule_candidates(F, asof, {"KSQ": True}, {"000001": .05}) if p["rule"] == "trend_theme"]
    assert not ap.rule_candidates(F, asof, {"KSQ": False}, {"000001": .2})
    sold = rising.assign(inst=-1e8)
    assert not ap.rule_candidates(ap.features(sold), asof, {"KSQ": True}, {"000001": .2})


def test_low_turnover_stocks_are_never_candidates():
    F = ap.features(panel(step=.5, value=1e9))
    assert ap.rule_candidates(F, F.date.max(), {"KSQ": True}, {"000001": .5}) == []


def test_choose_keeps_only_known_fresh_confident_picks():
    cands = [dict(code="000001", name="가", rule="trend_theme"), dict(code="000002", name="나", rule="leader_flow")]
    judged = {"picks": [
        dict(code="999999", name="없는 종목", priced_in="no", confidence=90, reason="r", theme="t", new_event=True, impact="large"),
        dict(code="000002", name="나", priced_in="mostly", confidence=90, reason="r", theme="t", new_event=True, impact="large"),
        dict(code="000003", name="다", priced_in="partly", confidence=40, reason="r", theme="t", new_event=True, impact="large"),
        dict(code="000004", name="라", priced_in="no", confidence=70, reason="보안 수요", theme="보안", new_event=True, impact="medium"),
        dict(code="000001", name="가", priced_in="partly", confidence=80, reason="r", theme="t", new_event=False, impact="small"),
    ]}
    picks = ap.choose(cands, judged, {"000003", "000004"}, set())
    assert [(p["code"], p["rule"]) for p in picks] == [("000004", "ai_only"), ("000001", "trend_theme")]
    assert ap.choose(cands, {"picks": []}, set(), set()) == []           # the AI may say nothing qualifies
    assert [p["code"] for p in ap.choose(cands, None, set(), {"000001"})] == ["000002"]   # rules only, not held twice


def test_settle_applies_stop_then_rules():
    P = panel(n=40)
    P.loc[P.index[30], "low"] = 969.0                     # -3.1% from a 1000 entry on the 31st session
    F = ap.features(P)
    day = F.date.iloc[29].date().isoformat()
    state = {"trades": [dict(code="000001", name="가", rule="trend_theme", date=day, entry=None)]}
    closed = ap.settle(state, F)
    assert closed[0]["why"] == "손절" and closed[0]["ret"] == round((-.03 - .003) * 100, 2)
    P = panel(n=40, nf=-1e8)
    F = ap.features(P)
    state = {"trades": [dict(code="000001", name="가", rule="leader_flow", date=day, entry=None)]}
    assert ap.settle(state, F)[0]["why"] == "수급 반전"
    P = panel(n=40)
    P.loc[P.index[32], "close"] = 990.0
    P.loc[P.index[32], "low"] = 980.0
    state = {"trades": [dict(code="000001", name="가", rule="ai_only", date=day, entry=None)]}
    assert ap.settle(state, ap.features(P))[0]["why"] == "20일선 이탈"


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_gemini_reads_json_from_either_shape_and_stops_on_daily_limit(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    schema = ap.JUDGE_SCHEMA
    inner = '{"themes": [], "picks": []}'
    calls = []
    def post(url, **kw):
        calls.append(url)
        return FakeResponse(200, {"outputs": [{"type": "text", "text": inner}]})
    assert ap.gemini("m", "s", "c", schema, post) == {"themes": [], "picks": []}
    def limited(url, **kw):
        calls.append(url)
        return FakeResponse(429, {})
    calls.clear()
    assert ap.gemini("m", "s", "c", schema, limited) is None and len(calls) == 1
    def old_shape(url, **kw):
        if url.endswith("/interactions"):
            return FakeResponse(404, {})
        return FakeResponse(200, {"candidates": [{"content": {"parts": [{"text": inner}]}}]})
    assert ap.gemini("m", "s", "c", schema, old_shape) == {"themes": [], "picks": []}
    monkeypatch.delenv("GEMINI_API_KEY")
    assert ap.gemini("m", "s", "c", schema, post) is None


class FakeClaude:
    def __init__(self, text):
        usage = SimpleNamespace(input_tokens=10_000, output_tokens=2_000, cache_creation_input_tokens=0,
                                cache_read_input_tokens=0)
        msg = SimpleNamespace(stop_reason="end_turn", usage=usage, content=[SimpleNamespace(type="text", text=text)])
        self.calls = []
        create = lambda **kw: (self.calls.append(kw), msg)[1]
        self.messages = SimpleNamespace(create=create)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))


def test_claude_only_after_free_fails_and_within_budget(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    client = FakeClaude('{"themes": [], "picks": []}')
    state, today = {"ai_cost": {}}, date(2026, 12, 29)
    judged, status = ap.ai_judge(state, today, [], [], [dict(code=None, text="뉴스")], 10.0, client)
    assert judged == {"themes": [], "picks": []} and status == "Claude"
    call = client.calls[0]
    assert call["model"] == ap.JUDGE_MODEL and call["fallbacks"] == "default"
    assert state["ai_cost"]["2026-12-29"] == round((10_000 * 4 + 2_000 * 20) / 1e6, 4)
    state = {"ai_cost": {"2026-12-02": 10.5}}
    client = FakeClaude('{"themes": [], "picks": []}')
    judged, status = ap.ai_judge(state, today, [], [], [dict(code=None, text="뉴스")], 10.0, client)
    assert judged is None and "상한" in status and not client.calls


def test_no_key_skips_ai(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert ap.ai_judge({}, date(2026, 12, 29), [], [], [], 10.0) == (None, "키 없음")


def test_messages_say_paper_only():
    picks = [dict(code="053800", name="안랩", rule="trend_theme",
                  ai=dict(reason="해킹 사고 이어짐", new_event=True, priced_in="partly", confidence=70))]
    text = "\n".join(ap.morning_lines(date(2026, 12, 29), picks, "무료 Gemini", 0.0))
    assert "[모의]" in text and "실제 매수 신호가 아니에요" in text and "• 안랩 (053800)" in text
    state = {"trades": [dict(code="053800", name="안랩", rule="trend_theme", date="2026-12-29", entry=100.0,
                             exit_date="2026-12-31", exit=110.0, why="20일선 이탈", ret=9.7, last=110.0)],
             "ai_cost": {"2026-12-29": .2}}
    summary = "\n".join(ap.summary_lines(state, date(2027, 1, 1)))
    assert "AI 비용 $0.20" in summary and "+1.08%" in summary


def test_update_panel_stops_when_krx_stops_answering():
    asked = []
    def fetch(day):
        asked.append(day)
        return None
    panel_, missing = ap.update_panel(pd.DataFrame(columns=ap.COLUMNS), date(2026, 12, 28), fetch)
    assert len(asked) == 3 and panel_.empty and missing == ap.HISTORY_SESSIONS


def test_a_late_evening_run_after_midnight_belongs_to_the_session_before():
    from datetime import datetime
    kst = ap.KST
    assert ap.last_closed_session(datetime(2026, 12, 30, 0, 56, tzinfo=kst)) == date(2026, 12, 29)
    assert ap.last_closed_session(datetime(2026, 12, 30, 15, 39, tzinfo=kst)) == date(2026, 12, 29)
    assert ap.last_closed_session(datetime(2026, 12, 30, 16, 40, tzinfo=kst)) == date(2026, 12, 30)
    assert ap.last_closed_session(datetime(2026, 12, 31, 2, 0, tzinfo=kst)) == date(2026, 12, 30)   # market closed
    assert ap.last_closed_session(datetime(2027, 1, 2, 10, 0, tzinfo=kst)) == date(2026, 12, 30)


def test_weekly_summary_follows_the_last_session_of_the_week():
    assert ap.ends_week(date(2026, 12, 30))      # 12/31 and 1/1 are closed
    assert not ap.ends_week(date(2026, 12, 29))
    assert ap.ends_week(date(2027, 1, 8))
