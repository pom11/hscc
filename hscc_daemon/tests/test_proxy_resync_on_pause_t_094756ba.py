"""A pause/resume re-syncs the :4000 route table — proven against a FAKE proxy.

WHY THIS EXISTS (t_094756ba)
----------------------------
Observed 2026-11-27: a worker was paused at 12:38 and the proxy on :4000 kept
listing FOUR backends per alias — the paused node was still routed to — until
someone ran ``sparkrun proxy sync`` BY HAND. Traffic was being routed at a
node hscc believed was parked. Nothing reconciled the pause overlay with the
route table; this file is the pin that says they can never drift apart
silently again: a confirmed pause ISSUES the sync, a clean resume ISSUES it
back, and each VERIFIES the live router rather than trusting anyone's report.

WHAT "ASSERT THE CALL" MEANS HERE
---------------------------------
Every pin below asserts the issued ``proxy sync`` argv and the state of the
fake table — never a log line. A log line is exactly how this defect would
survive a test: the pre-fix pause was not silent, it just never called.

THE FAKE IS CAUSAL, NOT SCRIPTED
--------------------------------
``FakeProxy`` owns three facts the way the real systems do: ``serve`` (what
the config could route), ``running`` (what actually answers right now), and
``routes`` (the LIVE table — a per-alias LIST, so a duplicate entry is
countable, which is what "4 backends per alias" is spelled as). Only the
fake sync writes ``routes``, and it reconciles against ``running`` the way sparkrun's does: a
paused node leaves the table because its STOP happened (handled by the fake
``stop`` command), and a resumed node returns because its ``run --ensure``
happened. No test pokes ``routes`` directly.

SAFETY (the no-live rule)
-------------------------
Fakes only; every host is TEST-NET-1 (RFC 5737, 192.0.2.x).
``serving.load_serving``, ``node_pause_exec.fetch_cluster_status``,
``util.run_cmd`` and ``health._proxy_backend_probe`` are all patched, so
nothing here reads the operator's config, asks a real sparkrun, or touches a
real :4000. The pause overlay lands in this test's tmp dir (autouse
``_isolate_hscc``), the same seal ``test_node_cli`` relies on — whose fleet
this file imports rather than restates.
"""

import json

import pytest

import hscc_daemon.hscc as unified
from hscc_daemon import health, node_pause_exec as npe, node_pauses, serving
from hscc_daemon import util
from hscc_daemon.tests.test_node_cli import SERVING, W4, fleet_payload, run

W4_HP = f"{W4}:8400"          # the only model on the solo worker node
SIBLING = "192.0.2.16:8400"   # another backend of the same alias, never touched

SERVE = {"worker-model": [W4_HP, SIBLING]}


def syncs_of(issued):
    """The issued argvs that ARE the route sync (argv[0] is resolved PATH
    by sparkrun_bin and deliberately not matched)."""
    return [c for c in issued if c[1:3] == ["proxy", "sync"]]


class FakeProxy:
    """Fake sparkrun proxy client and live route table (causal, see docstring)."""

    def __init__(self, serve, running, reconcile=True):
        self.serve = {a: list(hps) for a, hps in serve.items()}
        self.running = set(running)
        self.reconcile = reconcile
        self.issued = []
        self.reads = 0
        # Live table = what the proxy routes TODAY: registered AND running.
        self.routes = {a: [hp for hp in hps if hp in self.running]
                       for a, hps in self.serve.items()}

    # ── the commands a pause/resume may issue ──────────────────────────────
    def run(self, cmd, timeout=None, ready=None, **kw):
        argv = [str(c) for c in cmd]
        self.issued.append(argv)
        if argv[1:3] == ["proxy", "sync"]:
            return self._sync()
        node = argv[argv.index("--hosts") + 1] if "--hosts" in argv else ""
        nodes = {n for n in node.split(",") if n}
        if argv[1] == "stop":
            self.running = {hp for hp in self.running
                            if hp.rsplit(":", 1)[0] not in nodes}
        elif argv[1] == "run":
            for hps in self.serve.values():
                for hp in hps:
                    if hp.rsplit(":", 1)[0] in nodes:
                        self.running.add(hp)
        return {"ok": True, "output": "", "stderr": ""}

    def _sync(self):
        """``sparkrun proxy sync`` semantics: reconcile every alias against
        the workloads actually running; the only writer of ``routes``."""
        added = removed = 0
        for alias, registry in self.serve.items():
            cur = self.routes[alias]
            if self.reconcile:
                kept = [hp for hp in cur if hp in self.running]
                removed += len(cur) - len(kept)
                for hp in registry:
                    if hp in self.running and hp not in kept:
                        kept.append(hp)
                        added += 1
                cur = kept
            self.routes[alias] = cur
        return {"ok": True, "stderr": "", "output": json.dumps({
            "proxy_running": True, "changed": bool(added or removed),
            "added": added, "removed": removed})}

    # ── the live-router read (what /v1/model/info answers) ─────────────────
    def routes_view(self, *a, **kw):
        self.reads += 1
        return {"ok": True, "error": "",
                "backends": {hp for hps in self.routes.values() for hp in hps}}


@pytest.fixture
def proxy(monkeypatch):
    """The full seam set a verb can reach, all fakes."""
    p = FakeProxy(SERVE, [W4_HP, SIBLING])
    monkeypatch.setattr(serving, "load_serving", lambda path=None: SERVING)
    monkeypatch.setattr(npe, "fetch_cluster_status",
                        lambda: (fleet_payload(), None))
    monkeypatch.setattr(util, "run_cmd", p.run)
    monkeypatch.setattr(health, "_proxy_backend_probe", p.routes_view)
    monkeypatch.setattr(unified, "_stdin_is_tty", lambda: False)
    return p


class TestPauseRemovesTheBackend:
    """Acceptance 1 + 4: pause -> the sync IS CALLED, and the alias's backend
    list no longer contains the paused node."""

    def test_pause_issues_the_sync_and_the_paused_node_leaves_the_table(
            self, proxy):
        rc, out = run(["pause", W4, "--yes"])
        assert rc == 0, out
        assert len(syncs_of(proxy.issued)) == 1, \
            f"the pause did not CALL the sync (issued: {proxy.issued})"
        assert W4_HP not in proxy.routes["worker-model"], \
            "the paused node is still routed to — the 11-27 defect"
        assert SIBLING in proxy.routes["worker-model"], \
            "the sync must not evict a running backend"
        # Verified against the router read, not asserted away: the read ran.
        assert proxy.reads == 1
        assert "no longer routed" in out

    def test_a_sync_that_fails_fails_the_pause_and_SAYS_SO(self, proxy,
                                                            monkeypatch):
        calls = []
        real = proxy.run

        def run_cmd(cmd, **kw):
            calls.append([str(c) for c in cmd])
            if list(cmd)[1:3] == ["proxy", "sync"]:
                return {"ok": False, "stderr": "sparkrun: gateway update "
                                               "refused", "output": ""}
            return real(cmd, **kw)

        monkeypatch.setattr(util, "run_cmd", run_cmd)
        rc, out = run(["pause", W4, "--yes"])
        assert rc == 1, out
        assert "not reconciled" in out, out
        # The pause itself STANDS — the units are down and the heal paths
        # must still skip the node; only the route leg reports failure.
        assert node_pauses.paused(W4) is not None

    def test_a_router_that_never_drops_the_backend_is_a_named_failure(
            self, proxy):
        """The 11-27 shape at unit range: sync runs and claims success, but
        the LIVE router still lists the paused backend — the verb must fail
        on what the router says, not on what the sync claims."""
        proxy.reconcile = False          # the sync's own report stays "ok"
        rc, out = run(["pause", W4, "--yes"])
        assert rc == 1, out
        assert W4_HP in out, f"the leftover backend was not named: {out}"
        assert node_pauses.paused(W4) is not None


class TestResumeRestoresTheBackend:
    """Acceptance 2 + 3: resume brings the backend back, no duplicate, and
    two full cycles still leave exactly one entry."""

    def test_resume_brings_the_backend_back_exactly_once(self, proxy):
        assert run(["pause", W4, "--yes"])[0] == 0
        assert proxy.routes["worker-model"].count(W4_HP) == 0
        rc, out = run(["resume", W4, "--yes"])
        assert rc == 0, out
        assert proxy.routes["worker-model"].count(W4_HP) == 1, \
            f"resume must restore, not duplicate: {proxy.routes}"
        assert len(syncs_of(proxy.issued)) == 2, \
            "one sync per lifecycle action, pause AND resume"

    def test_two_pause_resume_cycles_leave_exactly_one_entry(self, proxy):
        for i in range(2):
            assert run(["pause", W4, "--yes"])[0] == 0, f"cycle {i} pause"
            assert proxy.routes["worker-model"].count(W4_HP) == 0
            assert run(["resume", W4, "--yes"])[0] == 0, f"cycle {i} resume"
            assert proxy.routes["worker-model"].count(W4_HP) == 1, \
                f"cycle {i} left a duplicate: {proxy.routes['worker-model']}"
        assert len(syncs_of(proxy.issued)) == 4

    def test_a_resume_whose_routes_never_converge_keeps_the_pause(
            self, proxy):
        """The clear stays gated on convergence: a node whose backend the
        router will not re-admit is NOT back in service, and keeping the
        pause is what makes the next resume retry the leg."""
        assert run(["pause", W4, "--yes"])[0] == 0
        proxy.reconcile = False          # the restart never re-appears
        rc, out = run(["resume", W4, "--yes"])
        assert rc == 1, out
        assert "did not converge" in out, out
        assert node_pauses.paused(W4) is not None, \
            "a non-converged resume must not clear the pause"


class TestHelperIsHonestAboutWhatItChecked:
    """sync_proxy_routes never claims more than it saw. Each branch is
    pinned at BOTH seams (run, routes) so no future edit can quietly make
    'issued' mean 'done'."""

    def _call(self, sync_result, routes_result=None, gone=(), present=(),
              reads=None):
        def run_cmd(cmd, timeout=None, **kw):
            return sync_result
        def routes():
            if reads is not None:
                reads.append(1)
            return routes_result if routes_result is not None else \
                {"ok": True, "backends": []}
        return npe.sync_proxy_routes(gone=gone, present=present,
                                     run=run_cmd, routes=routes)

    def test_a_failed_sync_is_a_failure_and_never_reads_the_router(self):
        reads = []
        res = self._call({"ok": False, "stderr": "sparkrun not found"},
                         reads=reads, gone=[W4_HP])
        assert res["ok"] is False and res["synced"] is False
        assert reads == [], "no sync — nothing to verify"

    def test_no_running_proxy_is_reported_not_claimed(self):
        reads = []
        res = self._call({"ok": True, "output": json.dumps(
            {"proxy_running": False})}, reads=reads)
        assert res["ok"] is True and res["verified"] is False
        assert "no running proxy" in res["note"]
        assert reads == []

    def test_an_unreadable_result_is_issued_but_not_verified(self):
        """Also THE hermetic branch: every Recorder-style fake in the other
        suites answers with empty stdout and lands here — issued, not
        verified, and NO router read."""
        reads = []
        res = self._call({"ok": True, "output": ""}, reads=reads)
        assert res["ok"] is True and res["verified"] is False
        assert "not verified" in res["note"]
        assert reads == []

    def test_a_router_that_cannot_be_asked_is_reported_not_claimed(self):
        res = self._call({"ok": True, "output": json.dumps(
            {"proxy_running": True})},
            {"ok": False, "error": "connection refused", "backends": []})
        assert res["ok"] is True and res["verified"] is False
        assert "could not be read" in res["note"]

    def test_a_leftover_backend_is_named_by_the_router_not_by_the_sync(self):
        res = self._call(
            {"ok": True, "output": json.dumps(
                {"proxy_running": True, "changed": False})},
            {"ok": True, "backends": [W4_HP]}, gone=[W4_HP])
        assert res["ok"] is False and res["verified"] is True
        assert res["stale"] == [W4_HP]

    def test_a_restored_backend_the_router_lacks_is_named(self):
        res = self._call(
            {"ok": True, "output": json.dumps(
                {"proxy_running": True})},
            {"ok": True, "backends": []}, present=[W4_HP])
        assert res["ok"] is False and res["missing"] == [W4_HP]

    def test_the_sync_argv_is_exactly_the_reconcile_command(self):
        issued = []

        def run_cmd(cmd, timeout=None, **kw):
            issued.append([str(c) for c in cmd])
            return {"ok": True, "output": json.dumps(
                {"proxy_running": True})}
        npe.sync_proxy_routes(run=run_cmd)
        assert issued[0][1:3] == ["proxy", "sync"], issued
        assert issued[0][3] == "--json"
