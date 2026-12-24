"""ensure_memori_sdk: the memori SDK must exist in the environment the LIVE
launcher runs (t_4b0e7956, scoped by the 1076 send-back).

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


class FakeRunner:
    def __init__(self, have: set[str], fail_install: bool = False):
        self.have = set(have)
        self.fail_install = fail_install
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[-2:] == ["-c", "import memori.embeddings"]:
            return subprocess.CompletedProcess(argv, 0 if argv[0] in self.have else 1, "", "")
        if "install" in argv:
            if self.fail_install:
                return subprocess.CompletedProcess(argv, 1, "", "resolver said no")
            self.have.add(argv[argv.index("--python") + 1] if "--python" in argv else argv[0])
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
    assert report["environments"] == [{"python": str(py), "status": "missing"}]
    assert not any("install" in c for c in run.calls)


def test_apply_installs_pinned_sdk_without_deps(tmp_path):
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
    run = FakeRunner(have={str(py)})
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
