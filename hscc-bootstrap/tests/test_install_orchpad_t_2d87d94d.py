"""Installer for orchpad on orchestrator profiles (card t_2d87d94d).

The installer has two jobs and one boundary:

* install the pinned package into the Hermes venv (once, not once per run);
* run orchpad's ``orchpad-hermes`` plugin installer on the main orchestrator
  and every ``<project>-orch`` home, and nowhere else.

Everything here runs against a tmp HERMES_HOME with injected runners. No test
imports orchpad itself (it may not be installed in the test interpreter) and no
test reaches the network, the operator's ``~/.hermes`` or the fleet.
"""

import json
import subprocess
import sys

import yaml

import install_orchpad as io


def _cp(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)


def _profile(home, name):
    path = home / "profiles" / name
    path.mkdir(parents=True)
    return path


def _config(home, name, cfg):
    path = home / "profiles" / name / "config.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _enabled(home, name):
    doc = yaml.safe_load(
        (home / "profiles" / name / "config.yaml").read_text(encoding="utf-8"))
    return (doc.get("plugins") or {}).get("enabled")


def _plugin(home, name):
    target = home / "profiles" / name / "plugins" / "orchpad"
    target.mkdir(parents=True)
    for filename in io.PLUGIN_FILES:
        (target / filename).write_text("payload\n", encoding="utf-8")
    return target


class FakeVenv:
    """A venv whose orchpad version changes only when pip "installs" it."""

    def __init__(self, version=None):
        self.version = version
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if "-I" in argv:
            if self.version:
                return _cp(argv, 0, self.version + "\n")
            return _cp(argv, 1, "", "No module named orchpad")
        if "pip" in argv:
            self.version = io.PIN_VERSION
            return _cp(argv)
        raise AssertionError(f"unexpected command: {argv!r}")


def _plugin_runner(calls):
    """Stand-in for ``orchpad-hermes``: writes only missing files, like it."""

    def run(argv):
        calls.append(list(argv))
        home = argv[argv.index("--hermes-home") + 1]
        name = argv[argv.index("--profile") + 1]
        from pathlib import Path
        target = Path(home) / "profiles" / name / "plugins" / "orchpad"
        target.mkdir(parents=True, exist_ok=True)
        written = []
        for filename in io.PLUGIN_FILES:
            dest = target / filename
            if not dest.exists():
                dest.write_text("payload\n", encoding="utf-8")
                written.append(filename)
        return _cp(argv, 0, json.dumps({"written": written}))

    return run


def test_the_pin_is_a_tag_and_comes_from_orchpads_own_repo():
    assert io.PIN.startswith("orchpad @ git+https://github.com/pom11/orchpad@")
    assert io.PIN.endswith("@v" + io.PIN_VERSION)
    assert "/main" not in io.PIN and "/master" not in io.PIN


def test_only_the_main_and_project_orchestrators_get_the_plugin(tmp_path):
    home = tmp_path / ".hermes"
    for name in ("general", "demo-orch", "web-orch", "coder", "reviewer"):
        _profile(home, name)

    venv = FakeVenv()
    calls = []
    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=_plugin_runner(calls))

    assert report["ok"] is True
    assert [entry["profile"] for entry in report["profiles"]] == [
        "general", "demo-orch", "web-orch"]
    installed = {argv[argv.index("--profile") + 1] for argv in calls}
    assert installed == {"general", "demo-orch", "web-orch"}
    for worker in ("coder", "reviewer"):
        assert not (home / "profiles" / worker / "plugins").exists()


def test_a_second_apply_changes_nothing_and_hits_the_network_once(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _profile(home, "demo-orch")

    venv = FakeVenv()
    calls = []
    installer = _plugin_runner(calls)

    first = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                      run=venv, installer_run=installer)
    assert first["action"] == "installed"
    assert first["package"]["status"] == "installed"
    assert [e["status"] for e in first["profiles"]] == ["installed", "installed"]
    pip_calls = [c for c in venv.calls if "pip" in c]
    assert len(pip_calls) == 1

    second = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=installer)
    assert second["action"] == "verified"
    assert second["package"]["status"] == "present"
    assert [e["status"] for e in second["profiles"]] == ["verified", "verified"]
    assert all(e["written"] == [] for e in second["profiles"])
    assert len([c for c in venv.calls if "pip" in c]) == 1


def test_apply_enables_orchpad_in_each_orchestrator_profiles_own_config(tmp_path):
    home = tmp_path / ".hermes"
    for name in ("general", "demo-orch", "coder", "reviewer"):
        _profile(home, name)
    _config(home, "general", {
        "model": {"default": "orchestrator-model"},
        "plugins": {"enabled": ["hscc-cluster", "video_gen/openai_compat"],
                    "entries": {"video_gen/openai_compat": {"llm": {}}}},
    })
    _config(home, "demo-orch", {"toolsets": ["hermes-cli"]})  # no plugins key
    _config(home, "coder", {"plugins": {"enabled": ["hscc-cluster"]}})
    _config(home, "reviewer", {"plugins": {"enabled": []}})
    root = home / "config.yaml"
    root.write_text(yaml.safe_dump(
        {"plugins": {"enabled": ["hscc-cluster", "hscc-commands",
                                  "sparkrun-hermes"]}}, sort_keys=False),
        encoding="utf-8")
    root_before = root.read_text(encoding="utf-8")
    worker_before = (home / "profiles" / "coder" / "config.yaml").read_text(
        encoding="utf-8")

    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=FakeVenv(), installer_run=_plugin_runner([]))

    assert report["ok"] is True
    assert _enabled(home, "general") == [
        "hscc-cluster", "video_gen/openai_compat", "orchpad"]
    assert _enabled(home, "demo-orch") == ["orchpad"]
    assert _enabled(home, "coder") == ["hscc-cluster"]
    assert _enabled(home, "reviewer") == []
    general = yaml.safe_load(
        (home / "profiles" / "general" / "config.yaml").read_text(
            encoding="utf-8"))
    assert general["plugins"]["entries"] == {
        "video_gen/openai_compat": {"llm": {}}}
    assert root.read_text(encoding="utf-8") == root_before
    assert (home / "profiles" / "coder" / "config.yaml").read_text(
        encoding="utf-8") == worker_before
    by_name = {e["profile"]: e for e in report["profiles"]}
    assert by_name["general"]["enabled"] is True
    assert by_name["general"]["enabled_added"] == ["orchpad"]
    assert by_name["demo-orch"]["enabled_added"] == ["orchpad"]


def test_enabling_is_idempotent_and_keeps_entry_order(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _profile(home, "demo-orch")
    _config(home, "general", {"plugins": {"enabled": ["b-third", "a-first"]}})
    _config(home, "demo-orch", {"plugins": {"enabled": []}})

    venv = FakeVenv()
    installer = _plugin_runner([])
    io.ensure(home, "/venv/bin/python", apply=True, main="general",
              run=venv, installer_run=installer)

    general = home / "profiles" / "general" / "config.yaml"
    orch = home / "profiles" / "demo-orch" / "config.yaml"
    assert _enabled(home, "general") == ["b-third", "a-first", "orchpad"]
    before = {p: (p.read_text(encoding="utf-8"), p.stat().st_mtime_ns)
              for p in (general, orch)}
    backups = {p: len(list(p.parent.glob("config.yaml.bak-*")))
               for p in (general, orch)}

    second = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=installer)

    assert second["action"] == "verified"
    for path, (text, mtime) in before.items():
        assert path.read_text(encoding="utf-8") == text
        assert path.stat().st_mtime_ns == mtime
        assert len(list(path.parent.glob("config.yaml.bak-*"))) == backups[path]
    assert all(e["enabled"] is True for e in second["profiles"])
    assert all("enabled_added" not in e for e in second["profiles"])


def test_report_mode_shows_files_that_are_not_enabled_and_writes_nothing(
        tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _plugin(home, "general")
    config = _config(home, "general",
                     {"plugins": {"enabled": ["hscc-cluster"]}})
    before = config.read_text(encoding="utf-8")

    report = io.ensure(home, "/venv/bin/python", apply=False, main="general",
                       run=FakeVenv(version=io.PIN_VERSION),
                       installer_run=_plugin_runner([]))

    assert report["profiles"][0]["status"] == "present"
    assert report["profiles"][0]["enabled"] is False
    assert config.read_text(encoding="utf-8") == before


def test_report_mode_installs_nothing_and_names_the_missing_profiles(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _profile(home, "demo-orch")
    _plugin(home, "general")

    venv = FakeVenv(version=io.PIN_VERSION)
    calls = []
    report = io.ensure(home, "/venv/bin/python", apply=False, main="general",
                       run=venv, installer_run=_plugin_runner(calls))

    assert report["ok"] is True and report["action"] == "reported"
    assert calls == []
    assert {e["profile"]: e["status"] for e in report["profiles"]} == {
        "general": "present", "demo-orch": "missing"}


def test_report_mode_still_sees_a_plugin_without_the_package(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _plugin(home, "general")

    report = io.ensure(home, "/venv/bin/python", apply=False, main="general",
                       run=FakeVenv(version=None),
                       installer_run=lambda argv: _cp(argv))

    assert report["package"]["status"] == "missing"
    assert report["profiles"][0]["status"] == "present"


def test_a_failed_package_install_is_reported_not_hidden(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")

    class Broken(FakeVenv):
        def __call__(self, argv):
            self.calls.append(list(argv))
            if "-I" in argv:
                return _cp(argv, 1, "", "No module named orchpad")
            return _cp(argv, 1, "", "network unreachable")

    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=Broken(), installer_run=lambda argv: _cp(argv))

    assert report["ok"] is False and report["action"] == "failed"
    assert report["package"]["status"] == "failed"
    assert "network unreachable" in report["package"]["error"]
    assert report["profiles"][0]["status"] == "unknown"


def test_a_failed_plugin_install_names_the_profile(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _profile(home, "demo-orch")

    def install(argv):
        if argv[argv.index("--profile") + 1] == "demo-orch":
            return _cp(argv, 1, "", "disk full")
        return _cp(argv, 0, json.dumps({"written": []}))

    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=FakeVenv(version=io.PIN_VERSION),
                       installer_run=install)

    assert report["ok"] is False and report["action"] == "failed"
    by_name = {e["profile"]: e for e in report["profiles"]}
    assert by_name["demo-orch"]["status"] == "failed"
    assert "disk full" in by_name["demo-orch"]["error"]
    # general had no config.yaml in this fixture: the shared enable step seeds
    # the new-home tier + orchpad, so this run counts as a change, not "verified".
    assert by_name["general"]["status"] == "installed"


def test_the_installer_prefers_the_venv_console_script(tmp_path):
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    python = venv_bin / "python"
    python.write_text("")
    script = venv_bin / "orchpad-hermes"
    script.write_text("")

    cmd = io.installer_cmd(python, tmp_path / "home", "demo-orch")
    assert cmd[0] == str(script)
    assert cmd[-1] == "--json"
    assert cmd[cmd.index("--profile") + 1] == "demo-orch"

    script.unlink()
    fallback = io.installer_cmd(python, tmp_path / "home", "demo-orch")
    assert fallback[:3] == [str(python), "-m", "orchpad.hermes_plugin.cli"]


# ── the single-profile repair path every provisioning door shares ───────────

def test_ensure_profile_installs_and_enables_one_orchestrator(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "demo-orch")

    venv = FakeVenv()
    calls = []
    status = io.ensure_profile(home, "demo-orch", "/venv/bin/python",
                               apply=True, main="general", run=venv,
                               installer_run=_plugin_runner(calls))

    assert status == "enabled"
    assert io.plugin_present(home / "profiles" / "demo-orch")
    assert "orchpad" in (_enabled(home, "demo-orch") or [])
    assert calls[0][calls[0].index("--profile") + 1] == "demo-orch"
    assert len([c for c in venv.calls if "pip" in c]) == 1


def test_ensure_profile_is_idempotent(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "demo-orch")
    venv, calls = FakeVenv(), []
    installer = _plugin_runner(calls)

    first = io.ensure_profile(home, "demo-orch", "/venv/bin/python",
                              apply=True, main="general", run=venv,
                              installer_run=installer)
    config = home / "profiles" / "demo-orch" / "config.yaml"
    before = (config.read_text(encoding="utf-8"), config.stat().st_mtime_ns)

    second = io.ensure_profile(home, "demo-orch", "/venv/bin/python",
                               apply=True, main="general", run=venv,
                               installer_run=installer)

    assert (first, second) == ("enabled", "already")
    assert (config.read_text(encoding="utf-8"),
            config.stat().st_mtime_ns) == before
    assert len([c for c in venv.calls if "pip" in c]) == 1


def test_ensure_profile_refuses_worker_and_reviewer_homes(tmp_path):
    home = tmp_path / ".hermes"
    for name in ("coder", "reviewer"):
        _profile(home, name)

    for name in ("coder", "reviewer"):
        status = io.ensure_profile(home, name, "/venv/bin/python",
                                   apply=True, main="general",
                                   run=FakeVenv(),
                                   installer_run=_plugin_runner([]))
        assert status.startswith("failed:"), status
        assert "not an orchestrator profile" in status
        assert not (home / "profiles" / name / "plugins").exists()
        assert not (home / "profiles" / name / "config.yaml").exists()


def test_ensure_profile_failure_is_a_token_never_an_exception(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "demo-orch")

    def install(argv):
        return _cp(argv, 1, "", "disk full")

    status = io.ensure_profile(home, "demo-orch", "/venv/bin/python",
                               apply=True, main="general",
                               run=FakeVenv(version=io.PIN_VERSION),
                               installer_run=install)

    assert status.startswith("failed:")
    assert "disk full" in status


def test_ensure_profile_without_a_hermes_venv_names_the_fix(tmp_path,
                                                           monkeypatch):
    home = tmp_path / ".hermes"
    _profile(home, "demo-orch")
    monkeypatch.delenv("HSCC_HERMES_PYTHON", raising=False)

    status = io.ensure_profile(home, "demo-orch", apply=True, main="general")

    assert status.startswith("failed:")
    assert "no Hermes venv python" in status
    assert "HSCC_HERMES_PYTHON" in status


def test_ensure_profile_does_not_claim_enabled_without_the_config_entry(
        tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "demo-orch")
    (home / "profiles" / "demo-orch" / "config.yaml").write_text(
        "plugins: [unterminated\n", encoding="utf-8")

    status = io.ensure_profile(home, "demo-orch", "/venv/bin/python",
                               apply=True, main="general",
                               run=FakeVenv(),
                               installer_run=_plugin_runner([]))

    assert status.startswith("failed:")
    assert "does not name it" in status


def test_the_main_name_comes_from_the_one_resolver(tmp_path, monkeypatch):
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    (hscc / "main-orchestrator.json").write_text(
        json.dumps({"name": "ops"}), encoding="utf-8")
    monkeypatch.delenv("MAIN_ORCH_NAME", raising=False)

    assert io.main_name(hscc_dir=str(hscc)) == "ops"


# --- a user may have installed orchpad BEFORE hscc: never break that install --

class UserVenv(FakeVenv):
    """FakeVenv that answers the JSON probe, with a local (editable) flag."""

    def __init__(self, version=None, local=False):
        super().__init__(version)
        self.local = local

    def __call__(self, argv):
        if "-I" in argv and self.version:
            self.calls.append(list(argv))
            return _cp(argv, 0, json.dumps(
                {"version": self.version, "local": self.local}) + "\n")
        return super().__call__(argv)


def _pip_calls(venv):
    return [c for c in venv.calls if "pip" in c]


def test_a_newer_user_install_is_never_downgraded(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    venv = UserVenv(version="9.1.0")
    calls = []
    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=_plugin_runner(calls))
    assert report["ok"] is True
    assert report["package"]["status"] == "present"
    assert report["package"]["found"] == "9.1.0"
    assert "newer" in report["package"]["note"]
    assert _pip_calls(venv) == []
    assert [e["status"] for e in report["profiles"]] == ["installed"]
    assert "orchpad" in _enabled(home, "general")


def test_a_local_or_editable_user_install_is_left_alone(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    venv = UserVenv(version="0.1.0", local=True)  # older, but the user's checkout
    calls = []
    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=_plugin_runner(calls))
    assert report["ok"] is True
    assert report["package"]["status"] == "user-managed"
    assert _pip_calls(venv) == []
    assert venv.version == "0.1.0"
    assert report["profiles"][0]["status"] == "installed"


def test_an_older_regular_install_is_upgraded_to_the_pin(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    venv = UserVenv(version="0.1.0")
    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=_plugin_runner([]))
    assert report["package"]["status"] == "installed"
    assert len(_pip_calls(venv)) == 1
    assert venv.version == io.PIN_VERSION


def test_existing_enabled_plugins_survive_the_enable_step(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _config(home, "general", {"plugins": {"enabled": ["mine", "orchpad-x"]},
                              "model": "keep"})
    io.ensure(home, "/venv/bin/python", apply=True, main="general",
              run=UserVenv(version=io.PIN_VERSION),
              installer_run=_plugin_runner([]))
    assert _enabled(home, "general") == ["mine", "orchpad-x", "orchpad"]


def test_no_package_never_installs_and_skips_cleanly(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _profile(home, "demo-orch")
    venv = UserVenv(version=None)
    calls = []
    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=_plugin_runner(calls),
                       install_package=False)
    assert report["ok"] is True
    assert report["action"] == "skipped"
    assert report["package"]["status"] == "missing"
    assert _pip_calls(venv) == [] and calls == []
    assert [e["status"] for e in report["profiles"]] == ["skipped", "skipped"]


def test_no_package_still_installs_the_plugin_from_a_present_package(tmp_path):
    home = tmp_path / ".hermes"
    _profile(home, "general")
    venv = UserVenv(version=io.PIN_VERSION)
    report = io.ensure(home, "/venv/bin/python", apply=True, main="general",
                       run=venv, installer_run=_plugin_runner([]),
                       install_package=False)
    assert report["ok"] is True
    assert _pip_calls(venv) == []
    assert report["profiles"][0]["status"] == "installed"


def test_no_package_flag_reaches_ensure(tmp_path, monkeypatch, capsys):
    seen = {}

    def fake_ensure(*args, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "action": "skipped"}

    monkeypatch.setattr(io, "ensure", fake_ensure)
    assert io.main(["--apply", "--no-package", "--hermes-home",
                    str(tmp_path), "--python", "/venv/bin/python"]) == 0
    assert seen["install_package"] is False


def test_satisfies_pin_compares_versions_not_strings():
    assert io.satisfies_pin(io.PIN_VERSION)
    assert io.satisfies_pin("0.10.0")
    assert io.satisfies_pin("1.0")
    assert not io.satisfies_pin("0.1.9")
    assert not io.satisfies_pin(None)
    assert not io.satisfies_pin("")


# --- t_30054776: the isolated run may only install into a venv it owns -------
# #997's queue gate leaked an orchpad install into the LIVE venv through the
# `hscc.py orch-all` stage: ensure_orchestrator -> _ensure_orchpad ->
# ensure_profile(apply=True) carries no --no-package seam, and the isolated
# test's hermes-agent symlink turns the sandbox-spelled venv path into the
# live one. These cases are offline mirrors of that exact call shape: tmp
# paths + injected runners, no real interpreter, no network.


def _leak_shape_home(tmp_path):
    """home/hermes-agent SYMLINKED to a tree outside home — the #997 geometry."""
    live = tmp_path / "fake-live"
    (live / "hermes-agent" / "venv" / "bin").mkdir(parents=True)
    (live / "hermes-agent" / "venv" / "bin" / "python3").write_text("")
    home = tmp_path / "home" / ".hermes"
    home.mkdir(parents=True)
    (home / "hermes-agent").symlink_to(live / "hermes-agent")
    _profile(home, "general")
    _config(home, "general", {"plugins": {"enabled": []}})
    return home


def test_orch_all_leak_shape_pip_installs_nothing_under_the_marker(
        tmp_path, monkeypatch):
    """RED on the pre-fix code: that call shape WAS the leak."""
    home = _leak_shape_home(tmp_path)
    monkeypatch.setenv(io.NO_PACKAGE_ENV, "1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    venv = UserVenv(version=None)  # the pin-bump moment: live venv is behind
    calls = []
    status = io.ensure_profile(str(home), "general", None, apply=True,
                               main="general", run=venv,
                               installer_run=_plugin_runner(calls))
    assert "refused" in status, f"leak-shape call pip-installed anyway: {status}"
    assert "HSCC_ORCHPAD_NO_PACKAGE" in status, status  # names the knob
    assert "fake-live" in status, f"reason must name the escape: {status}"
    assert _pip_calls(venv) == [], "uv pip ran — that is the #997 mutation"
    assert calls == [], "the plugin installer ran against a denied package"


def test_marker_honours_home_scoped_install(tmp_path, monkeypatch):
    """A fresh home that OWNS its venv still installs under the marker.

    The marker refuses escapes, not installs: an isolated run into a tree
    that is genuinely under its own HERMES_HOME is the reason the flag is
    spelled as a marker rather than a global ban.
    """
    home = tmp_path / ".hermes"
    venv_py = home / "hermes-agent" / "venv" / "bin" / "python3"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("")
    _profile(home, "general")
    _config(home, "general", {"plugins": {"enabled": []}})
    monkeypatch.setenv(io.NO_PACKAGE_ENV, "1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    venv = UserVenv(version=None)
    status = io.ensure_profile(str(home), "general", None, apply=True,
                               main="general", run=venv,
                               installer_run=_plugin_runner([]))
    assert status == "enabled", status
    assert len(_pip_calls(venv)) == 1


def test_marker_refuses_an_ambient_hermes_python_outside_the_home(
        tmp_path, monkeypatch):
    """HSCC_HERMES_PYTHON is the resolver's explicit override — an ambient
    value naming a foreign venv is the same escape class, refused the same."""
    home = tmp_path / ".hermes"
    (home / "hermes-agent" / "venv" / "bin").mkdir(parents=True)
    _profile(home, "general")
    monkeypatch.setenv(io.NO_PACKAGE_ENV, "1")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HSCC_HERMES_PYTHON", "/somewhere/else/venv/bin/python3")
    venv = UserVenv(version=None)
    status = io.ensure_profile(str(home), "general", None, apply=True,
                               main="general", run=venv,
                               installer_run=_plugin_runner([]))
    assert "refused" in status, f"ambient override installed anyway: {status}"
    assert _pip_calls(venv) == []


def test_without_the_marker_nothing_is_refused(tmp_path, monkeypatch):
    """A real bootstrap (no marker) keeps installing exactly as before —
    the refusal is scoped to declared isolated runs, not to production."""
    home = _leak_shape_home(tmp_path)
    monkeypatch.delenv(io.NO_PACKAGE_ENV, raising=False)
    venv = UserVenv(version=None)
    status = io.ensure_profile(str(home), "general", None, apply=True,
                               main="general", run=venv,
                               installer_run=_plugin_runner([]))
    assert status == "enabled", status
    assert len(_pip_calls(venv)) == 1


def test_package_install_refused_answers_on_the_resolved_path(tmp_path, monkeypatch):
    # No marker -> never refuses, whatever the path.
    monkeypatch.delenv(io.NO_PACKAGE_ENV, raising=False)
    assert io.package_install_refused("/etc/shadow", str(tmp_path)) is None
    # Marker + no target: fail closed.
    monkeypatch.setenv(io.NO_PACKAGE_ENV, "1")
    reason = io.package_install_refused(None, str(tmp_path))
    assert reason and io.NO_PACKAGE_ENV in reason
    # A symlinked sandbox spelling whose RESOLVED target escapes: refused
    # (string-prefix containment would have called that path internal).
    home = _leak_shape_home(tmp_path)
    sandbox_spelling = home / "hermes-agent" / "venv" / "bin" / "python3"
    reason = io.package_install_refused(str(sandbox_spelling), str(home))
    assert reason and "fake-live" in reason and "outside" in reason
    # The same home WITHOUT the symlink: allowed (None).
    own = tmp_path / "own" / ".hermes"
    (own / "hermes-agent" / "venv" / "bin").mkdir(parents=True)
    own_py = own / "hermes-agent" / "venv" / "bin" / "python3"
    own_py.write_text("")
    assert io.package_install_refused(str(own_py), str(own)) is None


# --- the bare CLI resolves its own venv python (t_2b4143ec) -----------------
# main() passed args.python (default None) straight into ensure(), which handed
# it to _ensure_package -> installed_info -> run([str(None), "-I", ...]):
# FileNotFoundError: No such file or directory: 'None'. The documented entry
# point ``install_orchpad.py --apply`` with no --python died on every run.


def _bare_cli_home(tmp_path):
    """Home + orchestrator profiles, no HSCC env left live (the worker env
    exports HERMES_HOME/HSCC_HERMES_PYTHON at the real root)."""
    home = tmp_path / ".hermes"
    _profile(home, "general")
    _profile(home, "demo-orch")
    return home


def test_bare_ensure_without_a_venv_reports_instead_of_spawning_None(
        tmp_path, monkeypatch):
    home = _bare_cli_home(tmp_path)
    monkeypatch.delenv("HSCC_HERMES_PYTHON", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    report = io.ensure(home, None, apply=True, main="general")  # used to raise

    assert report["ok"] is False
    assert report["action"] == "failed"
    assert report["package"]["status"] == "failed"
    assert "no Hermes venv python" in report["package"]["error"]
    assert "HSCC_HERMES_PYTHON" in report["package"]["error"]
    # Nothing was probed or installed: every profile stays unknown.
    assert [e["status"] for e in report["profiles"]] == ["unknown", "unknown"]


def test_bare_report_mode_without_a_venv_names_the_fix(tmp_path, monkeypatch,
                                                       capsys):
    home = _bare_cli_home(tmp_path)
    monkeypatch.delenv("HSCC_HERMES_PYTHON", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)

    rc = io.main(["--hermes-home", str(home), "--main-name", "general"])

    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 1  # unresolvable venv: nothing this command can say, or do
    assert report["ok"] is False
    assert "no Hermes venv python" in report["package"]["error"]


#: A stand-in for the Hermes venv python, as an executable script. It answers
#: the version probe with the pin, and plays ``orchpad-hermes`` (which
#: installer_cmd runs as ``<python> -m orchpad.hermes_plugin.cli``) by writing
#: the plugin files. Written in Python, not sh: the quoting of a sh heredoc
#: inside a Python string is a bug-farm, and a real venv python is a real
#: python. The shebang is the pytest interpreter, which exists by definition.
_VENV_STUB = '''#!@@PYTHON@@
import json, pathlib, sys
argv = sys.argv[1:]
if argv and argv[0] == "-I":
    print("@@PIN@@")
    raise SystemExit(0)
if "--hermes-home" not in argv or "--profile" not in argv:
    print("unexpected argv: " + " ".join(argv), file=sys.stderr)
    raise SystemExit(70)
home = pathlib.Path(argv[argv.index("--hermes-home") + 1])
target = (home / "profiles" / argv[argv.index("--profile") + 1]
          / "plugins" / "orchpad")
target.mkdir(parents=True, exist_ok=True)
written = []
for name in ("plugin.yaml", "__init__.py", "tools.py"):
    dest = target / name
    if not dest.exists():
        dest.write_text("payload\\n", encoding="utf-8")
        written.append(name)
print(json.dumps({"written": written}))
'''


def _venv_stub(venv_bin):
    """Install the fake venv python into *venv_bin*; return its path."""
    venv_bin.mkdir(parents=True)
    stub = venv_bin / "python3"
    stub.write_text(
        _VENV_STUB.replace("@@PYTHON@@", sys.executable)
        .replace("@@PIN@@", io.PIN_VERSION), encoding="utf-8")
    stub.chmod(0o755)
    return stub


def test_bare_cli_resolves_the_venv_under_the_home(tmp_path, monkeypatch,
                                                   capsys):
    """The documented entry point, end to end.

    This is the ONLY test here that really spawns: the bug WAS a real spawn
    (`subprocess.run([str(None), "-I", ...])` -> FileNotFoundError: 'None'),
    so an injected runner could not have caught it. Everything it touches is
    still under tmp_path — no venv, no network, no operator home.
    """
    home = _bare_cli_home(tmp_path)
    _venv_stub(home / "hermes-agent" / "venv" / "bin")
    monkeypatch.delenv("HSCC_HERMES_PYTHON", raising=False)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("MAIN_ORCH_NAME", raising=False)

    rc = io.main(["--apply", "--hermes-home", str(home), "--main-name",
                  "general"])

    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0, report
    assert report["ok"] is True
    assert report["package"]["status"] == "present"
    assert report["package"]["found"] == io.PIN_VERSION
    # The installer ran against the RESOLVED interpreter — both homes have
    # plugin files on disk and name orchpad in their own plugins.enabled.
    assert [e["status"] for e in report["profiles"]] == ["installed",
                                                         "installed"]
    for name in ("general", "demo-orch"):
        assert io.plugin_present(home / "profiles" / name), name
        assert io.plugin_enabled(home / "profiles" / name), name

    # Second run: nothing left to write, so nothing claims to have changed.
    rc = io.main(["--apply", "--hermes-home", str(home), "--main-name",
                  "general"])
    second = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0, second
    assert second["action"] == "verified"
    assert [e["status"] for e in second["profiles"]] == ["verified",
                                                         "verified"]
