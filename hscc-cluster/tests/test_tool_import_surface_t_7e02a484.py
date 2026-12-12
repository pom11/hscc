"""t_7e02a484 — the tool import surface resolves hscc_daemon without a repo root.

Post-1.0.2-cutover regression, measured 2026-12-12: the 1.0.2 directory-plugin
loader never puts the plugin's PARENT dir (the plugins root, home of the peer
``hscc_daemon`` package copy) on ``sys.path``, so the tool handlers' lazy
bare ``from hscc_daemon import <verb>`` raised ``ModuleNotFoundError:
No module named 'hscc_daemon'`` at CALL time inside the REPL. The fix is
``daemon_path.daemon_module`` — the one self-anchoring sibling-injection
mechanism (same as the standalone ``hscc.py`` loaders), now behind every
tool door.

Why a SUBPROCESS over a temp tree: an in-process test cannot express the
premise. The leg's own conftests put ``hscc-cluster`` (and the repo-root
conftest, the checkout root) on ``sys.path`` and import the tool modules
flat, so a bare ``hscc_daemon`` import would succeed here for reasons the
REPL does not have. The probe script instead runs a FRESH interpreter that
sees only its own dir, under a temp tree with both plugins as siblings,
loads the plugin exactly like the 1.0.2 loader does, and only then touches
the tool doors. --pre-fix reruns the same probe against the pre-fix
``autodown_tools.py`` and REQUIRES it to fail, so a green suite cannot mean
the probe silently stopped biting.
"""

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
CLUSTER_DIR = HERE.parent                    # hscc-cluster/
DAEMON_DIR = CLUSTER_DIR.parent / "hscc_daemon"
PROBE = HERE / "_tool_import_probe_t_7e02a484.py"

_IGNORE = shutil.ignore_patterns("__pycache__", "tests", ".pytest_cache", "*.pyc")


def _build_plugins_tree(dst: Path) -> Path:
    """Install both plugins as siblings, exactly as bootstrap deploys them."""
    root = dst / "plugins"
    root.mkdir(parents=True)
    shutil.copytree(CLUSTER_DIR, root / "hscc-cluster", ignore=_IGNORE)
    shutil.copytree(DAEMON_DIR, root / "hscc_daemon", ignore=_IGNORE)
    return root


def _run_probe(plugins_root: Path, home: Path, extra=()):
    env = {k: v for k, v in __import__("os").environ.items()
           if k not in ("PYTHONPATH", "PYTHONHOME")}
    env["HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(PROBE), str(plugins_root), *extra],
        capture_output=True, text=True, timeout=120,
        cwd=str(home),  # neutral cwd: nothing under the checkout is reachable
        env=env,
    )


def test_tool_import_surface_resolves_siblings(tmp_path):
    """Every tool door imports in the 1.0.2 tool-load context (no repo root)."""
    if importlib.util.find_spec("rich") is None:  # pragma: no cover
        pytest.skip("plugin chain renders through rich (sibling interpreter)")
    plugins = _build_plugins_tree(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    r = _run_probe(plugins, home)
    assert r.returncode == 0, (
        f"tool import surface broken in the 1.0.2 tool-load context:\n"
        f"--- stdout ---\n{r.stdout}\n--- stderr ---\n{r.stderr}")
    assert "OK" in r.stdout


def test_probe_bites_on_the_pre_fix_door(tmp_path):
    """Negative control: the SAME probe against the pre-fix
    autodown_tools.py (bare import) must fail — the fix is what passes it."""
    if importlib.util.find_spec("rich") is None:  # pragma: no cover
        pytest.skip("plugin chain renders through rich (sibling interpreter)")
    # The pre-fix file: the shipped one with the bare lazy import restored.
    fixed = (CLUSTER_DIR / "autodown_tools.py").read_text(encoding="utf-8")
    bare = fixed.replace(
        '    return dp.daemon_module("autodown_cli")',
        "    from hscc_daemon import autodown_cli\n    return autodown_cli")
    assert bare != fixed, "autodown_tools.py no longer shaped as this control expects"
    old_file = tmp_path / "autodown_tools_pre_fix.py"
    old_file.write_text(bare, encoding="utf-8")

    plugins = _build_plugins_tree(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    r = _run_probe(plugins, home, extra=("--pre-fix", str(old_file)))
    assert r.returncode == 1, (
        f"pre-fix door unexpectedly passed — probe no longer bites:\n{r.stdout}")
    assert "ModuleNotFoundError" in r.stdout and "autodown_tools" in r.stdout
