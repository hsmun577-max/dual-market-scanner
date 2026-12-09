from datetime import datetime,timedelta
from zoneinfo import ZoneInfo

from market_timing import adjust,evidence,theme_flow,sessions,eps_revision

AT=datetime(2026,12,10,9,25,tzinfo=ZoneInfo("Asia/Seoul"))


def test_peer_net_buy_uses_exact_five_days_and_widespread_demand():
    days=sessions("KR",AT,5)
    rows={s:[dict(date=d,foreign_qty=40,institution_qty=15,close=100) for d in days] for s in "ABCD"}
    result=theme_flow(rows,"BCD",days,AT)
    assert result["direction"]=="inflow" and result["peers"]==3
    assert result["foreign_5d_estimated_krw"]==60_000 and result["institution_5d_estimated_krw"]==22_500
    rows["B"][-1]["institution_qty"]=None
    assert theme_flow(rows,"BCD",days,AT)["status"]=="unverified"
    for s in "CD":
        for row in rows[s]:
            row["foreign_qty"]=-10; row["institution_qty"]=-10
    assert theme_flow(rows,"ACD",days,AT)["direction"]=="mixed"


def test_stale_macro_mixed_flows_and_missing_fundamentals_do_not_add_confidence():
    day=sessions("KR",AT)[0]
    co=dict(market="KR",domestic_industry_name="자동차",source_symbol="123456.KS")
    v=dict(data_date=day,market_ma20_date=day,market_lag_sessions=0,market_above_ma20=True)
    issuer=dict(basis="per_issuer_foreign_and_institution_net_purchase_quantity_x_close",as_of=day,
                observed_at=(AT-timedelta(hours=1)).isoformat(),status="measured",direction="inflow")
    sector=dict(market="KR",sector_kind="official_industry",data_date=day,exchange="KSP",
                name="자동차",data_as_of=issuer["observed_at"],foreign_net=3,institution_net=-1)
    catalyst=dict(eligible=True,kind="confirmed_contract",observed_at=issuer["observed_at"])
    clean=evidence(co,v,[sector],AT,supply=issuer,catalyst=catalyst)
    assert adjust(1.25,clean,own_demand=True)==1.25
    assert adjust(1.25,clean,own_demand=False)==0
    assert adjust(1.25,dict(clean,market_regime="headwind"),own_demand=True)==0
    assert adjust(1.25,dict(clean,earnings_revision="down"),own_demand=True)==0
    assert adjust(1.25,evidence(co,v,[],AT),own_demand=True)==0
    assert evidence(co,v,[dict(sector,data_as_of=(AT+timedelta(seconds=1)).isoformat())],AT)["industry_flow"]=="unverified"


def test_us_holdings_and_broker_target_are_not_purchase_or_eps_revision():
    at=AT.astimezone(ZoneInfo("America/New_York"))
    day=sessions("US",at)[0]
    co=dict(market="US",target_mean_price=200)
    values=dict(data_date=day,market_ma20_date=day,market_lag_sessions=0,market_above_ma20=True)
    holdings=dict(basis="quarterly_institutional_holding_share",as_of=day,status="measured",
                  observed_at=(at-timedelta(hours=2)).isoformat(),direction="inflow")
    reading=evidence(co,values,[],at,supply=holdings)
    assert reading["issuer_flow"]==reading["earnings_revision"]=="unverified"
    assert adjust(1.25,reading,own_demand=True)==0
    co["eps_revision"]=dict(basis="broker_eps_revision_counts",horizon="+1q",observed_at=holdings["observed_at"],
                            up_7d=3,down_7d=0)
    assert adjust(1.25,evidence(co,values,[],at),own_demand=True)==.75
    co["eps_revision"]["observed_at"]=(at-timedelta(days=2)).isoformat()
    assert evidence(co,values,[],at)["earnings_revision"]=="unverified"
