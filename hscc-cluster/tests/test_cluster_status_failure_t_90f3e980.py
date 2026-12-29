"""Audit finding 4 + 12 (card t_90f3e980) — ``hscc cluster status`` must be honest.

WHAT THE AUDIT MEASURED. With sparkrun failing, ``hscc cluster status`` printed
"no running workloads" and exited 0 — the only verb operators actually run was
the lying one, while siblings ``cluster jobs``/``monitor`` surface an ERROR
panel with rc 1. Root: ``cmd_cluster_status`` discarded ``run_cmd``'s
success/error and parsed the (empty) output as an empty fleet.

Contract pinned here (engine half; the renderers already honour an ``error``
key with a red panel + rc 1 — nothing new is needed there):

  * sparkrun exits nonzero        -> result carries a non-empty ``error``,
    ``success`` False, and empty parsed collections;
  * sparkrun missing entirely     -> same, via run_cmd's FileNotFoundError
    branch;
  * the good case keeps its EXACT shape — workloads/idle_hosts/total_hosts/
    raw_output, NO error key, NO success key. The apps and the API decode this
    dict (hscc-api/routes_cluster.py ``_backing_cluster_status``), so the
    failure case may only ADD keys, never change the success contract;
  * the failure ``error`` text names the real sparkrun stderr, not a generic
    phrase an operator cannot grep for.

And the PATH half (finding 12): every sparkrun argv the engine builds resolves
through ``hscc_daemon.sparkrun_bin`` — the daemon's own resolver — so
``HSCC_SPARKRUN_BIN`` is honoured by the CLI cluster engine too, exactly like
the daemon. Two fake scripts prove it: a failing one (rc 3, stderr text) and
one that records its argv.
"""

import os
import stat

import pytest

import hscc


def _fake_sparkrun(tmp_path, body):
    """An executable fake ``sparkrun`` whose script body is ``body``."""
    p = tmp_path / "sparkrun"
    p.write_text(body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)


@pytest.fixture(autouse=True)
def _reset_resolution():
    """sparkrun_bin caches per-process — never leak a resolution across tests."""
    from hscc_daemon import sparkrun_bin
    sparkrun_bin.reset_cache()
    yield
    sparkrun_bin.reset_cache()


# ── finding 12: HSCC_SPARKRUN_BIN reaches the cluster engine ──────────────

def test_engine_uses_hscc_sparkrun_bin_failing_fake(tmp_path, monkeypatch):
    """A failing fake IS executed by ``cmd_cluster_status`` (override honoured)
    and its failure becomes an error result — the audit repro, closed."""
    fake = _fake_sparkrun(
        tmp_path,
        "#!/bin/sh\necho 'ssh: connect to host timed out' >&2\nexit 3\n")
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", fake)

    result = hscc.cmd_cluster_status()

    assert result.get("error"), \
        "sparkrun's nonzero exit must surface as an error result, not an empty fleet"
    assert "ssh: connect to host timed out" in result["error"]
    assert result.get("success") is False
    assert result["workloads"] == [] and result["idle_hosts"] == []
    assert result["total_hosts"] == 0


def test_engine_uses_hscc_sparkrun_bin_for_good_case(tmp_path, monkeypatch):
    """The good case runs THROUGH the override (argv recorded) and keeps the
    exact legacy success shape: no error key, no success key."""
    marker = tmp_path / "argv.txt"
    fake = _fake_sparkrun(
        tmp_path,
        f"#!/bin/sh\necho \"$@\" > {marker}\n"
        "printf 'Idle hosts (no sparkrun containers):\\n  192.0.2.11\\n\\n"
        "Total: 0 container(s) across 1 host(s)\\n'\n")
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", fake)

    result = hscc.cmd_cluster_status()

    assert "error" not in result and "success" not in result
    assert set(result) == {"workloads", "idle_hosts", "total_hosts", "raw_output"}
    assert result["idle_hosts"] == ["192.0.2.11"]
    assert result["total_hosts"] == 1
    assert marker.read_text().strip() == "status"  # the fake WAS the command


def test_engine_missing_binary_reports_error(tmp_path, monkeypatch):
    """HSCC_SPARKRUN_BIN naming nothing is PROVEN-absent: the verb errors
    WITHOUT exec'ing anything (no bare-sparkrun fallback to a production
    CLI — that fallback was the second half of the finding-12 bug)."""
    missing = str(tmp_path / "no-such-sparkrun")
    assert not os.path.exists(missing)
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", missing)

    result = hscc.cmd_cluster_status()

    assert result.get("error"), "a missing sparkrun must be an error, not an empty fleet"
    assert "HSCC_SPARKRUN_BIN" in result["error"]
    assert result.get("success") is False
    assert result["workloads"] == [] and result["total_hosts"] == 0


# ── the absent text blames only what the operator actually set ────────────

def test_absent_error_text_quiet_about_unset_override(tmp_path, monkeypatch):
    """PR #1189 round 1, blocker 2: with ``HSCC_SPARKRUN_BIN`` UNSET the
    absent message used to end in an empty
    ``(HSCC_SPARKRUN_BIN names an unusable path: )`` — blaming a variable the
    operator never set, on both the unified panel and the standalone
    ``--json`` error field."""
    monkeypatch.delenv("HSCC_SPARKRUN_BIN", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")          # no sparkrun on PATH
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))                # no home candidates
    argv, err = hscc._sparkrun_argv_or_error("status")
    assert argv is None and err is not None
    assert "HSCC_SPARKRUN_BIN" not in err["error"], \
        f"unset posture names the var: {err['error']!r}"
    assert not err["error"].endswith(": )")


def test_absent_error_text_names_the_override_when_set(tmp_path, monkeypatch):
    """The counterpart: a SET-but-unusable override IS named, path included —
    the law that an override pointing at garbage means ABSENT, never a
    silent fall back to production sparkrun."""
    bad = tmp_path / "not-sparkrun"
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", str(bad))
    argv, err = hscc._sparkrun_argv_or_error("status")
    assert argv is None and err is not None
    assert err["error"].endswith(
        f"(HSCC_SPARKRUN_BIN names an unusable path: {bad})")


# ── the sibling verbs stay honest ──────────────────────────────────────────

def test_cmd_jobs_still_propagates_failure(tmp_path, monkeypatch):
    """`cluster jobs` was already honest — pin it so this card cannot regress
    it while it rewrites the status path next to it."""
    fake = _fake_sparkrun(tmp_path,
                          "#!/bin/sh\necho 'boom' >&2\nexit 7\n")
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", fake)

    result = hscc.cmd_jobs()

    assert result.get("success") is False
    assert "boom" in result.get("error", "")


def test_cmd_hosts_total_failure_carries_error(tmp_path, monkeypatch):
    """Finding 13: with BOTH sparkrun reads dead the hosts payload is a
    total-failure payload — it must say so (error key), not print a raw
    failed dict green."""
    fake = _fake_sparkrun(tmp_path,
                          "#!/bin/sh\necho 'offline' >&2\nexit 2\n")
    monkeypatch.setenv("HSCC_SPARKRUN_BIN", fake)

    result = hscc.cmd_hosts()

    assert result.get("error"), "both sparkrun calls failing must be an error payload"
    assert "offline" in result["error"]
    # hosts from cluster.json stay readable — the error is additive.
    assert "hosts" in result and "saved_clusters" in result
