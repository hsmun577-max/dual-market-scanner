"""A separate, point-in-time Korean issuer news watch. Never a buy signal."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import re
from zoneinfo import ZoneInfo

from candidate_selection import (
    MIN_AVERAGE_TURNOVER, RESEARCH_MIN_AVERAGE_TURNOVER,
    instrument_rejection_reason, meets_price_floor,
)
from issuer_news import issuer_news_result
from research_asset import is_fund
from supply_flow import number

SLOTS = 2
RESEARCH_LIMIT = 12
MIN_VOLUME = 3.0
MIN_MOVE = .05
KST = ZoneInfo('Asia/Seoul')
SOURCE = 'issuer_surge'
POSITIVE = re.compile(
    r'상용화(?:\s*완료)?|정식\s*출시|공급\s*계약\s*체결|판매\s*계약\s*체결|'
    r'수주\s*(?:성공|확보)|품목\s*허가\s*(?:획득|취득)'
)
NON_EVENTS = re.compile(
    r'계획|추진|예정|기대|가능성|전망|목표|검토|루머|신청|철회|해지|실패|불발|'
    r'미상용화|부인|재조명|부각|\bMOU\b|양해각서', re.I
)
MARKET_RECAP = re.compile(r'^\s*\[(?:특징주|주가|급등주|종목이슈|상한가)\]')
CODE = re.compile(r'[0-9]{6}\.(?:KS|KQ)')
ARTICLE = re.compile(r'https://n\.news\.naver\.com/article/\d{3}/\d{6,20}')
NEWS_BASES = {'source_news_timestamp', 'source_minute_next_minute'}


def ranked_rows(rows, session):
    found = []
    for row in rows:
        symbol = row.get('symbol') or ''
        name = row.get('name') or ''
        v = row.get('indicators') or {}
        if (row.get('market') != 'KR' or not CODE.fullmatch(symbol) or not name
                or is_fund(row) or instrument_rejection_reason(symbol, name, row.get('asset_type', ''))
                or row.get('nonchart_risk') or v.get('data_date') != session or v.get('breakdown')):
            continue
        price, low, volume, ratio, move = (
            number(v.get(key)) for key in ('price', 'low', 'volume', 'volume_ratio', 'return_1d'))
        if (None in (price, low, volume, ratio, move) or not meets_price_floor(symbol, 'KR', price)
                or not 0 < low <= price or volume <= 0 or ratio < MIN_VOLUME or move <= 0
                or (v.get('breakout') is not True and move < MIN_MOVE)):
            continue
        # Low times share volume is a conservative lower bound, not reported total trading value.
        lower_bound = low * volume
        avg = number(v.get('average_turnover_20d'))
        if (avg is None or avg < RESEARCH_MIN_AVERAGE_TURNOVER['KR']
                or lower_bound < MIN_AVERAGE_TURNOVER['KR']):
            continue
        found.append((-ratio, -lower_bound, symbol, row, avg))
    return sorted(found, key=lambda x: x[:3])[:RESEARCH_LIMIT]


def verified_news(articles, name, session, at):
    after = datetime.fromisoformat(session).replace(tzinfo=KST)
    subject = re.compile(r'^\s*(?:\[[^\]]+\]\s*)?' + re.escape(name) + r'(?=\s|[,，:·]|(?:은|는|이|가)\s)')
    for article in articles:
        title = article.get('headline') or ''
        if (not ARTICLE.fullmatch(article.get('url') or '')
                or article.get('availability_basis') not in NEWS_BASES
                or MARKET_RECAP.match(title) or not subject.match(title)
                or not POSITIVE.search(title) or NON_EVENTS.search(title)):
            continue
        try:
            published = datetime.fromisoformat(article.get('available_at') or '')
        except (ValueError, TypeError):
            continue
        if published.utcoffset() is not None and max(after, at - timedelta(hours=96)) <= published <= at:
            return article
    return None


def attach(report, session, at, *, lookup=None):
    prior = opening_symbols(report, session, at)
    result = report['issuer_surge_watch'] = dict(session=session, checked_at=at.isoformat(),
                                              items=[], checked=0, unavailable=0, reused=0)
    if not report.get('full_market_scan'):
        return result
    ranked = ranked_rows(report.get('results') or [], session)
    if lookup is None:
        def lookup(code, name, cutoff):
            return issuer_news_result(code, name, cutoff,
                accept=lambda articles: verified_news(articles, name, session, cutoff))
    with ThreadPoolExecutor(max_workers=4) as pool:
        calls = [None if symbol[:6] in prior else pool.submit(lookup, symbol[:6], row['name'], at)
                 for _, _, symbol, row, _ in ranked]
        for (ratio, lower_bound, symbol, row, avg), call in zip(ranked, calls):
            if call is None:
                result['reused'] += 1
                if len(result['items']) < SLOTS:
                    result['items'].append(prior[symbol[:6]])
                continue
            try:
                reply = call.result()
                if reply.get('status') != 'checked':
                    result['unavailable'] += 1
                    continue
                result['checked'] += 1
                news = verified_news(reply.get('articles') or (), row['name'], session, at)
            except (TypeError, ValueError, AttributeError):
                result['unavailable'] += 1
                continue
            if news and len(result['items']) < SLOTS:
                result['items'].append(dict(symbol=symbol, name=row['name'], source=SOURCE,
                    session=session, volume_ratio=-ratio, previous_turnover_floor=-lower_bound,
                    average_turnover_20d=avg, news=dict(news), buy_eligible=False))
    return result


def opening_symbols(report, session, at):
    watch = report.get('issuer_surge_watch') or {}
    if watch.get('session') != session:
        return {}
    # Reapply the same dated price/risk screen to the saved report before opening subscriptions.
    rows = {symbol: row for _, _, symbol, row, _ in ranked_rows(report.get('results') or [], session)}
    selected = {}
    for item in watch.get('items') or ():
        if item.get('source') != SOURCE or item.get('buy_eligible') is not False or item.get('session') != session:
            continue
        symbol = item.get('symbol')
        row = rows.get(symbol)
        if row and verified_news([item.get('news') or {}], row['name'], session, at):
            selected[symbol[:6]] = item
    return dict(list(selected.items())[:SLOTS])


def lines(watch):
    items = (watch or {}).get('items') or []
    return ['👀 새 호재·거래량 급증 · 관찰용'] + [
        f"• {row['name']} · 거래량 {row['volume_ratio']:.1f}배\n  {row['news']['headline']}"
        for row in items[:SLOTS]
    ] if items else []
