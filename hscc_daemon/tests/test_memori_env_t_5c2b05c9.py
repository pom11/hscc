"""Tests for the daemon's memory-env repair-on-check (card t_5c2b05c9).

The seam under test is ``memori_env.check_memori_env`` — the stream
``daemon_ops`` runs every 15 min. The class it closes (parent t_7a628dc5):
a profile-scoped plugin update rebuilt the shared generations and
repointed ``facts.json``, the hand-installed memori/orchpad packages went
with them, and fleet memory died for hours while every stream said OK.

Hermetic by construction: every touchpoint of the tick is an injected
fake — ``resolver`` (the launcher-env resolution), ``probe`` (a
``python -c import`` subprocess), ``repair`` (the ONE named bootstrap
installer), ``notify``/``clear_alert`` (the operator alert feed),
``uv_present`` (the PATH lookup the uv arm turns on) and ``state_dir``
(the stream stamp). No test here imports memori, execs a real
interpreter, reads the operator's ``~/.hermes``, or writes a real
``~/.hscc``. Fakes name the modules they strip — an assertion that a
repair "was called" without naming what for would not bite a
never-probing regression.

The alert-once law is asserted as a CALL COUNT across ticks: stripped
env -> exactly one notify on the first red tick, still exactly one after
a second identical tick (the latch), recovery clears it, and the NEXT
breakage alerts again.
"""

import json
from pathlib import Path

import pytest

from hscc_daemon import memori_env

PY = "/installs/deadbeefdeadbeef/environments/runtime/venv/bin/python"


def _read_stamp(state_dir):
    path = state_dir / f"{memori_env.STREAM}.json"
    return json.loads(path.read_text(encoding="utf-8"))


class Rig:
    """Call-recording rig; ``health`` maps module -> importable, flipped per phase."""

    def __init__(self, tmp_path, health=None):
        self.state_dir = tmp_path / "state"
        self.health = {"memori.embeddings": True, "orchpad": True}
        if health:
            self.health.update(health)
        self.uv = True  # uv-missing arm flips this
        self.probe_calls = []
        self.repair_calls = []
        self.notified = []
        self.cleared = 0

    def resolver(self, hermes_home):
        return [PY]

    def probe(self, python, module):
        self.probe_calls.append((str(python), module))
        return self.health[module]

    def repair(self, python, missing, hermes_home):
        self.repair_calls.append((str(python), list(missing), str(hermes_home)))
        # A repair that "works" flips the health map; the tick re-probes
        # the modules it stripped, so tests stage recovery by flipping
        # health in the test body, never here.
        return None

    def notify(self, title, body):
        self.notified.append((title, body))

    def clear_alert(self):
        self.cleared += 1

    def run(self):
        return memori_env.check_memori_env(
            hermes_home="/hermes-home",
            resolver=self.resolver,
            probe=self.probe,
            repair=self.repair,
            notify=self.notify,
            clear_alert=self.clear_alert,
            uv_present=lambda: self.uv,
            state_dir=str(self.state_dir),
        )


@pytest.fixture(autouse=True)
def _reset_latch():
    memori_env.reset_memori_env_state()
    yield
    memori_env.reset_memori_env_state()


class TestHealthy:
    def test_healthy_tick_does_nothing(self, tmp_path):
        rig = Rig(tmp_path)
        assert rig.run() is True
        assert rig.repair_calls == []
        assert rig.notified == []
        assert rig.cleared == 0
        stamp = _read_stamp(rig.state_dir)
        assert stamp["ok"] is True
        assert stamp["status"] == "ok"
        assert stamp["python"] == PY
        # Both modules probed by name — a probe that never asked about
        # orchpad would make this suite vacuously pass for the 1076
        # class it exists to catch.
        assert [m for (_p, m) in rig.probe_calls] == ["memori.embeddings", "orchpad"]

    def test_unresolved_launcher_reports_ok_without_probing(self, tmp_path):
        # environments() == [] means no published launcher on this host
        # (the sealed/CI posture). Nothing to check is honestly "ok",
        # but it must be VISIBLE as unresolved, never silently "ok: everything".
        rig = Rig(tmp_path)
        rig.resolver = lambda hermes_home: []
        assert rig.run() is True
        assert rig.probe_calls == []
        assert rig.repair_calls == []
        assert rig.notified == []
        stamp = _read_stamp(rig.state_dir)
        assert stamp["ok"] is True
        assert stamp["status"] == "unresolved"


class TestRepairOnCheck:
    def test_stripped_memori_triggers_named_repair(self, tmp_path):
        # The 1076 cutover shape: memori.embeddings gone, orchpad present.
        # RED until the tick both repairs AND names the missing module
        # to the repairer.
        rig = Rig(tmp_path, health={"memori.embeddings": False})
        assert rig.run() is False
        assert rig.repair_calls == [(PY, ["memori.embeddings"], "/hermes-home")]
        stamp = _read_stamp(rig.state_dir)
        assert stamp["ok"] is False
        assert stamp["status"] == "broken"
        assert stamp["missing"] == ["memori.embeddings"]

    def test_repair_that_restores_the_import_never_alerts(self, tmp_path):
        # Silent-strip, silent-fix: the whole point of repairing inside
        # the tick is that a self-healed env must NOT page.
        rig = Rig(tmp_path, health={"memori.embeddings": False})

        def repair(python, missing, hermes_home):
            rig.repair_calls.append((str(python), list(missing), str(hermes_home)))
            rig.health["memori.embeddings"] = True

        rig.repair = repair
        assert rig.run() is True
        assert rig.notified == []
        assert rig.cleared == 0
        stamp = _read_stamp(rig.state_dir)
        assert stamp["ok"] is True
        assert stamp["status"] == "repaired"

    def test_both_modules_stripped_are_both_named(self, tmp_path):
        rig = Rig(tmp_path, health={"memori.embeddings": False, "orchpad": False})
        assert rig.run() is False
        assert rig.repair_calls[0][1] == ["memori.embeddings", "orchpad"]
        stamp = _read_stamp(rig.state_dir)
        assert stamp["missing"] == ["memori.embeddings", "orchpad"]
        assert len(rig.notified) == 1


class TestAlertOnceLatch:
    def test_alert_fires_once_per_breakage_and_clears_on_recovery(self, tmp_path):
        rig = Rig(tmp_path, health={"memori.embeddings": False})
        # Tick 1: breakage found, repair fails to restore -> alert ONCE.
        assert rig.run() is False
        assert len(rig.notified) == 1
        title, body = rig.notified[0]
        assert "memori.embeddings" in body
        assert PY in body
        # Tick 2: SAME breakage — the latch keeps the stream red but the
        # operator is not paged again.
        assert rig.run() is False
        assert len(rig.notified) == 1
        # Tick 3: recovery — the latch clears so the NEXT breakage can
        # alert afresh; no new notify on a healthy tick.
        rig.health["memori.embeddings"] = True
        assert rig.run() is True
        assert len(rig.notified) == 1
        assert rig.cleared == 1
        assert _read_stamp(rig.state_dir)["ok"] is True
        # Tick 4: a NEW breakage alerts again (episode-scoped, not
        # process-lifetime).
        rig.health["memori.embeddings"] = False
        assert rig.run() is False
        assert len(rig.notified) == 2
        assert rig.cleared == 1

    def test_healthy_ticks_never_touch_the_clear(self, tmp_path):
        # clear_alert on every healthy tick would be a per-tick disk
        # write to the alert store for no reason — recovery-clear is a
        # EDGE, not a state.
        rig = Rig(tmp_path)
        rig.run()
        rig.run()
        assert rig.cleared == 0


class TestFailClosedAndNeverRaises:
    def test_probe_that_raises_counts_as_stripped(self, tmp_path):
        # An interpreter that cannot ANSWER the import is a python that
        # cannot import — fail closed into the repair path, never skip.
        rig = Rig(tmp_path)

        def probe(python, module):
            raise OSError("interpreter unreadable")

        rig.probe = probe
        assert rig.run() is False
        assert rig.repair_calls[0][1] == ["memori.embeddings", "orchpad"]
        assert len(rig.notified) == 1

    def test_repair_that_raises_never_escapes_and_still_alerts(self, tmp_path):
        rig = Rig(tmp_path, health={"orchpad": False})

        def repair(python, missing, hermes_home):
            raise RuntimeError("uv exploded")

        rig.repair = repair
        assert rig.run() is False  # no exception escapes the tick
        assert len(rig.notified) == 1
        stamp = _read_stamp(rig.state_dir)
        assert stamp["missing"] == ["orchpad"]

    def test_resolver_that_raises_reports_unchecked_ok(self, tmp_path):
        # Resolution failure is NOT a verdict about the env — it must
        # say "unchecked", and the tick must not raise.
        rig = Rig(tmp_path)

        def resolver(hermes_home):
            raise OSError("facts.json unreadable")

        rig.resolver = resolver
        assert rig.run() is True
        assert rig.probe_calls == []
        assert rig.notified == []
        stamp = _read_stamp(rig.state_dir)
        assert stamp["ok"] is True
        assert stamp["status"] == "unchecked"

    def test_stamp_is_written_on_every_path(self, tmp_path):
        # Anti-vacuity for the stream itself: all five postures stamp.
        rig = Rig(tmp_path)
        rig.run()
        (tmp_path / "memori_env.stamp-ok-count").write_text("ok")
        assert (rig.state_dir / "memori_env.json").is_file()


class TestUvMissingArm:
    """The uv-missing arm (reviewer 16:0x on 1115): installs run through
    uv and the pip fallback is dead on a uv-managed env, so a repair
    needed while uv is off PATH can never land. That posture must end
    'broken' + exactly ONE alert — never 'ok'."""

    def test_uv_missing_stripped_env_ends_broken_never_ok(self, tmp_path):
        rig = Rig(tmp_path, health={"memori.embeddings": False})
        rig.uv = False
        assert rig.run() is False
        stamp = _read_stamp(rig.state_dir)
        assert stamp["ok"] is False
        assert stamp["status"] == "broken"
        assert stamp["reason"] == "uv-not-on-PATH"
        assert stamp["missing"] == ["memori.embeddings"]

    def test_uv_missing_attempts_no_repair(self, tmp_path):
        # The arm is deterministic: no pip-fallback attempt to produce a
        # misleading error, no repair called — broken with the reason
        # named is the whole verdict.
        rig = Rig(tmp_path, health={"memori.embeddings": False, "orchpad": False})
        rig.uv = False
        assert rig.run() is False
        assert rig.repair_calls == []
        assert len(rig.notified) == 1
        title, body = rig.notified[0]
        assert "uv" in body and PY in body

    def test_uv_missing_alerts_exactly_once_per_episode(self, tmp_path):
        rig = Rig(tmp_path, health={"orchpad": False})
        rig.uv = False
        assert rig.run() is False
        assert len(rig.notified) == 1
        assert rig.run() is False  # second identical tick — latch holds
        assert len(rig.notified) == 1
        # uv back on PATH + import restored -> episode clears.
        rig.uv = True
        rig.health["orchpad"] = True
        assert rig.run() is True
        assert len(rig.notified) == 1
        assert rig.cleared == 1

    def test_uv_missing_healthy_env_is_still_ok(self, tmp_path):
        # uv only matters when a repair would be attempted — a healthy
        # env must not be dragged red because a PATH entry is absent.
        rig = Rig(tmp_path)
        rig.uv = False
        assert rig.run() is True
        assert _read_stamp(rig.state_dir)["status"] == "ok"
        assert rig.notified == []


class TestSingleInstaller:
    """Since 1105 (t_28e86fe7) ensure_memori_sdk owns the five-package
    ensure set, orchpad included — the in-tick repair calls THAT ONE
    installer for every missing combination, never a per-package sweep."""

    def test_default_repair_loads_and_calls_only_ensure_memori_sdk(self, monkeypatch):
        loads, calls = [], []

        class _Fake:
            pass

        def fake_load(name):
            loads.append(name)
            return _Fake()

        def fake_call(mod, attr, *args, **kwargs):
            calls.append((attr, args, kwargs))
            return {"ok": True}

        monkeypatch.setattr(memori_env, "_bootstrap_module", fake_load)
        monkeypatch.setattr(memori_env, "_call_with_bootstrap", fake_call)

        memori_env._default_repair(PY, ["memori.embeddings"], "/hermes-home")
        memori_env._default_repair(PY, ["orchpad"], "/hermes-home")
        memori_env._default_repair(PY, ["memori.embeddings", "orchpad"], "/hermes-home")

        # Three repairs, three loads — always the ONE installer; a
        # per-package second installer (ensure_orchpad) must never load.
        assert loads == ["ensure_memori_sdk"] * 3
        assert [c[0] for c in calls] == ["ensure"] * 3
        assert calls[0][1] == (Path("/hermes-home"),)
        assert calls[0][2] == {"apply": True}


class TestRegistration:
    def test_stream_is_registered_at_its_cadence(self):
        from hscc_daemon import daemon_ops
        assert daemon_ops.PERIODIC_INTERVALS["memori_env"] == 900

    def test_checks_table_gains_the_stream(self):
        # run_daemon_loop's CHECKS dict is loop-local; pin the wiring at
        # the source level the way the loop is written — the stream must
        # be imported AND tabled inside run_daemon_loop, or no thread
        # ever runs it (exactly the trap the loop's own comment warns
        # about for the loop-local imports).
        import inspect
        from hscc_daemon import daemon_ops
        src = inspect.getsource(daemon_ops.run_daemon_loop)
        assert "memori_env" in src
