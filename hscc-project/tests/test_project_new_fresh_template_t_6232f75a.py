"""t_6232f75a (W2-1) — a FRESH ``create_project`` gets the TEMPLATE, not a stub.

DEFECT (measured in the W2 isolated-HOME e2e, t_3f1d6772, @ a02a540f): Step 6a's
template writer (``hscc.py orch <project>``) resolves the project identity —
incl. ``board`` — FROM the registry, but ``create_project`` wrote the registry
entry LAST. Every fresh project therefore died at the writer
(rc=1, "unknown project ... not in the registry"), shipped the thin-stub
``<name>-orch`` (generic ~667 B SOUL, no config.yaml), and the profile step
still reported ok with ``template failed:rc=1`` buried in the detail line.

The existing e2e in test_project_lifecycle_orch_provision_t_20559af9.py calls
``ensure_profile`` directly with a PRE-SEEDED registry — exactly the state a
fresh project is not in — so the whole ordering defect class slipped through a
green suite. This file pins the fresh path end to end: writers REAL (only the
``hermes`` CLI and the orchpad pip door faked), registry file ABSENT at entry,
and asserts —

1. ORDER, direct: at the moment the ``orch`` writer is invoked, the registry
   file already carries this project's entry (the runner checks the file
   mid-flight; this is the evidence, not an inference);
2. the whole ``create_project`` run reports ok — no failed sub-token;
3. the CARD PIN: the fresh home's SOUL carries the ``## Role:``/
   ``## Operational`` template and its config.yaml carries toolsets + the
   model ``api_key`` — not merely that a profile was created.

Same skip posture as the t_20559af9 suite: the writers run under
``sys.executable`` and need the Hermes-runtime interpreter (the gate's PY).
"""
import os
import sys
from pathlib import Path

import pytest

# reuse the neighbouring suites' proven fakes/harnesses (precedent:
# test_project_runtime_delegation.py imports from test_project_lifecycle)
sys.path.insert(0, str(Path(__file__).parent))
from test_project_lifecycle import (  # noqa: E402
    FakeKanban,
    FakeSessionDB,
    _db_provider,
)
from test_project_lifecycle_orch_provision_t_20559af9 import (  # noqa: E402
    ORCHPAD_SCRIPT_MARK,
    _flat_repo_dir,
    _seed_shared_skills,
)

from flightdeck.core import project_lifecycle as lifecycle  # noqa: E402


def _hermes_runtime_available():
    try:
        import hermes_cli.profiles  # noqa: F401
        return True
    except ImportError:
        return False


hermes_runtime = pytest.mark.skipif(
    not _hermes_runtime_available(),
    reason="needs the Hermes-runtime interpreter (gate PY; brew keg has none)",
)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Scratch Hermes root + sealed HSCC_DIR (same posture as t_20559af9)."""
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HSCC_DIR", str(hscc))
    monkeypatch.delenv("HSCC_BOOTSTRAP_DIR", raising=False)
    lifecycle.reset_hermes_python_cache()
    return {"root": root, "hscc": hscc, "tmp": tmp_path}


@pytest.fixture
def sealed_env(sandbox, tmp_path):
    home = tmp_path / "sealed-home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "HERMES_HOME": str(sandbox["root"]),
        "HSCC_DIR": str(sandbox["hscc"]),
        "HSCC_HERMES_PYTHON": sys.executable,
        "PATH": os.environ.get("PATH", ""),
    }
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)
    return env


class FreshRunner:
    """Writers REAL, only ``hermes profile`` + the orchpad pip door faked.

    Also the ORDER witness: every time the roles ``orch`` writer is invoked,
    it re-reads the registry file and records whether this run's project entry
    is already present — the direct evidence that the registry write precedes
    the template write, checked AT THE CALL, not inferred from the outcome.
    """

    def __init__(self, env, registry_path, project, fail_orch=False):
        self.env = env
        self.registry_path = registry_path
        self.project = project
        self.fail_orch = fail_orch  # inject the rc=1 writer failure at the call
        self.calls = []
        self.exists = []
        self.registry_at_orch_call = []  # one bool per orch invocation

    def _is_orch_call(self, cmd):
        return (any(str(c).endswith(os.path.join("hscc-roles", "hscc.py"))
                    for c in cmd)
                and "orch-sync" not in cmd
                and "orch" in cmd)

    def __call__(self, cmd, cwd):
        self.calls.append([str(c) for c in cmd])
        if cmd[:2] == ["hermes", "profile"]:
            if cmd[2] == "list":
                import subprocess
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="\n".join(self.exists) + "\n")
            if cmd[2] == "create":
                self.exists.append(cmd[3])
            import subprocess
            return subprocess.CompletedProcess(cmd, 0)
        if any(str(part).endswith(ORCHPAD_SCRIPT_MARK) for part in cmd):
            import json
            import subprocess
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"ok": True, "status": "already"}),
                stderr="")
        if self._is_orch_call(cmd):
            self.registry_at_orch_call.append(self._entry_present())
            if self.fail_orch:
                # the real defect's shape: registered project, writer still rc=1
                import subprocess
                return subprocess.CompletedProcess(
                    cmd, 1, "",
                    f"unknown project '{self.project}': not in the registry "
                    "and not the `general` sentinel")
        import subprocess
        return subprocess.run(cmd, cwd=cwd, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=300)

    def _entry_present(self):
        import yaml
        try:
            with open(self.registry_path, encoding="utf-8") as fh:
                doc = yaml.safe_load(fh) or {}
        except OSError:
            return False
        return any(p.get("name") == self.project
                   for p in (doc.get("projects") or []))


@hermes_runtime
def test_fresh_project_new_gets_the_template(sandbox, sealed_env, tmp_path):
    """THE card test: a project with NOTHING registered before the run ends
    with a TEMPLATE-applied orchestrator home, an ok run, and the registry
    entry written BEFORE the template writer ran."""
    name, profile = "w2probe", "w2probe-orch"
    home = sandbox["root"] / "profiles" / profile
    registry = str(tmp_path / "fresh-registry.yaml")  # ABSENT — fresh machine
    assert not os.path.exists(registry)

    _seed_shared_skills(sandbox["root"])
    runner = FreshRunner(sealed_env, registry, name)

    res = lifecycle.create_project(
        name,
        repo=str(tmp_path / "dev" / name),
        registry_path=registry,
        _run=runner,
        _kanban=FakeKanban(),
        _session_db=_db_provider(FakeSessionDB()),
    )

    steps = {s["id"]: s for s in res["steps"]}
    assert res["ok"] is True, res["steps"]

    # 1. ORDER, witnessed at the call site: every orch invocation found the
    #    entry already in the registry file.
    assert runner.registry_at_orch_call, "the orch writer never ran"
    assert all(runner.registry_at_orch_call), runner.registry_at_orch_call

    # registry step precedes the profile step in the report
    ids = [s["id"] for s in res["steps"]]
    assert ids.index("registry") < ids.index("profile") < ids.index("session")
    assert "template applied" in steps["profile"]["detail"], steps["profile"]
    assert "failed:" not in steps["profile"]["detail"], steps["profile"]

    # registry content: the binding the writer needed, present and complete
    import yaml
    doc = yaml.safe_load(open(registry, encoding="utf-8"))
    entry = [p for p in doc["projects"] if p["name"] == name]
    assert entry and entry[0].get("board") == name, doc

    # 3. THE CARD PIN: TEMPLATE-applied SOUL + config, not just a profile.
    soul = (home / "SOUL.md").read_text(encoding="utf-8")
    role_at = soul.find("## Role: ")
    assert role_at >= 0, soul[:400]
    assert soul[role_at:].splitlines()[0].strip() == f"## Role: {profile}"
    assert "## Operational" in soul
    config = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert config.get("toolsets"), config.keys()
    assert (config.get("model") or {}).get("api_key"), \
        f"fresh home must carry the model api_key; got {sorted(config)}"


@hermes_runtime
def test_fresh_template_failure_reports_failed_not_ok(sandbox, sealed_env,
                                                      tmp_path):
    """Reviewer assertion (t_c92bf776): when the TEMPLATE writer fails, the
    profile step reports FAILED (rc != 0), not ok — on the SAME fresh-
    registry posture as the card test.

    The original silence: a fresh project's writer died rc=1, the run still
    reported the profile step ``ok`` with ``template failed:rc=1`` buried in
    the detail, and the thin-stub home shipped. Here the ordering fix is NOT
    what breaks — the registry entry IS present at the orch call (witnessed)
    — the writer itself answers rc=1, and the step AND the run must go red
    even though a thin home is all that ends up on disk.
    """
    name, profile = "w2probe", "w2probe-orch"
    home = sandbox["root"] / "profiles" / profile
    registry = str(tmp_path / "fresh-registry.yaml")  # ABSENT — fresh machine
    assert not os.path.exists(registry)

    _seed_shared_skills(sandbox["root"])
    runner = FreshRunner(sealed_env, registry, name, fail_orch=True)

    res = lifecycle.create_project(
        name,
        repo=str(tmp_path / "dev" / name),
        registry_path=registry,
        _run=runner,
        _kanban=FakeKanban(),
        _session_db=_db_provider(FakeSessionDB()),
    )

    steps = {s["id"]: s for s in res["steps"]}

    # the writer ran against a REGISTERED project: this is a failing writer,
    # not a missing entry — the ordering evidence still holds at the call
    assert runner.registry_at_orch_call, "the orch writer never ran"
    assert all(runner.registry_at_orch_call), runner.registry_at_orch_call

    # FAILED (rc != 0), not ok: the step reports the writer's non-zero rc…
    step = steps["profile"]
    assert step["status"] == "failed", step
    import re
    m = re.search(r"template failed:rc=(-?\d+)", step["detail"])
    assert m and int(m.group(1)) != 0, step["detail"]
    assert "template applied" not in step["detail"], step["detail"]
    # …the run is red, and the step carries the retry hint
    assert res["ok"] is False, res["steps"]
    assert step.get("retry"), step

    # the stub-home silence, pinned from the report side: no template landed
    # (writer never completed) yet nothing here reads green
    assert not (home / "config.yaml").exists()
