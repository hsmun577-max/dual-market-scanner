"""Analyst consensus: the average target price a broker screen compares with the price.

A domestic issuer's consensus is read from Naver Finance's issuer integration payload
(``priceTargetMean``, ``recommMean`` and the date they were compiled). An overseas
issuer's comes from the Yahoo issuer information the company context already holds, so
no extra request is made for it. Coverage is thin for small caps: when no target exists
the evidence says it was not observed instead of leaving the gap to look neutral.
"""
from datetime import datetime, timedelta, timezone
import math
import os
import requests

NAVER_URL = "https://m.stock.naver.com/api/stock/{code}/integration"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_CACHE = {}


def number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    text = str(value).replace(",", "").replace("%", "").replace("+", "").strip()
    if not text or text in {"-", "N/A"}:
        return None
    try:
        result = float(text)
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def naver_consensus(code, timeout=8):
    """Average target price and recommendation of the covering brokers, if any."""
    if code in _CACHE:
        return _CACHE[code]
    try:
        response = requests.get(NAVER_URL.format(code=code), headers=HEADERS, timeout=timeout)
        payload = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError):
        payload = None
    consensus = (payload or {}).get("consensusInfo") or {}
    result = {"target_price": number(consensus.get("priceTargetMean")),
              "recommendation_mean": number(consensus.get("recommMean")),
              "compiled_at": consensus.get("createDate")}
    result["research_source_available"] = isinstance(payload, dict) and isinstance(payload.get("researches"), list)
    result["recent_research"] = [{k: row.get(k) for k in ("id", "cd", "bnm", "tit", "wdt")}
                                 for row in ((payload or {}).get("researches") or [])[:12]
                                 if isinstance(row, dict)]
    if os.getenv("SUPPLY_FLOW_CACHE_DISABLED"):
        return result
    _CACHE[code] = result
    return result


def unavailable(market, symbol, at, reason):
    return {"status": "unavailable", "market": market, "symbol": symbol,
            "observed_at": at.isoformat(), "reason": reason}


# Only a short, same-completed-session retry gap is covered. Never extend the
# lifetime on a re-read, or carry a pre-event estimate into a new session.
US_SOURCE = "Yahoo Finance analyst consensus"
MAX_RETAIN_AGE = timedelta(hours=24)


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def archived_us_consensus(archives, at):
    """Index original observations, not old plans or derived/re-dated scores.

    Input is the already restored approved full scan archives. A newer successful
    profile with no target deliberately supersedes an older target.
    """
    records = {}
    for archive in archives:
        generated = _stamp(archive.get("generated_at"))
        if not archive.get("full_market_scan") or generated is None or generated > at:
            continue
        expected = (archive.get("price_freshness") or {}).get("US", {}).get("expected_session")
        for row in archive.get("results") or ():
            symbol = row.get("symbol")
            date = (row.get("indicators") or {}).get("data_date")
            company = row.get("company_analysis") or {}
            prior = (row.get("company_forecast") or {}).get("analyst_consensus") or {}
            if (row.get("market") != "US" or not symbol or not date or date != expected
                    or not isinstance(company, dict)):
                continue
            key = (symbol, date)
            # A fallback itself can be carried through another failed run, but
            # only with its original observation timestamp and expiry. A new
            # filing/earnings invalidation is a tombstone, not a new target.
            if (prior.get("freshness") == "retained_same_session"
                    and prior.get("reference_date") == date
                    and prior.get("source") == US_SOURCE
                    and prior.get("market") == "US" and prior.get("symbol") == symbol):
                observed = _stamp(prior.get("observed_at"))
                if observed is None or not timedelta(0) <= at - observed <= MAX_RETAIN_AGE:
                    continue
                invalidated = prior.get("reason") in {"retained_target_new_filing", "retained_target_earnings_event"}
                valid = (number(prior.get("target_price")) or 0) > 0 and not invalidated
                rank_at = _stamp(prior.get("rechecked_at")) if invalidated else observed
                if rank_at is None or rank_at > at:
                    continue
            else:
                # Direct quote summary only; borrowed business descriptions
                # don't prove the current consensus endpoint was accessible.
                if company.get("business_profile_reused") or company.get("profile_error") or company.get("profile_fetch_status") in {"empty", "error"}:
                    continue
                observed = _stamp(company.get("profile_available_at"))
                if observed is None or not timedelta(0) <= at - observed <= MAX_RETAIN_AGE:
                    continue
                target = number(company.get("target_mean_price"))
                valid = (prior.get("status") == "measured" and prior.get("source") == US_SOURCE
                         and prior.get("market") == "US" and prior.get("symbol") == symbol
                         and company.get("quote_type") == "EQUITY"
                         and target is not None and target > 0 and target == number(prior.get("target_price")))
                # A genuinely successful no-target response supersedes the old
                # value, unlike an empty/failed provider call.
                if not valid and not (company.get("profile_fetch_status") == "observed"
                                      or company.get("quote_type")):
                    continue
                rank_at = observed
            if key not in records or rank_at > records[key]["rank_at"]:
                records[key] = {"observed": observed, "rank_at": rank_at,
                                "reading": dict(prior) if valid else None}
    return records


def _retained_us_consensus(row, company, at, price, records):
    if (not records or row.get("market") != "US" or price is None or price <= 0
            or row.get("asset_type") in {"etf", "inverse_etf", "leveraged_etf"}
            or str(company.get("quote_type") or "").upper() in {"ETF", "MUTUALFUND"}):
        return None
    # A successfully read profile with no analyst coverage is not an outage.
    status = company.get("profile_fetch_status")
    failed = status in {"empty", "error"} or (status is None and
                  (company.get("profile_error") or company.get("business_profile_reused")))
    if not failed:
        return None
    key = (row.get("symbol"), (row.get("indicators") or {}).get("data_date"))
    record = records.get(key)
    if not record or not record.get("reading"):
        return None
    observed = record["observed"]
    if not timedelta(0) <= at - observed <= MAX_RETAIN_AGE:
        return None
    old = record["reading"]
    target = number(old.get("target_price"))
    if target is None or target <= 0:
        return None
    reading = {**old, "status": "retained", "freshness": "retained_same_session",
               "observed_at": observed.isoformat(), "rechecked_at": at.isoformat(),
               "reference_date": key[1], "price": price,
               "upside_pct": round(100 * (target / price - 1), 2),
               "reason": "current_profile_unavailable",
               "meaning": "previously observed broker mean target; not a fresh revision"}
    # New filings or scheduled earnings can invalidate the old estimate. Keep it
    # in the audit only, not the score, when the new event check is uncertain.
    if company.get("filing_status") != "checked":
        reading.update(status="unavailable", reason="retained_target_filing_check_unavailable")
    else:
        for filing in company.get("filings") or ():
            if not isinstance(filing, dict):
                reading.update(status="unavailable", reason="retained_target_filing_time_unverified")
                break
            stamp = _stamp(filing.get("accepted_at") or filing.get("available_at"))
            if (stamp is not None and stamp > observed) or (stamp is None and
                    str(filing.get("filing_date") or "9999") >= observed.date().isoformat()):
                reading.update(status="unavailable", reason="retained_target_new_filing")
                break
    if any(observed.date().isoformat() <= str(day) <= at.date().isoformat()
           for day in company.get("earnings_dates") or ()):
        reading.update(status="unavailable", reason="retained_target_earnings_event")
    return reading


def consensus_for(row, company=None, at=None, price=None, prior_us=None):
    """Consensus target and the gap to the current price for one analysed row."""
    at = at or datetime.now(timezone.utc)
    row = row or {}
    company = company or {}
    market = row.get("market")
    symbol = row.get("symbol") or ""
    price = number(price if price is not None else (row.get("indicators") or {}).get("price"))
    recent_research = []
    if market == "KR":
        reading = naver_consensus(symbol.split(".")[0])
        source = "Naver Finance broker consensus"
        as_of = reading.get("compiled_at")
        target = reading.get("target_price")
        recent_research = reading.get("recent_research") or []
        recommendation = reading.get("recommendation_mean")
    else:
        target = number(company.get("target_mean_price"))
        recommendation = number(company.get("recommendation_mean"))
        source = US_SOURCE
        as_of = (company.get("profile_available_at") or at.isoformat())[:10]
    analysts = number(company.get("analyst_count"))
    if target is None or target <= 0 or price is None or price <= 0:
        retained = _retained_us_consensus(row, company, at, price, prior_us)
        if retained is not None:
            return retained
        return {**unavailable(market, symbol, at, "no_analyst_target_observed"),
                **({"recent_research": recent_research} if recent_research else {})}
    return {"status": "measured", "market": market, "symbol": symbol, "source": source,
            "as_of": as_of, "target_price": target, "price": price,
            "upside_pct": round(100 * (target / price - 1), 2),
            "recommendation_mean": recommendation,
            "recommendation_scale": "1(매도)~5(매수)" if market == "KR" else "1(strong buy)~5(strong sell)",
            **({"recent_research": recent_research} if recent_research else {}),
            "analyst_count": analysts, "observed_at": at.isoformat(),
            "meaning": "broker mean target against the observed price, not our scenario"}
