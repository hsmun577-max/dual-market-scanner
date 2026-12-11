"""Retry missing NXT inputs until verified or the 08:50 session closes."""
import asyncio
from datetime import datetime,time,timedelta
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
STEP = timedelta(minutes=5)
WEEK_LOOKBACK = 5
BATCH = 4
SETTLE = timedelta(seconds=3)
RETRY_DELAY = 20


def rolling_window(at):
    local = at.astimezone(KST)
    opening = datetime.combine(local.date(),time(8),KST)
    deadline = datetime.combine(local.date(),time(8,50),KST)
    if not opening+5*STEP < local < deadline:
        return None
    safe = local - SETTLE
    end = safe.replace(minute=safe.minute//5*5,second=0,microsecond=0)
    return (end-5*STEP,end) if end-5*STEP>=opening else None


def retry_targets(symbols, bars, quotes, at, baseline, incomplete=(), skipped=()):
    from rest_fallback import fresh_quote
    from swing_entry import tape_ok, positive
    bad = set(incomplete)
    return [s for s in dict.fromkeys(symbols) if s not in skipped and (
        s in bad or not tape_ok(bars.get(s,{}),at)
        or not fresh_quote(quotes.get(s),at) or not positive(baseline.get(s)))]


class History:
    """Only observations of the same NXT slot are comparable. Skip an unavailable day."""
    def __init__(self):
        self.values={}

    def read(self,symbol,start,client,*,sample=None,days=None):
        from execution_quotes import historical_kr_slot_volume
        from exchange_calendars import get_calendar
        import requests
        sample = sample or historical_kr_slot_volume
        if days is None:
            calendar=get_calendar("XKRX")
            session=start.date().isoformat()
            days=[]
            for _ in range(WEEK_LOOKBACK):
                session=calendar.previous_session(session)
                days.append(session.date())
        good=[]
        for day in days:
            anchor=datetime.combine(day,start.time(),start.tzinfo)
            k=(symbol,anchor)
            if k not in self.values:
                try:
                    v=sample(client,symbol,anchor,venue="NXT",minutes=10)
                except (requests.RequestException,ValueError,RuntimeError,TypeError,KeyError):
                    v=None
                if isinstance(v,(float,int)) and v>0:
                    self.values[k]=float(v)
            if k in self.values:
                good.append(self.values[k])
            # Three matched sessions; a failed fetch does not discard other good dates.
            if len(good)==3:
                break
        return sum(good)/(2*len(good)) if len(good)==3 else None


async def retry(symbols, deadline, read, decide, *, now, pause=asyncio.sleep):
    """Bound concurrency rather than attempts. Schedule incomplete symbols fairly."""
    pending=list(dict.fromkeys(symbols))
    state={s:dict(attempts=0,status="retry_pending") for s in pending}
    while pending and now()<deadline:
        if (window:=rolling_window(now())) is None:
            await pause(min(RETRY_DELAY,max(0,(deadline-now()).total_seconds())))
            continue
        batch,pending=pending[:BATCH],pending[BATCH:]
        results=await asyncio.gather(*(read(s,*window) for s in batch),return_exceptions=True)
        for s, sample in zip(batch,results):
            state[s]["attempts"]+=1
            at=now()
            if at>=deadline:
                state[s]["status"]="session_closed"
                continue
            if isinstance(sample,Exception):
                state[s]["status"]="provider_not_confirmed"
                pending.append(s)
                continue
            try:
                status=await decide(s,sample,at,*window)
            except (ValueError, RuntimeError,TypeError,KeyError,OSError):
                status="recheck_failed"
            state[s]["status"]=status
            if status!="verified":
                pending.append(s)
        if pending and now()<deadline:
            await pause(min(RETRY_DELAY,max(0,(deadline-now()).total_seconds())))
    return state


class RecoveredTape:
    """Never mix peer bars or baselines from different NXT windows."""
    def __init__(self):
        self.windows = {}

    def remember(self, window, symbol, sample):
        self.windows.setdefault(window,{})[symbol] = sample
        for old in list(self.windows):
            if old < window:
                self.windows.pop(old,None)

    def peers(self, window, symbol, pool, at, stream=None):
        from swing_entry import rotation
        tapes, baselines = (dict(stream[0]),dict(stream[1])) if stream else ({},{})
        for code, row in self.windows.get(window, {}).items():
            tapes[code], baselines[code] = row.get("bars",{}), row.get("swing_baseline")
        return rotation(symbol,pool,tapes,baselines,at)
