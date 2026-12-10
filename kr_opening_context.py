"""Point-in-time NXT peer strength for KRX candidate discovery, never a buy override."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
import math
import re
from zoneinfo import ZoneInfo

from candidate_selection import average_turnover, liquidity_rejection_reason
from kr_premarket import KST, session_of
from research_asset import is_fund

SOURCE = 'nxt_peer_strength'
SAMPLE_AT = time(8, 25)
MAX_QUOTES = 16
MAX_ADDITIONS = 2
MIN_NXT_MOVE = 2.0
MIN_PEER_MOVE = 1.5
MAX_TRADE_AGE = timedelta(minutes=6)
MAX_SCREEN_AGE = timedelta(minutes=35)
SEMICONDUCTOR_THEMES = frozenset({'HBM·메모리 반도체', '반도체 장비·소재'})


def number(value):
    try:
        n = float(value)
        return n if not isinstance(value, bool) and math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def timestamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def universe(report, previous_session, at):
    """Bounded rotating sample of liquid listed theme peers, before chart selection."""
    from theme_sectors import theme_membership
    from thematic_evidence import valid
    membership = theme_membership('KR', valid((report.get('business_theme_links') or {}).get('verified'), at))
    groups = defaultdict(list)
    for row in report.get('results', []):
        symbol = row.get('symbol') or ''
        values = row.get('indicators') or {}
        if (row.get('market') != 'KR' or not re.fullmatch(r'[0-9]{6}\.K[QS]', symbol)
                or values.get('data_date') != previous_session or is_fund(row)
                or liquidity_rejection_reason(row, 'KR')):
            continue
        for theme in membership.get(symbol, ()):
            groups[theme].append(dict(symbol=symbol, name=row.get('name') or symbol,
                                      close=values['price'], turnover=average_turnover(values),
                                      risk=(row.get('nonchart_risk') or {}).get('kind')))
    # Keep peers together and prefer themes with liquid independent peers.
    groups = {theme: sorted(rows, key=lambda r: (-r['turnover'], r['symbol']))
              for theme, rows in groups.items() if len(rows) >= 2}
    order = sorted(groups, key=lambda theme: (-groups[theme][1]['turnover'], theme))
    selected = {}
    for theme in order:
        pair = groups[theme][:2]
        if len(selected) + sum(row['symbol'] not in selected for row in pair) > MAX_QUOTES:
            continue
        for row in pair:
            selected[row['symbol']] = row
    return {symbol: {**row, 'themes': membership[symbol]} for symbol, row in selected.items()}


def overnight_sox(at, download=None):
    """Only the exact latest completed XNYS date, not a stale US basket."""
    from scanner import last_completed_session
    if download is None:
        from scanner import yf_download as download
    import pandas as pd
    from exchange_calendars import get_calendar
    end = last_completed_session('US', at)
    prior = get_calendar('XNYS').previous_session(end.isoformat()).date()
    frame = download('^SOX', start=prior.isoformat(), end=(end+timedelta(days=1)).isoformat(),
                     interval='1d', auto_adjust=False, progress=False, threads=False, timeout=4)
    if frame is None or frame.empty or 'Close' not in frame:
        return None
    close = frame['Close']
    if close.ndim == 2:
        close = close['^SOX']
    dates = pd.DatetimeIndex(close.index)
    if dates.tz is not None:
        dates = dates.tz_convert(ZoneInfo('America/New_York'))
    closes = dict(zip(dates.date, close))
    first, last = number(closes.get(prior)), number(closes.get(end))
    if first is None or last is None or min(first, last) <= 0:
        return None
    return dict(symbol='^SOX', date=end.isoformat(), return_pct=round((last/first-1)*100, 2))


def sample_peer(rows, bars_by_symbol, at, previous_session, sox=None):
    groups = defaultdict(list)
    for symbol, row in rows.items():
        for bar in sorted(bars_by_symbol.get(symbol, {}).values(),
                          key=lambda bar: str(bar.get('last')), reverse=True):
            last = timestamp(bar.get('last'))
            price, volume = number(bar.get('close')), number(bar.get('volume'))
            if (not last or not timedelta(0) < at-last <= MAX_TRADE_AGE
                    or last.astimezone(KST).date() != at.astimezone(KST).date()
                    or session_of(last) != 'nxt_premarket' or not price or not volume
                    or min(price, volume) <= 0):
                continue
            change = (price/row['close']-1)*100
            if abs(change) <= 30:
                for theme in row['themes']:
                    groups[theme].append((symbol, change, last.isoformat()))
            break
    candidates = {}
    for theme, peers in groups.items():
        gaining = [peer for peer in peers if peer[1] >= MIN_PEER_MOVE]
        if len(gaining) < 2 or len(gaining)*2 < len(peers):
            continue
        linked = sox if theme in SEMICONDUCTOR_THEMES else None
        for symbol, gain, observed in gaining:
            if gain < MIN_NXT_MOVE:
                continue
            row = rows[symbol]
            others = sorted(other for other, _, _ in gaining if other != symbol)
            item = dict(symbol=symbol, name=row['name'], theme=theme, source=SOURCE,
                        change_pct=round(gain,2), observed_at=observed, peer_symbols=others,
                        sample_count=len(peers), overnight_index=linked, prior_risk=row.get('risk'))
            old = candidates.get(symbol)
            if old is None or (bool(linked), len(others)) > (bool(old['overnight_index']), len(old['peer_symbols'])):
                candidates[symbol] = item
    ordered = sorted(candidates.values(), key=lambda r: (
        -int((r['overnight_index'] or {}).get('return_pct', 0) >= 1.5),
        -len(r['peer_symbols']), -r['change_pct'], r['symbol']))
    return dict(checked_at=at.isoformat(), session=at.astimezone(KST).date().isoformat(),
                previous_session=previous_session, overnight_index=sox, sampled=len(rows),
                covered=len({item[0] for peers in groups.values() for item in peers}),
                items=ordered)


def collect(report, previous_session, at):
    if session_of(at) != 'nxt_premarket':
        return {}
    from industry_flow import Client
    from rest_fallback import domestic_bars
    rows = universe(report, previous_session, at)
    if not rows:
        return sample_peer({}, {}, at, previous_session)
    client = Client()
    opens = at.astimezone(KST).replace(hour=8, minute=0, second=0, microsecond=0)
    # Only closed minutes: don't upgrade a partial candle to verified trading.
    closes = at.astimezone(KST).replace(second=0, microsecond=0)

    def fetch(symbol):
        try:
            return domestic_bars(client, symbol[:6], opens, closes, market='NXT')
        except Exception as exc:
            print(f'NXT peer tape {symbol} unavailable ({type(exc).__name__})', flush=True)
            return {}

    def index():
        try:
            return overnight_sox(at)
        except Exception as exc:
            print(f'Overnight SOX unavailable ({type(exc).__name__})', flush=True)
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        sox = pool.submit(index)
        bars = dict(zip(rows, pool.map(fetch, rows)))
        return sample_peer(rows, bars, at, previous_session, sox.result())


def active(context, previous_session, at):
    checked = timestamp((context or {}).get('checked_at'))
    if (not checked or session_of(checked) != 'nxt_premarket'
            or not timedelta(0) <= at-checked <= MAX_SCREEN_AGE
            or context.get('previous_session') != previous_session
            or context.get('session') != at.astimezone(KST).date().isoformat()):
        return []
    return context.get('items') or []


def slots(context, previous_session, at, selected):
    """Add candidates to existing evaluation, below existing slots and within the cap."""
    cap = min(MAX_ADDITIONS, 18-len(selected))
    if cap <= 0:
        return {}
    items = {}
    for item in active(context, previous_session, at):
        code = item['symbol'][:6]
        if code not in selected and not item.get('prior_risk'):
            items[code] = item
        if len(items) >= cap:
            break
    return items


def message_lines(report):
    context = report.get('kr_opening_context') or {}
    reviews = (report.get('buy_evaluation') or {}).get('nxt_recheck') or []
    if not reviews:
        return []
    themes = list(dict.fromkeys(item['theme'] for item in reviews))[:3]
    sox = context.get('overnight_index')
    note = (f" · 간밤 필라델피아 반도체 {sox['return_pct']:+.2f}%"
            if sox and any(theme in SEMICONDUCTOR_THEMES for theme in themes) else '')
    already_shown = {item.get('code') for item in (report.get('kr_premarket_watch') or {}).get('items', [])}
    added = [item['name'] for item in reviews if item['status'] == 'opening_live_recheck'
             and item['symbol'][:6] not in already_shown][:2]
    names = (' · ' + ', '.join(added)) if added else ''
    return ['NXT 동반 강세: ' + ', '.join(themes) + note + names + ' · 매수는 개장 후 재판정']
