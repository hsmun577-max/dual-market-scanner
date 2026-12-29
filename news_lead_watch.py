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
  자료가 있고 20일 평균 거래대금 40억 이상이며 위험 공시가 없는 종목만, 최대 3종목.
* 후보에 넣기만 한다. 매수 판정 기준, 추격 금지, 손절 규칙은 다른 후보와 똑같다.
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


def fetch_headlines(now, getter=None):
    """``[{kind, title, url, source, published}]`` from the three searches, newest first."""
    from xml.etree import ElementTree
    if getter is None:
        import requests

        def getter(query):
            response = requests.get(RSS, params=dict(q=query, hl="ko", gl="KR", ceid="KR:ko"), timeout=8)
            response.raise_for_status()
            return response.content
    rows = []
    for kind, query in QUERIES:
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


def discover(report, session, now, *, headlines=None, exclude=(), limit=LIMIT, themes=None):
    """``code → item`` for at most ``limit`` names that today's positive news points to."""
    rows = eligible_rows(report, session)
    if not rows:
        return {}
    themes = _theme_members() if themes is None else themes
    since = session_start(session)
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
    return selected


def log_line(market, items):
    if not items:
        return f"{market} 당일 뉴스·리포트 후보: 없음"
    parts = [f"{item['symbol'].split('.')[0]} {item['name']}({item['basis']}: {item['news']['headline'][:40]})"
             for item in items.values()]
    return f"{market} 당일 뉴스·리포트 후보: " + "; ".join(parts)
