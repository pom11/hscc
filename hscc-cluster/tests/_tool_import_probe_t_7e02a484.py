"""Fresh-interpreter probe for ``test_tool_import_surface_t_7e02a484.py``.

Reproduces the 1.0.2 plugin-tool import context (t_7e02a484) for a tool
handler's lazy ``hscc_daemon`` door: a temp tree with BOTH plugins as siblings,
the plugin bound under the loader's own semantics
(``spec_from_file_location("hermes_plugins.<slug>", <dir>/__init__.py,
submodule_search_locations=[<dir>])`` + ``sys.modules`` set before
``exec_module``), and a tool module imported as the plugin's submodule —
without a REPL, an editable install, or the checkout root on ``sys.path``.
The script only ever sits in a plain directory, so its interpreter starts
blind to ``hscc_daemon`` the way the 1.0.2 REPL is.

argv: <plugins_root>        a dir containing hscc-cluster/ and hscc_daemon/
      [--pre-fix <path>]    one .py to clobber hscc-cluster/<name> with (the
                            pre-fix file, to prove this probe actually bites)

Exit 0 and print OK when every tool door resolves to the SIBLING package copy;
exit 1 on any tool failure (printed), exit 3 if the blind-context premise
itself breaks (something made hscc_daemon importable up front).
"""

import importlib
import importlib.util
import json
import os
import sys
import types


def _blind_premise(plugins_root):
    """Prove nothing makes a top-level hscc_daemon importable BEFORE the fix's
    own injection runs — the exact REPL premise. Exit 3 if it is visible."""
    if importlib.util.find_spec("hscc_daemon") is not None:
        print("premise broken: hscc_daemon already importable, "
              "this context cannot prove the tool-load fix")
        raise SystemExit(3)


def _load_plugin(plugins_root):
    ns = types.ModuleType("hermes_plugins")
    ns.__path__ = []
    sys.modules["hermes_plugins"] = ns
    name = "hermes_plugins.hscc_cluster"
    cluster_dir = os.path.join(plugins_root, "hscc-cluster")
    spec = importlib.util.spec_from_file_location(
        f"{name}", os.path.join(cluster_dir, "__init__.py"),
        submodule_search_locations=[cluster_dir],
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # parent BEFORE exec — the 1.0.2 loader's order
    spec.loader.exec_module(mod)
    return name


def main(argv):
    rest = list(argv)
    plugins_root = os.path.abspath(rest[0])
    pre_fix = None
    if len(rest) > 1 and rest[1] == "--pre-fix":
        pre_fix = os.path.abspath(rest[2])

    _blind_premise(plugins_root)
    pkg = _load_plugin(plugins_root)

    # The tool modules and the door each resolves through its own surface.
    # heal_tools/orchpad_tools resolve inline (no named seam), so their door
    # is checked through the shared resolver they import.
    pkg_mod = importlib.import_module(pkg)
    dp = importlib.import_module(f"{pkg}.daemon_path")
    checks = [
        ("autodown_tools", "_cli", "autodown_cli"),
        ("node_pause_tools", "_cli", "hscc"),
        ("merge_queue_tools", "_cli", "merge_queue_cli"),
        ("main_status", "_cli", "main_cli"),
        ("heal_tools", None, "heal_breaker"),
        ("orchpad_tools", None, "orchpad_overview"),
    ]
    failures = []
    for tool_mod, seam, door in checks:
        try:
            mod = importlib.import_module(f"{pkg}.{tool_mod}")
            resolved = (getattr(mod, seam)() if seam
                        else dp.daemon_module(door))
            origin = getattr(resolved, "__file__", None) or ""
            # Resolved to the SIBLING copy — not some stray interpreter win.
            expected = os.path.join(plugins_root, "hscc_daemon") + os.sep
            if not os.path.abspath(origin).startswith(expected):
                failures.append(f"{tool_mod}: resolved outside the sibling "
                                f"package copy: {origin!r}")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{tool_mod}: {type(exc).__name__}: {exc}")

    # Non-pollution: the resolver must not leave the plugins root behind.
    if plugins_root in sys.path:
        failures.append(f"sys.path polluted with {plugins_root!r}")

    if failures:
        for f in failures:
            print(f"FAIL {f}")
        raise SystemExit(1)
    print("OK")


if __name__ == "__main__":
    if len(sys.argv) > 3 and sys.argv[2] == "--pre-fix":
        import shutil
        # <name>_pre_fix.py clobbers <name>.py — the file it was derived from.
        stem = os.path.basename(sys.argv[3])
        target = os.path.join(os.path.abspath(sys.argv[1]), "hscc-cluster",
                              stem.replace("_pre_fix", ""))
        shutil.copyfile(sys.argv[3], target)
    main(sys.argv[1:])
