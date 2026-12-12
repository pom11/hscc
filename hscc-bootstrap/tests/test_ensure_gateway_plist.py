"""Sandboxed tests for ensure_gateway_plist.

EVERY plist here is a fixture written into ``tmp_path``. Nothing may read,
write, stat-for-verdict, or otherwise involve ``~/Library/LaunchAgents`` — the
real gateway plist is operator state this card's code must never touch. Two
mechanisms enforce that:

  * `sandbox_home` builds the plist path under a temp HOME, and every
    `ensure_gateway_plist` call passes an explicit ``path=`` or ``home=``.
  * `real_plist_untouched` snapshots the LIVE plist's size+mtime around each
    test and fails if anything moved it. It only stats the file — it never
    opens it for a verdict, and a test that never ran would still pass, which
    is why the path-level guards below carry the real weight.
"""

import json
import os
import plistlib
import subprocess
import sys

import pytest

import ensure_gateway_plist as egp

VENV = "/sandbox/home/.hermes/hermes-agent/venv"
HOME = "/sandbox/home"
HERMES_HOME = "/sandbox/home/.hermes"


# ── fixtures ────────────────────────────────────────────────────────────────

def _healthy_doc():
    """A plist in the posture HSCC runs (no real paths, no real values)."""
    return {
        "Label": "ai.hermes.gateway",
        "ProgramArguments": [
            f"{VENV}/bin/python", "-m", "hermes_cli.main",
            "gateway", "run", "--replace",
        ],
        "WorkingDirectory": "/sandbox/home/.hermes/hermes-agent",
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": "/sandbox/home/.hermes/logs/gateway.log",
        "StandardErrorPath": "/sandbox/home/.hermes/logs/gateway.error.log",
        "EnvironmentVariables": {
            "HERMES_HOME": HERMES_HOME,
            "VIRTUAL_ENV": VENV,
            "PATH": "/sandbox/bin:/usr/bin:/bin",
            "HSCC_MAX_IN_PROGRESS": "10",
            "HSCC_MAX_IN_PROGRESS_PER_PROFILE": "3",
            "HSCC_MEMORI_AUGMENT_URL": "http://sandbox.invalid:4000/v1/chat/completions",
            "HSCC_MEMORI_AUGMENT_MODEL": "sandbox-model",
        },
    }


def _regenerated_doc():
    """What the shipped generator is measured to produce (release-plan 7(e)).

    Four deltas: JS-wrapper exec, profile-scoped Label, profile
    WorkingDirectory, and the whole HSCC env block gone.
    """
    doc = _healthy_doc()
    doc["Label"] = "ai.hermes.gateway-someprofile"
    doc["ProgramArguments"] = [
        "/usr/bin/osascript", "-l", "JavaScript", "-e", "run(…)",
    ]
    doc["WorkingDirectory"] = HERMES_HOME
    doc["EnvironmentVariables"] = {"PATH": "/sandbox/bin:/usr/bin:/bin"}
    return doc


def _write(tmp_path, doc, name="ai.hermes.gateway.plist"):
    path = tmp_path / name
    with open(path, "wb") as f:
        plistlib.dump(doc, f)
    return str(path)


@pytest.fixture(autouse=True)
def _sealed_derivation_env(monkeypatch):
    """Seal every ambient input the derivation reads, for every test.

    `check_env`/`_apply_repairs` take absent operator values from
    ``os.environ``, and this suite runs inside a worker session whose
    ``HERMES_HOME`` names a PROFILE and whose caps are the fleet's. Without
    this, an assertion could pass by reading the operator's real values.
    """
    monkeypatch.setenv("HERMES_HOME", HERMES_HOME)
    for key in egp.PRESERVED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def real_plist_untouched():
    """Fail a test that moved the operator's live plist (stat only)."""
    live = egp.plist_path()

    def snap():
        try:
            st = os.stat(live)
        except OSError:
            return None
        return (st.st_size, st.st_mtime_ns)

    before = snap()
    yield live
    assert snap() == before, f"LIVE gateway plist moved during this test: {live}"


# ── path resolution ─────────────────────────────────────────────────────────

def test_home_lever_redirects_the_path():
    got = egp.plist_path(home="/tmp/hscc-sandbox")
    assert got == os.path.join(
        "/tmp/hscc-sandbox", "Library", "LaunchAgents",
        "ai.hermes.gateway.plist")
    assert got != egp.plist_path()


def test_default_path_is_the_operator_file(real_plist_untouched):
    # Documents what the no-arg default is, so a test that ever omits
    # path=/home= cannot claim it was sandboxed.
    assert egp.plist_path() == real_plist_untouched


# ── argv shape ──────────────────────────────────────────────────────────────

class TestArgvIsRuntimeVenvGateway:
    def test_fleet_shape_passes(self):
        assert egp.argv_is_runtime_venv_gateway(
            _healthy_doc()["ProgramArguments"], VENV)

    def test_wrapper_exec_fails(self):
        assert not egp.argv_is_runtime_venv_gateway(
            _regenerated_doc()["ProgramArguments"], VENV)

    def test_cli_wrapper_form_fails(self):
        # `<…>/bin/hermes gateway run --replace` is a real gateway, but it is
        # not the runtime-venv invariant this module restores.
        assert not egp.argv_is_runtime_venv_gateway(
            ["/sandbox/bin/hermes", "gateway", "run", "--replace"], VENV)

    def test_wrong_venv_fails(self):
        assert not egp.argv_is_runtime_venv_gateway(
            ["/other/venv/bin/python", "-m", "hermes_cli.main",
             "gateway", "run", "--replace"], VENV)

    def test_flag_order_is_free(self):
        assert egp.argv_is_runtime_venv_gateway(
            [f"{VENV}/bin/python", "-m", "hermes_cli.main",
             "--replace", "gateway", "run"], VENV)

    def test_non_adjacent_subcommands_fail(self):
        assert not egp.argv_is_runtime_venv_gateway(
            [f"{VENV}/bin/python", "-m", "hermes_cli.main",
             "gateway", "--verbose", "run"], VENV)


# ── the three invariants ────────────────────────────────────────────────────

def test_healthy_doc_is_in_sync():
    checked = egp.check_document(_healthy_doc())
    assert checked["ok"] is True, checked["invariants"]
    assert checked["manual"] == []


def test_label_drift_is_caught():
    doc = _healthy_doc()
    doc["Label"] = "ai.hermes.gateway-worker1"
    checked = egp.check_document(doc)
    assert [i["invariant"] for i in checked["invariants"] if not i["ok"]] == \
        ["label"]


def test_dropped_env_block_is_caught_per_key():
    doc = _healthy_doc()
    del doc["EnvironmentVariables"]["HSCC_MEMORI_AUGMENT_MODEL"]
    checked = egp.check_document(doc)
    env = [i for i in checked["invariants"] if i["invariant"] == "env_block"][0]
    assert env["ok"] is False
    assert env["missing"] == ["HSCC_MEMORI_AUGMENT_MODEL"]
    assert env["manual"] == ["HSCC_MEMORI_AUGMENT_MODEL"]


def test_empty_string_env_value_counts_as_missing():
    doc = _healthy_doc()
    doc["EnvironmentVariables"]["HSCC_MAX_IN_PROGRESS"] = "  "
    assert egp.check_document(doc)["ok"] is False


def test_unrelated_hermes_keys_never_count_as_drift():
    doc = _healthy_doc()
    doc["StandardOutPath"] = "/somewhere/else.log"
    doc["ThrottleInterval"] = 30          # a key this module has never seen
    doc["EnvironmentVariables"]["PATH"] = ""
    assert egp.check_document(doc)["ok"] is True


# ── ensure_gateway_plist: read-only by default ──────────────────────────────

def test_in_sync_writes_nothing(tmp_path, real_plist_untouched):
    path = _write(tmp_path, _healthy_doc())
    before = open(path, "rb").read()
    res = egp.ensure_gateway_plist(path=path)
    assert res["action"] == "in-sync" and res["ok"] is True
    assert open(path, "rb").read() == before
    assert os.listdir(tmp_path) == ["ai.hermes.gateway.plist"]


def test_drift_without_apply_writes_nothing(tmp_path, real_plist_untouched):
    path = _write(tmp_path, _regenerated_doc())
    before = open(path, "rb").read()
    res = egp.ensure_gateway_plist(path=path)
    assert res["action"] == "would-repair"
    assert res["ok"] is False
    assert res["backup"] is None
    assert {i["invariant"] for i in res["invariants"] if not i["ok"]} == \
        {"label", "program_arguments", "env_block"}
    assert open(path, "rb").read() == before
    assert os.listdir(tmp_path) == ["ai.hermes.gateway.plist"]


# ── ensure_gateway_plist: --apply ───────────────────────────────────────────

def test_apply_restores_invariants_and_keeps_the_rest(tmp_path,
                                                      real_plist_untouched):
    path = _write(tmp_path, _regenerated_doc())
    res = egp.ensure_gateway_plist(path=path, apply=True)
    # `repaired` = every surface this module can restore was restored.
    # `ok` stays False: the four operator values are still absent, and this
    # module will not invent a chat-completions URL or a model name.
    assert res["action"] == "repaired", res
    assert res["ok"] is False

    with open(path, "rb") as f:
        doc = plistlib.load(f)
    assert doc["Label"] == "ai.hermes.gateway"
    assert doc["ProgramArguments"] == [f"{VENV}/bin/python", "-m",
                                       "hermes_cli.main", "gateway", "run",
                                       "--replace"]
    env = doc["EnvironmentVariables"]
    assert env["HERMES_HOME"] == HERMES_HOME
    assert env["VIRTUAL_ENV"] == VENV
    # Hermes-owned keys survive a repair untouched...
    assert doc["StandardOutPath"] == "/sandbox/home/.hermes/logs/gateway.log"
    assert doc["WorkingDirectory"] == HERMES_HOME   # NOT rewritten: not ours
    assert env["PATH"] == "/sandbox/bin:/usr/bin:/bin"
    # ...and the memori pair is reported, never invented.
    assert "HSCC_MEMORI_AUGMENT_MODEL" not in env
    assert set(res["manual"]) == set(egp.PRESERVED_ENV_KEYS)
    assert res["reload_required"] is True


def test_apply_that_leaves_nothing_out_reports_ok(tmp_path,
                                                  real_plist_untouched):
    """A regen that happened to keep the operator values repairs to in-sync."""
    doc = _regenerated_doc()
    doc["EnvironmentVariables"].update(
        {k: v for k, v in _healthy_doc()["EnvironmentVariables"].items()
         if k in egp.PRESERVED_ENV_KEYS})
    path = _write(tmp_path, doc)
    res = egp.ensure_gateway_plist(path=path, apply=True)
    assert res["action"] == "repaired" and res["ok"] is True
    assert res["manual"] == []
    assert egp.ensure_gateway_plist(path=path)["action"] == "in-sync"


def test_apply_backs_up_the_original_bytes(tmp_path, real_plist_untouched):
    path = _write(tmp_path, _regenerated_doc())
    original = open(path, "rb").read()
    res = egp.ensure_gateway_plist(path=path, apply=True)
    assert res["backup"] and os.path.exists(res["backup"])
    assert open(res["backup"], "rb").read() == original
    assert [p for p in os.listdir(tmp_path) if ".bak-" in p] == \
        [os.path.basename(res["backup"])]


def test_apply_preserves_existing_hscc_values(tmp_path, real_plist_untouched):
    doc = _healthy_doc()
    doc["Label"] = "ai.hermes.gateway-worker1"        # only the Label drifted
    path = _write(tmp_path, doc)
    egp.ensure_gateway_plist(path=path, apply=True)
    with open(path, "rb") as f:
        env = plistlib.load(f)["EnvironmentVariables"]
    assert env["HSCC_MAX_IN_PROGRESS"] == "10"
    assert env["HSCC_MEMORI_AUGMENT_MODEL"] == "sandbox-model"


def test_caps_may_come_from_the_environment(tmp_path, monkeypatch,
                                            real_plist_untouched):
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS", "7")
    monkeypatch.setenv("HSCC_MAX_IN_PROGRESS_PER_PROFILE", "2")
    doc = _healthy_doc()
    for key in ("HSCC_MAX_IN_PROGRESS", "HSCC_MAX_IN_PROGRESS_PER_PROFILE"):
        doc["EnvironmentVariables"].pop(key)
    path = _write(tmp_path, doc)
    res = egp.ensure_gateway_plist(path=path, apply=True)
    with open(path, "rb") as f:
        env = plistlib.load(f)["EnvironmentVariables"]
    assert env["HSCC_MAX_IN_PROGRESS"] == "7"
    assert env["HSCC_MAX_IN_PROGRESS_PER_PROFILE"] == "2"
    assert res["manual"] == []


def test_nothing_invented_without_the_environment(tmp_path, monkeypatch,
                                                 real_plist_untouched):
    for key in egp.PRESERVED_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    path = _write(tmp_path, _regenerated_doc())
    res = egp.ensure_gateway_plist(path=path, apply=True)
    with open(path, "rb") as f:
        env = plistlib.load(f)["EnvironmentVariables"]
    for key in egp.PRESERVED_ENV_KEYS:
        assert key not in env, key
    assert sorted(res["manual"]) == sorted(egp.PRESERVED_ENV_KEYS)


def test_derived_env_follows_a_root_HERMES_HOME_when_the_doc_has_none(
        tmp_path, monkeypatch, real_plist_untouched):
    """With no HERMES_HOME in the doc, derivation must have a source of
    truth — bootstrap.sh exports a ROOT-valued HERMES_HOME for every stage it
    runs, and that is the value an absent-key repair restores."""
    monkeypatch.setenv("HERMES_HOME", HERMES_HOME)
    path = _write(tmp_path, _regenerated_doc())
    res = egp.ensure_gateway_plist(path=path, apply=True)
    assert res["action"] == "repaired", res
    with open(path, "rb") as f:
        env = plistlib.load(f)["EnvironmentVariables"]
    assert env["HERMES_HOME"] == HERMES_HOME
    assert env["VIRTUAL_ENV"] == VENV


def test_a_profile_HERMES_HOME_is_never_baked_in(monkeypatch, tmp_path):
    """The gate this card exists to keep shut.

    Run from a worker session, ``HERMES_HOME`` names a PROFILE. Copying it
    into the gateway job would relaunch the gateway multiplexed under that
    profile — so the derivation refuses that shape and takes the root.
    """
    monkeypatch.setenv("HERMES_HOME", "/sandbox/home/.hermes/profiles/worker1")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert egp._hermes_home_from({}) == os.path.join(str(tmp_path), ".hermes")
    # And the argv built from it stays out of the profile too.
    argv = egp.expected_program_arguments({})
    assert "profiles" not in argv[0]


def test_the_live_plists_own_home_always_wins(monkeypatch, tmp_path):
    """A profile-shaped env value cannot override what the document says."""
    monkeypatch.setenv("HERMES_HOME", "/sandbox/home/.hermes/profiles/worker1")
    doc = {"EnvironmentVariables": {"HERMES_HOME": HERMES_HOME}}
    assert egp._hermes_home_from(doc) == HERMES_HOME


def test_a_root_hermes_home_from_the_environment_is_accepted(monkeypatch):
    monkeypatch.setenv("HERMES_HOME", HERMES_HOME)
    assert egp._hermes_home_from({}) == HERMES_HOME


# ── failure paths ───────────────────────────────────────────────────────────

def test_absent_plist_reports_and_creates_nothing(tmp_path,
                                                  real_plist_untouched):
    path = str(tmp_path / "absent.plist")
    res = egp.ensure_gateway_plist(path=path, apply=True)
    assert res["action"] == "error" and res["ok"] is False
    assert "not installed" in res["error"]
    assert os.listdir(tmp_path) == []


def test_unparseable_plist_is_left_alone(tmp_path, real_plist_untouched):
    path = tmp_path / "ai.hermes.gateway.plist"
    path.write_bytes(b"not a plist at all")
    res = egp.ensure_gateway_plist(path=str(path), apply=True)
    assert res["action"] == "error" and res["ok"] is False
    assert "could not read" in res["error"]
    assert path.read_bytes() == b"not a plist at all"
    assert os.listdir(tmp_path) == ["ai.hermes.gateway.plist"]


def test_non_dict_plist_is_refused(tmp_path, real_plist_untouched):
    path = tmp_path / "ai.hermes.gateway.plist"
    with open(path, "wb") as f:
        plistlib.dump(["Label", "ProgramArguments"], f)
    res = egp.ensure_gateway_plist(path=str(path), apply=True)
    assert res["action"] == "error"
    assert "not a plist dict" in res["error"]
    assert len(os.listdir(tmp_path)) == 1


def test_module_never_touches_the_service_manager():
    """A plist edit is not a reload; this module must never cross that line.

    Source-shape guard, not a word ban: the docstrings name the service
    manager to explain what the module does NOT do.
    """
    src = open(egp.__file__).read()
    for banned in ("subprocess", "os.system(", "os.popen(", "os.exec",
                   "Popen", '"launchctl"', '"systemctl"'):
        assert banned not in src, banned


def test_module_hardcodes_no_operator_values():
    """No model name, host, or operator home may be baked into the source."""
    src = open(egp.__file__).read()
    for banned in ("/Users/", "127.0.0.1", "localhost", "orchestrator-model",
                   "worker-model", ":4000"):
        assert banned not in src, banned


def test_repair_leaves_an_untargeted_operator_flag_alone(tmp_path,
                                                         real_plist_untouched):
    """Only the drifted surface is rewritten.

    A runtime-venv argv carrying an extra operator flag is VALID
    ProgramArguments, so a Label-only drift must not touch it.
    """
    doc = _healthy_doc()
    doc["ProgramArguments"] = [f"{VENV}/bin/python", "-m",
                               "hermes_cli.main", "--replace", "gateway",
                               "run", "-p", "qa"]
    doc["Label"] = "ai.hermes.gateway-someprofile"     # only Label drifted
    path = _write(tmp_path, doc)
    egp.ensure_gateway_plist(path=path, apply=True)
    with open(path, "rb") as f:
        fixed = plistlib.load(f)
    assert fixed["Label"] == "ai.hermes.gateway"
    assert fixed["ProgramArguments"] == doc["ProgramArguments"]


def test_summary_line_names_the_drift_and_the_pending_keys(tmp_path):
    path = _write(tmp_path, _regenerated_doc())
    res = egp.ensure_gateway_plist(path=path)
    line = egp._summary_line(res)
    assert line.startswith("WOULD-REPAIR|")
    assert "label" in line and "program_arguments" in line

    res2 = dict(res, action="repaired",
                manual=["HSCC_MEMORI_AUGMENT_MODEL"])
    assert "HSCC_MEMORI_AUGMENT_MODEL" in egp._summary_line(res2)


def test_exit_codes():
    assert egp.exit_code_for({"action": "in-sync", "ok": True}) == egp.RC_OK
    assert egp.exit_code_for({"action": "would-repair"}) == egp.RC_DRIFT
    # a repair that landed but left an operator value out is a WARN, not a fail
    assert egp.exit_code_for({"action": "repaired", "ok": False}) == \
        egp.RC_DRIFT
    assert egp.exit_code_for({"action": "repaired", "ok": True}) == egp.RC_OK
    assert egp.exit_code_for({"action": "error"}) == egp.RC_ERROR


def test_main_prints_json_then_one_summary_line(tmp_path, capsys):
    path = _write(tmp_path, _healthy_doc())
    assert egp.main(["--path", path]) == egp.RC_OK
    out = capsys.readouterr().out.strip().splitlines()
    assert json.loads("\n".join(out[:-1]))["action"] == "in-sync"
    assert out[-1] == "IN-SYNC|no drift"


def test_main_reports_drift_and_writes_nothing(tmp_path, capsys):
    path = _write(tmp_path, _regenerated_doc())
    before = open(path, "rb").read()
    assert egp.main(["--path", path]) == egp.RC_DRIFT
    assert open(path, "rb").read() == before
    assert os.listdir(tmp_path) == ["ai.hermes.gateway.plist"]


def test_main_missing_plist_is_a_failure(tmp_path, capsys):
    assert egp.main(["--path", str(tmp_path / "none.plist")]) == egp.RC_ERROR
    assert capsys.readouterr().out.strip().splitlines()[-1].startswith(
        "ERROR|")
