"""fl2va smoke record store + doctor row (t_56a587d0).

Two roles pinned here (the skill's two-leg shape in one small file):
1. the feature side — the record store the plugin gate reads through a
   copied reader; the pins here are the WRITE side and the cross-file
   drift-pins onto the plugin's copy;
2. the bootstrap side — the doctor row's name equality and the card's
   INFO-only law (fatal False on every path, unreadable store included).

Nothing here reads the operator's HOME: every read/write goes through an
explicit ``root=``/``path=`` (the module's own fence makes a root-less
doctor_check inside a pytest process an ERROR, pinned below).
"""

import json
import os
from pathlib import Path

import doctor
import fl2va_smoke

PLUGIN_PATH = (Path(__file__).resolve().parents[2]
               / "install" / "hscc-plugins" / "video_gen" / "openai_compat"
               / "__init__.py")


# ── store: path, roundtrip, fail-closed ──────────────────────────────────────

def test_default_path_is_the_hscc_root_not_state(tmp_path, monkeypatch):
    """The file lives at the ``.hscc`` ROOT (activity.json precedent), never
    under ``state/`` — a one-shot record in ``state/`` inherits the stream
    freshness sweep and reads ``stale`` forever on a healthy box."""
    monkeypatch.setenv("HOME", str(tmp_path))
    p = fl2va_smoke.default_records_path()
    assert p == os.path.join(str(tmp_path), ".hscc",
                             "video_gen_fl2va_smoke.json")
    assert os.sep + "state" + os.sep not in p


def test_missing_store_unlocks_nothing(tmp_path):
    path = fl2va_smoke.records_path(root=str(tmp_path))
    records, error = fl2va_smoke.load_records(path)
    assert records == [] and error is None
    assert fl2va_smoke.has_passing_smoke("MiniMax-H3", path=path) is False


def test_roundtrip_unlocks_by_normalized_alias(tmp_path):
    root = str(tmp_path)
    fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2", root=root)
    # Served aliases of the same normalized id are the same model.
    assert fl2va_smoke.has_passing_smoke("minimax_h3", root=root) is True
    assert fl2va_smoke.has_passing_smoke("Wan2.2-T2V-A14B", root=root) is False


def test_replace_same_model_keeps_others(tmp_path):
    root = str(tmp_path)
    path = fl2va_smoke.records_path(root=root)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "smokes": [
            {"model": "other", "status": "pass"},
            {"model": "MiniMax-H3", "status": "fail"}]}, fh)
    fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2", root=root)
    doc = json.loads(open(path, encoding="utf-8").read())
    assert [r["model"] for r in doc["smokes"]] == ["other", "MiniMax-H3"]
    assert doc["smokes"][-1]["status"] == "pass"


def test_fail_status_never_unlocks(tmp_path):
    path = os.path.join(str(tmp_path), "r.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "smokes": [
            {"model": "MiniMax-H3", "status": "fail"}]}, fh)
    assert fl2va_smoke.has_passing_smoke("MiniMax-H3", path=path) is False


def test_corrupt_store_is_an_error_and_unlocks_nothing(tmp_path):
    path = os.path.join(str(tmp_path), "r.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    records, error = fl2va_smoke.load_records(path)
    assert records == [] and error is not None
    assert fl2va_smoke.has_passing_smoke("MiniMax-H3", path=path) is False


def test_writer_refuses_to_clobber_an_unreadable_store(tmp_path):
    path = os.path.join(str(tmp_path), "r.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{not json")
    before = open(path, encoding="utf-8").read()
    try:
        fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2", path=path)
        raise AssertionError("must raise — a promise that failed to land")
    except ValueError:
        pass
    assert open(path, encoding="utf-8").read() == before


def test_failed_replace_leaves_previous_doc_and_no_tmp(tmp_path,
                                                       monkeypatch):
    fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2",
                                  root=str(tmp_path))
    path = fl2va_smoke.records_path(root=str(tmp_path))
    before = open(path, encoding="utf-8").read()

    def boom(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(os, "replace", boom)
    try:
        fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2",
                                      root=str(tmp_path))
    except OSError:
        pass
    assert open(path, encoding="utf-8").read() == before
    assert not [f for f in os.listdir(tmp_path) if f.endswith(".tmp")]


def test_neighbour_files_survive(tmp_path):
    root = tmp_path
    (root / "activity.json").write_text('{"kept": true}', encoding="utf-8")
    fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2", root=str(root))
    assert (root / "activity.json").read_text(encoding="utf-8") \
        == '{"kept": true}'


def test_record_carries_a_label_never_a_host(tmp_path):
    rec = fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2",
                                        notes="clean prose",
                                        root=str(tmp_path))
    assert "dgx-spark-2" in json.dumps(rec)
    assert set(rec) == {"model", "status", "task_type", "gb10_node",
                        "recorded_at", "notes"}


def test_normalize_matches_the_plugin_table_law():
    """Same behaviour as the plugin's ``_normalize_model`` (dots kept for
    versions); the alias-crossing behaviour is pinned live in
    test_video_gen_openai_compat.py."""
    assert fl2va_smoke.normalize_model("MiniMax-H3") == "minimaxh3"
    assert fl2va_smoke.normalize_model("ltx2.5-prod") == "ltx2.5prod"
    assert fl2va_smoke.normalize_model(None) == ""


def test_plugin_reader_pinned_to_this_store():
    """The plugin copies the two constants (payload ships standalone). Pin
    the copy so a rename here reddens BEFORE a silently-blind reader."""
    src = open(PLUGIN_PATH, encoding="utf-8").read()
    assert f'_FL2VA_SMOKE_FILE = "{fl2va_smoke.RECORDS_FILE}"' in src
    assert 'os.path.join("~", ".hscc", _FL2VA_SMOKE_FILE)' in src


# ── doctor: INFO only, every path ─────────────────────────────────────────────

def test_doctor_row_name_matches_the_fallback():
    assert doctor._FL2VA_SMOKE_CHECK_NAME == fl2va_smoke.CHECK_NAME


def test_doctor_absent_store_is_info_green(tmp_path):
    v = fl2va_smoke.doctor_check(root=str(tmp_path))
    assert v["ok"] is True and v["fatal"] is False
    assert "scripts/gb10_fl2va_smoke.py" in v["detail"]


def test_doctor_lists_records_by_status(tmp_path):
    fl2va_smoke.write_pass_record("MiniMax-H3", "dgx-spark-2",
                                  root=str(tmp_path))
    v = fl2va_smoke.doctor_check(root=str(tmp_path))
    assert v["ok"] is True and v["fatal"] is False
    assert "1 fl2va smoke record(s)" in v["detail"]
    assert "MiniMax-H3 pass" in v["detail"]


def test_doctor_unreadable_store_warns_never_fatals(tmp_path):
    path = os.path.join(str(tmp_path), fl2va_smoke.RECORDS_FILE)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{oops")
    v = fl2va_smoke.doctor_check(root=str(tmp_path))
    assert v["ok"] is False and v["fatal"] is False
    assert "unreadable" in v["detail"]


def test_doctor_fence_refuses_a_rootless_read():
    """In-suite, the ONE read this row performs is the OPERATOR's
    ``~/.hscc`` — a root-less call is an ERROR naming the seam, never a
    silent pass and never a real read."""
    v = fl2va_smoke.doctor_check()
    assert v["ok"] is False and v["fatal"] is False
    assert "root" in v["detail"] or "_fl2va_smoke_check" in v["detail"]
