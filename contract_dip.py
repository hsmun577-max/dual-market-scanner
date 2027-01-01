"""[시험 규칙] 공급계약 공시 뒤 눌림 후보 — a Telegram list of stocks; the user trades them.

2027-01-01 사용자: "니가 종목주고 매매는 내가하는걸로", "스캐너는 상승할종목 미리 예측해서 보내",
"예측을 더 잘할생각을해". This is an addition beside the existing scanner, which it does not change.
It places no order and reads no account.

Rule, known after the close of session t (research on KOSPI/KOSDAQ stocks, 2025-11 to 2026-12):
* a listed company filed 단일판매·공급계약체결 on DART dated t (corrections left out)
* 20-day average turnover before t >= 37억 (the scanner's domestic floor) and close >= 1,000원
* the stock closed 0% to +10% on t (the market liked it, but it has not run away yet)
Plan sent with each candidate: a limit buy at t's close -3% (rounded down to a KRX tick), good for
the next 5 sessions; after a fill the stock stop is -3% (STOCK_STOP_PCT, unchanged); once a close
is 5% above the fill, sell when a close falls 5% below the highest close. No time-based sell rule:
the record only stops following a fill after 20 sessions so the weekly summary can close it.

What the research found (weak evidence, said in every alert):
* prediction, from t's close: 35-39% touched +10% within 5 sessions (all liquid stocks about 34%),
  48% closed higher 5 sessions later (all liquid stocks 42%)
* the limit plan: this module replayed on the research data gave 343 candidates, 249 finished
  fills, +1.14% average per trade, 73% ended at the -3% stop; without the 10 best trades the
  average was negative
DART history for Aug-Dec 2026 was incomplete in the research, so the last months are thin.

Market mood (2027-01-01 "다 시작해"): each candidate is checked against its own index (KOSPI for
KOSPI stocks, KOSDAQ for KOSDAQ stocks) closing above its 20-day average that session. In the replay,
candidates on such days touched +10% within 5 sessions 39% of the time (27.8% on the other days),
closed higher 5 sessions later 52% (42%) and the plan averaged +1.75% (+0.26%); the split held in
both halves with enough samples (11~3월 and 4~7월). On 2027-01-01 the user asked for weak-day
candidates to be sent too ("20일선아래여도 신호보내"), so they go out marked as a weak-market day
with that lower past hit rate, and the weekly summary keeps the two groups apart. If the index
cannot be read, the candidate is sent with a note that the market check was not possible.

Filing content (2027-01-01 "ai가 예측 정확도를 높이도록해봐", then "알림에 규모필요없어 판단기준에
반영하기만하면돼"): each candidate's filing is read for the contract size as a share of the company's
recent sales, and only contracts worth 10% or more of sales are sent. In 325 past candidates those
touched +10% within 5 sessions 44% of the time (28% below 10%) and closed higher 5 sessions later 58%
(43%); the split held in 11~3월 and 4~7월 and in 8 of 11 months, but the limit plan's average barely
changed (+1.40% vs +1.24%). Smaller contracts are recorded, not sent, so the weekly summary keeps
checking the cut. When the filing cannot be read the candidate is sent with a note. The size itself
is not shown in the alert. A Gemini free-tier judgment of how strong the filing is (1-5) is recorded
but not shown or used: in a blind test on 48 filings after 2026-07 it split hits about as well as the
sales share alone (43% vs 24% for 3+ against 2 or less), so the weekly summary checks it first.

Record-only rule (2027-01-01, the user said yes to recording it without alerts): on a session when a
stock's own index is below its 20-day average, a liquid stock in the top 20% by market cap that fell
7% or more over 5 sessions while foreigners were net buyers over those 5 sessions. In the research it
closed higher 5 sessions later 57% of the time (49% for all large caps on weak days) and touched +10%
43% (27%), but the -3% limit plan averaged only +0.29% and the last 5 months looked like the base, so
it is never sent. It is followed with the same plan and shown in the weekly summary.

Each candidate is recorded and followed: the highest rise within 5 sessions, the close 5 sessions
later, whether the limit filled, and how the plan ended. After the week's last session one summary
goes out. Set the repository variable CONTRACT_DIP_ALERTS=false to keep recording without sending.
"""
import argparse
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import ai_premarket as ap

LIMIT_BELOW = .03
LIMIT_DAYS = 5
HIT_DAYS = 5
HOLD_DAYS = 20
MAX_DAY_GAIN = .10
MIN_PRICE = 1000
TRAIL_START = .05
TRAIL_GIVEBACK = .05
CATCH_UP = 3               # recent sessions re-read for filings that came in after an earlier run
CONTRACT = re.compile(r"단일판매[ㆍ·]?\s*공급계약\s*체결")
EXCLUDED_NAMES = re.compile(r"스팩|리츠")
TRACK_RECORD = ("지난 14개월 기록(약한 근거): 계약 금액이 매출의 10% 이상인 후보는 공시일 종가 기준 5일 안에 +10%까지 간 게 "
                "44%(10% 미만 28%), 5일 뒤 오른 채 끝난 게 58%(43%)였어요. 지정가 계획은 1회 평균 +1.4%였지만 절반은 "
                "손절이었고, 큰 수익 몇 건에 기대는 구조예요.")
WEAK_NOTE = ("  ⚠️ 시장 약세일: 그 종목 지수가 20일선 아래예요. 지난 기록에서 이런 날 후보는 +10% 닿은 게 38%로, "
             "지수가 20일선 위인 날(47%)보다 낮았어요")
RULE_TEXT = ("규칙: 공급계약 공시 당일 0~10% 상승 · 거래대금 37억 이상 · 계약 금액 매출 10% 이상 · 지수 20일선 아래면 약세일 표시 · "
             "종가 -3% 지정가 5거래일 · 체결가 -3% 손절")


def contract_filings(api_key, day, names, get=None):
    """단일판매·공급계약체결 filings dated `day`, from the official DART list (거래소공시)."""
    import requests
    get = get or requests.get
    out, seen = [], set()
    for page in range(1, 21):
        body = get(ap.DART_LIST, params=dict(crtfc_key=api_key, bgn_de=day.strftime("%Y%m%d"),
                                             end_de=day.strftime("%Y%m%d"), pblntf_ty="I",
                                             page_count=100, page_no=page), timeout=15).json()
        if body.get("status") == "013":          # no filings that day
            break
        if body.get("status") != "000":
            return None                          # unknown: do not treat as "no filings"
        for item in body.get("list", ()):
            code, title = item.get("stock_code") or "", re.sub(r"\s+", " ", item.get("report_nm") or "").strip()
            if (code in names and CONTRACT.search(title) and "정정" not in title
                    and item.get("rcept_dt") == day.strftime("%Y%m%d") and code not in seen):
                seen.add(code)
                out.append(dict(code=code, title=title, rcp=item.get("rcept_no")))
        if page >= int(body.get("total_page") or 1):
            break
    return out


def session_frame(panel, day):
    """Per stock on `day`: close, change, and the 20-session average turnover before it."""
    P = panel.sort_values(["code", "date"])
    g = P.groupby("code", sort=False)
    P = P.assign(prev=g.close.shift(1), close20=g.close.shift(20),
                 avg20=g.value.transform(lambda s: s.rolling(20, min_periods=15).mean().shift(1)))
    return P[P.date == pd.Timestamp(day)].set_index("code")


def candidates(day_frame, filings):
    rows = []
    for f in filings:
        if f["code"] not in day_frame.index:
            continue
        r = day_frame.loc[f["code"]]
        if EXCLUDED_NAMES.search(str(r["name"])) or pd.isna(r.prev) or r.prev <= 0 or pd.isna(r.avg20):
            continue
        chg = r.close / r.prev - 1
        if r.avg20 >= ap.MIN_AVG_TURNOVER and r.close >= MIN_PRICE and 0 <= chg <= MAX_DAY_GAIN:
            flow = (r.get("inst", 0.0) or 0.0) + (r.get("frgn", 0.0) or 0.0)
            rows.append(dict(f, name=str(r["name"]), mkt=str(r.get("mkt", "")), close=float(r.close),
                             chg=round(chg * 100, 2), avg20_eok=round(float(r.avg20) / 1e8, 1),
                             volume_x=round(float(r.value / r.avg20), 2) if r.avg20 > 0 else None,
                             ret20=None if pd.isna(r.close20) or r.close20 <= 0 else round((r.close / r.close20 - 1) * 100, 2),
                             flow_share=round(float(flow / r.value) * 100, 2) if r.value > 0 else None))
    return rows


BIG_SHARE = 10.0
VIEWER = "https://dart.fss.or.kr"
AI_SYSTEM = ("당신은 한국 주식 공시를 읽는 분석가입니다. 각 단일판매·공급계약 공시의 본문만 보고, 공시 다음 5거래일 안에 "
             "주가가 크게 오를 만큼 좋은 소식인지 1~5점으로 매기세요. 계약 규모(매출 대비), 확정 여부, 상대방, "
             "선급금, 계약 기간, 반복 수주인지, 변경계약·자회사 공시인지를 보세요. 본문 밖의 지식이나 회사 이름으로 "
             "판단하지 마세요. 이유는 한국어 40자 안으로 쓰세요.")
AI_SCHEMA = {"type": "object", "properties": {"scores": {"type": "array", "items": {
    "type": "object", "properties": {"code": {"type": "string"}, "score": {"type": "integer"},
                                     "reason": {"type": "string"}}, "required": ["code", "score", "reason"]}}},
    "required": ["scores"]}


def _num(text):
    text = (text or "").replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def parse_filing(text):
    """Contract size, sales share and counterparty from a 단일판매ㆍ공급계약체결 document (both DART layouts)."""
    t = re.sub(r"\s+", " ", text or "")
    find = lambda pattern: (re.search(pattern, t) or [None, None])[1]
    return dict(share=_num(find(r"매출액\s?대비\(%\) ([\d,.]+)")),
                amount=_num(find(r"계약금액(?: 총액)?\(원\) ([\d,]+)")),
                party=(find(r"3\. 계약상대(?:방)? (.*?) - ") or "").strip()[:40] or None,
                what=(find(r"판매ㆍ공급계약 내용 (.*?) 2\. 계약내역") or find(r"체결계약명 (.*?) 2\. 계약내역") or "").strip()[:40] or None,
                subsidiary="자회사" in t[:300])


def filing_text(rcp, get=None):
    """The filing's own text from DART's public viewer (no key needed), or '' when it cannot be read."""
    import html
    import requests
    get = get or requests.get
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        main = get(f"{VIEWER}/dsaf001/main.do", params=dict(rcpNo=rcp), headers=headers, timeout=20).text
        m = re.search(r'viewDoc\("(\d+)", "(\d+)", "(\d+)", "(\d+)", "(\d+)", "(\w+)"', main)
        if not m:
            return ""
        page = get(f"{VIEWER}/report/viewer.do", params=dict(rcpNo=rcp, dcmNo=m.group(2), eleId=0, offset=0,
                                                              length=0, dtd=m.group(6)), headers=headers, timeout=20)
        raw = page.content.decode("cp949", "ignore") if hasattr(page, "content") else page.text
    except Exception as exc:  # a viewer outage must not stop the list
        print(f"filing {rcp} not read: {type(exc).__name__}")
        return ""
    raw = re.sub(r"<style.*?</style>", " ", raw, flags=re.S)
    raw = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    raw = re.sub(r"\.xforms[^{]*\{[^}]*\}", " ", raw)
    return re.sub(r"\s+", " ", raw).strip()


def ai_scores(rows, texts, judge=None):
    """{code: (score, reason)} from one Gemini free-tier call, or {} without a key or on any failure."""
    judge = judge or ap.gemini
    items = [f"[{r['code']}] 공시일 {r['chg']:+.1f}% | {texts[r['code']][:1500]}" for r in rows if texts.get(r["code"])]
    if not items:
        return {}
    try:
        found = judge(ap.GEMINI_JUDGE, AI_SYSTEM, "\n\n".join(items), AI_SCHEMA)
    except Exception as exc:
        print(f"AI judgment failed: {type(exc).__name__}")
        return {}
    out = {}
    for item in (found or {}).get("scores") or ():
        try:
            score = int(item["score"])
        except (KeyError, TypeError, ValueError):
            continue
        if 1 <= score <= 5:
            out[str(item.get("code"))] = (score, str(item.get("reason", ""))[:60])
    return out


def read_filings(rows, get=None, judge=None):
    """Add sales share, counterparty and the recorded AI score to each candidate, in place."""
    texts = {}
    for r in rows:
        texts[r["code"]] = filing_text(r.get("rcp"), get=get) if r.get("rcp") else ""
        r.update(parse_filing(texts[r["code"]]))
    for code, (score, reason) in ai_scores(rows, texts, judge=judge).items():
        for r in rows:
            if r["code"] == code:
                r.update(ai_score=score, ai_reason=reason)
    rows.sort(key=lambda r: -(r.get("share") if r.get("share") is not None else -1))
    return rows


WATCH_CAP_TOP = .20
WATCH_DROP5 = -.07
WATCH_TEXT = "약세일 대형주 규칙(기록만): 지수 20일선 아래 · 시가총액 상위 20% · 5일 -7% 이상 하락 · 외국인 5일 순매수"


def weak_bigcap(panel, day, mood):
    """Record-only: large caps that fell 7%+ in 5 sessions with 5-session foreign net buying, on a
    session when their own index is below its 20-day average. Never alerted."""
    P = panel.sort_values(["code", "date"])
    P = P[P.date <= pd.Timestamp(day)]
    g = P.groupby("code", sort=False)
    P = P.assign(close5=g.close.shift(5), frgn5=g.frgn.transform(lambda s: s.rolling(5, min_periods=5).sum()),
                 avg20=g.value.transform(lambda s: s.rolling(20, min_periods=15).mean().shift(1)))
    D = P[P.date == pd.Timestamp(day)]
    D = D[(D.avg20 >= ap.MIN_AVG_TURNOVER) & (D.close >= MIN_PRICE) & ~D["name"].astype(str).str.contains(EXCLUDED_NAMES)]
    if D.empty:
        return []
    D = D.assign(cap_rank=D.cap.rank(pct=True, ascending=True))
    pick = D[(D.cap_rank >= 1 - WATCH_CAP_TOP) & (D.close / D.close5 - 1 <= WATCH_DROP5) & (D.frgn5 > 0)
             & D.mkt.map(lambda m: mood.get(m) is False)]
    return [dict(code=str(r.code), name=str(r["name"]), mkt=str(r.mkt), close=float(r.close),
                 ret5=round((r.close / r.close5 - 1) * 100, 2), limit=limit_price(r.close),
                 signal_date=day.isoformat(), alerted=False) for _, r in pick.iterrows()]


def watch_lines(state):
    judged = [t for t in state.get("watch", []) if t.get("hit10") is not None]
    done = [t for t in state.get("watch", []) if t.get("ret") is not None]
    if not state.get("watch"):
        return [WATCH_TEXT, "  아직 기록된 후보가 없어요."]
    pct = lambda xs: f"{np.mean(xs) * 100:.0f}%" if xs else "-"
    return [WATCH_TEXT,
            f"  기록 {len(state['watch'])}건, 5일이 지난 {len(judged)}건: +10% 닿음 {pct([t['hit10'] for t in judged])} "
            f"(연구 43%), 5일 뒤 오름 {pct([t['close5'] > 0 for t in judged])} (연구 57%)",
            f"  끝난 계획 {len(done)}건" + (f", 평균 {np.mean([t['ret'] for t in done]):+.2f}% (연구 +0.29%)" if done else "")]


def limit_price(close):
    from tradable_signal import floor_order_price
    return floor_order_price(close * (1 - LIMIT_BELOW))


def settle(state, panel):
    """Work each record out from the prices again, so running twice changes nothing."""
    P = panel.sort_values(["code", "date"])
    by_code = {c: g.reset_index(drop=True) for c, g in P.groupby("code")}
    for t in state.get("trades", []):
        rows = by_code.get(t["code"])
        for k in ("max5", "close5", "hit10", "fill_date", "entry", "exit_date", "exit", "why", "ret", "last", "days"):
            t.pop(k, None)
        t["status"] = "대기"
        if rows is None:
            continue
        after = rows[rows.date > pd.Timestamp(t["signal_date"])].reset_index(drop=True)
        first5 = after.head(HIT_DAYS)
        if len(first5):
            t["max5"] = round((first5.high.max() / t["close"] - 1) * 100, 2)
        if len(first5) == HIT_DAYS:
            t["close5"] = round((first5.close.iloc[-1] / t["close"] - 1) * 100, 2)
            t["hit10"] = bool(t["max5"] >= 10)
        fill_i = None
        for i, r in after.head(LIMIT_DAYS).iterrows():
            if r.low <= t["limit"]:
                fill_i, price = i, float(min(r.open, t["limit"]))
                break
        if fill_i is None:
            if len(after) >= LIMIT_DAYS:
                t["status"] = "미체결"
            continue
        t.update(fill_date=after.date[fill_i].date().isoformat(), entry=price, status="보유")
        stop, peak = price * (1 - ap.STOCK_STOP_PCT), None
        for n, (_, r) in enumerate(after.iloc[fill_i:fill_i + HOLD_DAYS].iterrows(), start=1):
            t["last"], t["days"] = float(r.close), n
            if r.low <= stop:
                out = min(float(r.open), stop) if n > 1 else stop
                t.update(exit_date=r.date.date().isoformat(), exit=out, why="손절", status="끝")
                break
            if r.close >= price * (1 + TRAIL_START):
                peak = max(peak or 0.0, float(r.close))
            if peak and r.close < peak * (1 - TRAIL_GIVEBACK):
                t.update(exit_date=r.date.date().isoformat(), exit=float(r.close), why="고점 대비 -5%", status="끝")
                break
            if n == HOLD_DAYS:
                t.update(exit_date=r.date.date().isoformat(), exit=float(r.close), why="기록 20거래일 마감", status="끝")
        if t.get("exit") is not None:
            t["ret"] = round((t["exit"] / price - 1 - ap.ROUND_TRIP_COST) * 100, 2)
    return state


def valid_sessions(day):
    return [d for d in ap.sessions_between(day + timedelta(days=1), day + timedelta(days=14))][:LIMIT_DAYS]


def alert_lines(day, rows, now):
    from market_labels import badge
    sessions = valid_sessions(day)
    lines = [f"{badge('KR')} · 🧪 [시험 규칙] 공급계약 공시 뒤 눌림 후보 · {day.isoformat()} 공시",
             "오를 가능성이 조금 더 높은 종목 목록이에요. 매매는 직접 판단하세요. 자동 주문은 없어요."]
    if sessions and now.date() >= sessions[0] and now.hour >= 9:
        lines.append(f"늦게 보냈어요: {sessions[0].month}/{sessions[0].day} 장이 이미 열린 뒤예요.")
    for r in rows:
        span = f"{sessions[0].month}/{sessions[0].day}~{sessions[-1].month}/{sessions[-1].day}" if sessions else "다음 5거래일"
        lines += ["",
                  f"• {r['name']} ({r['code']}) · 공시일 {r['chg']:+.1f}% · 종가 {r['close']:,.0f}원",
                  f"  공시: {r['title']}" + (f" · {r['what']}" if r.get("what") else ""),
                  f"  지정가 {r['limit']:,.0f}원(종가 -3%) · {span} 유효 · 산 값 -3% 손절",
                  "  파는 법: 종가가 산 값 +5%를 넘은 뒤, 가장 높은 종가에서 -5% 내려오면 매도"]
        if r.get("share") is None:
            lines.append("  공시 확인: 공시 본문을 못 읽어서 계약 금액 기준 없이 보냈어요")
        if r.get("index_ok") is None:
            lines.append("  시장 확인: 지수 자료를 못 읽어서 20일선 확인 없이 보냈어요")
        elif r.get("index_ok") is False:
            lines.append(WEAK_NOTE)
    lines += ["", TRACK_RECORD, RULE_TEXT]
    return lines


def summary_lines(state, today, days=7):
    from market_labels import badge
    start = (today - timedelta(days=days - 1)).isoformat()
    trades = state.get("trades", [])
    new = [t for t in trades if t["signal_date"] >= start]
    judged = [t for t in trades if t.get("hit10") is not None]
    done = [t for t in trades if t.get("exit_date") and t["exit_date"] >= start]
    total = [t for t in trades if t.get("ret") is not None]
    pct = lambda xs: f"{np.mean(xs) * 100:.0f}%" if xs else "-"
    lines = [f"{badge('KR')} · 🧪 [시험 규칙] 공급계약 눌림 후보 주간 정리 · {today.isoformat()}",
             f"이번 주 후보 {len(new)}건, 지정가 체결 {sum(1 for t in new if t.get('entry'))}건",
             f"5일이 지난 후보 {len(judged)}건: 5일 안 +10% 닿음 {pct([t['hit10'] for t in judged])}, "
             f"5일 뒤 오른 채 끝남 {pct([t['close5'] > 0 for t in judged])} (연구 전체 35% · 48%)",
             f"이번 주 끝난 계획 {len(done)}건"
             + (f", 평균 {np.mean([t['ret'] for t in done]):+.2f}%" if done else ""),
             f"시작 뒤 끝난 계획 {len(total)}건"
             + (f", 평균 {np.mean([t['ret'] for t in total]):+.2f}%, 손절 {sum(t['why'] == '손절' for t in total)}건" if total else "")]
    lines += comparison_lines(judged)
    lines += watch_lines(state)
    for t in done[:10]:
        lines.append(f"• {t['name']} ({t['code']}) · {t['why']} · {t['ret']:+.2f}% ({t['days']}일)")
    for t in [t for t in new if not t.get("exit_date")][:10]:
        peak = f" · 5일 안 최고 {t['max5']:+.1f}%" if t.get("max5") is not None else ""
        lines.append(f"• {t['signal_date']} {t['name']} ({t['code']}) · 지정가 {t['limit']:,.0f}원 · {t['status']}{peak}")
    lines.append(RULE_TEXT)
    return lines


FEATURES = (("chg", "공시일 상승률(%)"), ("volume_x", "거래대금 20일 평균 대비(배)"),
            ("ret20", "20일 상승률(%)"), ("share", "계약 규모(매출 대비 %)"), ("flow_share", "기관+외국인 순매수 / 거래대금(%)"))


def comparison_lines(judged):
    """Hits (+10% within 5 sessions) against misses, so the rule can be tightened with evidence."""
    hits = [t for t in judged if t.get("hit10")]
    misses = [t for t in judged if t.get("hit10") is False]
    lines = [f"맞은 후보(+10% 닿음) {len(hits)}건 vs 틀린 후보 {len(misses)}건, 중간값 비교:"]
    for key, label in FEATURES:
        a = [t[key] for t in hits if t.get(key) is not None]
        b = [t[key] for t in misses if t.get(key) is not None]
        if a and b:
            lines.append(f"  {label}: 맞음 {np.median(a):.2f} · 틀림 {np.median(b):.2f}")
    strong = [t for t in judged if t.get("index_ok") is not False]
    weak = [t for t in judged if t.get("index_ok") is False]
    if weak:
        lines.append(f"  시장 약세일(지수 20일선 아래) 후보 {len(weak)}건: +10% 닿음 "
                     f"{np.mean([t['hit10'] for t in weak]) * 100:.0f}% (그 밖의 날 후보 {len(strong)}건 "
                     f"{np.mean([t['hit10'] for t in strong]) * 100 if strong else 0:.0f}%)")
    for name, keep in (("계약 금액 매출 10% 이상(보낸 후보)", lambda t: t.get("share") is None or t["share"] >= BIG_SHARE),
                       ("AI 판단 3점 이상(기록만)", lambda t: (t.get("ai_score") or 0) >= 3)):
        a = [t for t in judged if keep(t)]
        b = [t for t in judged if not keep(t)]
        if a and b:
            lines.append(f"  {name} {len(a)}건 +10% 닿음 {np.mean([t['hit10'] for t in a]) * 100:.0f}% · "
                         f"나머지 {len(b)}건 {np.mean([t['hit10'] for t in b]) * 100:.0f}%")
    if min(len(hits), len(misses)) < 20:
        lines.append("  아직 표본이 적어요(각 20건 미만). 기준은 표본이 쌓인 뒤에 좁혀요.")
    return lines


def market_mood(day, loader=None):
    """{'STK': bool, 'KSQ': bool}: each index above its 20-day average on the session. A market whose
    index cannot be read (error or fewer than 20 closes) is left out, so its candidates go out with a
    note instead of being held back by missing data."""
    loader = loader or ap._index_closes
    out = {}
    for mkt, symbol in (("STK", "^KS11"), ("KSQ", "^KQ11")):
        try:
            closes = loader(symbol)
            closes = closes[closes.index <= pd.Timestamp(day)]
        except Exception as exc:  # a data outage must not stop the list
            print(f"index check failed for {symbol}: {exc}")
            continue
        if len(closes) >= 20 and pd.Timestamp(closes.index[-1]).date() == day:
            out[mkt] = bool(closes.iloc[-1] > closes.tail(20).mean())
    return out


def load_state(path):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"trades": [], "days": {}, "summaries": {}}


def run(now, panel, state, api_key, *, get=None, send=None, alerts=True, index_loader=None, viewer_get=None, judge=None):
    """Read recent sessions' filings, record new candidates, send them once, settle the rest."""
    today = ap.last_closed_session(now)
    have = set(pd.to_datetime(panel.date).dt.date) if len(panel) else set()
    days_state = state.setdefault("days", {})
    sender = ap.send if send is None else send
    sent_rows = []
    for day in ap.previous_sessions(today, CATCH_UP):
        record = days_state.get(day.isoformat(), {})
        # A session is final once read on a later date or after 20:00 on the day itself.
        if record.get("final"):
            continue
        if day not in have:
            print(f"{day}: price data not ready"); continue
        frame = session_frame(panel, day)
        mood = market_mood(day, index_loader)
        try:
            seen = {(t["code"], t["signal_date"]) for t in state.setdefault("watch", [])}
            state["watch"] += [w for w in weak_bigcap(panel, day, mood) if (w["code"], w["signal_date"]) not in seen]
        except Exception as exc:  # the record-only rule must never stop the alerts
            print(f"{day}: weak-market large-cap record failed: {exc}")
        filings = contract_filings(api_key, day, dict(zip(frame.index, frame["name"])), get=get)
        if filings is None:
            print(f"{day}: DART list unavailable"); continue
        known = {t["code"] for t in state["trades"] if t["signal_date"] == day.isoformat()}
        fresh = [dict(r, limit=limit_price(r["close"]), signal_date=day.isoformat(),
                      recorded_at=now.isoformat()) for r in candidates(frame, filings) if r["code"] not in known]
        for r in fresh:
            r["index_ok"] = mood.get(r.get("mkt"))
        read_filings(fresh, get=viewer_get, judge=judge)
        to_send = [r for r in fresh if r.get("share") is None or r["share"] >= BIG_SHARE]
        if to_send and alerts:
            if sender(alert_lines(day, to_send, now)) <= 0:
                print(f"{day}: Telegram not sent; will retry"); continue
        for r in fresh:
            r["alerted"] = bool(alerts) and (r.get("share") is None or r["share"] >= BIG_SHARE)
        state["trades"].extend(fresh)
        sent_rows += fresh
        final = now.date() > day or now.hour >= 20
        days_state[day.isoformat()] = dict(final=final, filings=len(filings),
                                           candidates=sorted(known | {r["code"] for r in fresh}), read_at=now.isoformat())
    if len(panel):
        settle(state, panel)
        settle({"trades": state.get("watch", [])}, panel)
    if ap.ends_week(today) and not state.setdefault("summaries", {}).get(today.isoformat()) and alerts:
        if sender(summary_lines(state, today)) > 0:
            state["summaries"][today.isoformat()] = True
    return sent_rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", default="ai-premarket-panel.csv.gz")
    parser.add_argument("--state", default="contract-dip-state.json")
    args = parser.parse_args()
    api_key = os.getenv("DART_API_KEY", "").strip()
    if not api_key:
        print("DART_API_KEY not set; contract filings cannot be read"); return 0
    now = datetime.now(ap.KST)
    state = load_state(args.state)
    panel = ap.load_panel(args.panel)
    alerts = os.getenv("CONTRACT_DIP_ALERTS", "true").strip().lower() != "false"
    rows = run(now, panel, state, api_key, alerts=alerts)
    Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
    print(f"[시험 규칙] contract dip candidates: {[(r['code'], r['name'], r['limit']) for r in rows]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
