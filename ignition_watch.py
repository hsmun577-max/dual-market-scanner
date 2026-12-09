"""Early momentum watch for thin Korean stocks. Never an entry signal."""
import json
import re

from candidate_selection import MIN_AVERAGE_TURNOVER, instrument_rejection_reason, meets_price_floor
from research_asset import is_fund
from supply_flow import number

SOURCE = 'early_momentum_watch'
SLOTS = 2
MIN_WATCH_TURNOVER = 100_000_000


def opening_watch(report, session, exclude=()):
    if not session:
        return {}
    excluded = set(exclude)
    compressed, strong_close = [], []
    for row in report.get('results') or ():
        symbol = row.get('symbol') or ''
        code = symbol[:6]
        if (row.get('market') != 'KR' or code in excluded
                or not re.fullmatch(r'[0-9]{6}\.(?:KS|KQ)', symbol)
                or row.get('nonchart_risk') or is_fund(row)
                or instrument_rejection_reason(symbol, row.get('name'), row.get('asset_type'))):
            continue
        v = row.get('indicators') or {}
        if (v.get('data_date') != session or v.get('breakdown') or v.get('overheated')
                or v.get('obv_rising') is not True):
            continue
        price, high, ma5, ma20, day, week, mult, wick, turnover = (
            number(v.get(key)) for key in ('price', 'high', 'ma5', 'ma20', 'return_1d', 'return_5d',
                                           'volume_ratio', 'upper_wick_ratio', 'average_turnover_20d'))
        if (None in (price, high, ma5, ma20, day, week, mult, wick, turnover)
                or not MIN_WATCH_TURNOVER <= turnover < MIN_AVERAGE_TURNOVER['KR']
                or not meets_price_floor(symbol, 'KR', price)
                or not high >= price > max(ma5, ma20) > 0
                or not .06 <= week <= .15 or not 0 <= wick <= 1):
            continue
        item = dict(source=SOURCE, symbol=symbol, name=row.get('name') or symbol,
                    session=session, trigger=high, gain_pct=day * 100, volume_ratio=mult,
                    average_turnover=turnover)
        # A contraction breakout needs stronger relative volume; the other variant
        # instead requires a close near the daily high and slightly stronger daily gain.
        if (.02 <= day < .08 and v.get('compression') is True and v.get('breakout') is True
                and mult >= 1.8 and wick <= .35):
            compressed.append((-mult, wick, symbol, {**item, 'setup': 'compression_breakout'}))
        elif .025 <= day < .08 and mult >= 1.2 and wick <= .25:
            strong_close.append((wick, -mult, symbol, {**item, 'setup': 'strong_close'}))
    picked = {}
    # Reserve one slot per distinct setup when both are present, then fill spare capacity.
    queues = [sorted(group, key=lambda p: p[:3]) for group in (compressed, strong_close)]
    order = [group[0] for group in queues if group] + [item for group in queues for item in group[1:]]
    for _, _, symbol, item in order:
        picked.setdefault(symbol[:6], item)
        if len(picked) >= SLOTS:
            break
    return picked


def lines(report, session):
    picked = opening_watch(report, session)
    if not picked:
        return []
    return ['🔎 초기 상승 감시 · 매수 아님', *[
        f"• {r['name']} ({code}) · 전일 {r['gain_pct']:+.1f}% · 거래량 {r['volume_ratio']:.1f}배 · 전일 고점 {r['trigger']:,.0f}원"
        for code, r in picked.items()]]


def from_file(path, session, exclude=()):
    try:
        return opening_watch(json.loads(path.read_text(encoding='utf-8')), session, exclude)
    except (OSError, TypeError, ValueError, KeyError):
        return {}
