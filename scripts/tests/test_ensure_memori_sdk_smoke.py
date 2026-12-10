"""ensure_memori_sdk smoke: the SDK import must be followed by a real
write+recall round-trip against a throwaway database (t_0aba2428).

Hermetic and import-light: a fake runner stands in for the subprocess the
smoke embeds as SMOKE_SOURCE, so no memori SDK is needed to run this file.
The real round-trip was proven once against the live SDK before landing.
"""

from __future__ import annotations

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


class FakeRunner:
    """Stands in for the smoke's subprocess contract.

    Import checks answer from ``have``; smoke calls (argv shaped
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
        if len(argv) == 5 and argv[3] == ems.SMOKE_SOURCE:
            self.db_paths.append(argv[-1])
            return subprocess.CompletedProcess(argv, self.smoke_rc, "", "")
        raise AssertionError(argv)


def test_smoke_ok_reports_ok_and_keeps_report_clean(tmp_path):
    py = _env(tmp_path, "i1", "e1")
    run = FakeRunner(have={str(py)}, smoke_rc=0)
    report = ems.ensure(tmp_path, apply=False, run=run, smoke=True)
    assert report["environments"] == [{"python": str(py), "status": "present", "smoke": "ok"}]
    assert report["warnings"] == []
    assert report["ok"] is True


def test_smoke_fail_warns_but_never_moves_ok_or_exit_code(tmp_path):
    py = _env(tmp_path, "i1", "e1")
    run = FakeRunner(have={str(py)}, smoke_rc=1)
    report = ems.ensure(tmp_path, apply=False, run=run, smoke=True)
    env = report["environments"][0]
    assert env["status"] == "present"          # import check stands on its own
    assert env["smoke"] == "fail"
    assert report["warnings"] == [f"memori import ok but the write+recall smoke failed for {py}"]
    assert report["ok"] is True                # warn-only: exit-code contract unchanged
    # main()'s exit code is driven by report["ok"] alone — a smoke fail keeps 0:
    assert (0 if report["ok"] else 1) == 0


def test_smoke_runs_only_where_the_sdk_actually_exists(tmp_path):
    with_sdk = _env(tmp_path, "i1", "e1")
    _env(tmp_path, "i1", "e2")
    run = FakeRunner(have={str(with_sdk)})
    report = ems.ensure(tmp_path, apply=False, run=run, smoke=True)
    by_status = {e["status"]: e for e in report["environments"]}
    assert by_status["missing"].keys() == {"python", "status"}   # no smoke key on absent SDK
    assert len(run.db_paths) == 1


def test_smoke_never_runs_without_the_smoke_flag(tmp_path):
    py = _env(tmp_path, "i1", "e1")
    run = FakeRunner(have={str(py)})
    report = ems.ensure(tmp_path, apply=False, run=run)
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
