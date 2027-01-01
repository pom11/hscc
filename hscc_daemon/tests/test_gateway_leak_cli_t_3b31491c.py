"""t_3b31491c — `hscc gateway-leak` CLI: status / set / unset.

Red first against main (the module did not exist). Sealing: every test
redirects gl._hscc_file into tmp_path, so the CLI's
``gl.config_path()`` / ``gl.state_path()`` default reads never touch the
operator's live ~/.hscc; and ``_sample_gateway`` is patched — a test
never probes a real pid.
"""

import json

import pytest

from hscc_daemon import gateway_leak as gl
from hscc_daemon import gateway_leak_cli as gcli


@pytest.fixture(autouse=True)
def _sealed(tmp_path, monkeypatch):
    monkeypatch.setattr(gl, "_hscc_file", lambda name: str(tmp_path / name))
    monkeypatch.setattr(
        gcli, "_sample_gateway",
        lambda **kw: {"pid": 4242, "threads": 60, "footprint_gb": 0.9,
                      "uptime_s": 95067})
    return tmp_path


def _cfg_file(tmp_path):
    return tmp_path / "gateway-leak.json"


# ---------------------------------------------------------------- set

def test_set_writes_the_file_and_survives_load(tmp_path, capsys):
    rc = gcli.cmd_gateway_leak(["set", "threads_threshold", "999"])
    assert rc == 0
    doc = json.loads(_cfg_file(tmp_path).read_text())
    assert doc == {"threads_threshold": 999}      # int stays int
    assert gl.load_config()["threads_threshold"] == 999
    out = capsys.readouterr().out
    assert "no restart needed" in out


def test_set_merges_other_keys(tmp_path):
    gcli.cmd_gateway_leak(["set", "threads_threshold", "999"])
    gcli.cmd_gateway_leak(["set", "planned_drain_s", "900"])
    doc = json.loads(_cfg_file(tmp_path).read_text())
    assert doc == {"threads_threshold": 999, "planned_drain_s": 900.0}


def test_set_enabled_true_false(tmp_path):
    assert gcli.cmd_gateway_leak(["set", "enabled", "false"]) == 0
    assert json.loads(_cfg_file(tmp_path).read_text()) == {"enabled": False}
    assert gl.load_config()["enabled"] is False


def test_set_unknown_key_refused_with_allowed_list(tmp_path, capsys):
    rc = gcli.cmd_gateway_leak(["set", "threads_treshold", "999"])  # typo
    assert rc == 1
    err = capsys.readouterr().err
    assert "unknown knob" in err and "threads_threshold" in err
    assert not _cfg_file(tmp_path).exists()       # file untouched


def test_set_below_floor_refused_with_range(tmp_path, capsys):
    rc = gcli.cmd_gateway_leak(["set", "threads_threshold", "50"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "REFUSED" in err and "100" in err      # the floor is named
    assert not _cfg_file(tmp_path).exists()


def test_set_refused_below_refused_retry_floor(tmp_path, capsys):
    # the card's new knob obeys the same law: floor 300
    rc = gcli.cmd_gateway_leak(["set", "refused_retry_s", "10"])
    assert rc == 1
    assert "300" in capsys.readouterr().err
    assert not _cfg_file(tmp_path).exists()


def test_set_non_numeric_refused(tmp_path, capsys):
    rc = gcli.cmd_gateway_leak(["set", "planned_drain_s", "six hundred"])
    assert rc == 1
    assert "number" in capsys.readouterr().err
    assert not _cfg_file(tmp_path).exists()


def test_set_refuses_to_clobber_a_corrupt_file(tmp_path):
    _cfg_file(tmp_path).write_text("{not json")
    rc = gcli.cmd_gateway_leak(["set", "threads_threshold", "999"])
    assert rc == 1
    assert _cfg_file(tmp_path).read_text() == "{not json"   # untouched


# ---------------------------------------------------------------- unset

def test_unset_removes_the_key(tmp_path):
    gcli.cmd_gateway_leak(["set", "threads_threshold", "999"])
    assert gcli.cmd_gateway_leak(["unset", "threads_threshold"]) == 0
    assert json.loads(_cfg_file(tmp_path).read_text()) == {}
    assert gl.load_config()["threads_threshold"] == 1500     # default back


def test_unset_unknown_key_refused(tmp_path, capsys):
    assert gcli.cmd_gateway_leak(["unset", "nope"]) == 1
    assert "unknown knob" in capsys.readouterr().err


# ---------------------------------------------------------------- status

def test_status_json_shape_and_sources(tmp_path, capsys):
    _cfg_file(tmp_path).write_text(json.dumps(
        {"threads_threshold": 999, "footprint_gb_threshold": 0.2}))
    capsys.readouterr()
    rc = gcli.cmd_gateway_leak(["status", "--json"])
    assert rc == 0
    view = json.loads(capsys.readouterr().out)
    assert view["gateway"] == {"pid": 4242, "threads": 60,
                               "footprint_gb": 0.9, "uptime_s": 95067}
    assert view["limits"]["threads_threshold"]["source"] == "file"
    assert view["limits"]["threads_threshold"]["value"] == 999
    # the silent-default trap, now NAMED:
    assert view["limits"]["footprint_gb_threshold"]["source"] == "file-invalid"
    assert view["limits"]["footprint_gb_threshold"]["value"] == 8.0
    assert view["limits"]["planned_drain_s"]["source"] == "default"
    assert view["limits"]["refused_retry_s"]["floor"] == 300.0


def test_status_next_attempt_keys_the_refused_gate(tmp_path, capsys,
                                                   monkeypatch):
    now = 100000.0
    gl._save_record({"last_refused_at": now - 600.0,
                     "last_refused_kind": "workers-still-running"})
    monkeypatch.setattr(gcli.time, "time", lambda: now)
    rc = gcli.cmd_gateway_leak(["status", "--json"])
    assert rc == 0
    view = json.loads(capsys.readouterr().out)
    assert view["last_refused_at"] == now - 600.0
    assert view["next_attempt_in_s"] == 1200.0    # 1800 - 600
    assert view["last_restart_at"] is None


def test_next_attempt_is_the_max_of_both_gates():
    cfg = dict(gl.CONFIG_DEFAULTS)
    # a restart claim 1 h old (21600 gate -> +5 h) plus a refusal 25 min
    # old (1800 gate -> +5 min): the restart gate is the later one.
    allowed, wait = gcli.next_attempt(
        cfg, {"last_restart_at": 1000.0, "last_refused_at": 900.0}, 1000.0)
    assert allowed == 1000.0 + 21600.0
    assert wait == 21600.0
    # no record at all -> allowed now
    allowed, wait = gcli.next_attempt(cfg, {}, 500.0)
    assert allowed == 500.0 and wait == 0.0
    # garbage opens its gate
    allowed, _ = gcli.next_attempt(
        cfg, {"last_restart_at": "garbage", "last_refused_at": "junk"}, 7.0)
    assert allowed == 7.0


def test_status_human_names_values_and_labels_invalid(tmp_path, capsys):
    _cfg_file(tmp_path).write_text(json.dumps({"threads_threshold": 50}))
    rc = gcli.cmd_gateway_leak(["status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "pid 4242" in out and "threads 60" in out
    assert "file-invalid" in out and "rejected" in out
    assert "1500" in out                          # the default in force
    assert "next attempt: allowed now" in out


# ---------------------------------------------------------------- no restart

def test_cli_set_is_live_on_the_next_tick(tmp_path):
    """The card's proof, end to end through the COMMAND: set (the CLI's
    own write), then a tick with the DEFAULT config path — the new limit
    is in force immediately; nothing was restarted."""
    assert gcli.cmd_gateway_leak(["set", "threads_threshold", "999"]) == 0
    stamps = []
    gl.check_gateway_leak(
        pid_fn=lambda: 7, threads_fn=lambda p: 1200,
        footprint_fn=lambda p: 1.0, swap_free_fn=lambda: None,
        write_state_fn=lambda s, d: stamps.append(d),
        load_record_fn=lambda path=None: {},
        executor_fn=lambda *a, **k: {"action": "rate-limited"},
        now=100.0)
    assert stamps[-1]["thresholds"]["threads"] == 999


# ---------------------------------------------------------------- help

def test_group_help_writes_nothing(tmp_path, capsys):
    assert gcli.cmd_gateway_leak([]) == 0
    assert "hscc gateway-leak" in capsys.readouterr().out
    assert not _cfg_file(tmp_path).exists()


def test_set_help_before_any_write(tmp_path, capsys):
    # the B10 class: `set --help` used to be the shape that MUTATED
    assert gcli.cmd_gateway_leak(["set", "threads_threshold", "999",
                                  "--help"]) == 0
    out = capsys.readouterr().out
    assert "hscc gateway-leak set" in out
    assert not _cfg_file(tmp_path).exists()


def test_unknown_verb_nonzero():
    assert gcli.cmd_gateway_leak(["reboot"]) == 1


def test_status_rejects_stray_args():
    assert gcli.cmd_gateway_leak(["status", "--now"]) == 2
