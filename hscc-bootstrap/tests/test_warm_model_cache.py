"""``warm_model_cache`` — the ONE place the model download may run (t_f28a2f97).

A worker never downloads the embedding model (the provider gate refuses SDK
construction on an incomplete cache — the memori hub-connect-under-GIL
incident). Bootstrap owns the fetch instead, and these tests pin its
contract WITHOUT a network or a child process: every ``run`` is a fake.

The legs: success repairs the sentence_bert file of the just-warmed
snapshot; a refused write or a missing snapshot degrades, never raises; a
timeout is a NAMED degraded state (memory off for workers, no hang); the
child argv is honest (own interpreter, ``-I``, cache dir passed); and the
mirrored constants cannot drift from the plugin's own.
"""

import ast
import json
import subprocess
from pathlib import Path

import ensure_memori_sdk as ems

REPO = Path(ems.__file__).resolve().parents[1]
REV = "a" * 40


def _snapshots(cache: Path) -> Path:
    snap = cache / ems.MODEL_CACHE_DIRNAME / "snapshots" / REV
    snap.mkdir(parents=True, exist_ok=True)
    return snap


class _Res:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class _Recorder:
    def __init__(self, res=None, raise_exc=None):
        self.res, self.raise_exc, self.calls = res or _Res(), raise_exc, []

    def __call__(self, argv, timeout=None):
        self.calls.append((argv, timeout))
        if self.raise_exc:
            raise self.raise_exc
        return self.res


def test_warm_success_repairs_the_snapshot(tmp_path):
    cache = tmp_path / "fc"
    snap = _snapshots(cache)

    result = ems.warm_model_cache(Path("/venv/bin/python"), run=_Recorder(),
                                  cache_dir=cache)

    assert result["status"] == "warm"
    assert result["repaired"] is True
    target = snap / ems.SENTENCE_BERT_NAME
    assert target.read_text(encoding="utf-8") == ems.SENTENCE_BERT_TEXT
    assert not list(snap.glob(".*"))  # atomic replace, no litter


def test_existing_file_never_clobbered(tmp_path):
    cache = tmp_path / "fc"
    snap = _snapshots(cache)
    (snap / ems.SENTENCE_BERT_NAME).write_text("someone's truth\n")

    result = ems.warm_model_cache(Path("/venv/bin/python"), run=_Recorder(),
                                  cache_dir=cache)

    assert result["status"] == "warm"
    assert result["repaired"] is False
    assert (snap / ems.SENTENCE_BERT_NAME).read_text() == "someone's truth\n"


def test_failure_is_named_not_raised(tmp_path):
    recorder = _Recorder(_Res(returncode=1, stderr="OSError: hub unreachable"))

    result = ems.warm_model_cache(Path("/venv/bin/python"), run=recorder,
                                  cache_dir=tmp_path / "fc")

    assert result["status"] == "failed"
    assert "hub unreachable" in result["warning"]
    assert "memory-off" in result["warning"]


def test_timeout_is_a_named_degraded_state(tmp_path):
    recorder = _Recorder(raise_exc=subprocess.TimeoutExpired(["x"], 600))

    result = ems.warm_model_cache(Path("/venv/bin/python"), run=recorder,
                                  cache_dir=tmp_path / "fc", timeout=600)

    assert result["status"] == "timeout"
    assert "OFF" in result["warning"]      # workers stay memory-off
    assert "600" in result["warning"]      # the limit is named


def test_no_snapshot_warms_nothing_to_repair(tmp_path):
    result = ems.warm_model_cache(Path("/venv/bin/python"), run=_Recorder(),
                                  cache_dir=tmp_path / "empty")

    assert result["status"] == "warm"
    assert result["repaired"] is False  # nothing written where no model is


def test_child_argv_is_honest(tmp_path):
    recorder = _Recorder()
    ems.warm_model_cache(Path("/venv/bin/python"), run=recorder,
                         cache_dir=tmp_path / "fc")

    (argv, timeout), = recorder.calls
    assert argv[0] == "/venv/bin/python" and argv[1] == "-I"
    assert argv[2] == "-c" and argv[3] == ems.WARM_SOURCE
    assert argv[4] == str(tmp_path / "fc")
    assert timeout == ems.MODEL_WARM_TIMEOUT_SECS
    # The child must pin the cache itself — a bare env would default to the
    # RELATIVE .fastembed_cache (the t_317a0f30 bug class).
    assert "FASTEMBED_CACHE_DIR" in ems.WARM_SOURCE


def test_main_warm_without_launcher_env_exits_1(tmp_path, monkeypatch,
                                                capsys):
    monkeypatch.setattr(ems, "environments", lambda home: [])

    rc = ems.main(["--warm-model", "--hermes-home", str(tmp_path)])

    assert rc == 1
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["status"] == "skipped"


# ── the mirror cannot drift from the plugin's constants ────────────────────

def _literal(py: Path, name: str):
    tree = ast.parse(py.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if getattr(target, "id", "") == name:
                    return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {py}")


def test_sentence_bert_mirror_matches_the_plugin():
    assert _literal(Path(ems.__file__), "SENTENCE_BERT_TEXT") == _literal(
        REPO / "memori_byodb" / "_cache_env.py",
        "SENTENCE_BERT_CONFIG_TEXT")


def test_names_mirror_the_plugin():
    assert _literal(Path(ems.__file__), "SENTENCE_BERT_NAME") == _literal(
        REPO / "memori_byodb" / "_cache_env.py", "SENTENCE_BERT_FILENAME")
    assert _literal(Path(ems.__file__), "MODEL_CACHE_DIRNAME") == _literal(
        REPO / "memori_byodb" / "_cache_env.py", "MODEL_CACHE_DIRNAME")
