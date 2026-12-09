import asyncio,json,os
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from industry_flow import Client,BASE
from kis_feed_probe import KST,FEEDS,FEED_URL,parse_records,request_approval,subscription,connect

ny=ZoneInfo("America/New_York")
now=datetime.now(ny)
if now.date().isoformat()!='2026-12-09' or not 4<=now.hour<9:
    raise SystemExit("Probe window expired")
symbols=("DAMSSOXS","DNASSQQQ","DNYSMOD","DNYSOXY","DNASNVDA")
client=Client()
for code in symbols:
    paths=[("new","inquire-asking-price","HHDFS76200100")]
    if code=="DAMSSOXS": paths.insert(0,("old","inquire-asking-price-exp-ccn","HHDFS76200200"))
    for tag,endpoint,tr in paths:
        result={"symbol":code,"path":tag}
        try:
            response=requests.get(BASE+"/uapi/overseas-price/v1/quotations/"+endpoint,
                          headers=dict(client.headers,tr_id=tr),
                          params=dict(AUTH="",EXCD=code[1:4],SYMB=code[4:]),timeout=6)
            result["http"]=response.status_code
            try:
                d=response.json()
                result["broker_ok"]=d.get("rt_cd")=="0"
                result["parts"]={}
                for k in ("output1","output2","output3"):
                    part=d.get(k)
                    if isinstance(part,list):part=part[0] if part else None
                    if isinstance(part,dict):
                        result["parts"][k]={x:part[x] for x in ("rsym","pask1","pbid1","dymd","dhms","xymd","xhms","kymd","khms") if x in part}
            except (ValueError,TypeError,AttributeError): pass
        except requests.RequestException as e:result["error"]=type(e).__name__
        print("REST_OBS="+json.dumps(result),flush=True)
print("PROBE_AT="+datetime.now(ny).isoformat(),flush=True)
async def main():
    approval=request_approval(os.environ["KIS_APP_KEY"],os.environ["KIS_APP_SECRET"])
    quotes={}; trades={}
    async with connect(FEED_URL,open_timeout=12,close_timeout=2) as ws:
        for code in symbols:
            for tr in FEEDS["US"]:
                await ws.send(json.dumps(subscription(approval,tr,code)))
        loop=asyncio.get_running_loop()
        end=loop.time()+35
        while loop.time()<end:
            try:raw=await asyncio.wait_for(ws.recv(decode=True),max(.1,end-loop.time()))
            except TimeoutError:break
            if raw.startswith("{"):
                h=json.loads(raw).get("header",{})
                if h.get("tr_id")=="PINGPONG":await ws.pong(raw.encode())
                continue
            try: recs=parse_records(raw,FEEDS["US"],datetime.now(KST))
            except (TypeError,ValueError):continue
            for r in recs:
                if r["kind"]=="quote" and 0<=r["lag_seconds"]<=10:
                    quotes[r["symbol"]]={k:r[k] for k in ("event_time","received_at","lag_seconds","bid","ask")}
                if r["kind"]=="trade" and 0<=r["lag_seconds"]<=10:
                    trades[r["symbol"]]=r["event_time"]
            if len(quotes)==len(symbols) and len(trades)==len(symbols):break
    print("WS_OBS="+json.dumps(dict(quotes=quotes,trades=trades)),flush=True)
try: asyncio.run(main())
except Exception as exc:print("WS_ERR="+type(exc).__name__,flush=True)
