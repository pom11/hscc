"""Gate laws for scripts/release_check.py at 2.24.0 (NESTED 14, t_da1f28cd).

Design docs/design/2026-12-24-nested-projects.md, "Full check (release
blocker)": for 2.24.0 ALL 12 rows gate the release, including row 12 = the
acceptance list run on the RELEASED artifact. The 2.23.0 lane shipped rows
2,3,4,5,6,9,11 as gates and rows 1,7,8,10,12 as report-only. Those five
report-only rows each carry a known gap that makes them unable to gate
honestly — this file pins the fixes, law by law:

  1. GATE_ROWS is the full 12; a non-green row 12 (or 1/7/8/10) decides the
     exit code.
  2. Row 1 checks the tree file WHERE THE DESIGN PUT IT — next to the
     registry (`~/.flightdeck/`, the product's DEFAULT_REGISTRY dir), not an
     ad-hoc .hscc/ path (the old check could
     only ever be vacuously true: nothing in 2.24.0 ever writes .hscc/).
  3. Row 7 hands _fake_hermes_checkout the ARTIFACT ROOT (the shipped call
     passed a Ctx — the row died in _pinned_tag), and demands the Upgrading
     section's report: doctor says "one-writer lock NOT active".
  4. Row 8 drives the NESTED 12 verb `sync-hermes` TWICE and enforces the
     acceptance laws on the store: no duplicates, no board set, foreign
     projects byte-kept, second run writes nothing. A failing sync is a
     FAIL — the 2.23.0 posture ("verb absent, reported, not faked") is
     retired because the verb now ships.
  5. Row 10 proves "old version works" by RUNNING an old-version command
     after the rollback, not only by reading tree.yaml back.
  6. Row 12 is the ACCEPTANCE LIST ITSELF: a named 6-item mapping onto the
     nested lane files, executed on the artifact; a missing lane file is a
     FAIL (release blocker), and a SKIP is not green.
  7. 2.24.1 (same file, t_4d99f345): a row that cannot finish says so and
     FAILs with its own evidence — row 7 reports a failed baseline install
     (rc + tail) and a missing console script instead of raising, because the
     runner's except-clause keeps ONLY the exception string and throws the
     row's accumulated evidence away; and row 10 plants its tree where the
     product reads it, next to the registry.

All hermetic: the rows' subprocesses (`run`), sandboxes and checkouts are
faked; the files the rows read/write are real files under tmp_path.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "release_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("release_check_nested14",
                                                  str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    # 3.14 @dataclass resolves annotations via sys.modules[cls.__module__] —
    # a path-loaded module must be registered BEFORE exec (same fix as the
    # e2e loader, 7377d23096).
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


rc_mod = _load()


# ── shared fake plumbing ─────────────────────────────────────────────────────

def _fake_sb(base: Path) -> "rc_mod.Sandbox":
    """A Sandbox dataclass over a real tmp dir — no shebang probe, no venv."""
    root = base / "sb"
    home = root / "home"
    hermes = home / ".hermes"
    hscc = home / ".hscc"
    (hermes / "hermes-agent").mkdir(parents=True, exist_ok=True)
    hscc.mkdir(parents=True, exist_ok=True)
    (home / ".flightdeck").mkdir(parents=True, exist_ok=True)
    registry = home / ".flightdeck" / "registry.yaml"
    registry.write_text(rc_mod.FAKE_REGISTRY.format(home=home))
    env = {"HOME": str(home), "HERMES_HOME": str(hermes), "PATH": "/usr/bin:/bin"}
    return rc_mod.Sandbox(root=root, home=home, hermes=hermes, hscc=hscc,
                          registry=registry, env=env)


def _fake_artifact(base: Path) -> Path:
    art = base / "artifact"
    (art / "hscc-bootstrap").mkdir(parents=True, exist_ok=True)
    (art / "hscc-bootstrap" / "bootstrap.sh").write_text("#!/bin/sh\nexit 0\n")
    (art / "hscc-bootstrap" / "runtime-versions.json").write_text(json.dumps(
        {"dependencies": {"hermes-agent": {"tag": "v9.9.9"}}}))
    return art


class Recorder:
    """Stands in for release_check.run: records argv, answers by a
    (subsequence -> (rc, out, err)) rule list, default rc 0 / empty."""

    def __init__(self, rules=(), default=("0", "", "")):
        self.calls = []
        self.rules = list(rules)
        self.default = default

    def __call__(self, argv, env=None, cwd=None, timeout=900,
                 stdin_empty=True):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        for needles, (r, o, e) in self.rules:
            joined = " ".join(argv)
            if all(n in joined for n in needles):
                return int(r), o, e, 0.1
        d = self.default
        return int(d[0]), d[1], d[2], 0.1

    def find(self, *needles):
        return [c for c in self.calls
                if all(n in " ".join(c) for n in needles)]


def _ctx(art, base):
    return SimpleNamespace(artifact=lambda which: art,
                           workdir=base, venv=base / "venv")


# ── 1 · the 2.24.0 gate posture ──────────────────────────────────────────────

def test_gate_rows_are_all_twelve():
    assert tuple(rc_mod.GATE_ROWS) == tuple(range(1, 13))


def test_parser_gate_default_is_2240():
    ap = rc_mod.build_parser()
    assert ap.get_default("gate") == "2.24.0"


def test_report_blocks_a_non_green_row_12():
    results = [rc_mod.RowResult(r, f"row {r}", "PASS") for r in range(1, 13)]
    results[11].verdict = "FAIL"
    args = SimpleNamespace(gate="2.24.0")
    assert rc_mod.report(results, args) == 1


def test_report_all_green_exits_zero():
    results = [rc_mod.RowResult(r, f"row {r}", "PASS") for r in range(1, 13)]
    args = SimpleNamespace(gate="2.24.0")
    assert rc_mod.report(results, args) == 0


# ── 2 · row 1: the tree file lives next to the registry ──────────────────────

def test_row1_tree_next_to_registry_blocks_the_row(tmp_path, monkeypatch):
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    monkeypatch.setattr(rc_mod, "run", Recorder(default=("0", "Done", "")))
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    # A planted tree at the DESIGN's path must block the row.
    (sb.registry.parent / "tree.yaml").write_text("version: 1\n")
    verdict, ev = rc_mod.row_1(_ctx(art, tmp_path))
    assert verdict == "FAIL", ev


def test_row1_clean_home_passes(tmp_path, monkeypatch):
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    monkeypatch.setattr(rc_mod, "run", Recorder(default=("0", "Done", "")))
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    verdict, ev = rc_mod.row_1(_ctx(art, tmp_path))
    assert verdict == "PASS", ev


# ── 3 · row 7: warning AND the named lock report ────────────────────────────

def _row7(tmp_path, monkeypatch, doctor_out):
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    # Row 7 runs the INSTALLED console script, and says so and FAILs when it
    # is missing (the row-9 guard) rather than raising FileNotFoundError out
    # of the runner — so the fixture has to install one.
    script = sb.hermes / "hermes-agent" / "venv" / "bin" / "hscc"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    seen = []
    monkeypatch.setattr(rc_mod, "_fake_hermes_checkout",
                        lambda agent, kind, root: seen.append(root))
    rec = Recorder(rules=[
        (["bootstrap.sh", "--yes"],
         ("0", "patch 0021 does NOT apply: FAILED", "")),
        (["doctor"], ("0", doctor_out, "")),
        (["project", "tree"], ("0", "one-writer lock: NOT active — patched "
                                     "Hermes not running", "")),
    ])
    monkeypatch.setattr(rc_mod, "run", rec)
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    verdict, ev = rc_mod.row_7(_ctx(art, tmp_path))
    return verdict, ev, rec, seen, sb


def test_row7_passes_with_warning_and_lock_report(tmp_path, monkeypatch):
    verdict, ev, rec, seen, _sb = _row7(
        tmp_path, monkeypatch,
        "○ one-writer lock NOT active — the 0021 dispatch-gate patch is "
        "not in the Hermes history")
    assert verdict == "PASS", ev
    assert rec.find("doctor"), "row 7 must run the released `hscc doctor`"


def test_row7_fails_without_the_lock_report(tmp_path, monkeypatch):
    verdict, ev, rec, seen, _sb = _row7(tmp_path, monkeypatch, "all rows green")
    assert verdict == "FAIL", ev


def test_row7_checkout_helper_gets_a_real_path(tmp_path, monkeypatch):
    _verdict, _ev, _rec, seen, _sb = _row7(tmp_path, monkeypatch, "whatever")
    # The shipped row passed the Ctx object; _pinned_tag needs a Path.
    assert seen and isinstance(seen[0], Path)


def test_row7_checkout_carries_the_hermes_cli_the_product_imports(
        tmp_path, monkeypatch):
    """MEASURED, row 7 against the v2.24.0 artifact: the baseline install
    came back rc=1 with `ModuleNotFoundError: No module named 'hermes_cli'`
    from flightdeck/core/hermes_sync.py:74, because 2.24.0 fabricated a
    checkout with README.md + venv only. A real Hermes checkout always ships
    hermes_cli, so the row's fabrication was incomplete and the row never got
    to the patch warning or the lock report it exists to check."""
    _verdict, _ev, _rec, _seen, sb = _row7(tmp_path, monkeypatch, "whatever")
    pkg = sb.hermes / "hermes-agent" / "hermes_cli"
    for name in ("__init__.py", "profiles.py", "projects_db.py"):
        assert (pkg / name).is_file(), \
            f"row 7's fabricated checkout is missing hermes_cli/{name}"


def test_row7_missing_console_script_fails_with_evidence(tmp_path,
                                                        monkeypatch):
    """2.24.0 shape: no console script yet → FileNotFoundError rose OUT of
    the row, and the runner keeps only `f"{type}: {exc}"` (release_check's
    except-clause), so the row's two bootstrap rcs and every warning line it
    had already gathered were discarded. A 5s FAIL that names a path and
    nothing else cannot be triaged. The row now reports and FAILs locally."""
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)          # no venv/bin/hscc planted
    monkeypatch.setattr(rc_mod, "_fake_hermes_checkout", lambda *a: None)
    monkeypatch.setattr(rc_mod, "run", Recorder(rules=[
        (["bootstrap.sh", "--yes"],
         ("0", "patch 0021 does NOT apply: FAILED", "")),
    ]))
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    verdict, ev = rc_mod.row_7(_ctx(art, tmp_path))
    assert verdict == "FAIL", ev
    assert any("MISSING" in ln for ln in ev), ev
    assert any("rc=0" in ln for ln in ev), \
        f"the bootstrap history must survive the failure: {ev}"


def test_row7_failing_baseline_install_reports_rc_and_tail(tmp_path,
                                                          monkeypatch):
    """Same law for the OTHER half: a baseline install that fails must name
    its own rc and a tail, not die later on the missing script it never got
    to install (the 2.24.0 shape)."""
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    monkeypatch.setattr(rc_mod, "_fake_hermes_checkout", lambda *a: None)
    monkeypatch.setattr(rc_mod, "run", Recorder(rules=[
        (["bootstrap.sh", "--yes"], ("1", "", "stage uv-venv: boom")),
    ]))
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    verdict, ev = rc_mod.row_7(_ctx(art, tmp_path))
    assert verdict == "FAIL", ev
    assert any("rc=1" in ln for ln in ev), ev
    assert any("boom" in ln for ln in ev), \
        f"the failing stage tail must be in the evidence: {ev}"


# ── 4 · row 8: sync-hermes twice, store laws enforced ────────────────────────

def _row8_store(sb, projects):
    """Where row 8's fabricated Hermes store lives, and what it holds."""
    return sb.hermes / "projects-fake-store.json"


def _seed_store(sb):
    _row8_store(sb, None).write_text(json.dumps({"projects": [
        {"slug": "keepme", "folders": [str(sb.home / "repos" / "alphaone")],
         "primary_path": str(sb.home / "repos" / "alphaone"),
         "agents": ["default"], "archived": False,
         "board_slug": "keepme-board"},
        {"slug": "alsome", "folders": [str(sb.home / "foreign" / "alsome")],
         "primary_path": str(sb.home / "foreign" / "alsome"),
         "agents": ["default"], "archived": False, "board_slug": None},
    ]}))


def _row8(tmp_path, monkeypatch, *, sync_rc="0", second_writes=False,
          board_on_created=False, out_of_order=False):
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    state = {"n": 0}

    def fake_run(argv, env=None, cwd=None, timeout=900, stdin_empty=True):
        argv = [str(a) for a in argv]
        joined = " ".join(argv)
        if "sync-hermes" in joined:
            state["n"] += 1
            if sync_rc != "0":
                return int(sync_rc), "", "no such command: sync-hermes", 0.1
            store = _row8_store(sb, None)
            doc = json.loads(store.read_text())
            projects = doc["projects"]
            if state["n"] == 1:
                for want in ("bettwo", "gammaon"):
                    if any(p["slug"] == want for p in projects):
                        continue
                    created = {
                        "slug": want,
                        "folders": [str(sb.home / "repos" / want)],
                        "primary_path": str(sb.home / "repos" / want),
                        "agents": [f"{want}-orch"], "archived": False,
                        "board_slug": want if board_on_created else None}
                    if out_of_order:
                        projects.insert(0, created)
                    else:
                        projects.append(created)
                for p in projects:
                    if p["slug"] == "keepme" and \
                            "alphaone-orch" not in p["agents"]:
                        p["agents"] = sorted(
                            set(p["agents"]) | {"alphaone-orch"})
            elif second_writes:
                projects.append(
                    {"slug": "bettwo-2", "folders": [],
                     "primary_path": str(sb.home / "repos" / "bettwo"),
                     "agents": ["bettwo-orch"], "archived": False,
                     "board_slug": None})
            store.write_text(json.dumps(doc))
            return 0, "counts: ok", "", 0.1
        return 0, "", "", 0.1

    monkeypatch.setattr(rc_mod, "run", fake_run)
    verdict, ev = rc_mod.row_8(_ctx(art, tmp_path))
    return verdict, ev, state


def test_row8_sync_verb_runs_twice_and_gates(tmp_path, monkeypatch):
    verdict, ev, state = _row8(tmp_path, monkeypatch)
    assert state["n"] == 2, "row 8 must run sync-hermes TWICE (sync twice law)"
    assert verdict == "PASS", ev


def test_row8_a_failing_sync_fails_the_row(tmp_path, monkeypatch):
    verdict, ev, state = _row8(tmp_path, monkeypatch, sync_rc="1")
    assert state["n"] >= 1
    assert verdict == "FAIL", ev


def test_row8_second_sync_writing_fails_the_row(tmp_path, monkeypatch):
    verdict, ev, state = _row8(tmp_path, monkeypatch, second_writes=True)
    assert verdict == "FAIL", ev


def test_row8_board_never_set_law(tmp_path, monkeypatch):
    # A created row carrying a board is the release-blocking violation.
    verdict, ev, state = _row8(tmp_path, monkeypatch, board_on_created=True)
    assert verdict == "FAIL", ev


# ── 5 · row 10: the OLD version must actually run after rollback ────────────

def _row10(tmp_path, monkeypatch, *, old_cmd_rc="0"):
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    hscc = sb.hermes / "hermes-agent" / "venv" / "bin" / "hscc"
    rec = Recorder(rules=[
        ([str(hscc), "project", "list"], (old_cmd_rc, "alphaone\nbettwo", "")),
    ])
    monkeypatch.setattr(rc_mod, "run", rec)
    verdict, ev = rc_mod.row_10(_ctx(art, tmp_path))
    return verdict, rec


def test_row10_runs_old_version_after_rollback(tmp_path, monkeypatch):
    verdict, rec = _row10(tmp_path, monkeypatch)
    assert rec.find("project", "list"), \
        "row 10 must run an old-version project command after the rollback"


def test_row10_failing_old_version_fails_the_row(tmp_path, monkeypatch):
    verdict, _rec = _row10(tmp_path, monkeypatch, old_cmd_rc="1")
    assert verdict == "FAIL"


def test_row10_tree_is_planted_where_the_product_reads_it(tmp_path,
                                                          monkeypatch):
    """2.24.0 planted row 10's tree at `.hscc/tree.yaml` — the exact path row
    1 documents as the 2.23.0 "path nothing writes" bug. The survival assert
    then graded a file the product never writes or reads: green no matter what
    an upgrade or a rollback did to the real tree. The row must plant next to
    the registry (flightdeck.core.tree.resolve_tree_path)."""
    art = _fake_artifact(tmp_path)
    sb = _fake_sb(tmp_path)
    monkeypatch.setattr(rc_mod, "make_sandbox", lambda *a, **k: sb)
    hscc = sb.hermes / "hermes-agent" / "venv" / "bin" / "hscc"
    monkeypatch.setattr(rc_mod, "run", Recorder(rules=[
        ([str(hscc), "project", "list"], ("0", "alphaone\nbettwo", "")),
    ]))
    verdict, ev = rc_mod.row_10(_ctx(art, tmp_path))
    assert (sb.registry.parent / "tree.yaml").is_file(), \
        f"tree.yaml must sit next to the registry the product reads: {ev}"
    assert not (sb.hscc / "tree.yaml").exists(), \
        "row 10 still plants the .hscc/tree.yaml nothing reads — a " \
        "vacuously-green survival assert"


# ── 6 · row 12: the acceptance list, named, on the artifact ─────────────────

def _artifact_with_lanes(base):
    art = _fake_artifact(base)
    proj = art / "hscc-project"
    for _text, rel in rc_mod.ACCEPTANCE_ITEMS:
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text("# lane\n")
    return art


def test_row12_acceptance_items_are_six_and_named():
    items = rc_mod.ACCEPTANCE_ITEMS
    assert len(items) == 6
    for text, rel in items:
        assert isinstance(text, str) and text
        assert rel.startswith("tests/")


def test_row12_lanes_exist_in_the_checkout():
    """Drift guard: every artifact path row 12 drives is a REAL test file —
    the mapping cannot quietly point at a renamed lane."""
    for _text, rel in rc_mod.ACCEPTANCE_ITEMS:
        assert (REPO / "hscc-project" / rel).is_file(), rel


def test_row12_drives_exactly_the_lane_files(tmp_path, monkeypatch):
    art = _artifact_with_lanes(tmp_path)
    monkeypatch.setattr(rc_mod, "make_sandbox",
                        lambda *a, **k: _fake_sb(tmp_path))
    rec = Recorder(default=("0", "18 passed in 4.00s", ""))
    monkeypatch.setattr(rc_mod, "run", rec)
    verdict, ev = rc_mod.row_12(_ctx(art, tmp_path))
    assert verdict == "PASS", ev
    pytest_calls = rec.find("pytest")
    assert len(pytest_calls) == 1
    called = " ".join(pytest_calls[0])
    for _t, rel in rc_mod.ACCEPTANCE_ITEMS:
        assert rel in called, f"row 12 must pass every acceptance lane: {called}"


def test_row12_missing_lane_file_is_a_fail_not_a_skip(tmp_path, monkeypatch):
    art = _fake_artifact(tmp_path)      # artifact WITHOUT hscc-project/tests
    monkeypatch.setattr(rc_mod, "make_sandbox",
                        lambda *a, **k: _fake_sb(tmp_path))
    monkeypatch.setattr(rc_mod, "run", Recorder())
    verdict, ev = rc_mod.row_12(_ctx(art, tmp_path))
    assert verdict == "FAIL", ev


def test_row12_skip_is_not_green(tmp_path, monkeypatch):
    art = _artifact_with_lanes(tmp_path)
    monkeypatch.setattr(rc_mod, "make_sandbox",
                        lambda *a, **k: _fake_sb(tmp_path))
    rec = Recorder(default=("0", "16 passed 2 skipped in 4.00s", ""))
    monkeypatch.setattr(rc_mod, "run", rec)
    verdict, ev = rc_mod.row_12(_ctx(art, tmp_path))
    assert verdict == "FAIL", ev


def test_row12_failure_summary_is_a_fail(tmp_path, monkeypatch):
    art = _artifact_with_lanes(tmp_path)
    monkeypatch.setattr(rc_mod, "make_sandbox",
                        lambda *a, **k: _fake_sb(tmp_path))
    rec = Recorder(default=("1", "1 failed 17 passed", ""))
    monkeypatch.setattr(rc_mod, "run", rec)
    verdict, ev = rc_mod.row_12(_ctx(art, tmp_path))
    assert verdict == "FAIL", ev
