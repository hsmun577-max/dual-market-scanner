import os,json,math,time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta,time as clock
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import exchange_calendars
import requests
from industry_flow import Client
from us_market_watch import fetch,subscriptions
from us_premarket_volume import fetch_slot
from rest_fallback import overseas_bars,overseas_quote

ny=ZoneInfo("America/New_York")
now=datetime.now(ny)
if now.date().isoformat()!="2026-12-09" or not clock(4)<=now.time()<clock(9,25):
    raise SystemExit("Requested scan window expired")
client=Client()
class Session:
    def post(self,*a,**kw):
        return SimpleNamespace(raise_for_status=lambda:None,
            json=lambda:{"access_token":client.headers["authorization"].split(" ",1)[1]})
    get=staticmethod(requests.get)
ranks,coverage=fetch(os.environ["KIS_APP_KEY"],os.environ["KIS_APP_SECRET"],now,request_session=Session())
codes=subscriptions(ranks)
by={r.symbol:r for r in ranks}
end=datetime.now(ny).replace(second=0,microsecond=0)
end=end-timedelta(minutes=end.minute%5)
start=max(end-timedelta(minutes=25),datetime.combine(end.date(),clock(4),ny))
cal=exchange_calendars.get_calendar("XNYS")
session=end.date()
days=[]
for i in range(4):
    session=cal.previous_session(session).date()
    days.append(session)
slot=end-timedelta(minutes=5)
mutex=Lock()
def pace():
    with mutex: time.sleep(.19)
def checked(fn,*args,**kw):
    pace()
    try:return fn(*args,**kw)
    except (requests.RequestException,RuntimeError,ValueError,TypeError,KeyError):return None
print("RANK_READY="+json.dumps(dict(asof=now.isoformat(),scanned=len(ranks),assigned=codes,coverage=coverage["venues"])),flush=True)
def assess(code):
    ticker,ex=code[4:],code[1:4]
    r=by[ticker]
    tape=checked(overseas_bars,client,ticker,start,end,ex) or {}
    quote=checked(overseas_quote,client,ticker,ex)
    vol=checked(fetch_slot,client,code,slot)
    hist=[v for day in days if (v:=checked(fetch_slot,client,code,datetime.combine(day,slot.time(),ny))) is not None] if vol else []
    bars=[tape[k] for k in sorted(tape)]
    rr=round(vol/(sum(hist)/len(hist)),2) if vol and len(hist)>=3 and sum(hist)>0 else None
    return dict(symbol=ticker,venue=ex,rank_gain_pct=r.gain,rank_turnover=r.amount,
      bar_count=len(bars),recent_last=bars[-1]["close"] if bars else None,
      last_trade_time=bars[-1]["last"] if bars else None, window_return_pct=round(100*(bars[-1]["close"]/bars[0]["open"]-1),2) if bars else None,
      recent_vol_ratio=rr,matched_sessions=len(hist),quote_snapshot=quote is not None,
      quote_spread_pct=quote.get("spread_pct") if quote else None)
with ThreadPoolExecutor(max_workers=4) as pool: rows=list(pool.map(assess,codes))
report=dict(asof=end.isoformat(),queried_at=datetime.now(ny).isoformat(),rank_scope=coverage["scanned"],
            rank_status=coverage["status"],venues=coverage["venues"],symbol_count=len(codes),rows=rows,
            confirmed_buys=None,buy_status="observation_only_no_exchange_timestamped_bid_ask_or_exact_trade_value")
Path("us-rescan-summary.json").write_text(json.dumps(report))
print("US_CURRENT_RESCAN="+json.dumps(report),flush=True)
