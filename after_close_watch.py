"""Independent, bounded research after a completed session; never an entry signal."""
import math
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import re

from candidate_selection import MIN_AVERAGE_TURNOVER, average_turnover, instrument_rejection_reason, meets_price_floor
from catalyst_track import confirmed_catalyst, quantified_catalyst
from research_asset import is_fund

LIMIT = 4


def exact_time(value):
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return at if at.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def window(market, session, at):
    from exchange_calendars import get_calendar
    cal = get_calendar("XKRX" if market == "KR" else "XNYS")
    try:
        close = cal.session_close(session).to_pydatetime()
        next_session = cal.next_session(session)
        if not close < at < cal.session_open(next_session).to_pydatetime():
            return None
        return close, next_session.date().isoformat()
    except (KeyError, ValueError, TypeError):
        return None


def eligible(row, market, previous):
    v = row.get("indicators") or {}
    try:
        average = average_turnover(v)
    except (KeyError, TypeError, ValueError):
        return False
    return bool(v.get("data_date") == previous and not is_fund(row)
                and not row.get("nonchart_risk")
                and not instrument_rejection_reason(row["symbol"], row.get("name"), row.get("asset_type", ""))
                and isinstance(v.get("price"),(int,float)) and math.isfinite(v["price"])
                and meets_price_floor(row["symbol"], market, v["price"])
                and isinstance(average, (int, float)) and math.isfinite(average) and average >= MIN_AVERAGE_TURNOVER[market])


def verified_link(event):
    from event_impact_analysis import allowed_url
    from issuer_catalyst_discovery import FEEDS
    feed = FEEDS.get(event.get("source"))
    if feed is None or feed[0] != event.get("market"):
        return None
    host = urlparse(feed[1]).hostname
    domains = (host, host.removeprefix("www."))
    return domains if allowed_url(event.get("url"), domains=domains) else None


def read_seed_bodies(seed_rows, read=None):
    """Read at most one exact publisher article per symbol, in parallel.

    No newsletter title substitutes for the article. Keep these reads out of the
    shared company news cache and all production strategy scoring.
    """
    from event_impact_analysis import _read_article_text
    read = read or _read_article_text
    requests = {}
    for _, events in seed_rows:
        for event in sorted(events, key=lambda r: exact_time(r["available_at"]), reverse=True):
            domains = verified_link(event)
            if domains and quantified_catalyst(event.get("headline") or ""):
                requests.setdefault(event["url"], domains)
                break
    if not requests:
        return {}

    def body(url):
        text, status = read(url, domains=requests[url])
        return status if len(text or "") >= 400 or status != "public_body" else "body_too_short"

    with ThreadPoolExecutor(max_workers=LIMIT) as pool:
        return dict(zip(requests, pool.map(body, requests)))


def seeds(pool, events, market, previous, close, at):
    # The RSS readers store the publisher timestamp; DART list stores the fetch
    # timestamp, so date-only DART items never certify an after-close event.
    rows = {r["symbol"]:r for r in pool if eligible(r,market,previous)}
    selected = {}
    for event in events:
        if (event.get("market") != market or event.get("symbol") not in rows
                or not verified_link(event)):
            continue
        at_event = exact_time(event.get("available_at"))
        if at_event is not None and close < at_event <= at:
            selected.setdefault(event["symbol"], []).append(event)
    order = sorted(selected, key=lambda key:(-max(exact_time(x["available_at"]).timestamp() for x in selected[key]),key))
    return [(rows[key], selected[key]) for key in order[:LIMIT]]


def attest(row, events, market, previous, close, target, at, *, body_checks=None):
    company = row.get("company_analysis") or {}
    if not eligible(row, market, previous) or company.get("nonchart_risk"):
        return None
    # The matched publisher RSS timestamp supplies time; the company's read-body
    # catalyst evidence supplies substance. An unverified headline alone never suffices.
    times = {e["url"]:exact_time(e["available_at"]) for e in events}
    filings = []
    for filing in company.get("filings") or ():
        if str(filing.get("source") or "").upper() not in {"SEC", "SEC EDGAR"}:
            continue
        accepted = exact_time(filing.get("accepted_at"))
        if accepted is not None and close < accepted <= at and str(filing.get("url") or "").startswith("https://www.sec.gov/"):
            filings.append(dict(filing, available_at=accepted.isoformat()))
    read_events = []
    for item in (company.get("event_analysis") or {}).get("assessed_events") or ():
        when = times.get(item.get("url"))
        if when is not None and close < when <= at:
            read_events.append(dict(item, available_at=when.isoformat()))
    news = list(company.get("news") or [])
    read_urls = {item.get("url") for item in read_events if item.get("body_status") == "public_body"}
    for item in events:
        url = item.get("url")
        when = times.get(url)
        if (url not in read_urls and (body_checks or {}).get(url) == "public_body"
                and verified_link(item) and when is not None and close < when <= at):
            news.append({"url": url})
            read_events.append(dict(item, available_at=when.isoformat(), body_status="public_body"))
            read_urls.add(url)
    event = confirmed_catalyst(dict(company, news=news, filings=filings,
               event_analysis={"assessed_events":read_events}),at,market)
    if not event.get("eligible") or not event.get("source"):
        return None
    return dict(symbol=row["symbol"],name=row.get("name") or row["symbol"],market=market,
                source=event["source"],summary=event["summary"],published_at=event["observed_at"],
                verified_at=at.isoformat(),
                previous_session=previous,target_session=target,status="conditional_watch",
                buy_eligible=False,
                next_check="당일 실제 거래대금·동시간 거래량과 지지, 최신 호가·비용 반영 손익비 확인")


def _source_eligible(source, market):
    from issuer_catalyst_discovery import FEEDS

    if not isinstance(source, str) or len(source) > 2048:
        return False
    try:
        link = urlparse(source)
        if link.scheme != "https" or link.username or link.password or link.port not in (None, 443) or not link.path.strip("/"):
            return False
        host = link.hostname
    except ValueError:
        return False
    if market == "US" and host == "www.sec.gov":
        return bool(re.fullmatch(r"/Archives/edgar/data/[0-9]+/[0-9]{18}/[^/]+", link.path))
    return any(feed[0] == market and host in (urlparse(feed[1]).hostname, urlparse(feed[1]).hostname.removeprefix("www."))
               for feed in FEEDS.values())


def prior_observations(pool, observations, market, previous, close, target, at, *, generated_at):
    """Only rows from the trusted existing full-scan report and the same overnight window."""
    generated = exact_time(generated_at)
    if generated is None or not close < generated <= at:
        return {}
    rows = {r["symbol"]: r for r in pool if eligible(r, market, previous)}
    carried = {}
    for obs in observations:
        if not isinstance(obs, dict) or obs.get("market") != market:
            continue
        code = obs.get("symbol")
        published = exact_time(obs.get("published_at"))
        known = exact_time(obs["verified_at"]) if "verified_at" in obs else generated
        if (not isinstance(code, str) or code not in rows or obs.get("target_session") != target
                or obs.get("previous_session") != previous or obs.get("status") != "conditional_watch"
                or obs.get("buy_eligible") is not False or not published or not known
                or not close < published <= known <= at or not _source_eligible(obs.get("source"), market)
                or not isinstance(obs.get("summary"), str) or not obs["summary"].strip()):
            continue
        if code not in carried or published > exact_time(carried[code][1]["published_at"]):
            carried[code] = (rows[code], dict(symbol=code, name=rows[code].get("name") or code,
                    market=market, source=obs["source"], summary=" ".join(obs["summary"].split())[:200],
                    published_at=published.isoformat(), verified_at=known.isoformat(),
                    previous_session=previous, target_session=target, status="conditional_watch",
                    buy_eligible=False, retained=True,
                    next_check="당일 실제 거래대금·동시간 거래량과 지지, 최신 호가·비용 반영 손익비 확인"))
    order = sorted(carried, key=lambda code: (-exact_time(carried[code][1]["published_at"]).timestamp(), code))
    return {code: carried[code] for code in order[:LIMIT]}


def lines(report, market=None):
    rows = [r for r in report.get("after_close_watch") or () if not market or r["market"] == market]
    if not rows:
        return []
    return ["장 마감 후 확인된 호재 · 다음 세션 관찰 (매수 아님)",
            *(f"• {r['name']} ({r['symbol']}) · {r['summary']}" + (" · 이전 확인 근거" if r.get("retained") else "")
              + f"\n  재판정: {r['next_check']}" for r in rows)]
