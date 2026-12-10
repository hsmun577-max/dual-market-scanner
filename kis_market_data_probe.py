"""Coverage-only KIS smoke test. No balances, orders, alerts, or raw market data."""
from datetime import datetime, time, timedelta
import json
from zoneinfo import ZoneInfo

from execution_quotes import historical_domestic_slot_volume, read_domestic_book
from kis_daily_prices import completed_session, daily, new_client
from rest_fallback import fresh_quote, overseas_quote
from us_premarket_volume import fetch_slot
from live_quote import session_state


def probe(client, at):
    rows=[]
    for market,symbol,venue in (('KR','005930.KS',None),('KR','^KS11',None),('KR','^KQ11',None),
                                ('US','SPY','AMS'),('US','QQQ','NAS')):
        zone=ZoneInfo('Asia/Seoul' if market=='KR' else 'America/New_York')
        completed=completed_session(symbol,at)
        row=dict(market=market,symbol=symbol,as_of=at.isoformat(),daily_bars=0,daily_fresh=False,
                 matched_slot='not_checked',book='not_checked')
        try:
            frame=daily(symbol,completed-timedelta(days=120),completed,client,venue=venue)
            row['daily_bars']=len(frame)
            row['daily_fresh']=not frame.empty and frame.index[-1].date()==completed
        except (RuntimeError, ValueError, OSError, KeyError, TypeError):
            row['daily_error']=True
        if not symbol.startswith('^'):
            clock=time(9,10) if market=='KR' else time(9,40)
            try:
                start=datetime.combine(completed,clock,tzinfo=zone)
                value=(historical_domestic_slot_volume(client,symbol[:6],start,'KRX') if market=='KR'
                       else fetch_slot(client,'D'+venue+symbol,start,regular=True))
                row['matched_slot']='verified' if value is not None else 'unavailable'
            except (RuntimeError,ValueError,OSError,KeyError,TypeError):
                row['matched_slot']='unavailable'
            state=session_state(market,at)
            if state=='open' or (market=='US' and state=='preopen' and at.astimezone(zone).time()>=time(4)):
                try:
                    quote=(read_domestic_book(client,symbol) if market=='KR'
                           else overseas_quote(client,symbol,venue))
                    row['book']='verified' if fresh_quote(quote,datetime.now(zone)) else 'unavailable'
                except (RuntimeError,ValueError,OSError,KeyError,TypeError):
                    row['book']='unavailable'
            else:
                row['book']='outside_session'
        rows.append(row)
    return rows


if __name__=='__main__':
    client=new_client()
    print(json.dumps(probe(client,datetime.now(ZoneInfo('UTC'))),ensure_ascii=False,indent=2))
