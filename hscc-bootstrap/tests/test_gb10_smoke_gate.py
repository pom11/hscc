"""GB10 smoke gate for the fl2va payload entry (t_b7e5630b).

Covers both halves of the promise: the gate module's decision table
(fail-closed on every missing/malformed/stale input, inert when the payload
carries no fl2va row) and the install_payload hook (gated entry NOT
deployed; other entries unaffected; a passing record unblocks the copy).
"""

import json

import pytest

import gb10_smoke_gate
import install_payload

ENTRY = gb10_smoke_gate.FL2VA_PAYLOAD_ENTRY
FL2VA_SOURCE = '''\
_MODEL_CAPS = {
    "wan2.2-t2v-a14b": {"supports_audio": False, "supports_fl2va": False},
    "minimaxh3": {"supports_audio": True, "supports_fl2va": True},
}
'''
NO_CAPS_SOURCE = 'DEFAULT_MODEL = "Wan2.2-T2V-A14B"\n'
EMPTY_CAPS_SOURCE = '_MODEL_CAPS = {"wan2.2-t2v-a14b": {"supports_fl2va": False}}\n'


def _repo(tmp_path, source=FL2VA_SOURCE, records=None, write_records=True):
    """A mini repo: the payload entry at its staging path + the records file.

    ``records=None`` means an empty registry; pass a dict to override;
    ``write_records=False`` leaves configs/ without the file at all.
    """
    entry = tmp_path / ENTRY
    entry.mkdir(parents=True)
    (entry / "__init__.py").write_text(source)
    (entry / "plugin.yaml").write_text("name: openai_compat\n")
    reg = tmp_path / gb10_smoke_gate.SMOKE_RECORDS_REL
    reg.parent.mkdir(parents=True)
    if write_records:
        reg.write_text(json.dumps(records if records is not None
                                  else {"version": 1, "smokes": []}))
    return tmp_path


def _pass_record(repo, model="MiniMax-H3"):
    return {"model": model, "status": "pass", "task_type": "fl2va",
            "gb10_node": "dgx-spark-2",
            "payload_sha256": gb10_smoke_gate.payload_sha256(repo),
            "recorded_at": "2026-12-27T12:00:00Z"}


# ── fl2va_models: the source-reading half ────────────────────────────────────

def test_fl2va_models_detects_the_capable_row(tmp_path):
    repo = _repo(tmp_path)
    assert gb10_smoke_gate.fl2va_models(repo) == ["minimaxh3"]


def test_fl2va_models_no_caps_table_is_empty(tmp_path):
    assert gb10_smoke_gate.fl2va_models(
        _repo(tmp_path, source=NO_CAPS_SOURCE)) == []


def test_fl2va_models_all_false_is_empty(tmp_path):
    assert gb10_smoke_gate.fl2va_models(
        _repo(tmp_path, source=EMPTY_CAPS_SOURCE)) == []


def test_fl2va_models_unparsable_is_none(tmp_path):
    # None = "cannot prove fl2va-free" — the caller must treat it as a block.
    repo = _repo(tmp_path, source="_MODEL_CAPS = {\n")
    assert gb10_smoke_gate.fl2va_models(repo) is None


def test_fl2va_models_absent_file_is_empty(tmp_path):
    assert gb10_smoke_gate.fl2va_models(tmp_path) == []


def test_fl2va_models_annotated_assignment_is_the_shipped_shape(tmp_path):
    # THE shipped source writes the table ANNOTATED:
    #   _MODEL_CAPS: Dict[str, Dict[str, Any]] = { ... }
    # ast parses that as AnnAssign, not Assign. A gate that matched only
    # Assign read the real fl2va payload as fl2va-free and waved it through
    # — found by running the gate against the parent task's worktree.
    repo = _repo(tmp_path, source=(
        '_MODEL_CAPS: Dict[str, Dict[str, Any]] = {\n'
        '    "wan2.2": {"supports_upscale": True},\n'
        '    "minimaxh3": {"supports_audio": True, "supports_fl2va": True},\n'
        '}\n'))
    assert gb10_smoke_gate.fl2va_models(repo) == ["minimaxh3"]
    d = gb10_smoke_gate.gate_decision(repo)
    assert not d["ok"]  # armed, no records -> blocked, fail closed


# ── gate_decision: the fail-closed decision table ────────────────────────────

def test_gate_inert_without_fl2va_row(tmp_path):
    d = gb10_smoke_gate.gate_decision(
        _repo(tmp_path, source=NO_CAPS_SOURCE))
    assert d == {"required": [], "ok": True, "reasons": []}


def test_gate_blocks_missing_model_record(tmp_path):
    d = gb10_smoke_gate.gate_decision(_repo(tmp_path))
    assert d["required"] == ["minimaxh3"] and not d["ok"]
    assert any("minimaxh3" in r and "no GB10 smoke" in r for r in d["reasons"])


def test_gate_blocks_no_records_file(tmp_path):
    d = gb10_smoke_gate.gate_decision(
        _repo(tmp_path, write_records=False))
    assert not d["ok"]
    assert any("no smoke records file" in r for r in d["reasons"])


def test_gate_blocks_malformed_records(tmp_path):
    repo = _repo(tmp_path)
    (repo / gb10_smoke_gate.SMOKE_RECORDS_REL).write_text("not json{{")
    d = gb10_smoke_gate.gate_decision(repo)
    assert not d["ok"] and any("malformed" in r for r in d["reasons"])


def test_gate_blocks_unparsable_payload_fail_closed(tmp_path):
    d = gb10_smoke_gate.gate_decision(
        _repo(tmp_path, source="_MODEL_CAPS = {\n"))
    assert not d["ok"]
    assert any("fails closed" in r for r in d["reasons"])


def test_gate_pass_record_unblocks(tmp_path):
    # Record model id spelled "MiniMax-H3"; source row is "minimaxh3" —
    # normalization must bridge the gap (card: "e.g. MiniMax-H3").
    repo = _repo(tmp_path)
    (repo / gb10_smoke_gate.SMOKE_RECORDS_REL).write_text(
        json.dumps({"version": 1, "smokes": [_pass_record(repo)]}))
    d = gb10_smoke_gate.gate_decision(repo)
    assert d["ok"] is True, d["reasons"]


def _seed_records(repo, records):
    reg = repo / gb10_smoke_gate.SMOKE_RECORDS_REL
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps(records))
    return repo


def test_gate_blocks_record_for_wrong_payload(tmp_path):
    repo = _repo(tmp_path)
    rec = _pass_record(repo)
    rec["payload_sha256"] = "0" * 64  # a smoke pinned to some other payload
    d = gb10_smoke_gate.gate_decision(
        _seed_records(repo, {"version": 1, "smokes": [rec]}))
    assert not d["ok"]
    assert any("different payload" in r for r in d["reasons"])


def test_gate_blocks_failed_status(tmp_path):
    repo = _repo(tmp_path)
    rec = _pass_record(repo)
    rec["status"] = "fail"
    d = gb10_smoke_gate.gate_decision(
        _seed_records(repo, {"version": 1, "smokes": [rec]}))
    assert not d["ok"] and any("not a pass" in r for r in d["reasons"])


def test_gate_blocks_record_without_gb10_node(tmp_path):
    repo = _repo(tmp_path)
    rec = _pass_record(repo)
    del rec["gb10_node"]
    d = gb10_smoke_gate.gate_decision(
        _seed_records(repo, {"version": 1, "smokes": [rec]}))
    assert not d["ok"] and any("gb10_node" in r for r in d["reasons"])


def test_blocked_entries_only_for_requested_payload(tmp_path):
    repo = _repo(tmp_path)
    assert gb10_smoke_gate.blocked_entries(repo, ["hscc-roles"]) == {}
    blocked = gb10_smoke_gate.blocked_entries(repo, [ENTRY])
    assert set(blocked) == {ENTRY} and blocked[ENTRY]


# ── install_payload hook: the deployment half ────────────────────────────────

def test_install_blocks_gated_entry(tmp_path):
    repo = _repo(tmp_path)
    plugins = tmp_path / "plugins"
    s = install_payload.install_payload(repo, plugins, [ENTRY])
    assert s["gated"] and s["gated"][0]["entry"] == ENTRY
    assert ENTRY not in s["installed"]
    # Neither the staging copy nor the scannable extra dest was written.
    assert not (plugins / ENTRY).exists()
    assert not (plugins / "video_gen").exists()
    # The reason survived into the summary — main() re-emits it to stderr.
    assert any("minimaxh3" in r for r in s["gated"][0]["reasons"])


def test_install_proceeds_with_passing_record(tmp_path):
    repo = _repo(tmp_path)
    reg = repo / gb10_smoke_gate.SMOKE_RECORDS_REL
    reg.write_text(json.dumps({"version": 1,
                               "smokes": [_pass_record(repo)]}))
    plugins = tmp_path / "plugins"
    s = install_payload.install_payload(repo, plugins, [ENTRY])
    assert s["gated"] == []
    assert ENTRY in s["installed"]
    assert (plugins / "video_gen/openai_compat/__init__.py").is_file()


def test_gate_leaves_other_entries_untouched(tmp_path):
    repo = _repo(tmp_path)
    other = repo / "hscc-fake"
    other.mkdir()
    (other / "__init__.py").write_text("# fake plugin\n")
    plugins = tmp_path / "plugins"
    s = install_payload.install_payload(repo, plugins,
                                        [ENTRY, "hscc-fake"])
    assert s["gated"] and "hscc-fake" in s["installed"]
    assert (plugins / "hscc-fake/__init__.py").is_file()


def test_gate_inert_for_current_main_payload(tmp_path):
    # NO_CAPS_SOURCE mirrors the payload on main today: zero behaviour change
    # until an fl2va row actually lands (the human-owned merge chain).
    repo = _repo(tmp_path, source=NO_CAPS_SOURCE)
    plugins = tmp_path / "plugins"
    s = install_payload.install_payload(repo, plugins, [ENTRY])
    assert s["gated"] == [] and ENTRY in s["installed"]


def test_gated_exit_code_4_and_deduped_stderr(tmp_path, capsys):
    reason = "GB10-SMOKE-GATE: no GB10 smoke recorded for 'minimaxh3'"
    result = {"gated": [{"entry": ENTRY, "reasons": [reason]}],
              "profiles": [{"gated": [{"entry": ENTRY, "reasons": [reason]}]}]}
    with pytest.raises(SystemExit) as exc:
        install_payload._gated_exit(result)
    assert exc.value.code == 4
    err = capsys.readouterr().err
    assert err.count(reason) == 1  # printed once across primary + profiles


def test_gated_exit_clean_pass_returns(tmp_path, capsys):
    install_payload._gated_exit({"gated": [],
                                 "profiles": [{"gated": []}]})
    captured = capsys.readouterr()
    assert captured.err == ""


def test_gate_cli_reports_blocked(tmp_path, capsys):
    repo = _repo(tmp_path)
    with pytest.raises(SystemExit) as exc:
        gb10_smoke_gate.main(["--repo-root", str(repo)])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert '"ok": false' in out and "minimaxh3" in out
