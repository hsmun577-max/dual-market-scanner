"""당일 특징주·정책·증권사 리포트 기사로 장중 후보를 더한다(2026-12-29 요청).

왜 필요한가: 12/29 한화솔루션(+19.8%)은 정부 태양광 정책 소식, 서진시스템(+29.4%)은 장 전
SK증권 리포트로 올랐다. 장중 후보는 이미 오른 주도 테마·거래대금 순위에서만 들어와서 두
종목 모두 +17%, +26%가 된 13:40에야 관찰로 잡혔다. 소식이 나온 시점에 후보로 넣어야 한다.

무엇을 하는가:

* 회차가 후보를 고르는 시점에, 그날 나온 기사 제목을 Google 뉴스 검색에서 읽는다.
  특징주, 목표주가·리포트, 정부 정책 세 갈래다.
* 제목에 상장 종목명이 그대로 있으면 그 종목을, 정책 기사가 테마(태양광, 원전 등)를 말하면
  스캐너의 테마 구성 종목을 후보로 본다.
* 품질 기준(사용자 2026-12-28 "많기만 한 건 의미 없다"): 하락·악재 기사는 버리고, 직전 거래일
  자료가 있고 20일 평균 거래대금 37억 이상(2026-12-31)이며 위험 공시가 없는 종목만, 최대 3종목.
* 후보에 넣기만 한다. 매수 판정 기준, 추격 금지, 손절 규칙은 다른 후보와 똑같다.

AI 뉴스 연결(2026-12-30 요청 "ai가 분석하고 연결하도록해"): 미국의 쿠바 공습처럼 종목명이
없는 국제·거시 기사는 위 규칙으로 잡히지 않는다. 그런 기사 제목을 무료 Gemini(GEMINI_API_KEY)가
읽고, 오늘 한국 증시에서 직접 수혜를 볼 테마를 스캐너의 테마 목록 안에서만 고른다. 고른 테마의
구성 종목도 같은 품질 기준과 최대 3종목 안에서만 후보가 되고, 기사에 종목이 직접 나온 경우보다
순위가 낮다. AI가 고른 테마·기사·이유·확신은 로그에 남긴다. 키가 없거나 호출이 실패하면 이
단계만 건너뛴다(유료 AI는 쓰지 않는다).
"""
from datetime import datetime, time, timedelta
from email.utils import parsedate_to_datetime
import re
from zoneinfo import ZoneInfo

from candidate_selection import MIN_AVERAGE_TURNOVER, instrument_rejection_reason, meets_price_floor
from research_asset import is_fund
from supply_flow import number

KST = ZoneInfo("Asia/Seoul")
SOURCE = "news_lead"
LIMIT = 3
RSS = "https://news.google.com/rss/search"
QUERIES = (
    ("feature", "특징주 when:1d"),
    ("report", "목표주가 상향 OR 목표가 유지 OR 비중 확대 리포트 when:1d"),
    ("policy", "정부 정책 수혜 OR 국무회의 의결 OR 정부 지원 확대 when:1d"),
)
MACRO_QUERIES = (
    ("macro", "공습 OR 전쟁 OR 군사 충돌 OR 제재 OR 관세 when:1d"),
    ("macro", "유가 OR 환율 OR 금리 OR 연준 증시 영향 when:1d"),
    ("macro", "수혜 업종 OR 관련주 강세 전망 when:1d"),
)
AI_MODEL = "gemini-3.5-flash"       # free tier; the same model the AI pre-open picks use
AI_TIMEOUT = 40                     # seconds; this runs just before the open
AI_HEADLINES = 30
AI_WEIGHT = {"high": 2, "medium": 1}
CODE = re.compile(r"[0-9A-Z]{6}\.(?:KS|KQ)")
REPORT = re.compile(r"목표(?:주)?가|투자의견|비중\s*확대|매수\s*(?:유지|제시)|커버리지")
POLICY = re.compile(r"정부|국무회의|정책|대통령|부처|예산|법안|특별법|규제\s*완화|보급\s*확대|지원\s*확대")
FEATURE = re.compile(r"\[\s*특징주\s*\]|특징주")
NEGATIVE = re.compile(
    r"하락|급락|약세|떨어|내림|하향|손실|적자|소송|횡령|배임|유상증자|감자|거래정지|관리종목|"
    r"상장폐지|불성실|매도\s*의견|경고|우려|부진|철회|무산|실패")


def _published(item):
    try:
        published = parsedate_to_datetime(item.get("pubDate") or "")
    except (TypeError, ValueError):
        return None
    return published if published.utcoffset() is not None else None


def fetch_headlines(now, getter=None, queries=QUERIES):
    """``[{kind, title, url, source, published}]`` from the searches, newest first."""
    from xml.etree import ElementTree
    if getter is None:
        import requests

        def getter(query):
            response = requests.get(RSS, params=dict(q=query, hl="ko", gl="KR", ceid="KR:ko"), timeout=8)
            response.raise_for_status()
            return response.content
    rows = []
    for kind, query in queries:
        try:
            root = ElementTree.fromstring(getter(query))
        except Exception:
            continue
        for node in root.findall("./channel/item"):
            item = {child.tag: (child.text or "").strip() for child in node}
            rows.append(dict(kind=kind, title=item.get("title", ""), url=item.get("link", ""),
                             source=item.get("source", "Google News"), published=_published(item)))
    return rows


def session_start(session):
    """News counts from the previous session's close (15:30), so overnight and pre-open news counts."""
    return datetime.combine(datetime.fromisoformat(session).date(), time(15, 30), KST)


def eligible_rows(report, session):
    """Listings that pass the same liquidity, instrument and risk screen as the other lanes."""
    found = {}
    for row in (report or {}).get("results") or ():
        symbol, name = row.get("symbol") or "", row.get("name") or ""
        values = row.get("indicators") or {}
        if (row.get("market") != "KR" or not CODE.fullmatch(symbol) or len(name) < 2
                or is_fund(row) or instrument_rejection_reason(symbol, name, row.get("asset_type", ""))
                or row.get("nonchart_risk") or values.get("data_date") != session):
            continue
        price, average = number(values.get("price")), number(values.get("average_turnover_20d"))
        if (price is None or not meets_price_floor(symbol, "KR", price)
                or average is None or average < MIN_AVERAGE_TURNOVER["KR"]):
            continue
        found[symbol] = dict(row, average_turnover=average)
    return found


def _theme_members():
    from theme_sectors import ISSUE_KEYWORDS, themes_for
    themes = dict(themes_for("KR"))
    members = {}
    for label, words in ISSUE_KEYWORDS:
        head = label.split("·")[0]
        symbols = [symbol for name, rows in themes.items() if name == label or name.startswith(head)
                   for symbol, *_ in rows]
        if symbols:
            members[label] = (tuple(words), tuple(dict.fromkeys(symbols)))
    return members


AI_SYSTEM = (
    "너는 한국 주식시장 뉴스 분석가다. 기사 제목들 가운데 오늘 한국 증시에서 특정 테마의 주가를 "
    "직접 끌어올릴 만한 국제·거시·정책 사건이 있으면, 주어진 테마 목록 안에서만 그 테마를 고른다. "
    "제목만 근거로 삼고, 연결이 간접적이거나 추측이면 고르지 않는다. 악재로 내릴 테마는 고르지 않는다. "
    "이미 여러 날 지난 재탕 기사, 광고, 단순 시황 요약은 무시한다. 해당이 없으면 빈 목록을 낸다. "
    "reason은 한국어 60자 이내로 사건과 테마의 연결을 쓴다."
)


def ai_links(headlines, themes, since, now, call=None):
    """Themes that today's major news should lift, as judged by the free Gemini tier.

    ``[{theme, confidence, reason, headline, url, published}]``; [] when there is no key, the call
    fails, or the AI finds no direct link. ``call(system, content, schema)`` replaces the API in tests.
    """
    items = [a for a in headlines if a.get("title") and a.get("published") is not None
             and since <= a["published"] <= now]
    items = sorted(items, key=lambda a: a["published"], reverse=True)[:AI_HEADLINES]
    labels = sorted(themes)
    if not items or not labels:
        return []
    schema = {"type": "object", "additionalProperties": False, "required": ["links"],
              "properties": {"links": {"type": "array", "maxItems": 3, "items": {
                  "type": "object", "additionalProperties": False,
                  "required": ["theme", "headline", "confidence", "reason"],
                  "properties": {"theme": {"type": "string", "enum": labels},
                                 "headline": {"type": "integer", "minimum": 0, "maximum": len(items) - 1},
                                 "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                                 "reason": {"type": "string", "maxLength": 80}}}}}}
    content = ("테마 목록: " + ", ".join(labels) + "\n\n기사 제목:\n"
               + "\n".join(f"[{i}] {a['title'][:150]}" for i, a in enumerate(items)))
    if call is None:
        import os
        if not os.getenv("GEMINI_API_KEY", "").strip():
            return []
        import requests
        from ai_premarket import gemini

        def post(url, **kwargs):
            return requests.post(url, **{**kwargs, "timeout": AI_TIMEOUT})

        def call(system, text, shape):
            return gemini(AI_MODEL, system, text, shape, post=post)
    try:
        found = call(AI_SYSTEM, content, schema) or {}
    except Exception as exc:
        print(f"AI 뉴스 연결 실패 ({type(exc).__name__})", flush=True)
        return []
    links = []
    for link in found.get("links") or ():
        if not isinstance(link, dict):
            continue
        index, label = link.get("headline"), link.get("theme")
        if (label not in themes or not isinstance(index, int) or not 0 <= index < len(items)
                or link.get("confidence") not in AI_WEIGHT):
            continue
        article = items[index]
        links.append(dict(theme=label, confidence=link["confidence"], reason=str(link.get("reason", ""))[:80],
                          headline=article["title"][:120], url=article.get("url") or "",
                          source=article.get("source") or "Google News", published=article["published"]))
    return links


def ai_log_line(market, links, status):
    if not links:
        return f"{market} AI 뉴스 연결: {status}"
    return f"{market} AI 뉴스 연결: " + "; ".join(
        f"{link['theme']} ← {link['headline'][:40]} ({link['reason']}, 확신 {link['confidence']})" for link in links)


def mentioned(title, rows):
    """Listings named in the title, longest name first so '한화솔루션' beats '한화'."""
    hits, taken = [], []
    for symbol, row in sorted(rows.items(), key=lambda item: -len(item[1]["name"])):
        name = row["name"]
        if len(name) < 3 and not re.search(r"(?<![가-힣A-Za-z])" + re.escape(name) + r"(?![가-힣A-Za-z])", title):
            continue
        at = title.find(name)
        if at < 0 or any(start <= at < end for start, end in taken):
            continue
        taken.append((at, at + len(name)))
        hits.append(symbol)
    return hits


def discover(report, session, now, *, headlines=None, exclude=(), limit=LIMIT, themes=None,
             links=None, macro_headlines=None, ai_call=None):
    """``code → item`` for at most ``limit`` names that today's positive news points to."""
    rows = eligible_rows(report, session)
    if not rows:
        return {}
    themes = _theme_members() if themes is None else themes
    since = session_start(session)
    if links is None:
        if macro_headlines is None:
            macro_headlines = [] if headlines is not None and ai_call is None else fetch_headlines(now, queries=MACRO_QUERIES)
        links = ai_links(macro_headlines, themes, since, now, call=ai_call)
        print(ai_log_line("KRX", links, "연결된 테마 없음" if macro_headlines else "기사 없음"), flush=True)
    scores = {}
    for article in headlines if headlines is not None else fetch_headlines(now):
        title, published = article.get("title") or "", article.get("published")
        if not title or published is None or not since <= published <= now or NEGATIVE.search(title):
            continue
        kinds = {article.get("kind")}
        kinds |= {"report"} if REPORT.search(title) else set()
        kinds |= {"policy"} if POLICY.search(title) else set()
        kinds |= {"feature"} if FEATURE.search(title) else set()
        named = mentioned(title, rows)
        picks = [(symbol, 3, "기사 종목") for symbol in named]
        if not named and "policy" in kinds:
            for label, (words, members) in themes.items():
                if any(word in title for word in words):
                    picks += [(symbol, 1, f"정책 테마 {label}") for symbol in members if symbol in rows]
        for symbol, weight, basis in picks:
            if symbol.split(".")[0] in exclude:
                continue
            entry = scores.setdefault(symbol, dict(score=0, articles=[], kinds=set(), basis=basis))
            if any(seen["url"] == article.get("url") for seen in entry["articles"]):
                continue
            entry["score"] += weight + ("report" in kinds) + ("policy" in kinds)
            entry["kinds"] |= {kind for kind in kinds if kind}
            entry["articles"].append(dict(headline=title[:120], url=article.get("url") or "",
                                          source=article.get("source") or "Google News",
                                          available_at=published.isoformat()))
            if weight > 1:
                entry["basis"] = basis
    for link in links:
        if link["theme"] not in themes:
            continue
        weight = AI_WEIGHT[link["confidence"]]
        for symbol in themes[link["theme"]][1]:
            if symbol not in rows or symbol.split(".")[0] in exclude:
                continue
            entry = scores.setdefault(symbol, dict(score=0, articles=[], kinds=set(), basis=f"AI 연결 {link['theme']}"))
            if any(seen["url"] == link["url"] for seen in entry["articles"]):
                continue
            entry["score"] += weight
            entry["kinds"] |= {"ai_macro"}
            entry.setdefault("ai", dict(theme=link["theme"], reason=link["reason"], confidence=link["confidence"]))
            entry["articles"].append(dict(headline=link["headline"], url=link["url"], source=link["source"],
                                          available_at=link["published"].isoformat()))
    ranked = sorted(scores.items(), key=lambda item: (-item[1]["score"], -rows[item[0]]["average_turnover"]))
    selected = {}
    for symbol, entry in ranked[:limit]:
        row = rows[symbol]
        articles = sorted(entry["articles"], key=lambda a: a["available_at"])
        selected[symbol.split(".")[0]] = dict(
            symbol=symbol, name=row["name"], source=SOURCE, session=session,
            kinds=sorted(entry["kinds"]), basis=entry["basis"], score=entry["score"],
            first_seen=articles[0]["available_at"], news=articles[0], articles=articles[:3],
            average_turnover_20d=row["average_turnover"])
        if entry.get("ai"):
            selected[symbol.split(".")[0]]["ai"] = entry["ai"]
    return selected


def log_line(market, items):
    if not items:
        return f"{market} 당일 뉴스·리포트 후보: 없음"
    parts = [f"{item['symbol'].split('.')[0]} {item['name']}({item['basis']}: {item['news']['headline'][:40]}"
             + (f" · {item['ai']['reason']}" if item.get("ai") else "") + ")"
             for item in items.values()]
    return f"{market} 당일 뉴스·리포트 후보: " + "; ".join(parts)
