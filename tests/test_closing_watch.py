from datetime import datetime,timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from closing_watch import KST, completed_rows, daily_reference, evaluate, trade_clock

T = datetime(2026,12,14,15,10,tzinfo=KST)
AT = T + timedelta(seconds=9)


def book(**changes):
    return dict(dict(ask=1053,bid=1052,ask_size=500,bid_size=300,normal=True,
                     event_time=(AT-timedelta(seconds=2)).isoformat(),venue="KRX"),**changes)


def rising():
    return [(1030+i,300,1031+i,1029+i) for i in range(20)]


def assess(rows=None, baselines=(3000,3200,4000), **changes):
    return evaluate(rows if rows is not None else rising(),baselines,
                    **dict(dict(prior=1000,benchmark=0.5,book=book(),as_of=AT),**changes))


def test_close_clock_and_special_session():
    opened = T.replace(hour=9,minute=0)
    closed = T.replace(minute=30)
    assert trade_clock(opened,closed)==(T,T+timedelta(minutes=7))
    assert trade_clock(opened.replace(hour=10),closed) is None


def test_price_volume_context_and_book_all_need_evidence():
    assert assess()["status"]=="observe"
    assert assess(baselines=(3000,))["status"]=="same_clock_baseline_unverified"
    assert assess(baselines=(6000,6100,6200))["status"]=="continuation_conditions_unmet"
    assert assess(benchmark=-1.1)["status"]=="continuation_conditions_unmet"
    assert assess(book=book(normal=False))["status"]=="fresh_book_unverified"
    assert assess(book=book(event_time=(AT-timedelta(seconds=11)).isoformat()))["status"]=="fresh_book_unverified"
    assert assess(book=book(event_time=(AT+timedelta(seconds=1)).isoformat()))["status"]=="fresh_book_unverified"
    assert assess(book=book(ask=1060,bid=1059))["status"]=="quote_outside_range"
    assert assess(prior=940)["status"]=="trend_or_gain_limit"
    assert assess(rows=rising()[:19])["status"]=="minutes_unverified"


def test_late_or_previous_day_minutes_never_enter_signal():
    def stamped(at, price=1000):
        return dict(stck_bsop_date=at.strftime("%Y%m%d"),stck_cntg_hour=at.strftime("%H%M%S"),
                    stck_prpr=price,cntg_vol=100,stck_hgpr=price+1,stck_lwpr=price-1)
    rows = [stamped(T-timedelta(minutes=i)) for i in range(1,21)]
    irrelevant = [stamped(T,9999), stamped(T+timedelta(minutes=20),9999),
                  stamped(T-timedelta(days=1,minutes=1),9999)]
    assert len(completed_rows({"output2":rows+irrelevant},T))==20
    assert max(r[0] for r in completed_rows({"output2":rows+irrelevant},T))==1000
    assert not completed_rows({"output2":rows[:19]+irrelevant},T)
    assert not completed_rows({"output2":rows+[stamped(T-timedelta(minutes=1),9999)]},T)


def test_trade_value_requires_all_twenty_completed_krx_sessions():
    expected=[(T.date()-timedelta(days=i)).strftime("%Y%m%d") for i in range(20,0,-1)]
    rows=[dict(stck_bsop_date=day,stck_clpr="1000",acml_tr_pbmn="4000000000") for day in expected]
    client=SimpleNamespace(get_body=Mock(return_value={"output2":rows}))
    assert daily_reference(client,"123456",expected)==(1000,4_000_000_000)
    client.get_body.return_value={"output2":rows[:-1]}
    assert daily_reference(client,"123456",expected) is None


def test_entrypoint_with_kis_responses_and_dated_reference(monkeypatch,tmp_path):
    import closing_watch, execution_quotes, industry_flow, swing_entry

    wall=[T-timedelta(minutes=5)]
    def wait(seconds):
        wall[0]+=timedelta(seconds=seconds)
    def get_body(_path, tr, params):
        if tr=="FHPST01710000":
            return {"output":[{"mksc_shrn_iscd":"123456"},{"mksc_shrn_iscd":"999999"}]}
        assert tr=="FHKST03010200" or tr=="FHKST01010200"
        if tr=="FHKST03010200":
            assert params["FID_INPUT_HOUR_1"]=="151000"
            return {"output2":[dict(stck_bsop_date=T.strftime("%Y%m%d"),
                stck_cntg_hour=(T-timedelta(minutes=20-i)).strftime("%H%M%S"),
                stck_prpr=px,cntg_vol=vol,stck_hgpr=hi,stck_lwpr=lo)
                for i,(px,vol,hi,lo) in enumerate(rising())]}
        return {"output1":dict(new_mkop_cls_code="20",aspr_acpt_hour="151004",
                    askp1="1051",bidp1="1050",askp_rsqn1="500",bidp_rsqn1="300"),
                "output2":dict(vi_cls_code="N")}
    client=SimpleNamespace(get_body=get_body,price=lambda _index:{"bstp_nmix_prdy_ctrt":"0.5"})
    monkeypatch.setattr(industry_flow,"Client",lambda:client)
    pool={"123456":{"symbol":"123456.KS","price":123456}}
    monkeypatch.setattr(swing_entry,"universe",lambda path,day,at:pool if day=="2026-12-11" else {})
    monkeypatch.setattr(closing_watch,"daily_reference",
                        lambda c,code,days:(1000,4_000_000_000) if len(days)==20 else None)
    monkeypatch.setattr(execution_quotes,"historical_kr_slot_volume",lambda *a,**kw:3000)
    result=closing_watch.run(tmp_path/"latest.json",clock=lambda:wall[0],wait=wait)
    assert result["status"]=="evaluated" and result["counts"]=={"observe":1}
    assert result["selected"]==1 and result["ranked"]==2
    assert not result["order_sent"] and not result["telegram_sent"]
    wall[0]=T+timedelta(minutes=7)
    assert closing_watch.run(tmp_path/"latest.json",clock=lambda:wall[0],wait=wait)["status"]=="outside_window"
