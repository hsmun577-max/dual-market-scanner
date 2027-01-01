import pytest
from datetime import datetime

import pandas as pd

import ai_premarket as ap
import contract_dip as cd


REAL_FILING_TEXT = cd.filing_text


@pytest.fixture(autouse=True)
def _no_dart_viewer(monkeypatch):
    monkeypatch.setattr(cd, "filing_text", lambda rcp, get=None: "")


def _panel(last_chg=0.03, value=6e9, days=30, code="000001", name="종목A", tail=None):
    dates = list(pd.bdate_range("2026-11-02", periods=days))
    rows, price = [], 10000.0
    for i, d in enumerate(dates):
        if i == len(dates) - 1:
            price *= 1 + last_chg
        rows.append(dict(date=d, code=code, name=name, mkt="STK", open=price, high=price * 1.01,
                         low=price * 0.99, close=price, value=value, cap=1e11, inst=0.0, frgn=0.0))
    for d, o, h, l, c in tail or ():
        rows.append(dict(date=pd.Timestamp(d), code=code, name=name, mkt="STK", open=o, high=h, low=l,
                         close=c, value=value, cap=1e11, inst=0.0, frgn=0.0))
    return pd.DataFrame(rows)


def _filing(code="000001", title="단일판매ㆍ공급계약체결"):
    return dict(code=code, title=title, rcp="1")


def test_candidate_needs_contract_turnover_and_a_calm_rise():
    P = _panel(last_chg=0.03)
    day = P.date.max()
    frame = cd.session_frame(P, day)
    assert [r["code"] for r in cd.candidates(frame, [_filing()])] == ["000001"]
    assert cd.candidates(cd.session_frame(_panel(last_chg=0.12), day), [_filing()]) == []   # ran away
    assert cd.candidates(cd.session_frame(_panel(last_chg=-0.01), day), [_filing()]) == []  # fell
    assert cd.candidates(cd.session_frame(_panel(value=1e9), day), [_filing()]) == []       # thin
    assert cd.candidates(cd.session_frame(_panel(name="스팩1호"), day), [_filing()]) == []


def test_dart_list_keeps_only_same_day_contracts_without_corrections():
    day = datetime(2026, 12, 29).date()
    body = dict(status="000", total_page=1, list=[
        dict(stock_code="000001", report_nm="단일판매ㆍ공급계약체결", rcept_dt="20261229", rcept_no="a"),
        dict(stock_code="000002", report_nm="[기재정정]단일판매ㆍ공급계약체결", rcept_dt="20261229", rcept_no="b"),
        dict(stock_code="000003", report_nm="자기주식취득결정", rcept_dt="20261229", rcept_no="c"),
        dict(stock_code="000004", report_nm="단일판매ㆍ공급계약체결(자율공시)", rcept_dt="20261229", rcept_no="d"),
        dict(stock_code="999999", report_nm="단일판매ㆍ공급계약체결", rcept_dt="20261229", rcept_no="e"),
    ])

    class R:
        def json(self):
            return body
    names = {c: c for c in ("000001", "000002", "000003", "000004")}
    got = cd.contract_filings("k", day, names, get=lambda *a, **k: R())
    assert [f["code"] for f in got] == ["000001", "000004"]
    body2 = dict(status="020")

    class E:
        def json(self):
            return body2
    assert cd.contract_filings("k", day, names, get=lambda *a, **k: E()) is None


def test_limit_is_three_percent_under_the_close_on_a_tick():
    assert cd.limit_price(10300) == 9990.0          # 9,991 floored to the 10-won tick
    assert cd.limit_price(52000) == 50400.0         # 50,440 floored to the 100-won tick


def test_settle_fills_then_stops_or_trails():
    P = _panel(tail=[("2026-12-14", 10000, 10100, 9950, 10050),   # limit 9,990 touched at 9,950
                     ("2026-12-15", 10050, 10200, 9600, 9700)])   # stop 9,690 hit
    t = dict(code="000001", name="A", signal_date=P.date.iloc[29].date().isoformat(), close=10300.0, limit=9990.0)
    state = cd.settle({"trades": [t]}, P)
    t = state["trades"][0]
    assert t["entry"] == 9990.0 and t["why"] == "손절"
    assert round(t["exit"], 1) == round(9990 * 0.97, 1)

    rise = [("2026-12-14", 10000, 10100, 9950, 10050)]
    closes = [10600, 11200, 11800, 11100]
    for d, c in zip(pd.bdate_range("2026-12-15", periods=4), closes):
        rise.append((d, c, c * 1.01, c * 0.995, c))
    P2 = _panel(tail=rise)
    t2 = dict(code="000001", name="A", signal_date=P2.date.iloc[29].date().isoformat(), close=10300.0, limit=9990.0)
    t2 = cd.settle({"trades": [t2]}, P2)["trades"][0]
    assert t2["why"] == "고점 대비 -5%" and t2["exit"] == 11100
    assert t2["max5"] > 10 and t2["hit10"] is True


def test_unfilled_after_five_sessions():
    tail = [(d, 10400, 10500, 10300, 10400) for d in pd.bdate_range("2026-12-14", periods=5)]
    P = _panel(tail=tail)
    t = dict(code="000001", name="A", signal_date=P.date.iloc[29].date().isoformat(), close=10300.0, limit=9990.0)
    assert cd.settle({"trades": [t]}, P)["trades"][0]["status"] == "미체결"


def test_run_sends_each_candidate_once_and_records_without_alerts(monkeypatch):
    P = _panel(last_chg=0.03)
    day = P.date.max().date()
    monkeypatch.setattr(ap, "last_closed_session", lambda now: day)
    monkeypatch.setattr(ap, "previous_sessions", lambda end, n: [day])
    monkeypatch.setattr(ap, "ends_week", lambda d: False)
    monkeypatch.setattr(cd, "valid_sessions", lambda d: list(pd.bdate_range(d, periods=6).date[1:]))
    monkeypatch.setattr(cd, "contract_filings", lambda *a, **k: [_filing()])
    sent = []
    send = lambda lines: sent.append(lines) or 1
    now = datetime(day.year, day.month, day.day, 17, 0, tzinfo=ap.KST)
    state = {"trades": [], "days": {}}
    up = lambda sym: _index(day)
    cd.run(now, P, state, "k", send=send, index_loader=up)
    cd.run(now, P, state, "k", send=send, index_loader=up)
    assert len(sent) == 1 and len(state["trades"]) == 1
    text = "\n".join(sent[0])
    assert "[시험 규칙]" in text and "자동 주문은 없어요" in text and "-3% 손절" in text and "약한 근거" in text
    assert state["days"][day.isoformat()]["final"] is False        # read again after 20:00

    quiet = {"trades": [], "days": {}}
    cd.run(now, P, quiet, "k", send=send, alerts=False, index_loader=up)
    assert len(sent) == 1 and quiet["trades"][0]["alerted"] is False


def test_failed_send_is_not_recorded(monkeypatch):
    P = _panel(last_chg=0.03)
    day = P.date.max().date()
    monkeypatch.setattr(ap, "last_closed_session", lambda now: day)
    monkeypatch.setattr(ap, "previous_sessions", lambda end, n: [day])
    monkeypatch.setattr(ap, "ends_week", lambda d: False)
    monkeypatch.setattr(cd, "valid_sessions", lambda d: [])
    monkeypatch.setattr(cd, "contract_filings", lambda *a, **k: [_filing()])
    state = {"trades": [], "days": {}}
    cd.run(datetime(day.year, day.month, day.day, 21, 0, tzinfo=ap.KST), P, state, "k", send=lambda lines: 0,
           index_loader=lambda sym: _index(day))
    assert state["trades"] == [] and day.isoformat() not in state["days"]


def test_weekly_summary_reports_hit_rate():
    trades = [dict(code="1", name="A", signal_date="2026-12-28", limit=100.0, status="끝", hit10=True, close5=2.0,
                   max5=12.0, exit_date="2026-12-30", ret=4.0, why="고점 대비 -5%", days=3, entry=100.0),
              dict(code="2", name="B", signal_date="2026-12-28", limit=100.0, status="끝", hit10=False, close5=-1.0,
                   max5=3.0, exit_date="2026-12-29", ret=-3.3, why="손절", days=1, entry=100.0)]
    lines = cd.summary_lines({"trades": trades}, datetime(2026, 12, 30).date())
    text = "\n".join(lines)
    assert "+10% 닿음 50%" in text and "오른 채 끝남 50%" in text and "손절 1건" in text


def _index(day, above=True):
    dates = pd.bdate_range(end=pd.Timestamp(day), periods=25)
    values = [100.0] * 24 + [110.0 if above else 90.0]
    return pd.Series(values, index=pd.to_datetime(dates.date))


def test_weak_market_candidate_is_sent_with_a_weak_day_mark(monkeypatch):
    P = _panel(last_chg=0.03)
    day = P.date.max().date()
    monkeypatch.setattr(ap, "last_closed_session", lambda now: day)
    monkeypatch.setattr(ap, "previous_sessions", lambda end, n: [day])
    monkeypatch.setattr(ap, "ends_week", lambda d: False)
    monkeypatch.setattr(cd, "valid_sessions", lambda d: [])
    monkeypatch.setattr(cd, "contract_filings", lambda *a, **k: [_filing()])
    sent = []
    now = datetime(day.year, day.month, day.day, 17, 0, tzinfo=ap.KST)
    state = {"trades": [], "days": {}}
    cd.run(now, P, state, "k", send=lambda l: sent.append(l) or 1, index_loader=lambda s: _index(day, above=False))
    assert len(sent) == 1 and "시장 약세일" in "\n".join(sent[0])
    assert state["trades"][0]["index_ok"] is False and state["trades"][0]["alerted"] is True
    state2 = {"trades": [], "days": {}}
    cd.run(now, P, state2, "k", send=lambda l: sent.append(l) or 1, index_loader=lambda s: _index(day, above=True))
    assert len(sent) == 2 and state2["trades"][0]["index_ok"] is True
    assert "시장 약세일" not in "\n".join(sent[1])


def test_unreadable_index_still_sends_with_a_note(monkeypatch):
    P = _panel(last_chg=0.03)
    day = P.date.max().date()
    monkeypatch.setattr(ap, "last_closed_session", lambda now: day)
    monkeypatch.setattr(ap, "previous_sessions", lambda end, n: [day])
    monkeypatch.setattr(ap, "ends_week", lambda d: False)
    monkeypatch.setattr(cd, "valid_sessions", lambda d: [])
    monkeypatch.setattr(cd, "contract_filings", lambda *a, **k: [_filing()])

    def broken(symbol):
        raise RuntimeError("down")
    sent = []
    now = datetime(day.year, day.month, day.day, 17, 0, tzinfo=ap.KST)
    state = {"trades": [], "days": {}}
    cd.run(now, P, state, "k", send=lambda l: sent.append(l) or 1, index_loader=broken)
    assert len(sent) == 1 and "지수 자료를 못 읽어서" in "\n".join(sent[0])
    assert state["trades"][0]["index_ok"] is None


def test_summary_compares_hits_and_misses():
    def rec(code, hit, ret20, index_ok=True):
        return dict(code=code, name=code, signal_date="2026-12-21", limit=1.0, status="미체결", hit10=hit,
                    close5=1.0 if hit else -1.0, max5=11.0 if hit else 2.0, chg=3.0, volume_x=1.5,
                    ret20=ret20, flow_share=1.0, index_ok=index_ok)
    trades = [rec("a", True, 9.0), rec("b", False, 2.0), rec("c", False, 1.0, index_ok=False)]
    text = "\n".join(cd.summary_lines({"trades": trades}, datetime(2026, 12, 30).date()))
    assert "20일 상승률(%): 맞음 9.00 · 틀림 1.50" in text
    assert "시장 약세일(지수 20일선 아래) 후보 1건" in text and "표본이 적어요" in text


def _bigcap_panel(drop=0.08, frgn=1e9):
    rows = []
    dates = list(pd.bdate_range("2026-11-02", periods=30))
    for k in range(5):
        code, price = f"00000{k}", 10000.0
        for i, d in enumerate(dates):
            if k == 0 and i >= len(dates) - 5:
                price *= (1 - drop) ** (1 / 5)
            rows.append(dict(date=d, code=code, name=f"종목{k}", mkt="STK", open=price, high=price * 1.01,
                             low=price * 0.99, close=price, value=6e9, cap=1e12 if k == 0 else 1e11 * (k + 1),
                             inst=0.0, frgn=frgn if k == 0 else 0.0))
    return pd.DataFrame(rows)


def test_weak_market_large_cap_rule_is_recorded_only(monkeypatch):
    P = _bigcap_panel()
    day = P.date.max().date()
    assert [w["code"] for w in cd.weak_bigcap(P, day, {"STK": False})] == ["000000"]
    assert cd.weak_bigcap(P, day, {"STK": True}) == []                 # index above its 20-day average
    assert cd.weak_bigcap(P, day, {}) == []                            # index unreadable
    assert cd.weak_bigcap(_bigcap_panel(drop=0.03), day, {"STK": False}) == []   # fell too little
    assert cd.weak_bigcap(_bigcap_panel(frgn=-1e9), day, {"STK": False}) == []   # foreigners sold
    monkeypatch.setattr(ap, "last_closed_session", lambda now: day)
    monkeypatch.setattr(ap, "previous_sessions", lambda end, n: [day])
    monkeypatch.setattr(ap, "ends_week", lambda d: False)
    monkeypatch.setattr(cd, "contract_filings", lambda *a, **k: [])
    sent = []
    now = datetime(day.year, day.month, day.day, 17, 0, tzinfo=ap.KST)
    state = {"trades": [], "days": {}}
    cd.run(now, P, state, "k", send=lambda l: sent.append(l) or 1, index_loader=lambda s: _index(day, above=False))
    cd.run(now, P, state, "k", send=lambda l: sent.append(l) or 1, index_loader=lambda s: _index(day, above=False))
    assert sent == [] and len(state["watch"]) == 1 and state["watch"][0]["alerted"] is False
    text = "\n".join(cd.summary_lines(state, day))
    assert "약세일 대형주 규칙(기록만)" in text and "기록 1건" in text


SMALL_FORM = ("단일판매ㆍ공급계약체결 1. 판매ㆍ공급계약 내용 반도체 검사장비 2. 계약내역 조건부 계약여부 미해당 확정 계약금액 "
              "162,150,000,000 조건부 계약금액 - 계약금액 총액(원) 162,150,000,000 최근 매출액(원) 272,629,978,227 "
              "매출액 대비(%) 59.48 3. 계약상대방 삼성전자(주) - 최근 매출액(원) 333,605,938,000,000 - 주요사업 반도체")
LARGE_FORM = ("단일판매ㆍ공급계약 체결 자회사인 에이치디현대삼호(주) 의 주요경영사항신고 1. 판매ㆍ공급계약 구분 공사수주 - "
              "체결계약명 VLAC 3척 2. 계약내역 계약금액(원) 545,600,000,000 최근매출액(원) 8,071,400,000,000 "
              "매출액대비(%) 6.76 대규모법인여부 해당 3. 계약상대 유럽 소재 선주 - 회사와의 관계 -")


def test_filing_size_is_read_from_both_layouts():
    a, b = cd.parse_filing(SMALL_FORM), cd.parse_filing(LARGE_FORM)
    assert a["share"] == 59.48 and a["amount"] == 162150000000 and a["party"] == "삼성전자(주)" and a["what"] == "반도체 검사장비"
    assert b["share"] == 6.76 and b["party"] == "유럽 소재 선주" and b["what"] == "VLAC 3척" and b["subsidiary"]
    assert cd.parse_filing("")["share"] is None


def test_viewer_text_is_read_in_two_steps():
    class R:
        def __init__(self, text):
            self.text, self.content = text, text.encode("cp949")
    calls = []

    def get(url, params=None, **k):
        calls.append(url)
        if url.endswith("main.do"):
            return R('viewDoc("20260826000123", "9999", "0", "0", "0", "HTML", "")')
        return R("<style>.x{}</style><td>" + SMALL_FORM + "</td>")
    assert "매출액 대비(%) 59.48" in REAL_FILING_TEXT("20260826000123", get=get) and len(calls) == 2


def test_contract_size_decides_sending_but_is_not_shown(monkeypatch):
    texts = {"a": SMALL_FORM, "b": LARGE_FORM, "c": ""}
    monkeypatch.setattr(cd, "filing_text", lambda rcp, get=None: texts[rcp])
    judge = lambda model, system, content, schema: {"scores": [{"code": "a", "score": 5, "reason": "매출 대비 큰 계약"},
                                                             {"code": "b", "score": 9, "reason": "범위 밖"}]}
    rows = [dict(code=c, rcp=c, chg=2.0) for c in ("c", "b", "a")]
    cd.read_filings(rows, judge=judge)
    assert [r["code"] for r in rows] == ["a", "b", "c"]
    assert rows[0]["ai_score"] == 5 and "ai_score" not in rows[1]
    for r in rows:
        r.update(name=r["code"], close=10000.0, limit=9700.0, title="단일판매ㆍ공급계약체결", index_ok=True)
    text = "\n".join(cd.alert_lines(datetime(2027, 1, 4).date(), [rows[0], rows[2]], datetime(2027, 1, 4, 17)))
    assert "59.5" not in text and "삼성전자" not in text and "✅" not in text and "5점" not in text
    assert text.count("계약 금액 기준 없이 보냈어요") == 1

    P = _panel(last_chg=0.03)
    day = P.date.max().date()
    monkeypatch.setattr(ap, "last_closed_session", lambda now: day)
    monkeypatch.setattr(ap, "previous_sessions", lambda end, n: [day])
    monkeypatch.setattr(ap, "ends_week", lambda d: False)
    monkeypatch.setattr(cd, "valid_sessions", lambda d: [])
    now = datetime(day.year, day.month, day.day, 17, 0, tzinfo=ap.KST)
    for text_, sent_expected in ((LARGE_FORM, 0), (SMALL_FORM, 1)):
        monkeypatch.setattr(cd, "filing_text", lambda rcp, get=None, t=text_: t)
        monkeypatch.setattr(cd, "contract_filings", lambda *a, **k: [_filing()])
        sent, state = [], {"trades": [], "days": {}}
        cd.run(now, P, state, "k", send=lambda l: sent.append(l) or 1, index_loader=lambda s: _index(day, above=True),
               judge=lambda *a: None)
        assert len(sent) == sent_expected and len(state["trades"]) == 1
        assert state["trades"][0]["alerted"] is bool(sent_expected)


def test_summary_splits_by_contract_size_and_ai_score():
    def rec(code, hit, share, ai):
        return dict(code=code, name=code, signal_date="2026-12-21", limit=1.0, status="미체결", hit10=hit,
                    close5=1.0, max5=1.0, chg=3.0, share=share, ai_score=ai, index_ok=True)
    trades = [rec("a", True, 20.0, 4), rec("b", False, 3.0, 2), rec("c", False, 12.0, 1)]
    text = "\n".join(cd.summary_lines({"trades": trades}, datetime(2026, 12, 30).date()))
    assert "계약 금액 매출 10% 이상(보낸 후보) 2건 +10% 닿음 50% · 나머지 1건 0%" in text
    assert "AI 판단 3점 이상(기록만) 1건 +10% 닿음 100% · 나머지 2건 0%" in text
