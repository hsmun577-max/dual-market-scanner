import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from theme_rotation import load_context, score_delta, stage_kr_rotation

KST = ZoneInfo("Asia/Seoul")
AT = datetime(2026,12,10,13,50,tzinfo=KST)
PREVIOUS = "2026-12-09"


def report(session=PREVIOUS, checked="2026-12-10T07:12:00+09:00", **kwargs):
    return {"theme_sectors": [{"market":"KR","theme_rotation":{
        "market":"KR", "status":"checked", "session":session, "checked_at":checked,
        "rows":[{"next_theme":"전장"}], "by_symbol":{"123456.KS":{
            "market":"KR","session":session,"checked_at":checked,"side":"incoming"
        }}}}], **kwargs}


def write(path, data):
    path.write_text(json.dumps(data),encoding="utf-8")
    return path


def test_intraday_report_keeps_fresh_research_and_reads_only_completed_rotation(tmp_path):
    latest=write(tmp_path/"latest.json",{"theme_sectors":[{"market":"KR","intraday":True}],
        "timing_company_evidence":{"KR":{"new":{"issuer_flow":{"status":"measured"}}}},
        "sectors":[{"market":"KR","data_date":PREVIOUS,"sector_kind":"official_industry","label":"latest"}]})
    previous=write(tmp_path/"source.json",report(timing_company_evidence={"KR":{"old":{}}},
                                               results=[{"symbol":"private-fixture"}]))
    fallback=tmp_path/"kr-rotation.json"
    assert stage_kr_rotation(previous,fallback,AT)
    compact=json.loads(fallback.read_text())
    assert set(compact)=={"theme_sectors"}
    assert "private-fixture" not in fallback.read_text()
    rotation=load_context(latest,"KR",PREVIOUS,fallback_path=fallback,at=AT)
    assert rotation["restore_source"]=="previous_session_archive"
    assert set(rotation["issuer_research"])=={"new"}
    assert rotation["official_industry"][0]["label"]=="latest"
    symbol=rotation["by_symbol"]["123456.KS"]
    good=dict(data_date=PREVIOUS,relative_strength=2.0,volume_ratio=1.4)
    assert score_delta(symbol,good,"KR",AT)==1.25
    assert score_delta(symbol,dict(good,volume_ratio=.5),"KR",AT)==0.0
    assert score_delta(symbol,good,"KR",AT,fund=True)==0.0


@pytest.mark.parametrize("session,checked",[
    ("2026-12-08","2026-12-09T07:12:00+09:00"),
    ("2026-12-09","2026-12-10T14:00:00+09:00"),
    ("2026-12-09","2026-12-09T12:00:00+09:00"),
    ("2026-12-09","2026-12-10T07:12:00"),
])
def test_stale_premarked_or_future_context_is_never_loaded(tmp_path,session,checked):
    p=write(tmp_path/"source.json",report(session,checked))
    assert not stage_kr_rotation(p,tmp_path/"stage",AT)
    result=load_context(tmp_path/"absent","KR",PREVIOUS,fallback_path=p,at=AT)
    assert "restore_source" not in result and "by_symbol" not in result


def test_verified_empty_latest_is_not_overwritten_by_older_candidates(tmp_path):
    fresh=report(checked="2026-12-10T10:00:00+09:00")
    fresh["theme_sectors"][0]["theme_rotation"].update(rows=[],by_symbol={})
    latest=write(tmp_path/"latest",fresh)
    old=write(tmp_path/"old",report())
    result=load_context(latest,"KR",PREVIOUS,fallback_path=old,at=AT)
    assert result["restore_source"]=="latest_full_scan" and result["by_symbol"]=={}
