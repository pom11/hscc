"""ensure_memori_sdk smoke: the SDK import must be followed by a real
write+recall round-trip against a throwaway database (t_0aba2428).

Hermetic and import-light: a fake runner stands in for the subprocess the
smoke embeds as SMOKE_SOURCE, so no memori SDK is needed to run this file.
The real round-trip was proven once against the live SDK before landing.

Seeding follows the launcher-env law (t_ebc99f12, mirrors
hscc-bootstrap/tests/test_ensure_memori_sdk.py): ``ensure()`` resolves
exactly the runtime checkout's launcher env — a published
``<checkout>/.hermes/bin/hermes`` plus a live facts.json record at
``installs/<install_key(checkout)>`` — so every ``ensure()``-driving test
seeds a launcher checkout and passes ``agent_dir`` explicitly.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "hscc-bootstrap"))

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
    """Stands in for the smoke's subprocess contract.

    Import checks answer from ``have`` — membership means the env carries the
    FULL named set, so both the memori and the orchpad probe (t_28e86fe7)
    answer from it; smoke calls (argv shaped
    ``[python, -I, -c, SMOKE_SOURCE, db]``, the contract smoke_byodb emits)
    record their db path and answer with ``smoke_rc``.
    """

    def __init__(self, have: set[str], smoke_rc: int = 0):
        self.have = set(have)
        self.smoke_rc = smoke_rc
        self.db_paths: list[str] = []
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[-2:] == ["-c", "import memori.embeddings"]:
            return subprocess.CompletedProcess(argv, 0 if argv[0] in self.have else 1, "", "")
        if argv[-2:] == ["-c", "import orchpad"]:
            return subprocess.CompletedProcess(argv, 0 if argv[0] in self.have else 1, "", "")
        if len(argv) == 5 and argv[3] == ems.SMOKE_SOURCE:
            self.db_paths.append(argv[-1])
            return subprocess.CompletedProcess(argv, self.smoke_rc, "", "")
        raise AssertionError(argv)


def test_smoke_ok_reports_ok_and_keeps_report_clean(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have={str(py)}, smoke_rc=0)
    report = ems.ensure(tmp_path, apply=False, run=run, smoke=True, agent_dir=checkout)
    assert report["environments"] == [{"python": str(py), "status": "present", "smoke": "ok"}]
    assert report["warnings"] == []
    assert report["ok"] is True


def test_smoke_fail_warns_but_never_moves_ok_or_exit_code(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have={str(py)}, smoke_rc=1)
    report = ems.ensure(tmp_path, apply=False, run=run, smoke=True, agent_dir=checkout)
    env = report["environments"][0]
    assert env["status"] == "present"          # import check stands on its own
    assert env["smoke"] == "fail"
    assert report["warnings"] == [f"memori import ok but the write+recall smoke failed for {py}"]
    assert report["ok"] is True                # warn-only: exit-code contract unchanged
    # main()'s exit code is driven by report["ok"] alone — a smoke fail keeps 0:
    assert (0 if report["ok"] else 1) == 0


def test_smoke_runs_only_where_the_sdk_actually_exists(tmp_path):
    # One resolvable env under the launcher-env law, so both sides of the
    # contract get their own ensure(): a failed import never smokes, a
    # passing one does.
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run_absent = FakeRunner(have=set())
    report = ems.ensure(tmp_path, apply=False, run=run_absent, smoke=True,
                        agent_dir=checkout)
    # no smoke key on an env without the set; the entry names what it lacks
    assert report["environments"] == [{
        "python": str(py), "status": "missing",
        "missing_packages": ["memori", "orchpad"],
    }]
    assert run_absent.db_paths == []           # SDK absent: the smoke never ran

    run_present = FakeRunner(have={str(py)})
    report = ems.ensure(tmp_path, apply=False, run=run_present, smoke=True,
                        agent_dir=checkout)
    assert [e["status"] for e in report["environments"]] == ["present"]
    assert len(run_present.db_paths) == 1      # SDK present: it ran once


def test_smoke_never_runs_without_the_smoke_flag(tmp_path):
    checkout = _launcher_checkout(tmp_path)
    py = _runtime_env(tmp_path, checkout)
    run = FakeRunner(have={str(py)})
    report = ems.ensure(tmp_path, apply=False, run=run, agent_dir=checkout)
    assert report == {"environments": [{"python": str(py), "status": "present"}], "ok": True}
    assert run.db_paths == []


def test_smoke_db_is_under_the_temp_parent_and_cleaned_up(tmp_path):
    run = FakeRunner(have=set(), smoke_rc=0)
    assert ems.smoke_byodb(Path("python"), run=run, tmp_parent=str(tmp_path)) is True
    assert len(run.db_paths) == 1
    db = Path(run.db_paths[0])
    assert db.is_relative_to(tmp_path.resolve()) or tmp_path in db.parents
    assert db.name.endswith(".db")
    home = str(Path.home())
    assert not str(db).startswith(home), "smoke db must never sit under the home dir"
    # the private temp dir is gone again, db included
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith("memori-sdk-smoke-")]
    assert leftovers == []


def test_smoke_swallows_a_raising_runner(tmp_path):
    def raiser(argv):
        raise subprocess.TimeoutExpired(argv, 600)

    assert ems.smoke_byodb(Path("python"), run=raiser, tmp_parent=str(tmp_path)) is False
    assert list(tmp_path.iterdir()) == []      # temp dir cleaned even on the error path
