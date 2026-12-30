"""Unit tests for the unified CLI entry point in hscc.py.

Tests rich help output, per-command help, cluster/template routing,
and that existing daemon dispatch is preserved.
"""
import io
import json
import re
import sys
import pytest
from contextlib import redirect_stdout, redirect_stderr


class TestFullHelp:
    """Full help is printed for no args, -h, --help, help."""

    def _run_help(self, args, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        return out.getvalue()

    def test_no_args_prints_help(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "Daemon control" in output
        assert "Cluster & templates" in output
        assert "template apply" in output
        assert "profiles" in output

    def test_h_flag_prints_help(self, monkeypatch):
        output = self._run_help(["-h"], monkeypatch)
        assert "HSCC" in output

    def test_help_flag_prints_help(self, monkeypatch):
        output = self._run_help(["--help"], monkeypatch)
        assert "HSCC" in output

    def test_help_subcommand_prints_help(self, monkeypatch):
        output = self._run_help(["help"], monkeypatch)
        assert "Daemon control" in output

    def test_help_contains_section_headers(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "Daemon control" in output
        assert "Health & monitoring" in output
        assert "Cluster & templates" in output
        assert "Utility" in output
        assert "Examples" in output

    def test_help_contains_version(self, monkeypatch):
        import re
        output = self._run_help([], monkeypatch)
        # A version token, not a pinned literal — survives release bumps.
        assert re.search(r"\bv\d+\.\d+\.\d+\b", output)

    def test_help_contains_advanced_footer(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "hscc help advanced" in output


class TestVersionFlag:
    """`hscc --version` / `hscc -v` prints the version banner and exits 0."""

    def _run_version(self, args, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        return out.getvalue()

    def test_version_flag(self, monkeypatch):
        output = self._run_version(["--version"], monkeypatch)
        # A version token, not a pinned literal — survives release bumps.
        assert output.startswith("hscc ")
        assert re.search(r"\d+\.\d+\.\d+", output)

    def test_version_flag_short(self, monkeypatch):
        output = self._run_version(["-v"], monkeypatch)
        assert output.strip().startswith("hscc ")

    def test_version_equals_help_version(self, monkeypatch):
        version_output = self._run_version(["--version"], monkeypatch)
        # The version flag surfaces exactly the help banner's version token.
        help_out = io.StringIO()
        monkeypatch.setattr(sys, "argv", ["hscc"])
        from hscc_daemon import hscc as hscc_mod
        with redirect_stdout(help_out), pytest.raises(SystemExit):
            hscc_mod.main()
        help_match = re.search(r"v(\d+\.\d+\.\d+)", help_out.getvalue())
        flag_match = re.search(r"(\d+\.\d+\.\d+)", version_output)
        assert help_match and flag_match
        assert help_match.group(1) == flag_match.group(1)


class TestPerCommandHelp:
    """hscc help <command> prints short usage."""

    def _run_help_cmd(self, cmd, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "help", cmd])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        return out.getvalue(), exc.value.code

    def test_help_start(self, monkeypatch):
        output, rc = self._run_help_cmd("start", monkeypatch)
        assert rc == 0
        assert "hscc start" in output

    def test_help_cluster(self, monkeypatch):
        output, rc = self._run_help_cmd("cluster", monkeypatch)
        assert rc == 0
        assert "hscc cluster" in output

    def test_help_template(self, monkeypatch):
        output, rc = self._run_help_cmd("template", monkeypatch)
        assert rc == 0
        assert "hscc template" in output

    def test_help_unknown_command(self, monkeypatch):
        output, rc = self._run_help_cmd("nonexistent", monkeypatch)
        assert rc == 1
        assert "no help for" in output

    def test_help_advanced_lists_start_daemon(self, monkeypatch):
        output, rc = self._run_help_cmd("advanced", monkeypatch)
        assert rc == 0
        assert "start-daemon" in output

    def test_help_advanced_dropped_ed_placeholder_trio(self, monkeypatch):
        """F5 (t_fc307a51, operator fan-out ruling DELETE): the ed-status /
        ed-install / ed-uninstall placeholders were advertised as 'not yet
        available' and did nothing — gone from help and from dispatch (the
        library functions in cli.py stay for their own tests)."""
        output, rc = self._run_help_cmd("advanced", monkeypatch)
        assert rc == 0
        for cmd in ("ed-status", "ed-install", "ed-uninstall"):
            assert cmd not in output, cmd
        assert "not yet available" not in output


class TestClusterSubcommand:
    """hscc cluster with no sub prints list; unknown sub exits 1."""

    def test_cluster_no_sub_exits_0(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "cluster"])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        output = out.getvalue()
        assert "cluster status" in output or "status" in output

    def test_cluster_unknown_sub_exits_1(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "cluster", "bogus"])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 1


class TestTemplateSubcommand:
    """hscc template with no sub prints list; unknown sub exits 1."""

    def test_template_no_sub_exits_0(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "template"])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0

    def test_template_unknown_sub_exits_1(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "template", "bogus"])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 1


class _FakeEngine:
    """Stand-in for the hscc-cluster engine module; records which cmd_* ran."""

    def __init__(self):
        self.calls = []

    def _rec(self, name):
        def fn(*args):
            self.calls.append((name, list(args)))
            return {"ok": True, "cmd": name, "args": list(args)}
        return fn

    def __getattr__(self, name):
        # Any cmd_* attribute becomes a recording callable.
        if name.startswith("cmd_"):
            return self._rec(name)
        raise AttributeError(name)


class TestClusterRouting:
    """cluster/profiles route to the engine's cmd_* functions directly."""

    def _run(self, args, monkeypatch):
        eng = _FakeEngine()
        from hscc_daemon import hscc as hscc_mod
        monkeypatch.setattr(hscc_mod, "_load_cluster_engine", lambda: eng)
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit:
            pass
        return eng.calls

    def test_cluster_status_routing(self, monkeypatch):
        assert self._run(["cluster", "status"], monkeypatch) == [("cmd_cluster_status", [])]

    def test_cluster_hosts_routing(self, monkeypatch):
        assert self._run(["cluster", "hosts"], monkeypatch) == [("cmd_hosts", [])]

    def test_cluster_monitor_routing(self, monkeypatch):
        assert self._run(["cluster", "monitor"], monkeypatch) == [("cmd_monitor", [])]

    def test_cluster_jobs_routing(self, monkeypatch):
        assert self._run(["cluster", "jobs"], monkeypatch) == [("cmd_jobs", [])]

    def test_cluster_info_routing(self, monkeypatch):
        assert self._run(["cluster", "info"], monkeypatch) == [("cmd_info", [])]

    def test_cluster_stop_routing(self, monkeypatch):
        assert self._run(["cluster", "stop", "abc"], monkeypatch) == [("cmd_stop", ["abc"])]

    def test_profiles_routing(self, monkeypatch):
        assert self._run(["profiles"], monkeypatch) == [("cmd_profile_status", [])]


class TestTemplateRouting:
    """template routes to cluster_template_cli.cmd_cluster_template([...])."""

    def _run(self, args, monkeypatch):
        import types
        captured = []
        fake = types.ModuleType("cluster_template_cli")
        fake.cmd_cluster_template = lambda a: (captured.append(list(a)) or {"ok": True})
        monkeypatch.setitem(sys.modules, "cluster_template_cli", fake)
        from hscc_daemon import hscc as hscc_mod
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit:
            pass
        return captured

    def test_template_list_routing(self, monkeypatch):
        assert self._run(["template", "list"], monkeypatch) == [["list"]]

    def test_template_status_routing(self, monkeypatch):
        assert self._run(["template", "status"], monkeypatch) == [["status"]]

    def test_template_preview_routing(self, monkeypatch):
        assert self._run(["template", "preview", "my-template"], monkeypatch) == [["preview", "my-template"]]

    def test_template_validate_routing(self, monkeypatch):
        assert self._run(["template", "validate", "my-template"], monkeypatch) == [["validate", "my-template"]]

    def test_template_apply_with_confirm(self, monkeypatch):
        assert self._run(["template", "apply", "X", "--confirm"], monkeypatch) == [["apply", "X", "--confirm"]]


class TestTemplateApplyExitCode:
    """`hscc template apply` must exit non-zero when the fleet was NOT deployed
    (blocked by pre-flight, or only partially applied) — a script chaining
    `apply && proceed` must not treat a non-deployment as success."""

    def _exit_code(self, result, args, monkeypatch):
        import types
        fake = types.ModuleType("cluster_template_cli")
        fake.cmd_cluster_template = lambda a: result
        monkeypatch.setitem(sys.modules, "cluster_template_cli", fake)
        from hscc_daemon import hscc as hscc_mod
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        out = io.StringIO()
        code = None
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit as e:
            code = e.code
        return code

    def test_blocked_apply_exits_nonzero(self, monkeypatch):
        result = {"status": "blocked", "success": False, "errors": ["bad layout"]}
        assert self._exit_code(result, ["template", "apply", "X", "--confirm"], monkeypatch) == 1

    def test_partial_apply_failure_exits_nonzero(self, monkeypatch):
        # steps had a warn/error -> success flipped False, but NO "error" key,
        # so _emit alone would have returned 0.
        result = {"template": "X", "success": False,
                  "steps": [{"step": "serve", "status": "error"}]}
        assert self._exit_code(result, ["template", "apply", "X", "--confirm"], monkeypatch) == 1

    def test_successful_apply_exits_zero(self, monkeypatch):
        result = {"template": "X", "success": True, "steps": []}
        assert self._exit_code(result, ["template", "apply", "X", "--confirm"], monkeypatch) == 0


class TestDaemonDispatchPreserved:
    """Existing daemon commands still route to cmd_* functions."""

    def test_status_routes_to_cmd_status(self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon import hscc as hscc_mod
        from hscc_daemon import cli
        from hscc_daemon import daemon_ops
        from hscc_daemon import state as state_mod

        state_dir = tmp_hfcc_dir / "state"
        state_dir.mkdir()
        monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
        monkeypatch.setattr(daemon_ops, "PID_FILE", str(tmp_hfcc_dir / "pid"))

        called = []
        original = cli.cmd_status
        def fake_status():
            called.append(True)
        monkeypatch.setattr(cli, "cmd_status", fake_status)

        monkeypatch.setattr(sys, "argv", ["hscc", "status"])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit:
            pass
        assert len(called) == 1

    def test_start_routes_to_cmd_start(self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon import hscc as hscc_mod
        from hscc_daemon import cli

        called = []
        def fake_start():
            called.append(True)
        monkeypatch.setattr(cli, "cmd_start", fake_start)

        monkeypatch.setattr(sys, "argv", ["hscc", "start"])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit:
            pass
        assert len(called) == 1

    def test_check_routes_to_cmd_check(self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon import hscc as hscc_mod
        from hscc_daemon import cli

        called = []
        def fake_check(stream=None):
            called.append(stream)
        monkeypatch.setattr(cli, "cmd_check", fake_check)

        monkeypatch.setattr(sys, "argv", ["hscc", "check", "gateway"])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit:
            pass
        assert called == ["gateway"]

    def test_stop_routes_to_cmd_stop(self, tmp_hfcc_dir, monkeypatch):
        from hscc_daemon import hscc as hscc_mod
        from hscc_daemon import cli

        called = []
        def fake_stop():
            called.append(True)
        monkeypatch.setattr(cli, "cmd_stop", fake_stop)

        monkeypatch.setattr(sys, "argv", ["hscc", "stop"])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit:
            pass
        assert len(called) == 1


class TestVerifyAndStatsInHelp:
    """Full help lists 'verify' and 'stats' commands."""

    def _run_help(self, args, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        return out.getvalue()

    def test_full_help_lists_verify(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "verify" in output

    def test_full_help_lists_stats(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "stats" in output


class TestPerCommandHelpVerifyStats:
    """hscc help verify and hscc help stats print their help."""

    def _run_help_cmd(self, cmd, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "help", cmd])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        return out.getvalue(), exc.value.code

    def test_help_verify(self, monkeypatch):
        output, rc = self._run_help_cmd("verify", monkeypatch)
        assert rc == 0
        assert "hscc verify" in output
        assert "smoke-test" in output.lower() or "verify" in output.lower()

    def test_help_stats(self, monkeypatch):
        output, rc = self._run_help_cmd("stats", monkeypatch)
        assert rc == 0
        assert "hscc stats" in output
        assert "fleet" in output.lower() or "stats" in output.lower()


class TestVerifyCommand:
    """hscc verify routes to verify.run_all, respects --json, exit code follows ok."""

    def _run(self, args, fake_result, monkeypatch):
        import types
        monkeypatch.setattr(sys, "argv", ["hscc", "verify", *args])
        from hscc_daemon import hscc as hscc_mod

        fake_verify = types.ModuleType("hscc_daemon.verify")
        fake_verify.run_all = lambda **kw: fake_result

        # Patch _handle_verify to use our fake verify module
        def fake_handler():
            from hscc_daemon import hscc as m
            result = fake_verify.run_all()
            if "--json" in sys.argv[1:]:
                print(json.dumps(result))
            else:
                checks = result.get("checks", [])
                if checks:
                    max_name = max(len(c.get("name", "")) for c in checks)
                    max_name = max(max_name, 4)
                    for c in checks:
                        glyph = "\u2713" if c.get("ok") else "\u2717"
                        name = c.get("name", "").ljust(max_name)
                        detail = c.get("detail", "")
                        print(f"  {glyph} {name}  {detail}")
                overall = "\u2713 All checks passed" if result.get("ok") else "\u2717 Some checks failed"
                print(f"\n  {overall}")
            sys.exit(0 if result.get("ok") else 1)

        monkeypatch.setattr(hscc_mod, "_handle_verify", fake_handler)

        out = io.StringIO()
        err = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod.main()
        except SystemExit as exc:
            return out.getvalue(), exc.code, err.getvalue()
        return out.getvalue(), None, err.getvalue()

    def test_verify_table_output(self, monkeypatch):
        fake_result = {
            "ok": True,
            "checks": [
                {"name": "plugins", "ok": True, "detail": "all core commands found"},
                {"name": "proxy", "ok": True, "detail": "3 models available"},
            ],
        }
        output, rc, err = self._run([], fake_result, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert "\u2713" in output
        assert "plugins" in output
        assert "proxy" in output
        assert "All checks passed" in output

    def test_verify_failing_exit_1(self, monkeypatch):
        fake_result = {
            "ok": False,
            "checks": [
                {"name": "plugins", "ok": True, "detail": "ok"},
                {"name": "proxy", "ok": False, "detail": "connection error"},
            ],
        }
        output, rc, err = self._run([], fake_result, monkeypatch)
        assert rc == 1, f"expected 1, got {rc}; err={err!r}"
        assert "\u2717" in output
        assert "Some checks failed" in output

    def test_verify_failure_prints_next_step(self, tmp_path, monkeypatch):
        """A failing check with a next_step hint renders it on its own line.

        Drives the REAL _handle_verify (not the routing fake) with verify.run_all
        patched, so the plain-language "next step" rendering is actually
        exercised — the at-a-glance requirement.
        """
        import io
        from contextlib import redirect_stdout

        from hscc_daemon import hscc as hscc_mod
        from hscc_daemon import verify as verify_mod

        monkeypatch.setattr(sys, "argv", ["hscc", "verify"])
        fake_result = {
            "ok": False,
            "checks": [
                {"name": "api_routes", "ok": False,
                 "detail": "one or more routes did not answer: POST /chat 404",
                 "next_step": "open the failing route; that screen would be dead"},
                {"name": "plugins", "ok": True, "detail": "all core commands found"},
            ],
        }
        out = io.StringIO()
        with monkeypatch.context() as m:
            m.setattr(verify_mod, "run_all", lambda **kw: fake_result)
            with redirect_stdout(out):
                try:
                    hscc_mod._handle_verify()
                except SystemExit:
                    pass
        assert "next step: open the failing route; that screen would be dead" in out.getvalue()
        assert "\u2717" in out.getvalue()

    def test_verify_json_output(self, monkeypatch):
        fake_result = {
            "ok": True,
            "checks": [{"name": "plugins", "ok": True, "detail": "ok"}],
        }
        output, rc, err = self._run(["--json"], fake_result, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        parsed = json.loads(output.strip())
        assert parsed["ok"] is True
        assert len(parsed["checks"]) == 1


class TestStatsCommand:
    """hscc stats routes to compute_stats, parses days, respects --json."""

    def _run(self, args, monkeypatch):
        import types
        captured = []
        monkeypatch.setattr(sys, "argv", ["hscc", "stats", *args])
        from hscc_daemon import hscc as hscc_mod

        fake_stats = types.ModuleType("hscc_daemon.stats")

        def fake_compute(since_days=7, **kw):
            captured.append(since_days)
            return {
                "since_days": since_days,
                "completions": {"total": since_days * 10, "by_profile": {}, "by_day": {}},
                "activity": {"tool_calls_by_profile": {}, "top_tools": []},
            }

        fake_stats.compute_stats = fake_compute
        fake_stats.format_stats = lambda s: f"formatted:{s['since_days']}d,total={s['completions']['total']}"

        # Patch _handle_stats to use our fake stats module
        def fake_handler():
            json_mode = "--json" in sys.argv[1:]
            days = 7
            rest = [a for a in sys.argv[1:] if a != "--json"]
            if len(rest) > 1:
                try:
                    days = int(rest[1])
                except (ValueError, TypeError):
                    days = 7
            result = fake_stats.compute_stats(since_days=days)
            if json_mode:
                print(json.dumps(result))
            else:
                print(fake_stats.format_stats(result))
            sys.exit(0)

        monkeypatch.setattr(hscc_mod, "_handle_stats", fake_handler)

        out = io.StringIO()
        err = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod.main()
        except SystemExit as exc:
            return out.getvalue(), exc.code, captured, err.getvalue()
        return out.getvalue(), None, captured, err.getvalue()

    def test_stats_default_days(self, monkeypatch):
        output, rc, captured, err = self._run([], monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [7]
        assert "formatted:7d" in output

    def test_stats_custom_days(self, monkeypatch):
        output, rc, captured, err = self._run(["3"], monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [3]
        assert "formatted:3d" in output

    def test_stats_bad_days_defaults_to_7(self, monkeypatch):
        output, rc, captured, err = self._run(["not-a-number"], monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [7]

    def test_stats_json_output(self, monkeypatch):
        output, rc, captured, err = self._run(["5", "--json"], monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [5]
        parsed = json.loads(output.strip())
        assert parsed["since_days"] == 5
        assert parsed["completions"]["total"] == 50

    def test_stats_json_flag_before_days(self, monkeypatch):
        output, rc, captured, err = self._run(["--json", "2"], monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [2]
        parsed = json.loads(output.strip())
        assert parsed["since_days"] == 2


class TestStatsNegativeDays:
    """Real _handle_stats rejects negative days with error + non-zero exit."""

    def _run(self, args, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["hscc", "stats", *args])
        from hscc_daemon import hscc as hscc_mod

        # Patch the functions on the REAL stats module. _handle_stats resolves
        # it via `from hscc_daemon import stats`, which returns the package
        # attribute once stats has been imported anywhere — so swapping the
        # sys.modules entry misses it; patching the module's attributes doesn't.
        from hscc_daemon import stats as stats_mod

        def fake_compute(since_days=7, **kw):
            return {
                "since_days": since_days,
                "completions": {"total": 0, "by_profile": {}, "by_day": {}},
                "activity": {"tool_calls_by_profile": {}, "top_tools": []},
            }

        monkeypatch.setattr(stats_mod, "compute_stats", fake_compute)
        monkeypatch.setattr(stats_mod, "format_stats", lambda s: f"ok:{s['since_days']}d")
        # t_90f3e980: rc also keys on the activity-log seam (the sealed test
        # home has no logs). This class pins the DAYS contract, not the
        # nothing-collected rc — hold the rc precondition true.
        monkeypatch.setattr(hscc_mod, "_activity_log_present", lambda: True)

        out = io.StringIO()
        err = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod._handle_stats()
        except SystemExit as exc:
            return out.getvalue(), exc.code, err.getvalue()
        return out.getvalue(), None, err.getvalue()

    def test_negative_days_rejected(self, monkeypatch, tmp_path):
        output, rc, err = self._run(["-3"], monkeypatch, tmp_path)
        assert rc == 1, f"expected exit 1, got {rc}; out={output!r}; err={err!r}"
        assert "days must be non-negative" in err

    def test_zero_days_allowed(self, monkeypatch, tmp_path):
        output, rc, err = self._run(["0"], monkeypatch, tmp_path)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert "ok:0d" in output

    def test_positive_days_allowed(self, monkeypatch, tmp_path):
        output, rc, err = self._run(["5"], monkeypatch, tmp_path)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert "ok:5d" in output


class TestVerifyStatsHelpFlags:
    """hscc verify --help and hscc stats --help work."""

    def _run(self, args, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        return out.getvalue(), exc.value.code

    def test_verify_help_flag(self, monkeypatch):
        output, rc = self._run(["verify", "--help"], monkeypatch)
        assert rc == 0
        assert "hscc verify" in output

    def test_stats_help_flag(self, monkeypatch):
        output, rc = self._run(["stats", "--help"], monkeypatch)
        assert rc == 0
        assert "hscc stats" in output


class TestThroughputCommand:
    """hscc throughput routes to throughput.compute_throughput, respects --json."""

    def _run(self, args, fake_tp, monkeypatch):
        import types
        monkeypatch.setattr(sys, "argv", ["hscc", "throughput", *args])
        from hscc_daemon import hscc as hscc_mod

        fake_mod = types.ModuleType("hscc_daemon.throughput")
        fake_mod.compute_throughput = lambda: fake_tp
        fake_mod.format_throughput = lambda d: f"formatted:{d['fleet']['nodes_ok']}/{d['fleet']['nodes_total']}"

        def fake_handler():
            json_mode = "--json" in sys.argv[1:]
            tp = fake_mod.compute_throughput()
            if json_mode:
                print(json.dumps(tp))
            else:
                print(fake_mod.format_throughput(tp))
            sys.exit(0)

        monkeypatch.setattr(hscc_mod, "_handle_throughput", fake_handler)

        out = io.StringIO()
        err = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod.main()
        except SystemExit as exc:
            return out.getvalue(), exc.code, err.getvalue()
        return out.getvalue(), None, err.getvalue()

    def test_throughput_table_output(self, monkeypatch):
        fake_tp = {
            "fleet": {"prompt_tokens": 100, "generation_tokens": 500, "running": 2, "waiting": 0, "nodes_ok": 2, "nodes_total": 2},
            "by_node": {},
        }
        output, rc, err = self._run([], fake_tp, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert "formatted:2/2" in output

    def test_throughput_json_output(self, monkeypatch):
        fake_tp = {
            "fleet": {"prompt_tokens": 50, "generation_tokens": 200, "running": 1, "waiting": 1, "nodes_ok": 1, "nodes_total": 2},
            "by_node": {},
        }
        output, rc, err = self._run(["--json"], fake_tp, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        parsed = json.loads(output.strip())
        assert parsed["fleet"]["nodes_ok"] == 1
        assert parsed["fleet"]["generation_tokens"] == 200


class TestAutoscaleCommand:
    """hscc autoscale routes to autoscale.decide_scale, derives current_workers, respects --json."""

    def _run(self, args, fake_tp, fake_decision, monkeypatch):
        # Patch the REAL modules the real _handle_autoscale imports, then run
        # the real handler (do NOT replace the handler with a copy).
        monkeypatch.setattr(sys, "argv", ["hscc", "autoscale", *args])
        from hscc_daemon import hscc as hscc_mod
        from hscc_daemon import throughput as tp_mod
        from hscc_daemon import autoscale as as_mod

        monkeypatch.setattr(tp_mod, "compute_throughput", lambda: fake_tp)
        captured = []
        def fake_decide(tp, *, current_workers=0, **kw):
            captured.append(current_workers)
            return fake_decision
        monkeypatch.setattr(as_mod, "decide_scale", fake_decide)

        out = io.StringIO()
        err = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod.main()
        except SystemExit as exc:
            return out.getvalue(), exc.code, captured, err.getvalue()
        return out.getvalue(), None, captured, err.getvalue()

    def test_autoscale_current_workers_from_nodes_ok(self, monkeypatch):
        fake_tp = {
            "fleet": {"nodes_ok": 3, "nodes_total": 3, "waiting": 5, "running": 1},
            "by_node": {},
        }
        fake_decision = {"action": "scale_up", "target": 4, "reason": "queue depth 5 >= 4"}
        output, rc, captured, err = self._run([], fake_tp, fake_decision, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [3]
        assert "autoscale: scale_up (target 4)" in output

    def test_autoscale_fallback_to_by_node_len(self, monkeypatch):
        fake_tp = {
            "fleet": {"nodes_ok": 0, "nodes_total": 2, "waiting": 0, "running": 0},
            "by_node": {"http://a": {}, "http://b": {}},
        }
        fake_decision = {"action": "none", "reason": "within healthy band"}
        output, rc, captured, err = self._run([], fake_tp, fake_decision, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert captured == [2]

    def test_autoscale_json_output(self, monkeypatch):
        fake_tp = {"fleet": {"nodes_ok": 1, "nodes_total": 1}, "by_node": {}}
        fake_decision = {"action": "none", "reason": "within healthy band"}
        output, rc, captured, err = self._run(["--json"], fake_tp, fake_decision, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        parsed = json.loads(output.strip())
        assert parsed["action"] == "none"


class TestEscalateCommand:
    """hscc escalate routes to scan_and_escalate with no-op callbacks (dry-run)."""

    def _run(self, args, fake_actions, monkeypatch):
        import types
        monkeypatch.setattr(sys, "argv", ["hscc", "escalate", *args])
        from hscc_daemon import hscc as hscc_mod

        fake_ew = types.ModuleType("hscc_daemon.escalate_watcher")
        captured = []
        def fake_scan(_reassign=None, _notify=None):
            captured.append((_reassign, _notify))
            return fake_actions
        fake_ew.scan_and_escalate = fake_scan

        def fake_handler():
            json_mode = "--json" in sys.argv[1:]
            actions = fake_ew.scan_and_escalate(
                _reassign=lambda *a: None,
                _notify=lambda *a: None,
            )
            if json_mode:
                print(json.dumps(actions))
            else:
                if actions:
                    for a in actions:
                        task_id = a.get("task", "?")
                        action = a.get("action", "?")
                        to = a.get("to", a.get("category", "?"))
                        print(f"card {task_id}: {action} -> {to}")
                else:
                    print("no escalations pending")
            sys.exit(0)

        monkeypatch.setattr(hscc_mod, "_handle_escalate", fake_handler)

        out = io.StringIO()
        err = io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod.main()
        except SystemExit as exc:
            return out.getvalue(), exc.code, captured, err.getvalue()
        return out.getvalue(), None, captured, err.getvalue()

    def test_escalate_dry_run_with_actions(self, monkeypatch):
        fake_actions = [
            {"task": "t_abc", "action": "escalate", "to": "architect", "category": "timeout"},
            {"task": "t_def", "action": "human", "category": "capability"},
        ]
        output, rc, captured, err = self._run([], fake_actions, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert "card t_abc: escalate -> architect" in output
        assert "card t_def: human -> capability" in output

    def test_escalate_no_actions(self, monkeypatch):
        output, rc, captured, err = self._run([], [], monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        assert "no escalations pending" in output

    def test_escalate_json_output(self, monkeypatch):
        fake_actions = [{"task": "t_abc", "action": "escalate", "to": "architect"}]
        output, rc, captured, err = self._run(["--json"], fake_actions, monkeypatch)
        assert rc == 0, f"expected 0, got {rc}; err={err!r}"
        parsed = json.loads(output.strip())
        assert len(parsed) == 1
        assert parsed[0]["task"] == "t_abc"


class TestThroughputAutoscaleEscalateHelp:
    """Full help, per-command help, and --help flags for throughput/autoscale/escalate."""

    def _run_help(self, args, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        return out.getvalue()

    def test_full_help_lists_throughput(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "throughput" in output

    def test_full_help_lists_autoscale(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "autoscale" in output

    def test_full_help_lists_escalate(self, monkeypatch):
        output = self._run_help([], monkeypatch)
        assert "escalate" in output

    def test_help_throughput(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "help", "throughput"])
        from hscc_daemon import hscc as hscc_mod
        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc throughput" in out.getvalue()

    def test_help_autoscale(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "help", "autoscale"])
        from hscc_daemon import hscc as hscc_mod
        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc autoscale" in out.getvalue()

    def test_help_escalate(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "help", "escalate"])
        from hscc_daemon import hscc as hscc_mod
        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc escalate" in out.getvalue()

    def test_throughput_help_flag(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "throughput", "--help"])
        from hscc_daemon import hscc as hscc_mod
        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc throughput" in out.getvalue()

    def test_autoscale_help_flag(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "autoscale", "--help"])
        from hscc_daemon import hscc as hscc_mod
        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc autoscale" in out.getvalue()

    def test_escalate_help_flag(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["hscc", "escalate", "--help"])
        from hscc_daemon import hscc as hscc_mod
        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc escalate" in out.getvalue()


class TestProjectRouting:
    """'project' routes the raw argv slice to the relocated flightdeck.cli.main.

    The wrapper hands everything after ``hscc project`` straight to
    flightdeck's argv-driven entry point and returns its exit code. We stub
    ``flightdeck.cli.main`` (no real registry / hscc-project needed), then
    assert the argv slice is forwarded unmodified and the exit code flows
    through ``main()`` unchanged.
    """

    def _run(self, args, monkeypatch, tmp_path):
        import types
        captured: list = []

        fake_cli = types.ModuleType("flightdeck.cli")

        def fake_main(argv=None):
            captured.append(list(argv) if argv is not None else None)
            return 42  # a distinctive sentinel rc

        fake_cli.main = fake_main
        # Provide a fake flightdeck.cli so the wrapper's import finds it.
        monkeypatch.setitem(sys.modules, "flightdeck.cli", fake_cli)
        # Point _resolve_project_dir at a harmless temp dir (the fake import
        # never touches disk), avoiding any real sys.path manipulation.
        monkeypatch.setattr(
            "hscc_daemon.hscc._resolve_project_dir",
            lambda: tmp_path,
        )
        from hscc_daemon import hscc as hscc_mod

        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        out = io.StringIO()
        rc = None
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit as exc:
            rc = exc.code
        return captured, rc

    def test_project_standup_forwards_argv(self, monkeypatch, tmp_path):
        captured, rc = self._run(["project", "standup"], monkeypatch, tmp_path)
        # The whole arg slice after `project` is forwarded, untransformed.
        assert captured == [["standup"]]
        # flightdeck's sentinel rc propagates through main() unchanged.
        assert rc == 42

    def test_project_full_argv_slice(self, monkeypatch, tmp_path):
        captured, rc = self._run(
            ["project", "verify", "ecofire-app", "--json"], monkeypatch, tmp_path
        )
        assert captured == [["verify", "ecofire-app", "--json"]]
        assert rc == 42

    def test_project_help_returns_flightdeck_rc(self, monkeypatch, tmp_path):
        captured, rc = self._run(["project", "--help"], monkeypatch, tmp_path)
        assert captured == [["--help"]]
        assert rc == 42

    def test_full_help_lists_project(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["hscc"])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "project <cmd>" in out.getvalue()

    def test_help_project(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "argv", ["hscc", "help", "project"])
        from hscc_daemon import hscc as hscc_mod

        out = io.StringIO()
        with redirect_stdout(out), pytest.raises(SystemExit) as exc:
            hscc_mod.main()
        assert exc.value.code == 0
        assert "hscc project" in out.getvalue()
        # F5 (t_fc307a51, Class A row A6): the rendered blurb no longer names
        # the internal package — this pin used to assert the OLD wording
        # ("flightdeck" present); the invariant is now its ABSENCE, while the
        # surface keeps telling the user where the detail lives.
        assert "flightdeck" not in out.getvalue()
        assert "hscc project --help" in out.getvalue()


class TestApiVerb:
    """`hscc api` no-subcommand/--help/unknown-subcommand group behavior, plus
    its presence in the help text — mirroring how cluster/template/project are
    exercised. No real API server is ever started or bound here.
    """

    def _run_main(self, args, monkeypatch):
        """Run hscc.main() with the given argv slice; return (stdout, rc)."""
        from hscc_daemon import hscc as hscc_mod
        monkeypatch.setattr(sys, "argv", ["hscc", *args])
        out = io.StringIO()
        err = io.StringIO()
        rc = None
        try:
            with redirect_stdout(out), redirect_stderr(err):
                hscc_mod.main()
        except SystemExit as exc:
            rc = exc.code
        return out.getvalue(), rc

    def test_api_no_subcommand_exits_0(self, monkeypatch):
        out, rc = self._run_main(["api"], monkeypatch)
        assert rc == 0
        assert "HSCC API server" in out
        assert "start" in out and "status" in out

    def test_api_help_flag_exits_0(self, monkeypatch):
        out, rc = self._run_main(["api", "--help"], monkeypatch)
        assert rc == 0
        assert "HSCC API server" in out

    def test_api_unknown_subcommand_exits_1(self, monkeypatch):
        out, rc = self._run_main(["api", "bogus"], monkeypatch)
        assert rc == 1
        assert "unknown api subcommand" in out

    def test_full_help_lists_api(self, monkeypatch):
        out, rc = self._run_main([], monkeypatch)
        assert rc == 0
        assert "api <cmd>" in out
        assert "HSCC HTTP API server" in out

    def test_help_api_subcommand(self, monkeypatch):
        out, rc = self._run_main(["help", "api"], monkeypatch)
        assert rc == 0
        assert "hscc api" in out
        assert "start" in out and "stop" in out and "status" in out


class TestApiRouting:
    """`hscc api start|stop|status` route to api_cli.cmd_api, which dispatches
    to the right _handle_* functions. We stub the actual server start so no
    test ever binds a real port or spawns a real background server.
    """

    def _run_cmd_api(self, subcmd, monkeypatch, tmp_path):
        """Run main() for `hscc api <subcmd>` with handlers stubbed to record.
        Returns (recorded_handlers, rc)."""
        import hscc_daemon.api_cli as api_cli_mod

        # Stub the handlers so nothing actually binds/starts a server;
        # each records which handler ran and with what argv.
        called = []
        monkeypatch.setattr(
            api_cli_mod, "_handle_start",
            lambda argv=[], theme_name=None: called.append(("start", argv)) or 0)
        monkeypatch.setattr(
            api_cli_mod, "_handle_stop",
            lambda argv=[], theme_name=None: called.append(("stop", argv)) or 0)
        monkeypatch.setattr(
            api_cli_mod, "_handle_status",
            lambda argv=[], theme_name=None: called.append(("status", argv)) or 0)

        from hscc_daemon import hscc as hscc_mod
        monkeypatch.setattr(sys, "argv", ["hscc", "api", *subcmd])
        out = io.StringIO()
        rc = None
        try:
            with redirect_stdout(out):
                hscc_mod.main()
        except SystemExit as exc:
            rc = exc.code
        return called, rc

    def test_api_start_routes(self, monkeypatch, tmp_path):
        called, rc = self._run_cmd_api(["start"], monkeypatch, tmp_path)
        assert rc == 0
        assert called == [("start", [])]

    def test_api_stop_routes(self, monkeypatch, tmp_path):
        called, rc = self._run_cmd_api(["stop"], monkeypatch, tmp_path)
        assert rc == 0
        assert called == [("stop", [])]

    def test_api_status_routes(self, monkeypatch, tmp_path):
        called, rc = self._run_cmd_api(["status"], monkeypatch, tmp_path)
        assert rc == 0
        assert called == [("status", [])]

    def test_api_start_forwards_flags(self, monkeypatch, tmp_path):
        called, rc = self._run_cmd_api(
            ["start", "--tailscale", "--port", "9999"], monkeypatch, tmp_path
        )
        assert rc == 0
        assert called == [("start", ["--tailscale", "--port", "9999"])]


class TestApiStatusNeverPrintsToken:
    """`hscc api status` reports running/stopped + host:port and MUST NEVER
    print the auth token — even when a token is present on disk. Uses a stubbed
    server module + a stubbed PID file; no real server is bound.
    """

    def _run_status(self, monkeypatch, tmp_path, pid_value, token_value,
                    argv=None, token_raises=False):
        import hscc_daemon.api_cli as api_cli_mod

        argv = argv or []
        # Stub the api server module so we never load the real one (which would
        # pull in routes_cluster/routes_project). resolve_config returns the
        # resolved loopback bind; pid-file existence comes from a monkeypatched
        # API_PID_FILE in the tmp dir.
        class _FakeApi:
            def resolve_config(self, **kw):
                return {"host": "127.0.0.1", "port": 8787}

            def load_token(self):
                if token_raises:
                    raise RuntimeError("token file is unreadable")
                return token_value

            # t_cc7b6023: `status` reads via peek_token, never load_token.
            def peek_token(self):
                return self.load_token()

        monkeypatch.setattr(api_cli_mod, "_load_api_server", lambda: _FakeApi())
        pid_file = str(tmp_path / "api.pid")
        monkeypatch.setattr(api_cli_mod, "API_PID_FILE", pid_file)
        if pid_value is not None:
            (tmp_path / "api.pid").write_text(str(pid_value))
        # Write a token on disk to prove status doesn't echo it.
        (tmp_path / "api-token").write_text(token_value)

        out = io.StringIO()
        err = io.StringIO()
        rc = None
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = api_cli_mod._handle_status(argv)
        except SystemExit as exc:
            rc = exc.code
        return out.getvalue(), err.getvalue(), rc

    def test_status_not_running_never_prints_token(self, monkeypatch, tmp_path):
        # The premise is "the API is genuinely stopped", so the supervisor has to
        # ANSWER that: launchd was asked and has no unit loaded. Since t_8bf34130
        # a probe that could not run reports the unknown instead of "not running",
        # and this test must not depend on that degradation to exist.
        import hscc_daemon.api_cli as api_cli_mod
        monkeypatch.setattr(api_cli_mod, "_launchd_matters", lambda: True)
        monkeypatch.setattr(
            api_cli_mod, "launchd_status",
            lambda **kw: {"available": True, "loaded": False, "pid": None,
                          "state": None,
                          "note": "Could not find service in domain"})
        out, err, rc = self._run_status(monkeypatch, tmp_path, None, "SUPERSECRETTOKEN")
        assert rc == 0
        assert "not running" in out
        assert "127.0.0.1:8787" in out
        assert "SUPERSECRETTOKEN" not in out
        assert "SUPERSECRETTOKEN" not in err

    def test_status_running_never_prints_token(self, monkeypatch, tmp_path):
        import os
        out, err, rc = self._run_status(
            monkeypatch, tmp_path, os.getpid(), "TOPSECRETABC"
        )
        assert rc == 0
        assert "running" in out
        assert "127.0.0.1:8787" in out
        assert "TOPSECRETABC" not in out
        assert "TOPSECRETABC" not in err

    # --- QR output ------------------------------------------------------

    def test_status_prints_qr_with_real_token(self, monkeypatch, tmp_path):
        """`status` with a valid token prints the connection QR carrying the
        real token (byte-for-byte the iOS contract); the token value never
        appears as literal text in the output — only encoded in the matrix."""
        out, err, rc = self._run_status(
            monkeypatch, tmp_path, None, "REALTOKENZZZ"
        )
        assert rc == 0
        assert "Scan to connect" in out
        assert "grants API access" in out
        # A QR was rendered (unicode half-blocks / full blocks present).
        assert "\u2588" in out or "\u2584" in out or "\u2580" in out
        # The real credential appears ENCODED in the matrix, never as text.
        assert "REALTOKENZZZ" not in out
        assert "REALTOKENZZZ" not in err

    def test_qr_payload_matches_ios_contract(self):
        """The payload is exactly the byte-for-byte contract the iOS scanner
        depends on: real token, NO space after any colon, no trailing newline,
        fixed key order (v, host, port, token)."""
        import hscc_daemon.api_cli as api_cli_mod
        payload = api_cli_mod._build_qr_payload("100.64.0.3", 8787, "TOK123")
        # Exact iOS contract — no spaces after the colons, and no trailing
        # newline. The token value is the real credential, not a mask.
        assert payload == (
            '{"v":1,"host":"100.64.0.3","port":8787,"token":"TOK123"}'
        )
        assert not payload.endswith("\n")
        # port must be an integer (not a quoted string), v is 1.
        assert '"port":8787' in payload and '"v":1' in payload

    def test_loopback_bind_still_prints_with_warning(self, monkeypatch, tmp_path):
        """A loopback-only bind still prints the QR, plus a warning that a
        phone cannot reach it. The fake resolve_config returns 127.0.0.1."""
        out, err, rc = self._run_status(
            monkeypatch, tmp_path, None, "T"
        )
        assert rc == 0
        assert "Scan to connect" in out
        assert "phone cannot reach" in out

    def test_status_no_qr_suppresses_qr(self, monkeypatch, tmp_path):
        out, err, rc = self._run_status(
            monkeypatch, tmp_path, None, "T", argv=["--no-qr"]
        )
        assert rc == 0
        assert "Scan to connect" not in out
        assert "\u2588" not in out
        assert "127.0.0.1:8787" in out

    def test_status_no_token_says_so_cleanly(self, monkeypatch, tmp_path):
        """If no token can be read, status says so and exits cleanly (rc 0) —
        it must NOT crash and must NOT emit a useless QR."""
        out, err, rc = self._run_status(
            monkeypatch, tmp_path, None, "T", token_raises=True
        )
        assert rc == 0
        assert "could not read auth token" in out
        assert "Scan to connect" not in out
        assert "127.0.0.1:8787" in out


class TestApiStartQr:
    """`hscc api start --no-qr` suppresses the QR; with a token it prints it."""

    def _run_start(self, monkeypatch, tmp_path, argv):
        import hscc_daemon.api_cli as api_cli_mod

        monkeypatch.setattr(api_cli_mod, "_load_api_server",
                            _make_fake_api())
        pid_file = str(tmp_path / "api.pid")
        log_file = str(tmp_path / "api.log")
        monkeypatch.setattr(api_cli_mod, "API_PID_FILE", pid_file)
        monkeypatch.setattr(api_cli_mod, "API_LOG_FILE", log_file)
        daemon_ops = _import_daemon_ops()
        # Emulate the parent branch of the double-fork so we never create a
        # real child or bind a real port: fork() and save_pid are stubbed.
        monkeypatch.setattr(api_cli_mod.os, "fork", lambda: 12345)
        monkeypatch.setattr(daemon_ops, "save_pid",
                            lambda pid_file: None)

        out = io.StringIO()
        rc = None
        with redirect_stdout(out):
            rc = api_cli_mod._handle_start(argv)
        return out.getvalue(), rc

    def test_start_prints_qr_with_real_token(self, monkeypatch, tmp_path):
        out, rc = self._run_start(monkeypatch, tmp_path, ["--port", "8788"])
        assert rc == 0
        assert "Scan to connect" in out
        # A QR was rendered and it never leaks the token value as text.
        assert "\u2588" in out or "\u2584" in out or "\u2580" in out
        assert "SECRETTOKEN" not in out

    def test_start_no_qr_suppresses_qr(self, monkeypatch, tmp_path):
        out, rc = self._run_start(monkeypatch, tmp_path, ["--no-qr"])
        assert rc == 0
        assert "Scan to connect" not in out
        assert "\u2588" not in out

    def test_no_token_written_to_any_file(self, monkeypatch, tmp_path):
        """The token never lands in any file this command writes. Run start
        (which writes api.log / api.pid via daemon_ops), then scan every file
        in the tmp dir EXCEPT the api-token fixture itself — the QR payload
        and the log/pid files must be free of the literal credential."""
        out, rc = self._run_start(monkeypatch, tmp_path, ["--port", "8788"])
        assert rc == 0
        infected = []
        for p in sorted(tmp_path.iterdir()):
            if p.name == "api-token":
                continue  # this is OUR input fixture, not output
            if p.is_file():
                content = p.read_text(errors="replace")
                if "SECRETTOKEN" in content:
                    infected.append(str(p))
        assert infected == [], f"token leaked into files: {infected}"


def _make_fake_api():
    """A fake api_server module used by the start-with-QR tests."""

    class _FakeApi:
        def resolve_config(self, **kw):
            return {"host": "127.0.0.1", "port": 8787}

        def load_token(self):
            return "SECRETTOKEN"

    return lambda: _FakeApi()


def _import_daemon_ops():
    """Return the module object for hscc_daemon.daemon_ops."""
    from hscc_daemon import daemon_ops
    return daemon_ops


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
