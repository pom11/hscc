"""AUDIT t_4ceebcce repro — solo-entry id key drift between sparkrun 0.4.2 and hscc readers.

The 0.4.2 ``ClusterStatusResult.to_dict()`` emits solo entries keyed
``workload_id`` (runtime source core/cluster_manager.py:601, fork rename
bba61557 "Rename the workload identifier to workload_id on the public API").
Two hscc readers once read the pre-rename ``cluster_id`` and lost the solo
id — both are now ported (the fix commits that deleted the markers here);
these repros are the regression gate for that port:

  * health._workloads_from_cluster_status  (health.py:629) -> was container "?"
  * launch_guard.live_vllm_on_host         (launch_guard.py:160) -> was cluster_id None

The payloads below are literal dicts shaped EXACTLY as 0.4.2 emits them
(checked key-by-key against the runtime source), so no sparkrun code runs.

SAFETY (AUDIT directive 12:5x): an autouse stub makes ``subprocess.Popen`` /
``subprocess.run`` abort the test if ever called — no argv can reach a real
binary from this file, and the absence of any call is the assertion.
"""

import subprocess

import pytest

from hscc_daemon import health
from hscc_daemon import launch_guard as lg

H = "192.0.2.11"
CID = "abc123def456"


@pytest.fixture(autouse=True)
def _no_real_spawn(monkeypatch):
    def _forbidden(*a, **k):
        raise AssertionError(
            f"audit repro must never spawn: {a[:1] or k}")
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    monkeypatch.setattr(subprocess, "run", _forbidden)


def _solo_042(recipe="~/recipes/embed-vllm.yaml"):
    """One solo_entries element EXACTLY as sparkrun 0.4.2 to_dict() emits."""
    return {
        "workload_id": CID,                       # <-- 0.4.2 spelling
        "meta": {"recipe": recipe, "port": 8010},
        "host": H,
        "status": "Up 2 hours",
        "image": "vllm:latest",
    }


def _status(solo):
    return {"groups": {}, "solo_entries": [solo], "idle_hosts": [],
            "preparing_hosts": [], "pending_ops": [], "errors": {},
            "total_containers": 1, "host_count": 1}


# AUDIT t_4ceebcce: each repro asserted the CORRECT behaviour and carried a
# per-finding xfail(strict=True) marker while the readers below still read
# the pre-rename 'cluster_id'. The fix pass ported both consumers
# (health.py, launch_guard.py — dual-read like node_pause_exec.py:184) and
# deleted the markers, so these repros now assert green and a regression
# re-breaks them red.


def test_workloads_carries_solo_id():
    """F1: the fleet-view workload must carry the 0.4.2 solo id."""
    w = health._workloads_from_cluster_status(_status(_solo_042()))
    assert len(w) == 1
    assert w[0]["container"] == CID, (
        f"expected the 0.4.2 workload_id to surface as 'container', got "
        f"{w[0]['container']!r} — health.py:629 reads the pre-rename "
        f"'cluster_id' key")


def test_workloads_name_without_recipe_carries_id():
    """F1b: no recipe meta => name is '<cid> (host)', not '? (host)'."""
    solo = _solo_042()
    solo["meta"] = {"port": 8010}
    w = health._workloads_from_cluster_status(_status(solo))
    assert w[0]["name"] == f"{CID} ({H})"


def test_launch_guard_foreign_carries_solo_id():
    """F2: the A2 refusal detail must name the foreign solo workload."""
    found = lg.live_vllm_on_host(_status(_solo_042()), H)
    assert len(found) == 1, "guard must SEE the vLLM solo on the host (port key is fine)"
    assert found[0]["cluster_id"] == CID, (
        f"refusal would report cluster_id={found[0]['cluster_id']!r} — "
        f"launch_guard.py:160 reads the pre-rename 'cluster_id' key")
