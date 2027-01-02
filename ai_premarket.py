"""AI pre-open picks for KRX stocks, kept on paper: no orders and no buy signal.

Every trading morning (about 08:05 KST) this reads the filings and news published since the
previous close, has Claude judge them, joins that with two rules from the 2025-2026 research
(see "Rules" below) and sends at most three picks to Telegram marked [모의]. After the close it
fills each pick at that day's open and follows it with the stop and its sell rule, so the log
shows what following the picks would have earned. Friday evening it sends a weekly summary
that puts the paper profit next to the AI cost.

Rules (research on all KOSPI/KOSDAQ stocks, 2025-01 to 2026-12, stop -3%, cost 0.3%):
* trend_theme: 52-week high, close above a rising 20-day average, 20-day gain >= 15%, turnover
  >= 1.5x its 20-day average, the 8 stocks that moved most like it over 120 sessions up >= 10%
  over 20 days, institutions + foreigners net buyers over 5 sessions, index above its 20-day
  average. Sold when the close falls below the 20-day average.
* leader_flow: turnover leaders that rose, institutions + foreigners net buyers over 5 sessions,
  index above its 20-day average. Sold after two sessions of institution + foreign net selling.
Every pick is also stopped at -3% from its entry (STOCK_STOP_PCT, the stock rule).

AI is free first. Each morning makes two calls: a screen over every filing and headline, then
one judgment over the short list and the rule candidates. Both go to the Gemini API free tier
(GEMINI_API_KEY, from Google AI Studio) first. Only when that key is missing or a call fails
(for example the free daily limit) does the call go to Claude (ANTHROPIC_API_KEY): Claude Haiku
for the screen, Claude Opus for the judgment. Claude spend is capped per month
(AI_MONTHLY_BUDGET_USD, default 10). With neither key, or past the cap, the AI step is skipped and
the rule picks still go out. Only public filings, headlines and market numbers are sent; Google
may use free-tier requests to improve its products.
"""
import argparse
import concurrent.futures as cf
import html
import json
import os
import re
import subprocess
import time
import urllib.parse
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from candidate_selection import MIN_AVERAGE_TURNOVER

KST = ZoneInfo("Asia/Seoul")
KRX = "https://data.krx.co.kr/comm/bldAttendant/getJsonData.cmd"
KRX_REFERER = "https://data.krx.co.kr/contents/MDC/MDI/mdiLoader/index.cmd?menuId=MDC0201020101"
DART_LIST = "https://opendart.fss.or.kr/api/list.json"
HISTORY_SESSIONS = 330          # 250 for the 52-week high plus room to replay past mornings
MIN_AVG_TURNOVER = MIN_AVERAGE_TURNOVER["KR"]   # the scanner's domestic 20-day average turnover floor, 37억 (2026-12-31)
STOCK_STOP_PCT = .03            # stock stop rule; this module only lists stocks, not funds
ROUND_TRIP_COST = .003
MAX_PICKS = 3
MAX_OPEN = 9
SCREEN_MODEL = "claude-haiku-5-5"
JUDGE_MODEL = "claude-opus-5-6"
PRICES = {SCREEN_MODEL: (0.10, 0.50), JUDGE_MODEL: (4.00, 20.00)}   # USD per million tokens
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_SCREEN = os.getenv("GEMINI_SCREEN_MODEL") or "gemini-3.1-flash-lite"   # free tier
GEMINI_JUDGE = os.getenv("GEMINI_JUDGE_MODEL") or "gemini-3.5-flash"          # free tier
DEFAULT_BUDGET = 10.0
FILING_KINDS = re.compile(r"자기주식취득결정|무상증자결정|단일판매[ㆍ·]?공급계약체결|영업\(잠정\)실적|"
                          r"유상증자결정|전환사채권발행결정|신주인수권부사채권발행결정|투자판단관련주요경영사항|"
                          r"기술도입|기술이전|품목허가|임상시험")
COLUMNS = "date code name mkt open high low close value cap inst frgn".split()


# ---------------------------------------------------------------- market data (KRX)
def _num(text):
    try:
        return float(str(text).replace(",", ""))
    except ValueError:
        return np.nan


def krx(form, attempts=6):
    """KRX answers plain Python requests with an error page; curl is accepted. When it is
    asked too fast it redirects to a block page for a while, so wait longer each time."""
    for i in range(attempts):
        out = subprocess.run(["curl", "-s", "--max-time", "40", KRX, "-A", "Mozilla/5.0",
                              "-H", "Referer: " + KRX_REFERER, "--data", urllib.parse.urlencode(form)],
                             capture_output=True, text=True).stdout
        try:
            body = json.loads(out)
            return body.get("OutBlock_1") or body.get("output") or []
        except json.JSONDecodeError:
            time.sleep(5 * (i + 1))
    return None


def krx_session(day):
    """All KOSPI/KOSDAQ stocks for one session: prices, turnover, institution and foreign net buying."""
    s = day.strftime("%Y%m%d")
    price = krx(dict(bld="dbms/MDC/STAT/standard/MDCSTAT01501", locale="ko_KR", mktId="ALL", trdDd=s,
                     share="1", money="1", csvxls_isNo="false"))
    flows = {}
    for kind, code in (("inst", "7050"), ("frgn", "9000")):
        rows = krx(dict(bld="dbms/MDC/STAT/standard/MDCSTAT02401", locale="ko_KR", mktId="ALL",
                        invstTpCd=code, strtDd=s, endDd=s, share="2", money="3", csvxls_isNo="false"))
        if rows is None:
            return None
        flows[kind] = {r["ISU_SRT_CD"]: _num(r["NETBID_TRDVAL"]) for r in rows}
    if not price:
        return None
    rows = [(pd.Timestamp(day), r["ISU_SRT_CD"], r["ISU_ABBRV"], r["MKT_ID"], _num(r["TDD_OPNPRC"]),
             _num(r["TDD_HGPRC"]), _num(r["TDD_LWPRC"]), _num(r["TDD_CLSPRC"]), _num(r["ACC_TRDVAL"]),
             _num(r["MKTCAP"]), flows["inst"].get(r["ISU_SRT_CD"], 0.0), flows["frgn"].get(r["ISU_SRT_CD"], 0.0))
            for r in price if r.get("MKT_ID") in ("STK", "KSQ")]
    frame = pd.DataFrame(rows, columns=COLUMNS)
    return frame[(frame.open > 0) & (frame.close > 0)]


def sessions_between(start, end):
    import exchange_calendars
    cal = exchange_calendars.get_calendar("XKRX")
    return [d.date() for d in cal.sessions_in_range(start.isoformat(), end.isoformat())]


def previous_sessions(end, count):
    import exchange_calendars
    cal = exchange_calendars.get_calendar("XKRX")
    last = cal.date_to_session(end.isoformat(), direction="previous")
    return [d.date() for d in cal.sessions_window(last, -count)]


CLOSE_DONE = "15:40"            # KRX data for a session is published after this (KST)


def last_closed_session(now):
    """The newest session whose close is over at `now` (KST). A late evening run that starts after
    midnight still belongs to the session before it."""
    today = now.date()
    if sessions_between(today, today) and now.time() >= datetime.strptime(CLOSE_DONE, "%H:%M").time():
        return today
    return previous_sessions(today - timedelta(days=1), 1)[-1]


def ends_week(day):
    """True when `day` is the last session of its week, so the weekly summary covers it."""
    after = sessions_between(day + timedelta(days=1), day + timedelta(days=8))
    return not after or after[0].isocalendar()[1] != day.isocalendar()[1]


def update_panel(panel, through, fetch=krx_session):
    """Add the sessions missing up to `through`, keeping the last HISTORY_SESSIONS."""
    wanted = previous_sessions(through, HISTORY_SESSIONS)
    have = set(panel.date.dt.date) if len(panel) else set()
    missing = [d for d in wanted if d not in have]
    frames, failed = [], 0
    for d in missing:          # one at a time: KRX blocks fast callers for a while
        frame = fetch(d)
        if frame is not None and len(frame):
            frames.append(frame)
            print(f"KRX {d}: {len(frame)} stocks", flush=True)
            failed = 0
        else:
            failed += 1
            print(f"KRX {d}: no data", flush=True)
            if failed >= 3:
                print("KRX is not answering; stopped fetching", flush=True)
                break
    panel = pd.concat([panel, *frames], ignore_index=True) if frames else panel
    keep = pd.Timestamp(wanted[0])
    panel = panel[panel.date >= keep].drop_duplicates(["date", "code"], keep="last")
    return panel.sort_values(["code", "date"]).reset_index(drop=True), len(missing) - len(frames)


# ---------------------------------------------------------------- features and rule candidates
def features(panel):
    """Per stock and session: everything both rules need, known after that session's close."""
    P = panel.sort_values(["code", "date"]).copy()
    g = P.groupby("code")
    P["val20"] = g.value.transform(lambda s: s.rolling(20, min_periods=15).mean())
    P["ma20"] = g.close.transform(lambda s: s.rolling(20).mean())
    P["ma20_up"] = g.ma20.transform(lambda s: s.diff(5)) > 0
    P["hi250"] = g.high.transform(lambda s: s.rolling(250, min_periods=120).max().shift(1))
    P["ret20"] = g.close.transform(lambda s: s / s.shift(20) - 1)
    P["vx"] = P.value / g.value.transform(lambda s: s.rolling(20, min_periods=15).mean().shift(1))
    P["nf"] = P.inst + P.frgn
    P["nf5"] = g.nf.transform(lambda s: s.rolling(5).sum())
    P["chg"] = g.close.transform(lambda s: s.pct_change())
    return P


def peer_strength(P, asof, lookback=120, top=8, min_corr=.4):
    """Average 20-day return of the stocks whose daily moves were most alike over `lookback` sessions."""
    hist = P[(P.date < asof) & (P.val20 >= MIN_AVG_TURNOVER)]
    days = sorted(hist.date.unique())[-lookback:]
    ret = hist[hist.date.isin(days)].pivot(index="date", columns="code", values="chg")
    ret = ret.loc[:, ret.notna().sum() >= int(lookback * .8)]
    if ret.shape[1] < 20:
        return {}
    corr = ret.corr(min_periods=int(lookback * .66)).to_numpy()
    np.fill_diagonal(corr, np.nan)
    now = P[P.date == asof].set_index("code").ret20
    cols = ret.columns.to_numpy()
    out = {}
    for j, code in enumerate(cols):
        row = corr[j]
        near = np.where(row >= min_corr)[0]
        if len(near) < 3:
            continue
        peers = cols[near[np.argsort(-row[near])][:top]]
        out[code] = float(np.nanmean([now.get(p, np.nan) for p in peers]))
    return out


def index_above_ma20(asof, loader=None):
    """KOSPI and KOSDAQ above their 20-day averages as of the session `asof`."""
    loader = loader or _index_closes
    out = {}
    for mkt, symbol in (("STK", "^KS11"), ("KSQ", "^KQ11")):
        closes = loader(symbol)
        closes = closes[closes.index <= pd.Timestamp(asof)]
        out[mkt] = bool(len(closes) >= 20 and closes.iloc[-1] > closes.tail(20).mean())
    return out


def _index_closes(symbol):
    import yfinance as yf
    frame = yf.Ticker(symbol).history(period="6mo", interval="1d", auto_adjust=False)
    return pd.Series(frame.Close.to_numpy(), index=pd.to_datetime(frame.index.date))


def rule_candidates(P, asof, index_ok, peers):
    day = P[(P.date == asof) & (P.val20 >= MIN_AVG_TURNOVER) & (P.close >= 1000)].copy()
    day["peer20"] = day.code.map(peers)
    market = day.mkt.map(index_ok).fillna(False).astype(bool)
    flow = day.nf5 > 0
    trend = ((day.close >= day.hi250) & (day.close > day.ma20) & day.ma20_up & (day.ret20 >= .15)
             & (day.vx >= 1.5) & (day.peer20 >= .10) & flow & market)
    leader = (day.chg > 0) & flow & market
    picks = []
    for _, r in day[trend].sort_values("ret20", ascending=False).iterrows():
        picks.append(_candidate(r, "trend_theme"))
    lead = day[leader].sort_values("value", ascending=False).head(9)
    for _, r in lead.iterrows():
        if r.code not in {p["code"] for p in picks}:
            picks.append(_candidate(r, "leader_flow"))
    return picks


def _candidate(r, rule):
    return dict(code=r.code, name=r["name"], rule=rule, close=float(r.close),
                ret20=round(float(r.ret20) * 100, 1), turnover_x=round(float(r.vx), 2),
                flow5_eok=round(float(r.nf5) / 1e8, 1),
                peer20=None if pd.isna(r.get("peer20")) else round(float(r.peer20) * 100, 1))


# ---------------------------------------------------------------- filings and news
def dart_filings(api_key, start, end, names, get=None):
    """Listed-company filings of the kinds that can move a price, from the official DART list."""
    import requests
    get = get or requests.get
    out = []
    for page in range(1, 11):
        body = get(DART_LIST, params=dict(crtfc_key=api_key, bgn_de=start.strftime("%Y%m%d"),
                                          end_de=end.strftime("%Y%m%d"), page_count=100, page_no=page),
                   timeout=15).json()
        if body.get("status") != "000":
            break
        for item in body.get("list", ()):
            code, title = item.get("stock_code") or "", item.get("report_nm") or ""
            if code in names and FILING_KINDS.search(title) and "정정" not in title:
                out.append(dict(code=code, name=names[code], title=re.sub(r"\s+", " ", title).strip(),
                                rcp=item.get("rcept_no"), date=item.get("rcept_dt")))
        if page >= int(body.get("total_page") or 1):
            break
    return out


def filing_text(rcp, limit=2500):
    """The filing body from DART's own viewer, as plain text."""
    m = None
    for i in range(3):        # DART sometimes answers an empty page; it works a moment later
        page = subprocess.run(["curl", "-s", "--max-time", "30", f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcp}",
                               "-A", "Mozilla/5.0"], capture_output=True).stdout.decode("utf-8", "ignore")
        m = re.search(r'viewDoc\("(\d{14})", "(\d+)"', page)
        if m:
            break
        time.sleep(3 * (i + 1))
    if not m:
        return ""
    raw = subprocess.run(["curl", "-s", "--max-time", "30", "-A", "Mozilla/5.0",
                          f"https://dart.fss.or.kr/report/viewer.do?rcpNo={rcp}&dcmNo={m.group(2)}"
                          "&eleId=0&offset=0&length=0&dtd=HTML"], capture_output=True).stdout
    text = raw.decode("cp949", "ignore")
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[^{}]{0,200}\{[^{}]*\}", " ", text)         # stylesheet rules left outside a tag
    return re.sub(r"\s+", " ", text).strip()[:limit]


def news(query, after, before, limit=8):
    """Headlines from Google News between two dates (KST)."""
    import requests
    q = f"{query} after:{after.isoformat()} before:{before.isoformat()}"
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(dict(q=q, hl="ko", gl="KR", ceid="KR:ko"))
    try:
        root = ElementTree.fromstring(requests.get(url, timeout=10).content)
    except Exception:
        return []
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        try:
            when = parsedate_to_datetime(item.findtext("pubDate")).astimezone(KST).strftime("%m-%d %H:%M")
        except Exception:
            when = ""
        out.append(f"{when} {title}")
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- AI judgment
SCREEN_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["keep"],
                 "properties": {"keep": {"type": "array", "items": {"type": "integer"}}}}
JUDGE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["themes", "picks"],
    "properties": {
        "themes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["event", "theme", "stocks"],
            "properties": {"event": {"type": "string"}, "theme": {"type": "string"},
                           "stocks": {"type": "array", "items": {"type": "string"}}}}},
        "picks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["code", "name", "new_event", "priced_in", "impact", "theme", "reason", "confidence"],
            "properties": {"code": {"type": "string"}, "name": {"type": "string"},
                           "new_event": {"type": "boolean"},
                           "priced_in": {"type": "string", "enum": ["no", "partly", "mostly"]},
                           "impact": {"type": "string", "enum": ["small", "medium", "large"]},
                           "theme": {"type": "string"}, "reason": {"type": "string"},
                           "confidence": {"type": "integer"}}}}}}

SCREEN_PROMPT = """You screen Korean stock filings and news headlines published since the last market close.
Keep only the items that could plausibly move a listed Korean stock's price over the next days: new
contracts, earnings surprises, buybacks, bonus issues, dilution, approvals, and events (security breaches,
policy, supply shocks, wars) that bear on a group of stocks. Drop routine items and items about price
moves alone. Return the indexes of the items to keep."""

JUDGE_PROMPT = """You are a careful Korean equity analyst helping with a paper-trading log; nothing you say places
an order. For the trading day that opens next, choose at most 3 stocks that are more likely than not to keep
rising for several days. Use only the stocks in the CANDIDATES and UNIVERSE lists, and copy their codes exactly.

For each filing or news item, judge: is it new information or a repeat of something already known; how much
of it the price has already taken in (look at the 20-day gain and how far the stock is above its average);
how large it is relative to the company (for a contract, compare it with yearly revenue); and which theme and
which other listed stocks it connects to (for example, a wave of hacking incidents -> security software).

Prefer stocks where a new event, a theme that is still spreading, and institution or foreign buying point the
same way. Avoid stocks whose news is mostly priced in, whose filings dilute shareholders, or whose only support
is a price move. If nothing qualifies, return no picks; an empty list is a good answer on a quiet day.
Give confidence as an integer from 0 to 100. Write reason in Korean, in one short sentence."""


def usage_cost(model, usage):
    price_in, price_out = PRICES[model]
    tokens_in = (usage.input_tokens or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    tokens_in += (getattr(usage, "cache_read_input_tokens", 0) or 0) * .1
    return (tokens_in * price_in + (usage.output_tokens or 0) * price_out) / 1e6


def _call(client, model, system, content, schema, effort, max_tokens=8000):
    try:
        import anthropic
        api_errors = (anthropic.APIStatusError, anthropic.APIConnectionError)
    except ImportError:       # a test client needs no SDK; the workflow installs it
        api_errors = ()
    kwargs = dict(model=model, max_tokens=max_tokens, system=system,
                  messages=[{"role": "user", "content": content}],
                  output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}})
    try:
        if model == JUDGE_MODEL:
            response = client.beta.messages.create(betas=["server-side-fallback-2026-07-01"],
                                                   fallbacks="default", **kwargs)
        else:
            response = client.messages.create(**kwargs)
    except api_errors as error:
        print(f"AI call failed ({model}): {getattr(error, 'status_code', None) or type(error).__name__}")
        return None, 0.0
    cost = usage_cost(model, response.usage)
    if response.stop_reason != "end_turn":
        print(f"AI call stopped ({model}): {response.stop_reason}")
        return None, cost
    text = next((b.text for b in reversed(response.content) if b.type == "text"), "")
    try:
        return json.loads(text), cost
    except json.JSONDecodeError:
        return None, cost


def _json_in(value, need):
    """Find the first JSON object holding key `need` in a response body of unknown shape."""
    if isinstance(value, dict):
        if need in value:
            return value
        for v in value.values():
            found = _json_in(v, need)
            if found is not None:
                return found
    elif isinstance(value, list):
        for v in value:
            found = _json_in(v, need)
            if found is not None:
                return found
    elif isinstance(value, str) and need in value:
        try:
            return _json_in(json.loads(value), need)
        except json.JSONDecodeError:
            return None
    return None


def gemini(model, system, content, schema, post=None):
    """One call to the Gemini API free tier. Returns the parsed JSON, or None on any failure."""
    import requests
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    post = post or requests.post
    need = schema["required"][0]
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    tries = (
        (f"{GEMINI}/interactions", dict(model=model, system_instruction=system, input=content,
                                        response_format=dict(type="text", mime_type="application/json",
                                                             schema=schema))),
        (f"{GEMINI}/models/{model}:generateContent",
         dict(systemInstruction=dict(parts=[dict(text=system)]), contents=[dict(role="user", parts=[dict(text=content)])],
              generationConfig=dict(responseMimeType="application/json", responseJsonSchema=schema))),
    )
    for url, body in tries:
        try:
            response = post(url, headers=headers, json=body, timeout=180)
        except Exception as error:
            print(f"Gemini call failed ({model}): {type(error).__name__}")
            continue
        if response.status_code != 200:
            print(f"Gemini call failed ({model}): HTTP {response.status_code}")
            if response.status_code == 429:
                return None          # free daily limit: go to the paid fallback
            continue
        try:
            found = _json_in(response.json(), need)
        except ValueError:
            found = None
        if found is not None:
            return found
    return None


def month_spend(state, today):
    key = today.strftime("%Y-%m")
    return sum(v for d, v in state.get("ai_cost", {}).items() if d.startswith(key))


def _stage(state, today, budget, client, free, paid, system, content, schema, effort, max_tokens):
    """Free model first; Claude only when the free call gave nothing and the budget allows."""
    result = gemini(free, system, content, schema)
    if result is not None:
        return result, "무료 Gemini", client
    if not os.getenv("ANTHROPIC_API_KEY") and client is None:
        return None, "키 없음", client
    if month_spend(state, today) >= budget:
        return None, f"이번 달 Claude 상한 ${budget:.0f} 도달", client
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    result, cost = _call(client, paid, system, content, schema, effort, max_tokens)
    state.setdefault("ai_cost", {})
    state["ai_cost"][today.isoformat()] = round(state["ai_cost"].get(today.isoformat(), 0) + cost, 4)
    return result, "Claude", client


def ai_judge(state, today, candidates, universe, items, budget, client=None):
    """A screen over every item, then one judgment over the short list."""
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or client is not None):
        return None, "키 없음"
    kept = items
    if len(items) > 12:
        listing = "\n".join(f"[{i}] {it['text'][:300]}" for i, it in enumerate(items))
        screen, _, client = _stage(state, today, budget, client, GEMINI_SCREEN, SCREEN_MODEL, SCREEN_PROMPT,
                                   listing, SCREEN_SCHEMA, "low", 4000)
        if screen is not None:
            keep = {i for i in screen.get("keep", []) if isinstance(i, int) and 0 <= i < len(items)}
            kept = [it for i, it in enumerate(items) if i in keep][:40]
    body = json.dumps(dict(date=today.isoformat(), candidates=candidates, universe=universe,
                           items=[it["text"] for it in kept]), ensure_ascii=False)
    judged, used, client = _stage(state, today, budget, client, GEMINI_JUDGE, JUDGE_MODEL, JUDGE_PROMPT,
                                  body, JUDGE_SCHEMA, "medium", 16000)
    if judged is None:
        return None, used if used != "Claude" else "AI 답 없음"
    return judged, used


def choose(candidates, judged, universe_codes, open_codes):
    """AI picks first (only known codes, not already held), then rule candidates."""
    by_code = {c["code"]: c for c in candidates}
    picks = []
    for p in (judged or {}).get("picks", []):
        code = str(p.get("code", "")).strip()
        if code in open_codes or code in {x["code"] for x in picks}:
            continue
        if code not in by_code and code not in universe_codes:
            continue
        if p.get("priced_in") == "mostly" or int(p.get("confidence", 0)) < 50:
            continue
        base = by_code.get(code, dict(code=code, name=p.get("name"), rule="ai_only"))
        picks.append(dict(base, ai=dict(reason=p.get("reason"), theme=p.get("theme"),
                                        new_event=p.get("new_event"), priced_in=p.get("priced_in"),
                                        impact=p.get("impact"), confidence=p.get("confidence"))))
        if len(picks) == MAX_PICKS:
            return picks
    if judged is None:   # no AI: the rules alone, trend_theme first
        for c in sorted(candidates, key=lambda c: c["rule"] != "trend_theme"):
            if c["code"] not in open_codes and c["code"] not in {x["code"] for x in picks}:
                picks.append(dict(c))
            if len(picks) == MAX_PICKS:
                break
    return picks


# ---------------------------------------------------------------- paper log
EXIT_TEXT = {"trend_theme": "종가가 20일선 아래", "leader_flow": "기관·외국인 2일 연속 순매도",
             "ai_only": "종가가 20일선 아래"}


def settle(state, P):
    """Fill each pick at its day's open, then apply the stop and its sell rule session by session."""
    closed = []
    for t in state.get("trades", []):
        if t.get("exit_date"):
            continue
        rows = P[(P.code == t["code"]) & (P.date >= pd.Timestamp(t["date"]))].sort_values("date")
        if rows.empty:
            continue
        if t.get("entry") is None:
            if rows.iloc[0].date != pd.Timestamp(t["date"]):
                continue
            t["entry"] = float(rows.iloc[0].open)
        entry, stop = t["entry"], t["entry"] * (1 - STOCK_STOP_PCT)
        prev_nf = None
        for i, (_, r) in enumerate(rows.iterrows()):
            why, price = None, None
            if r.low <= stop:
                why, price = "손절", stop
            elif i > 0 and t["rule"] in ("trend_theme", "ai_only") and r.close < r.ma20:
                why, price = "20일선 이탈", r.close
            elif i > 0 and t["rule"] == "leader_flow" and r.nf < 0 and prev_nf is not None and prev_nf < 0:
                why, price = "수급 반전", r.close
            prev_nf = r.nf
            t["last"] = float(r.close)
            t["days"] = i + 1
            if why:
                t.update(exit_date=r.date.date().isoformat(), exit=float(price), why=why,
                         ret=round((price / entry - 1 - ROUND_TRIP_COST) * 100, 2))
                closed.append(t)
                break
    return closed


def summary_lines(state, today, days=7):
    start = (today - timedelta(days=days - 1)).isoformat()
    trades = state.get("trades", [])
    done = [t for t in trades if t.get("exit_date") and t["exit_date"] >= start]
    held = [t for t in trades if not t.get("exit_date") and t.get("entry")]
    paper = sum(t["ret"] for t in done) / MAX_OPEN          # each pick takes 1/9 of the money
    open_ = sum((t["last"] / t["entry"] - 1) * 100 for t in held) / MAX_OPEN
    cost = sum(v for d, v in state.get("ai_cost", {}).items() if d >= start)
    total = [t for t in trades if t.get("exit_date")]
    from market_labels import badge
    lines = [f"{badge('KR')} · 🧪 [모의] AI 장 전 후보 주간 요약 · {today.isoformat()}",
             f"끝난 기록 {len(done)}건, 승 {sum(t['ret'] > 0 for t in done)}건, "
             f"순수익 {paper:+.2f}% (투자금의 1/9씩 산 기준)",
             f"보유 중 {len(held)}건, 평가 {open_:+.2f}%",
             f"이번 주 AI 비용 ${cost:.2f}, 이번 달 ${month_spend(state, today):.2f}",
             f"시작 뒤 끝난 기록 {len(total)}건, 순수익 합 {sum(t['ret'] for t in total) / MAX_OPEN:+.2f}%"]
    for t in done[:10]:
        lines.append(f"• {t['name']} ({t['code']}) · {t['why']} · {t['ret']:+.2f}%")
    lines.append("실제 매수 신호가 아니에요. 신호대로 샀다면 어땠는지만 기록해요.")
    return lines


def morning_lines(today, picks, ai_status, cost):
    from market_labels import badge
    lines = [f"{badge('KR')} · 🧪 [모의] AI 장 전 후보 · {today.isoformat()}",
             "실제 매수 신호가 아니에요. 신호대로 샀다면 어땠는지만 기록해요.", ""]
    if not picks:
        lines.append("오늘은 조건에 맞는 종목이 없어요.")
    rule_name = {"trend_theme": "신고가·테마·수급", "leader_flow": "거래대금 상위·수급", "ai_only": "AI 판단"}
    for p in picks:
        lines.append(f"• {p['name']} ({p['code']}) · {rule_name[p['rule']]}")
        if p.get("ai"):
            a = p["ai"]
            lines.append(f"  판단: {a['reason']} (새 소식 {'예' if a['new_event'] else '아니오'}, "
                         f"반영 {dict(no='거의 안 됨', partly='일부', mostly='대부분')[a['priced_in']]}, "
                         f"확신 {a['confidence']})")
        lines.append(f"  기록: 오늘 시초가 매수 · 손절 시초가 -3% · 매도 {EXIT_TEXT[p['rule']]}")
        lines.append("")
    lines.append(f"AI 판단: {ai_status} · 오늘 비용 ${cost:.2f}")
    return lines


def send(lines):
    from target_upside import send_lines
    return send_lines(lines)


# ---------------------------------------------------------------- runs
def load_state(path):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else {"trades": [], "ai_cost": {}, "mornings": {}}


def load_panel(path):
    p = Path(path)
    if not p.exists():
        return pd.DataFrame(columns=COLUMNS)
    frame = pd.read_csv(p, dtype={"code": str})
    frame["date"] = pd.to_datetime(frame.date)
    return frame


def build_morning(today, P, state, budget, api_key, client=None, index_loader=None):
    """Picks for the session `today`, from data known before its open."""
    asof = P[P.date < pd.Timestamp(today)].date.max()
    F = features(P[P.date <= asof])
    peers = peer_strength(F, asof)
    cands = rule_candidates(F, asof, index_above_ma20(asof.date(), index_loader), peers)
    day = F[(F.date == asof) & (F.val20 >= MIN_AVG_TURNOVER)]
    names = dict(zip(day.code, day["name"]))
    trend_ok = day[(day.close > day.ma20) & day.ma20_up]
    universe = [dict(code=r.code, name=r["name"], ret20=round(float(r.ret20) * 100, 1),
                     flow5_eok=round(float(r.nf5) / 1e8, 1)) for _, r in trend_ok.iterrows()]
    items, judged, status = [], None, "키 없음"
    if os.getenv("GEMINI_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or client is not None:
        filings = dart_filings(api_key, asof.date(), today, names) if api_key else []
        for f in filings[:30]:
            body = filing_text(f["rcp"])
            items.append(dict(code=f["code"], text=f"[공시 {f['date']}] {f['name']}({f['code']}) {f['title']}: {body}"))
        for h in news("증시 OR 특징주 OR 해킹 OR 수주 OR 규제", asof.date(), today + timedelta(days=1), 25):
            items.append(dict(code=None, text=f"[뉴스] {h}"))
        for c in cands[:12]:
            for h in news(c["name"], asof.date() - timedelta(days=3), today + timedelta(days=1), 4):
                items.append(dict(code=c["code"], text=f"[뉴스 {c['name']}] {h}"))
        judged, status = ai_judge(state, today, cands, universe, items, budget, client)
    open_codes = {t["code"] for t in state.get("trades", []) if not t.get("exit_date")}
    room = MAX_OPEN - len(open_codes)
    picks = choose(cands, judged, {u["code"] for u in universe}, open_codes)[:max(room, 0)]
    return picks, status, judged


def check(panel, today):
    """Report whether the price history, KRX and the AI keys work. Sends nothing."""
    ok = True
    print(f"price history: {panel.date.nunique() if len(panel) else 0} sessions, last "
          f"{panel.date.max().date() if len(panel) else None}")
    last = previous_sessions(today - timedelta(days=1), 1)[-1]      # the last closed session
    frame = krx_session(last)
    print(f"KRX {last}: {'ok, %d stocks' % len(frame) if frame is not None and len(frame) else 'failed'}")
    ok &= frame is not None and len(frame) > 0
    probe = {"type": "object", "additionalProperties": False, "required": ["keep"],
             "properties": {"keep": {"type": "array", "items": {"type": "integer"}}}}
    for name, model in (("screen", GEMINI_SCREEN), ("judge", GEMINI_JUDGE)):
        if not os.getenv("GEMINI_API_KEY"):
            print("Gemini: no key"); ok = False; break
        got = gemini(model, "Return the indexes of the items about weather.",
                     "[0] 비가 온다\n[1] 주가가 올랐다", probe)
        print(f"Gemini {name} ({model}): {'ok ' + json.dumps(got) if got is not None else 'failed'}")
        ok &= got is not None
    print("Claude key:", "set" if os.getenv("ANTHROPIC_API_KEY") else "not set (optional)")
    print("DART key:", "set" if os.getenv("DART_API_KEY") else "not set")
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["morning", "evening", "replay", "check"], required=True)
    ap.add_argument("--state", default="ai-premarket-state.json")
    ap.add_argument("--panel", default="ai-premarket-panel.csv.gz")
    ap.add_argument("--dates", default="", help="replay: comma-separated past session dates")
    ap.add_argument("--force", action="store_true", help="morning: send even after 09:00")
    args = ap.parse_args()
    now = datetime.now(KST)
    today = now.date()
    state = load_state(args.state)
    budget = float(os.getenv("AI_MONTHLY_BUDGET_USD") or DEFAULT_BUDGET)
    api_key = os.getenv("DART_API_KEY", "").strip()
    panel = load_panel(args.panel)
    if args.mode == "check":
        return check(panel, today)
    if args.mode == "morning":
        if today.isoformat() not in [d.isoformat() for d in sessions_between(today, today)]:
            print("Not a KRX session"); return 0
        if today.isoformat() in state["mornings"]:
            print("Already sent today"); return 0
        if now.time() >= datetime.strptime("09:00", "%H:%M").time() and not args.force:
            print("Too late for a pre-open list; skipped"); return 0
        panel, missing = update_panel(panel, today - timedelta(days=1))
        panel.to_csv(args.panel, index=False)
        last = previous_sessions(today - timedelta(days=1), 1)[-1]
        if panel.empty or panel.date.max().date() != last:
            print(f"KRX data for {last} is missing; no list today"); return 1
        picks, status, _ = build_morning(today, panel, state, budget, api_key)
        cost = state.get("ai_cost", {}).get(today.isoformat(), 0)
        for p in picks:
            state["trades"].append(dict(p, date=today.isoformat(), entry=None))
        state["mornings"][today.isoformat()] = dict(picks=[p["code"] for p in picks], ai=status, missing=missing)
        Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
        send(morning_lines(today, picks, status, cost))
    elif args.mode == "evening":
        day = last_closed_session(now)          # a late run after midnight settles the session before
        panel, missing = update_panel(panel, day)
        panel.to_csv(args.panel, index=False)
        closed = settle(state, features(panel))
        lines = []
        if closed:
            lines = [f"🧪 [모의] 기록 마감 · {day.isoformat()}"] + [
                f"• {t['name']} ({t['code']}) · {t['why']} · {t['ret']:+.2f}% ({t['days']}일)" for t in closed]
        summaries = state.setdefault("summaries", {})
        if ends_week(day) and day.isoformat() not in summaries:
            lines += ([""] if lines else []) + summary_lines(state, day)
            summaries[day.isoformat()] = True
        Path(args.state).write_text(json.dumps(state, ensure_ascii=False, indent=1))
        if lines:
            send(lines)
    else:
        panel, _ = update_panel(panel, today)
        F = features(panel)
        replay = {"trades": [], "ai_cost": {}, "mornings": {}}
        for d in [date.fromisoformat(x.strip()) for x in args.dates.split(",") if x.strip()]:
            picks, status, judged = build_morning(d, panel, replay, budget, api_key)
            for p in picks:
                replay["trades"].append(dict(p, date=d.isoformat(), entry=None))
            print(d, status, [(p["code"], p["name"], p["rule"]) for p in picks])
        settle(replay, F)
        for t in replay["trades"]:
            print(t["date"], t["code"], t["name"], t["rule"], t.get("why", "보유 중"), t.get("ret"),
                  None if t.get("entry") is None else round((t["last"] / t["entry"] - 1) * 100, 2))
        print("AI 비용 합 $%.2f" % sum(replay["ai_cost"].values()))
        Path("ai-premarket-replay.json").write_text(json.dumps(replay, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
