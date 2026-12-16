#!/usr/bin/env python3
"""Residue probe: test litter that escaped the suite's fences (t_2dd37b18).

Read-only. Two classes, both found live on 2026-12-15, months after the runs
that left them:

1. UNREGISTERED BOARDS — a board dir under ``<kanban-home>/kanban/boards/``
   that no hscc registry entry binds. This is how a 2.20.0-era ``project
   new`` smoke wrote ``myproj`` (0 tasks) into the live home: the board root
   is ``HERMES_KANBAN_HOME`` else the NATIVE hermes home — a profile
   HERMES_HOME sandbox does NOT fence it (hermes_cli.kanban_db.kanban_home).
   A stray board is not harmless: orch-waker/dispatcher enumerate every board
   on the host, so it costs a real wake-target lookup per cycle, forever.
2. STALE ``hscc-test-*`` TMUX SOCKETS — /tmp/tmux-<uid>/hscc-test-* from the
   real-server tests (their own teardown reclaims their names; SIGKILLed legs
   can't be trapped — see skill shell-cleanup-signal-matrix — so this probe
   is the reclaim path for the class).

Deliberately NOT a verify check or a CI leg (both judged overkill on the
card): run it by hand, or point a cron at it. Exit 0 = clean, 1 = findings,
2 = probe itself failed. Never deletes anything — live residue removal is a
human call (the myproj lesson: enumerate first, months of waker wake-ups are
already spent by the time anyone looks).

Board truth is read DIRECTLY here (board.json + sqlite mode=ro), NOT via the
``hermes`` CLI: in a dispatched worker shell the CLI's board reads are
pin-resolved and lie (``--board X`` ignored, see the C5 report).

Usage: probe_test_residue.py [--registry PATH]
Registry defaults to $HSCC_REGISTRY else ~/.flightdeck/registry.yaml.
"""

import glob
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path


def _kanban_boards_root() -> Path:
    """Mirror hermes' own resolution (kanban_db.kanban_home): the
    HERMES_KANBAN_HOME override wins; else the native account home. The
    PROFILE-mode HERMES_HOME env a worker shell carries must NOT be honoured
    here — it resolves back to the native home, which is the point."""
    override = os.environ.get("HERMES_KANBAN_HOME", "").strip()
    root = Path(override).expanduser() if override else Path.home() / ".hermes"
    return root / "kanban" / "boards"


def _registry_board_slugs(registry_path: Path) -> set:
    """Board slugs bound by the registry, WITHOUT importing PyYAML-dependent
    flightdeck code (the probe must run under any interpreter): match
    `board: <slug>` lines under the projects list."""
    slugs = set()
    try:
        for line in registry_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("board:"):
                val = stripped.split(":", 1)[1].strip().strip("'\"")
                if val:
                    slugs.add(val)
    except FileNotFoundError:
        pass
    return slugs


def _task_count(board_dir: Path):
    """Non-archived card count on a board, read-only sqlite; None if unreadable."""
    db = board_dir / "kanban.db"
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT count(*) FROM tasks WHERE status != 'archived'"
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def find_unregistered_boards(registry_path: Path):
    """(slug, task_count) for each board dir the registry does not bind.
    `default` is excluded by design — hermes keeps it outside the library."""
    root = _kanban_boards_root()
    if not root.is_dir():
        return []
    bound = _registry_board_slugs(registry_path)
    found = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name == "default":
            continue
        if not (entry / "board.json").is_file():
            continue  # not a board dir (tombstones/scratch stay quiet)
        if entry.name in bound:
            continue
        found.append((entry.name, _task_count(entry)))
    return found


def _socket_serving(path: str) -> bool:
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(1.0)
        s.connect(path)
    except OSError:
        return False
    finally:
        s.close()
    return True


def find_stale_test_sockets(max_age_s: int = 3600):
    """hscc-test-* sockets older than max_age_s. A run still in flight is
    younger than the floor (the longest single test here is a kill + 5s wait);
    1h is a 700x margin, so no live socket is reported."""
    stale = []
    pattern = f"/tmp/tmux-{os.getuid()}/hscc-test-*"
    for path in sorted(glob.glob(pattern)):
        # world-writable-dir guard: skip anything that is not OUR plain socket
        # (lstat — never follow a planted symlink out of /tmp).
        try:
            st = os.lstat(path)
        except OSError:
            continue
        import stat as _stat
        if not _stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            continue
        age = time.time() - st.st_mtime
        if age >= max_age_s:
            stale.append((path, int(age), _socket_serving(path)))
    return stale


def main(argv):
    registry = Path(
        argv[1] if len(argv) > 1 else
        os.environ.get("HSCC_REGISTRY", "~/.flightdeck/registry.yaml")
    ).expanduser()

    findings = 0
    print(f"registry: {registry}")
    for slug, count in find_unregistered_boards(registry):
        findings += 1
        cards = "?" if count is None else str(count)
        print(f"FINDING board-unregistered: {slug} (cards: {cards})")
    for path, age, serving in find_stale_test_sockets():
        findings += 1
        state = "SERVING-live-stray-server" if serving else "dead-socket"
        print(f"FINDING tmux-socket-stale: {path} age={age}s {state}")
    if not findings:
        print("CLEAN — no unregistered boards, no stale hscc-test-* sockets")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
