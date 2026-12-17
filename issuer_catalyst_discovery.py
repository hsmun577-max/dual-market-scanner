"""Find published issuer catalysts before reading technical or company scores."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import os
import re
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import requests

FEEDS = {
    'thebionews': ('KR', 'https://www.thebionews.net/rss/allArticle.xml'),
    'biotimes': ('KR', 'https://www.biotimes.co.kr/rss/allArticle.xml'),
    'globenewswire': ('US', 'https://www.globenewswire.com/RssFeed/orgclass/1/feedTitle/GlobeNewswire%20-%20Public%20Companies'),
}
DART_LIST = 'https://opendart.fss.or.kr/api/list.json'
RESEARCH_SLOTS = 6
FILING_RESEARCH_SLOTS = 4
FILING_OPEN_SLOTS = 2
FILING_SOURCE = 'official_filing_observation'
BUYBACK_DECISION = re.compile(r'^(?:주요사항보고서[（(])?자기주식취득결정[）)]?$')
EARNINGS_RELEASE = re.compile(r'연결재무제표기준영업[（(]잠정[）)]실적|영업[（(]잠정[）)]실적[（(]공정공시')

KST = ZoneInfo('Asia/Seoul')
FAVORABLE = re.compile(
    r'공급계약\s*체결|판매계약\s*체결|수주\s*(?:성공|확보)|'
    r'기술\s*이전.{0,18}(?:계약|체결)|기술수출.{0,14}(?:계약|체결)|'
    r'(?:국가신약개발사업|정부과제|국책과제).{0,40}선정|'
    r'(?:FDA|식약처).{0,25}(?:품목허가|임상.{0,8}승인)|'
    r'단일판매[·ㆍ・]?공급계약체결|'
    r'\b(?:awarded .{0,35}contract|(?:signs|announces) .{0,35}(?:licensing|supply) agreement|'
    r'FDA (?:approval|approves)|raises (?:its )?(?:full.year )?(?:revenue )?guidance)\b', re.I)
ADVERSE = re.compile(r'미선정|미승인|불허|정정|해지|철회|실패|루머|신청|추진|기대|'
                     r'\b(?:terminat\w*|withdraw\w*|denied|seeks|application)\b', re.I)
US_LISTING = re.compile(r'\b(?:NASDAQ|NYSE(?:\s+(?:American|Arca))?)\s*:\s*([A-Z][A-Z0-9.\-]{0,9})\b', re.I)
KR_SUBJECT = re.compile(r'^\s*(?:\[[^\]]+\]\s*)?([^\s,，:·“”"\']+)')
PARTICLES = ('에서', '으로', '은', '는', '이', '가', '의', '을', '를')


def eligible_headline(title):
    return bool(FAVORABLE.search(title) and not ADVERSE.search(title))


def _by_unique_key(rows, key):
    indexed = {}
    for row in rows:
        value = key(row)
        if value:
            indexed[value] = row if value not in indexed else None
    return indexed


def read_rss(source, market, url, rows, at):
    response = requests.get(url, timeout=6)
    response.raise_for_status()
    root = ElementTree.fromstring(response.content)
    kr_names = _by_unique_key(rows, lambda row: (row.get('name') or '').strip())
    us_symbols = _by_unique_key(rows, lambda row: row['symbol'].upper().replace('.', '-'))
    events = []
    for item in root.findall('./channel/item'):
        title = (item.findtext('title') or '').strip()
        link = (item.findtext('link') or '').strip()
        if not eligible_headline(title) or not link.startswith('https://'):
            continue
        try:
            published = parsedate_to_datetime(item.findtext('pubDate'))
        except (ValueError, TypeError, OverflowError):
            continue
        if published.utcoffset() is None or not at - timedelta(days=5) <= published <= at:
            continue
        if market == 'KR':
            subject = KR_SUBJECT.match(title)
            if not subject:
                continue
            name = subject[1]
            row = kr_names.get(name)
            if name not in kr_names:
                row = next((kr_names[name[:-len(particle)]] for particle in PARTICLES
                            if name.endswith(particle) and name[:-len(particle)] in kr_names), None)
        else:
            mentions = {match.upper().replace('.', '-') for match in US_LISTING.findall(
                title + ' ' + (item.findtext('description') or ''))}
            row = us_symbols.get(mentions.pop()) if len(mentions) == 1 else None
        if row:
            events.append(dict(symbol=row['symbol'], name=row.get('name'), market=market,
                               headline=title, url=link, source=source, available_at=published.isoformat()))
    return events, 'ok'


def filing_kind(title):
    compact = re.sub(r'\s+', '', title)
    if ADVERSE.search(compact):
        return None
    if BUYBACK_DECISION.fullmatch(compact):
        return 'buyback'
    if EARNINGS_RELEASE.search(compact):
        return 'earnings'
    return None


def filing_window(at):
    import exchange_calendars
    day = at.astimezone(KST).date()
    calendar = exchange_calendars.get_calendar('XKRX')
    session = calendar.date_to_session(day.isoformat(), direction='previous')
    return calendar.session_offset(session, -5).date(), day


def read_dart(corp_class, rows, at, api_key, major=False):
    indexed = _by_unique_key(rows, lambda row: row['symbol'].split('.')[0])
    start, end = filing_window(at)
    events = []
    for page in range(1, 7):
        response = requests.get(DART_LIST, params=dict(
            crtfc_key=api_key, bgn_de=start.strftime('%Y%m%d'),
            end_de=end.strftime('%Y%m%d'), corp_cls=corp_class, page_count=100, page_no=page,
            **({'pblntf_detail_ty': 'B001'} if major else {})), timeout=6)
        response.raise_for_status()
        payload = response.json()
        if payload.get('status') == '013':
            return events, 'ok'
        if payload.get('status') != '000':
            return events, 'unavailable'
        for item in payload.get('list', ()):
            title = item.get('report_nm') or ''
            row = indexed.get(item.get('stock_code'))
            receipt = item.get('rcept_no') or ''
            receipt_date = item.get('rcept_dt') or ''
            kind = filing_kind(title)
            if (not row or not re.fullmatch(r'\d{14}', receipt)
                    or receipt[:8] != receipt_date
                    or not start.strftime('%Y%m%d') <= receipt_date <= end.strftime('%Y%m%d')
                    or (not kind and (major or not eligible_headline(title)
                                      or receipt_date < (end - timedelta(days=4)).strftime('%Y%m%d')))):
                continue
            # The list has a receipt date only. This live observation has no
            # historical publication timestamp and must never be used in replay.
            events.append(dict(symbol=row['symbol'], name=row.get('name'), market='KR',
                               headline=title, url='https://dart.fss.or.kr/dsaf001/main.do?rcpNo=' + receipt,
                               source='dart', available_at=datetime.now(timezone.utc).isoformat(),
                               receipt_date=receipt_date, filing_kind=kind,
                               timestamp_basis='observed_during_live_scan'))
        if page >= int(payload['total_page']):
            return events, 'ok'
    return events, 'page_limit'


def discover(rows, at):
    from research_asset import is_fund
    universes = {market: [row for row in rows if row.get('market') == market and not is_fund(row)]
                 for market in ('KR', 'US')}
    events, coverage = [], {}
    with ThreadPoolExecutor(max_workers=5) as executor:
        pending = {source: executor.submit(read_rss, source, market, url, universes[market], at)
                   for source, (market, url) in FEEDS.items() if universes[market]}
        if universes['KR']:
            api_key = os.getenv('DART_API_KEY', '').strip()
            if api_key:
                for corp_class in ('Y', 'K'):
                    pending['dart_' + corp_class] = executor.submit(
                        read_dart, corp_class, universes['KR'], at, api_key)
                    pending['dart_major_' + corp_class] = executor.submit(
                        read_dart, corp_class, universes['KR'], at, api_key, True)
            else:
                coverage['dart'] = 'missing_key'
        for source, task in pending.items():
            try:
                found, coverage[source] = task.result()
                events.extend(found)
            except (requests.RequestException, ValueError, TypeError, KeyError, ElementTree.ParseError):
                coverage[source] = 'unavailable'
    unique = {}
    for event in sorted(events, key=lambda event: (
            event['source'] != 'dart',
            -(int(event.get('receipt_date') or '0') if event['source'] == 'dart' else
              datetime.fromisoformat(event['available_at']).timestamp()),
            event['symbol'], event['headline'])):
        unique.setdefault((event['market'], event['symbol'], event.get('filing_kind')), event)
    # A date-only DART row can keep its existing research priority, but must not
    # overwrite a publisher-timed article for the same issuer in the overnight lane.
    timed = {}
    for event in events:
        if event['source'] in FEEDS:
            timed.setdefault((event['market'], event['symbol'], event['url']), event)
    return {'items': list(unique.values()), 'timed_news': list(timed.values()),
            'coverage': coverage, 'complete_news_coverage': False}


def merge_candidates(selected, pool, events, market):
    from advance_policy import eligible_for_advance_research
    selected_by_symbol = {row['symbol']: row for row in selected}
    pool_by_symbol = {row['symbol']: row for row in pool}
    reserved = filing_reserved = 0
    for event in events:
        if event['market'] != market:
            continue
        symbol = event['symbol']
        row = selected_by_symbol.get(symbol)
        if event.get('filing_kind'):
            row = row if row is not None else pool_by_symbol.get(symbol)
            if (row is None or row.get('official_filing_watch')
                    or filing_reserved >= FILING_RESEARCH_SLOTS
                    or not eligible_for_advance_research(row, market)):
                continue
            selected_by_symbol[symbol] = row
            row['official_filing_watch'] = event
            row.setdefault('discovery_tracks', []).append('official_filing')
            filing_reserved += 1
            continue
        if row is None:
            row = pool_by_symbol.get(symbol)
            if row is None or reserved >= RESEARCH_SLOTS or not eligible_for_advance_research(row, market):
                continue
            selected_by_symbol[symbol] = row
            reserved += 1
        tracks = row.setdefault('discovery_tracks', [])
        if 'issuer_catalyst' not in tracks:
            tracks.append('issuer_catalyst')
        row['issuer_catalyst_watch'] = event
    return list(selected_by_symbol.values())


def format_block(discovery, market):
    items = [event for event in discovery.get('items', ())
             if not event.get('filing_kind') and (not market or event['market'] == market)]
    return ['🔎 호재 독립 감시 · 최종 검토 전', *[
        f"  {event.get('name') or event['symbol']} · {event['headline']}" for event in items[:4]
    ]] if items else []


def filing_watch_lines(rows):
    picked = [row for row in rows if row.get('official_filing_watch') and not row.get('nonchart_risk')]
    if not picked:
        return []
    lines = ['📄 주요 공시 · 관찰용']
    for row in picked[:FILING_RESEARCH_SLOTS]:
        event = row['official_filing_watch']
        day = event['receipt_date']
        label = {'buyback': '자사주 취득 결정', 'earnings': '잠정실적 공시'}[event['filing_kind']]
        lines.append(f"• {row.get('name') or row['symbol']} · {day[4:6]}/{day[6:8]} {label}")
    return lines


def opening_filing_watch(rows, at):
    from catalyst_policy import stamp
    start, end = filing_window(at)
    selected = {}
    for row in rows:
        event = row.get('official_filing_watch') or {}
        known = stamp(event.get('available_at'))
        if (event.get('source') != 'dart' or event.get('symbol') != row.get('symbol')
                or not filing_kind(event.get('headline') or '') or not known or known > at
                or not re.fullmatch(r'https://dart\.fss\.or\.kr/dsaf001/main\.do\?rcpNo=\d{14}',
                                    event.get('url') or '')
                or not start.strftime('%Y%m%d') <= (event.get('receipt_date') or '') <= end.strftime('%Y%m%d')
                or row.get('nonchart_risk')):
            continue
        code = row['symbol'].split('.')[0]
        selected[code] = dict(symbol=row['symbol'], name=row.get('name') or code,
                              source=FILING_SOURCE, buy_eligible=False)
        if len(selected) >= FILING_OPEN_SLOTS:
            break
    return selected
