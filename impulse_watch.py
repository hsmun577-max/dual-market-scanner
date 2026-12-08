"""Watch early follow-through after one strong daily impulse, not a buy forecast."""
import re

from candidate_selection import (MIN_EXPANSION_VOLUME_RATIO, MIN_AVERAGE_TURNOVER,
                                 instrument_rejection_reason, meets_price_floor)
from research_asset import is_fund
from supply_flow import number

SOURCE = 'impulse_retest'
SLOTS = 2


def pattern(data):
    """Only feed completed daily candles. First surge + zero to two quiet sessions."""
    tail = data.tail(24)
    if len(tail) < 21 or not tail.index.is_unique or not tail.index.is_monotonic_increasing:
        return None
    values = tail[['Close', 'High', 'Low', 'Volume']].to_numpy(dtype=float)
    for age in range(3):
        i = len(values) - 1 - age
        if i < 20:
            break
        history, base = values[i-20:i], values[i-1][0]
        close, high, low, volume = values[i]
        if not all(number(v) is not None and v > 0 for line in values[i-20:] for v in line):
            continue
        if high <= low or not low <= close <= high or high < base * 1.08:
            continue
        average = history[:, 3].mean()
        mult = volume / average
        move = close / base - 1
        if (move < .08 or mult < MIN_EXPANSION_VOLUME_RATIO
                or (close - low) / (high - low) < .45
                or close * volume < MIN_AVERAGE_TURNOVER['KR']):
            continue
        support = base + (close - base) * .5
        pause = values[i+1:]
        if any(not bottom <= last <= top or bottom < support or top > high * 1.025
               or vol > .70 * volume
               for last, top, bottom, vol in pause):
            continue
        return dict(sessions=[s.date().isoformat() for s in tail.index[i:]], age=age,
                    gain_pct=round(float(move) * 100, 2), volume_ratio=round(float(mult), 2),
                    trigger=float(max(values[i:, 1])), reference_close=float(values[-1, 0]))
    return None


def opening_watch(report, session, exclude=()):
    from exchange_calendars import get_calendar
    calendar = get_calendar('XKRX')
    # Impulse + pause must be consecutive completed sessions; a partial or missing bar
    # is not evidence that the previous move held.
    expected = [s.date().isoformat() for s in calendar.sessions_window(session, -3)]
    choices = []
    for row in report.get('results') or ():
        symbol = row.get('symbol', '')
        code = symbol[:6]
        if (row.get('market') != 'KR' or code in exclude
                or not re.fullmatch(r'[0-9]{6}\.(?:KS|KQ)', symbol)
                or row.get('nonchart_risk') or is_fund(row)
                or instrument_rejection_reason(symbol, row.get('name'), row.get('asset_type'))):
            continue
        v = row.get('indicators') or {}
        found = row.get('impulse_retest') or {}
        sessions = found.get('sessions')
        trigger, ref, volume = (number(found.get(key)) for key in
                                ('trigger', 'reference_close', 'volume_ratio'))
        if (v.get('data_date') != session or v.get('breakdown') or not sessions
                or not 1 <= len(sessions) <= 3 or sessions != expected[-len(sessions):]
                or ref is None or not meets_price_floor(symbol, 'KR', ref)
                or trigger is None or trigger <= 0 or volume is None):
            continue
        choices.append((-(len(sessions) > 1), -volume, symbol,
                        {**found, 'symbol': symbol, 'name': row.get('name') or symbol,
                         'source': SOURCE}))
    picked = {}
    for _, _, symbol, item in sorted(choices, key=lambda p:p[:3]):
        picked.setdefault(symbol[:6], item)
        if len(picked) >= SLOTS:
            break
    return picked


def lines(report, session):
    if not session:
        return []
    selected = opening_watch(report, session)
    if not selected:
        return []
    return ['🔎 첫 급등 뒤 재돌파 감시 · 매수 아님', *[
        f"• {r['name']} ({code}) · {r['sessions'][0][5:]} 거래량 {r['volume_ratio']:.1f}배 · 돌파 확인 {r['trigger']:,.0f}원"
        for code, r in selected.items()]]


def from_file(path, session, exclude):
    import json
    try:
        return opening_watch(json.loads(path.read_text(encoding='utf-8')), session, exclude)
    except (OSError, TypeError, ValueError, KeyError):
        return {}
