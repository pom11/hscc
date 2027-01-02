"""Install the `hscc` CLI entry point into the Hermes venv — durably.

The `hscc` CLI runs operator-facing verbs that read the Hermes runtime from the
SAME interpreter: `hscc project chat/sessions/ask` open a profile's session
store through the Hermes runtime's PUBLIC storage interface — on 1.0.2 that is
``persistence_assembly`` / ``persistence``, "the one door from application code
to persistence" (``hermes_state``/``SessionDB`` is a deprecated stand-in there,
removal named as v0.27.0, and its errors point AT that door rather than
working) — and `hscc check` needs the macOS Local Network (TCC) grant that the
Hermes venv carries. Whatever the current door is named, it ships inside the
Hermes runtime tree, so only the venv's interpreter can open it. Installing
the console script into any OTHER interpreter (e.g. a bare conda env) bakes a
wrong shebang that silently degrades those verbs:

    HermesRuntimeUnavailable: cannot import the Hermes runtime
    (No module named …) — raised by whichever Hermes-runtime import the verb
    attempted, under the wrong interpreter's python.

The durable fix is to install ``hscc-cli`` INTO the Hermes venv as part of
bootstrap. ``hscc-cli/pyproject.toml`` declares ``hscc = "hscc_cli:main"``, so
pip/uv generates the console script with the venv's interpreter baked into the
shebang BY CONSTRUCTION — no hand-editing, survives every reinstall.

Idempotent: a normal install is a no-op when the requirement is already
satisfied (it does not rebuild the console script, so a correct shebang is
preserved). We then VERIFY the resolved entry point's shebang; only if it
drifted do we force-reinstall. Every run reports a structured status so
bootstrap can SAY what it changed — a silent rewrite is how this bug hid.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import _theme

#: uv/pip cannot write a shebang longer than the kernel's 127-byte limit, so
#: past that length they emit a POSIX-sh TRAMPOLINE instead: `#!/bin/sh` plus an
#: `exec` of the real interpreter (measured on macOS 27.2/arm64 — a 134-char
#: venv-python path, which is what a deep HERMES_HOME gives, produced
#: `#!/bin/sh` + `'''exec' '<venv>/bin/python3' "$0" "$@"""`). Such a script
#: RUNS ON THE VENV INTERPRETER, i.e. it satisfies this module's whole purpose.
#: Refusing it is not conservative, it is unsatisfiable: no force-reinstall can
#: produce a >127-char shebang, so a deep-venv install would fail forever.
_TRAMPOLINE_RE = re.compile(r"^#!\s*/(?:bin|usr/bin|usr/local/bin)/sh\s*$")
_EXEC_RE = re.compile(r"""exec'?\s+['"]?([^'"\s]+)['"]?""")


def _expected_shebang(venv_python: Path) -> str:
    return f"#!{venv_python}"


def _trampolined_interpreter(entry: Path, venv_python: Path):
    """The interpreter a trampoline execs, or None when the script is not a
    well-formed trampoline that names a python of THIS venv's bin dir."""
    try:
        head = entry.read_text(errors="replace").splitlines()[1:5]
    except OSError:
        return None
    for line in head:
        m = _EXEC_RE.search(line)
        if not m:
            continue
        target = Path(m.group(1))
        if target.parent == venv_python.parent and target.name.startswith("python"):
            return target
        return None
    return None


def _is_this_interpreter(current, venv_python: Path):
    """True when a direct shebang names a path that IS `venv_python`'s file,
    reached through symlinks. MEASURED on release-check row 4 (scheduled run
    53280627879, macos): the runner's installer wrote the RESOLVED path of a
    venv whose dir is itself a symlink (`/private/tmp/.../fabricated-venv/
    bin/python3` for `<sandbox>/.../venv/bin/python3`). Same inode, same
    interpreter — the script RUNS ON THE VENV PYTHON, which is this module's
    entire purpose. Refusing it is the trampoline mistake again: correct
    scripts failed the stage and no force-reinstall could fix them.
    A foreign interpreter resolves to a different inode and stays refused."""
    if not current or not current.startswith("#!"):
        return False
    target = current[2:].strip()
    if not target:
        return False
    candidates = [target] if " " not in target else [target.split()[0], target]
    for cand in candidates:
        try:
            if os.path.samefile(cand, str(venv_python)):
                return True
        except OSError:
            continue
    return False


def _shebang_acceptable(current, entry: Path, venv_python: Path):
    """True + a printable shape when `current` runs the script on the venv's
    interpreter. Three legal shapes (see _TRAMPOLINE_RE's measurement): a
    direct `#!<venv_python>` shebang, uv's long-path trampoline exec'ing a
    python of the same venv bin dir, or a direct shebang whose path is this
    venv python through symlinks (_is_this_interpreter's measurement)."""
    if current == _expected_shebang(venv_python):
        return True, "direct shebang"
    if current and _TRAMPOLINE_RE.match(current):
        target = _trampolined_interpreter(entry, venv_python)
        if target is not None:
            return True, f"long-path trampoline -> {target}"
    if _is_this_interpreter(current, venv_python):
        return True, f"direct shebang, same file as {venv_python} " \
                     "(path resolved through symlinks)"
    return False, "drift"


def _resolve_entry(venv_python: Path) -> Path:
    """The `hscc` console script lives in the venv's bin/ (Scripts on win)."""
    bin_dir = venv_python.parent
    cand = bin_dir / "hscc"
    if os.name == "nt":
        cand = bin_dir / "hscc.exe"
    return cand


def _shebang_of(entry: Path):
    """First line of the console script, or None if unreadable/absent."""
    try:
        first = entry.read_text(errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return None
    return first


def _run(cmd, *, env=None, capture=True):
    """Run a subprocess; return (returncode, captured output or None)."""
    try:
        p = subprocess.run(cmd, capture_output=capture, text=True, env=env)
        out = p.stdout if capture else None
        if p.returncode != 0 and capture:
            out = (out or "") + (p.stderr or "")
        return p.returncode, out
    except FileNotFoundError:
        return 127, f"command not found: {cmd[0]}"


def _pip_cmd(venv_python, cli_dir, *, force=False):
    """The install command. `uv` is the package manager (the venv is uv-created)."""
    cmd = ["uv", "pip", "install", "--no-deps",
           "--python", str(venv_python), str(cli_dir)]
    if force:
        # `--reinstall` forces a re-run so pip/uv regenerates the console script
        # with the correct shebang (a plain run is a no-op once satisfied).
        cmd.insert(3, "--reinstall")
    return cmd


def install_cli(venv_python, cli_dir, *, runner=None):
    """Ensure `hscc-cli` is installed into the Hermes venv with the right shebang.

    Parameters
    ----------
    venv_python : PathLike
        The Hermes venv's python (``$PYBIN`` in bootstrap.sh).
    cli_dir : PathLike
        The repo's ``hscc-cli`` package directory (the pip source).
    runner : callable, optional
        For tests: ``runner(cmd, env) -> (returncode, output)``. Defaults to a
        real subprocess call to ``uv pip install``.

    Returns a status dict::

        {"action": installed|verified|repaired|failed,
         "entry": "<path to hscc console script>",
         "shebang": "<current shebang or None>",
         "expected": "<expected shebang>",
         "decision": "human-readable summary",
         "error": "..."}   # only when failed
    """
    venv_python = Path(venv_python).expanduser()  # do NOT .resolve(): a venv's
    cli_dir = Path(cli_dir).expanduser().resolve()  # bin/python may symlink to the
    # uv-managed base; resolving it would make uv target the externally-managed
    # base instead of the venv (uv refuses that). Keep the literal venv path so
    # `uv pip install --python` detects the venv via its pyvenv.cfg.
    run = runner or _run

    entry = _resolve_entry(venv_python)
    expected = _expected_shebang(venv_python)

    existed_before = entry.exists()

    # 1. Plain install first (no-op when already satisfied; preserves shebang).
    rc, out = _run_pip(run, venv_python, cli_dir, force=False)
    if rc != 0:
        return {"action": "failed", "entry": str(entry),
                "shebang": _shebang_of(entry), "expected": expected,
                "error": (out or f"uv pip install exited {rc}").strip()}

    # 2. Verify the resolved entry point carries the venv shebang.
    current = _shebang_of(entry)
    ok, shape = _shebang_acceptable(current, entry, venv_python)
    if ok:
        action = "installed" if not existed_before else "verified"
        return {"action": action, "entry": str(entry), "shebang": current,
                "expected": expected, "shape": shape,
                "decision": f"shebang runs the venv interpreter ({shape}); "
                            "nothing to repair"}

    # 3. Drift → force-reinstall so pip regenerates the script w/ venv shebang.
    rc, out = _run_pip(run, venv_python, cli_dir, force=True)
    current = _shebang_of(entry)
    ok, shape = _shebang_acceptable(current, entry, venv_python)
    if rc == 0 and ok:
        return {"action": "repaired", "entry": str(entry), "shebang": current,
                "expected": expected, "shape": shape,
                "decision": "shebang drifted; force-reinstalled into the "
                            f"Hermes venv (now: {shape})"}
    return {"action": "failed", "entry": str(entry), "shebang": current,
            "expected": expected,
            "error": (out or f"force-reinstall gave shebang {current!r}").strip()}


def _run_pip(run, venv_python, cli_dir, *, force):
    return run(_pip_cmd(venv_python, cli_dir, force=force))


if __name__ == "__main__":
    import json
    args = sys.argv[1:]
    if len(args) != 2:
        _theme.make_console(file=sys.stderr).print(_theme.panel(
            "usage",
            _theme.escape("install_cli.py <venv-python> <hscc-cli-dir>"),
        ))
        sys.exit(2)
    result = install_cli(args[0], args[1])
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["action"] in ("installed", "verified", "repaired")
             else 1)
