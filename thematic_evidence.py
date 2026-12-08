"""Point-in-time business-to-theme evidence; headlines never establish membership."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import unicodedata
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import requests

from research_asset import is_fund
from supply_flow import number

DART = 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo='
CACHE = Path('reports/theme-business-cache.json')
KST = ZoneInfo('Asia/Seoul')
MAX_AGE = timedelta(days=210)
LIMIT = 12
SIZE = 8_000_000
STOCK = re.compile(r'\d{6}\.(?:KS|KQ)')
PERIODIC = re.compile(r'^(?:\[(?:기재|첨부)정정\]\s*)?(?:분기|반기|사업)보고서(?:\s*\(|$)')
RECEIPT = re.compile(r'\d{14}')

# Match narrow product terms, not generic words such as GPU, 국방, AI or 배터리.
TERMS = {
    '보안·사이버보안': r'양자\s*내성\s*암호|사이버\s*보안|엔드포인트\s*보안|침입방지시스템|제로\s*트러스트|\bPQC\b',
    'AI 소프트웨어': r'생성형\s*(?:AI|인공지능)\s*(?:플랫폼|솔루션|서비스)|기업용\s*AI\s*(?:플랫폼|솔루션)',
    '휴머노이드·로봇·액추에이터': r'휴머노이드\s*로봇|산업용\s*로봇|협동\s*로봇|로봇\s*(?:통합관제|액추에이터)',
    'HBM·메모리 반도체': r'\bHBM\b|고대역폭\s*메모리|\bDRAM\b|낸드\s*플래시',
    '반도체 장비·소재': r'반도체\s*(?:증착장비|식각장비|노광장비|공정소재|세정장비)',
    'FC-BGA·PCB·기판': r'\bFC[- ]?BGA\b|반도체\s*패키지\s*기판|인쇄회로기판',
    'AI서버·데이터센터 부품': r'서버용\s*(?:전원장치|냉각장치)|데이터\s*센터용\s*(?:냉각설비|전원장치|액체냉각)',
    '전력기기·변압기': r'초고압\s*변압기|배전용\s*변압기|전력용\s*변압기',
    '원전·SMR': r'소형\s*모듈\s*원자로|원전용\s*(?:주기기|증기발생기)',
    '2차전지·전고체': r'이차전지용\s*(?:양극재|음극재)|이차전지\s*(?:셀|분리막)|전고체\s*(?:배터리|전해질)',
    '조선·LNG': r'\bLNG\s*(?:운반선|추진선|연료공급시스템)',
    '우주항공·위성': r'위성용\s*(?:안테나|탑재체|통신단말)|소형\s*위성\s*시스템',
    '화장품·K뷰티': r'화장품\s*(?:제조|브랜드|\bODM\b|\bOEM\b)',
}
TERMS = {name: re.compile(key, re.I) for name, key in TERMS.items()}
SUBJECT = re.compile(r'(?:당사|당사의|당\s*회사|우리\s*회사|회사는|저희는)')
ACTION = re.compile(
    r'(?:제조|생산|판매|공급|제공)(?:을|를)?\s*(?:합니다|하다|하고|하는|하며|하였|했|해\s*왔|중)'
    r'|서비스를\s*운영(?:합니다|하고|하며)|정식\s*출시(?:했|하였|했습니다)|상용화(?:했|하였|를 완료)')
EXCLUDE = re.compile(r'경쟁사|타사|고객사(?:는|가)|시장\s*전망|산업\s*전망|향후|검토|검증\s*중|'
                     r'예정|계획|기대|연구\s*중|개발\s*중|내부\s*(?:도입|사용)|'
                     r'미판매|미공급|중단|철회|수입\s*사용|공급받|제공받|생산하지|판매하지|'
                     r'사용하고|구매|수요처|파트너사(?:는|가)|양해각서|\bMOU\b', re.I)


def _normalize(text):
    return ' '.join(unicodedata.normalize('NFKC', text).split())


class ProductText(HTMLParser):
    """Read only business overview / products sections from the issuer XML."""
    blocks = {'p', 'para', 'tu', 'td', 'te', 'li', 'title', 'subtitle'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.fragments, self.parts = [], []
        self.active = False
        self.heading = False

    def handle_starttag(self, tag, attrs):
        if tag in self.blocks:
            self._flush()
        if tag in {'title', 'subtitle'}:
            self.heading = True

    def handle_endtag(self, tag):
        if tag in self.blocks:
            self._flush()
        if tag in {'title', 'subtitle'}:
            self.heading = False

    def handle_data(self, data):
        if self.active or self.heading:
            self.parts.append(data)

    def _flush(self):
        paragraph = _normalize(' '.join(self.parts))
        self.parts.clear()
        if self.heading and paragraph:
            compact = re.sub(r'\s+', '', paragraph)
            self.active = bool(re.fullmatch(
                r'(?:[0-9IV]+[.．)]?)?(?:사업의개요|주요제품및서비스)(?:에관한사항)?', compact))
        elif self.active and paragraph:
            self.fragments.append(paragraph)


def document_links(xml, issuer):
    try:
        raw = xml.decode('utf-8-sig')
    except UnicodeDecodeError:
        raw = xml.decode('cp949', errors='replace')
    parser = ProductText()
    parser.feed(raw)
    parser.close()
    if not parser.fragments:
        raise ValueError('No recognized products or business section')
    verified = {}
    issuer = re.sub(r'^(?:주식회사|\(주\))\s*', '', issuer)
    owner = re.compile(rf'(?<![가-힣A-Za-z0-9]){re.escape(issuer)}(?:은|는|이|가)\s') if issuer else None
    for paragraph in parser.fragments:
        for sentence in re.split(r'(?<=[.!?])\s+|[;\n]', paragraph):
            if (len(sentence) > 550 or EXCLUDE.search(sentence)
                    or not (SUBJECT.search(sentence) or (owner and owner.search(sentence)))):
                continue
            for theme, rule in TERMS.items():
                hit = rule.search(sentence)
                if hit and ACTION.search(sentence[max(0, hit.start()-18):hit.end()+75]):
                    verified.setdefault(theme, hit.group(0))
    return verified


def _date(receipt):
    return datetime.strptime(receipt[:8], '%Y%m%d').date()


def _receipts(row, at):
    found = []
    for filing in (row.get('company_analysis') or {}).get('filings') or ():
        if filing.get('source') != 'DART' or not PERIODIC.match(filing.get('form') or ''):
            continue
        link = filing.get('url') or ''
        receipt = link[len(DART):] if link.startswith(DART) else ''
        if not RECEIPT.fullmatch(receipt):
            continue
        try:
            age = at.astimezone(KST).date() - _date(receipt)
        except ValueError:
            continue
        if timedelta(days=1) <= age <= MAX_AGE:
            found.append(receipt)
    return sorted(set(found), reverse=True)


def download(receipt, key):
    # Fixed regulator URL, bounded archive; no redirects and no extraction to disk.
    with requests.get('https://opendart.fss.or.kr/api/document.xml',
                      params={'crtfc_key': key, 'rcept_no': receipt}, timeout=(4, 5),
                      stream=True, allow_redirects=False) as res:
        if res.status_code != 200:
            raise ValueError('DART document unavailable')
        data = BytesIO()
        for part in res.iter_content(65536):
            data.write(part)
            if data.tell() > SIZE:
                raise ValueError('DART package too large')
    with ZipFile(data) as archive:
        docs = [f for f in archive.infolist()
                if Path(f.filename).name.casefold() == receipt + '.xml'
                and 0 < f.file_size <= 12_000_000]
        if len(docs) != 1:
            raise ValueError('DART filing XML unavailable')
        return archive.read(docs[0])


def valid(records, at):
    result = []
    for record in records or ():
        receipt = record.get('receipt') or ''
        if (not STOCK.fullmatch(record.get('symbol') or '') or record.get('theme') not in TERMS
                or record.get('source') != 'DART 사업보고서'
                or not RECEIPT.fullmatch(receipt) or record.get('url') != DART + receipt):
            continue
        try:
            age = at.astimezone(KST).date() - _date(receipt)
        except ValueError:
            continue
        if timedelta(days=1) <= age <= MAX_AGE:
            result.append(record)
    return result


def _cache_state(path):
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def from_cache(at, path=CACHE):
    return valid(_cache_state(path).get('verified'), at)


def collect(report, at, *, lookup=None, persist=False):
    """Reuse eligible links, research up to LIMIT already issuer-resolved KR stocks."""
    state = _cache_state(CACHE) if persist else (report.get('business_theme_links') or {})
    base = valid(state.get('verified'), at)
    index = {(r['symbol'], r['theme']): r for r in base}
    read_log = {symbol: receipt for symbol, receipt in (state.get('read_receipts') or {}).items()
                if STOCK.fullmatch(symbol) and RECEIPT.fullmatch(receipt)}
    checked_receipts = {(r['symbol'], r['receipt']) for r in base} | set(read_log.items())
    keys = set()
    ranked = []
    mention = {}
    key = os.getenv('DART_API_KEY', '').strip()
    for row in report.get('results') or ():
        symbol = row.get('symbol') or ''
        if row.get('market') != 'KR' or not STOCK.fullmatch(symbol) or is_fund(row):
            continue
        keys.add(symbol)
        company = row.get('company_analysis') or {}
        if company.get('source_symbol') != symbol:
            continue
        name = row.get('name') or symbol
        for article in company.get('news') or ():
            headline = article.get('headline') or ''
            published = article.get('available_at')
            try:
                when = datetime.fromisoformat(published)
                if not at - timedelta(days=4) <= when <= at:
                    continue
            except (ValueError, TypeError):
                continue
            if not any(alias and alias in headline for alias in {name, *(company.get('entity_aliases') or ())}):
                continue
            for theme, regex in TERMS.items():
                if regex.search(headline):
                    mention.setdefault((symbol, theme), dict(symbol=symbol, name=name, theme=theme))
        receipts = _receipts(row, at)
        if receipts and (symbol, receipts[0]) not in checked_receipts:
            indicators = row.get('indicators') or {}
            ranked.append((-(number(indicators.get('volume_ratio')) or 0),
                           -(number(indicators.get('average_turnover_20d')) or 0),
                           symbol, name, receipts[0]))
    available = lookup is not None or bool(key)
    selected = sorted(ranked)[:LIMIT] if available else []
    succeeded = unavailable = 0

    def read(receipt, name):
        return document_links((lookup or (lambda r: download(r, key)))(receipt), name)

    if selected:
        with ThreadPoolExecutor(max_workers=6) as executor:
            work = [executor.submit(read, receipt, name) for _, _, _, name, receipt in selected]
            for (_, _, symbol, name, receipt), future in zip(selected, work):
                try:
                    links = future.result()
                except Exception:
                    unavailable += 1
                    continue
                succeeded += 1
                read_log[symbol] = receipt
                # A newer readable periodic report supersedes earlier matches for that issuer.
                for match in [m for m in index if m[0] == symbol]:
                    index.pop(match)
                for theme, term in links.items():
                    index[(symbol, theme)] = dict(symbol=symbol, name=name, theme=theme, matched_term=term,
                                                 receipt=receipt, url=DART + receipt, source='DART 사업보고서')
    all_verified = sorted(index.values(), key=lambda r: (r['receipt'], r['symbol'], r['theme']), reverse=True)
    if persist and succeeded:
        CACHE.parent.mkdir(exist_ok=True, parents=True)
        tmp = CACHE.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(verified=all_verified[:600], read_receipts=dict(
            sorted(read_log.items(), key=lambda entry:entry[1], reverse=True)[:600])),
            ensure_ascii=False), encoding='utf-8')
        tmp.replace(CACHE)
    report['business_theme_links'] = dict(
        verified=[r for r in all_verified if r['symbol'] in keys],
        news_only=[m for k, m in sorted(mention.items()) if k not in index][:12],
        eligible_documents=len(ranked), requested=len(selected), checked=succeeded,
        unavailable=unavailable, read_receipts={k:v for k,v in read_log.items() if k in keys}, scope='analyzed_domestic_issuers', provider_configured=available)
    return report['business_theme_links']


def render(block):
    if not block:
        return []
    result = []
    verified = block.get('verified') or []
    news = block.get('news_only') or []
    if verified:
        result.append('📌 공시로 확인한 사업 테마')
        result.extend(f"• {r['name']} · {r['theme']}" for r in verified[:4])
    if news:
        result.append('🔎 기사 언급만 확인 · 관찰')
        result.extend(f"• {r['name']} · {r['theme']}" for r in news[:2])
    if not verified and block.get('requested') and not block.get('checked'):
        result.append('공시 기반 테마 연결: 원문 확인 불가')
    return result
