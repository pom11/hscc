"""W2 purge e2e — the isolation harness for `project new` -> `remove --purge`.

Runs, in a throwaway HOME (never the operator's):

    hscc project new <NAME> --repo <sandbox>/dev/<NAME> --apply
    hscc project remove <NAME> --purge --apply

and asserts the teardown post-conditions. The board assertions deliberately
do NOT use `not board_exists(...)`: a retired board keeps an `archived`
tombstone `board.json` at its slug ON PURPOSE (hermes #43243 — without it, a
stale dashboard tab or gateway poller that connects after the archive would
resurrect an empty board), so `board_exists()` stays True forever. What a
purge must prove is WAKEABILITY:

    1. the live-boards seam (list_boards(include_archived=False), which
       hscc_daemon.orch_waker.board_enumeration enumerates through) no longer
       reports the slug;
    2. the slug's kanban.db is gone from the slug dir and lives under
       boards/_archived/<slug>-<ts>/;
    3. hermes' dead-board guard (kanban_db_connect._refuse_dead_board_resurrection,
       reached from init_db/connect) REFUSES to re-initialise the retired slug.

Plus three pins: the tombstone reading (board_exists True AND the product's
`_board_state` says "archived") stays true — so a future hermes that drops the
tombstone reddens this instead of silently weakening the suite; a SECOND purge
re-run (the verb is designed to be re-runnable) reports the board step as
`nothing` and produces NO second `_archived/<slug>-*` entry — the product-side
pin for the `_board_state` gate, since a raw second `remove_board` would
succeed and archive the tombstone itself; and the repo + .git survive,
which is by design.

Posture (skill hscc-profile-write-sandbox): scrub every HERMES_*/HSCC_*
worker-context var, then set HOME/HERMES_REAL_HOME/HERMES_HOME to the sandbox
BEFORE any product import; resolver guard AFTER import must pass before any
product command dispatches. A read-only before/after fingerprint of the real
home's boards/profiles/registry/venv proves the operator's tree never moved.

Usage:  python3 scripts/w2_purge_e2e.py [--rm]
Re-execs itself under the hermes venv interpreter when started anywhere else.
Exit 0 = every check passed; each check prints its measured value.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Captured while HOME is still the operator's real one — never a literal.
REAL_HOME = Path(os.path.expanduser("~")).resolve()
LIVE_VENV_PY = REAL_HOME / ".hermes" / "hermes-agent" / "venv" / "bin" / "python3"
LIVE_AGENT_SRC = REAL_HOME / ".hermes" / "hermes-agent"
TREE = Path(__file__).resolve().parent.parent
NAME = "w2probe"
UNSET_PREFIXES = ("HERMES_", "HSCC_")


def _ensure_venv_python() -> None:
    """The product imports hermes packages; run under their interpreter."""
    try:
        import hermes_constants  # noqa: F401
        return
    except ImportError:
        pass
    if Path(sys.executable).resolve() == LIVE_VENV_PY.resolve():
        raise SystemExit(f"cannot import hermes_constants under {sys.executable}")
    if not LIVE_VENV_PY.exists():
        raise SystemExit(f"hermes venv interpreter not found: {LIVE_VENV_PY}")
    os.execv(str(LIVE_VENV_PY), [str(LIVE_VENV_PY), str(Path(__file__).resolve()),
                                 *sys.argv[1:]])


def _live_fingerprint() -> dict:
    """Read-only snapshot of the operator's tree — must be identical after."""
    boards = REAL_HOME / ".hermes" / "kanban" / "boards"
    profiles = REAL_HOME / ".hermes" / "profiles"
    reg = REAL_HOME / ".flightdeck" / "registry.yaml"
    st = reg.stat() if reg.is_file() else None
    return {
        "boards": sorted(p.name for p in boards.iterdir()) if boards.is_dir() else None,
        "profiles": sorted(p.name for p in profiles.iterdir()) if profiles.is_dir() else None,
        "registry": [st.st_mtime_ns, st.st_size] if st else None,
        "venv_python_mtime_ns": LIVE_VENV_PY.stat().st_mtime_ns if LIVE_VENV_PY.exists() else None,
    }


class Report:
    """check(label, cond, measured) — never fail-fast; the measured value is
    the deliverable, so every row prints with its evidence."""

    def __init__(self) -> None:
        self.rows = []

    def check(self, label: str, ok: bool, measured) -> None:
        self.rows.append({"check": label, "ok": bool(ok), "measured": measured})
        print(f"[{'ok' if ok else 'FAIL'}] {label} — measured: {measured}")

    @property
    def failed(self):
        return [r["check"] for r in self.rows if not r["ok"]]


def main() -> int:
    remove_home = "--rm" in sys.argv[1:]
    _ensure_venv_python()
    rep = Report()
    if shutil.which("hermes") is None:
        print("FATAL: no `hermes` CLI on PATH — the purge's profile step needs it")
        return 2
    before = _live_fingerprint()

    # ---- sandbox: scrub, then relocate, BEFORE any product import ----------
    # The throwaway home must sit OUTSIDE the operator's home, whatever TMPDIR
    # says (a worker session may point TMPDIR inside ~/.hermes).
    tmp_root = Path(tempfile.gettempdir())
    if str(tmp_root).startswith(str(REAL_HOME)):
        tmp_root = Path("/tmp")
    home = Path(tempfile.mkdtemp(prefix="w2e2e-", dir=tmp_root)).resolve()
    assert not str(home).startswith(str(REAL_HOME)), home
    (home / ".hermes").mkdir()
    iso = home / "iso"
    (iso / "logs").mkdir(parents=True)
    repo = iso / "dev" / NAME
    for k in list(os.environ):
        if k.startswith(UNSET_PREFIXES):
            os.environ.pop(k, None)
    os.environ.update({
        "HOME": str(home),
        "HERMES_REAL_HOME": str(home),
        "HERMES_HOME": str(home / ".hermes"),
        # The #998 run-level door: no orchpad pip install outside this home.
        "HSCC_ORCHPAD_NO_PACKAGE": "1",
        "HSCC_HERMES_PYTHON": str(LIVE_VENV_PY),
        # The agent SOURCE tree for the kanban lib (read-only import).
        "HERMES_AGENT_PATH": str(LIVE_AGENT_SRC),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    })
    gc_src = REAL_HOME / ".gitconfig"
    if gc_src.is_file():
        shutil.copyfile(gc_src, home / ".gitconfig")

    sys.path.insert(0, str(TREE / "hscc-project"))
    sys.path.insert(0, str(TREE))

    # ---- guard: resolvers must point into the sandbox BEFORE dispatch ------
    from hermes_constants import get_hermes_home
    import hermes_cli.profiles as hp
    import flightdeck
    import hscc_daemon
    import hscc_daemon.hscc as H
    bad = []
    if os.path.expanduser("~") != str(home):
        bad.append(f"expanduser('~')={os.path.expanduser('~')}")
    if not str(get_hermes_home()).startswith(str(home)):
        bad.append(f"get_hermes_home={get_hermes_home()}")
    if not str(hp.get_profile_dir(f"{NAME}-orch")).startswith(str(home)):
        bad.append(f"get_profile_dir={hp.get_profile_dir(NAME + '-orch')}")
    for mod in (flightdeck, hscc_daemon, H):
        if not mod.__file__.startswith(str(TREE)):
            bad.append(f"{mod.__name__} provenance={mod.__file__}")
    if bad:
        print("GUARD-FAIL (sandbox not sealed, nothing dispatched):", file=sys.stderr)
        for b in bad:
            print("  " + b, file=sys.stderr)
        return 2
    print(f"GUARD-OK sandbox={home}")

    from hermes_cli import kanban_db as kb
    from flightdeck.core import project_lifecycle as pl
    from flightdeck.core import registry
    from hscc_daemon import orch_waker as ow

    def live_slugs():
        return sorted(b["slug"] for b in kb.list_boards(include_archived=False))

    def enum_slugs():
        return sorted(ow.board_enumeration().get("boards", {}))

    def dispatch(args):
        sys.argv = ["hscc", "project", *args]
        print(f"# dispatching: {' '.join(sys.argv)}")
        # H.main() ends its command with a SystemExit(rc) — the per-verb
        # harnesses each died with it; one process running several verbs must
        # harvest that code instead.
        try:
            return int(H.main() or 0)
        except SystemExit as e:
            code = e.code
            return int(code) if isinstance(code, (int, type(None))) else 2
        except Exception as exc:  # noqa: BLE001 — reported, never a traceback out
            print(f"dispatch raised {type(exc).__name__}: {exc}")
            return 3

    # ---- create ------------------------------------------------------------
    rc_new = dispatch(["new", NAME, "--repo", str(repo), "--apply"])
    rep.check("project new --apply -> rc 0", rc_new == 0, rc_new)

    db = home / ".hermes" / "kanban" / "boards" / NAME / "kanban.db"
    pre = (NAME in live_slugs(), NAME in enum_slugs(), db.is_file())
    rep.check("pre-purge: the slug is wakeable (both seams) and has a kanban.db",
              all(pre), {"list_boards": pre[0], "board_enumeration": pre[1],
                         "kanban_db": pre[2]})

    # A freshly-created project's repo has ROADMAP.md uncommitted (measured,
    # run4), and the purge repo-guard refuses any dirty repo BEFORE touching
    # anything — by design. An operator retiring a weeks-old project commits
    # their work first; do the same here so the guard is not the only thing
    # the e2e measures. (Gap card material: a brand-new project is
    # un-purgeable until someone commits that ROADMAP.)
    def git(*a):
        return subprocess.run(["git", "-C", str(repo), *a], env=dict(os.environ),
                              capture_output=True, text=True, timeout=120)

    git("add", "-A")
    committed = git("commit", "-m", "w2probe: operator commit before retirement")
    rep.check("sandbox repo committed (purge repo-guard needs a clean tree)",
              committed.returncode == 0,
              {"git_commit_rc": committed.returncode,
               "stderr": (committed.stderr or "")[-120:] or None})

    # ---- retire ------------------------------------------------------------
    rc_rm = dispatch(["remove", NAME, "--purge", "--apply"])
    rep.check("project remove --purge --apply -> rc 0", rc_rm == 0, rc_rm)

    # ---- teardown battery ---------------------------------------------------
    ls, es = live_slugs(), enum_slugs()
    rep.check("1. the live-boards seam no longer reports the slug (NOT wakeable)",
              NAME not in ls and NAME not in es,
              {"list_boards": ls, "board_enumeration": es,
               "include_archived": sorted(b["slug"] for b in
                                          kb.list_boards(include_archived=True))})

    archived_root = home / ".hermes" / "kanban" / "boards" / "_archived"
    dirs = sorted(p for p in archived_root.glob(f"{NAME}-*")) if archived_root.is_dir() else []
    relocated = db.parent.is_dir() and not db.exists() and len(dirs) == 1 \
        and (dirs[0] / "kanban.db").is_file()
    rep.check("2. kanban.db gone from the slug dir, present under exactly one "
              "_archived/<slug>-<ts>/", relocated,
              {"slug_dir": sorted(p.name for p in db.parent.iterdir())
               if db.parent.is_dir() else None,
               "archived_dirs": [d.name for d in dirs]})

    refused = subprocess.run(
        [str(LIVE_VENV_PY), "-c",
         f"from hermes_cli import kanban_db_connect as kbc; kbc.init_db(board={NAME!r})"],
        env=dict(os.environ), cwd=str(home), capture_output=True, text=True, timeout=120)
    err_tail = (refused.stderr or "").strip().splitlines()
    refused_ok = refused.returncode != 0 and "archived" in (refused.stderr or "") \
        and "RESURRECTED" not in (refused.stdout or "")
    rep.check("3. hermes' dead-board guard REFUSES to re-init the retired slug",
              refused_ok,
              {"rc": refused.returncode,
               "stderr_last": err_tail[-1][:160] if err_tail else None})

    exists = pl._remote_runtime_op("board_exists", {"slug": NAME})
    state = pl._board_state(NAME, None)
    rep.check("pin: tombstone reading — board_exists True AND product _board_state "
              "'archived' (a hermes that drops the tombstone must redden THIS)",
              exists is True and state == "archived",
              {"board_exists": exists, "board_state": state})

    # Second purge = the re-run this verb is designed for (crash between board
    # and registry, operator re-runs). Called at the product function, not the
    # CLI: the registry entry is already gone, so the CLI lookup would refuse
    # before the gate under test is reached. A raw remove_board on an archived
    # slug SUCCEEDS and archives the tombstone — this must not.
    # Re-purge = the re-run this verb is designed for, AFTER the CLI purge
    # completed. Ordering matters (run5 lesson): an in-process re-run BEFORE
    # the CLI rc check completes the SAME deletion and hides a first-pass
    # profile-step failure behind a green re-purge. `nothing` + exactly ONE
    # _archived entry is the gate pin — a raw remove_board on an archived
    # slug SUCCEEDS and archives the tombstone, producing a second entry.
    # Status-tolerant reg2: a re-purge of a fully-purged project reports
    # 'gone'; of one whose first pass bailed early, 'removed' — both correct.
    steps2 = pl.purge_project(NAME, dry_run=False)
    board2 = next(s for s in steps2 if s["step"] == "board")
    reg2 = next(s for s in steps2 if s["step"] == "registry entry")
    dirs2 = (sorted(p.name for p in archived_root.glob(f"{NAME}-*"))
             if archived_root.is_dir() else [])
    rep.check("5. re-purge: board step reports `nothing` (gate holds), registry "
              "converges ('gone'/'removed'), still exactly ONE _archived entry",
              board2["status"] == "nothing" and reg2["status"] in ("gone", "removed")
              and len(dirs2) == 1,
              {"board_step": board2, "registry_step": reg2["status"],
               "archived_dirs": dirs2})

    rep.check("6. repo survives by design", (repo / ".git").is_dir(),
              str(repo.relative_to(home)))

    try:
        registry.get_project(NAME)
        still = True
    except registry.ProjectNotFoundError:
        still = False
    rep.check("7. registry entry gone", not still, {"still_registered": still})

    after = _live_fingerprint()
    rep.check("live tree fingerprint: operator's boards/profiles/registry/venv "
              "identical before/after", after == before,
              "identical" if after == before else {"before": before, "after": after})

    print(json.dumps({"sandbox": str(home), "checks": len(rep.rows),
                      "failed": rep.failed}, indent=1))
    if not remove_home:
        print(f"sandbox kept at {home} (drop with --rm)")
    else:
        shutil.rmtree(home, ignore_errors=True)
    if rep.failed:
        print("W2 PURGE E2E: FAIL — " + "; ".join(rep.failed))
        return 1
    print(f"W2 PURGE E2E: PASS ({len(rep.rows)} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
