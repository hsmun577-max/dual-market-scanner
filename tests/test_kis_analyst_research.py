from datetime import datetime,timedelta,timezone
from unittest.mock import Mock
import kis_analyst_research as r

AT=datetime(2026,12,24,6,tzinfo=timezone.utc)
CODE="005380"


def payload(eps="500"):
    return {"output1":{"sht_cd":CODE},
            "output3":[{"data1":"EPS(원)","data2":"100","data3":"200","data4":eps,"data5":"600"}],
            "output4":[{"dt":x} for x in ("202412","202512","202612E","202712E")]}


def test_projection_periods_require_explicit_estimated_marker_and_no_unknown_alignment():
    result=r.estimate(payload(),CODE,AT)
    assert result["forecasts"]==[{"period":"202612","eps":500},{"period":"202712","eps":600}]
    wrong=payload();wrong["output4"].insert(1,{"dt":"UNKNOWN"})
    assert r.estimate(wrong,CODE,AT)["status"]=="schema_or_period_unverified"
    assert r.estimate(payload(),"000660",AT)["status"]=="schema_or_period_unverified"
    wrong=payload();wrong["output3"][0]["data1"]="PER"
    assert r.estimate(wrong,CODE,AT)["forecasts"]==[]


def test_real_revision_needs_same_period_two_different_dates_and_preserves_loss_sign():
    old=r.estimate(payload("400"),CODE,AT-timedelta(days=1))
    new=r.estimate(payload("500"),CODE,AT)
    assert r.revisions(new,old)[0]["change_pct"]==25
    assert r.revisions(new,r.estimate(payload("400"),CODE,AT-timedelta(hours=1)))==[]
    assert r.revisions(new,r.estimate(payload("400"),CODE,AT+timedelta(days=1)))==[]
    negative=r.estimate(payload("-100"),CODE,AT-timedelta(days=1))
    assert r.revisions(new,negative)[0]["direction"]=="up"
    assert r.revisions(new,negative)[0]["change_pct"] is None


def test_opinion_is_not_eps_revision_and_future_rows_excluded():
    raw={"output":[dict(stck_bsop_date="20261223",hts_goal_prc="360,000",invt_opnn="매수",rgbf_invt_opnn="매수"),
                   dict(stck_bsop_date="20261225",hts_goal_prc="500000",invt_opnn="매수")]}
    result=r.opinions(raw,AT)
    assert len(result["items"])==1 and result["items"][0]["target"]==360000
    assert "not_eps_revisions" in result["basis"]


def report():
    indi=dict(data_date="2026-12-23",price=10000,volume=1_000_000,volume_ratio=1,
              ma20=9800,ma60=9900,return_5d=.02,return_20d=.03,relative_strength=.01,
              average_turnover_20d=6e9)
    return {"results":[dict(symbol=CODE+".KS",name="종목",market="KR",asset_type="stock",indicators=indi)],
            "trigger_broker_research":{CODE:[{"wdt":"20261223","tit":"제목만으로 판정하지 않음"}]}}


def test_collect_preserves_dated_snapshots_without_a_buy_signal_and_uses_official_endpoints():
    previous=r.estimate(payload("400"),CODE,AT-timedelta(days=1))
    archive={"kis_analyst_research":{"history":{CODE:[previous]}}}
    get=Mock(side_effect=[payload(),{"output":[]}])
    out=r.collect(report(),"2026-12-23",AT,[archive],get=get,load_client=lambda:object(),
                  now=lambda:AT,clock=lambda:0)
    assert out["attempted"]==out["requested"]==1
    assert get.call_args_list[0].args[1:]==(r.ESTIMATE,"HHKST668300C0",{"SHT_CD":CODE})
    assert get.call_args_list[1].args[1:3]==(r.OPINION,"FHKST663300C0")
    assert out["reads"][CODE]["eps_changes"][0]["change_pct"]==25
    assert out["status"]=="research_only" and "buy_signal" not in out
    assert len(out["history"][CODE])==2


def test_bad_source_and_unavailable_data_do_not_make_a_signal_or_fake_read():
    old=r.estimate(payload("400"),CODE,AT-timedelta(days=1))
    archive={"kis_analyst_research":{"history":{CODE:[old]}}}
    out=r.collect(report(),"2026-12-23",AT,[archive],load_client=lambda:object(),get=lambda *a,**k:{},
                  now=lambda:AT,clock=lambda:0)
    assert out["reads"][CODE]["estimate"]["status"]=="provider_unavailable"
    assert "eps_changes" not in out["reads"][CODE] and out["history"][CODE]==[old]
    r0=report();r0["results"][0]["indicators"]["average_turnover_20d"]=3_999_999_999
    assert r.shortlist(r0,"2026-12-23",AT)==[]


def test_dynamic_research_quota_rotates_without_a_fixed_symbol_list():
    src=report()
    original=src["results"][0]
    src["results"]=[dict(original,symbol=f"{x:06d}.KS") for x in range(100,130)]
    src["trigger_broker_research"]={f"{x:06d}":[{"wdt":"20261223"}] for x in range(100,130)}
    first=r.shortlist(src,"2026-12-23",AT)
    for row in src["results"]:
        row["indicators"]=dict(row["indicators"],data_date="2026-12-24")
    second=r.shortlist(src,"2026-12-24",AT)
    assert len(first)==len(set(first))==len(second)==12
    assert first[:8]==second[:8] and first[8:]!=second[8:]


def test_early_compression_without_broker_title_is_still_eligible_for_kis_research():
    src=report()
    src["trigger_broker_research"]={}
    src["results"][0]["indicators"].update(swing_base={"kind":"compression"},obv_rising=True)
    assert r.shortlist(src,"2026-12-23",AT)==[CODE]
