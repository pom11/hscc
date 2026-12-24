"""assert_memori_fleet: the per-orch-profile memori asserts (MT-4 t_50067a70).

Hermetic: fake home trees under tmp_path + a fake runner — no interpreter is
probed and no db is opened. The LIVE db is only ever touched by a real
bootstrap run, read-only, inside LIVE_RECALL_SOURCE (pinned by
test_recall_probe_is_read_only).

sys.path hygiene (reviewer-measured): ~/.hermes/plugins holds a REGULAR
package named ``google`` that shadows ``google.protobuf`` for any process
with that directory on sys.path. Nothing here (or in the module) ever puts a
plugins dir on sys.path — the probes run ``-I -c`` with a temp cwd (pinned by
test_probes_run_hyphen_I_with_neutral_cwd), never the hermes home.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import assert_memori_fleet as amf  # noqa: E402


def _home(tmp_path):
    (tmp_path / "profiles").mkdir()
    return tmp_path


def _profile(home, name, provider="memori_byodb", blank=False, memory=True):
    pdir = home / "profiles" / name
    pdir.mkdir(parents=True)
    cfg = {"model": {"default": "orchestrator-model"}}
    if memory:
        if blank:
            cfg["memory"] = {"memory_enabled": True, "provider": ""}
        elif provider is not None:
            cfg["memory"] = {"memory_enabled": True, "provider": provider}
    (pdir / "config.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    return pdir


def _plugin(home, name, files):
    base = (home / "plugins" if name == "root"
            else home / "profiles" / name / "plugins") / amf.PLUGIN
    for rel, content in files.items():
        f = base / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)
    return base


class FakeRunner:
    """Answers probe subprocesses by source identity; records every call."""

    def __init__(self, init_ok=True, recall_rc=0):
        self.init_ok = init_ok
        self.recall_rc = recall_rc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        rc = 0
        if len(argv) > 3 and argv[3] == amf.SDK_INIT_SOURCE:
            rc = 0 if self.init_ok else 1
        elif len(argv) > 3 and argv[3] == amf.LIVE_RECALL_SOURCE:
            rc = self.recall_rc
        return subprocess.CompletedProcess(argv, rc, "", "boom" if rc else "")


def _green_home(tmp_path):
    home = _home(tmp_path)
    _profile(home, "hscc-orch")
    _profile(home, "worker")
    _plugin(home, "root", {"__init__.py": "A\n", "_client.py": "B\n"})
    _plugin(home, "hscc-orch", {"__init__.py": "A\n", "_client.py": "B\n"})
    (home / "memori_byodb.db").write_bytes(b"db")
    return home


def _verify(home, **kw):
    envs = kw.pop("envs", ["/venv/bin/python"])
    # Hermetic seal: these trees carry synthetic stub plugins, so pin the
    # payload source to a path that cannot exist under tmp_path — otherwise
    # the F1/F2 payload compare would resolve the REAL repo checkout and
    # every fixture here would read as payload-stale.
    kw.setdefault("payload_source", home / "no-payload-source")
    report = amf.verify(home, envs=envs, **kw)
    return report


def test_happy_path_all_ok(tmp_path, capsys):
    home = _green_home(tmp_path)
    rep = _verify(home, run=FakeRunner())
    assert rep["ok"] and rep["failures"] == []
    assert rep["profiles"]["hscc-orch"]["provider-set"]["status"] == "ok"
    assert rep["profiles"]["hscc-orch"]["plugin-copy"]["status"] == "ok"
    assert rep["recall"]["status"] == "ok"
    assert "ASSERT-FAIL" not in capsys.readouterr().err


def test_non_orch_profiles_are_out_of_scope(tmp_path):
    home = _green_home(tmp_path)
    _plugin(home, "worker", {"__init__.py": "stale\n"})
    rep = _verify(home, run=FakeRunner())
    assert "worker" not in rep["profiles"]           # not *-orch -> not asserted
    assert rep["ok"]


def test_missing_provider_fails_named(tmp_path, capsys):
    home = _green_home(tmp_path)
    _profile(home, "ecofire-bc-orch", blank=True)
    _plugin(home, "ecofire-bc-orch", {"__init__.py": "A\n", "_client.py": "B\n"})
    rep = _verify(home, run=FakeRunner())
    assert not rep["ok"]
    assert any("profile=ecofire-bc-orch assert=provider-set" in f
               for f in rep["failures"])
    assert "ecofire-bc-orch" in capsys.readouterr().err


def test_foreign_provider_warns_but_does_not_fail(tmp_path, capsys):
    home = _green_home(tmp_path)
    _profile(home, "custom-orch", provider="memori_cloud")
    _plugin(home, "custom-orch", {"__init__.py": "A\n", "_client.py": "B\n"})
    rep = _verify(home, run=FakeRunner())
    assert rep["ok"] and not rep["failures"]
    assert rep["profiles"]["custom-orch"]["provider-set"]["status"] == "foreign"
    err = capsys.readouterr().err
    assert "[WARN]" in err and "memori_cloud" in err and "ASSERT-FAIL" not in err


def test_unreadable_config_fails_named(tmp_path):
    home = _green_home(tmp_path)
    pdir = _profile(home, "broken-orch")
    (pdir / "config.yaml").write_text("{ not: [valid: yaml :::")
    _plugin(home, "broken-orch", {"__init__.py": "A\n", "_client.py": "B\n"})
    rep = _verify(home, run=FakeRunner())
    assert not rep["ok"]
    assert any("profile=broken-orch assert=provider-set" in f
               for f in rep["failures"])


def test_plugin_drift_and_missing_fail_named(tmp_path):
    home = _green_home(tmp_path)
    _profile(home, "drift-orch")
    _plugin(home, "drift-orch", {"__init__.py": "A-CHANGED\n", "_client.py": "B\n"})
    _profile(home, "gone-orch")  # no plugin dir at all
    rep = _verify(home, run=FakeRunner())
    assert not rep["ok"]
    assert rep["profiles"]["drift-orch"]["plugin-copy"]["status"] == "drift"
    assert "__init__.py" in rep["profiles"]["drift-orch"]["plugin-copy"]["detail"]
    assert rep["profiles"]["gone-orch"]["plugin-copy"]["status"] == "missing"
    assert any("profile=drift-orch assert=plugin-copy" in f for f in rep["failures"])


def test_pycache_noise_is_not_drift(tmp_path):
    home = _green_home(tmp_path)
    (home / "plugins" / amf.PLUGIN / "__pycache__").mkdir()
    (home / "plugins" / amf.PLUGIN / "__pycache__" / "a.pyc").write_bytes(b"root")
    pdir = _profile(home, "noisy-orch")
    _plugin(home, "noisy-orch", {"__init__.py": "A\n", "_client.py": "B\n"})
    pc = pdir / "plugins" / amf.PLUGIN / "__pycache__"
    pc.mkdir(parents=True)
    (pc / "a.pyc").write_bytes(b"profile-different")
    rep = _verify(home, run=FakeRunner())
    assert rep["profiles"]["noisy-orch"]["plugin-copy"]["status"] == "ok"


def test_sdk_init_failure_named_per_env(tmp_path):
    home = _green_home(tmp_path)
    rep = _verify(home, run=FakeRunner(init_ok=False),
                  envs=["/venv/a/bin/python"])
    assert not rep["ok"]
    assert any("env=/venv/a/bin/python assert=sdk-init" in f
               for f in rep["failures"])
    assert rep["recall"]["status"] == "no-sdk-env"  # no env to run the probe


def test_multiple_healthy_envs_all_ok(tmp_path):
    """A passing env after the first must not be counted as a failure
    (regression: the first_good gate once routed every 2nd ok env here)."""
    home = _green_home(tmp_path)
    rep = _verify(home, run=FakeRunner(),
                  envs=["/venv/a/bin/python", "/venv/b/bin/python"])
    assert rep["ok"], rep["failures"]
    assert rep["environments"]["/venv/b/bin/python"]["status"] == "ok"


def test_live_recall_faces(tmp_path):
    home = _green_home(tmp_path)
    for rc, status in ((1, "no-hits"), (2, "unreadable"), (3, "no-facts")):
        rep = _verify(home, run=FakeRunner(recall_rc=rc))
        assert rep["recall"]["status"] == status and not rep["ok"], rc
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    missing = _home(fresh)
    _profile(missing, "hscc-orch")
    _plugin(missing, "root", {"x.py": "1"})
    _plugin(missing, "hscc-orch", {"x.py": "1"})
    rep = amf.verify(missing, run=FakeRunner(), envs=["/p"],
                     payload_source=missing / "no-payload-source")
    assert rep["recall"]["status"] == "db-missing" and not rep["ok"]


def test_recall_probe_is_read_only():
    """Pinned: the LIVE db is only opened via a mode=ro URI; the SDK recall —
    which itself writes an attribution row — runs solely on a temp snapshot."""
    src = amf.LIVE_RECALL_SOURCE
    assert "mode=ro" in src and "uri=True" in src
    assert "con.backup(dest)" in src                      # live -> snapshot
    for write in ("storage.build", "enqueue", "INSERT", "UPDATE", "DELETE",
                  "commit()"):
        assert write not in src, write
    assert "create_engine('sqlite:///' + snap)" in src    # rw only on snapshot


def test_probes_run_hyphen_I_with_neutral_cwd(tmp_path):
    """Pinned: probes get -I (no user-site / PYTHONPATH) and a temp cwd — a
    -c probe puts cwd on sys.path, and no cwd here may be the hermes home or
    its plugins dir (the ``google`` regular-package shadowing face)."""
    home = _green_home(tmp_path)
    run = FakeRunner()
    _verify(home, run=run)
    assert run.calls, "probes never ran"
    for argv, kwargs in run.calls:
        assert "-I" in argv and "-c" in argv
        cwd = str(kwargs["cwd"])
        assert str(home) not in cwd and "plugins" not in cwd


def test_report_is_json_and_exit_code(tmp_path, capsys):
    home = _green_home(tmp_path)
    rc = amf.main(["--hermes-home", str(home)])  # real runner would probe —
    # instead pin only that main() serializes a parseable report:
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert set(out) >= {"profiles", "environments", "recall", "failures", "ok"}
    assert rc in (0, 1)
