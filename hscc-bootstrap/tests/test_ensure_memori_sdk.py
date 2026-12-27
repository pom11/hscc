"""ensure_memori_sdk: the named six-package set must exist in the environment
the LIVE launcher runs (t_4b0e7956, scoped by the 1076 send-back; the set
extended with orchpad by t_28e86fe7, and with protobuf==6.33.6 by t_36a13d5f —
the memori chain imports google.protobuf even on the local BYODB path).

The law (reviewer, PR 1076): resolve ONLY the install the runtime checkout's
launcher selects — `<checkout>/.hermes/bin/hermes` published, install state
`installs/<sha256(str(resolve(checkout)))[:16]>`, facts.json
`packages.venv.environment`. Every other install under `installs/`, marked or
not, stays out: on the real home 19 installs each carry a valid launcher
record and only the checkout's is ever executed.

Hermetic: fake environment trees under tmp_path and a fake runner, so no
interpreter is probed and nothing is installed.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import ensure_memori_sdk as ems  # noqa: E402


def _env(home: Path, install: str, env: str) -> Path:
    py = home / "installs" / install / "environments" / env / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("")
    return py


def _record_launcher_env(home: Path, install: str, env: str) -> None:
    """Write the facts.json the launcher actually selects from (pm's
    ``_read_recorded_venv``): ``packages.venv.environment`` names the venv, and
    the venv carries the ``pyvenv.cfg`` that check insists on."""
    root = home / "installs" / install
    venv = root / "environments" / env / "venv"
    (venv / "pyvenv.cfg").parent.mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text("home = bin\n")

    (root / "facts.json").write_text(
        json.dumps({"packages": {"venv": {"environment": str(venv)}}, "schema": 1}),
        encoding="utf-8",
    )


def _key(checkout: Path) -> str:
    """pm.environments.install_key — the ONLY install a checkout resolves."""
    return hashlib.sha256(str(Path(checkout).resolve()).encode("utf-8")).hexdigest()[:16]


def _launcher_checkout(home: Path, name: str = "hermes-agent") -> Path:
    """A runtime checkout with the launcher pm publishes at publication."""
    checkout = home / name
    (checkout / ".hermes" / "bin").mkdir(parents=True)
    (checkout / ".hermes" / "bin" / "hermes").write_text("#!/bin/sh\n")
    return checkout


def _runtime_env(home: Path, checkout: Path, env: str = "e1") -> Path:
    """installs/<key(checkout)> with a recorded generation; returns its python."""
    key = _key(checkout)
    py = _env(home, key, env)
    _record_launcher_env(home, key, env)
    return py


#: The two probes a complete environment passes — the keys of FakeRunner.have.
MODULES = ("memori.embeddings", "orchpad")


def _have_both(run: "FakeRunner", py: Path) -> None:
    for mod in MODULES:
        run.have.add((str(py), mod))


class FakeRunner:
    """Answers the probe and install programs over a fake set of
    (python, module) pairs. An install succeeds only for the pins it is
    actually given: a set that omits orchpad never grants the orchpad
    module, so a refused/skipped package stays visibly missing."""

    def __init__(self, have: set[tuple[str, str]], fail_install: bool = False):
        self.have = set(have)
        self.fail_install = fail_install
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[-2:] == ["-c", "import memori.embeddings"]:
            ok = (argv[0], "memori.embeddings") in self.have
            return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")
        if argv[-2:] == ["-c", "import orchpad"]:
            ok = (argv[0], "orchpad") in self.have
            return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")
        if "install" in argv:
            if self.fail_install:
                return subprocess.CompletedProcess(argv, 1, "", "resolver said no")
            py = argv[argv.index("--python") + 1] if "--python" in argv else argv[0]
            for pin in argv:
                if pin.startswith("memori=="):
                    self.have.add((py, "memori.embeddings"))
                elif pin.startswith("orchpad"):
                    self.have.add((py, "orchpad"))
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)


# ── the 1076 law: exactly the checkout's launcher env ──────────────────────

def test_two_marked_installs_resolve_only_the_checkouts(tmp_path):
    """The reviewer's case (and the live home's shape): two marked installs,
    each with a launcher record, of which only one is the checkout's — the
    result is exactly that one. Not 2, not 19."""
    checkout = _launcher_checkout(tmp_path)
    mine = _runtime_env(tmp_path, checkout)
    (tmp_path / "installs" / _key(checkout) / "test-environment").mkdir()
    other_key = "0" * 16
    _env(tmp_path, other_key, "e1")
    _record_launcher_env(tmp_path, other_key, "e1")
    (tmp_path / "installs" / other_key / "test-environment").mkdir()

    got = ems.environments(tmp_path, agent_dir=checkout)
    assert len(got) == 1
    assert got == [mine]


def test_unrelated_installs_never_resolve_even_unmarked(tmp_path):
    """An unmarked install that is not the checkout's stays out too: the
    sweep is no longer a glob, it is a resolution."""
    checkout = _launcher_checkout(tmp_path)
    mine = _runtime_env(tmp_path, checkout)
    _env(tmp_path, "unmarked-other", "e1")
    _env(tmp_path, "unmarked-other", "e2")
    assert ems.environments(tmp_path, agent_dir=checkout) == [mine]


def test_launcher_env_survives_a_test_environment_marker(tmp_path):
    """Live incident (v1.0.8 cutover): the LIVE install carried a
    test-environment/ marker while facts.json still named a working env, the
    marker-blind filter emptied environments(), and gateway + every REPL
    reported 'Memori SDK dependency missing'. The checkout's install passes
    whether or not it is marked."""
    checkout = _launcher_checkout(tmp_path)
    mine = _runtime_env(tmp_path, checkout)
    (tmp_path / "installs" / _key(checkout) / "test-environment").mkdir()
    assert ems.environments(tmp_path, agent_dir=checkout) == [mine]


def test_checkout_without_a_published_launcher_resolves_nothing(tmp_path):
    """The sweep STARTS at the launcher: a checkout pm never published one for
    runs from nothing here, so nothing is ensured."""
    checkout = tmp_path / "hermes-agent"
    checkout.mkdir()
    _runtime_env(tmp_path, checkout)  # a record exists, but nothing launches from it
    assert ems.environments(tmp_path, agent_dir=checkout) == []


def test_checkout_install_without_a_launcher_record_resolves_nothing(tmp_path):
    """An install the launcher never selected stays out — the old 'marked
    without a record is skipped' law, now for every install."""
    checkout = _launcher_checkout(tmp_path)
    _env(tmp_path, _key(checkout), "e1")
    (tmp_path / "installs" / _key(checkout) / "test-environment").mkdir()
    assert ems.environments(tmp_path, agent_dir=checkout) == []


def test_checkout_side_generations_stay_skipped(tmp_path):
    """Only the recorded generation resolves — the other generations on the
    same install are the previous builds."""
    checkout = _launcher_checkout(tmp_path)
    _env(tmp_path, _key(checkout), "e1")  # side generation, recorded is e2
    mine = _runtime_env(tmp_path, checkout, env="e2")
    assert ems.environments(tmp_path, agent_dir=checkout) == [mine]


def test_record_outside_the_install_is_refused(tmp_path):
    """pm's _read_recorded_venv refuses a record pointing outside its own
    install's environments/; the sweep mirrors the check."""
    checkout = _launcher_checkout(tmp_path)
    foreign = tmp_path / "elsewhere" / "environments" / "x" / "venv"
    (foreign / "pyvenv.cfg").parent.mkdir(parents=True)
    (foreign / "pyvenv.cfg").write_text("home = bin\n")
    root = tmp_path / "installs" / _key(checkout)
    root.mkdir(parents=True)
    (root / "facts.json").write_text(
        json.dumps({"packages": {"venv": {"environment": str(foreign)}}}), encoding="utf-8")
    assert ems.environments(tmp_path, agent_dir=checkout) == []


def test_record_without_pyvenv_cfg_is_refused(tmp_path):
    """A record naming a venv whose pyvenv.cfg vanished is 'no launcher
    env', not a half-truth: nothing is handed to pip."""
    checkout = _launcher_checkout(tmp_path)
    root = tmp_path / "installs" / _key(checkout)
    venv = root / "environments" / "e1" / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    (root / "facts.json").write_text(
        json.dumps({"packages": {"venv": {"environment": str(venv)}}}), encoding="utf-8")
    assert ems.environments(tmp_path, agent_dir=checkout) == []


def test_agent_dir_defaults_to_the_homes_ladder(tmp_path):
    """Without an explicit checkout the resolver walks the same homes ladder
    apply_patches uses (exported HERMES_HOME first), never a raw
    $HERMES_HOME-join assumption that breaks from a profile session."""
    checkout = _launcher_checkout(tmp_path)
    mine = _runtime_env(tmp_path, checkout)
    got = ems.environments(tmp_path, env={"HERMES_HOME": str(tmp_path)})
    assert got == [mine]


# ── sweep behaviour, one resolved environment at a time ────────────────────

def test_report_only_never_installs(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have=set())
    report = ems.ensure(tmp_path, apply=False, run=run, uv="uv", agent_dir=checkout)
    assert report["environments"] == [{
        "python": str(py), "status": "missing",
        "missing_packages": ["memori", "orchpad"],
    }]
    assert not any("install" in c for c in run.calls)


def test_apply_installs_pinned_set_without_deps(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have=set())
    report = ems.ensure(tmp_path, apply=True, run=run, uv="uv", agent_dir=checkout)
    assert [e["status"] for e in report["environments"]] == ["installed"]
    installs = [c for c in run.calls if "install" in c]
    assert installs == [["uv", "pip", "install", "--quiet", "--python", str(py), "--no-deps", *ems.PINS]]
    assert report["ok"] is True


def test_apply_leaves_a_present_env_untouched(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have=set())
    _have_both(run, py)
    report = ems.ensure(tmp_path, apply=True, run=run, uv="uv", agent_dir=checkout)
    assert report["environments"] == [{"python": str(py), "status": "present"}]
    assert not any("install" in c for c in run.calls)
    assert report["ok"] is True


def test_failed_install_is_reported_not_hidden(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    _runtime_env(tmp_path, checkout)
    report = ems.ensure(tmp_path, apply=True,
                        run=FakeRunner(have=set(), fail_install=True), uv="uv",
                        agent_dir=checkout)
    assert report["ok"] is False
    assert report["environments"][0]["status"] == "failed"
    assert "resolver said no" in report["environments"][0]["error"]


def test_pins_carry_protobuf_at_the_hermes_version():
    """PINS must ship protobuf==6.33.6 — the exact version every live Hermes
    runtime venv (v1.0.8 lock) already runs memori 3.3.6 on.

    The old law kept protobuf out because memori's own pin is ``protobuf<6``
    and a resolver-driven downgrade past 6.0 would break Hermes'
    google-api-core — that danger stands, an exact pin never moves anything
    a healthy env already has. What was DISPROVEN (2026-12-24, pristine
    v1.1.0 load smoke, t_36a13d5f): ``import memori.embeddings`` — the very
    import has_sdk() probes, the first line of the plugin path — walks
    ``memori/__init__ -> memori.llm._base: from google.protobuf import
    json_format``. v1.1.0's frozen non-dev sync ships NO protobuf, so a
    --no-deps memori is un-importable at cutover: the local BYODB path
    does import protobuf, and the seam owns the pin that keeps it at
    6.33.6 rather than letting a resolver downgrade it.
    """
    assert "protobuf==6.33.6" in ems.PINS
    assert "memori==3.3.6" in ems.PINS


# ---------------------------------------------------------------------------
# t_28e86fe7: the ensure set is FIVE named packages — orchpad included.
# t_36a13d5f (this rebase): SIX — protobuf==6.33.6 joins MEMORI_PINS, so the
# orchpad-refused retry still installs an importable memori set.


def test_the_ensure_set_names_six_packages():
    """The set stays NAMED in this module — no star, no wildcard index.

    Six, not five, since t_36a13d5f: protobuf==6.33.6 is a memori runtime
    dependency (its init chain imports google.protobuf) and lives in
    MEMORI_PINS, so the orchpad-refused retry still installs an importable
    memori set.
    """
    assert len(ems.PINS) == 6
    assert ems.MEMORI_PINS == ("memori==3.3.6", "faiss-cpu==1.16.0",
                               "grpcio==1.85.3", "pyfiglet==1.0.4",
                               "protobuf==6.33.6")
    assert ems.ORCHPAD_PIN in ems.PINS
    assert ems.ORCHPAD_PIN.startswith("orchpad @ git+https://")


def test_orchpad_pin_matches_the_orchpad_installer():
    """One pin, one owner: install_orchpad.py owns the orchpad tag; ensure
    must never drift its own copy past it."""
    import install_orchpad
    assert ems.ORCHPAD_PIN == install_orchpad.PIN


def test_env_missing_orchpad_is_reported_missing(tmp_path):
    """The card's red-first row: memori present, orchpad absent, check only →
    the env is NOT 'present', and the entry names orchpad."""
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have=set())
    run.have.add((str(py), "memori.embeddings"))
    report = ems.ensure(tmp_path, apply=False, run=run, uv="uv", agent_dir=checkout)
    entry = report["environments"][0]
    assert entry["status"] == "missing"
    assert entry["missing_packages"] == ["orchpad"]
    assert not any("install" in c for c in run.calls)


def test_apply_repairs_an_env_that_only_lost_orchpad(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have=set())
    run.have.add((str(py), "memori.embeddings"))
    report = ems.ensure(tmp_path, apply=True, run=run, uv="uv", agent_dir=checkout)
    assert report["environments"][0]["status"] == "installed"
    assert "missing_packages" not in report["environments"][0]
    installs = [c for c in run.calls if "install" in c]
    assert installs == [["uv", "pip", "install", "--quiet", "--python", str(py),
                         "--no-deps", *ems.PINS]]
    assert report["ok"] is True


def test_orchpad_probe_imports_orchpad(tmp_path):
    run = FakeRunner(have=set())
    assert ems.has_orchpad(Path("/x/python"), run) is False
    run.have.add(("/x/python", "orchpad"))
    assert ems.has_orchpad(Path("/x/python"), run) is True


def _refused_setup(tmp_path):
    """A launcher env whose ``venv/bin`` is a symlink resolving OUTSIDE the
    home — the spelling install_orchpad.package_install_refused (#997) exists
    to catch. Returns (home, checkout, python)."""
    home = tmp_path / "home"
    outside = tmp_path / "shared"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / "python").write_text("")
    checkout = _launcher_checkout(home)
    venv = home / "installs" / _key(checkout) / "environments" / "e1" / "venv"
    venv.mkdir(parents=True)
    (venv / "bin").symlink_to(outside / "bin")
    _record_launcher_env(home, _key(checkout), "e1")
    return home, checkout, venv / "bin" / "python"


def test_refused_orchpad_is_never_installed_and_stays_reported(tmp_path, monkeypatch):
    """#997 discipline: with HSCC_ORCHPAD_NO_PACKAGE set, an install target
    that resolves OUTSIDE this run's home (the symlinked-venv spelling that
    leaked orchpad into the LIVE venv) must not receive the orchpad pin.
    memori (the row's own subject, installed into in-home managed envs) and
    the refusal note keep the state visible instead of silently 'present'."""
    home, checkout, py = _refused_setup(tmp_path)
    monkeypatch.setenv("HSCC_ORCHPAD_NO_PACKAGE", "1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    run = FakeRunner(have=set())
    run.have.add((str(py), "memori.embeddings"))
    report = ems.ensure(home, apply=True, run=run, uv="uv", agent_dir=checkout)
    entry = report["environments"][0]
    assert not any("install" in c for c in run.calls)
    assert entry["status"] == "missing"
    assert entry["missing_packages"] == ["orchpad"]
    assert "HSCC_ORCHPAD_NO_PACKAGE" in entry["orchpad_refused"]
    assert report["ok"] is True


def test_refused_orchpad_stays_out_of_an_install_that_actually_runs(tmp_path, monkeypatch):
    """Review round 1 / F1: the no-write arm above can never SEE the
    exclusion — it returns before any install command exists. Here BOTH
    packages are missing, so the write arm runs with a refused orchpad in
    the missing set: exactly one install command, and it is MEMORI_PINS —
    the orchpad pin is excluded from a live write, not just from a
    no-op report. The env reads 'installed' (memori repaired), orchpad
    still named and refused."""
    home, checkout, py = _refused_setup(tmp_path)
    monkeypatch.setenv("HSCC_ORCHPAD_NO_PACKAGE", "1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    run = FakeRunner(have=set())          # memori AND orchpad both absent
    report = ems.ensure(home, apply=True, run=run, uv="uv", agent_dir=checkout)
    installs = [c for c in run.calls if "install" in c]
    assert installs == [["uv", "pip", "install", "--quiet", "--python", str(py),
                         "--no-deps", *ems.MEMORI_PINS]]
    assert ems.ORCHPAD_PIN not in installs[0]
    entry = report["environments"][0]
    assert entry["status"] == "installed"
    assert entry["missing_packages"] == ["orchpad"]
    assert "HSCC_ORCHPAD_NO_PACKAGE" in entry["orchpad_refused"]
    assert report["ok"] is True
# ── 0 resolved environments is a hard fail, never a green (t_20a3273d) ──────
# The memori outage this guards against was SILENT: bootstrap's memori stage
# ran with environments=[] and passed — a vacuous green indistinguishable
# from "every environment already carries the SDK". An empty sweep must be
# named, non-zero, and matchable by bootstrap.sh as its own failure class.
# Post-1076 the sweep is a RESOLUTION, so "empty" has honest shapes: a
# checkout with no published launcher, or one with no live launcher record.


def test_managed_launcher_with_unresolvable_environment_names_no_envs(tmp_path):
    """A published launcher whose install carries no facts.json record
    resolves nothing — the sweep must name THAT class: the install layout
    is broken, and bootstrap has to treat it as fatal."""
    checkout = _launcher_checkout(tmp_path)
    report = ems.ensure(tmp_path, apply=True, run=FakeRunner(have=set()),
                        uv="uv", agent_dir=checkout)
    assert report["environments"] == []
    assert report["ok"] is False
    assert report["error"].startswith(ems.NO_ENVS_ERROR)
    assert str(tmp_path) in report["error"]


def test_no_managed_launcher_anywhere_names_hermes_not_managed(tmp_path, monkeypatch):
    """t_5618ce8a: an older/hand-made Hermes publishes no launcher on any
    ladder candidate — the empty sweep is legitimate for that user (memory
    is simply off) and carries its OWN name. Sealed, not incidental: on an
    operator host the unpatched ladder reaches a real checkout with a
    launcher, which would silently make this the other class."""
    monkeypatch.setattr(ems, "_launched_agent_dir", lambda env=None: None)
    report = ems.ensure(tmp_path, apply=True, run=FakeRunner(have=set()),
                        uv="uv")
    assert report["environments"] == []
    assert report["ok"] is False
    assert report["error"].startswith(ems.NOT_MANAGED_ERROR)
    assert ems.NO_ENVS_ERROR not in report["error"]


def test_explicit_agent_dir_without_a_published_launcher_is_not_managed(tmp_path):
    """No monkeypatch this time: a caller that NAMES a checkout with no
    <checkout>/.hermes/bin/hermes gets hermes-not-managed too — the two
    classes are decided by the launcher's existence, however the checkout
    was reached."""
    checkout = tmp_path / "hermes-agent"
    checkout.mkdir()                      # a hand-made checkout: files, no launcher
    report = ems.ensure(tmp_path, apply=True, run=FakeRunner(have=set()),
                        uv="uv", agent_dir=checkout)
    assert report["ok"] is False
    assert report["error"].startswith(ems.NOT_MANAGED_ERROR)
    assert "install.sh" in report["error"], \
        "the message must tell this user how to move to a managed install"


def test_main_exits_nonzero_on_an_unresolvable_managed_env(tmp_path, monkeypatch, capsys):
    """CLI face of the fatal class: a managed checkout resolves nothing, so
    main() exits 1 and the JSON names no-environments-resolved. Patched to
    the managed shape — an unpatched run would resolve a class off the
    machine, not off the code."""
    checkout = _launcher_checkout(tmp_path)
    monkeypatch.setattr(ems, "_launched_agent_dir", lambda env=None: checkout)
    rc = ems.main(["--hermes-home", str(tmp_path)])
    assert rc == 1
    out = capsys.readouterr().out
    assert ems.NO_ENVS_ERROR in out
    assert '"ok": false' in out


def test_main_exits_nonzero_and_names_the_unmanaged_class(tmp_path, monkeypatch, capsys):
    """The CLI still fails (nothing was ensured) but names the UNMANAGED
    class — bootstrap.sh routes on that name to warn-and-continue, so a
    green-looking zero here would erase the signal and an unnamed error
    would kill an update run that must survive."""
    monkeypatch.setattr(ems, "_launched_agent_dir", lambda env=None: None)
    rc = ems.main(["--hermes-home", str(tmp_path)])
    assert rc == 1
    out = capsys.readouterr().out
    assert ems.NOT_MANAGED_ERROR in out
    assert '"ok": false' in out


def test_main_exits_zero_on_a_healthy_sweep(tmp_path, monkeypatch, capsys):
    """The hard fail must bite only on an empty sweep — a launcher env the
    record resolves and whose imports pass must still ride green through
    main()."""
    checkout = _launcher_checkout(tmp_path)
    _runtime_env(tmp_path, checkout)
    monkeypatch.setattr(ems, "_launched_agent_dir", lambda env=None: checkout)
    monkeypatch.setattr(ems, "has_sdk", lambda python, run: True)
    monkeypatch.setattr(ems, "has_orchpad", lambda python, run: True)
    monkeypatch.setattr(ems, "smoke_byodb", lambda python, run: True)
    rc = ems.main(["--hermes-home", str(tmp_path)])
    assert rc == 0
    assert '"ok": true' in capsys.readouterr().out
