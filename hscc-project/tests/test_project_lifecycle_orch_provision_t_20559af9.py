"""t_20559af9 — Step 6a provisions the orchestrator home, not just an empty dir.

DEFECT (measured live 2026-12-12): ``flightdeck project new`` left ``<name>-orch``
as a bare ``hermes profile create`` home — the generic 667-byte Hermes SOUL with
no ``## Role:``/``## Operational`` sections, no config.yaml at all (no toolsets,
no model ``api_key``, so ``hermes -p <name>-orch`` dies 'No inference provider
configured'), a plugins tree missing the per-profile payload (REPL: 'Memory
provider memori_byodb is configured but not installed'), and no shared
orchestrator skill pack.

The fix is three never-fatal writer passes wired into ``ensure_profile`` (they
run on the exists path too, the R5 repair posture). This file pins, in order:

1. each writer is CALLED, in the right order, with the right flags, on BOTH
   the create path and the exists path (fake ``_run`` — no subprocess runs);
2. a writer's failure is a REPORT TOKEN, never a LifecycleError, and never
   stops the other writers;
3. the card's exact end-to-end: against a scratch ``--hermes-home`` root, with
   ONLY the ``hermes`` CLI faked, the real writers produce a SOUL with the
   Role + Operational markers, a config with toolsets + a model api_key, a
   plugins dir matching the per-profile payload shape, and a later
   ``orch-sync --dry-run`` that reports the SOUL unchanged and no skills to
   add. The one command that would reach the network (orchpad's pip step) is
   answered with the installer's own report shape, exactly as the tier suite
   does — no live profile, no cluster, no install.

Skips, not silent passes: the end-to-end runs the real writers under
``sys.executable``, so it needs the interpreter that can import the Hermes
runtime (the gate's default PY is exactly that); the brew-keg leg without it
reports a skip, the honest environment boundary.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

from flightdeck.core import project_lifecycle as lifecycle

TIER_FLAG = "--plugins-tier-only"
ORCH_SCRIPT_MARK = os.path.join("hscc-roles", "hscc.py")
PAYLOAD_SCRIPT_MARK = os.path.join("hscc-bootstrap", "install_payload.py")
ORCHPAD_SCRIPT_MARK = "install_orchpad.py"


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
    """Scratch Hermes root + sealed HSCC_DIR, no HSCC_BOOTSTRAP_DIR override."""
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HSCC_DIR", str(hscc))
    monkeypatch.delenv("HSCC_BOOTSTRAP_DIR", raising=False)
    lifecycle.reset_hermes_python_cache()
    return {"root": root, "hscc": hscc, "tmp": tmp_path}


class Runner:
    """Fake ``_run``: answers ``hermes profile`` from state, records everything.

    Every other command is answered from ``results`` — a callable
    ``cmd -> CompletedProcess`` or one CompletedProcess for all — so the three
    writers NEVER execute here; only the call contract is under test.
    """

    def __init__(self, exists=(), results=None):
        self.exists = list(exists)
        self.calls = []
        self.results = results
        self.profile_creates = []

    def _proc(self, cmd, rc=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

    def __call__(self, cmd, cwd):
        self.calls.append([str(c) for c in cmd])
        if cmd[:2] == ["hermes", "profile"]:
            verb = cmd[2]
            if verb == "list":
                return self._proc(cmd, 0, "\n".join(self.exists) + "\n")
            if verb == "create":
                self.exists.append(cmd[3])
                self.profile_creates.append(cmd[3])
                return self._proc(cmd, 0)
        r = self.results
        proc = r(cmd) if callable(r) else r
        return proc if proc is not None else self._proc(cmd, 0)

    def _calls_containing(self, *marks):
        return [c for c in self.calls if all(m in " ".join(c) for m in marks)]

    @property
    def orch_calls(self):
        return self._calls_containing(ORCH_SCRIPT_MARK, " orch ") or [
            c for c in self.calls
            if c[1].endswith(ORCH_SCRIPT_MARK) and "orch" in c[2:4]
            and "orch-sync" not in c
        ]

    @property
    def sync_calls(self):
        return [c for c in self.calls if c[1].endswith(ORCH_SCRIPT_MARK)
                and "orch-sync" in c]

    @property
    def payload_calls(self):
        return self._calls_containing(PAYLOAD_SCRIPT_MARK, "--profile")


# ── 1. called on both paths, right flags, right order ────────────────────────

def test_create_path_runs_the_three_writers(sandbox):
    runner = Runner(results=lambda cmd: subprocess.CompletedProcess(
        cmd, 0, stdout=json.dumps(
            {"changed": True, "profiles": [{"profile": "pickolo-orch",
                                            "soul": "changed",
                                            "skills_added": ["x"]}]})))
    reports = {"template_report": {}, "skills_report": {},
               "plugins_report": {}}
    assert lifecycle.ensure_profile("pickolo",
                                    registry_path="/tmp/regs/pickolo.yaml",
                                    _run=runner, **reports) == "created"
    assert runner.profile_creates == ["pickolo-orch"]

    orch = runner.orch_calls
    assert len(orch) == 1, f"exactly one orch pass, got {orch}"
    cmd = orch[0]
    assert "orch" in cmd and "pickolo" in cmd
    assert "--registry" in cmd and "/tmp/regs/pickolo.yaml" in cmd
    assert "--hermes-home" in cmd
    assert cmd[cmd.index("--hermes-home") + 1] == str(sandbox["root"])
    assert reports["template_report"]["status"] == "applied"

    sync = runner.sync_calls
    assert len(sync) == 1, f"exactly one orch-sync pass, got {sync}"
    assert "--only" in sync[0] and "pickolo-orch" in sync[0]
    assert "--json" in sync[0]
    assert reports["skills_report"]["status"] == "synced"

    pay = runner.payload_calls
    assert len(pay) == 1, f"exactly one payload pass, got {pay}"
    assert pay[0][pay[0].index("--profile") + 1] == "pickolo-orch"
    assert pay[0][pay[0].index("--hermes-home") + 1] == str(sandbox["root"])
    # a real payload report => installed token
    assert reports["plugins_report"]["status"].startswith(("failed", "unparse")) \
        or reports["plugins_report"]["status"]  # token present either way

    # the template must PRECEDE orch-sync (sync refuses a marker-less SOUL)
    assert runner.calls.index(orch[0]) < runner.calls.index(sync[0])


def test_exists_path_repairs_too(sandbox):
    """The tier's R5 repair posture widened: a half-provisioned home from a
    first crashed run gets every writer again on re-run — no re-create."""
    runner = Runner(exists=["pickolo-orch"])
    lifecycle.ensure_profile("pickolo", registry_path="/tmp/regs/x.yaml",
                             _run=runner, template_report={},
                             skills_report={}, plugins_report={})
    assert runner.profile_creates == []
    assert len(runner.orch_calls) == 1
    assert len(runner.sync_calls) == 1
    assert len(runner.payload_calls) == 1


def test_reports_absent_means_no_writers(sandbox):
    """Back-compat: callers that pass none of the three report dicts make
    ensure_profile behave exactly as before (only tier + orchpad run)."""
    runner = Runner()
    assert lifecycle.ensure_profile("pickolo", _run=runner) == "created"
    assert runner.orch_calls == []
    assert runner.sync_calls == []
    assert runner.payload_calls == []


# ── 2. never fatal ───────────────────────────────────────────────────────────

def test_failing_writers_still_provision_and_report(sandbox):
    def results(cmd):
        if "orch-sync" in cmd:
            return subprocess.CompletedProcess(cmd, 7, stderr="sync exploded")
        if PAYLOAD_SCRIPT_MARK in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="not json")
        return subprocess.CompletedProcess(cmd, 1, stderr="orch died")

    runner = Runner(results=results)
    t, s, p = {}, {}, {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t, skills_report=s,
                                    plugins_report=p) == "created"
    assert t["status"].startswith("failed:rc=1"), t
    assert s["status"].startswith("failed:rc=7"), s
    assert p["status"] == "failed:unparseable payload report", p


def test_missing_writers_report_skipped(sandbox, monkeypatch):
    """A half-deployed tree without the writers is reported, never fatal
    (same posture as _seed_plugin_tier's 'skipped:no-bootstrap-writer')."""
    monkeypatch.setattr(lifecycle, "_bootstrap_script", lambda rel, env=None: None)
    runner = Runner()
    t, s, p = {}, {}, {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t, skills_report=s,
                                    plugins_report=p) == "created"
    assert t["status"] == "skipped:no-roles-writer"
    assert s["status"] == "skipped:no-roles-writer"
    assert p["status"] == "skipped:no-payload-writer"


# ── 3. the card's exact end-to-end on a scratch --hermes-home ────────────────

def _flat_repo_dir(name):
    """<repo>/<name> — this test file sits at <repo>/hscc-project/tests/."""
    return os.path.abspath(
        os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, name))


def _import_flat(dir_name, module_name):
    """Import one flat module (hscc-roles / hscc-bootstrap style) without
    leaving its directory on sys.path for the rest of the leg."""
    import importlib
    import sys as _sys
    d = _flat_repo_dir(dir_name)
    _sys.path.insert(0, d)
    try:
        return importlib.import_module(module_name)
    finally:
        while d in _sys.path:
            _sys.path.remove(d)


# The per-profile payload shape the bootstrap fan installs (the reviewer's
# reference: an existing correct orchestrator home). Names only — this is
# bootstrap's own DEFAULT_PAYLOAD plus the category-level extra dest, read
# from the module so the expectation cannot drift from the shipped payload.
def _expected_payload_names():
    install_payload = _import_flat("hscc-bootstrap", "install_payload")
    names = set()
    for entry in install_payload.DEFAULT_PAYLOAD:
        top = entry.split("/")[0]
        names.add(top)
    for extras in install_payload.PAYLOAD_EXTRA_DESTS.values():
        names.add(extras[0].split("/")[0])
    return names


def _seed_shared_skills(root):
    """The shared orchestrator skill pack a REAL install carries at
    ``<root>/skills`` — the source ``orch-sync`` copies from."""
    orch_sync = _import_flat("hscc-roles", "orch_sync")
    for skill in orch_sync.ORCH_SKILL_PACK:
        d = root / "skills" / skill
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {skill}\n---\nskill body\n",
                                    encoding="utf-8")


class RealWritersRunner:
    """Fake ONLY ``hermes profile``; run the bootstrap/roles writers for real.

    Every writer subprocess gets a sealed environment: HOME + HERMES_HOME +
    HSCC_DIR at the tmp sandbox (the hscc-roles leg's own HOME-seal posture —
    rolelib resolves ``~`` at import time), and HSCC_HERMES_PYTHON pinned to
    this interpreter so ``_roles_python`` cannot pick the operator's venv and
    a failure cannot mean 'wrong interpreter'. The orchpad installer — the one
    command with a pip step — is answered with the installer's own report
    shape (the tier suite's precedent): no package installs, no network.
    """

    def __init__(self, sandbox_env):
        self.env = sandbox_env
        self.calls = []
        self.exists = []

    def __call__(self, cmd, cwd):
        self.calls.append([str(c) for c in cmd])
        if cmd[:2] == ["hermes", "profile"]:
            if cmd[2] == "list":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="\n".join(self.exists) + "\n")
            if cmd[2] == "create":
                self.exists.append(cmd[3])  # fake, no real hermes — but honest state
            return subprocess.CompletedProcess(cmd, 0)
        if any(str(part).endswith(ORCHPAD_SCRIPT_MARK) for part in cmd):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"ok": True, "status": "already"}),
                stderr="")
        return subprocess.run(cmd, cwd=cwd, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=300)


@pytest.fixture
def e2e_env(sandbox, tmp_path):
    """Sealed env shared by the runner and the post-run orch-sync assertion."""
    sealed_home = tmp_path / "sealed-home"
    sealed_home.mkdir()
    env = {
        "HOME": str(sealed_home),
        "USERPROFILE": str(sealed_home),
        "HERMES_HOME": str(sandbox["root"]),
        "HSCC_DIR": str(sandbox["hscc"]),
        "HSCC_HERMES_PYTHON": sys.executable,
        "PATH": os.environ.get("PATH", ""),
    }
    for k in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE"):
        env.pop(k, None)
    return env


@pytest.fixture
def registry_for(tmp_path):
    import yaml

    def _make(name):
        doc = {"projects": [{"name": name, "repo": "/tmp/e2e_repo_" + name,
                             "board": name}]}
        p = tmp_path / "e2e-registry.yaml"
        p.write_text(yaml.safe_dump(doc), encoding="utf-8")
        return str(p)
    return _make


@hermes_runtime
def test_project_new_provisions_a_usable_orchestrator_home(sandbox, e2e_env,
                                                           registry_for,
                                                           tmp_path):
    """THE card test. After the lifecycle provisions it (writers real, only
    the hermes CLI faked): SOUL has the Role + Operational markers, config
    has toolsets + a model api_key, the plugins dir matches the
    bootstrap-per-profile payload set (memori_byodb + hscc-cluster among
    them), and a dry-run orch-sync finds nothing left to do."""
    name = "pickolo"
    profile = "pickolo-orch"
    home = sandbox["root"] / "profiles" / profile

    # A real install's shared skills tree — the source orch-sync copies from.
    _seed_shared_skills(sandbox["root"])

    runner = RealWritersRunner(e2e_env)
    t, s, p = {}, {}, {}
    status = lifecycle.ensure_profile(
        name, registry_path=registry_for(name), _run=runner,
        template_report=t, skills_report=s, plugins_report=p)
    assert status == "created", status
    # The writers really ran (not skipped) — tokens, not prose, are the trail.
    assert t["status"] == "applied", (t, runner.calls[-4:])
    assert p["status"] == "installed", p
    assert s["status"] in ("synced", "already"), s

    soul = (home / "SOUL.md").read_text(encoding="utf-8")
    role_at = soul.find("## Role: ")
    assert role_at >= 0, soul[:400]
    assert soul[role_at:].splitlines()[0].strip() == f"## Role: {profile}"
    assert "## Operational" in soul

    import yaml
    config = yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8"))
    assert config.get("toolsets"), config.keys()
    model = config.get("model") or {}
    assert model.get("api_key"), "project-orch config must carry the api_key " \
        f"that `hermes -p {profile}` needs; got {sorted(model)}"

    dest = home / "plugins"
    present = {child.name for child in dest.iterdir()}
    missing = _expected_payload_names() - present
    assert not missing, f"plugins dir lacks the bootstrap-per-profile set: {missing}"

    # The card's tail: a LATER orch-sync --dry-run (its own real subprocess,
    # same sealed env) must find the SOUL unchanged and no skills to add.
    dry = subprocess.run(
        [sys.executable,
         os.path.join(_flat_repo_dir("hscc-roles"), "hscc.py"),
         "orch-sync", "--only", profile, "--dry-run", "--json",
         "--hermes-home", str(sandbox["root"])],
        env=e2e_env, capture_output=True, text=True, timeout=300)
    assert dry.returncode == 0, dry.stderr[-800:]
    reports = json.loads(dry.stdout)["profiles"]
    row = [r for r in reports if r["profile"] == profile]
    assert row and row[0]["soul"] == "unchanged", row
    assert row[0]["skills_added"] == [], row


@hermes_runtime
def test_second_run_is_quiet(sandbox, e2e_env, registry_for):
    """Idempotence: a second ensure_profile on the provisioned home re-runs
    the payload/skills passes and LEAVES THE TEMPLATE ALONE (the home is
    marked + has a config) — SOUL bytes stable, sync 'already'."""
    name, profile = "pickolo", "pickolo-orch"
    home = sandbox["root"] / "profiles" / profile
    _seed_shared_skills(sandbox["root"])
    runner = RealWritersRunner(e2e_env)
    lifecycle.ensure_profile(name, registry_path=registry_for(name), _run=runner,
                             template_report={}, skills_report={},
                             plugins_report={})
    soul1 = (home / "SOUL.md").read_bytes()
    t2, s2 = {}, {}
    assert lifecycle.ensure_profile(name, registry_path=registry_for(name),
                                    _run=runner, template_report=t2,
                                    skills_report=s2,
                                    plugins_report={}) == "skipped"
    assert (home / "SOUL.md").read_bytes() == soul1
    assert t2["status"] == "kept (marked SOUL)", t2
    assert s2["status"] == "already", s2


# ── 4. #988 review HIGH: exists path templates ONLY genuinely bare homes ─────
# Measured by the reviewer: a bare `hscc.py orch <p>` run on an ALREADY-
# TEMPLATED home regenerates the SOUL from the spec and DELETED a hand-
# written project section inside `## Role:`. The exists-path gate is
# MARKER-FIRST (t_a5c4b3e1 tightened the first, disjunctive version):
# "bare" == the SOUL carries no `## Role:` marker (or is unreadable). A
# marked home is never re-templated, config.yaml present or not — it
# reports `lifecycle._ORCH_KEEP_TOKEN`, or the distinct
# `_ORCH_KEEP_NO_CONFIG_TOKEN` when config.yaml is missing (config
# provisioning stays separate and additive). The payload pass and
# orch-sync stay on both paths (orch-sync preserves the role body —
# reviewer-measured `soul=unchanged`).

MARKED_SOUL = ("# SOUL\n\n## Role: pickolo-orch\n\nrole body\n\n"
               "## Operational\n\nops body\n")
BARE_SOUL = "# SOUL\n\nA generic Hermes soul carrying no identity markers.\n"


def _seed_orch_home(sandbox, profile, soul, with_config=True):
    home = sandbox["root"] / "profiles" / profile
    home.mkdir(parents=True, exist_ok=True)
    (home / "SOUL.md").write_text(soul, encoding="utf-8")
    if with_config:
        (home / "config.yaml").write_text("toolsets: []\n", encoding="utf-8")
    return home


def test_exists_path_marked_home_is_never_retemplated(sandbox):
    """THE review pin (fake runners): marked SOUL + config.yaml present =>
    the `orch` writer is NEVER invoked and the token says why."""
    home = _seed_orch_home(sandbox, "pickolo-orch", MARKED_SOUL)
    runner = Runner(exists=["pickolo-orch"])
    t = {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t) == "skipped"
    assert runner.orch_calls == [], runner.calls
    assert t["status"] == "kept (marked SOUL)"
    assert (home / "SOUL.md").read_text(encoding="utf-8") == MARKED_SOUL


def test_exists_path_marked_home_without_config_is_never_templated(sandbox):
    """t_a5c4b3e1 (the #988 approval nit): MARKER-FIRST. The first bare test
    counted a missing config.yaml as bare EVEN ON A MARKED HOME, so a
    re-run regenerated that home's hand-written role body. The marker now
    decides: zero `orch` writer calls, the distinct keep token names the
    half-provisioned config, and nothing here fabricates config content —
    config provisioning for a marked home stays separate and additive."""
    home = _seed_orch_home(sandbox, "pickolo-orch", MARKED_SOUL,
                           with_config=False)
    runner = Runner(exists=["pickolo-orch"])
    t = {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t) == "skipped"
    assert runner.orch_calls == [], runner.calls
    assert t["status"] == lifecycle._ORCH_KEEP_NO_CONFIG_TOKEN, t
    assert (home / "SOUL.md").read_text(encoding="utf-8") == MARKED_SOUL
    assert not (home / "config.yaml").exists(), \
        "the kept path must not answer a missing config with template bytes"


def test_exists_path_bare_home_without_config_still_repairs(sandbox):
    """The old disjunct survives as a repair for GENUINELY bare homes: a
    crashed create run leaves a generic SOUL AND no config — the template
    pass still runs for it (nothing hand-written can be clobbered)."""
    _seed_orch_home(sandbox, "pickolo-orch", BARE_SOUL, with_config=False)
    runner = Runner(exists=["pickolo-orch"])
    t = {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t) == "skipped"
    assert len(runner.orch_calls) == 1
    assert not t["status"].startswith("kept"), t


def test_gate_holds_even_without_a_template_report(sandbox):
    """The protection of a marked home is not a reporting feature. The
    pre-fix gate short-circuited when the caller passed no
    ``template_report`` and ran the writer anyway; the marker-first gate
    is evaluated on EVERY exists run — zero writer calls, SOUL untouched,
    report or no report."""
    home = _seed_orch_home(sandbox, "pickolo-orch", MARKED_SOUL)
    runner = Runner(exists=["pickolo-orch"])
    assert lifecycle.ensure_profile("pickolo", _run=runner) == "skipped"
    assert runner.orch_calls == [], runner.calls
    assert (home / "SOUL.md").read_text(encoding="utf-8") == MARKED_SOUL


def test_exists_path_bare_soul_still_repairs(sandbox):
    """A bare home from a crashed first run — generic SOUL, config present —
    is still repaired (the R5 posture t_20559af9 established)."""
    _seed_orch_home(sandbox, "pickolo-orch", BARE_SOUL)
    runner = Runner(exists=["pickolo-orch"])
    t = {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t) == "skipped"
    assert len(runner.orch_calls) == 1
    assert t["status"] != "kept (marked SOUL)"


def test_create_path_is_never_gated(sandbox):
    """The gate is exists-only: a create-path run always templates, even if
    a stray home dir on disk already looks marked."""
    _seed_orch_home(sandbox, "pickolo-orch", MARKED_SOUL)
    runner = Runner()  # pickolo-orch NOT in profile list => create path
    t = {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t) == "created"
    assert len(runner.orch_calls) == 1


def test_gate_swallows_environment_faults(sandbox):
    """A home dir that cannot exist yet (no profiles tree at all) is bare,
    not an error: the gate never raises, the template pass runs."""
    (sandbox["root"] / "profiles").rmdir()  # no home, no profiles dir
    runner = Runner(exists=["pickolo-orch"])
    t = {}
    assert lifecycle.ensure_profile("pickolo", _run=runner,
                                    template_report=t) == "skipped"
    assert len(runner.orch_calls) == 1


@hermes_runtime
def test_customized_marked_soul_survives_exists_path_byte_identical(
        sandbox, e2e_env, registry_for):
    """THE fixup-round pin, real writers. Provision a home, then hand-write
    an `### <project> specifics` block INSIDE `## Role:` — the exact shape
    the reviewer measured a bare `orch` re-run deleting (9 lines gone).
    The exists path must leave the SOUL BYTE-IDENTICAL: the template writer
    never runs on a marked home, and the payload/skill passes that DO run
    preserve the role body."""
    name, profile = "pickolo", "pickolo-orch"
    home = sandbox["root"] / "profiles" / profile
    _seed_shared_skills(sandbox["root"])
    runner = RealWritersRunner(e2e_env)
    lifecycle.ensure_profile(name, registry_path=registry_for(name),
                             _run=runner, template_report={},
                             skills_report={}, plugins_report={})

    soul_path = home / "SOUL.md"
    text = soul_path.read_text(encoding="utf-8")
    custom = "### pickolo specifics\n\nNever delete this project rule.\n\n"
    role_at = text.index("## Role: ")
    next_h2 = text.index("\n## ", role_at + len("## Role:"))
    soul_path.write_text(text[:next_h2 + 1] + custom + text[next_h2 + 1:],
                         encoding="utf-8")
    before = soul_path.read_bytes()

    t2, s2 = {}, {}
    assert lifecycle.ensure_profile(name, registry_path=registry_for(name),
                                    _run=runner, template_report=t2,
                                    skills_report=s2,
                                    plugins_report={}) == "skipped"
    assert t2["status"] == "kept (marked SOUL)", t2
    after = soul_path.read_bytes()
    assert after == before, (
        "exists path changed a customized marked SOUL — the template gate "
        f"failed; {len(before)} -> {len(after)} bytes")
    assert custom.encode("utf-8") in after


@hermes_runtime
def test_marked_home_without_config_survives_exists_path_byte_identical(
        sandbox, e2e_env, registry_for):
    """THE #988-nit pin, real writers. Provision a home the normal way, then
    DELETE its config.yaml — the reviewer's half-provisioned marked home.
    The old disjunctive bare test called this "bare" and let the `orch`
    writer regenerate the marked SOUL. Marker-first: the SOUL must come
    out BYTE-IDENTICAL, the distinct keep token must say why, and config
    is handled additively — this path never answers a missing config with
    the SOUL writer, so the template's model block must not appear."""
    name, profile = "pickolo", "pickolo-orch"
    home = sandbox["root"] / "profiles" / profile
    _seed_shared_skills(sandbox["root"])
    runner = RealWritersRunner(e2e_env)
    lifecycle.ensure_profile(name, registry_path=registry_for(name),
                             _run=runner, template_report={},
                             skills_report={}, plugins_report={})

    soul_path = home / "SOUL.md"
    before = soul_path.read_bytes()
    (home / "config.yaml").unlink()

    t2 = {}
    assert lifecycle.ensure_profile(name, registry_path=registry_for(name),
                                    _run=runner, template_report=t2,
                                    skills_report={},
                                    plugins_report={}) == "skipped"
    assert t2["status"] == lifecycle._ORCH_KEEP_NO_CONFIG_TOKEN, t2
    after = soul_path.read_bytes()
    assert after == before, (
        "exists path re-templated a marked home whose config went missing "
        f"— {len(before)} -> {len(after)} bytes")
    config = home / "config.yaml"
    if config.exists():
        # Additive at most: a tier/orchpad pass may have written its own
        # keys back — the TEMPLATE writer's payload must not be among
        # them (its project model block is what `orch --apply` writes).
        assert "api_key" not in config.read_text(encoding="utf-8"), (
            "the template model block appeared without the template pass")
