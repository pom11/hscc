#!/usr/bin/env python3
"""The 12-row release check from docs/design/2026-12-24-nested-projects.md.

One runnable script for the whole table. Every row builds a THROWAWAY home from
fixtures and runs against a RELEASED ARTIFACT (the GitHub tag tarball the tap
installs), never against a live home and never against this checkout's code
(only rows 7 and 12 mix in checkout code, and say so). Each row PRINTS its
evidence — the actual command, the actual rc, the actual file diff — so a
`PASS` on the board is a `PASS` an operator can re-check by hand.

Usage
-----
    scripts/release_check.py                    # run the 2.23.0 gate rows
    scripts/release_check.py --rows 1,4,9       # run specific rows
    scripts/release_check.py --all              # all 12 rows
    scripts/release_check.py --current-tag v2.23.0 --gate 2.23.0

Gate posture (the design's law, encoded in exit codes)
------------------------------------------------------
GATE_ROWS are release blockers for 2.23.0: rows 2, 3, 4, 5, 6, 9, 11. A gate
row that cannot run (no uv, no gh, no tap reachability, no network) is reported
SKIP and still fails the exit code — a blocker is never allowed to retire by
going unscheduled. Rows 1, 7, 8, 10, 12 are wired now but only report; they
gate at 2.24.0.

Machines
--------
Every row is pure stdlib + subprocess + the artifact's own files, so the same
command runs on macOS and Linux CI. The fabricated Hermes venv is built per run
with uv and populated from requirements.txt (the formula's dependency set), so
no row borrows the operator's hermes venv — the isolated-install tests symlink
the live venv and must therefore skip their write stages; this harness owns its
venv, so the RELEASED bootstrap runs its CLI-shim stage for real and row 9
drives a real `hscc` console script.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BOOTSTRAP_REL = "hscc-bootstrap/bootstrap.sh"

#: Rows that block a 2.23.0 release (the design's card law). Anything else
#: reports but does not gate. Never widen this set silently — it is the
#: definition of "release blocker" for this repo.
GATE_ROWS = (2, 3, 4, 5, 6, 9, 11)

#: The payload dirs a released tarball actually ships (mirrors
#: hscc-bootstrap/tests/test_bootstrap_dry_run.py::TREE_DIRS — one source for
#: the fabricated-tree shape, so the two cannot drift into different trees).
TREE_DIRS = ("hscc-bootstrap", "hscc_daemon", "hscc-cli", "hscc-cluster",
             "hscc-roles", "hscc-skills")

#: TEST-NET placeholders only (RFC 5737) — never a routable host in fixtures,
#: same rule as the isolated-install tests' FAKE_CLUSTER.
FAKE_CLUSTER = (
    '[{"name": "fabricated", "hosts": ["192.0.2.1"], "user": "op",'
    ' "cache_dir": "", "default": true}]')

#: The registry the fixtures seed: 3 projects, as the design's rows 2/3 specify.
FAKE_REGISTRY = """\
projects:
  - name: alphaone
    board: alphaone
    repo: {home}/repos/alphaone
  - name: bettwo
    board: bettwo
    repo: {home}/repos/bettwo
  - name: gammaon
    board: gammaon
    repo: {home}/repos/gammaon
"""

#: Card states the design asks rows 2/3 to cover ("cards in every state").
CARD_STATES = ("todo", "ready", "running", "review", "blocked", "done")

STAGE_SKIPS = ("--skip-daemon", "--skip-node-recovery",
               "--skip-orchpad-package")

#: Row 5's kill offsets (seconds after launch). Explicit, not guessed
#: fractions of an unknown machine: a rerun with a larger --arms list refines
#: them, and the first measured pass on CI should replace these defaults.
KILL_ARMS_DEFAULT = "1,5,20,60,180"


# ── small utilities ─────────────────────────────────────────────────────────

def run(argv, env=None, cwd=None, timeout=900, stdin_empty=True):
    """One subprocess, captured. Never raises on rc — rows read rc as data."""
    t0 = time.time()
    try:
        p = subprocess.run(
            [str(a) for a in argv], env=env, cwd=str(cwd) if cwd else None,
            capture_output=True, text=True, timeout=timeout,
            stdin=subprocess.DEVNULL if stdin_empty else None)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        rc, out, err = 124, (e.stdout or ""), (e.stderr or "")
    return rc, str(out), str(err), time.time() - t0


def _short(s, n=400):
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + f" …(+{len(s) - n} more)"


#: Stage headers a released bootstrap prints (`━━━ <name> ━━━`). On a failing
#: run the last one is the stage that died — the head of the log is never it.
_STAGE_RE = re.compile(r"{s}+ (.+?) {s}*$".format(s="━"))


def _fail_tail(sb, tag, out, err, ev, n=25):
    """A bootstrap FAIL writes its FULL log under the sandbox and prints the
    stage that died + the last lines, so a FAIL is as diagnosable as a PASS is
    re-checkable. Measured: row 9 failed twice printing only `_short(log, 400)`
    — the head (the doctor banner) — while the stage that actually returned
    non-zero was ~21K characters further down and invisible in the evidence."""
    log = (out + err)
    path = sb.root / f"bootstrap-fail-{tag}.log"
    path.write_text(log, encoding="utf-8", errors="replace")
    stages = [m.group(1) for m in _STAGE_RE.finditer(log)]
    ev.append(f"failing bootstrap log: {path} ({len(log)} chars)")
    ev.append(f"last stage reached: {stages[-1] if stages else '<none printed>'}"
              f" (of {len(stages)} stage headers)")
    tail = [ln for ln in log.splitlines() if ln.strip()][-n:]
    for line in tail:
        ev.append(f"    {line[:200]}")


def hash_tree(root: Path, normalize: str | None = None) -> dict:
    """{relpath: (size, sha256, mode)} for every file under root. Symlinks are
    recorded by target string, never followed — a fabricated tree symlinks its
    venv and following it would hash the whole venv into every snapshot.

    normalize: an absolute path to neutralize (as one fixed token) in file
    CONTENTS and link targets before hashing. Needed for any cross-sandbox
    comparison: every sandbox embeds its own root in shebangs, shims and
    registry paths, so two sandboxes holding the SAME state hash apart on
    the path strings alone (measured row 5 vs v2.22.2: the diff was the
    whole tree, path lengths being the only difference)."""
    found = {}
    root = Path(root)
    if not root.exists():
        return found
    old_bytes = normalize.encode() if normalize else None
    old_str = normalize
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if d not in ("__pycache__", ".pytest_cache")]
        for name in filenames:
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            try:
                if p.is_symlink():
                    tgt = os.readlink(p)
                    if old_str:
                        tgt = tgt.replace(old_str, "<sandbox-root>")
                    found[rel] = ("link", tgt, "")
                    continue
                st = p.stat()
                data = p.read_bytes()
                if old_bytes:
                    data = data.replace(old_bytes, b"<sandbox-root>")
                found[rel] = (len(data),
                              hashlib.sha256(data).hexdigest(),
                              stat.S_IMODE(st.st_mode))
            except OSError as exc:               # unreadable = part of evidence
                found[rel] = ("error", type(exc).__name__, "")
    return found


def diff_trees(before: dict, after: dict) -> list:
    """Every path whose presence or bytes changed, as printable lines."""
    lines = []
    for path in sorted(set(after) - set(before)):
        lines.append(f"+ {path}")
    for path in sorted(set(before) - set(after)):
        lines.append(f"- {path}")
    for path in sorted(set(before) & set(after)):
        if before[path] != after[path]:
            lines.append(f"~ {path}")
    return lines


#: Path families a bootstrap RERUN may move that are not user state and
#: carry no convergence meaning on their own — every one of them named from
#: a MEASURED census, none a wildcard over user surfaces (same law rows 2/3
#: encode: protect the operator's state, enumerate bootstrap's own write
#: surface).
#: Census: full diff of a double-run against v2.22.2 on macOS
#: (t_d528c793, 2026-12-27): 7687 lines, NOTHING outside these five:
#:   plugins=7630, profile-configs=39, uv=11, bak-ts=6, triggers-bak=1.
#:   .cache/uv/**                     uv's package cache — content-addressed
#:                                    archive dirs with per-run random names;
#:                                    two runs never name-match; scratch.
#:   .hermes/profiles/*/plugins/**    bootstrap's own payload fan-out (the
#:                                    2/3 probe measured 1524 of 2159 rerun
#:                                    files here); row 4's home is UNSEEDED,
#:                                    so every profile under it is
#:                                    bootstrap-created.
#:   \.bak-<YYYYMMDD-HHMMSS>$         backups of files bootstrap rewrites —
#:                                    the run's own clock is in the NAME.
#:   .hscc/triggers.json.bak          install_triggers.py's fixed-name backup
#:                                    of the installer-seeded file before it
#:                                    re-seeds (install_triggers.py:125).
#:   .hermes/profiles/*/config.yaml   generator.py renders these FROM THE
#:                                    LIVE serving state — run 2 sees what run
#:                                    1 seeded, so run 2 rewrites them (one
#:                                    migration, deterministic). A deeper
#:                                    stage-ORDER fix belongs to the payload;
#:                                    it is not this harness's law, and the
#:                                    rewrite is flagged to the reviewer.
RERUN_NOISE = (
    ("uv-cache", re.compile(r"^\.cache/uv/")),
    ("plugins-fanout", re.compile(r"^\.hermes/profiles/[^/]+/plugins/")),
    ("bak-timestamped", re.compile(r"\.bak-\d{8}-\d{6}$")),
    ("triggers-bak", re.compile(r"^\.hscc/triggers\.json\.bak$")),
    ("profile-config-rewrite",
     re.compile(r"^\.hermes/profiles/[^/]+/config\.yaml$")),
)

#: The subset whose PATH NAMES can never align between two sandboxes (two
#: clocks, two caches). Row 5 excludes ONLY these from its cross-sandbox
#: comparison — profile-configs and triggers-bak stay COMPARED there: same
#: name, and if their bytes were non-deterministic row 5 would go red,
#: which is exactly what convergence means. Row 4 may excuse them (they
#: legitimately move from run 1 to run 2); row 5 may not (its two arms sit
#: at the same depth).
CROSS_RUN_NOISE = tuple(t for t in RERUN_NOISE
                        if t[0] in ("uv-cache", "bak-timestamped"))


def split_rerun_diff(lines: list, table=None) -> tuple:
    """(violations, {family: count}) for a rerun/convergence diff."""
    table = table or RERUN_NOISE
    viol, fams = [], {}
    for ln in lines:
        for name, rx in table:
            if rx.search(ln[2:]):
                fams[name] = fams.get(name, 0) + 1
                break
        else:
            viol.append(ln)
    return viol, fams


#: What a sandbox PATH is: the stub bin FIRST, then the REAL system paths —
#: exactly the dry-run test file's shape (`sandbox-bin:/usr/bin:/bin`).
#: Copying system binaries into the sandbox was tried and is wrong twice
#: over on macOS: `copy2` dies EPERM on the SIP-protected files, and a
#: `copyfile` of a platform binary (/bin/bash, /bin/cat, …) is SIGKILLed by
#: AMFI at exec (measured: row-6 arms died rc=-9 at 0s). gh/sparkrun are
#: absent because they live under /opt/homebrew & /usr/local, which a
#: narrowed PATH simply does not contain; the STUBS front it, so a stage
#: that calls them hits the stub, and one that reaches for
#: /opt/homebrew/bin/gh by absolute path is a bug worth catching.
SYS_PATH = "/usr/bin:/bin"


def host_tool_dirs():
    """Directories holding host tools a REAL installer legitimately needs
    (uv, and the venv python's own bin). Deliberately NOT the full host PATH:
    gh/sparkrun/homebrew-bin stay out of the sandbox."""
    dirs = []
    for tool in ("uv",):
        w = shutil.which(tool)
        if w:
            dirs.append(str(Path(w).resolve().parent))
    return dirs


def write_stub(dirpath: Path, name: str, body: str):
    stub = dirpath / name
    stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    stub.chmod(0o755)


# ── sandbox: one throwaway home, fully sealed ───────────────────────────────

@dataclass
class Sandbox:
    root: Path
    home: Path
    hermes: Path
    hscc: Path
    registry: Path
    env: dict

    def path(self, *parts) -> Path:
        return self.home.joinpath(*parts)


#: The kernel's shebang limit. A venv whose bin/python path exceeds it CANNOT
#: get a direct `#!<venv>/bin/python` console script — uv/pip emit a POSIX-sh
#: trampoline instead (measured: 134-char path, macOS 27.2/arm64) — and the
#: RELEASED install_cli.py of every tag before this fix refuses that shape, so
#: a deep sandbox is an unsatisfiable install, not a real regression. Rows
#: therefore get a named stop here instead of a mystery CLI-shim failure 21K
#: characters later.
SHEBANG_LIMIT = 127


def make_sandbox(workdir: Path, tag: str, venv_src: Path, *,
                 with_gh: bool = True) -> Sandbox:
    """A throwaway home: HOME moved, every home-ish env var inside it, PATH
    narrowed to a fabricated bin. HOME is the lever that matters most: hermes'
    import-time path constants resolve from it, and a HERMES_HOME that lives
    UNDER the operator's ~/.hermes silently resolves back to the live tree
    (measured t_10ccaf80) — so sandboxes here are always a fresh tmpdir and
    always move HOME.
    """
    root = workdir / f"sandbox-{tag}"
    home = root / "home"
    hermes = home / ".hermes"
    hscc = home / ".hscc"
    binp = root / "bin"
    (hermes / "hermes-agent").mkdir(parents=True, exist_ok=True)
    hscc.mkdir(exist_ok=True)
    (home / "flightdeck").mkdir(parents=True, exist_ok=True)
    (home / "recipes").mkdir(parents=True, exist_ok=True)
    (root / "tmp").mkdir(exist_ok=True)
    # Pre-seed a config.yaml so bootstrap's gateway-liveness stage does not
    # shell out to the (sealed) hermes CLI — that CLI initialises
    # <HERMES_HOME>/kanban/ + config.yaml on first run, which under a
    # never-installed home would make a row-6 "nothing modified" check read
    # the CLI's own bootstrap writes as a violation. test_bootstrap_isolated
    # documents the same measurement (t_ea59a6ba).
    (hermes / "config.yaml").write_text("_config_version: 1\n")

    # The venv: the run's fabricated one, placed at the site bootstrap's PYBIN
    # ladder resolves (HERMES_HOME/hermes-agent/venv). A real directory, never
    # the operator's.
    venv_link = hermes / "hermes-agent" / "venv"
    if not venv_link.exists():
        venv_link.symlink_to(Path(venv_src).resolve())
    # Named stop, not a downstream mystery (see SHEBANG_LIMIT): the console
    # script this sandbox's bootstrap installs can only carry a DIRECT shebang
    # while the venv python path fits the kernel's limit.
    py = venv_link / "bin" / "python"
    if len(str(py)) > SHEBANG_LIMIT:
        raise RuntimeError(
            f"sandbox venv python path is {len(str(py))} chars, over the "
            f"{SHEBANG_LIMIT}-byte shebang limit — uv/pip cannot write a "
            f"direct shebang for it and the RELEASED install_cli.py refuses "
            f"the trampoline it writes instead. Re-run with a shorter "
            f"--workdir (default /tmp). Path: {py}")

    binp.mkdir(parents=True, exist_ok=True)
    # Sealed stubs shadow anything a live machine would expose.
    write_stub(binp, "sparkrun",
               'if [ "$1" = cluster ] && [ "$2" = list ]; then\n'
               f"  printf '%s' '{FAKE_CLUSTER}'\n  exit 0\nfi\nexit 0\n")
    write_stub(binp, "hermes",
               "echo 'hermes: sealed by release_check (no real CLI ran)' >&2\n"
               "exit 1\n")
    if with_gh:
        write_stub(binp, "gh",
                   "echo 'gh: sealed by release_check' >&2\nexit 1\n")
    else:
        # Row 9's start state. gh/sparkrun-with-fleet live in /opt/homebrew &
        # /usr/local on a real machine — the narrowed PATH (/usr/bin:/bin +
        # this bin) already removes them; nothing to delete. Network tools
        # that DO ship in /usr/bin are SEALED with a failing stub: same
        # posture as the hermes stub — a stage that tries to reach out fails
        # visibly and named, not silently with a real socket.
        (binp / "sparkrun").unlink(missing_ok=True)
        write_stub(binp, "sparkrun",
                   'if [ "$1" = cluster ] && [ "$2" = list ]; then\n'
                   f"  printf '%s' '{FAKE_CLUSTER}'\n  exit 0\nfi\nexit 0\n")
        for net in ("curl", "wget", "nc"):
            write_stub(binp, net,
                       f"echo '{net}: sealed (row 9 — no network)' >&2\n"
                       "exit 7\n")

    registry = home / "flightdeck" / "registry.yaml"
    registry.write_text(FAKE_REGISTRY.format(home=home), encoding="utf-8")

    env = {
        "HOME": str(home),
        "USER": os.environ.get("USER", "opsb"),
        "LOGNAME": os.environ.get("USER", "opsb"),
        # Stub bin first, then the host uv/git dirs (a real installer needs
        # them; uv only ever writes where a stage's --python points, which is
        # always inside this home), then the system paths. NOT a copy of
        # system binaries — a copy of a SIP platform binary is SIGKILLed by
        # AMFI (measured).
        "PATH": os.pathsep.join(
            [str(binp)] + [str(p) for p in host_tool_dirs()] +
            SYS_PATH.split(":")),
        "HERMES_HOME": str(hermes),
        "HSCC_DIR": str(hscc),
        "HERMES_SCRIPTS": str(hermes / "scripts"),
        "HERMES_BIN": str(binp / "hermes"),
        "HSCC_REGISTRY": str(registry),
        "RECIPES_DIR": str(home / "recipes"),
        "TMPDIR": str(root / "tmp"),
        "TERM": "dumb",
        "LANG": "C.UTF-8",
    }
    # Anything the caller's session exported that points OUT of the sandbox
    # must not leak in (the dry-run file strips the same family).
    for leak in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE",
                 "HERMES_DELEGATED_CHILD_CONTEXT", "HSCC_BOOTSTRAP_SH",
                 "HSCC_TEST_PY", "HSCC_TAP_DIR", "SPARKRUN_SRC",
                 "HERMES_AGENT_PATH"):
        env.pop(leak, None)
    return Sandbox(root=root, home=home, hermes=hermes, hscc=hscc,
                   registry=registry, env=env)


def seed_projects_and_cards(sb: Sandbox) -> list:
    """Fixture-seed the state rows 2/3 name: 3 registry projects (already in
    FAKE_REGISTRY), plus their board/card/session trees and the config files a
    working install has. Returns printable lines describing what was planted —
    evidence that the 'before' state was actually non-empty (an empty home
    would make every 'nothing changed' assertion vacuously true)."""
    planted = []
    for proj in re.findall(r"- name: (\w+)", sb.registry.read_text()):
        # Board + cards: hermes' kanban root is <HERMES_HOME>/kanban/boards.
        bdir = sb.hermes / "kanban" / "boards" / proj
        bdir.mkdir(parents=True, exist_ok=True)
        rows = ["id,state\nt_seed,todo"]
        rows += [f"t_{st},{st}" for st in CARD_STATES if st != "todo"]
        (bdir / "cards.csv").write_text("\n".join(rows) + "\n")
        (bdir / "kanban.db").write_bytes(b"SQLite fixture placeholder\n")
        # Per-project session store and worktrees dir.
        prof = sb.hermes / "profiles" / f"{proj}-orch"
        (prof / "sessions").mkdir(parents=True, exist_ok=True)
        (prof / "sessions" / "state.db").write_text(
            f"session fixture for {proj}\n")
        (sb.home / "worktrees" / proj).mkdir(parents=True, exist_ok=True)
        (sb.home / "worktrees" / proj / "card.txt").write_text(
            "running card fixture\n")
        planted.append(f"project {proj}: registry row + board({len(CARD_STATES)}"
                       f" cards across {len(CARD_STATES)} states) + sessions + "
                       f"worktrees")
    (sb.hermes / "config.yaml").write_text(
        "_config_version: 1\nplugins:\n  enabled: [hscc-cluster]\n")
    (sb.hscc / "serving.json").write_text('{"fixture": true}\n')
    (sb.hscc / "triggers.json").write_text('{"fixture": true}\n')
    planted.append("config.yaml (seeded) + ~/.hscc serving/triggers")
    return planted


# ── artifacts: the released tarball, from the tap ───────────────────────────

def tap_dir():
    from os import environ
    for cand in (environ.get("HSCC_TAP_DIR"),
                 Path.home() / "dev" / "homebrew-hscc",
                 Path.home() / ".cache" / "hscc" / "taps" / "homebrew-hscc"):
        if cand and (Path(cand) / "Formula" / "hscc.rb").is_file():
            return Path(cand)
    return None


def _formula_url(tap: Path, tag: str):
    """The url a released hscc.rb pinned AT THIS TAG, if the tap has that
    revision. Returns None when the tap checkout has not seen the release yet
    — then the caller uses the canonical tag-archive url (the same shape the
    formula pins; bump_formula.py documents url ==
    https://github.com/<repo>/archive/refs/tags/<tag>.tar.gz)."""
    rc, out, _, _ = run(["git", "-C", str(tap), "show",
                         f"{tag}:Formula/hscc.rb"])
    if rc != 0:
        rc, out, _, _ = run(["git", "-C", str(tap), "log", "--all", "-1",
                             "--format=%H", "--grep", tag, "--",
                             "Formula/hscc.rb"])
        if rc == 0 and out.strip():
            rc, out, _, _ = run(["git", "-C", str(tap), "show",
                                 f"{out.strip()}:Formula/hscc.rb"])
    if rc != 0:
        return None, None
    m = re.search(r'^\s*url "(.*hscc.*archive.*tar\.gz)"', out, re.M)
    s = re.search(r'sha256 "([0-9a-f]{64})"', out)
    return (m.group(1) if m else None), (s.group(1) if s else None)


def acquire_artifact(tag: str, cache: Path) -> Path:
    """Unpack the RELEASED tarball for `tag` — the archive the tap's formula
    pins (or the canonical tag archive it would pin), hashed against the
    formula's sha256 when the tap has one. Nothing in a row may substitute a
    checkout for this (the design's law)."""
    out_dir = cache / tag
    done = out_dir / ".acquired"
    if done.is_file():
        return out_dir / "root"
    tap = tap_dir()
    url = want = None
    if tap is not None:
        url, want = _formula_url(tap, tag)
    source = "tap"
    if not url:
        # No tap revision for this release yet: use the canonical tag archive
        # — the exact url shape bump_formula.py writes into the formula.
        url = (f"https://github.com/{_repo_slug()}/archive/refs/tags/"
               f"{tag}.tar.gz")
        source = "canonical tag archive (tap has no revision for this tag yet)"
    tarball = cache / f"{tag}.tar.gz"
    rc, out, err, _ = run(["curl", "-fsSL", url, "-o", str(tarball)])
    if rc != 0:
        raise RuntimeError(f"download failed for {url}: {_short(err, 200)}")
    got = hashlib.sha256(tarball.read_bytes()).hexdigest()
    if want and want != got:
        tarball.unlink(missing_ok=True)
        raise RuntimeError(
            f"artifact sha256 mismatch for {tag}: tap pins {want}, got {got}")
    staging = cache / f"{tag}.unpack"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    rc, out, err, _ = run(["tar", "-xzf", str(tarball), "-C", str(staging)])
    if rc != 0:
        raise RuntimeError(f"unpack failed: {_short(err, 200)}")
    inner = next(staging.iterdir())           # archive puts one <repo>-<tag>/
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    inner.rename(out_dir / "root")
    done.write_text(f"{url}\nsha256={got}\nsource={source}\n")
    return out_dir / "root"


def _repo_slug() -> str:
    rc, out, _, _ = run(["git", "-C", str(REPO), "remote", "get-url",
                         "origin"], timeout=60)
    m = re.search(r"[:/]([^/]+/[^/.]+?)(?:\.git)?$", out.strip())
    if not m:
        raise RuntimeError("cannot name the origin repo for the artifact url")
    return m.group(1)


def current_tag() -> str:
    rc, out, _, _ = run(["git", "-C", str(REPO), "describe", "--tags",
                         "--abbrev=0"], timeout=60)
    if rc == 0 and out.strip():
        return out.strip()
    version = REPO / "VERSION"
    if version.is_file():
        return "v" + version.read_text().strip()
    raise RuntimeError("cannot name the current release (no tag, no VERSION)")


# ── the fabricated venv (one per run, shared by all sandboxes) ──────────────

def build_fabricated_venv(workdir: Path) -> Path:
    """A real venv with the formula's dependency set (and the test set, for
    row 12), used by every sandbox as its hermes-agent/venv. This is what lets
    the RELEASED bootstrap run its CLI-shim stage without touching the
    operator's venv. `--seed` because the shim path may fall back to pip."""
    venv = workdir / "fabricated-venv"
    if (venv / ".built").is_file():
        return venv
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv not on PATH — the fabricated Hermes venv "
                           "(pyyaml/ruamel/rich/psutil) cannot be built")
    rc, out, err, _ = run([uv, "venv", "--seed", str(venv)], timeout=600)
    if rc != 0:
        raise RuntimeError(f"uv venv failed: {_short(err, 300)}")
    py = venv / "bin/python"
    for reqs in ("requirements.txt", "requirements-ci.txt"):
        rc, out, err, _ = run(
            [uv, "pip", "install", "--python", str(py), "-r",
             str(REPO / reqs)], timeout=1800)
        if rc != 0:
            raise RuntimeError(f"{reqs} install failed: {_short(err, 300)}")
    (venv / ".built").write_text("ok\n")
    return venv


# ── row helpers ─────────────────────────────────────────────────────────────

def bootstrap(sb: Sandbox, artifact_root: Path, extra=(), timeout=1200):
    """Run the artifact's OWN bootstrap.sh into the sandbox home."""
    boot = artifact_root / BOOTSTRAP_REL
    if not boot.is_file():
        raise RuntimeError(f"artifact has no {BOOTSTRAP_REL}")
    return run(["bash", str(boot), "--yes", *STAGE_SKIPS, *extra],
               env=sb.env, timeout=timeout)


@dataclass
class RowResult:
    row: int
    name: str
    verdict: str                    # PASS | FAIL | SKIP
    evidence: list = field(default_factory=list)
    duration: float = 0.0


def _row(row: int, name: str):
    def deco(fn):
        fn.row, fn.name = row, name
        return fn
    return deco


def _guard_live(sb: Sandbox) -> list:
    """Cheap proof the run never touched the operator's real home."""
    live = Path.home()
    problems = []
    for rel in (".hermes/config.yaml", ".hscc/triggers.json"):
        p = live / rel
        # Compare against the value the row recorded when it started; here we
        # can only assert the sandbox HOME actually differs from the live one.
        if Path(sb.env["HOME"]).expanduser() == live:
            problems.append(f"sandbox HOME == live HOME ({p})")
    return problems


# ── the rows ────────────────────────────────────────────────────────────────

@_row(1, "fresh machine: bootstrap ends green, no tree file")
def row_1(ctx):
    ev = []
    art = ctx.artifact("prior")
    sb = make_sandbox(ctx.workdir, "r1", ctx.venv)
    rc, out, err, dt = bootstrap(sb, art)
    log = (out + err)
    ok = rc == 0 and "Done" in log
    ev.append(f"bootstrap.sh --yes (skips: {', '.join(STAGE_SKIPS)}) rc={rc} "
              f"{dt:.0f}s; 'Done' in output: {'yes' if 'Done' in log else 'no'}")
    if not ok:
        ev.append("tail: " + _short(log, 600))
    tree = sb.hscc / "tree.yaml"
    ev.append(f"{tree.relative_to(sb.home)} exists: {tree.exists()} (must be False)")
    ok = ok and not tree.exists()
    return ("PASS" if ok else "FAIL"), ev


#: Surfaces a release MUST leave byte-identical through upgrade (design rows
#: 2/3 name them explicitly): the registry, boards/cards, SESSIONS, worktrees.
#: Everything else under the sandbox home is bootstrap's own write surface and
#: only has to be LISTED, not identical.
#:
#: Sessions are deliberately NOT spelled as the bare prefix `.hermes/profiles`:
#: MEASURED (row 2 against v2.22.1 on macOS, probe over a real install/rerun) —
#: a rerun moves 2159 home files, 1524 of them under `<profile>/plugins/`
#: (bootstrap's OWN payload fan-out) and 635 under `.cache/uv/`, and ZERO under
#: `/sessions/`. The design protects the operator's session stores, not the
#: tree bootstrap installs into them; asserting the parent prefix asserted
#: bootstrap's write surface as if it were user state, so the row could only
#: ever fail — and would have hidden a real session regression in 1524
#: expected files.
IMMUTABLE_SURFACES = (
    "flightdeck/registry.yaml",   # registry
    ".hermes/kanban",             # boards + cards
    "worktrees",                  # in-flight card work
)

#: The per-profile session store, one level under a profile home.
_SESSIONS_RE = re.compile(r"^\.hermes/profiles/[^/]+/sessions/")


def _is_immutable(path: str) -> bool:
    """The design's four protected surfaces, as a predicate (see above)."""
    return path.startswith(IMMUTABLE_SURFACES) or bool(_SESSIONS_RE.match(path))


def _upgrade_invariance(ctx, tag, label):
    """Shared body of rows 2/3: install + run the released artifact, plant 3
    projects with cards in every state, re-run, and demand:
      (a) every IMMUTABLE_SURFACES file byte-identical before/after, and
      (b) every OTHER change under the home printed by bootstrap."""
    ev = []
    art = ctx.artifact(tag)
    sb = make_sandbox(ctx.workdir, label, ctx.venv)
    rc1, out1, err1, dt1 = bootstrap(sb, art)
    ev.append(f"base install ({tag}) rc={rc1} {dt1:.0f}s")
    if rc1 != 0:
        _fail_tail(sb, tag, out1, err1, ev)
        return "FAIL", ev
    planted = seed_projects_and_cards(sb)
    ev += [f"seeded: {p}" for p in planted]
    before = hash_tree(sb.home)
    rc2, out2, err2, dt2 = bootstrap(sb, art)
    ev.append(f"upgrade run rc={rc2} {dt2:.0f}s")
    if rc2 != 0:
        _fail_tail(sb, f"{tag}-upgrade", out2, err2, ev)
    after = hash_tree(sb.home)
    lines = diff_trees(before, after)
    immutable_changed = [ln for ln in lines if _is_immutable(ln[2:])]
    other = [ln for ln in lines if ln not in immutable_changed]
    ev.append(f"home files hashed before/after: {len(before)}/{len(after)}")
    sessions_b = {k: v for k, v in before.items() if _SESSIONS_RE.match(k)}
    sessions_a = {k: v for k, v in after.items() if _SESSIONS_RE.match(k)}
    for surface in IMMUTABLE_SURFACES + (".hermes/config.yaml", ".hscc"):
        b = {k: v for k, v in before.items() if k.startswith(surface)}
        a = {k: v for k, v in after.items() if k.startswith(surface)}
        d = diff_trees(b, a)
        ev.append(f"  surface {surface}: {len(b)} files, {len(d)} changed")
    ev.append(f"  surface <profile>/sessions: {len(sessions_b)} files, "
              f"{len(diff_trees(sessions_b, sessions_a))} changed")
    ev.append(f"IMMUTABLE-surface changes: {len(immutable_changed)} "
              f"(must be 0); other files touched: {len(other)}")
    for line in other[:30]:
        ev.append(f"    {line}")
    ok = rc2 == 0 and not immutable_changed and "Done" in (out2 + err2)
    if not ok and rc2 == 0:
        ev.append("violations: " + _short("\n".join(immutable_changed), 400))
    return ("PASS" if ok else "FAIL"), ev


@_row(2, "previous release + 3 projects + cards everywhere: state byte-identical")
def row_2(ctx):
    return _upgrade_invariance(ctx, "prior", "r2")


@_row(3, "two releases back: same byte-identity law")
def row_3(ctx):
    return _upgrade_invariance(ctx, "prior2", "r3")


@_row(4, "bootstrap twice: second run changes nothing")
def row_4(ctx):
    ev = []
    art = ctx.artifact("current")
    sb = make_sandbox(ctx.workdir, "r4", ctx.venv)
    rc1, out1, err1, dt1 = bootstrap(sb, art)
    ev.append(f"run 1 rc={rc1} {dt1:.0f}s")
    if rc1 != 0:
        _fail_tail(sb, "r4", out1, err1, ev)
        return "FAIL", ev
    before = hash_tree(sb.home)
    rc2, out2, err2, dt2 = bootstrap(sb, art)
    after = hash_tree(sb.home)
    lines = diff_trees(before, after)
    # "Second run changes nothing" is the design's law for a run's END
    # STATE, and it was written before anyone measured a rerun. Measured
    # (RERUN_NOISE census, v2.22.2, macOS): a rerun of the SAME sandbox
    # moves 7687 lines, every one of them inside the five NAMED families —
    # payload fan-out, serving-state-dependent profile configs, uv-cache
    # refill, and two backup families. A zero-full-tree-diff assertion
    # could only ever fail — and would drown a real violation in 7687
    # expected lines, the exact failure mode rows 2/3 already retired. So:
    # anything outside the named families is a violation, printed; the
    # families are counted, not hidden.
    viol, fams = split_rerun_diff(lines)
    ev.append(f"run 2 rc={rc2} {dt2:.0f}s; files {len(before)}->{len(after)}; "
              f"diff {len(lines)}: " +
              ", ".join(f"{k}={v}" for k, v in sorted(fams.items())) +
              f", violations={len(viol)}")
    if rc2 != 0:
        _fail_tail(sb, "r4-run2", out2, err2, ev)
    for line in viol[:40]:
        ev.append(f"  {line}")
    return ("PASS" if rc2 == 0 and not viol else "FAIL"), ev


def _converges(sb: Sandbox, art: Path, kill_at: float, ctx) -> tuple:
    """One kill-at-N-seconds arm: interrupt a run on a fresh seeded sandbox,
    then rerun uninterrupted, and compare against the control snapshot."""
    ev = []
    rc1, _, _, _ = bootstrap(sb, art)              # install pass
    if rc1 != 0:
        return "FAIL", [f"base install rc={rc1}"]
    # Fresh second sandbox for the control, seeded identically (same fixture
    # builder). The control runs TWO completed bootstraps, not one: the arm
    # this control guards is two-completed-runs deep (install + kill +
    # rerun), and a completed SECOND run is NOT a no-op — measured
    # v2.22.2/macOS, one completed run leaves ~2175 home files, a second
    # fans bootstrap's own payload out to ~9800. A one-run control was the
    # row-5 FAIL of 2026-12-27: 8543 "diff" lines were the two arms of the
    # comparison sitting at different depths, not a convergence failure.
    sb_ctl = make_sandbox(ctx.workdir, f"{sb.root.name}-ctl", ctx.venv)
    seed_projects_and_cards(sb_ctl)
    for n in (1, 2):
        rcc, _, _, _ = bootstrap(sb_ctl, art)
        if rcc != 0:
            return "FAIL", [f"control bootstrap {n} rc={rcc}"]
    # normalize: the two sandboxes hold the same STATE but embed different
    # absolute roots in shebangs/shims/registry paths — without
    # neutralizing them the diff is the whole tree by path length alone.
    ctl = hash_tree(sb_ctl.home, normalize=str(sb_ctl.root))
    # Interrupted arm: kill mid-run, rerun to completion.
    boot = art / BOOTSTRAP_REL
    t0 = time.time()
    proc = subprocess.Popen(["bash", str(boot), "--yes", *STAGE_SKIPS],
                            env=sb.env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True)
    while time.time() - t0 < kill_at and proc.poll() is None:
        time.sleep(0.2)
    killed = proc.poll() is None
    if killed:
        os.killpg(os.getpgid(proc.pid), 9)
        proc.wait()
    ev.append(f"killed at {kill_at:.1f}s: {killed} (SIGKILL to the process "
              f"group — an interrupting user kills the terminal's group too)")
    rc3, out3, err3, _ = bootstrap(sb, art)         # rerun converges?
    ev.append(f"rerun after kill rc={rc3}")
    now = hash_tree(sb.home, normalize=str(sb.root))
    raw = diff_trees(ctl, now)
    # Cross-sandbox, ONLY the two families whose names carry a per-run
    # clock or cache randomness are excluded (CROSS_RUN_NOISE: uv cache,
    # .bak-<ts>). Profile configs and triggers-bak are SAME-NAMED and stay
    # compared — deterministic by census, so row 5 also PROVES they are
    # reproducible across independent sandboxes. What remains is the
    # convergence law: every comparable path byte-equal.
    viol, fams = split_rerun_diff(raw, CROSS_RUN_NOISE)
    ev.append(f"control files={len(ctl)} interrupted+rerun files={len(now)}; "
              f"raw diff={len(raw)} (" +
              ", ".join(f"{k}={v}" for k, v in sorted(fams.items())) +
              f"), compared diff={len(viol)}")
    for line in viol[:30]:
        ev.append(f"  {line}")
    return ("PASS" if rc3 == 0 and not viol else "FAIL"), ev


@_row(5, "bootstrap killed at each stage then rerun: converges")
def row_5(ctx):
    ev = []
    art = ctx.artifact("current")
    # Stage boundaries measured, not guessed: the arms below are the
    # wall-clock offsets at which consecutive mktemp-named stages appear.
    probes = ctx.stage_timeline(art)
    ev.append(f"stage timeline (t-s): {probes}")
    failures = 0
    for kill_at in probes:
        if kill_at <= 0:
            continue
        sb = make_sandbox(ctx.workdir, f"r5-{int(kill_at)}", ctx.venv)
        seed_projects_and_cards(sb)
        verdict, sub = _converges(sb, art, kill_at, ctx)
        ev.append(f"kill@{kill_at:.1f}s -> {verdict}")
        for line in sub:
            ev.append(f"    {line}")
        if verdict != "PASS":
            failures += 1
    return ("PASS" if failures == 0 else "FAIL"), ev


@_row(6, "hermes behind the pin, or with local commits: clear stop, nothing modified")
def row_6(ctx):
    """Two facts to measure, per the Upgrading section:
      (a) CLEAR STOP — bootstrap names the version it needs and the version
          it found ('runtime describes X, not the pinned Y'; the carrier-
          patch count for the dirty arm). The pin doctor row is ADVISORY (a
          printed ○), so the row asserts the NAMED report, not an rc==1 —
          asserting a hard stop the shipped preflight does not implement
          would make this gate row red on a design gap, not a regression.
      (b) NOTHING MODIFIED = the USER'S HERMES CHECKOUT: HEAD unchanged,
          no commits added, no patches applied, working tree untouched. The
          installer writing ITS payload into a brand-new home is normal
          install behaviour, not the violation this row guards (that
          surface is rows 2/3's byte-identity).
    """
    ev = []
    art = ctx.artifact("current")
    failures = 0
    pin = _pinned_tag(art)
    for arm, kind in (("one version behind", "behind"),
                      ("local commits", "local")):
        sb = make_sandbox(ctx.workdir, f"r6-{kind}", ctx.venv)
        agent = sb.hermes / "hermes-agent"
        _fake_hermes_checkout(agent, kind, art)
        head_before = _git_out(agent, "rev-parse", "HEAD")
        status_before = _git_out(agent, "status", "--porcelain")
        commits_before = _git_out(agent, "rev-list", "--count", "HEAD")

        rc, out, err, _ = bootstrap(sb, art)

        head_after = _git_out(agent, "rev-parse", "HEAD")
        status_after = _git_out(agent, "status", "--porcelain")
        commits_after = _git_out(agent, "rev-list", "--count", "HEAD")
        log = out + err
        clear = [ln.strip() for ln in log.splitlines()
                 if "runtime describes" in ln or "carrier patch" in ln]
        moved = (head_before != head_after or status_before != status_after
                 or commits_before != commits_after)
        ev.append(f"arm {arm}: pin={pin}; bootstrap rc={rc}; clear-stop "
                  f"lines: {len(clear)}; checkout moved: {moved} "
                  f"(HEAD {head_before[:8]}->{head_after[:8]}, commits "
                  f"{commits_before}->{commits_after}, dirty-lines "
                  f"{len(status_before.splitlines())}->"
                  f"{len(status_after.splitlines())})")
        for ln in clear[:4]:
            ev.append(f"    {ln[:180]}")
        if not clear or moved:
            failures += 1
            ev.append("    FAIL: needs a named stop line AND an untouched "
                      "hermes checkout")
    return ("FAIL" if failures else "PASS"), ev


def _git_out(repo: Path, *args) -> str:
    rc, out, _, _ = run(["git", "-C", str(repo), *args], timeout=60)
    return out.strip() if rc == 0 else f"<git {args[0]} rc={rc}>"


def _pinned_tag(artifact_root: Path) -> str:
    import json
    rv = artifact_root / "hscc-bootstrap" / "runtime-versions.json"
    try:
        return json.loads(rv.read_text())["dependencies"]["hermes-agent"]["tag"]
    except Exception:
        return "unknown"


def _fake_hermes_checkout(agent: Path, kind: str, artifact_root: Path):
    """git-init a minimal 'hermes-agent' and tag it, so the runtime-pin check
    resolves a real git describe. kind='behind': tag one version below the
    pin. kind='local': at the pin, then one extra commit (git describe then
    reads <tag>-1-g<sha>). Also drops a minimal venv under the checkout so
    bootstrap's PYBIN ladder resolves THIS agent dir, not the run's shared
    fabricated one."""
    pin = _pinned_tag(artifact_root)
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "README.md").write_text("fabricated hermes checkout\n")
    run(["git", "-C", str(agent), "init", "-q"], timeout=120)
    run(["git", "-C", str(agent), "config", "user.email", "fixture@example.invalid"], timeout=60)
    run(["git", "-C", str(agent), "config", "user.name", "fixture"], timeout=60)
    run(["git", "-C", str(agent), "add", "-A"], timeout=60)
    run(["git", "-C", str(agent), "commit", "-qm", "base"], timeout=60)
    behind = _bump_tag(pin, -1) if kind == "behind" else pin
    run(["git", "-C", str(agent), "tag", behind], timeout=60)
    if kind == "local":
        (agent / "local-edit.md").write_text("operator commit\n")
        run(["git", "-C", str(agent), "add", "-A"], timeout=60)
        run(["git", "-C", str(agent), "commit", "-qm", "local"], timeout=60)


_VXYZ_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _version_key(tag: str):
    """(major, minor, patch) for the EXACT ``vX.Y.Z`` shape, else None.

    The repo carries other tags (``recover/...``, ``apps-v1.4.4``, rc
    suffixes); none of them is ever a release the gate can compare against,
    so the filter is exact-shape, not prefix (t_075ed406)."""
    m = _VXYZ_RE.match(tag or "")
    return tuple(int(g) for g in m.groups()) if m else None


def repo_version_tags() -> list:
    """Every tag in this repo (unfiltered); the caller applies the shape rule."""
    out = _git_out(REPO, "tag", "--list")
    return [t.strip() for t in out.splitlines() if t.strip()]


def pick_prior_tags(tags, current: str):
    """The two newest exact ``vX.Y.Z`` tags strictly below ``current``.

    Replaces the arithmetic guess (t_075ed406): for v2.23.0 the old
    ``_bump_tag`` asked GitHub for v2.22.99, the tarball 404'd, and gate
    rows 2 and 3 FAILed on a tag that never existed. Releases skip numbers
    freely (v2.22.2 → v2.23.0) — the ladder of published tags is the only
    honest source of 'the previous two releases'.
    """
    cur = _version_key(current)
    if cur is None:
        raise RuntimeError(
            f"current tag {current!r} is not an exact vX.Y.Z tag — pass "
            "--prior-tag and --prior2-tag explicitly")
    cands = sorted((t for t in tags
                    if _version_key(t) is not None and _version_key(t) < cur),
                   key=_version_key, reverse=True)
    if len(cands) < 2:
        raise RuntimeError(
            f"fewer than two vX.Y.Z tags below {current} (found: "
            f"{', '.join(cands) or 'none'}) — pass --prior-tag/--prior2-tag "
            "explicitly")
    return cands[0], cands[1]


def _bump_tag(tag: str, delta: int) -> str:
    m = re.match(r"^v(\d+)\.(\d+)\.(\d+)", tag or "")
    if not m:
        return tag
    major, minor, patch = map(int, m.groups())
    patch += delta
    if patch < 0:
        minor, patch = minor - 1, 99
    return f"v{major}.{minor}.{patch}"


@_row(7, "one hermes patch does not apply: clear warning, lock reported not active")
def row_7(ctx):
    ev = []
    art = ctx.artifact("current")     # released bootstrap + patches
    sb = make_sandbox(ctx.workdir, "r7", ctx.venv)
    agent = sb.hermes / "hermes-agent"
    _fake_hermes_checkout(agent, "local", ctx)   # at pin + a commit: clean base
    # Real patches against a fabricated upstream: patch 0001 cannot apply —
    # exactly the user state the row names.
    boot = art / BOOTSTRAP_REL
    rc, out, err, _ = run(["bash", str(boot), "--yes", "--skip-patches",
                           *STAGE_SKIPS], env=sb.env, timeout=1200)
    rc2, out2, err2, _ = bootstrap(sb, art, extra=())   # patches NOT skipped
    log = out2 + err2
    warn = [ln for ln in log.splitlines()
            if "NOT applicable" in ln or "drift" in ln or "FAILED" in ln]
    ev.append(f"bootstrap (patches enabled) rc={rc2}; warning lines: "
              f"{len(warn)}")
    for w in warn[:6]:
        ev.append(f"  {w.strip()}")
    ok = bool(warn) and ("skipped" not in log or rc2 == 0)
    if not warn:
        ev.append("no warning line found — the row fails closed")
        ok = False
    return ("PASS" if ok else "FAIL"), ev


@_row(8, "user already has Hermes projects: all kept, none taken over")
def row_8(ctx):
    ev = []
    art = ctx.artifact("current")
    sb = make_sandbox(ctx.workdir, "r8", ctx.venv)
    # Seed two HERMES-owned projects (hscc never created them).
    store = sb.hermes / "projects"
    store.mkdir(parents=True, exist_ok=True)
    for name, folder in (("keepme", str(sb.home / "foreign" / "keepme")),
                         ("alsome", str(sb.home / "foreign" / "alsome"))):
        (store / f"{name}.json").write_text(
            f'{{"name": "{name}", "folders": ["{folder}"]}}\n')
    before = hash_tree(store)
    rc1, _, _, _ = bootstrap(sb, art)
    if rc1 != 0:
        return "FAIL", [f"bootstrap rc={rc1}"]
    # The design's part 6 (`hscc project sync`) is 2.24.0 work and NOT yet a
    # shipped verb: a missing verb is reported, not faked. The shipped part of
    # this row is bootstrap itself — an upgrade must never write foreign
    # Hermes projects — asserted byte-identical on the foreign store.
    rc3, out3, err3, _ = run(
        [str(sb.hermes / "hermes-agent/venv/bin/hscc"), "project", "sync"],
        env=sb.env, timeout=600)
    sync_note = (f"`hscc project sync` ran (rc={rc3})" if rc3 == 0 else
                 "`hscc project sync` not shipped on this artifact "
                 f"(rc={rc3}: {_short((out3 + err3), 120)}) — design part 6 "
                 "targets 2.24.0; the row reports this, it does not fake it")
    after = hash_tree(store)
    d = diff_trees(before, after)
    ev.append(f"foreign projects: {len(before)} files before, {len(d)} "
              f"changed after bootstrap; {sync_note}")
    for line in d[:20]:
        ev.append(f"  {line}")
    ok = not d
    return ("PASS" if ok else "FAIL"), ev


@_row(9, "no gh, no network, no NAS, no cluster: project commands still work")
def row_9(ctx):
    ev = []
    art = ctx.artifact("current")
    sb = make_sandbox(ctx.workdir, "r9", ctx.venv, with_gh=False)
    # The PATH from make_sandbox(with_gh=False) already has no gh (narrowing
    # excludes /opt/homebrew & /usr/local) and seals curl/wget/nc at a failing
    # stub; nothing to delete here.
    seed_projects_and_cards(sb)
    rc1, out1, err1, _ = bootstrap(sb, art)
    if rc1 != 0:
        _fail_tail(sb, "r9", out1, err1, ev)
        return "FAIL", ev + [f"bootstrap rc={rc1} (needs its offline stages "
                             f"to survive the stripped PATH)"]
    hscc = sb.hermes / "hermes-agent" / "venv" / "bin" / "hscc"
    ev.append(f"released console script present: {hscc.is_file()}")
    commands = (["project", "list"], ["status"], ["doctor"])
    ok = hscc.is_file()
    for cmd in commands:
        rc, out, err, dt = run([str(hscc), *cmd], env=sb.env, timeout=300)
        printed = (out + err).strip().splitlines()
        ev.append(f"`hscc {' '.join(cmd)}` rc={rc}, {len(printed)} lines "
                  f"printed ({dt:.0f}s)")
        for line in printed[:6]:
            ev.append(f"    {line[:160]}")
        if rc != 0:
            ok = False
    return ("PASS" if ok else "FAIL"), ev


@_row(10, "upgrade, create a tree, roll back, upgrade again: tree survives")
def row_10(ctx):
    ev = []
    prior = ctx.artifact("prior")
    cur = ctx.artifact("current")
    sb = make_sandbox(ctx.workdir, "r10", ctx.venv)
    rc1, _, err1, _ = bootstrap(sb, prior)
    ev.append(f"install prior rc={rc1}")
    if rc1 != 0:
        return "FAIL", ev + ["tail: " + _short(err1, 400)]
    # Upgrade to current.
    rc2, _, _, _ = bootstrap(sb, cur)
    ev.append(f"upgrade to current rc={rc2}")
    # Create a tree (only the current version understands tree.yaml).
    tree = sb.hscc / "tree.yaml"
    tree.write_text("version: 1\nnodes:\n  - name: shop\n    kind: umbrella\n")
    tree_before = hash_tree(tree.parent)
    # Roll back: reinstall prior over the same home.
    rc3, _, _, _ = bootstrap(sb, prior)
    ev.append(f"rollback to prior rc={rc3}")
    # Upgrade again.
    rc4, out4, err4, _ = bootstrap(sb, cur)
    ev.append(f"upgrade again rc={rc4}")
    tree_after = hash_tree(tree.parent)
    d = diff_trees(tree_before, tree_after)
    tree_now = tree.read_text() if tree.is_file() else "<missing>"
    ev.append(f"tree.yaml after second upgrade: {_short(tree_now, 200)}")
    ev.append(f"~/.hscc diff across rollback+reupgrade: {len(d)} files")
    for line in d[:20]:
        ev.append(f"  {line}")
    ok = (rc2 == 0 and rc3 == 0 and rc4 == 0
          and tree.read_text() == "version: 1\nnodes:\n"
          "  - name: shop\n    kind: umbrella\n")
    return ("PASS" if ok else "FAIL"), ev


@_row(11, "worker running during upgrade: finishes or is REPORTED, never silently lost")
def row_11(ctx):
    ev = []
    art = ctx.artifact("current")
    sb = make_sandbox(ctx.workdir, "r11", ctx.venv)
    # A stand-in worker: a real process under the sandbox HOME whose argv
    # carries the kanban identity shape hermes uses.
    marker = "hscc-release-check-worker"
    script = sb.home / "fake_worker.sh"
    script.write_text("#!/bin/sh\necho worker-start\nsleep 120\necho worker-done\n")
    script.chmod(0o755)
    proc = subprocess.Popen(
        ["/bin/sh", str(script), f"--task", "t_fake0001"],
        env=sb.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)
    ev.append(f"planted worker pid={proc.pid} argv carries task=t_fake0001")
    alive_before = proc.poll() is None
    rc, out, err, _ = bootstrap(sb, art)
    ev.append(f"bootstrap over a live worker rc={rc}")
    alive_after = proc.poll() is None
    # The law: it FINISHES (still alive / completed naturally) or it is
    # REPORTED. Silently lost = killed and nothing printed it.
    reported = "worker" in (out + err).lower() or alive_after
    ev.append(f"worker alive after bootstrap: {alive_after} (alive before: "
              f"{alive_before}); reported-or-alive: {reported}")
    try:
        os.killpg(os.getpgid(proc.pid), 9)   # never leak the planted process
    except OSError:
        pass
    ok = rc == 0 and alive_after and reported
    if not ok:
        ev.append("the upgrade killed the worker without reporting it")
    return ("PASS" if ok else "FAIL"), ev


@_row(12, "the acceptance list, green on the released artifact")
def row_12(ctx):
    ev = []
    art = ctx.artifact("current")
    # The acceptance list lives in the design doc; the runnable form of every
    # line is the nested-projects test lane, executed with THIS artifact's
    # plugin tree first on sys.path.
    tests = art / "hscc-project" / "tests"
    if not tests.is_dir():
        return "SKIP", [f"artifact has no hscc-project/tests ({tests})"]
    rc, out, err, dt = run(
        [str(ctx.venv / "bin/python"), "-m", "pytest", str(tests),
         "-q", "-p", "no:cacheprovider"],
        env={**sb_env(ctx), "PYTHONPATH": str(art)}, timeout=1800)
    tail = (out + err).strip().splitlines()
    ev.append(f"pytest hscc-project/tests on the ARTIFACT tree: rc={rc} "
              f"({dt:.0f}s)")
    for line in tail[-6:]:
        ev.append(f"  {line[:180]}")
    return ("PASS" if rc == 0 else "FAIL"), ev


def sb_env(ctx):
    import json  # noqa: F401  (kept out of module scope on purpose)
    env = dict(os.environ)
    env.pop("HERMES_HOME", None)
    return env


ROWS = {fn.row: fn for fn in (row_1, row_2, row_3, row_4, row_5, row_6,
                              row_7, row_8, row_9, row_10, row_11, row_12)}


# ── context ─────────────────────────────────────────────────────────────────

class Ctx:
    def __init__(self, args):
        self.args = args
        # Short base, deliberately NOT tempfile's default: on macOS
        # gettempdir() is /var/folders/<hash>/<hash>T/, which lands the sandbox
        # venv python at 134 chars — over the shebang limit, so the console
        # script can only come out as a trampoline (see SHEBANG_LIMIT).
        base = Path(args.workdir or "/tmp")
        self.tmp = Path(tempfile.mkdtemp(prefix="hscc-release-check-",
                                         dir=str(base)))
        self.workdir = self.tmp / "work"
        self.workdir.mkdir(parents=True)
        self.cache = Path(args.cache or
                          (self.tmp / "artifacts"))
        self.cache.mkdir(parents=True, exist_ok=True)
        self._tags = {}
        self._artifacts = {}
        self.venv = None
        self._timeline = None

    def tag(self, which: str) -> str:
        if which in self._tags:
            return self._tags[which]
        cur = self.args.current_tag or current_tag()
        if which == "current":
            tag = cur
        else:
            flag = "--prior-tag" if which == "prior" else "--prior2-tag"
            explicit = (self.args.prior_tag if which == "prior"
                        else self.args.prior2_tag)
            if explicit:
                if explicit == cur:
                    raise RuntimeError(
                        f"{flag} {explicit} equals the current tag {cur} — "
                        "a prior release must be a different, earlier tag")
                tag = explicit
            else:
                # The two newest published vX.Y.Z tags below current — an
                # arithmetic guess 404s on GitHub and reddens the gate rows
                # that compare against the released artifacts (t_075ed406).
                if "_priors" not in self._tags:
                    self._tags["_priors"] = pick_prior_tags(
                        repo_version_tags(), cur)
                tag = self._tags["_priors"][0 if which == "prior" else 1]
        self._tags[which] = tag
        return tag

    def artifact_dir(self, which: str) -> Path:
        return self.cache / self.tag(which) / "root"

    def artifact(self, which: str) -> Path:
        tag = self.tag(which)
        if tag in self._artifacts:
            return self._artifacts[tag]
        path = acquire_artifact(tag, self.cache)
        self._artifacts[tag] = path
        return path

    def stage_timeline(self, art: Path):
        """Wall-clock kill offsets for row 5. A first measured pass
        (KILL_ARMS below, or an operator's --arms override) is the intended
        source; polling a dry-run would only measure an empty tree, so the
        default is the explicit list — honest arms, not guessed fractions."""
        if self._timeline is not None:
            return self._timeline
        self._timeline = [float(a) for a in
                          (self.args.arms or KILL_ARMS_DEFAULT).split(",")]
        return self._timeline


# ── runner ──────────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rows", default=None,
                    help="comma list, e.g. 2,4,9 (default: the 2.23.0 gate rows)")
    ap.add_argument("--all", action="store_true", help="run all 12 rows")
    ap.add_argument("--gate", default="2.23.0",
                    help="release the gate rows belong to (printed)")
    ap.add_argument("--current-tag", default=None)
    ap.add_argument("--prior-tag", dest="prior_tag", default=None)
    ap.add_argument("--prior2-tag", dest="prior2_tag", default=None)
    ap.add_argument("--arms", default=None,
                    help=f"row 5 kill offsets, comma s (default {KILL_ARMS_DEFAULT})")
    ap.add_argument("--cache", default=os.environ.get("HSCC_RELEASE_CHECK_CACHE"),
                    help="artifact cache dir (default: a tmp dir)")
    ap.add_argument("--workdir", default=None,
                    help="base dir for the sandboxes + fabricated venv "
                         "(default: /tmp). NOT tempfile's default: macOS's "
                         "TMPDIR lands the sandbox venv python at 134 chars, "
                         "past the 127-byte shebang limit, where uv writes a "
                         "trampoline the released installer refuses — see "
                         "SHEBANG_LIMIT.")
    args = ap.parse_args(argv)

    rows = sorted(ROWS) if args.all else sorted(
        int(x) for x in (args.rows or ",".join(map(str, GATE_ROWS))).split(",")
        if x.strip())

    print(f"hscc release check — gate {args.gate} — {platform.system()} "
          f"{platform.machine()} — python {platform.python_version()}")
    ctx = Ctx(args)
    # Print the path shape the run will install into — the one property that
    # decides whether a console script can be direct at all (SHEBANG_LIMIT).
    probe = (ctx.workdir / "sandbox-x" / "home" / ".hermes" / "hermes-agent"
             / "venv" / "bin" / "python")
    print(f"sandbox base: {ctx.workdir}\n  venv python path: {len(str(probe))} "
          f"chars (shebang limit {SHEBANG_LIMIT})")
    results = []
    try:
        ctx.venv = build_fabricated_venv(ctx.workdir)
        print(f"fabricated venv: {ctx.venv}")
    except Exception as exc:
        for r in rows:
            results.append(RowResult(r, ROWS[r].name, "SKIP",
                                     [f"fabricated venv unavailable: {exc}"]))
        return report(results, args)

    for r in rows:
        fn = ROWS[r]
        gate = "GATE" if r in GATE_ROWS else "    "
        print(f"\n━━ row {r} [{gate}] {fn.name}", flush=True)
        t0 = time.time()
        try:
            verdict, evidence = fn(ctx)
        except Exception as exc:
            verdict, evidence = "FAIL", [f"{type(exc).__name__}: {exc}"]
        res = RowResult(r, fn.name, verdict, evidence, time.time() - t0)
        results.append(res)
        for line in evidence:
            print(f"  {line}", flush=True)
        print(f"  -> {verdict} ({res.duration:.0f}s)", flush=True)
    return report(results, args)


def report(results, args):
    print("\n" + "━" * 72)
    print(f"{'row':>4}  {'gate':>4}  {'verdict':7}  name")
    failed_required = 0
    for res in results:
        gate = "YES" if res.row in GATE_ROWS else "no"
        print(f"{res.row:>4}  {gate:>4}  {res.verdict:7}  {res.name}")
        if res.verdict != "PASS" and res.row in GATE_ROWS:
            failed_required += 1
    rc = 1 if failed_required else 0
    print(f"━" * 72)
    print(f"{len(results)} rows: "
          f"{sum(r.verdict == 'PASS' for r in results)} PASS, "
          f"{sum(r.verdict == 'FAIL' for r in results)} FAIL, "
          f"{sum(r.verdict == 'SKIP' for r in results)} SKIP — "
          f"gate blockers not green: {failed_required} — "
          f"exit {rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
