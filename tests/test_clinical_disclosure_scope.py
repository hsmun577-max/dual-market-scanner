"""Neutral result titles must not promote a security as a positive filing."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from nonchart_evidence import classify, disclosure_evidence


@pytest.mark.parametrize("title", [
    "코오롱티슈진(주) 투자판단 관련 주요경영사항(임상시험 결과)(TGC 12301 Study 탑라인 데이터 )",
    "갑사 임상 3상 결과 발표",
    "갑사 Clinical Trial Topline Data",
])
def test_unverified_clinical_outcomes_are_not_positive(title):
    verdict = classify(title)
    assert verdict["bucket"] == "other"
    assert verdict["label"] == "임상 결과 방향 미확인"


@pytest.mark.parametrize("title", [
    "갑사 임상 3상 주요 평가변수 미충족",
    "갑사 임상시험 결과: 1차 평가변수를 충족하지 못함",
    "갑사 Clinical Trial Topline: Did Not Meet Primary Endpoint",
    "갑사 임상시험 승인 거절",
])
def test_explicit_clinical_failure_marks_a_risk(title):
    assert classify(title) == dict(bucket="risk", kind="clinical_failure", label="임상 실패·중단")


def test_before_financing_disclosure_kolon_result_cannot_become_buy_catalyst():
    kst = ZoneInfo("Asia/Seoul")
    scan_at = datetime(2026, 12, 9, 10, 30, tzinfo=kst)
    filings = [
        dict(title="코오롱티슈진(주) 투자판단 관련 주요경영사항(임상시험 결과)(TGC 12301 Study 탑라인 데이터 )",
             published_at=datetime(2026, 12, 7, 17, 24, 53, tzinfo=kst), disclosure_id=216845684),
        dict(title="코오롱티슈진(주) 유상증자결정(제3자배정)",
             published_at=datetime(2026, 12, 9, 10, 41, 47, tzinfo=kst), disclosure_id=218888626),
    ]
    before = disclosure_evidence(
        "950160", scan_at, start=datetime(2026, 12, 4, tzinfo=kst), fetch=lambda *args: filings)
    after = disclosure_evidence(
        "950160", datetime(2026, 12, 9, 10, 45, tzinfo=kst),
        start=datetime(2026, 12, 4, tzinfo=kst), fetch=lambda *args: filings)
    assert before["other_count"] == 1
    assert before["catalysts"] == before["risks"] == []
    assert after["catalysts"] == []
    assert [risk["kind"] for risk in after["risks"]] == ["dilution"]


def test_clinical_approval_is_still_a_catalyst():
    assert classify("(주)갑 제3상 임상 3상 승인")["bucket"] == "catalyst"
    assert classify("(주)갑 품목허가 획득")["bucket"] == "catalyst"
