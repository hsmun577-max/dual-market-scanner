"""Independent, bounded research after a completed session; never an entry signal."""
import math
from datetime import datetime

from candidate_selection import MIN_AVERAGE_TURNOVER, average_turnover, instrument_rejection_reason, meets_price_floor
from catalyst_track import confirmed_catalyst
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
    average = average_turnover(v)
    return bool(v.get("data_date") == previous and not is_fund(row)
                and not row.get("nonchart_risk")
                and not instrument_rejection_reason(row["symbol"],row.get("name"))
                and isinstance(v.get("price"),(int,float)) and math.isfinite(v["price"])
                and meets_price_floor(row["symbol"], market, v["price"])
                and math.isfinite(average) and average >= MIN_AVERAGE_TURNOVER[market])


def seeds(pool, events, market, previous, close, at):
    # The RSS readers store the publisher timestamp; DART list stores the fetch
    # timestamp, so date-only DART items never certify an after-close event.
    from issuer_catalyst_discovery import FEEDS
    rows = {r["symbol"]:r for r in pool if eligible(r,market,previous)}
    selected = {}
    for event in events:
        if (event.get("source") not in FEEDS or event.get("market") != market
                or event.get("symbol") not in rows or not str(event.get("url") or "").startswith("https://")):
            continue
        at_event = exact_time(event.get("available_at"))
        if at_event is not None and close < at_event <= at:
            selected.setdefault(event["symbol"], []).append(event)
    order = sorted(selected, key=lambda key:(-max(exact_time(x["available_at"]).timestamp() for x in selected[key]),key))
    return [(rows[key], selected[key]) for key in order[:LIMIT]]


def attest(row, events, market, previous, close, target, at):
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
    event = confirmed_catalyst(dict(company,filings=filings,
               event_analysis={"assessed_events":read_events}),at,market)
    if not event.get("eligible") or not event.get("source"):
        return None
    return dict(symbol=row["symbol"],name=row.get("name") or row["symbol"],market=market,
                source=event["source"],summary=event["summary"],published_at=event["observed_at"],
                previous_session=previous,target_session=target,status="conditional_watch",
                buy_eligible=False,
                next_check="당일 실제 거래대금·동시간 거래량과 지지, 최신 호가·비용 반영 손익비 확인")


def lines(report, market=None):
    rows = [r for r in report.get("after_close_watch") or () if not market or r["market"] == market]
    if not rows:
        return []
    return ["장 마감 후 확인된 호재 · 다음 세션 관찰 (매수 아님)",
            *(f"• {r['name']} ({r['symbol']}) · {r['summary']}\n  재판정: {r['next_check']}" for r in rows)]
