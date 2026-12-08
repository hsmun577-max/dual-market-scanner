from datetime import datetime
from types import SimpleNamespace

import continuation_context as cc
import telegram_symbol_analysis as bot
from theme_sectors import theme_sector_snapshot

AT = datetime.fromisoformat("2026-12-08T16:30:00+09:00")
SYMBOL = "018260.KS"
OLD = "2026-12-08T16:26:00+09:00"
FUTURE = "2026-12-08T16:35:00+09:00"
DAY = "2026-12-08"
CLAIMS = [
    {"headline":"나중 뉴스","source":"뉴스","available_at":FUTURE},
    {"headline":"확인된 소식","source":"뉴스","available_at":OLD},
]
THEME = {"market":"KR","checked_at":OLD,"data_date":DAY,"benchmark_date":DAY,
         "benchmark_aligned":True,"benchmark":"^KS11","benchmark_return_pct":1.,
         "peer_excluded_symbol": SYMBOL,
         "peer_rows":[{"name":"보안","return_pct":4.2,"total":4,"declared":5,"up":3,"data_date":DAY,
                       "symbols":["064400.KS","263860.KQ","053300.KQ","356680.KQ"]}]}
REGIME = {"observed_at":OLD,"sentiment":{"summary":"신중 · 이슈: 검증 안 된 주장","evidence":["VIX"]}}
ANALYST = {"status":"measured","as_of":DAY,"target_price":310000.,"observed_at":OLD,"source":"Naver"}


def test_context_labels_fact_opinion_and_excludes_future():
    row = {"market":"KR","symbol":SYMBOL,"company_analysis":{"filing_status":"checked","news":CLAIMS,
           "filings":[{"form":"동일 날짜 시각 불명","filing_date":DAY,"source":"DART"},
                      {"form":"미래 공시","accepted_at":FUTURE,"source":"SEC"}]}}
    r = cc.collect_context(row, AT, DAY, regime=REGIME, snapshots=[THEME], consensus=ANALYST)
    assert r["market_mood"]["summary"] == "신중"
    assert not r["used_for_model_probability"] and not r["actionable"]
    assert r["filing"] is None and r["filing_clock_unknown"]
    lines = "\n".join(cc.korean_lines(r, str))
    assert "코스피 +1.0%" in lines and "상승 3/4종목" in lines
    assert "확인된 소식" in lines and "나중 뉴스" not in lines
    assert "익일 전망 아님" in lines and "당일 공시 발표 시각 미확인" in lines


def test_stale_theme_and_future_consensus_cannot_support_claim():
    row={"market":"KR","symbol":SYMBOL}
    result = cc.collect_context(row, AT, DAY, regime={**REGIME,"observed_at":FUTURE},
              snapshots=[{**THEME,"data_date":"2026-12-07"}], consensus={**ANALYST,"as_of":"2026-12-09"})
    assert all(result[k] is None for k in ("theme","benchmark","analyst_outlook","market_mood"))


def test_focused_theme_download_excludes_unrelated_symbols():
    seen=[]
    def download(symbols, market):
        seen.extend(symbols)
        return None
    theme_sector_snapshot("KR", AT, with_news=False, downloader=download, focus_symbol=SYMBOL)
    assert SYMBOL in seen and "^KS11" in seen
    assert "005930.KS" not in seen


def test_actual_symbol_reply_pipeline_adds_context_without_creating_signal(monkeypatch):
    monkeypatch.setattr(bot,"lookup",lambda q:[("KR",SYMBOL,"삼성SDS")])
    monkeypatch.setattr(bot,"now_for",lambda m:AT)
    monkeypatch.setattr(bot.live_quote,"session_state",lambda m,a:"closed")
    monkeypatch.setattr(bot.scanner,"sector_flow_snapshot",lambda *_:[])
    monkeypatch.setattr(bot.scanner,"classify_signal",lambda *_a,**_k:{})
    monkeypatch.setattr(bot.scanner,"last_completed_session",lambda *_:AT.date())
    monkeypatch.setattr(bot.kis_intraday,"company_context",lambda *_:({"018260":{
        "price_indicators":{"price":262000,"data_date":DAY},"news":CLAIMS} },[]))
    monkeypatch.setattr(cc,"theme_for_symbol",lambda *_:THEME)
    monkeypatch.setattr(bot.asset_regime,"cached_block",lambda *_:REGIME)
    monkeypatch.setattr(bot,"evidence_for",lambda *_:{})
    monkeypatch.setattr(bot,"share_line",lambda *_:"수급 미확인")
    monkeypatch.setattr(bot,"consensus_for",lambda *_a,**_k:ANALYST)
    monkeypatch.setattr(bot,"attach_candidate_evidence",lambda *_:None)
    monkeypatch.setattr(bot,"build_company_forecast",lambda *_a,**_k:{})
    monkeypatch.setattr(bot,"evaluate_preopen",lambda *_a,**_k:None)
    monkeypatch.setattr(bot,"next_session",lambda *_:"2026-12-09")
    message=bot.analyse("삼성SDS")
    assert "매수 대기" in message and "매수 조건 충족" not in message
    assert all(key in message for key in ("시황:", "전문가:", "테마:", "뉴스:", "공시:"))


def test_focal_gain_cannot_make_down_peers_look_strong(monkeypatch):
    import pandas as pd
    import theme_sectors as ts

    members = [(SYMBOL,"대상"),("064400.KS","다른 종목 1"),("263860.KQ","다른 종목 2")]
    monkeypatch.setattr(ts,"themes_for",lambda *_:[("보안",members)])
    days = pd.bdate_range("2026-10-26",DAY)
    data = {}
    for ticker, move in ((SYMBOL, .08),("064400.KS",-.01),("263860.KQ",0),("^KS11",0)):
        data[(ticker,"Close")] = [10000.]*(len(days)-1)+[10000.*(1+move)]
        data[(ticker,"Volume")] = [100000.]*len(days)
    data=pd.DataFrame(data,index=days)
    snap=ts.theme_sector_snapshot("KR",AT,with_news=False,focus_symbol=SYMBOL,
                                  downloader=lambda *_:data)
    assert snap["rows"][0]["return_pct"]>0
    assert snap["peer_rows"][0]["return_pct"]==-.5
    r=cc.collect_context({"market":"KR","symbol":SYMBOL},AT,DAY,snapshots=[snap])
    line=" ".join(cc.korean_lines(r,str))
    assert "다른 종목 평균 -0.5%" in line and "상승 0/2종목" in line
    assert "시세 2/2종목 확인" in line


def test_broad_and_sparse_aggregates_cannot_claim_peer_confirmation():
    row={"market":"KR","symbol":SYMBOL}
    broad={**THEME,"peer_excluded_symbol":None,"rows":THEME["peer_rows"]}
    assert cc.collect_context(row,AT,DAY,snapshots=[broad])["theme"] is None
    sparse={**THEME,"peer_rows":[{**THEME["peer_rows"][0],"total":1,"declared":5,"up":1}]}
    context=cc.collect_context(row,AT,DAY,snapshots=[sparse])
    text=" ".join(cc.korean_lines(context,str))
    assert "표본 부족" in text and "+4.2%" not in text
