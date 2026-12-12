"""preserve_gateway_env.py — gateway plist HSCC env re-assert (card t_499a6f0c).

A FAKE HOME + explicit plist paths only — the live ~/Library/LaunchAgents is
never opened for write by any case here. Shapes are the two measured on the
real box: the healthy hscc plist (steady state) and a Hermes-regenerated one
that dropped the EnvironmentVariables block (§7e, t_4b67a695).
"""
import glob
import json
import os
import plistlib

import preserve_gateway_env as pge


def _launch_dir(tmp_path):
    d = tmp_path / "Library" / "LaunchAgents"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_plist(path, data):
    with open(path, "wb") as fh:
        plistlib.dump(data, fh)


def _read_plist(path):
    with open(path, "rb") as fh:
        return plistlib.load(fh)


ENV_BLOCK = {
    "HSCC_MAX_IN_PROGRESS": "10",
    "HSCC_MAX_IN_PROGRESS_PER_PROFILE": "3",
    "HSCC_MEMORI_AUGMENT_MODEL": "orchestrator-model",
    "HSCC_MEMORI_AUGMENT_URL": "http://127.0.0.1:4000/v1/chat/completions",
    "VIRTUAL_ENV": "/venv",
    "PATH": "/the/operator/path",
}

# The healthy live shape (keys, not values-from-this-machine): a wrapper is
# NOT part of it — ProgramArguments stay ours per the §7e decision.
HEALTHY = {
    "Label": "ai.hermes.gateway",
    "ProgramArguments": ["VENV", "python", "-m", "hermes_cli.main",
                         "gateway", "run", "--replace"],
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
    "EnvironmentVariables": ENV_BLOCK,
}

# The measured hazard: Hermes generate_launchd_plist() replacement — an
# osascript wrapper, WorkingDirectory moved, HSCC env block DROPPED.
REGENERATED = {
    "Label": "ai.hermes.gateway",
    "ProgramArguments": ["/usr/bin/osascript", "hermes", "gateway", "run"],
    "WorkingDirectory": "/somewhere",
    "RunAtLoad": True,
    "KeepAlive": {"SuccessfulExit": False},
}


def test_no_plist_left_absent(tmp_path):
    path = tmp_path / "absent.plist"
    rep = pge.preserve_gateway_env(plist_path=str(path))
    assert rep["status"] == "no-plist"
    assert not path.exists(), "a repair step must never CREATE a LaunchAgent"


def test_regenerated_plist_re_gains_hsc_block(tmp_path):
    path = _launch_dir(tmp_path) / "p.plist"
    _write_plist(path, REGENERATED)
    rep = pge.preserve_gateway_env(plist_path=str(path))
    assert rep["status"] == "re-asserted" and rep["reload_required"] is True
    assert set(rep["added"]) == {
        "HSCC_MAX_IN_PROGRESS", "HSCC_MAX_IN_PROGRESS_PER_PROFILE",
        "HSCC_MEMORI_AUGMENT_MODEL", "HSCC_MEMORI_AUGMENT_URL", "VIRTUAL_ENV"}
    out = _read_plist(path)
    # the HSCC block is back at fleet values...
    assert out["EnvironmentVariables"]["HSCC_MAX_IN_PROGRESS"] == "10"
    assert out["EnvironmentVariables"]["HSCC_MEMORI_AUGMENT_URL"] == \
        "http://127.0.0.1:4000/v1/chat/completions"
    # ...and the regenerated body rode through UNTOUCHED — we repair the env
    # block, we do not restore a whole plist another tool owns
    assert out["ProgramArguments"] == REGENERATED["ProgramArguments"]
    assert out["WorkingDirectory"] == "/somewhere"
    # house backup discipline: a .bak-<stamp> of the pre-repair file exists
    baks = glob.glob(str(path) + ".bak-*")
    assert len(baks) == 1
    assert _read_plist(baks[0]) == REGENERATED


def test_operator_values_never_clobbered(tmp_path):
    path = _launch_dir(tmp_path) / "p.plist"
    data = {**REGENERATED, "EnvironmentVariables": {
        "HSCC_MAX_IN_PROGRESS": "20", "VIRTUAL_ENV": "/operator/venv"}}
    _write_plist(path, data)
    rep = pge.preserve_gateway_env(plist_path=str(path))
    assert sorted(rep["kept"]) == ["HSCC_MAX_IN_PROGRESS", "VIRTUAL_ENV"]
    out = _read_plist(path)
    assert out["EnvironmentVariables"]["HSCC_MAX_IN_PROGRESS"] == "20"
    assert out["EnvironmentVariables"]["VIRTUAL_ENV"] == "/operator/venv"
    assert "HSCC_MEMORI_AUGMENT_MODEL" in out["EnvironmentVariables"]


def test_empty_string_is_a_hole(tmp_path):
    path = _launch_dir(tmp_path) / "p.plist"
    env = {**HEALTHY["EnvironmentVariables"], "HSCC_MAX_IN_PROGRESS": ""}
    _write_plist(path, {**HEALTHY, "EnvironmentVariables": env})
    rep = pge.preserve_gateway_env(plist_path=str(path))
    assert rep["added"] == ["HSCC_MAX_IN_PROGRESS"]
    assert _read_plist(path)["EnvironmentVariables"][
        "HSCC_MAX_IN_PROGRESS"] == "10"


def test_healthy_plist_idempotent(tmp_path):
    path = _launch_dir(tmp_path) / "p.plist"
    _write_plist(path, HEALTHY)
    before = path.read_bytes()
    rep = pge.preserve_gateway_env(plist_path=str(path))
    assert rep["status"] == "already-asserted"
    assert rep["added"] == [] and len(rep["kept"]) == 5
    assert path.read_bytes() == before
    assert not glob.glob(str(path) + ".*"), "steady state writes nothing"


def test_dry_run_writes_nothing(tmp_path):
    path = _launch_dir(tmp_path) / "p.plist"
    _write_plist(path, REGENERATED)
    rep = pge.preserve_gateway_env(plist_path=str(path), dry_run=True)
    assert rep["status"] == "would-assert" and len(rep["added"]) == 5
    assert _read_plist(path) == REGENERATED
    assert not glob.glob(str(path) + ".*")


def test_unreadable_fails_closed(tmp_path):
    path = _launch_dir(tmp_path) / "p.plist"
    path.write_bytes(b"<plist><dict><key>broken")
    before = path.read_bytes()
    rep = pge.preserve_gateway_env(plist_path=str(path))
    assert rep["status"] == "unreadable" and "error" in rep
    assert path.read_bytes() == before
    # a non-mapping EnvironmentVariables is the same fail-closed case
    path2 = _launch_dir(tmp_path) / "q.plist"
    _write_plist(path2, {**HEALTHY, "EnvironmentVariables": "yes"})
    rep2 = pge.preserve_gateway_env(plist_path=str(path2))
    assert rep2["status"] == "unreadable"


def test_default_path_follows_home(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    la = fake_home / "Library" / "LaunchAgents"
    la.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    # HERMES_HOME is exported by a dispatched worker; it must NOT send the
    # default plist path anywhere, and HOME must move it under the fake home.
    monkeypatch.delenv("HERMES_HOME", raising=False)

    # absent there -> no-plist (and NOT the real ~/Library/LaunchAgents)
    assert pge.preserve_gateway_env()["status"] == "no-plist"

    target = la / "ai.hermes.gateway.plist"
    _write_plist(target, REGENERATED)
    rep = pge.preserve_gateway_env()
    assert rep["plist_path"] == str(target)
    assert rep["status"] == "re-asserted"
    assert _read_plist(target)["EnvironmentVariables"]["HSCC_MAX_IN_PROGRESS"] \
        == "10"


def test_virtual_env_derives_from_hermes_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    venv = pge.hscc_gateway_env()["VIRTUAL_ENV"]
    assert venv == os.path.join(str(tmp_path), ".hermes",
                                "hermes-agent", "venv")


def test_main_one_line_json_and_exit_codes(tmp_path, capsys):
    path = _launch_dir(tmp_path) / "p.plist"
    assert pge.main(["--plist", str(path)]) == 0
    line = capsys.readouterr().out.strip()
    assert json.loads(line)["status"] == "no-plist"
    assert "\n" not in line, "bootstrap.sh embeds this in one ok line"

    _write_plist(path, b_bad := b"<plist><dict>")
    assert pge.main(["--plist", str(path)]) == 1
    err = capsys.readouterr().err
    assert "[WARN]" in err
