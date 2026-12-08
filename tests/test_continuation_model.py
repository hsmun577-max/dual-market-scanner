import numpy as np
import pandas as pd

from continuation_model import FEATURES, assess_close, build_examples, fit_validate, _measure


def prices(n=55):
    days=pd.date_range("2025-01-02", periods=n, freq="B")
    p=np.linspace(20000., 20500., n)
    data=pd.DataFrame(dict(open=p,high=p*1.01,low=p*.99,close=p,volume=500000.),index=days)
    return days,data


def test_label_uses_next_regular_session_close_not_next_high_or_later_close():
    days,bars=prices()
    d,t=days[-3:-1]
    p=bars.loc[days[-4],"close"]*1.10
    bars.loc[d,["open","high","low","close"]]=[p-200,p+200,p-500,p]
    bars.loc[t,["open","high","low","close"]]=[p,p*1.11,p*.99,p*1.02]
    found=build_examples(bars,bars,days,symbol="018260.KS",cutoff=days[-1]).loc[d]
    assert found.label == 0 and found.touched == 1 and found.label_date == t
    missing=build_examples(bars.drop(t),bars,days,symbol="018260.KS",cutoff=days[-1]).loc[d]
    assert pd.isna(missing.label)


def test_row_after_cutoff_cannot_enter_features_or_labels():
    days,bars=prices()
    d=days[-2]
    p=bars.loc[days[-3],"close"]*1.08
    bars.loc[d,["open","high","low","close"]]=[p-100,p+100,p-500,p]
    row=build_examples(bars,bars,days,symbol="018260.KS",cutoff=d).loc[d]
    assert .07999 < row.gain < .08001
    assert pd.isna(row.label) and pd.isna(row.label_date)


def test_constant_ranking_counts_ties_and_returns_base_precision():
    report=_measure(np.array([0,0,1,1]),np.full(4,.5),.5)
    assert report["average_precision"]==.5
    assert report["top_decile_sample"]==4


def test_dates_separated_and_model_is_shadow_only():
    rng=np.random.default_rng(13)
    n=1600
    days=pd.date_range("2024-01-01",periods=n//8,freq="B").repeat(8)
    x=rng.normal(size=(n,len(FEATURES)))
    data=pd.DataFrame(x,columns=FEATURES,index=days)
    data["symbol"]="000660.KS"
    data["label_date"]=days+pd.offsets.BDay()
    data["label"]=(x[:,0]+rng.normal(size=n)*.5>1).astype(float)
    result=fit_validate(data)
    assert result["status"]=="shadow_pass" and not result["actionable"]
    assert result["holdout"]["brier"] < result["holdout"]["constant_brier"]
    assert result["partitions"]["calibration"]["last"] < result["partitions"]["holdout"]["first"]
    d=days[-1]+pd.offsets.BDay()
    row=data.iloc[-1].copy()
    row.name=d
    assert assess_close(result,row,session=d)["probability_display"] is False
    assert assess_close(result,row,session=d+pd.offsets.BDay()) is None
    assert assess_close(dict(result,status="failed_validation"),row,session=d) is None
