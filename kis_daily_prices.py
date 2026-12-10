"""Point-in-time, read-only KIS daily OHLCV. No alternate price provider."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Lock
from time import monotonic, sleep
import re
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from exchange_calendars import get_calendar

from industry_flow import Client, number
from us_market_watch import KIS_VENUE

KR_INDEX = {'^KS11': '0001', '^KQ11': '1001'}
KR_VENUES = ('.KS', '.KQ')
US_VENUES = ('NAS', 'NYS', 'AMS')
COLUMNS = ['Open', 'High', 'Low', 'Close', 'Volume']
_DURATION = {'5d': 5, '10d': 10, '1mo': 31, '3mo': 95, '2mo': 64, '6mo': 190, '1y': 370, '2y': 735}
_thread_lock = Lock()
_next_request = 0.0
_client_lock = Lock()


def new_client():
    with _client_lock:
        return Client()


def _get(client, endpoint, tr, params):
    global _next_request
    with _thread_lock:
        delay = max(0, _next_request-monotonic())
        sleep(delay)
        _next_request = monotonic()+0.125
    try:
        body = client.get_body(endpoint,tr,params)
    except (requests.RequestException, ValueError):
        return []
    rows = (body or {}).get('output2')
    return rows if isinstance(rows, list) else []


def _parse(rows, day_key, keys, start, end):
    result = {}
    for row in rows:
        if not isinstance(row,dict):
            continue
        try:
            day = datetime.strptime(row[day_key], '%Y%m%d').date()
        except (ValueError, TypeError, KeyError):
            continue
        vals = [number(row.get(k)) for k in keys]
        if (start<=day<=end and None not in vals and min(vals[:4])>0 and vals[4]>=0
                and vals[2]<=min(vals[0], vals[3])<=max(vals[0], vals[3])<=vals[1]):
            result.setdefault(day, vals)
    return result


def daily(symbol, start, end, client, *, adjusted=False, venue=None):
    """Require exact dates and never fill missing closes from a different provider."""
    domestic = symbol.endswith(KR_VENUES) or symbol in KR_INDEX
    if not domestic and (not re.fullmatch(r'[A-Z][A-Z0-9.-]{0,8}',symbol)
                         or (venue and venue not in US_VENUES)):
        return pd.DataFrame(columns=COLUMNS)
    gathered = {}
    cursor=end
    # Provider pages are capped. Check that each page actually moves backward.
    for _ in range(min(10, max(2,(end-start).days//85+2))):
        if cursor < start:
            break
        stamp = cursor.strftime('%Y%m%d')
        if domestic:
            index = symbol in KR_INDEX
            data = _get(client,
                '/uapi/domestic-stock/v1/quotations/'+(
                    'inquire-daily-indexchartprice' if index else 'inquire-daily-itemchartprice'),
                'FHKUP03500100' if index else 'FHKST03010100',
                {**dict(FID_COND_MRKT_DIV_CODE='U' if index else 'J', FID_INPUT_ISCD=KR_INDEX.get(symbol,symbol[:6]),
                    FID_INPUT_DATE_1=start.strftime('%Y%m%d'), FID_INPUT_DATE_2=stamp, FID_PERIOD_DIV_CODE='D'),
                 **({} if index else dict(FID_ORG_ADJ_PRC='0' if adjusted else '1'))})
            keys = ('bstp_nmix_oprc','bstp_nmix_hgpr','bstp_nmix_lwpr','bstp_nmix_prpr','acml_vol') if index else (
                'stck_oprc','stck_hgpr','stck_lwpr','stck_clpr','acml_vol')
            out=_parse(data,'stck_bsop_date',keys,start,cursor)
        else:
            venues = [venue or KIS_VENUE[symbol]] if venue or symbol in KIS_VENUE else US_VENUES
            out = {}
            for verified_venue in venues:
                data=_get(client,'/uapi/overseas-price/v1/quotations/dailyprice','HHDFS76240000',
                          dict(AUTH='',EXCD=verified_venue,SYMB=symbol,GUBN='0',BYMD=stamp,MODP='1' if adjusted else '0'))
                found=_parse(data,'xymd',('open','high','low','clos','tvol'),start,cursor)
                if found:
                    out = found
                    venue = verified_venue  # maintain the routed listing over all pages
                    break
        if not out:
            break
        gathered.update(out)
        cursor=min(out)-timedelta(days=1)
    frame=pd.DataFrame.from_dict(gathered,orient='index',columns=COLUMNS)
    frame.index=pd.DatetimeIndex(frame.index)
    return frame.sort_index()


def completed_session(symbol, at):
    kr=symbol.endswith(KR_VENUES) or symbol in KR_INDEX
    zone=ZoneInfo('Asia/Seoul' if kr else 'America/New_York')
    cal=get_calendar('XKRX' if kr else 'XNYS')
    session=cal.date_to_session(at.astimezone(zone).date().isoformat(),direction='previous')
    if cal.session_close(session).to_pydatetime()>at:
        session=cal.previous_session(session)
    return session.date()


def download(tickers, *, client=None, at=None, **options):
    if options.get('interval','1d') != '1d':
        return None  # Fail closed for a path not yet migrated to KIS bars.
    symbols=list(dict.fromkeys([tickers] if isinstance(tickers,str) else tickers))
    if not symbols:
        return None
    client=client or new_client()
    at=at or datetime.now(ZoneInfo('UTC'))
    def one(symbol):
        end=completed_session(symbol,at)
        if options.get('end'):
            end=min(end,pd.Timestamp(options['end']).date()-timedelta(days=1))
        start=(pd.Timestamp(options['start']).date() if options.get('start') else
               end-timedelta(days=_DURATION.get(options.get('period'),370)))
        return symbol,daily(symbol,start,end,client,adjusted=options.get('auto_adjust',False))
    with ThreadPoolExecutor(max_workers=min(6,len(symbols))) as pool:
        frames={s:f for s,f in pool.map(one,symbols) if not f.empty}
    if not frames:
        return None
    if isinstance(tickers,str) and not options.get('multi_level_index'):
        return frames.get(tickers)
    return pd.concat(frames,axis=1)
