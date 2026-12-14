from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from kis_intraday import required_context_ready
from nxt_resubscribe import RecoveredTape
from profile_universe import restore_index
from swing_entry import reserve_candidates


@pytest.mark.parametrize("response", [SimpleNamespace(returncode=1),
                                    SimpleNamespace(returncode=0, stdout="not-json")])
def test_optional_issuer_index_does_not_prevent_price_restore(response):
    with patch("subprocess.run", return_value=response), patch("profile_universe.restore_prices") as prices:
        assert restore_index() == 0
    prices.assert_called_once()


def test_swing_candidate_survives_a_full_legacy_list_without_evicting_protected_names():
    old = [f"OLD{i}" for i in range(18)]
    new = {"NEW": {"catalyst": False,"setup": {"kind":"compression"},"turnover": 6e9},
           "NO_SETUP": {"catalyst":False,"setup": {},"turnover": 9e9}}
    remaining, added = reserve_candidates(new, old, protected=[old[-1]])
    assert remaining == old[:-2] + [old[-1], "NEW"]
    assert added == ["NEW"]
    assert reserve_candidates(new, old, protected=old) == (old, [])


def test_recovered_nxt_peer_path_never_uses_a_different_time_slot():
    now = datetime(2026,12,14,0,0,tzinfo=timezone.utc)
    first = (now, now+timedelta(minutes=25))
    second = tuple(t+timedelta(minutes=5) for t in first)
    cache = RecoveredTape()
    cache.remember(first, "A", {"bars": {0: {"volume": 10}}, "swing_baseline": 2})
    with patch("swing_entry.rotation", return_value={}) as rotation:
        cache.peers(second, "B", {}, now)
        assert rotation.call_args.args[2:4] == ({}, {})
        cache.peers(first, "B", {}, now)
        assert rotation.call_args.args[2:4] == ({"A": {0: {"volume": 10}}}, {"A": 2})


def test_detects_context_arriving_before_decision_not_after_decision():
    now = datetime(2026,12,14,0,0,tzinfo=timezone.utc)
    evidence = [{"kind":"market", "market":"KRX", "available_at":(now-timedelta(minutes=1)).isoformat()},
                {"kind":"event", "market":"KRX", "available_at":(now+timedelta(minutes=1)).isoformat()}]
    assert not required_context_ready(evidence,"KRX",now)
    assert required_context_ready(evidence,"KRX",now+timedelta(minutes=2))
    assert not required_context_ready(evidence,"NXT",now+timedelta(minutes=2))


def test_preopen_schedule_pairs_share_market_lock_and_skips_are_recorded(tmp_path, monkeypatch):
    from preopen_delivery import skip_delivery
    import json
    w = yaml.load(Path(".github/workflows/preopen-delivery.yml").read_text(), Loader=yaml.BaseLoader)
    assert len(w["on"]["schedule"]) == 8
    kr = [entry["cron"] for entry in w["on"]["schedule"] if not entry.get("timezone")]
    assert kr == ["40 19 * * 0-4", "17 20 * * 0-4", "40 20 * * 0-4", "19 21 * * 0-4"]
    assert all(cron in w["concurrency"]["group"] for cron in kr)
    assert "57 6" not in w["concurrency"]["group"]
    assert w["concurrency"]["cancel-in-progress"] == "false"
    monkeypatch.chdir(tmp_path)
    skip_delivery("NXT", datetime.now(timezone.utc), "missed_delivery_window")
    result = json.loads(Path("preopen-delivery.json").read_text())
    assert not result["sent"] and result["reason"] == "missed_delivery_window"
