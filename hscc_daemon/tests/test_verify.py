"""Tests for hscc_daemon.verify — each check's ok and fail paths plus run_all."""

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
import yaml

# Canonical hscc-commands payload every synthetic-fleet test plants (both the
# repo stub and the installed plugin use the same bytes, so a content-addressed
# plugin_payload comparison passes).
_CANON_PLUGIN = ('register("workers-up")\n'
                 'register("cluster-restart")\n'
                 'register("template")\n')


# run_all() emits one row per check; these are the row NAMES the suite
# guarantees are present. This roster — not a bare len(...) count — is the
# assertion of record for run_all's row coverage. A bare integer pinned the
# count in FOUR places across two files (three here, one in
# test_verify_state_schema.py) and every new check added to run_all had to
# hunt down and bump all of them; the combined stamp for PRs #152+#154+#155+
# #156 caught exactly that class of collision (this branch added
# deployed_vs_released while #147 had landed a second count pin on main).
#
# Adding a check to run_all: add its row name HERE if you want it covered by
# _hermetic_new_checks_overrides stubs, and write its own behaviour tests.
# The presence-assertion below does NOT break on new rows — it breaks only
# when an expected row vanishes, is duplicated, or loses its shape, which is
# the GAP-F-1 failure class these tests were written for (one crashing check
# took the whole table down with it).
EXPECTED_RUN_ALL_ROWS = (
    "plugins",
    "multiplex",
    "daemon_streams",
    "proxy",
    "proxy_router_settings",
    "config_wiring",
    "profile_endpoints",
    "provider_routing",
    "declaration_agreement",
    "api_routes",
    "chat_roundtrip",
    "plugin_payload",
    "deployed_vs_released",  # GAP-E-2
    "project_chat_ready",
    "autodown_interlock",    # GAP-F-6 (#161)
    "dispatcher_self_heal",  # GAP-F-7 (#161)
    "waker_panes",           # W4 (t_8da156b4)
    "proxy_watchdog",        # W4 (t_8da156b4)
    "proxy_tcc",             # t_15be1560
    "drift_heal_loop",       # W4 (t_8da156b4)
    "unreleased_commits",    # W4 (t_8da156b4)
)


def assert_run_all_rows(result):
    """Assert run_all returned every expected check row, exactly once, each
    with the {name, ok, detail} contract. Returns the row-name list.

    Presence + uniqueness + shape, NOT a bare count: robust to a future check
    joining run_all (the author adds it to the roster and writes its tests),
    still catches a dropped/renamed/duplicated row or a malformed row — the
    ways run_all has actually broken.
    """
    checks = result["checks"]
    names = [c["name"] for c in checks]
    missing = [n for n in EXPECTED_RUN_ALL_ROWS if names.count(n) == 0]
    assert not missing, f"run_all dropped expected row(s) {missing}; got {names}"
    dupes = sorted({n for n in names if names.count(n) > 1})
    assert not dupes, f"run_all emitted duplicate row(s) {dupes}: {names}"
    for c in checks:
        assert "name" in c and "ok" in c and "detail" in c, \
            f"row violates the name/ok/detail contract: {c}"
    return names


def _hermetic_new_checks_overrides(tmp_path, healthy=True):
    """Hermetic overrides for the api_routes / chat_roundtrip / plugin_payload
    checks added to hscc verify.

    Without these, run_all() reaches REAL external state: api_route_sweep.py
    against the live API, a real chat round-trip to a served model, and the
    real repo + real ~/.hermes/plugins install. The three checks introduced in
    this task must therefore be pinned to tmp-only state so the run_all suite
    stays hermetic. ``healthy`` selects a passing vs a failing stub.

    Returns override keys consumed by run_all's param matching: ``script`` and
    ``python`` (api_routes), ``probe`` (chat_roundtrip), ``repo_root`` and
    ``names`` (plugin_payload), ``proxy_config``/``litellm_config``
    (proxy_router_settings).
    """
    # api_routes — point at a tiny stub script that exits 0 (healthy) or 1.
    sweep = tmp_path / "scripts" / "api_route_sweep.py"
    sweep.parent.mkdir(parents=True, exist_ok=True)
    sweep.write_text("import sys\n" + ("sys.exit(0)\n" if healthy else "sys.exit(1)\n"))

    # chat_roundtrip — fake probe returning (or withholding) generated text.
    def _ok_probe(node, port, timeout=None, max_tokens=None):
        return {"ok": True, "text": "ok", "status": 200}

    def _bad_probe(node, port, timeout=None, max_tokens=None):
        return {"ok": False, "error": "no text", "status": None}

    # plugin_payload — hermetic repo root whose hscc-commands payload matches
    # the installed plugin bytes planted next to it.
    repo_hscc = tmp_path / "repo" / "hscc-commands"
    repo_hscc.mkdir(parents=True)
    (repo_hscc / "__init__.py").write_text(_CANON_PLUGIN)

    # project_chat_ready — hermetic registry so the check's registry_path is
    # never the live ~/.flightdeck. All four run_all tests pass
    # profiles_dir=tmp_path/"profiles", so plant the alpha-orch profile + its
    # titled session there — the chat check then reads the SAME profiles dir
    # those tests already target, and can't collide with the explicit
    # ``profiles_dir=`` kwarg (which the other checks need too).
    registry = tmp_path / "registry.yaml"
    registry.write_text("projects:\n- name: alpha\n  repo: /tmp/alpha\n")
    prof_dir = tmp_path / "profiles" / "alpha-orch"
    prof_dir.mkdir(parents=True, exist_ok=True)
    _make_state_db_with_session(prof_dir / "state.db", "alpha")

    # provider_routing — hermetic applied-template state: a NON-uniform
    # template, for which direct node endpoints are legitimate and the check
    # skips (ok True). Without a planted state the check would be UNVERIFIED
    # (ok None) and the run_all-ok assertion would (correctly) go red; the
    # uniform_pool fail/pass paths are covered by TestCheckProviderRouting.
    applied = tmp_path / "applied_template.json"
    applied.write_text(json.dumps({"template": "fake", "uniform_pool": False}))

    # proxy_router_settings — hermetic proxy.yaml + litellm_config.yaml pair,
    # deliberately CONSISTENT (the check then passes). Without these the new
    # check would read the operator's live ~/.config/sparkrun + ~/.cache/
    # sparkrun, and every run_all test would inherit whatever the live proxy
    # happens to be configured with.
    proxy_yaml = tmp_path / "proxy.yaml"
    proxy_yaml.write_text(
        "aliases: {}\nrouter_settings:\n  routing_strategy: simple-shuffle\n")
    litellm_yaml = tmp_path / "litellm_config.yaml"
    litellm_yaml.write_text(
        "model_list: []\nlitellm_settings:\n  drop_params: true\n"
        "router_settings:\n  routing_strategy: simple-shuffle\n")

    # deployed_vs_released (GAP-E-2) — hermetic fake RELEASED payload (a mini
    # keg): its DEFAULT_PAYLOAD manifest plus a hscc-commands payload identical
    # to the deployed bytes planted above, so the healthy fixture reports
    # clean. Without these the check would resolve the operator's real brew
    # keg and diff it against the real ~/.hermes/plugins — every run_all test
    # would inherit whatever drift the live deploy happens to carry.
    keg = tmp_path / "keg"
    (keg / "hscc-bootstrap").mkdir(parents=True)
    (keg / "hscc-bootstrap" / "install_payload.py").write_text(
        "DEFAULT_PAYLOAD = ['hscc-commands']\n")
    (keg / "VERSION").write_text("9.9.9\n")
    (keg / "hscc-commands").mkdir()
    (keg / "hscc-commands" / "__init__.py").write_text(_CANON_PLUGIN)

    # declaration_agreement (spec §6, C3) — the hermetic applied state above is
    # NON-uniform with no `declarations` record, so all four legs resolve to
    # "not applicable / no expectation" (ok True) without reading the live
    # proxy pair or the network. The balancer_module pointer keeps leg 3 off
    # the operator's ~/.cache/sparkrun should proxy.yaml ever request a
    # balancer; a stub file next to the stub litellm config is the honest
    # "module present" answer.
    (tmp_path / "sparkrun_balancer.py").write_text("# stub balancer module\n")

    # autodown_interlock (GAP-F-6) — hermetic snapshot: an ENABLED autodown
    # whose every interlock resolved and none holds (the check only ever READS
    # this document — never evaluates the real boards/gh). Without the planted
    # file the row would be UNVERIFIED (ok None), which is the honest live
    # verdict but fails this fixture's all-green assertion. The unevaluable /
    # holding / stale paths are pinned in TestCheckAutodownInterlock.
    interlock = tmp_path / "autodown_interlock.json"
    import time as _time
    interlock.write_text(json.dumps({
        "pid": 1, "at": _time.time(), "enabled": True, "state": "up",
        "kanban_ok": True, "kanban_reason": "", "kanban_blocking": None,
        "prci_ok": True, "prci_reason": "", "prci_blocking": None,
        "prci_unreachable_sentinel": "<prci-unreachable>",
    }))

    # dispatcher_self_heal (GAP-F-7) — NO latch file is the armed state
    # (ok True). The path is passed explicitly so the check never resolves
    # the real ~/.hscc/dispatcher_recover.json even if the redirect misses.
    recover_absent = tmp_path / "nope_dispatcher_recover.json"

    # W4 (t_8da156b4) — the four blind-spot rows. Without these the run_all
    # tests would reach the operator's live tmux (pane sweep), the live
    # proxy stream row and :4000, the live heal-breaker ledger, and the
    # live repo's git history.
    #   waker_panes: zero boards is the honest "fresh host" answer — the
    # per-board paths are pinned in TestCheckWakerPanes.
    #   proxy_watchdog: a supervised proxy at streak 0 with :4000 bound.
    #   drift_heal_loop: an empty strike ledger.
    #   unreleased_commits: a .git marker in the stub repo + a fake git
    #     runner answering 0 (installed == trunk).
    (tmp_path / "repo" / ".git").mkdir(exist_ok=True)

    def _fake_git_run(argv, timeout):
        return 0, "0\n"

    return {
        "script": str(sweep),
        "python": sys.executable,
        "probe": _ok_probe if healthy else _bad_probe,
        "repo_root": str(tmp_path / "repo"),
        "names": ["hscc-commands"],
        "registry_path": str(registry),
        "applied_state_path": str(applied),
        "proxy_config": str(proxy_yaml),
        "litellm_config": str(litellm_yaml),
        "balancer_module": str(tmp_path / "sparkrun_balancer.py"),
        "interlock_state_file": str(interlock),
        "recover_state_file": str(recover_absent),
        "boards_fn": (lambda: {}) if healthy else
                     (lambda: {"alpha": str(tmp_path / "b.db")}),
        "activity_fn": (lambda db, now, window: {"open": 0, "recent": 0})
                       if healthy else
                       (lambda db, now, window: {"open": 2, "recent": 0}),
        "resolve_fn": (lambda board, orch_map=None: "alpha-orch"),
        "pane_fn": (lambda: [{"profile": "alpha-orch"}]) if healthy else
                   (lambda: []),
        "config_fn": lambda: {"orch_map": {}, "skip_boards": []},
        "paused_fn": lambda: set(),
        "state_read_fn": (lambda name: {"relaunch_streak": 0,
                                        "completion": "stubbed healthy"})
                         if healthy else
                         (lambda name: {"relaunch_streak": 96,
                                        "completion": "stubbed red"}),
        "bind_probe": (lambda: True) if healthy else (lambda: False),
        "snapshot_fn": (lambda now=None, window=None: {"nodes": []})
                       if healthy else
                       (lambda now=None, window=None:
                        {"nodes": [{"node": "node-a", "strikes": 99}]}),
        "installed_version": "9.9.9",
        "git_run": _fake_git_run,
        # deployed_vs_released pins (GAP-E-2): deployed side is the plugins
        # dir every run_all test already plants; released side is the fake
        # keg above; the preserve manifest points at a deliberately absent
        # file so no test ever reads a real plugins-backups/preserved.json.
        "deployed_dir": str(tmp_path / "plugins"),
        "released_root": str(keg),
        "preserve_manifest": str(tmp_path / "no-preserved.json"),
    }


def _make_state_db_with_session(db_path, title):
    """Create a minimal Hermes-style state.db with a session row titled ``title``.

    Mirrors the real Hermes ``sessions`` table shape just enough for
    ``select count(*) from sessions where title = ?`` to return 1. Pure test
    helper — writes only under tmp_path, never the live runtime.
    """
    import sqlite3
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "create table sessions ("
            "id text primary key, source text not null, title text, "
            "started_at real not null)")
        conn.execute(
            "insert into sessions (id, source, title, started_at) values (?,?,?,?)",
            (f"id-{title}", "cli", title, 0.0))
        conn.commit()
    finally:
        conn.close()


class TestCheckPlugins:
    """check_plugins — ok when core commands found, fail when missing, skip when unreadable."""

    def test_ok_all_commands_found(self, tmp_path):
        from hscc_daemon.verify import check_plugins
        plugin_dir = tmp_path / "plugins" / "hscc-commands"
        plugin_dir.mkdir(parents=True)
        init = plugin_dir / "__init__.py"
        init.write_text('register("workers-up")\nregister("cluster-restart")\nregister("template")\n')
        result = check_plugins(str(tmp_path / "plugins"))
        assert result["name"] == "plugins"
        assert result["ok"] is True
        assert "all core commands found" in result["detail"]

    def test_fail_missing_commands(self, tmp_path):
        from hscc_daemon.verify import check_plugins
        plugin_dir = tmp_path / "plugins" / "hscc-commands"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "__init__.py").write_text('register("workers-up")\n')
        result = check_plugins(str(tmp_path / "plugins"))
        assert result["ok"] is False
        assert "cluster-restart" in result["detail"]
        assert "template" in result["detail"]

    def test_skip_no_plugin_dir(self, tmp_path):
        from hscc_daemon.verify import check_plugins
        result = check_plugins(str(tmp_path / "nonexistent"))
        assert result["ok"] is True
        assert "skipped" in result["detail"]

    def test_skip_no_init_file(self, tmp_path):
        from hscc_daemon.verify import check_plugins
        plugin_dir = tmp_path / "plugins" / "hscc-commands"
        plugin_dir.mkdir(parents=True)
        result = check_plugins(str(tmp_path / "plugins"))
        assert result["ok"] is True
        assert "skipped" in result["detail"]


class TestCheckMultiplex:
    """check_multiplex — ok when enabled + served, fail on gaps, skip when absent."""

    @staticmethod
    def _mk_profile(profiles, name):
        """A dir Hermes counts as a profile (needs an identity marker).

        t_1c545ebb: a marker-less ``mkdir()`` is the stub shape the gateway
        never serves, so it must not be counted as expected-served.
        """
        home = profiles / name
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("toolsets:\n  - hermes-cli\n")
        return home

    def _write_config(self, path, multiplex=True, kanban=None, toolsets=None):
        import yaml
        cfg = {"multiplex_profiles": multiplex}
        if kanban is not None:
            cfg["kanban"] = kanban
        if toolsets is not None:
            cfg["toolsets"] = toolsets
        path.write_text(yaml.dump(cfg))
        return cfg

    def test_ok_all_profiles_served(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        config = tmp_path / "config.yaml"
        gw_state = tmp_path / "gateway_state.json"
        profiles = tmp_path / "profiles"

        self._write_config(config, multiplex=True)
        json.dump({"served_profiles": ["backend-engineer", "writer"]},
                  open(gw_state, "w"))

        self._mk_profile(profiles, "backend-engineer")
        self._mk_profile(profiles, "writer")

        result = check_multiplex(
            gateway_state=str(gw_state),
            config=str(config),
            profiles_dir=str(profiles),
        )
        assert result["name"] == "multiplex"
        assert result["ok"] is True

    def test_fail_profiles_not_served(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        config = tmp_path / "config.yaml"
        gw_state = tmp_path / "gateway_state.json"
        profiles = tmp_path / "profiles"

        self._write_config(config, multiplex=True)
        json.dump({"served_profiles": ["backend-engineer"]},
                  open(gw_state, "w"))

        self._mk_profile(profiles, "backend-engineer")
        self._mk_profile(profiles, "writer")

        result = check_multiplex(
            gateway_state=str(gw_state),
            config=str(config),
            profiles_dir=str(profiles),
        )
        assert result["ok"] is False
        assert "writer" in result["detail"]

    def test_fail_empty_served(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        config = tmp_path / "config.yaml"
        gw_state = tmp_path / "gateway_state.json"
        profiles = tmp_path / "profiles"

        self._write_config(config, multiplex=True)
        json.dump({"served_profiles": []}, open(gw_state, "w"))
        self._mk_profile(profiles, "backend-engineer")

        result = check_multiplex(
            gateway_state=str(gw_state),
            config=str(config),
            profiles_dir=str(profiles),
        )
        assert result["ok"] is False
        assert "empty" in result["detail"]

    def test_skip_multiplex_disabled(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        config = tmp_path / "config.yaml"
        self._write_config(config, multiplex=False)
        result = check_multiplex(config=str(config))
        assert result["ok"] is True
        assert "multiplex disabled" in result["detail"]

    def test_skip_config_missing(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        result = check_multiplex(config=str(tmp_path / "nope.yaml"))
        assert result["ok"] is True
        assert "skipped" in result["detail"]

    def test_skip_gateway_state_missing(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        config = tmp_path / "config.yaml"
        self._write_config(config, multiplex=True)
        result = check_multiplex(config=str(config), gateway_state=str(tmp_path / "no.json"))
        assert result["ok"] is None
        assert "unverified" in result["detail"]

    def test_skip_gateway_state_corrupt(self, tmp_path):
        from hscc_daemon.verify import check_multiplex
        config = tmp_path / "config.yaml"
        gw_state = tmp_path / "gateway_state.json"
        self._write_config(config, multiplex=True)
        gw_state.write_text("not-json{{{")
        result = check_multiplex(config=str(config), gateway_state=str(gw_state))
        assert result["ok"] is None
        assert "unverified" in result["detail"]


class TestCheckDaemonStreams:
    """check_daemon_streams — ok when healthy/recent, fail on stale/failed, skip on missing."""

    def test_ok_all_healthy(self, tmp_path):
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        now = datetime.now(timezone.utc).isoformat()
        for name in ("dgx", "dgx-a"):
            data = {"ok": True, "timestamp": now, "last_check": now, "stream": name}
            (state_dir / f"{name}.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is True
        assert result["name"] == "daemon_streams"

    def test_fail_stream_ok_false(self, tmp_path):
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        now = datetime.now(timezone.utc).isoformat()
        data = {"ok": False, "timestamp": now, "last_check": now, "stream": "dgx"}
        (state_dir / "dgx.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "ok=False" in result["detail"]

    def test_fail_stale_stream(self, tmp_path):
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        old = (datetime.now(timezone.utc) - timedelta(seconds=700)).isoformat()
        data = {"ok": True, "timestamp": old, "last_check": old, "stream": "dgx"}
        (state_dir / "dgx.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir), max_age_s=600)
        assert result["ok"] is False
        assert "stale" in result["detail"]

    def test_nas_stream_healthy_cadence_not_stale(self, tmp_path):
        """The NAS stream only refreshes every 900s on the live daemon
        (daemon_ops.PERIODIC_INTERVALS). A NAS state 700s old must NOT be
        flagged stale — under the old flat 600s window it was, which is the
        "cries wolf on a healthy cluster" bug (verify.py:206 max_age_s=600 <
        nas:900). The per-stream limit widens to ~2*900+90=1890s, so a healthy
        NAS is never caught between ticks."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        # 700s old — well within the 900s cadence's per-stream window.
        old = (datetime.now(timezone.utc) - timedelta(seconds=700)).isoformat()
        data = {"ok": True, "timestamp": old, "last_check": old, "stream": "nas"}
        (state_dir / "nas.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is True, result["detail"]

    def test_nas_stream_truly_dead_still_stale(self, tmp_path):
        """A genuinely dead NAS — silent longer than ~2 full cycles (>1890s for
        the 900s cadence) — MUST still be flagged stale. Widening the window
        must not let a real failure slide."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        # 2000s old — beyond even the widened 1890s NAS limit.
        old = (datetime.now(timezone.utc) - timedelta(seconds=2000)).isoformat()
        data = {"ok": True, "timestamp": old, "last_check": old, "stream": "nas"}
        (state_dir / "nas.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "nas.json: stale" in result["detail"]

    def test_fast_stream_tolerated_within_flat_window(self, tmp_path):
        """A fast stream (dgx, 60s) is NOT widened by the per-stream logic:
        its limit stays the 600s flat window, so a genuinely-dead dgx (700s
        old) still fails — fast streams stay tight."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        old = (datetime.now(timezone.utc) - timedelta(seconds=700)).isoformat()
        data = {"ok": True, "timestamp": old, "last_check": old, "stream": "dgx"}
        (state_dir / "dgx.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "dgx.json: stale" in result["detail"]

    def test_skip_missing_dir(self, tmp_path):
        from hscc_daemon.verify import check_daemon_streams
        result = check_daemon_streams(state_dir=str(tmp_path / "no_such_dir"))
        assert result["ok"] is True
        assert "skipped" in result["detail"]

    def test_skip_empty_dir(self, tmp_path):
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is True
        assert "no state files" in result["detail"]

    def test_fail_unparseable_timestamp(self, tmp_path):
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()

        data = {"ok": True, "timestamp": "not-a-date", "stream": "dgx"}
        (state_dir / "dgx.json").write_text(json.dumps(data))

        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "unparseable timestamp" in result["detail"]


class TestCheckDaemonStreamsIntentional:
    """An intentional autodown must NOT make check_daemon_streams fail, while
    real faults still do. Each excused stream is gated on the intentional block
    being latched AND autodown state confirmed down (classify()==expected_down).

    The excuse is a two-condition AND: the stream itself carries
    ``intentional == "autodown"`` (the writer tags it is down because of the
    intentional teardown) AND an intentional autodown is confirmed in effect.
    Either missing ⇒ the ``ok: False`` is a genuine failure, exactly as before.
    """

    def _arm_intentional(self, tmp_hfcc_dir, monkeypatch, state="down"):
        """Latched intentional watchdog block + autodown config at state."""
        from hscc_daemon import lifecycle as _lc
        from hscc_daemon import autodown as _ad
        block_file = str(tmp_hfcc_dir / "watchdog-block.json")
        monkeypatch.setattr(_lc, "WATCHDOG_BLOCK_FILE", block_file)
        _lc.save_watchdog_block({
            "blocked": True, "intentional": "autodown",
            "reason": "autodown: intentional idle teardown"})
        ad_file = str(tmp_hfcc_dir / "autodown.json")
        monkeypatch.setattr(_ad, "AUTODOWN_FILE", ad_file)
        _ad.save_config({**_ad.DEFAULT_CONFIG, "enabled": True,
                         "state": state, "down_since": "2026-01-01T00:00:00+00:00"})

    def _write_stream(self, state_dir, name, ok, **extra):
        from hscc_daemon.state import now_iso
        data = {"ok": ok, "timestamp": now_iso(), "last_check": now_iso(),
                "stream": name, **extra}
        (state_dir / f"{name}.json").write_text(json.dumps(data))

    def test_intentional_block_fleet_down_passes_and_names_reason(
            self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon.verify import check_daemon_streams
        self._arm_intentional(tmp_hfcc_dir, monkeypatch)
        state_dir = tmp_hfcc_dir / "state"
        state_dir.mkdir()
        # Every serving stream truthfully reports down WITH the intentional
        # marker — the exact healthy power-save state.
        for name in ("watchdog", "dgx", "gateway", "proxy", "workers"):
            self._write_stream(state_dir, name, False,
                               intentional="autodown",
                               message=f"intentional autodown ({name})")
        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is True
        # The human output still SAYS the cluster is intentionally down.
        assert "intentionally down by autodown" in result["detail"]

    def test_intentional_block_plus_real_unrelated_failure_still_fails(
            self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon.verify import check_daemon_streams
        self._arm_intentional(tmp_hfcc_dir, monkeypatch)
        state_dir = tmp_hfcc_dir / "state"
        state_dir.mkdir()
        # One intentionally-down stream (excused) ...
        self._write_stream(state_dir, "watchdog", False,
                           intentional="autodown",
                           message="intentional autodown (watchdog)")
        # ... plus a REAL unrelated failure in a stream NOT tagged intentional
        # (heartbeat) => still fails, and the real fault stays visible.
        self._write_stream(state_dir, "heartbeat", False)
        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "heartbeat" in result["detail"]     # real fault still visible
        assert "REAL FAILURES" in result["detail"]
        assert "intentionally down by autodown" in result["detail"]

    def test_no_intentional_block_watchdog_unhealthy_still_fails(
            self, tmp_hfcc_dir, monkeypatch):
        # Negative control: NO intentional block ⇒ an unhealthy watchdog stream
        # (even one carrying an intentional-ish message) is a REAL failure.
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_hfcc_dir / "state"
        state_dir.mkdir()
        self._write_stream(state_dir, "watchdog", False)
        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "watchdog.json: ok=False" in result["detail"]

    def test_intentional_stream_excused_only_when_block_confirmed_down(
            self, tmp_hfcc_dir, monkeypatch):
        """Per-stream gating: a stream carrying the intentional marker is
        excused ONLY when classify()==expected_down (block latched AND autodown
        down). With the block latched but autodown only 'up' (should_be_up —
        the layer should be coming up, not parked), the marker must NOT excuse
        it: a genuine failure while the layer should be up still fails."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_hfcc_dir / "state"
        state_dir.mkdir()
        self._write_stream(state_dir, "watchdog", False,
                           intentional="autodown",
                           message="intentional autodown (watchdog)")
        # Intentional block, but autodown NOT down (state=up => should_be_up).
        self._arm_intentional(tmp_hfcc_dir, monkeypatch, state="up")
        result = check_daemon_streams(state_dir=str(state_dir))
        assert result["ok"] is False
        assert "watchdog.json: ok=False" in result["detail"]

    def test_writer_check_dgx_tags_stream_only_when_intentional_down(
            self, tmp_hfcc_dir, monkeypatch):
        """Writer-level gating: check_dgx adds the intentional marker to the
        dgx stream ONLY when an intentional autodown is confirmed down. With no
        block a failing check writes a plain ok:False (a real fault); with the
        intentional block confirmed down it tags the stream so verify excuses
        it."""
        from hscc_daemon import health
        from hscc_daemon import lifecycle as _lc
        from hscc_daemon import autodown as _ad
        monkeypatch.setattr(health, "ssh_cmd",
                            lambda *a, **k: {"ok": False, "output": ""})
        monkeypatch.setattr(health, "http_check",
                            lambda *a, **k: {"ok": False})
        monkeypatch.setattr(health, "_sparkrun_workloads",
                            lambda: ([], False, "ok"))
        monkeypatch.setattr(health.serving, "PRIMARY_NODE", "192.0.2.2")
        monkeypatch.setattr(health.serving, "VLLM_HEALTH_URL",
                            "http://192.0.2.2/health")
        block_file = str(tmp_hfcc_dir / "watchdog-block.json")
        monkeypatch.setattr(_lc, "WATCHDOG_BLOCK_FILE", block_file)
        ad_file = str(tmp_hfcc_dir / "autodown.json")
        monkeypatch.setattr(_ad, "AUTODOWN_FILE", ad_file)
        state_dir = tmp_hfcc_dir / "state"

        # No intentional block ⇒ plain failure, NO marker (genuine fault).
        health.check_dgx()
        entry = json.loads((state_dir / "dgx.json").read_text())
        assert entry["ok"] is False
        assert entry.get("intentional") != "autodown"

        # Intentional block + autodown down ⇒ tagged intentional.
        _lc.save_watchdog_block({
            "blocked": True, "intentional": "autodown",
            "reason": "autodown: intentional idle teardown"})
        _ad.save_config({**_ad.DEFAULT_CONFIG, "enabled": True,
                         "state": "down"})
        health.check_dgx()
        entry = json.loads((state_dir / "dgx.json").read_text())
        assert entry["ok"] is False
        assert entry.get("intentional") == "autodown"
        assert "intentional autodown" in entry.get("message", "")


class TestCheckProxy:
    """check_proxy — ok on 200 + data, fail on errors (monkeypatched urllib)."""

    def test_ok_with_models(self):
        from hscc_daemon.verify import check_proxy
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"data": [{"id": "model1"}]}).encode()
        mock_resp.__enter__ = lambda self: self
        mock_resp.__exit__ = lambda self, *a: None

        with patch("hscc_daemon.verify.urllib.request.urlopen", return_value=mock_resp):
            result = check_proxy(url="http://localhost:4000/v1/models")
        assert result["ok"] is True
        assert "1 models" in result["detail"]

    def test_fail_connection_refused(self):
        from hscc_daemon.verify import check_proxy
        import urllib.error
        import urllib.request
        err = urllib.error.URLError("Connection refused")
        with patch.object(urllib.request, "urlopen", side_effect=err):
            result = check_proxy(url="http://localhost:4000/v1/models")
        assert result["ok"] is False
        assert "error" in result["detail"]

    def test_fail_http_error(self):
        from hscc_daemon.verify import check_proxy
        import urllib.error
        import urllib.request
        from http.client import HTTPMessage
        err = urllib.error.HTTPError(
            "http://localhost:4000/v1/models",
            503,
            "Service Unavailable",
            HTTPMessage(),
            None,
        )
        with patch.object(urllib.request, "urlopen", side_effect=err):
            result = check_proxy(url="http://localhost:4000/v1/models")
        assert result["ok"] is False
        assert "503" in result["detail"]

    def test_fail_empty_data(self):
        from hscc_daemon.verify import check_proxy
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"data": []}).encode()
        mock_resp.__enter__ = lambda self: self
        mock_resp.__exit__ = lambda self, *a: None

        with patch("hscc_daemon.verify.urllib.request.urlopen", return_value=mock_resp):
            result = check_proxy(url="http://localhost:4000/v1/models")
        assert result["ok"] is False
        assert "no models" in result["detail"]


class TestCheckConfigWiring:
    """check_config_wiring — ok when wired, fail on missing, skip on absent."""

    def test_ok_all_wired(self, tmp_path):
        from hscc_daemon.verify import check_config_wiring
        import yaml
        config = tmp_path / "config.yaml"
        cfg = {
            "multiplex_profiles": True,
            "kanban": {"max_in_progress": 3},
            "toolsets": ["hscc-cluster", "web"],
        }
        config.write_text(yaml.dump(cfg))

        result = check_config_wiring(config=str(config))
        assert result["ok"] is True
        assert result["name"] == "config_wiring"

    def test_ok_toolsets_as_json_string(self, tmp_path):
        from hscc_daemon.verify import check_config_wiring
        import yaml
        config = tmp_path / "config.yaml"
        cfg = {
            "multiplex_profiles": True,
            "kanban": {"max_in_progress": 2},
            "toolsets": '["hscc-cluster"]',
        }
        config.write_text(yaml.dump(cfg))

        result = check_config_wiring(config=str(config))
        assert result["ok"] is True

    def test_ok_multiplex_under_gateway(self, tmp_path):
        """v0.23.0's migration may pop the top-level key into gateway."""
        from hscc_daemon.verify import check_config_wiring
        import yaml
        config = tmp_path / "config.yaml"
        cfg = {
            "gateway": {"multiplex_profiles": True},
            "kanban": {"max_in_progress": 3},
            "toolsets": ["hscc-cluster"],
        }
        config.write_text(yaml.dump(cfg))

        result = check_config_wiring(config=str(config))
        assert result["ok"] is True
        assert result["detail"] == "all wiring checks passed"

    def test_fail_multiplex_missing_in_both_shapes(self, tmp_path):
        from hscc_daemon.verify import check_config_wiring
        import yaml
        config = tmp_path / "config.yaml"
        cfg = {
            "gateway": {},
            "kanban": {"max_in_progress": 3},
            "toolsets": ["hscc-cluster"],
        }
        config.write_text(yaml.dump(cfg))

        result = check_config_wiring(config=str(config))
        assert result["ok"] is False
        assert "multiplex_profiles" in result["detail"]

    def test_fail_missing_items(self, tmp_path):
        from hscc_daemon.verify import check_config_wiring
        import yaml
        config = tmp_path / "config.yaml"
        cfg = {
            "multiplex_profiles": False,
            "kanban": {"max_in_progress": "high"},
            "toolsets": ["web"],
        }
        config.write_text(yaml.dump(cfg))

        result = check_config_wiring(config=str(config))
        assert result["ok"] is False
        assert "multiplex_profiles" in result["detail"]
        assert "max_in_progress" in result["detail"]
        assert "hscc-cluster" in result["detail"]

    def test_skip_config_missing(self, tmp_path):
        from hscc_daemon.verify import check_config_wiring
        result = check_config_wiring(config=str(tmp_path / "no.yaml"))
        assert result["ok"] is True
        assert "skipped" in result["detail"]


class TestCheckProfileEndpoints:
    """Hermetic profile_endpoints guard — all expectations derived from the
    fixture serving.json/profiles, never from live ~/.hscc or ~/.hermes.

    A profile base_url must resolve to an origin the fleet actually serves:
    the orchestrator endpoint (nodes[0] of the first orchestrator unit + its
    port, from serving.json), the worker proxy (LiteLLM, default
    localhost:4000), or an allow-listed loopback host (any port).
    """

    ORCH = "10.99.99.99"
    ORCH_PORT = 8123
    ORCH_EP = f"http://{ORCH}:{ORCH_PORT}/v1"

    def _serving(self, tmp_path):
        """Fixture serving.json: one orchestrator unit on a synthetic head."""
        serving = tmp_path / "serving.json"
        serving.write_text(json.dumps({
            "units": [{"role": "orchestrator", "nodes": [self.ORCH],
                       "recipe": "r", "model": "m", "port": self.ORCH_PORT}],
        }))
        return serving

    def _write_profile(self, profiles_dir, name, cfg):
        pdir = profiles_dir / name
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "config.yaml").write_text(yaml.safe_dump(cfg))

    def _check(self, tmp_path, profiles_cfg, **kw):
        from hscc_daemon.verify import check_profile_endpoints
        serving = self._serving(tmp_path)
        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir()
        for name, cfg in profiles_cfg.items():
            self._write_profile(profiles_dir, name, cfg)
        return check_profile_endpoints(
            serving_path=str(serving),
            profiles_dir=str(profiles_dir),
            **kw,
        )

    def test_all_good(self, tmp_path):
        """orchestrator, worker proxy, and loopback base_urls all pass."""
        result = self._check(tmp_path, {
            "orch": {"model": {"base_url": self.ORCH_EP}},
            "worker": {"model": {"base_url": "http://localhost:4000/v1"}},
            "tooling": {"model": {"base_url": "http://127.0.0.1:9999"}},
        })
        assert result["ok"] is True
        assert "profiles served" in result["detail"]

    def test_bad_orchestrator_profile(self, tmp_path):
        """A profile aimed at a host the fleet does not serve is a finding."""
        result = self._check(tmp_path, {
            "orch": {"model": {"base_url": self.ORCH_EP}},
            "stale": {"model": {"base_url": "http://10.99.99.98:8000/v1"}},
        })
        assert result["ok"] is False
        assert "stale" in result["detail"]
        assert "model.base_url" in result["detail"]
        assert "10.99.99.98" in result["detail"]

    def test_bad_auxiliary_block(self, tmp_path):
        """A wrong endpoint nested in an auxiliary block is caught (not just
        the top-level model base_url) and reports its dotted key path."""
        result = self._check(tmp_path, {
            "orch": {"model": {"base_url": self.ORCH_EP},
                     "auxiliary": {"compression": {
                         "base_url": "http://192.0.2.5:9000/v1"}}},
        })
        assert result["ok"] is False
        assert "auxiliary.compression.base_url" in result["detail"]
        assert "192.0.2.5" in result["detail"]

    def test_compact_and_strong_blocks_scanned(self, tmp_path):
        """base_urls under compact/strong payload blocks are checked too."""
        result = self._check(tmp_path, {
            "orch": {"model": {"base_url": self.ORCH_EP}},
            "bad": {"compact": {"base_url": "http://198.51.100.7:7777"},
                    "strong": {"base_url": "http://203.0.113.9:8888"}},
        })
        assert result["ok"] is False
        assert "compact.base_url" in result["detail"]
        assert "strong.base_url" in result["detail"]

    def test_loopback_any_port_allowed(self, tmp_path):
        """Allow-listed loopback hosts pass regardless of port."""
        result = self._check(tmp_path, {
            "orch": {"model": {"base_url": self.ORCH_EP}},
            "extra_loop": {"model": {"base_url": "http://localhost:54321/v1"},
                           "cache": {"base_url": "http://127.0.0.1:1"}},
        })
        assert result["ok"] is True

    def test_missing_serving_is_unverified_not_fail(self, tmp_path):
        """Missing serving.json -> ok None (can't derive the endpoint)."""
        from hscc_daemon.verify import check_profile_endpoints
        profiles_dir = tmp_path / "profiles"
        profiles_dir.mkdir()
        self._write_profile(profiles_dir, "orch",
                            {"model": {"base_url": self.ORCH_EP}})
        result = check_profile_endpoints(
            serving_path=str(tmp_path / "nope.json"),
            profiles_dir=str(profiles_dir))
        assert result["ok"] is None
        assert "unverified" in result["detail"]

    def test_profiles_dir_missing_is_skipped(self, tmp_path):
        """No profiles dir -> skipped (ok True), not a failure."""
        from hscc_daemon.verify import check_profile_endpoints
        result = check_profile_endpoints(
            serving_path=str(self._serving(tmp_path)),
            profiles_dir=str(tmp_path / "missing"))
        assert result["ok"] is True
        assert "skipped" in result["detail"]


class TestRunAll:
    """run_all — aggregates all checks and reports overall ok."""

    def test_run_all_ok(self, tmp_path):
        from hscc_daemon.verify import run_all
        # Set up so all checks pass
        plugins_dir = tmp_path / "plugins" / "hscc-commands"
        plugins_dir.mkdir(parents=True)
        (plugins_dir / "__init__.py").write_text(
            'register("workers-up")\nregister("cluster-restart")\nregister("template")\n'
        )

        config = tmp_path / "config.yaml"
        import yaml
        cfg = {
            "multiplex_profiles": True,
            "kanban": {"max_in_progress": 3},
            "toolsets": ["hscc-cluster"],
        }
        config.write_text(yaml.dump(cfg))

        gw_state = tmp_path / "gw.json"
        # served_profiles must cover the alpha-orch profile the hermetic
        # project_chat_ready check plants under tmp_path/profiles — exactly as
        # the real gateway serves the <name>-orch profiles.
        json.dump({"served_profiles": ["backend-engineer", "alpha-orch"]},
                  open(gw_state, "w"))

        profiles = tmp_path / "profiles" / "backend-engineer"
        profiles.mkdir(parents=True)

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        now = datetime.now(timezone.utc).isoformat()
        data = {"ok": True, "timestamp": now, "last_check": now, "stream": "dgx"}
        (state_dir / "dgx.json").write_text(json.dumps(data))

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"data": [{"id": "m1"}]}).encode()
        mock_resp.__enter__ = lambda self: self
        mock_resp.__exit__ = lambda self, *a: None

        serving = tmp_path / "serving.json"
        serving.write_text(json.dumps({
            "units": [{"role": "orchestrator", "nodes": ["192.0.2.1"],
                       "recipe": "r", "model": "m", "port": 8000}],
        }))

        with patch("hscc_daemon.verify.urllib.request.urlopen", return_value=mock_resp):
            result = run_all(
                plugins_dir=str(tmp_path / "plugins"),
                config=str(config),
                gateway_state=str(gw_state),
                profiles_dir=str(tmp_path / "profiles"),
                state_dir=str(state_dir),
                url="http://localhost:4000/v1/models",
                serving_path=str(serving),
                **_hermetic_new_checks_overrides(tmp_path),
            )

        assert result["ok"] is True
        # Roster-based presence assertion (EXPECTED_RUN_ALL_ROWS): every
        # expected row present exactly once with the row contract intact —
        # no magic count for the next added check to bump (see roster comment).
        assert_run_all_rows(result)
        assert all(c["ok"] for c in result["checks"])

    def test_run_all_fail_aggregation(self, tmp_path):
        from hscc_daemon.verify import run_all
        # Point plugins_dir at nonexistent -> skipped (ok=True), but proxy fails
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"data": [{"id": "m1"}]}).encode()
        mock_resp.__enter__ = lambda self: self
        mock_resp.__exit__ = lambda self, *a: None

        serving = tmp_path / "serving.json"
        serving.write_text(json.dumps({
            "units": [{"role": "orchestrator", "nodes": ["192.0.2.1"],
                       "recipe": "r", "model": "m", "port": 8000}],
        }))
        empty_profiles = tmp_path / "profiles"
        empty_profiles.mkdir()

        with patch("hscc_daemon.verify.urllib.request.urlopen", return_value=mock_resp):
            result = run_all(
                plugins_dir=str(tmp_path / "missing"),
                config=str(tmp_path / "missing.yaml"),
                state_dir=str(tmp_path / "missing_state"),
                profiles_dir=str(empty_profiles),
                serving_path=str(serving),
                **_hermetic_new_checks_overrides(tmp_path),
            )

        # At least the proxy check passes here — overall ok depends on individual checks
        names = assert_run_all_rows(result)
        assert "plugins" in names
        assert "proxy" in names
        assert "profile_endpoints" in names
        assert "ok" in result

    def test_run_all_overrides_selective(self, tmp_path):
        from hscc_daemon.verify import run_all
        # Only override some checks; the new checks get hermetic stubs via the
        # helper so nothing reaches real network/repo/install state.
        plugins_dir = tmp_path / "plugins" / "hscc-commands"
        plugins_dir.mkdir(parents=True)
        (plugins_dir / "__init__.py").write_text(_CANON_PLUGIN)

        serving = tmp_path / "serving.json"
        serving.write_text(json.dumps({
            "units": [{"role": "orchestrator", "nodes": ["192.0.2.1"],
                       "recipe": "r", "model": "m", "port": 8000}],
        }))
        empty_profiles = tmp_path / "profiles"
        empty_profiles.mkdir()

        result = run_all(plugins_dir=str(tmp_path / "plugins"),
                         profiles_dir=str(empty_profiles),
                         serving_path=str(serving),
                         **_hermetic_new_checks_overrides(tmp_path))
        assert_run_all_rows(result)

    def test_run_all_ok_none_is_not_pass(self, tmp_path):
        """When multiplex is enabled but gateway state is missing (ok=None),
        run_all must NOT report overall ok=True."""
        from hscc_daemon.verify import run_all
        import yaml

        # Config with multiplex enabled -> triggers the gateway state path
        config = tmp_path / "config.yaml"
        cfg = {"multiplex_profiles": True}
        config.write_text(yaml.dump(cfg))

        # No gateway_state.json — will yield ok=None
        plugins_dir = tmp_path / "plugins" / "hscc-commands"
        plugins_dir.mkdir(parents=True)
        (plugins_dir / "__init__.py").write_text('register("workers-up")\nregister("cluster-restart")\nregister("template")\n')

        state_dir = tmp_path / "state"
        state_dir.mkdir()
        now = datetime.now(timezone.utc).isoformat()
        data = {"ok": True, "timestamp": now, "last_check": now, "stream": "dgx"}
        (state_dir / "dgx.json").write_text(json.dumps(data))

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"data": [{"id": "m1"}]}).encode()
        mock_resp.__enter__ = lambda self: self
        mock_resp.__exit__ = lambda self, *a: None

        serving = tmp_path / "serving.json"
        serving.write_text(json.dumps({
            "units": [{"role": "orchestrator", "nodes": ["192.0.2.1"],
                       "recipe": "r", "model": "m", "port": 8000}],
        }))

        with patch("hscc_daemon.verify.urllib.request.urlopen", return_value=mock_resp):
            result = run_all(
                plugins_dir=str(tmp_path / "plugins"),
                config=str(config),
                gateway_state=str(tmp_path / "no_gateway.json"),
                profiles_dir=str(tmp_path / "profiles"),
                state_dir=str(state_dir),
                url="http://localhost:4000/v1/models",
                serving_path=str(serving),
                **_hermetic_new_checks_overrides(tmp_path),
            )

        assert result["ok"] is False
        multiplex_check = [c for c in result["checks"] if c["name"] == "multiplex"][0]
        assert multiplex_check["ok"] is None


class TestRunAllFullVerifyIntentionalAutodown:
    """FULL `hscc verify` check-set round trip against a simulated
    intentional-down fleet. This is the end-to-end prove-it test the previous
    two attempts lacked: it runs the ENTIRE run_all() check list (not one
    side of a reader/writer pair) against real state files in a tmp dir with
    the intentional block set, and asserts the OVERALL result is PASS. The
    negative control reuses the IDENTICAL state with the intentional block
    removed and asserts overall FAIL.

    run_all() forwards keyed overrides to each check's matching parameter, so
    the whole synthetic fleet surface is built through overrides (plugins
    dir, config, gateway state, profiles, daemon state dir, proxy url) while
    the intentional block is armed via the REAL watchdog-block.json /
    autodown.json in the tmp dir — no live ~/.hscc or ~/.hermes is touched.
    """

    def _arm_intentional(self, tmp_hfcc_dir, monkeypatch, state="down"):
        """Latched intentional watchdog block + autodown config at ``state``
        (default "down"), exactly as TestCheckDaemonStreamsIntentional does.
        Pass ``state="waking"`` to simulate the wake window (block latched,
        models still loading)."""
        from hscc_daemon import lifecycle as _lc
        from hscc_daemon import autodown as _ad
        block_file = str(tmp_hfcc_dir / "watchdog-block.json")
        monkeypatch.setattr(_lc, "WATCHDOG_BLOCK_FILE", block_file)
        _lc.save_watchdog_block({
            "blocked": True, "intentional": "autodown",
            "reason": "autodown: intentional idle teardown"})
        ad_file = str(tmp_hfcc_dir / "autodown.json")
        monkeypatch.setattr(_ad, "AUTODOWN_FILE", ad_file)
        _ad.save_config({**_ad.DEFAULT_CONFIG, "enabled": True,
                         "state": state, "down_since": "2026-01-01T00:00:00+00:00"})

    def _build_fleet(self, tmp_path):
        """Plant the whole synthetic fleet surface; return run_all overrides.

        The state dir holds the serving streams truthfully down WITH the
        intentional marker (the exact healthy power-save state); the proxy is
        patched to report no models (it is part of the torn-down serving
        layer); config/gateway/plugins are a healthy, fully-wired install.
        """
        import yaml

        from hscc_daemon.state import now_iso

        # plugins — fully wired.
        plugins_dir = tmp_path / "plugins" / "hscc-commands"
        plugins_dir.mkdir(parents=True)
        (plugins_dir / "__init__.py").write_text(
            'register("workers-up")\nregister("cluster-restart")\n'
            'register("template")\n')

        # config — full HSCC wiring.
        config = tmp_path / "config.yaml"
        config.write_text(yaml.dump({
            "multiplex_profiles": True,
            "kanban": {"max_in_progress": 3},
            "toolsets": ["hscc-cluster"],
        }))

        # gateway state serving every profile dir, and the profile dirs.
        gw_state = tmp_path / "gateway_state.json"
        profiles = tmp_path / "profiles"
        (profiles / "backend-engineer").mkdir(parents=True)
        (profiles / "writer").mkdir(parents=True)
        # + alpha-orch: the hermetic project_chat_ready check plants it under
        # profiles_dir, so served_profiles must cover it (as the real gateway
        # serves the <name>-orch profiles).
        json.dump({"served_profiles": ["backend-engineer", "writer", "alpha-orch"]},
                  open(gw_state, "w"))

        # daemon state — every serving stream truthfully down WITH the
        # intentional marker, fresh timestamps (healthy power-save).
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        for name in ("watchdog", "dgx", "gateway", "proxy", "workers"):
            data = {"ok": False, "timestamp": now_iso(), "last_check": now_iso(),
                    "stream": name, "intentional": "autodown",
                    "message": f"intentional autodown ({name})"}
            (state_dir / f"{name}.json").write_text(json.dumps(data))

        # serving.json fixture (hermetic — no live ~/.hscc is read) with an
        # orchestrator unit so the profile_endpoints check can derive a
        # served endpoint; the profiles below carry no base_urls, so the
        # check is vacuously-pass/ok=True.
        serving = tmp_path / "serving.json"
        serving.write_text(json.dumps({
            "units": [{"role": "orchestrator", "nodes": ["192.0.2.1"],
                       "recipe": "r", "model": "m", "port": 8000}],
        }))

        return {
            "plugins_dir": str(tmp_path / "plugins"),
            "config": str(config),
            "gateway_state": str(gw_state),
            "profiles_dir": str(profiles),
            "state_dir": str(state_dir),
            "url": "http://localhost:4000/v1/models",
            "serving_path": str(serving),
            **_hermetic_new_checks_overrides(tmp_path),
        }

    def _proxy_no_models(self):
        """Patch the proxy to list NO models (fleet torn down)."""
        import urllib.request
        from unittest.mock import patch, MagicMock
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = json.dumps({"data": []}).encode()
        mock_resp.__enter__ = lambda self: self
        mock_resp.__exit__ = lambda self, *a: None
        return patch("hscc_daemon.verify.urllib.request.urlopen",
                     return_value=mock_resp)

    def test_full_verify_round_trip_passes_intentional(self, tmp_path,
                                                       tmp_hfcc_dir,
                                                       monkeypatch):
        """Intentional-down fleet + intentional block ⇒ OVERALL PASS."""
        from hscc_daemon.verify import run_all
        self._arm_intentional(tmp_hfcc_dir, monkeypatch)
        overrides = self._build_fleet(tmp_path)

        with self._proxy_no_models():
            result = run_all(**overrides)

        assert result["ok"] is True, (
            "full verify must PASS during an intentional autodown; got: "
            + repr(result["checks"]))
        by_name = {c["name"]: c for c in result["checks"]}
        # The excused proxy explicitly says WHY it is not failing.
        assert "intentionally down by autodown" in by_name["proxy"]["detail"]
        assert by_name["proxy"]["ok"] is True
        # daemon_streams keeps its intent-labelling (not regressed).
        assert "intentionally down by autodown" in \
            by_name["daemon_streams"]["detail"]

    def test_full_verify_round_trip_fails_without_intentional_block(
            self, tmp_path, tmp_hfcc_dir, monkeypatch):
        """Negative control: SAME fleet state (streams tagged intentional,
        proxy with no models) but NO intentional block ⇒ OVERALL FAIL.

        The only difference from the passing test is that the watchdog block
        / autodown config are not armed, so classify() is 'healthy' — the
        intentional markers and the empty proxy are then genuine failures.
        """
        from hscc_daemon.verify import run_all
        # NOTE: intentionally do NOT call _arm_intentional.
        overrides = self._build_fleet(tmp_path)

        with self._proxy_no_models():
            result = run_all(**overrides)

        assert result["ok"] is False, (
            "full verify must FAIL with no intentional block; got: "
            + repr(result["checks"]))
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["proxy"]["ok"] is False
        assert "no models" in by_name["proxy"]["detail"]
        assert by_name["daemon_streams"]["ok"] is False

    def test_full_verify_round_trip_passes_waking(self, tmp_path,
                                                  tmp_hfcc_dir, monkeypatch):
        """Wake window (+ intentional block) ⇒ OVERALL PASS.

        The serving layer is coming up (models still loading), so every
        serving stream legitimately reports unhealthy WITH the intentional
        marker and the proxy lists no models — the exact healthy in-wake
        state. The gate must now excuse this window, and the wording must say
        "waking" (coming back), not "intentionally down" (off on purpose).
        """
        from hscc_daemon.verify import run_all
        self._arm_intentional(tmp_hfcc_dir, monkeypatch, state="waking")
        overrides = self._build_fleet(tmp_path)

        with self._proxy_no_models():
            result = run_all(**overrides)

        assert result["ok"] is True, (
            "full verify must PASS during the waking window; got: "
            + repr(result["checks"]))
        by_name = {c["name"]: c for c in result["checks"]}
        # The proxy explicitly says it is waking, not off by design.
        assert "waking from autodown" in by_name["proxy"]["detail"]
        assert by_name["proxy"]["ok"] is True
        # daemon_streams names the waking window and excused the streams.
        assert "waking from autodown" in \
            by_name["daemon_streams"]["detail"]
        assert by_name["daemon_streams"]["ok"] is True

    def test_full_verify_waking_without_intentional_block_fails(
            self, tmp_path, tmp_hfcc_dir, monkeypatch):
        """Negative control: same in-wake fleet state but NO intentional block
        ⇒ OVERALL FAIL. With autodown state waking but no latched block the
        intentional markers and empty proxy are genuine failures (the layer
        should be up — nothing excuses it)."""
        from hscc_daemon.verify import run_all
        # Enable autodown at waking WITHOUT a block: NOT armed via
        # _arm_intentional, so classify() stays 'healthy' and nothing is
        # excused — even though the streams carry the intentional marker.
        from hscc_daemon import autodown as _ad
        ad_file = str(tmp_hfcc_dir / "autodown.json")
        monkeypatch.setattr(_ad, "AUTODOWN_FILE", ad_file)
        _ad.save_config({**_ad.DEFAULT_CONFIG, "enabled": True,
                         "state": "waking",
                         "down_since": "2026-01-01T00:00:00+00:00"})
        overrides = self._build_fleet(tmp_path)

        with self._proxy_no_models():
            result = run_all(**overrides)

        assert result["ok"] is False, (
            "full verify must FAIL waking with no intentional block; got: "
            + repr(result["checks"]))
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["proxy"]["ok"] is False
        assert by_name["daemon_streams"]["ok"] is False

    def test_full_verify_real_fault_during_waking_fails(
            self, tmp_path, tmp_hfcc_dir, monkeypatch):
        """Negative control: waking with the intentional block armed, PLUS an
        UNRELATED real fault (a non-serving stream untagged, e.g. heartbeat)
        ⇒ OVERALL FAIL.

        The serving streams are excused (they are down because of the wake),
        but the unrelated stream is NOT carrying the intentional marker and is
        NOT excused — a genuine fault during a wake must still surface.
        """
        from hscc_daemon.verify import run_all
        from hscc_daemon.state import now_iso
        self._arm_intentional(tmp_hfcc_dir, monkeypatch, state="waking")
        overrides = self._build_fleet(tmp_path)

        # Inject an unrelated real fault: a non-serving stream, ok=False, NO
        # intentional marker (heartbeat is not part of the serving layer).
        state_dir = tmp_path / "state"
        (state_dir / "heartbeat.json").write_text(json.dumps({
            "ok": False, "timestamp": now_iso(), "last_check": now_iso(),
            "stream": "heartbeat"}))

        with self._proxy_no_models():
            result = run_all(**overrides)

        assert result["ok"] is False, (
            "a real fault during waking must still FAIL; got: "
            + repr(result["checks"]))
        by_name = {c["name"]: c for c in result["checks"]}
        assert by_name["daemon_streams"]["ok"] is False
        assert "heartbeat" in by_name["daemon_streams"]["detail"]


class TestCheckApiRoutes:
    """check_api_routes — runs scripts/api_route_sweep.py and interprets exits."""

    def _script(self, tmp_path, body):
        s = tmp_path / "scripts" / "api_route_sweep.py"
        s.parent.mkdir(parents=True, exist_ok=True)
        s.write_text(body)
        return str(s)

    def test_ok_exit_zero(self, tmp_path):
        from hscc_daemon.verify import check_api_routes
        r = check_api_routes(script=self._script(tmp_path, "import sys; sys.exit(0)\n"),
                             python=sys.executable)
        assert r["ok"] is True

    def test_fail_exit_one(self, tmp_path):
        from hscc_daemon.verify import check_api_routes
        # The real script emits --json on exit 1; the check must parse it to
        # name the failing route + status as the cause.
        script = self._script(
            tmp_path,
            "import json; print(json.dumps({'routes': ["
            "{'route': '/v1/chat', 'status': 404, 'ok': False}]})); "
            "import sys; sys.exit(1)\n")
        r = check_api_routes(script=script, python=sys.executable)
        assert r["ok"] is False
        assert "/v1/chat (404)" in r["detail"]
        assert r["next_step"]

    def test_fail_exit_two_no_api(self, tmp_path):
        from hscc_daemon.verify import check_api_routes
        script = self._script(
            tmp_path, "import sys; print('no HSCC_API_HOST'); sys.exit(2)\n")
        r = check_api_routes(script=script, python=sys.executable)
        assert r["ok"] is False
        assert "API not reachable" in r["detail"]

    def test_unverified_script_missing(self, tmp_path):
        from hscc_daemon.verify import check_api_routes
        r = check_api_routes(script=str(tmp_path / "nope.py"), python=sys.executable)
        assert r["ok"] is None
        assert "unverified" in r["detail"]


class TestCheckChatRoundtrip:
    """check_chat_roundtrip — real chat round-trip via the engine-wedge probe."""

    def _serving(self, tmp_path, units):
        p = tmp_path / "serving.json"
        p.write_text(json.dumps({"units": units}))
        return str(p)

    def test_ok_all_units_answer(self, tmp_path, monkeypatch):
        from hscc_daemon.verify import check_chat_roundtrip

        def probe(node, port, timeout=None, max_tokens=None):
            return {"ok": True, "text": "ok", "status": 200}

        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None)
        serving = self._serving(tmp_path, [{"role": "orchestrator",
                                            "nodes": ["192.0.2.1"], "port": 8000}])
        r = check_chat_roundtrip(serving_path=serving, probe=probe)
        assert r["ok"] is True
        assert "1 serving unit" in r["detail"]

    def test_fail_unit_does_not_answer(self, tmp_path, monkeypatch):
        from hscc_daemon.verify import check_chat_roundtrip

        def probe(node, port, timeout=None, max_tokens=None):
            return {"ok": False, "error": "no text", "status": None}

        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None)
        serving = self._serving(tmp_path, [{"role": "orchestrator",
                                            "nodes": ["192.0.2.1"], "port": 8000}])
        r = check_chat_roundtrip(serving_path=serving, probe=probe)
        assert r["ok"] is False
        assert "did not answer" in r["detail"]
        assert r["next_step"]

    def test_no_serving_file_unverified(self, tmp_path):
        from hscc_daemon.verify import check_chat_roundtrip

        def probe(node, port, timeout=None, max_tokens=None):
            return {"ok": True, "text": "ok"}

        r = check_chat_roundtrip(serving_path=str(tmp_path / "missing.json"),
                                 probe=probe)
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_closed_early_excused_when_generation_advances(self, tmp_path,
                                                            monkeypatch):
        """t_e37a74c7: the probe's 'closed_early' shape (200, stream ended
        inside the window, zero tokens) is a transport blip when the unit's
        generation counter is still climbing — corroborated the same way
        'wedged' already was, so `hscc verify` doesn't false-fail a healthy
        engine on a blip."""
        from hscc_daemon.verify import check_chat_roundtrip

        def probe(node, port, timeout=None, max_tokens=None):
            return {"ok": False, "error": "closed_early", "status": 200}

        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None)
        monkeypatch.setattr("hscc_daemon.verify._generation_is_advancing",
                            lambda node, port, window=20.0: True)
        serving = self._serving(tmp_path, [{"role": "orchestrator",
                                            "nodes": ["192.0.2.1"],
                                            "port": 8000}])
        r = check_chat_roundtrip(serving_path=serving, probe=probe)
        assert r["ok"] is True

    def test_closed_early_fails_when_counter_frozen(self, tmp_path,
                                                    monkeypatch):
        """The corroboration must not excuse a real failure: with the
        generation counter frozen, closed_early still names the unit."""
        from hscc_daemon.verify import check_chat_roundtrip

        def probe(node, port, timeout=None, max_tokens=None):
            return {"ok": False, "error": "closed_early", "status": 200}

        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None)
        monkeypatch.setattr("hscc_daemon.verify._generation_is_advancing",
                            lambda node, port, window=20.0: False)
        serving = self._serving(tmp_path, [{"role": "orchestrator",
                                            "nodes": ["192.0.2.1"],
                                            "port": 8000}])
        r = check_chat_roundtrip(serving_path=serving, probe=probe)
        assert r["ok"] is False
        assert "closed_early" in r["detail"]


class TestCheckPluginPayload:
    """check_plugin_payload — installed payload must match what the repo deploys."""

    def _tree(self, root, plugin, files):
        base = root / plugin
        base.mkdir(parents=True)
        for rel, content in files.items():
            p = base / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        return str(root)

    def test_ok_installed_matches_repo(self, tmp_path):
        from hscc_daemon.verify import check_plugin_payload
        repo = self._tree(tmp_path / "repo", "hscc-commands",
                          {"__init__.py": "register('x')\n"})
        inst = self._tree(tmp_path / "plugins", "hscc-commands",
                          {"__init__.py": "register('x')\n"})
        r = check_plugin_payload(repo_root=repo, plugins_dir=inst,
                                 names=["hscc-commands"])
        assert r["ok"] is True

    def test_default_scope_derives_from_install_payload(self, tmp_path):
        """names=None must follow install_payload.DEFAULT_PAYLOAD, not re-glob.

        The old `hscc-*` glob wrongly flagged hscc-cli (the CLI source, NOT a
        plugin) as "merged but not deployed" on every real run — making verify
        always fail. The default scope must come from the single source of
        truth bootstrap deploys (DEFAULT_PAYLOAD): include hscc_daemon
        (underscore), exclude hscc-cli (not deployable).
        """
        from hscc_daemon.verify import check_plugin_payload
        # Fake repo root: bootstrap defines the canonical payload.
        repo = tmp_path / "repo"
        boot = repo / "hscc-bootstrap"
        boot.mkdir(parents=True)
        (boot / "install_payload.py").write_text(
            "DEFAULT_PAYLOAD = ['hscc_daemon', 'hscc-commands', 'hscc-cli']\n")
        (repo / "hscc_daemon").mkdir(parents=True)
        (repo / "hscc_daemon" / "__init__.py").write_text("x = 1\n")
        (repo / "hscc-commands").mkdir(exist_ok=True)
        # Plant installed counterparts for the deployable ones; hscc-cli has
        # none but must NOT be flagged because it is not in DEFAULT_PAYLOAD.
        inst = tmp_path / "plugins"
        (inst / "hscc_daemon").mkdir(parents=True)
        (inst / "hscc_daemon" / "__init__.py").write_text("x = 1\n")
        (inst / "hscc-commands").mkdir(parents=True)
        (inst / "hscc-commands" / "__init__.py").write_text(
            "register('workers-up')\nregister('cluster-restart')\nregister('template')\n")
        r = check_plugin_payload(repo_root=str(repo), plugins_dir=str(inst))
        # Covers hscc_daemon + hscc-commands; hscc-cli must be excluded. If
        # hscc-cli were wrongly included, it would be flagged (merged but not
        # deployed) and ok would be False — so ok==True alone proves exclusion.
        assert r["ok"] is True
        assert "hscc-cli" not in r["detail"]

    def test_default_scope_fails_nondeployed_plugin(self, tmp_path):
        """A deployable plugin (in DEFAULT_PAYLOAD) with no install fails."""
        from hscc_daemon.verify import check_plugin_payload
        repo = tmp_path / "repo"
        boot = repo / "hscc-bootstrap"
        boot.mkdir(parents=True)
        (boot / "install_payload.py").write_text(
            "DEFAULT_PAYLOAD = ['hscc_daemon']\n")
        (repo / "hscc_daemon").mkdir(parents=True)
        (repo / "hscc_daemon" / "__init__.py").write_text("x = 1\n")
        inst = str(tmp_path / "plugins")  # empty — nothing installed
        r = check_plugin_payload(repo_root=str(repo), plugins_dir=inst)
        assert r["ok"] is False
        assert "merged but not deployed" in r["detail"]

    def test_fail_repo_not_deployed(self, tmp_path):
        from hscc_daemon.verify import check_plugin_payload
        repo = self._tree(tmp_path / "repo", "hscc-roles",
                          {"__init__.py": "register('x')\n"})
        inst_dir = str(tmp_path / "plugins")  # empty — nothing installed
        r = check_plugin_payload(repo_root=repo, plugins_dir=inst_dir,
                                 names=["hscc-roles"])
        assert r["ok"] is False
        assert "merged but not deployed" in r["detail"]
        assert r["next_step"]

    def test_resource_only_dir_not_flagged(self, tmp_path):
        """assets/ (only .png) ships no deployable payload — must be skipped.

        Without this, verify flags resource-only dirs like assets/ and configs/
        as 'merged but not deployed' even on a correctly deployed system,
        because their files (.png, .template) never count as payload. That
        would make plugin_payload fail on every healthy run.
        """
        from hscc_daemon.verify import check_plugin_payload
        repo = self._tree(tmp_path / "repo", "assets", {"hscc.png": "binary"})
        # installed side matches — also only hscc.png
        self._tree(tmp_path / "plugins", "assets", {"hscc.png": "binary"})
        r = check_plugin_payload(repo_root=str(tmp_path / "repo"),
                                 plugins_dir=str(tmp_path / "plugins"),
                                 names=["assets"])
        # Nothing deployable in assets ⇒ not a plugin_payload failure
        assert r["ok"] is True
        assert "merged but not deployed" not in r["detail"]

    def test_resource_only_dir_skipped_not_checked(self, tmp_path):
        """A mixed payload (real plugin + resource-only dir) only counts the plugin."""
        from hscc_daemon.verify import check_plugin_payload
        repo_root = tmp_path / "repo"
        # hscc-commands plugin
        (repo_root / "hscc-commands").mkdir(parents=True)
        (repo_root / "hscc-commands" / "__init__.py").write_text(
            "register('workers-up')\n")
        # resource-only dir
        (repo_root / "assets").mkdir(parents=True)
        (repo_root / "assets" / "hscc.png").write_text("binary")
        plugins = tmp_path / "plugins"
        (plugins / "hscc-commands").mkdir(parents=True)
        (plugins / "hscc-commands" / "__init__.py").write_text(
            "register('workers-up')\n")
        (plugins / "assets").mkdir(parents=True)
        (plugins / "assets" / "hscc.png").write_text("binary")
        r = check_plugin_payload(repo_root=str(repo_root),
                                 plugins_dir=str(plugins),
                                 names=["hscc-commands", "assets"])
        # assets ships no deployable payload ⇒ must not fail the check.
        assert r["ok"] is True
        assert "merged but not deployed" not in r["detail"]

    def test_fail_installed_differs_from_repo(self, tmp_path):
        from hscc_daemon.verify import check_plugin_payload
        repo = self._tree(tmp_path / "repo", "hscc-commands",
                          {"__init__.py": "register('newcmd')\n"})
        inst = self._tree(tmp_path / "plugins", "hscc-commands",
                          {"__init__.py": "register('oldcmd')\n"})
        r = check_plugin_payload(repo_root=repo, plugins_dir=inst,
                                 names=["hscc-commands"])
        assert r["ok"] is False
        assert "__init__.py" in r["detail"]

    def test_fail_test_files_ignored(self, tmp_path):
        """tests/ and __pycache__ are NOT payload — they must not cause a diff."""
        from hscc_daemon.verify import check_plugin_payload
        repo = self._tree(
            tmp_path / "repo", "hscc-commands",
            {"__init__.py": "register('x')\n",
             "tests/test_cmd.py": "def test():\n    pass\n",
             "__pycache__/hscc.cpython.pyc": "junk"})
        inst = self._tree(
            tmp_path / "plugins", "hscc-commands",
            {"__init__.py": "register('x')\n"})
        r = check_plugin_payload(repo_root=repo, plugins_dir=inst,
                                 names=["hscc-commands"])
        assert r["ok"] is True


    def test_deployed_vs_released_still_fires_where_plugin_payload_self_approves(
            self, tmp_path):
        """GAP-E-2 regression: verify run FROM the deployed tree self-approves
        in check_plugin_payload (its repo side == _repo_root() == the same
        tree) yet the deployed-vs-released check still names the drift."""
        from hscc_daemon.verify import check_deployed_vs_released, check_plugin_payload
        deployed = tmp_path / "plugins"
        self._tree(deployed, "hscc-commands", {"__init__.py": "OLD\n"})
        keg = tmp_path / "keg"
        (keg / "hscc-bootstrap").mkdir(parents=True)
        (keg / "hscc-bootstrap" / "install_payload.py").write_text(
            "DEFAULT_PAYLOAD = ['hscc-commands']\n")
        (keg / "VERSION").write_text("2.15.0\n")
        self._tree(keg, "hscc-commands", {"__init__.py": "NEW\n"})
        # The old check, run with repo_root == deployed tree: self-diff ⇒ green.
        self_approves = check_plugin_payload(
            repo_root=str(deployed), plugins_dir=str(deployed),
            names=["hscc-commands"])
        assert self_approves["ok"] is True  # documents the self-approval hole
        # The new check compares against the RELEASED payload ⇒ names the file.
        r = check_deployed_vs_released(deployed_dir=str(deployed),
                                       released_root=str(keg))
        assert r["ok"] is False
        assert "hscc-commands/__init__.py" in r["detail"]
        assert "2.15.0" in r["detail"]


class TestCheckDeployedVsReleased:
    """GAP-E-2 (audit E t_f7d94a76): deployed-vs-RELEASED drift detector.

    The released side is a fake keg tree (tmp_path) whose
    hscc-bootstrap/install_payload.py declares DEFAULT_PAYLOAD — exactly the
    shape of <Cellar>/hscc/<ver>/libexec/hscc. Nothing here touches the real
    ~/.hermes tree or the real brew keg: deployed_dir/released_root/
    preserve_manifest are pinned per-test, and the acceptance test redirects
    HOME so the check's default paths resolve under tmp.
    """

    def _keg(self, tmp_path, payload=("hscc-commands",), files=None,
             version="2.15.0"):
        keg = tmp_path / "keg"
        (keg / "hscc-bootstrap").mkdir(parents=True)
        (keg / "hscc-bootstrap" / "install_payload.py").write_text(
            f"DEFAULT_PAYLOAD = {list(payload)!r}\n")
        (keg / "VERSION").write_text(version + "\n")
        for rel, content in (files or {}).items():
            p = keg / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        return str(keg)

    def _deployed(self, tmp_path, files):
        d = tmp_path / "plugins"
        for rel, content in files.items():
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        return str(d)

    def test_matching_tree_is_clean(self, tmp_path):
        from hscc_daemon.verify import check_deployed_vs_released
        body = 'register("workers-up")\n'
        keg = self._keg(tmp_path, files={"hscc-commands/__init__.py": body})
        dep = self._deployed(tmp_path, {"hscc-commands/__init__.py": body})
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is True
        assert r["name"] == "deployed_vs_released"

    def test_drifted_file_is_named(self, tmp_path):
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path,
                        files={"hscc-commands/__init__.py": "NEW\n"})
        dep = self._deployed(tmp_path, {"hscc-commands/__init__.py": "OLD\n"})
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is False
        assert "hscc-commands/__init__.py" in r["detail"]
        assert "2.15.0" in r["detail"]
        assert r["next_step"]

    def test_missing_file_is_named(self, tmp_path):
        """The audit-E shape: released payload ships a file the deployed tree
        lacks (orch_waker.py vs the 2.14.0 deploy) — must be named, not waved."""
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=("hscc_daemon",), files={
            "hscc_daemon/__init__.py": "x = 1\n",
            "hscc_daemon/orch_waker.py": "def wake():\n    pass\n"})
        dep = self._deployed(tmp_path, {"hscc_daemon/__init__.py": "x = 1\n"})
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is False
        assert "hscc_daemon/orch_waker.py" in r["detail"]

    def test_extra_file_is_named(self, tmp_path):
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, files={"hscc-commands/__init__.py": "A\n"})
        dep = self._deployed(tmp_path, {
            "hscc-commands/__init__.py": "A\n",
            "hscc-commands/operator_hack.py": "hack\n"})
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is False
        assert "hscc-commands/operator_hack.py" in r["detail"]
        assert "extra" in r["detail"]

    def test_preserved_file_reports_known_preserved_not_fail(self, tmp_path):
        """GAP-E-1 pin ⇒ reported as KNOWN-PRESERVED and ok stays True."""
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=("hscc_daemon",),
                        files={"hscc_daemon/kanban_cli.py": "RELEASED\n"})
        dep = self._deployed(tmp_path,
                             {"hscc_daemon/kanban_cli.py": "OPERATOR\n"})
        manifest = tmp_path / "preserved.json"
        manifest.write_text(json.dumps({"preserved": [
            {"plugin": "hscc_daemon", "path": "kanban_cli.py"}]}))
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg,
                                       preserve_manifest=str(manifest))
        assert r["ok"] is True
        assert "known-preserved" in r["detail"]
        assert "hscc_daemon/kanban_cli.py" in r["detail"]
        assert "differs from released payload" not in r["detail"]

    def test_preserved_manifest_default_location(self, tmp_path):
        """An explicit manifest at <plugins_dir>/../plugins-backups/preserved.json
        pins files even when no .drifted.bak-* copy matches."""
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=("hscc_daemon",),
                        files={"hscc_daemon/kanban_cli.py": "RELEASED\n"})
        dep = self._deployed(tmp_path,
                             {"hscc_daemon/kanban_cli.py": "OPERATOR\n"})
        backups = tmp_path / "plugins-backups"
        backups.mkdir()
        (backups / "preserved.json").write_text(
            json.dumps(["hscc_daemon/kanban_cli.py"]))  # bare string form
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is True
        assert "known-preserved" in r["detail"]

    def test_gap_e1_drifted_backup_is_known_preserved_without_manifest(
            self, tmp_path):
        """The real GAP-E-1 artifact: the guard preserved this exact content
        into plugins-backups/hscc_daemon.drifted.bak-<ts>/ — the deployed file
        hash-matches the preserved copy ⇒ KNOWN-PRESERVED, ok stays True, no
        manifest required."""
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=("hscc_daemon",),
                        files={"hscc_daemon/kanban_cli.py": "RELEASED\n"})
        dep = self._deployed(tmp_path,
                             {"hscc_daemon/kanban_cli.py": "OPERATOR\n"})
        bak = tmp_path / "plugins-backups" / "hscc_daemon.drifted.bak-20261101-120000"
        (bak / "kanban_cli.py").parent.mkdir(parents=True)
        (bak / "kanban_cli.py").write_text("OPERATOR\n")  # what was preserved
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is True
        assert "known-preserved" in r["detail"]
        # Drifted AFTER the preserve (content no longer matches any preserved
        # copy) ⇒ real drift again, must fail.
        (tmp_path / "plugins" / "hscc_daemon" / "kanban_cli.py").write_text(
            "OPERATOR-v2\n")
        r2 = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r2["ok"] is False
        assert "hscc_daemon/kanban_cli.py" in r2["detail"]

    def test_pin_with_hash_drifted_since_pin_still_preserved_but_annotated(
            self, tmp_path):
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=("hscc_daemon",),
                        files={"hscc_daemon/k.py": "RELEASED\n"})
        dep = self._deployed(tmp_path, {"hscc_daemon/k.py": "OPERATOR2\n"})
        manifest = tmp_path / "p.json"
        manifest.write_text(json.dumps({"preserved": [
            {"plugin": "hscc_daemon", "path": "k.py",
             "sha256": "0" * 64}]}))
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg,
                                       preserve_manifest=str(manifest))
        assert r["ok"] is True
        assert "deployed changed since pin" in r["detail"]

    def test_no_release_installed_is_unverified_not_fail(self, tmp_path,
                                                         monkeypatch):
        """Dev checkout without a brew keg ⇒ ok=None (UNVERIFIED), never a
        false failure — verify's contract for not-evaluable."""
        from hscc_daemon.verify import check_deployed_vs_released
        monkeypatch.delenv("HSCC_RELEASED_PAYLOAD", raising=False)
        dep = self._deployed(tmp_path, {"hscc-commands/__init__.py": "A\n"})
        r = check_deployed_vs_released(deployed_dir=dep,
                                       released_root=str(tmp_path / "nope"))
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_env_override_authoritative(self, tmp_path, monkeypatch):
        """$HSCC_RELEASED_PAYLOAD points the check at any released payload."""
        from hscc_daemon.verify import check_deployed_vs_released
        body = "SAME\n"
        keg = self._keg(tmp_path, files={"hscc-commands/__init__.py": body})
        dep = self._deployed(tmp_path, {"hscc-commands/__init__.py": body})
        monkeypatch.setenv("HSCC_RELEASED_PAYLOAD", keg)
        r = check_deployed_vs_released(deployed_dir=dep)
        assert r["ok"] is True

    def test_deployed_side_manifest_is_scoped(self, tmp_path):
        """Path scope comes from the DEPLOYED tree's manifest — the deployed
        install_payload.py is what actually deployed these files, so whatever
        it lists is what gets diffed (the audit-E split-tree shape)."""
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=["hscc-commands"],
                        files={"hscc-commands/__init__.py": "A\n"})
        dep = self._deployed(tmp_path, {
            "hscc-commands/__init__.py": "A\n",
            # NOT in the keg manifest, but IS in the deployed manifest below:
            "hscc_daemon/extra.py": "deployed-only\n"})
        boot = tmp_path / "plugins" / "hscc-bootstrap"
        boot.mkdir(parents=True)
        (boot / "install_payload.py").write_text(
            "DEFAULT_PAYLOAD = ['hscc-commands', 'hscc_daemon']\n")
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        # hscc_daemon/extra.py is now in scope ⇒ named as extra drift.
        assert r["ok"] is False
        assert "hscc_daemon/extra.py" in r["detail"]

    def test_acceptance_under_redirected_home(self, tmp_path, monkeypatch):
        """Card acceptance: under a REDIRECTED HOME, a deployed file that has
        drifted from the payload is NAMED by the detector using only the
        check's own defaults (no explicit deployed_dir), and a matching tree
        is clean. The fake released payload is injected via the env override
        — never the real keg."""
        from hscc_daemon.verify import check_deployed_vs_released
        fake_home = tmp_path / "home"
        plugins = fake_home / ".hermes" / "plugins"
        body = "released bytes\n"
        (plugins / "hscc-commands").mkdir(parents=True)
        (plugins / "hscc-commands" / "__init__.py").write_text(body)
        (plugins / "hscc-bootstrap").mkdir()
        (plugins / "hscc-bootstrap" / "install_payload.py").write_text(
            "DEFAULT_PAYLOAD = ['hscc-commands']\n")
        keg = self._keg(tmp_path, files={"hscc-commands/__init__.py": body})
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("HSCC_RELEASED_PAYLOAD", keg)
        clean = check_deployed_vs_released()
        assert clean["ok"] is True
        # Operator edits one deployed file ⇒ the check NAMES it.
        (plugins / "hscc-commands" / "__init__.py").write_text("edited!\n")
        r = check_deployed_vs_released()
        assert r["ok"] is False
        assert "hscc-commands/__init__.py" in r["detail"]

    def test_single_file_payload_entry_drift(self, tmp_path):
        """VERSION/README-style single-file payload entries are compared too."""
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, payload=["VERSION"],
                        files={"VERSION": "2.15.0\n"})
        dep = self._deployed(tmp_path, {"VERSION": "2.14.0\n"})
        r = check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        assert r["ok"] is False
        assert "VERSION" in r["detail"]

    def test_read_only_never_writes_deployed_tree(self, tmp_path):
        """The check must not modify the deployed tree (card: read-only)."""
        import hashlib
        from hscc_daemon.verify import check_deployed_vs_released
        keg = self._keg(tmp_path, files={"hscc-commands/__init__.py": "N\n"})
        dep = self._deployed(tmp_path, {"hscc-commands/__init__.py": "O\n"})
        before = sorted(
            (os.path.relpath(os.path.join(dp, f), dep),
             hashlib.sha256(open(os.path.join(dp, f), 'rb').read()).hexdigest())
            for dp, _d, fs in os.walk(dep) for f in fs)
        check_deployed_vs_released(deployed_dir=dep, released_root=keg)
        after = sorted(
            (os.path.relpath(os.path.join(dp, f), dep),
             hashlib.sha256(open(os.path.join(dp, f), 'rb').read()).hexdigest())
            for dp, _d, fs in os.walk(dep) for f in fs)
        assert before == after
        # ...and no manifest/backups were created anywhere under tmp root.
        assert not (tmp_path / "plugins-backups").exists()


def _registry_yaml(projects):
    """Render a flightdeck registry.yaml body for project names ``projects``."""
    lines = ["projects:"]
    for name in projects:
        lines.append(f"- name: {name}")
        lines.append(f"  repo: /tmp/{name}")
    return "\n".join(lines) + "\n"


class TestCheckProjectChatReady:
    """check_project_chat_ready — the continuous 'can't be un-chattable' guard.

    All four invariants from the card, driven against temp dirs so the live
    runtime is never touched (read-only check, injectable paths):
      - all-good fixture -> ok True
      - missing profile -> ok False, names project + "profile"
      - profile but no session -> ok False, names project + "session"
      - no registry / no profiles dir -> ok None, NOT False
    """

    def _call(self, tmp_path, registry_content, profiles_with_sessions):
        """Build a temp registry + profiles dir and run the check.

        ``registry_content`` — raw YAML for the registry file, or None to omit
            the registry entirely.
        ``profiles_with_sessions`` — {profile_name: [session titles]} planted
            as profile dirs with a state.db per profile.
        """
        registry_path = None
        if registry_content is not None:
            registry_path = tmp_path / "registry.yaml"
            registry_path.write_text(registry_content)
        profiles_dir = tmp_path / "profiles"
        for prof, titles in (profiles_with_sessions or {}).items():
            dir_ = profiles_dir / prof
            dir_.mkdir(parents=True, exist_ok=True)
            if titles:
                _make_state_db_with_session(dir_ / "state.db", titles[0])
        from hscc_daemon.verify import check_project_chat_ready
        kwargs = {}
        if registry_path is not None:
            kwargs["registry_path"] = str(registry_path)
        if profiles_with_sessions is not None:
            kwargs["profiles_dir"] = str(profiles_dir)
        return check_project_chat_ready(**kwargs)

    def test_ok_all_good(self, tmp_path):
        """Every project has its <name>-orch profile + titled session -> True."""
        r = self._call(
            tmp_path,
            _registry_yaml(["alpha", "beta"]),
            {"alpha-orch": ["alpha"], "beta-orch": ["beta"]})
        assert r["name"] == "project_chat_ready"
        assert r["ok"] is True
        assert "2 registered projects" in r["detail"]

    def test_fail_missing_profile(self, tmp_path):
        """A project whose <name>-orch profile dir is absent -> False + 'profile'."""
        r = self._call(
            tmp_path,
            _registry_yaml(["alpha", "beta"]),
            {"alpha-orch": ["alpha"]})  # beta-orch profile missing
        assert r["ok"] is False
        assert "beta" in r["detail"] and "profile" in r["detail"]

    def test_fail_profile_but_no_session(self, tmp_path):
        """Profile present but no state.db session titled <name> -> False + 'session'."""
        r = self._call(
            tmp_path,
            _registry_yaml(["alpha"]),
            {"alpha-orch": []})  # profile dir exists, no titled session
        assert r["ok"] is False
        assert "alpha" in r["detail"] and "session" in r["detail"]

    def test_fail_reports_every_project_not_just_first(self, tmp_path):
        """detail must name EVERY failing project AND both halves (profile/session)."""
        r = self._call(
            tmp_path,
            _registry_yaml(["alpha", "beta", "gamma"]),
            {"alpha-orch": ["alpha"],   # passes
             "beta-orch": []})           # profile present, no session -> 'session'
                                         # gamma: profile absent -> 'profile'
        assert r["ok"] is False
        for name in ("beta", "gamma"):
            assert name in r["detail"]
        assert "profile" in r["detail"] and "session" in r["detail"]

    def test_no_registry_unverified(self, tmp_path):
        """No registry file -> ok None, NOT False."""
        from hscc_daemon.verify import check_project_chat_ready
        r = check_project_chat_ready(
            registry_path=str(tmp_path / "nope.yaml"),
            profiles_dir=str(tmp_path / "profiles"))
        assert r["ok"] is None

    def test_no_profiles_dir_unverified(self, tmp_path):
        """No profiles dir -> ok None, NOT False."""
        registry = tmp_path / "registry.yaml"
        registry.write_text(_registry_yaml(["alpha"]))
        from hscc_daemon.verify import check_project_chat_ready
        r = check_project_chat_ready(
            registry_path=str(registry),
            profiles_dir=str(tmp_path / "no-profiles"))
        assert r["ok"] is None

    def test_no_projects_ok(self, tmp_path):
        """Empty registry (projects: []) -> ok True, nothing to verify."""
        r = self._call(
            tmp_path,
            "projects: []\n",
            {"alpha-orch": []})
        assert r["ok"] is True
        assert "nothing to verify" in r["detail"]

    # ── W1-3: the DEFAULT resolves through the product resolver (HSCC_REGISTRY
    # env > home default), not a home-only chain. These are the only tests
    # that exercise the default at all — every test above passes an explicit
    # registry_path — and each stays hermetic via monkeypatched env/HOME.

    def test_default_honours_hscc_registry_env(self, tmp_path, monkeypatch):
        """No registry_path + HSCC_REGISTRY set -> verifies the ENV registry.

        Pre-fix the check resolved home-only and never saw this file: on a CI
        host (no live registry) it returned UNVERIFIED here, and on a host
        carrying a live ~/.flightdeck it silently verified THAT registry —
        the W1-3 defect (a home provisioned from an env-pointed registry
        checked against the wrong project set, or nothing).
        """
        registry = tmp_path / "env-registry.yaml"
        registry.write_text(_registry_yaml(["alpha"]))
        monkeypatch.setenv("HSCC_REGISTRY", str(registry))
        prof = tmp_path / "profiles" / "alpha-orch"
        prof.mkdir(parents=True)
        _make_state_db_with_session(prof / "state.db", "alpha")
        from hscc_daemon.verify import check_project_chat_ready
        r = check_project_chat_ready(profiles_dir=str(tmp_path / "profiles"))
        assert r["ok"] is True, r["detail"]

    def test_default_explicit_kwarg_beats_env(self, tmp_path, monkeypatch):
        """Explicit registry_path keeps precedence over HSCC_REGISTRY."""
        decoy = tmp_path / "decoy.yaml"
        decoy.write_text(_registry_yaml(["decoy"]))  # would fail: no decoy-orch
        good = tmp_path / "good.yaml"
        good.write_text(_registry_yaml(["alpha"]))
        monkeypatch.setenv("HSCC_REGISTRY", str(decoy))
        prof = tmp_path / "profiles" / "alpha-orch"
        prof.mkdir(parents=True)
        _make_state_db_with_session(prof / "state.db", "alpha")
        from hscc_daemon.verify import check_project_chat_ready
        r = check_project_chat_ready(registry_path=str(good),
                                     profiles_dir=str(tmp_path / "profiles"))
        assert r["ok"] is True, r["detail"]

    def test_default_empty_env_counts_unset(self, tmp_path, monkeypatch):
        """Empty HSCC_REGISTRY behaves as unset -> home default (fake HOME).

        Pins the resolver's ``or``-chain semantics THROUGH the check: an
        exported-but-empty variable must not resolve to "" and must land on
        <fake HOME>/.flightdeck/registry.yaml (absent -> honest UNVERIFIED
        naming the fake path — the check never reads a real home here).
        """
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("HSCC_REGISTRY", "")
        from hscc_daemon.verify import check_project_chat_ready
        r = check_project_chat_ready(profiles_dir=str(tmp_path / "profiles"))
        assert r["ok"] is None
        assert str(fake_home / ".flightdeck" / "registry.yaml") in r["detail"]

    def test_default_resolver_unavailable_is_unverified(self, tmp_path, monkeypatch):
        """No hscc-roles tree + no registry_path -> ok None, never a guess.

        The loader failing must surface UNVERIFIED with an honest detail —
        NOT a fallback to a home-only path (that silent fallback would
        re-create the very seam divergence this fix closes).
        """
        from hscc_daemon import verify
        monkeypatch.delenv("HSCC_REGISTRY", raising=False)
        # Force the loader's every path to miss: cached modules dropped, the
        # real hscc-roles dir removed from sys.path (a sibling test may have
        # inserted it), and _repo_root pointed at an empty dir.
        for name in ("orchestrators", "generator", "rolelib", "main_orch",
                     "orch_subscribe"):
            monkeypatch.delitem(sys.modules, name, raising=False)
        real_roles = os.path.join(verify._repo_root(), "hscc-roles")
        monkeypatch.setattr(
            sys, "path",
            [p for p in sys.path if os.path.abspath(p) != real_roles])
        monkeypatch.setattr(verify, "_repo_root",
                            lambda: str(tmp_path / "no-tree"))
        r = verify.check_project_chat_ready(
            profiles_dir=str(tmp_path / "profiles"))
        assert r["ok"] is None
        assert "cannot resolve the registry default" in r["detail"]


# ── provider_routing: no direct fleet node in any hermes config under uniform_pool ──

class TestCheckProviderRouting:
    """`check_provider_routing` — while the applied template is uniform_pool,
    NO hermes config (root + every profile) may aim base_url / providers /
    fallback_providers / auxiliary entries at a fleet node; the proxy
    (loopback) is hermes' only chat route. Fleet node set comes from sparkrun's
    own host resolution (injected here; the seam itself is pinned too).
    Pure-read: the check never rewrites anything."""

    NODE = "192.0.2.1"
    NODE2 = "192.0.2.2"
    NODE_URL = "http://192.0.2.1:8000/v1"

    def _state(self, tmp_path, uniform=True):
        p = tmp_path / "applied_template.json"
        p.write_text(json.dumps({"template": "t",
                                 "uniform_pool": bool(uniform)}))
        return str(p)

    def _cfg(self, tmp_path, name, cfg, raw=None):
        """Write a config.yaml for `name` ("root" -> tmp/config.yaml,
        otherwise tmp/profiles/<name>/config.yaml); return its path."""
        import yaml
        if name == "root":
            path = tmp_path / "config.yaml"
        else:
            d = tmp_path / "profiles" / name
            d.mkdir(parents=True, exist_ok=True)
            path = d / "config.yaml"
        path.write_text(raw if raw is not None else yaml.safe_dump(cfg))
        return str(path)

    def _check(self, tmp_path, **kw):
        from hscc_daemon.verify import check_provider_routing
        # Only plant the default state when the caller did not supply one —
        # setdefault would still EVALUATE (and write) the default first and
        # clobber the caller's planted file, since both live at the same path.
        if "applied_state_path" not in kw:
            kw["applied_state_path"] = self._state(tmp_path)
        kw.setdefault("fleet_hosts", {self.NODE, self.NODE2})
        kw.setdefault("profiles_dir", str(tmp_path / "profiles"))
        return check_provider_routing(**kw)

    # ── fail paths ──────────────────────────────────────────────────────────
    def test_root_config_node_url_fails(self, tmp_path):
        cfg = self._cfg(tmp_path, "root",
                        {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is False
        assert r["name"] == "provider_routing"
        assert "model.base_url" in r["detail"]
        assert self.NODE in r["detail"]

    def test_provider_entry_node_url_fails(self, tmp_path):
        cfg = self._cfg(tmp_path, "root",
                        {"providers": [{"name": "custom",
                                        "base_url": self.NODE_URL}]})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is False
        assert "providers" in r["detail"]

    def test_fallback_providers_node_url_fails(self, tmp_path):
        cfg = self._cfg(tmp_path, "root",
                        {"fallback_providers": [{"name": "fb",
                                                 "base_url": self.NODE_URL}]})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is False
        assert "fallback_providers" in r["detail"]

    def test_fallback_providers_url_key_variant_fails(self, tmp_path):
        """Fallback chains store the address under base_url OR url depending
        on hermes version — both spellings are scanned."""
        cfg = self._cfg(tmp_path, "root",
                        {"fallback_providers": [{"name": "fb",
                                                 "url": self.NODE_URL}]})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is False
        assert "url" in r["detail"]

    def test_auxiliary_block_node_url_fails(self, tmp_path):
        cfg = self._cfg(tmp_path, "root",
                        {"auxiliary": {"compression":
                                       {"base_url": self.NODE_URL}}})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is False
        assert "auxiliary.compression.base_url" in r["detail"]

    def test_profile_variant_also_scanned(self, tmp_path):
        """profiles_dir override (like check_profile_endpoints) — the offending
        url lives in a PROFILE, the root config is clean."""
        root = self._cfg(tmp_path, "root", {"model": {
            "base_url": "http://localhost:4000/v1"}})
        self._cfg(tmp_path, "worker-01", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=root)
        assert r["ok"] is False
        assert "profile:worker-01" in r["detail"]

    def test_every_finding_reported_not_just_first(self, tmp_path):
        self._cfg(tmp_path, "bad-a", {"model": {"base_url": self.NODE_URL}})
        self._cfg(tmp_path, "bad-b", {"model": {"base_url":
                                                f"http://{self.NODE2}:8001/v1"}})
        root = self._cfg(tmp_path, "root", {"model": {
            "base_url": "http://localhost:4000/v1"}})
        r = self._check(tmp_path, config=root)
        assert r["ok"] is False
        assert "2 direct node endpoint(s)" in r["detail"]
        assert "profile:bad-a" in r["detail"] and "profile:bad-b" in r["detail"]

    # ── pass paths ──────────────────────────────────────────────────────────
    def test_localhost_proxy_passes(self, tmp_path):
        cfg = self._cfg(tmp_path, "root", {
            "model": {"base_url": "http://localhost:4000/v1"},
            "providers": [{"name": "custom",
                           "base_url": "http://localhost:4000/v1"},
                          {"name": "family-coding",
                           "base_url": "http://127.0.0.1:4001/v1"}]})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is True
        assert "no fleet-node base_url" in r["detail"]

    def test_external_non_fleet_host_passes(self, tmp_path):
        """A host the fleet does not run (e.g. api.openai.com) is not this
        guard's problem — profile_endpoints owns 'unknown endpoint'."""
        cfg = self._cfg(tmp_path, "root", {"providers": [
            {"name": "openai", "base_url": "https://api.openai.com/v1"}]})
        r = self._check(tmp_path, config=cfg)
        assert r["ok"] is True

    # ── skip / unverified paths ─────────────────────────────────────────────
    def test_non_uniform_template_skips(self, tmp_path):
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg,
                        applied_state_path=self._state(tmp_path, uniform=False))
        assert r["ok"] is True
        assert "skipped" in r["detail"]

    def test_pre_flag_state_skips(self, tmp_path):
        """An applied state written before uniform_pool was recorded reads as
        non-uniform → skip (documented), never a false fail."""
        p = tmp_path / "applied_template.json"
        p.write_text(json.dumps({"template": "old"}))
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg, applied_state_path=str(p))
        assert r["ok"] is True
        assert "skipped" in r["detail"]

    def test_missing_state_unverified(self, tmp_path):
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg,
                        applied_state_path=str(tmp_path / "nope.json"))
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_corrupt_state_unverified(self, tmp_path):
        p = tmp_path / "applied_template.json"
        p.write_text("{not json")
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg, applied_state_path=str(p))
        assert r["ok"] is None

    def test_empty_fleet_hosts_unverified_not_pass(self, tmp_path):
        """An EMPTY resolved node set is 'we could not look', not 'the fleet
        is empty' — fail-closed (the v1.15.0 docker-ps class)."""
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg, fleet_hosts=set())
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    # ── the sparkrun seam (sanctioned host resolution, injectable) ─────────
    def test_fleet_hosts_come_from_sparkrun_seam(self, tmp_path):
        """No injected fleet_hosts → the check resolves them by running
        sparkrun's own host resolution under sparkrun's venv python: argv is
        [venv_python, '-c', script], the script calls resolve_hosts (NOT
        template yaml parsing, NOT ssh)."""
        seen = {}

        def fake_run(argv, timeout):
            seen["argv"] = argv
            return 0, json.dumps([self.NODE, self.NODE2])
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg, fleet_hosts=None,
                        venv_python="/fake/venv/bin/python", run=fake_run)
        assert r["ok"] is False
        assert seen["argv"][0] == "/fake/venv/bin/python"
        assert seen["argv"][1] == "-c"
        assert "resolve_hosts" in seen["argv"][2]
        assert "ssh" not in seen["argv"][2]

    def test_sparkrun_failure_is_unverified_not_pass(self, tmp_path):
        """Every failure mode of the seam — interpreter missing, exec error —
        is UNVERIFIED. The check never guesses a node set and never passes
        when it could not look."""
        from hscc_daemon import verify as v
        assert v._fleet_node_hosts(venv_python="") == \
            (None, "sparkrun venv python unavailable")
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg, fleet_hosts=None,
                        venv_python="/fake/python",
                        run=lambda argv, timeout: (_ for _ in ()).throw(
                            OSError("no exec")))
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_sparkrun_nonzero_exit_unverified(self, tmp_path):
        cfg = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        r = self._check(tmp_path, config=cfg, fleet_hosts=None,
                        venv_python="/fake/python",
                        run=lambda argv, timeout: (2, ""))
        assert r["ok"] is None
        assert "exited 2" in r["detail"]

    # ── pure-read guarantee ──────────────────────────────────────────────────
    def test_pure_read_never_touches_configs(self, tmp_path):
        import hashlib
        root = self._cfg(tmp_path, "root", {"model": {"base_url": self.NODE_URL}})
        prof = self._cfg(tmp_path, "worker", {"model": {
            "base_url": "http://localhost:4000/v1"}})
        before = {p: hashlib.sha256(open(p, "rb").read()).hexdigest()
                  for p in (root, prof)}
        r = self._check(tmp_path, config=root)
        assert r["ok"] is False           # found the violation...
        after = {p: hashlib.sha256(open(p, "rb").read()).hexdigest()
                 for p in (root, prof)}
        assert before == after            # ...and repaired NOTHING
