#!/usr/bin/env python3
"""Import-and-load proof for the three plugins Hermes runs, against a PRISTINE
hermes-agent tag in a FRESH venv (2.23.0 PREP, Part A — t_36a13d5f).

The three plugins and what each must prove under Hermes v1.1.0's real module
mechanics (``hermes_cli.plugins_loader.load_package`` under the
``hermes_plugins.<slug>`` name, then the module's ``register()`` — the same
sequence ``hermes_cli/plugin_host_child.op_load`` runs in the plugin host):

  memori_byodb   the memori SDK is importable in the runtime venv and the
                 provider registers. The SDK arrives through the SAME owning
                 seam production uses — ``hscc-bootstrap/ensure_memori_sdk.py``
                 ``install()`` + ``has_sdk()`` — never a hand-listed pip line
                 (the pin set lives in exactly one place, t_1076's lesson: a
                 second resolver is a second chance to be wrong).
  hscc_daemon    the package IMPORTS with zero side effects at load: no
                 process spawn, socket, thread start, signal handler, or
                 filesystem mutation. Hermes 1.1.0 has no ``register()``
                 requirement for an import-only backend package, and none
                 exists here by design; what must never regress is that
                 ``import hscc_daemon`` stays inert.
  orchpad        the pinned distribution (``install_orchpad.PIN``, read from
                 the owning seam — never re-declared here) installs into the
                 venv, and the plugin directory the distribution SHIPS
                 (``<site-packages>/orchpad/hermes_plugin``) loads and
                 registers its four tools.

Hermetic law (the reason a fresh venv is mandatory):
  * The live Hermes install, its venvs and ``~/.hermes`` are NEVER touched —
    this script clones the tag, provisions its own venv via the runtime's
    sync posture (``uv sync --frozen --all-packages --all-extras`` minus the
    clone's opt-in extras — the exact PM drive, see ``make_venv``), and runs
    every probe under a private fake HOME.
  * Every plugin import runs in a throwaway child process, so a plugin that
    writes, spawns, or wedges can do it only inside the run's workdir.
  * The clone is verified pristine (detached at the exact tag, clean
    ``git status --porcelain``) before anything imports from it.

Usage (from anywhere; repo paths resolve relative to this file):

    python3 scripts/plugin_load_smoke.py                 # full run, fresh venv
    python3 scripts/plugin_load_smoke.py --reuse-venv    # same workdir, keep .venv
    python3 scripts/plugin_load_smoke.py --ref v1.2.0    # future tag

Output: one line per step, then a final ``RESULT <json>`` line. Exit 0 only
when every step passed. This script has exactly one job — reproduce THE
check; the reviewer's window re-runs it verbatim.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: The pristine runtime under proof. Bump deliberately with a release, never
#: casually: the point of pinning a tag is that two runs of the same ref are
#: the same check.
HERMES_REPO = "https://github.com/NousResearch/hermes-agent.git"
DEFAULT_REF = "v1.1.0"

#: Plugin slugs (the ``hermes_plugins.<slug>`` name Hermes assigns).
IN_REPO_PLUGINS = {"memori_byodb": "memori_byodb", "hscc_daemon": "hscc_daemon"}

STEP_TIMEOUT_S = 900  # uv network legs get the generous budget
PROBE_TIMEOUT_S = 300


def _run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None,
         timeout: int = STEP_TIMEOUT_S) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=timeout)  # noqa: S603


def _load_seam(name: str):
    """Import a ``hscc-bootstrap/`` module by path (they are hyphenated dirs,
    never importable normally — the same idiom the bootstrap tests use)."""
    path = REPO_ROOT / "hscc-bootstrap" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load owning seam {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

def step(name: str, steps: list[dict], fn, *args, **kwargs):
    """Run one step; return its value, or None after recording a named failure."""
    try:
        value = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 — a step failure is REPORTED, named
        steps.append({"step": name, "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
        print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
        return None
    ok = value if isinstance(value, bool) else True
    detail = value if isinstance(value, str) else ""
    steps.append({"step": name, "ok": ok, "detail": detail})
    print(f"{'ok   ' if ok else 'FAIL '} {name}" + (f": {detail}" if detail else ""))
    return value if ok else None


def ensure_clone(workdir: Path, ref: str) -> Path:
    """Clone (or re-checkout) the pristine tag; verify it is EXACTLY the tag.

    Proof is SHA identity, never ``git describe``: a release commit can carry
    several names (v1.1.0 measured 2026-12-24: ``v1.1.0``, ``rc.2-v1.1.0`` and
    ``canary.20261223T203905Z-v1.1.0`` all point at one commit), and describe
    answers with one of the others — correct repo, wrong name, false FAIL.
    ``<ref>^{commit}`` equality + detached HEAD + a clean porcelain is the
    exact, name-agnostic law.
    """
    clone = workdir / "hermes-agent"
    if not (clone / ".git").is_dir():
        res = _run(["git", "clone", "--depth", "1", "--branch", ref, HERMES_REPO, str(clone)])
        if res.returncode != 0:
            raise RuntimeError(f"clone failed: {res.stderr.strip()[-400:]}")
    else:
        for argv in (["git", "fetch", "--depth", "1", "--force", "origin", "tag", ref],
                     ["git", "checkout", "--force", "--detach", f"refs/tags/{ref}"],
                     ["git", "clean", "-fd"]):
            res = _run(argv, cwd=clone)
            if res.returncode != 0:
                raise RuntimeError(f"{argv[1]} failed: {res.stderr.strip()[-400:]}")
    tag_sha = _run(["git", "rev-parse", "--quiet", "--verify", f"{ref}^{{commit}}"], cwd=clone)
    head = _run(["git", "rev-parse", "HEAD"], cwd=clone)
    if tag_sha.returncode != 0 or not tag_sha.stdout.strip():
        raise RuntimeError(f"ref '{ref}' does not resolve to a commit in the clone")
    if head.stdout.strip() != tag_sha.stdout.strip():
        raise RuntimeError(f"clone is not at {ref}: HEAD {head.stdout.strip()[:12]} "
                           f"!= {ref} {tag_sha.stdout.strip()[:12]}")
    if _run(["git", "symbolic-ref", "-q", "HEAD"], cwd=clone).returncode == 0:
        raise RuntimeError("clone HEAD is a branch, not the detached tag")
    dirty = _run(["git", "status", "--porcelain"], cwd=clone)
    if dirty.stdout.strip():
        raise RuntimeError(f"clone is not pristine:\n{dirty.stdout[:400]}")
    return clone


def _opt_in_extras(clone: Path) -> list[str]:
    """The extras a runtime build omits — READ from the clone's own
    ``[tool.hermes] opt-in-extras``, the rule ``pm/features.py opt_in_extras``
    applies at bundle time. Never a name hardcoded here: the set belongs to
    the ref under proof (pinned by tests/test_plugin_load_smoke.py)."""
    import tomllib  # noqa: PLC0415 — stdlib, one call site, reads one manifest

    with (clone / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    return sorted(data.get("tool", {}).get("hermes", {}).get("opt-in-extras", []))


def _sync_argv(uv: str, opt_ins: list[str]) -> list[str]:
    """The runtime sync posture, exactly as PM drives it
    (scripts/bundles/native.py -> pm/operations.build_environment ->
    pm/environment.sync): ``--frozen --all-packages --all-extras`` minus the
    opt-in extras. When the root is skipped it must be NAMED
    (``--no-install-package hermes-agent``): in an ``--all-packages`` sync
    ``--no-install-project`` alone does not exclude it (pm/environment.py).

    WHY not a bare ``uv sync --frozen``: that is not what ships. Measured
    2026-12-25 on a pristine v1.1.0 — the bare (non-dev) sync carries no
    ``botocore``, ``import memori`` dies on it, and the rig blamed the
    plugin for a dependency the runtime ships via the extras closure
    (pinned by tests/test_plugin_load_smoke.py)."""
    argv = [uv, "sync", "--frozen", "--all-packages", "--all-extras"]
    for extra in opt_ins:
        argv += ["--no-extra", extra]
    return argv + ["--no-install-project", "--no-install-package", "hermes-agent"]


def make_venv(clone: Path, reuse: bool) -> Path:
    """A FRESH venv from the tag's own uv.lock (``--frozen``: never a solved
    today set), synced in the RUNTIME'S posture — see ``_sync_argv``. The
    root project is left uninstalled because the probes import Hermes from
    the clone root via cwd/PYTHONPATH, exactly as the plugin host child does."""
    venv = clone / ".venv"
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("`uv` is required on PATH for a hermetic venv")
    if not reuse and venv.exists():
        shutil.rmtree(venv)
    if not venv.exists():
        res = _run(_sync_argv(uv, _opt_in_extras(clone)), cwd=clone)
        if res.returncode != 0:
            raise RuntimeError(f"uv sync failed: {res.stderr.strip()[-400:]}")
    python = venv / "bin" / "python"
    if not python.is_file():
        raise RuntimeError(f"venv python missing after sync: {python}")
    return python


def _orchpad_plugin_dir(clone: Path) -> Path | None:
    """The plugin directory the orchpad DISTRIBUTION ships (there is no
    in-repo ``orchpad/`` — the plugin lives inside the pinned wheel tree),
    resolved from the run's own venv, never from a guessed path."""
    for site in sorted((clone / ".venv" / "lib").glob("python*/site-packages")):
        candidate = site / "orchpad" / "hermes_plugin"
        if candidate.is_dir():
            return candidate
    return None


def install_plugin_requirements(clone: Path, venv_python: Path, uv: str | None,
                                steps: list) -> None:
    """Land every dependency the three plugins need, THROUGH the owning seams.

    ``memori`` SDK + friends  → ``ensure_memori_sdk.PINS`` via its own
    ``install()``/``has_sdk()`` (the 1076 truth: one resolver, one pin table).
    ``orchpad``               → ``install_orchpad.install_package()`` — the
    seam's own command, ``--no-deps`` included, never a re-assembled pip line.
    in-manifest pip deps      → each plugin's own ``plugin.yaml``.
    """

    def _pip(reqs: list[str], label: str) -> None:
        argv = ([uv, "pip", "install", "--quiet", "--python", str(venv_python), *reqs] if uv
                else [str(venv_python), "-m", "pip", "install", "--quiet", *reqs])
        res = _run(argv)
        if res.returncode != 0:
            raise RuntimeError(f"{label} install failed: {(res.stderr or res.stdout).strip()[-400:]}")

    def _manifest_reqs(plugin_dir: Path) -> list[str]:
        text = (plugin_dir / "plugin.yaml").read_text(encoding="utf-8")
        block = re.search(r"^pip_dependencies:\n((?:[ \t]+- .*\n?)+)", text, re.M)
        return re.findall(r"-\s*(\S+)", block.group(1)) if block else []

    def _memori_sdk() -> str:
        sdk = _load_seam("ensure_memori_sdk")
        for req in _manifest_reqs(REPO_ROOT / "memori_byodb"):
            _pip([req], req)
        res = sdk.install(venv_python, uv=uv)
        if res.returncode != 0:
            raise RuntimeError(f"ensure_memori_sdk.install failed: "
                               f"{(res.stderr or res.stdout or '').strip()[-400:]}")
        if not sdk.has_sdk(venv_python):
            raise RuntimeError("memori SDK still not importable after install (has_sdk False)")
        return f"ensure_memori_sdk PINS installed; has_sdk True: {list(sdk.PINS)}"

    def _orchpad() -> str:
        seam = _load_seam("install_orchpad")
        res = seam.install_package(venv_python, uv=uv)
        if getattr(res, "returncode", 1) != 0:
            raise RuntimeError(f"install_orchpad.install_package failed: "
                               f"{(getattr(res, 'stderr', '') or getattr(res, 'stdout', '') or '').strip()[-400:]}")
        plugin_dir = _orchpad_plugin_dir(clone)
        if plugin_dir is None:
            raise RuntimeError("pinned orchpad installed but ships no orchpad/hermes_plugin dir")
        reqs = _manifest_reqs(plugin_dir)
        if reqs:
            _pip(reqs, "orchpad manifest")
        return f"installed via seam.install_package({seam.PIN}); manifest reqs: {reqs}"

    step("deps: memori SDK via ensure_memori_sdk seam", steps, _memori_sdk)
    step("deps: orchpad via install_orchpad seam", steps, _orchpad)


# ---------------------------------------------------------------------------
# The probe — one child process per plugin, mirrors plugin_host_child.op_load
# ---------------------------------------------------------------------------

PROBE_SOURCE = r'''
import importlib, json, os, shutil, signal, socket, subprocess, sys, threading, types
from pathlib import Path

out_path, slug, plugin_dir = sys.argv[1], sys.argv[2], sys.argv[3]

# --- side-effect tripwires (armed BEFORE the plugin import). Every plugin
# RECORDS; only hscc_daemon additionally BLOCKS, because "the daemon package
# stays inert at import" is ITS law. For the others the record still lands in
# the verdict, so a new spawn on their load path is visible, not silent.
#
# Function targets are replaced; CLASS targets are SUBCLASSED. A function
# standing where a class was is a bomb, not a tripwire: stdlib modules
# INHERIT some of these names at import time (``ssl.py``:
# ``class SSLSocket(socket)``, and asyncio drags ssl in on every plugin
# load), and inheriting from a function dies with "TypeError: function()
# argument 'code' must be code, not str" — measured 2026-12-25, where that
# is what made all three plugins LOOK broken (the rig was).
STRICT = (slug == "hscc_daemon")
violations = []

def _trip(kind):
    def hook(*args, **kwargs):
        record = f"{kind}: {str(args[:2])[:160]}"
        violations.append(record)
        if STRICT:
            raise RuntimeError(f"plugin load side effect blocked ({record})")
    return hook

def _trip_class(kind, base):
    # Non-STRICT slugs RECORD and CALL THROUGH: a constructed-but-dead
    # object poisons the very import being proved (run-4, 2026-12-25:
    # urllib3's module-level IPv6 probe, util/connection.py
    # ``sock = socket.socket(AF_INET6)`` then ``close()``, died with
    # "'Tripwire...' object has no attribute '_io_refs'").
    def _record(self, *args, **kwargs):
        record = f"{kind}: {str(args[:2])[:160]}"
        violations.append(record)
        if STRICT:
            raise RuntimeError(f"plugin load side effect blocked ({record})")
        base.__init__(self, *args, **kwargs)
    return type(f"Tripwire{base.__name__}", (base,), {"__init__": _record})

for mod_name, funcs in {
    subprocess: ("run", "call", "check_call", "check_output", "spawnl", "posix_spawn"),
    os: ("system", "fork", "execv", "execve", "execvp", "posix_spawn", "kill", "killpg",
         "makedirs", "removedirs", "unlink", "rename", "replace"),
    signal: ("signal", "pthread_kill"),
    socket: ("create_connection",),
    shutil: ("rmtree", "move", "copytree", "copy2"),
}.items():
    for fname in funcs:
        if getattr(mod_name, fname, None) is not None:
            setattr(mod_name, fname, _trip(f"{mod_name.__name__}.{fname}"))

for mod_name, classes in {subprocess: ("Popen",), socket: ("socket",)}.items():
    for cname in classes:
        base = getattr(mod_name, cname, None)
        if base is not None:
            setattr(mod_name, cname,
                    _trip_class(f"{mod_name.__name__}.{cname}", base))

_start = threading.Thread.start
def _start_hook(self, *a, **k):
    violations.append(f"thread-start: {self.name}")
    if STRICT:
        raise RuntimeError("plugin load side effect blocked: thread start")
    return _start(self, *a, **k)
threading.Thread.start = _start_hook

class RecordingCtx:
    """Stands where RemotePluginContext stands in the real host: records, returns None."""
    def __init__(self):
        self.calls = []
    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append({"method": name, "n": len(args)})
        return _record

def _describe(value):
    return f"{type(value).__module__}.{type(value).__qualname__}"

result = {"slug": slug, "ok": False, "registrations": [], "violations": violations}
try:
    from hermes_cli.plugins_loader import load_package
    module = load_package(Path(plugin_dir), f"hermes_plugins.{slug}")
    result["module"] = module.__name__
    register = getattr(module, "register", None)
    if callable(register):
        ctx = RecordingCtx()
        register(ctx)
        result["registrations"] = ctx.calls
    # per-plugin extra proofs (import-level only; behaviour is the legs' job)
    if slug == "memori_byodb":
        importlib.import_module("memori.embeddings")   # the SDK, in THIS interpreter
        importlib.import_module("sqlalchemy")
        result["sdk"] = "memori + sqlalchemy importable"
    if slug == "orchpad":
        importlib.import_module("orchpad")             # the distribution, from the pin
        result["sdk"] = "orchpad distribution importable"
    if slug == "hscc_daemon":
        result["register_absent"] = not callable(register)  # by design; import is the surface
    result["ok"] = (not violations) if STRICT else True
except Exception as exc:
    result["error"] = f"{type(exc).__name__}: {exc}"
    result["ok"] = False

# stdout belongs to a chatty plugin (child-host law: fd 1 is not our channel);
# the verdict goes to the file we were handed.
Path(out_path).write_text(json.dumps(result), encoding="utf-8")
sys.exit(0 if result["ok"] else 1)
'''


def run_probes(clone: Path, venv_python: Path, fake_home: Path, steps: list) -> None:
    probe = fake_home.parent / "probe" / "plugin_load_probe.py"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(PROBE_SOURCE, encoding="utf-8")
    targets = {slug: REPO_ROOT / dirname for slug, dirname in IN_REPO_PLUGINS.items()}
    orchpad_plugin = _orchpad_plugin_dir(clone)
    if orchpad_plugin is not None:
        targets["orchpad"] = orchpad_plugin

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(clone),                      # the Hermes root, as the child host has it
        "HOME": str(fake_home),                        # never the operator home
        "HERMES_HOME": str(fake_home / ".hermes"),
        "HERMES_REAL_HOME": str(fake_home / ".hermes"),
        "TMPDIR": str(fake_home / "tmp"),
    })
    (fake_home / "tmp").mkdir(parents=True, exist_ok=True)

    for slug in ("memori_byodb", "hscc_daemon", "orchpad"):
        def _probe(slug=slug, plugin_dir=targets.get(slug)):
            if plugin_dir is None or not plugin_dir.is_dir():
                raise RuntimeError(f"plugin directory missing for '{slug}' "
                                   f"(orchpad ships hermes_plugin inside the pinned distribution)")
            out = fake_home.parent / "probe" / f"{slug}.json"
            res = _run([str(venv_python), str(probe), str(out), slug, str(plugin_dir)],
                       cwd=clone, env=env, timeout=PROBE_TIMEOUT_S)
            verdict = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {
                "error": f"probe wrote nothing; rc={res.returncode}; "
                         f"stderr tail: {res.stderr.strip()[-300:]}"}
            if res.returncode != 0 or not verdict.get("ok"):
                raise RuntimeError(json.dumps(verdict, default=str)[:700])
            reg_n = len(verdict.get("registrations", []))
            return f"loaded {verdict.get('module')}, {reg_n} registration(s)" \
                   + (f", {verdict['sdk']}" if verdict.get("sdk") else "")
        step(f"load: {slug}", steps, _probe)


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default=DEFAULT_REF, help=f"hermes-agent tag (default {DEFAULT_REF})")
    ap.add_argument("--workdir", default=None,
                    help="cache root (default: a fixed system-temp path, so re-runs reuse the clone)")
    ap.add_argument("--reuse-venv", action="store_true",
                    help="keep an existing .venv (the default is a FRESH venv every run)")
    args = ap.parse_args(argv)

    # Absolute, always: probes run with cwd=clone, and a relative venv path
    # would resolve against the CHILD's cwd (measured 2026-12-24:
    # FileNotFoundError on a perfectly good venv).
    workdir = (Path(args.workdir) if args.workdir
               else Path(tempfile.gettempdir()) / "hscc-plugin-load-smoke").resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    fake_home = workdir / "fake-home"

    steps: list[dict] = []
    uv = shutil.which("uv")

    clone = step("clone: pristine hermes-agent", steps, ensure_clone, workdir, args.ref)
    if clone is None:
        return _finish(steps, args)
    venv_python = step("venv: fresh uv sync --frozen", steps, make_venv, clone, args.reuse_venv)
    if venv_python is None:
        return _finish(steps, args)
    install_plugin_requirements(clone, venv_python, uv, steps)
    run_probes(clone, venv_python, fake_home, steps)
    return _finish(steps, args)


def _finish(steps: list[dict], args) -> int:
    ok = all(s["ok"] for s in steps) and bool(steps)
    print("RESULT " + json.dumps({"ref": args.ref, "ok": ok, "steps": steps}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
