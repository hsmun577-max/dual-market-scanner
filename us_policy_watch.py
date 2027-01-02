"""Dated official US trade actions -> industry-exposed watch candidates (not trade signals)."""
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import math
from pathlib import Path
import json
import re
from urllib.parse import urlparse
from xml.etree import ElementTree

import requests

from candidate_selection import MIN_AVERAGE_TURNOVER, meets_price_floor, instrument_rejection_reason

FEED = "https://www.whitehouse.gov/presidential-actions/feed/"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"
MAX_BYTES = 2_000_000
# Product/industry vocabulary, NOT a pinned stock list. Restrict matches to the action
# title and issuer industry, and treat effects as hypotheses, not revenue forecasts.
PRODUCTS = {
    "copper": (r"\bcopper\b", r"\bcopper\b"),
    "steel": (r"\bsteel\b", r"\bsteel\b"),
    "aluminum": (r"\balumini?um\b", r"\balumini?um\b"),
    "coal": (r"\bcoal\b", r"\bcoal\b"),
    "automotive": (r"\bautomobil(?:e|es)\b|\bautomotive\b", r"\bauto manufacturers\b|\bauto parts\b"),
    "semiconductors": (r"\bsemiconductors?\b", r"\bsemiconductors?\b"),
}


class Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
    def handle_data(self, data):
        self.parts.append(data)


def stamp(raw):
    try:
        value = datetime.fromisoformat(str(raw).replace("Z","+00:00"))
        return value if value.utcoffset() is not None else None
    except (ValueError, TypeError):
        return None


def parse_events(blob, since, at):
    if len(blob) > MAX_BYTES:
        raise ValueError("policy feed too large")
    root = ElementTree.fromstring(blob)
    output = []
    seen = set()
    for item in root.findall("./channel/item"):
        title = item.findtext("title", "").strip()
        url = item.findtext("link", "")
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.hostname != "www.whitehouse.gov"
                or not parsed.path.startswith("/presidential-actions/")
                or parsed.username or parsed.password or url in seen):
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate", ""))
        except (ValueError, TypeError, IndexError):
            continue
        if published.utcoffset() is None or not since < published <= at:
            continue
        if not re.search(r"\bimports?\b", title, re.I):
            continue
        text = Text()
        text.feed(item.findtext(CONTENT, ""))
        body = " ".join(text.parts)
        if len(body) < 400 or not re.search(r"\b(?:tariffs?|dut(?:y|ies))\b", body, re.I):
            continue
        relevant = [key for key, (headline, _) in PRODUCTS.items()
                    if re.search(headline, title, re.I) and re.search(headline, body, re.I)]
        if not relevant:
            continue
        seen.add(url)
        output.append(dict(url=url, headline=title, published_at=published.isoformat(), products=relevant))
    return output


def fetch_events(since, at, *, get=requests.get):
    try:
        response = get(FEED, timeout=(2, 4), allow_redirects=False,
                       headers={"User-Agent":"DualMarketScanner policy observation"})
        if response.status_code != 200:
            return [], "source_unavailable"
        return parse_events(response.content, since, at), "checked"
    except (requests.RequestException, ElementTree.ParseError, TypeError, ValueError):
        return [], "source_unavailable"


def candidates(rows, profiles, report, events, prior_session, since, at, *, limit=1):
    """Use at most one new official-policy watch slot; never alter entry gates."""
    generated = stamp(report.get("generated_at"))
    if (not generated or not since <= generated <= at
            or (report.get("price_freshness") or {}).get("US", {}).get("expected_session") != prior_session):
        return []
    prior = {}
    for row in report.get("results", []):
        values = row.get("indicators") or {}
        observed = stamp(row.get("data_checked_at"))
        turnover, price = values.get("average_turnover_20d"), values.get("price")
        ticker = row.get("symbol")
        if (row.get("market") != "US" or values.get("data_date") != prior_session
                or not observed or not since <= observed <= generated or row.get("nonchart_risk")
                or not isinstance(turnover, (int, float)) or not math.isfinite(turnover)
                or turnover < MIN_AVERAGE_TURNOVER["US"] or not isinstance(price, (int, float))
                or not math.isfinite(price) or not meets_price_floor(ticker, "US", price)
                or instrument_rejection_reason(ticker, row.get("name"), row.get("asset_type", ""))):
            continue
        prior[ticker] = turnover
    output = []
    for row in rows:
        if row.symbol not in prior or row.gain <= 0 or row.amount < 100_000:
            continue
        profile = profiles.get(row.symbol) or {}
        if not isinstance(profile, dict) or profile.get("source_symbol") != row.symbol:
            continue
        observed = stamp(profile.get("profile_available_at"))
        industry = profile.get("industry") or ""
        if (not observed or not at-timedelta(days=180) <= observed <= at
                or not profile.get("business_description")):
            continue
        links = []
        for event in events:
            published = stamp(event.get("published_at"))
            if not published or not since < published <= at:
                continue
            for product in event["products"]:
                if product in PRODUCTS and re.search(PRODUCTS[product][1], industry, re.I):
                    links.append(dict(product=product, source=event["url"], published_at=event["published_at"]))
        if links:
            output.append(dict(symbol=row.symbol, code=row.code, industry=industry,
                               previous_average_turnover=prior[row.symbol], exposure_at=observed.isoformat(),
                               rank_gain_pct=row.gain, rank_spread_pct=row.spread_pct, links=links,
                               status="industry_exposure_observation_not_buy"))
    return sorted(output, key=lambda x:(-x["previous_average_turnover"], x["symbol"]))[:limit]


def observe(rows, previous_session, since, at, *, path=Path("opening-scan/latest.json")):
    # A source failure must not block the existing rank route.
    events, status = fetch_events(since, at)
    try:
        from economic_graph import load_profiles
        report = json.loads(path.read_text(encoding="utf-8-sig"))
        profiles = load_profiles()
        picks = candidates(rows, profiles, report, events, previous_session, since, at)
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        picks = []
        status = "prior_context_unavailable" if status == "checked" else status
    return picks, dict(status=status, event_count=len(events), candidates=picks)
