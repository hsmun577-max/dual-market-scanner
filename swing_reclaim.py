"""Carry volume-backed, liquid daily rebounds into the regular-session checks."""
import json
import re

from candidate_selection import (MIN_AVERAGE_TURNOVER, instrument_rejection_reason,
                                 meets_price_floor)
from research_asset import is_fund
from supply_flow import number

SOURCE = "swing_reclaim_watch"
LIVE_SLOTS = 3
MESSAGE_ROWS = 5


def eligible(row, session):
    symbol = row.get('symbol') or ''
    if (not session or row.get('market') != 'KR' or not re.fullmatch(r'[0-9]{6}\.K[QS]', symbol)
            or is_fund(row) or row.get('nonchart_risk')
            or instrument_rejection_reason(symbol, row.get('name'), row.get('asset_type'))):
        return None
    v = row.get('indicators') or {}
    if (v.get('data_date') != session or v.get('rebound') is not True or v.get('breakdown')
            or v.get('obv_rising') is not True):
        return None
    price, high, low, ma5, ma20, ma60, vol, ratio, today, week, average = (
        number(v.get(key)) for key in ('price','high','low','ma5','ma20','ma60','volume',
            'volume_ratio','return_1d','return_5d','average_turnover_20d'))
    floor = MIN_AVERAGE_TURNOVER['KR']
    if (None in (price, high, low, ma5, ma20, ma60, vol, ratio, today, week, average)
            or not 0 < low <= price <= high
            or not meets_price_floor(symbol, 'KR', price)
            or not 0 < ma5 < price < ma60 or ma20 <= 0
            or not .96 <= price / ma20 <= 1.12
            or not 0 < today or not .05 <= week <= .20
            or ratio < 1.2 or min(average, price * vol) < floor):
        return None
    return dict(source=SOURCE, symbol=symbol, name=row.get('name') or symbol,
                session=session, trigger=max(high, ma20), reference_close=price,
                volume_ratio=ratio, average_turnover=average, ma20_gap=abs(price/ma20-1))


def ranked(report, session, exclude=()):
    excluded = set(exclude)
    picked = {}
    for row in report.get('results') or ():
        result = eligible(row, session)
        if result and result['symbol'][:6] not in excluded:
            picked.setdefault(result['symbol'][:6], result)
    # Protect capacity: favour liquidity first and the smaller price extension next.
    return dict(sorted(picked.items(), key=lambda x:(-x[1]['average_turnover'], x[1]['ma20_gap'], x[0])))


def from_file(path, session, exclude=()):
    try:
        report = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(report, dict):
        return {}
    return dict(list(ranked(report, session, exclude).items())[:LIVE_SLOTS])


def lines(report, session):
    picked = ranked(report, session)
    if not picked:
        return []
    rows = [f"• {r['name']} ({code}) · 거래량 {r['volume_ratio']:.1f}배 · 돌파·지지 확인 {r['trigger']:,.0f}원"
            for code,r in list(picked.items())[:MESSAGE_ROWS]]
    if len(picked) > MESSAGE_ROWS:
        rows.append(f"외 {len(picked)-MESSAGE_ROWS}종목 · 개장 실시간 추가 감시 최대 {LIVE_SLOTS}종목")
    return ['🔎 거래량 동반 반등 · 매수 아님',*rows]
