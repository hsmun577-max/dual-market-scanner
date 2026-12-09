"""Observation-only domestic stock triggers. Never used by entry decisions."""
from collections import defaultdict
from datetime import date, timedelta
import re

from candidate_selection import instrument_rejection_reason, meets_price_floor
from research_asset import is_fund
from supply_flow import number


def previous_52w_high(high, *, include_latest=False):
    """Strict prior 364 calendar days; do not call a short listing a 52-week record.

    Small gaps around the start can be weekends, national holidays or 1y provider cutoffs.
    """
    if len(high) < 221 or not high.index.is_unique or not high.index.is_monotonic_increasing:
        return None
    boundary = high.index[-1] - timedelta(days=364)
    prior = (high if include_latest else high.iloc[:-1]).loc[lambda series: series.index >= boundary]
    if (len(prior) < 220 or high.index[0] > boundary + timedelta(days=7)
            or any(number(value) is None or value <= 0 for value in prior)):
        return None
    return float(prior.max())


def broker_focus(researches, symbol, at_day):
    """Return distinct brokers within 10 days. Date-only reports become eligible next day."""
    brokers = set()
    for row in researches or ():
        if not isinstance(row, dict) or row.get('cd') != symbol or not row.get('id') or not row.get('tit'):
            continue
        try:
            published = date.fromisoformat(str(row.get('wdt') or ''))
        except ValueError:
            continue
        broker = re.sub(r'\W+', '', str(row.get('bnm') or '')).casefold()
        if broker and 0 < (at_day - published).days <= 10:
            brokers.add(broker)
    return len(brokers)


def select(report, session, at_day, *, limit=2):
    if not session:
        return {}
    lanes = defaultdict(list)
    for row in report.get('results') or ():
        symbol = row.get('symbol') or ''
        code = symbol[:6]
        if (row.get('market') != 'KR' or not re.fullmatch(r'[0-9]{6}\.(?:KS|KQ)', symbol)
                or is_fund(row) or row.get('nonchart_risk')
                or instrument_rejection_reason(symbol, row.get('name'), row.get('asset_type'))):
            continue
        v = row.get('indicators') or {}
        price = number(v.get('price'))
        if v.get('data_date') != session or price is None or not meets_price_floor(symbol, 'KR', price):
            continue
        move, mult, high, ref, vol = (number(v.get(k)) for k in
                                       ('return_1d','volume_ratio','high','prior_52w_high','volume'))
        name = row.get('name') or symbol
        if (move is not None and move >= .05 and mult is not None and mult >= 1.8
                and vol is not None and price * vol >= 1_000_000_000):
            lanes['surge'].append((-(move * min(mult, 5)), code, name,
                                   f'급상승 {move:+.1%} · 거래량 {mult:.1f}배'))
        if high and ref and high > ref:
            held = '' if price >= ref else ' · 종가는 돌파선 아래'
            lanes['high'].append((-(high / ref - 1), code, name, f'52주 신고가 {high:,.0f}원{held}'))
        consensus = (row.get('company_forecast') or {}).get('analyst_consensus') or {}
        research = (report.get('trigger_broker_research') or {}).get(code) or []
        brokers = broker_focus([*(consensus.get('recent_research') or []), *research], code, at_day)
        if brokers >= 2:
            lanes['research'].append((-brokers, code, name, f'증권사 {brokers}곳 최근 10일 리포트'))
    selected = {}
    for lane in ('surge', 'high', 'research'):
        for _, code, name, tag in sorted(lanes[lane])[:limit]:
            item = selected.setdefault(code, dict(name=name, tags=[]))
            item['tags'].append(tag)
    return selected


def lines(report, session):
    if not session:
        return []
    try:
        as_of = date.fromisoformat(report.get('preopen_session') or
                                   str(report.get('generated_at') or '')[:10])
    except ValueError:
        as_of = date.fromisoformat(session) + timedelta(days=1)
    selected = select(report, session, as_of)
    return [f'🔎 종목 포착 · 관찰용 ({session[5:]} 일봉 / 최근 리포트)', *[
        f"• {r['name']} ({code}) · " + ' · '.join(r['tags']) for code, r in selected.items()
    ]] if selected else []


def merge_watch_blocks(*blocks):
    """Merge repeated issuers only within observation sections; never touch buy/exit rows."""
    rendered, seen = [], {}
    for block in blocks:
        if not block:
            continue
        kept = []
        for line in block[1:]:
            match = re.match(r'^• ([^\n]+?)(?: \(([0-9]{6})\))?(?: · |\n|$)', line)
            if not match:
                kept.append(line)
                continue
            name, code = match.groups()
            key = re.sub(r'\s+', '', name)
            extra = line[match.end():].strip()
            ref = seen.get(key) or (seen.get(code) if code else None)
            if ref is None:
                ref = (kept, len(kept))
                kept.append(line)
                seen[key] = ref
                if code:
                    seen[code] = ref
                continue
            group, pos = ref
            current = group[pos]
            for detail in filter(None, re.split(r'\n+\s*| · ', extra)):
                if detail not in current.split(' · '):
                    first, sep, tail = current.partition('\n')
                    current = first + ' · ' + detail + (sep + tail if sep else '')
            group[pos] = current
        if kept:
            rendered.append((block[0], kept))
    return [line for title, entries in rendered for line in ('', title, *entries)]


def live_tags(bars, prior, same_slot_volume):
    """Live observation only; caller must have all completed bars with no tape gaps."""
    high0, older, close0 = (number(prior.get(k)) for k in ('high','prior_52w_high','price'))
    close = number(bars[4].get('close'))
    volume = number(bars[2].get('volume'))
    reference = number(same_slot_volume)
    highs = [number(bar.get('high')) for bar in bars.values()]
    tags = []
    if close and close0 and volume and reference and reference > 0 and volume / reference >= 1.8:
        move = close / close0 - 1
        if move >= .05:
            tags.append(f'장중 급상승 {move:+.1%} · 같은 시간 거래량 {volume/reference:.1f}배')
    if high0 and older and all(v is not None and v > 0 for v in highs):
        level, high = max(high0, older), max(highs)
        if high > level:
            held = ' · 판정가 돌파선 아래' if close is not None and close < level else ''
            tags.append(f'52주 신고가 {high:,.0f}원{held}')
    return tags


def reference_rows(path, session, symbols):
    """Only use the archived row whose completed session matches the exchange calendar."""
    from json import loads
    try:
        rows = loads(path.read_text(encoding='utf-8')).get('results') or []
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    wanted, selected = set(symbols), {}
    for row in rows:
        symbol = row.get('symbol') or ''
        if (symbol[:6] not in wanted or row.get('market') != 'KR' or is_fund(row)
                or instrument_rejection_reason(symbol, row.get('name'), row.get('asset_type'))):
            continue
        v = row.get('indicators') or {}
        price = number(v.get('price'))
        if (v.get('data_date') == session and price is not None
                and meets_price_floor(symbol, 'KR', price)):
            selected[symbol[:6]] = (row.get('name') or symbol, v)
    return selected


def live_summary(text, items, ready):
    """Append one observation per issuer, or annotate the buy entry already shown."""
    lines = text.splitlines()
    separate = []
    for code, item in list(items.items())[:4]:
        tag = ' · '.join(item['tags'])
        matched = next((i for i, line in enumerate(lines)
                        if code in ready and line.startswith('• ') and line.endswith(f' ({code})')), None)
        if matched is None:
            separate.append(f"• {item['name']} ({code}) · {tag}")
        else:
            lines[matched] += f' · 관찰: {tag}'
    if separate:
        lines.extend(['', '🔎 종목 포착 · 이번 감시 구간 · 매수 아님', *separate])
    return '\n'.join(lines)



def broker_shortlist(rows, session, quotas=None):
    """Larger turnover names, selected without any trend, buy or news filter."""
    if quotas is None:
        quotas = {'KS': 100, 'KQ': 30}
    groups = defaultdict(list)
    for row in rows:
        symbol = row.get('symbol') or ''
        v = row.get('indicators') or {}
        if (row.get('market') != 'KR' or not re.fullmatch(r'[0-9]{6}\.(?:KS|KQ)', symbol)
                or v.get('data_date') != session or is_fund(row)
                or instrument_rejection_reason(symbol, row.get('name'), row.get('asset_type'))):
            continue
        price, volume = number(v.get('price')), number(v.get('volume'))
        if price and price > 0 and volume and volume > 0:
            groups[symbol[-2:]].append((-(price * volume), symbol[:6]))
    return [code for venue, limit in quotas.items()
            for _, code in sorted(groups[venue])[:limit]]


def attach_broker_research(report, session, lookup=None):
    """Bounded extra research reads once during the background full scan only."""
    from concurrent.futures import ThreadPoolExecutor
    if lookup is None:
        from issuer_consensus import naver_consensus
        lookup = naver_consensus
    codes = broker_shortlist(report.get('results') or [], session)

    def fetch(code):
        try:
            reading = lookup(code, timeout=3) or {}
            return code, reading.get('recent_research') or [], reading.get('research_source_available')
        except Exception:
            return code, [], False

    with ThreadPoolExecutor(max_workers=12) as pool:
        reads = list(pool.map(fetch, codes))
    report['trigger_broker_research'] = {code: items for code, items, _ in reads if items}
    report['trigger_broker_coverage'] = dict(requested=len(codes),
        provider_confirmed=sum(ok is True for _, _, ok in reads),
        reports_present=len(report['trigger_broker_research']), session=session)
