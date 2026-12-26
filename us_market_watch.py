"""Multi-exchange US rank screening; ranking rows are never buy confirmation."""
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, time
import math
import re
from time import monotonic, sleep

import requests

from candidate_selection import instrument_rejection_reason, is_inverse

BASE = 'https://openapi.koreainvestment.com:9443'
EXCHANGES = ('NAS', 'NYS', 'AMS')
LIMIT = 200  # First-stage unique symbol limit across all US venues.
STREAM_SYMBOLS = 18  # Retain production limit; each requires two feeds.
MIN_PRICE = 5
# Provider routing only: these symbols never receive a reserved watch slot.
KIS_VENUE = {"SOXS": "AMS", "SPXS": "AMS"}
ENDPOINTS = (
    ('volume_surge', 'volume-surge', 'HHDFS76270000', {'MINX': '0'}),
    ('gainers', 'updown-rate', 'HHDFS76290000', {'NDAY': '0', 'GUBN': '1'}),
    ('volume', 'trade-vol', 'HHDFS76310010', {'NDAY': '0', 'PRC1': '5', 'PRC2': ''}),
)


def number(raw):
    try:
        value = float(str(raw).replace(',', '').replace('%', '').strip())
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) else None


@dataclass(frozen=True)
class Rank:
    symbol: str
    venue: str
    name: str
    price: float
    gain: float
    amount: float
    volume: float
    spread_pct: float | None
    source: str

    @property
    def code(self):
        return 'D' + self.venue + self.symbol


def parsed_row(row, venue, source):
    if not isinstance(row, dict):
        return None
    symbol = str(row.get('symb') or '').strip().upper()
    declared = str(row.get('excd') or venue).strip().upper()
    if (not re.fullmatch(r'[A-Z][A-Z0-9]{0,5}', symbol) or venue not in EXCHANGES
            or declared not in {venue, ''}):
        return None
    name = str(row.get('knam') or row.get('enam') or row.get('name') or '').strip()
    name = name or symbol
    if instrument_rejection_reason(symbol, name) or str(row.get('e_ordyn') or '').strip().upper() == 'N':
        return None
    price, gain, volume, bid, ask, amount = (
        number(row.get(field)) for field in ('last', 'rate', 'tvol', 'pbid', 'pask', 'tamt'))
    if price is None or price < MIN_PRICE or gain is None or volume is None or volume <= 0:
        return None
    spread = 100 * (ask - bid) / ask if bid is not None and ask is not None and 0 < bid <= ask else None
    return Rank(symbol, KIS_VENUE.get(symbol, venue), name, price, gain, amount if amount and amount > 0 else price * volume,
                volume, spread, source)


def _priority(row):
    # Require a live book *later*. The rank snapshot can prioritize a healthy displayed book,
    # but it never supplies the timestamp, volume baseline or bid/ask for a buy verdict.
    eligible = row.gain > 0 and row.amount >= 100_000
    book = row.spread_pct is not None and row.spread_pct <= .5
    return (-int(eligible), -int(book), -row.amount, -row.gain,
            -int(row.source == 'volume_surge'), row.symbol, row.venue)


def screen(records, limit=LIMIT):
    # A symbol must map to only one KIS trade feed. Ambiguous venues are excluded, not guessed.
    venues = {}
    picks = {}
    for row in records:
        venues.setdefault(row.symbol, set()).add(row.venue)
        if row.symbol not in picks or _priority(row) < _priority(picks[row.symbol]):
            picks[row.symbol] = row
    filtered = sorted((r for r in picks.values() if len(venues[r.symbol]) == 1), key=_priority)
    # Ensure one active name from each returned exchange is visible, even if a large market
    # supplies most turnover. Fill remaining slots by measured strength and activity.
    starters = [next((r for r in filtered if r.venue == venue), None) for venue in EXCHANGES]
    front = sorted((r for r in starters if r is not None), key=_priority)
    # Independently retain relative-volume discoveries, but do not let the
    # provider's rank endpoint monopolize the first-stage cap.
    surge = [r for r in filtered if r.source == "volume_surge" and r not in front]
    front.extend(surge[:max(0, limit // 3 - sum(r.source == "volume_surge" for r in front))])
    return (front + [r for r in filtered if r not in front])[:limit]


def subscriptions(rows, events=(), limit=STREAM_SYMBOLS):
    """Select each window's verified, liquid movers. No pinned or fallback ticker."""
    chosen = []
    by_ticker = set()
    event_tickers = {code[4:] for code in (events or ()) if code.startswith("D")}

    def add(row):
        if row is not None and row.symbol not in by_ticker and len(chosen) < limit:
            chosen.append("D" + KIS_VENUE.get(row.symbol, row.venue) + row.symbol)
            by_ticker.add(row.symbol)

    eligible = sorted((r for r in screen(rows) if r.gain > 0 and r.amount >= 100_000), key=_priority)
    # Keep all active venues represented when space permits. An inverse ETF and
    # fresh event names can compete only if present in this same rank snapshot.
    for venue in EXCHANGES:
        add(next((r for r in eligible if r.venue == venue), None))
    add(next((r for r in eligible if is_inverse(r.symbol,r.name)), None))
    for row in [r for r in eligible if r.symbol in event_tickers][:3]:
        add(row)
    # The screening order includes relative-volume leaders. Re-rank by
    # executable-market proxies here, reserving a bounded early-demand lane.
    # All subsequent live quote, tape and risk gates remain unchanged.
    eligible.sort(key=_priority)
    by_symbol = {r.symbol:r for r in eligible}
    surge_target = min(limit // 3, sum(r.source == "volume_surge" for r in eligible))
    for row in eligible:
        if sum(by_symbol[s].source == "volume_surge" for s in by_ticker) >= surge_target:
            break
        if row.source == "volume_surge":
            add(row)
    for row in eligible:
        add(row)
    return chosen


def fetch(app_key, app_secret, at, *, request_session=requests):
    data, coverage = [], {}
    for exchange in EXCHANGES:
        coverage[exchange] = dict(pages=0, gaps=0)
    try:
        auth = request_session.post(BASE + '/oauth2/tokenP', timeout=(2, 4), json={
            'grant_type': 'client_credentials', 'appkey': app_key, 'appsecret': app_secret})
        auth.raise_for_status()
        token = auth.json()['access_token']
    except (requests.RequestException, KeyError, ValueError, TypeError):
        return [], dict(target=LIMIT, scanned=0, venues=coverage, status='auth_unavailable',
                        requested_at=at.isoformat(), rows=[])
    deadline = monotonic() + 36
    headers = {'authorization': 'Bearer ' + token, 'appkey': app_key,
               'appsecret': app_secret, 'custtype': 'P'}
    # All exchanges get their first screen before any continuation pages.
    pending = [(venue, kind, path, tr, config, '') for kind, path, tr, config in ENDPOINTS
               for venue in EXCHANGES]
    for venue, kind, path, tr, config, continuation in pending:
        if monotonic() >= deadline:
            coverage[venue]['gaps'] += 1
            continue
        query = {**config, 'AUTH': '', 'KEYB': '', 'EXCD': venue, 'VOL_RANG': '1'}
        try:
            res = request_session.get(BASE + '/uapi/overseas-stock/v1/ranking/' + path,
                                      headers={**headers, 'tr_id': tr, 'tr_cont': continuation},
                                      params=query, timeout=(2, 3))
            res.raise_for_status()
            body = res.json()
            if body.get('rt_cd') != '0' or not isinstance(body.get('output2'), list):
                raise ValueError('ranking not verified')
            coverage[venue]['pages'] += 1
            data.extend(r for raw in body['output2'] if (r := parsed_row(raw, venue, kind)) is not None)
            if not continuation and res.headers.get('tr_cont') in {'M', 'F'} and len(screen(data)) < LIMIT:
                pending.append((venue, kind, path, tr, config, 'N'))
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            coverage[venue]['gaps'] += 1
        sleep(.22)  # Keep this ranking pass bounded and sequential.
    rows = screen(data)
    covered = Counter(r.venue for r in rows)
    for venue, counts in coverage.items():
        counts['selected'] = covered[venue]
    return rows, dict(target=LIMIT, scanned=len(rows), venues=coverage,
                      status='observed' if rows else 'no_usable_rank',
                      requested_at=at.isoformat(), completed_at=datetime.now(at.tzinfo).isoformat(),
                      rows=[asdict(row) for row in rows])
