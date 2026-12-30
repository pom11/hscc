"""Finding 8 (card t_ed79b832): no guard may parse env as int()/float() at import.

THE LAW, tree-wide
------------------
A module-level ``NAME = int(os.environ...)`` / ``float(os.environ...)`` is a
daemon-stopping landmine: the parse runs at IMPORT, the raise propagates
through whatever imported the module (``health`` is imported by
``daemon_ops``), and one mistyped plist value crash-loops the whole daemon —
not one guard. Every such site must go through ``guard_env.read_int`` /
``read_float``: bad value = default + one named WARN.

This test is the ratchet: a NEW bare parse anywhere under ``hscc_daemon/``
is red even if it parses fine on the author's machine.

Red on the base tree, this exact command, raw (truncated): 40+ failures
listing the offending ``file:lineno NAME``. Green: 0 offenders.

The third test is the repro the audit recorded as BLOCKED ("no script
exec"): a subprocess import of ``hscc_daemon.health`` with
``HSCC_WORKER_AUTOHEAL_DEBOUNCE=60s`` and a tmp HOME. On the base tree the
import dies with ``ValueError: invalid literal for int() with base 10:
'60s'`` — the whole-daemon crash-loop, reproduced hermetically. After:
rc 0, the default stands, one WARN line.
"""

import ast
import pathlib
import subprocess
import sys

import pytest

# The package dir, from THIS file's home (hscc_daemon/tests/) — deliberately
# not via importing a module that only exists after the fix, so the scan
# itself runs on the base tree too and reports its offenders.
DAEMON_DIR = pathlib.Path(__file__).resolve().parent.parent


def _bare_environ_parses(tree):
    """Yield (lineno, target-name, cast) for module-level
    NAME = int|float(<expr containing os.environ>) assignments."""
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in ("int", "float")):
            for sub in ast.walk(node.value):
                if (isinstance(sub, ast.Attribute)
                        and sub.attr in ("environ", "getenv")
                        and isinstance(sub.value, ast.Name)
                        and sub.value.id == "os"):
                    yield (node.lineno, node.targets[0].id,
                           node.value.func.id)
                    break


def _reader_sites(tree):
    """Yield (lineno, node) for NAME = guard_env.read_int|read_float(...)
    assignments and plain read_* calls at module level."""
    for node in tree.body:
        target = node.value if isinstance(node, ast.Assign) else node
        if (isinstance(target, ast.Call)
                and isinstance(target.func, ast.Attribute)
                and target.func.attr in ("read_int", "read_float")
                and isinstance(target.func.value, ast.Name)
                and target.func.value.id in ("guard_env", "_guard_env")):
            yield node.lineno, target


class TestNoBareImportTimeParses:
    @pytest.mark.parametrize("path", sorted(DAEMON_DIR.glob("*.py")))
    def test_no_bare_int_float_environ_at_module_level(self, path):
        tree = ast.parse(path.read_text())
        offenders = [f"{path.name}:{ln} {name} = {cast}(...)"
                     for ln, name, cast in _bare_environ_parses(tree)]
        assert not offenders, (
            "module-level int/float(os.environ...) defers the crash to "
            f"import time — use guard_env: {offenders}")


class TestReaderCallSitesAreDocsReadable:
    """docs/ops/daemon-config.md is generated-checked from these call sites;
    a site with a computed name or missing default breaks the docs scan."""

    @pytest.mark.parametrize("path", sorted(DAEMON_DIR.glob("*.py")))
    def test_reader_calls_take_literal_names_and_defaults(self, path):
        tree = ast.parse(path.read_text())
        for lineno, call in _reader_sites(tree):
            assert len(call.args) == 2, (
                f"{path.name}:{lineno}: reader needs exactly (name, default)")
            name, default = call.args
            assert isinstance(name, ast.Constant) and isinstance(name.value, str)
            assert name.value.startswith("HSCC_"), (
                f"{path.name}:{lineno}: env names are HSCC_-prefixed")
            ok = (isinstance(default, ast.Constant)
                  and isinstance(default.value, (int, float))) or (
                isinstance(default, ast.BinOp))  # computed defaults stay
            # legal as one expression (SWEEP_BUDGET = PARENT - RESERVE); the
            # docs scan reports the reader default as-is.
            assert ok, f"{path.name}:{lineno}: default must stay a literal or one expression"


class TestImportCrashRepro:
    """The audit's blocked repro, executed."""

    def _run_health_import(self, tmp_path, env_value, want):
        repo_root = str(DAEMON_DIR.parent)
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),           # never touch the real ~/.hscc
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": repo_root,
            "HSCC_WORKER_AUTOHEAL_DEBOUNCE": env_value,
        }
        code = (
            "import hscc_daemon.health as h\n"
            f"assert h.WORKER_AUTOHEAL_DEBOUNCE == {want!r}, "
            "h.WORKER_AUTOHEAL_DEBOUNCE\n"
        )
        return subprocess.run(
            [sys.executable, "-c", code], env=env, cwd=str(tmp_path),
            capture_output=True, text=True, timeout=120)

    def test_good_value_still_parses(self, tmp_path):
        r = self._run_health_import(tmp_path, "5", 5)
        assert r.returncode == 0, r.stderr

    def test_bad_value_can_no_longer_kill_the_daemon(self, tmp_path):
        r = self._run_health_import(tmp_path, "60s", 3)
        assert r.returncode == 0, (
            "one bad guard value killed the import of health.py — the exact "
            f"whole-daemon crash-loop of finding 8:\n{r.stderr}")
        assert "HSCC_WORKER_AUTOHEAL_DEBOUNCE" in r.stderr + r.stdout
