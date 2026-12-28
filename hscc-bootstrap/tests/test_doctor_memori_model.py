"""The memori model-cache doctor row (t_f28a2f97).

Feature-side legs pinned against trees this suite creates (tmp cache dirs,
never ``~/.cache``): complete → green; incident posture (only
sentence_bert missing) → warn naming the file and the local repair; model
file missing → red with the ``--warm-model`` fix; no snapshot → red;
broken symlink → red, named. The pytest fence, the CHECK_NAME equality
with the doctor fallback constant, and the constant mirrors against
``memori_byodb/_cache_env.py`` (AST literals — no plugin import).
"""

import ast
from pathlib import Path

import doctor
import doctor_memori_model as dmm

REPO = Path(dmm.__file__).resolve().parents[1]
FILES = ("config.json", "model.onnx", "special_tokens_map.json",
         "tokenizer.json", "tokenizer_config.json")


def _seed(tmp_path, *, sentence=True, skip=(), rev="a" * 40):
    snap = tmp_path / dmm.MODEL_CACHE_DIRNAME / "snapshots" / rev
    snap.mkdir(parents=True)
    for f in FILES:
        if f not in skip:
            (snap / f).write_text("x\n", encoding="utf-8")
    if sentence:
        (snap / dmm.SENTENCE_BERT_NAME).write_text("{}\n", encoding="utf-8")
    return snap


def test_complete_cache_is_green(tmp_path):
    _seed(tmp_path)
    row = dmm.doctor_check(cache_dir=str(tmp_path))
    assert row["ok"] is True and row["fatal"] is False
    assert "complete" in row["detail"]


def test_incident_posture_warns_by_name(tmp_path):
    _seed(tmp_path, sentence=False)
    row = dmm.doctor_check(cache_dir=str(tmp_path))
    assert row["ok"] is False
    assert dmm.SENTENCE_BERT_NAME in row["detail"]
    assert "not on the hub" in row["fix"]


def test_missing_model_file_routes_to_the_warm(tmp_path):
    _seed(tmp_path, skip=["model.onnx"])
    row = dmm.doctor_check(cache_dir=str(tmp_path))
    assert row["ok"] is False
    assert "model.onnx" in row["detail"]
    assert "--warm-model" in row["fix"]


def test_no_snapshot_is_red(tmp_path):
    row = dmm.doctor_check(cache_dir=str(tmp_path / "nothing"))
    assert row["ok"] is False
    assert "no model snapshot" in row["detail"]


def test_broken_symlink_is_named(tmp_path):
    snap = _seed(tmp_path)
    (snap / "model.onnx").unlink()
    (snap / "model.onnx").symlink_to("../../blobs/never")
    row = dmm.doctor_check(cache_dir=str(tmp_path))
    assert row["ok"] is False and "model.onnx" in row["detail"]


def test_row_never_raises_on_garbage(tmp_path):
    weird = tmp_path / "file"
    weird.write_text("not a cache\n", encoding="utf-8")
    row = dmm.doctor_check(cache_dir=str(weird))
    assert row["ok"] is False  # no snapshot readable — red, not a crash


def test_refuses_inside_pytest_without_a_fixture():
    row = dmm.doctor_check()
    assert row["ok"] is False
    assert "pytest" in row["detail"] and "_memori_model_cache_check" in \
        row["detail"]


def test_root_alias_reads_the_fixture_tree(tmp_path):
    """run_doctor hands nothing (row_kwargs=()); a suite addresses the
    fixture via ``root=`` exactly like the other memori row."""
    row = dmm.doctor_check(root=str(tmp_path))
    assert row["ok"] is False and "no model snapshot" in row["detail"]


# ── pins ───────────────────────────────────────────────────────────────────

def test_fallback_name_equals_module_check_name():
    assert doctor._MEMORI_MODEL_CACHE_CHECK_NAME == dmm.CHECK_NAME


def _literal(py: Path, name: str):
    tree = ast.parse(py.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if getattr(target, "id", "") == name:
                    return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not in {py}")


def test_mirrored_constants_cannot_drift_from_the_plugin():
    src = REPO / "memori_byodb" / "_cache_env.py"
    assert _literal(Path(dmm.__file__), "MODEL_CACHE_DIRNAME") == \
        _literal(src, "MODEL_CACHE_DIRNAME")
    assert list(_literal(Path(dmm.__file__), "SNAPSHOT_FILES")) == \
        list(_literal(src, "SNAPSHOT_FILES"))
    assert _literal(Path(dmm.__file__), "SENTENCE_BERT_NAME") == \
        _literal(src, "SENTENCE_BERT_FILENAME")
    assert _literal(Path(dmm.__file__), "FASTEMBED_CACHE_DIR_ENV") == \
        _literal(src, "FASTEMBED_CACHE_DIR_ENV")
