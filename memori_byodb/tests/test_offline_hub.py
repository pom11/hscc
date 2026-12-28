"""The card's legs, with a REAL hub in a SEPARATE process (t_f28a2f97).

memori holds the Python lock across hub connects — a fake hub in this
process would freeze pytest on the very posture these legs test — so
``fake_hub.py`` and ``offline_child.py`` run as children.

  A. warm cache + RECORDING hub: the worker START (model-cache status,
     then ``provider.initialize`` end-to-end) issues ZERO hub requests.
  B. cold cache + BLACKHOLE hub (accepts nothing; a connect hangs
     forever): the worker start returns memory-OFF in well under the
     card's 10 s bar — the gate never connects, so the blackhole never
     matters. Remove the gate and this child hangs into the timeout.
  C. incident posture (complete mirror MINUS sentence_bert_config.json)
     + RECORDING hub: the check repairs, and the START after it is still
     zero-request — this is precisely the 09:02 posture that froze every
     worker for minutes per start.

MEASURED, deliberately not asserted here: the first ``embed_texts`` call
re-validates ``model.onnx`` (3 GETs) even on the real, warm host cache —
per-call revalidation is a separate finding, filed to the upstream text,
NOT part of the start-path fix.

These legs need the real ~90 MB model, so they run only on a host whose
shared fastembed cache is already complete; everywhere else they skip.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _cache_env

HERE = Path(__file__).parent
CHILD = HERE / "offline_child.py"
HUB = HERE / "fake_hub.py"
REPO_ROOT = Path(_cache_env.__file__).resolve().parents[1]

GATE_BAR_S = 10.0       # the card's bar for a worker start with a hung hub
START_BAR_S = 20.0      # warm start: SDK import + 90 MB model load from disk


def _sdk_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("memori") is not None


def _real_cache_complete() -> bool:
    """Pure READ of the host cache — these legs must never write the
    operator's real cache (no repair side effect in a probe)."""
    real = _cache_env.shared_cache_dir()
    snap = _cache_env.pick_snapshot(real)
    if snap is None:
        return False
    return all((snap / name).exists()
               for name in (*_cache_env.SNAPSHOT_FILES,
                            _cache_env.SENTENCE_BERT_FILENAME))


requires_real_model = pytest.mark.skipif(
    not (_sdk_available() and _real_cache_complete()),
    reason="needs the memori SDK and a host fastembed cache already "
           "downloaded (no 90 MB fetch in CI)")


def _mirror(real: Path, dest: Path) -> Path:
    """Copy the cache tree preserving symlinks; hardlink the blobs so the
    mirror costs nothing."""
    for dirpath, dirnames, filenames in os.walk(real):
        rel = Path(dirpath).relative_to(real)
        (dest / rel).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            src = Path(dirpath) / name
            dst = dest / rel / name
            if src.is_symlink():
                os.symlink(os.readlink(src), dst)
            elif not dst.exists():
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)
    return dest


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_hub(tmp_path, mode: str):
    port = _free_port()
    argv = [sys.executable, str(HUB), mode, str(port)]
    log = tmp_path / "hub-requests.log"
    if mode == "record":
        argv.append(str(log))
    proc = subprocess.Popen(argv)  # noqa: S603 — own test-support script
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:  # pragma: no cover - a hub that never binds is an env fault
        proc.kill()
        pytest.fail("fake hub did not come up")
    return proc, port, log


def _child_env(tmp_path: Path, shim: Path, cache: Path, port: int) -> dict:
    env = {
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
        "PATH": os.defpath + os.pathsep + "/usr/bin:/bin",
        "PYTHONPATH": str(shim),
        "PYTHONDONTWRITEBYTECODE": "1",
        "FASTEMBED_CACHE_DIR": str(cache),
        "HF_HOME": str(tmp_path / "hf"),
        "HF_ENDPOINT": f"http://127.0.0.1:{port}",
    }
    for var in ("VIRTUAL_ENV", "SYSTEMROOT", "TMPDIR", "SSL_CERT_FILE"):
        if var in os.environ:
            env[var] = os.environ[var]
    return env


def _shim(tmp_path: Path) -> Path:
    shim = tmp_path / "provider-shim"
    shim.mkdir(parents=True, exist_ok=True)
    link = shim / "memori_byodb"
    if not link.exists():
        link.symlink_to(REPO_ROOT / "memori_byodb", target_is_directory=True)
    return shim


def _config_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "memori_byodb.json").write_text(json.dumps({
        "entityId": "offline-leg", "projectId": "leg",
        "dbPath": str(home / "memori.db"),
    }), encoding="utf-8")
    return home


def _run_child(mode: str, tmp_path: Path, extra: list[str], env: dict,
               timeout: float) -> dict:
    proc = subprocess.run(
        [sys.executable, str(CHILD), mode, *extra],
        cwd=tmp_path, env=env, capture_output=True, text=True,
        timeout=timeout,
    )
    assert proc.returncode == 0, proc.stderr[-1200:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _assert_zero_requests(log: Path) -> None:
    text = log.read_text() if log.exists() else ""
    assert text == "", "worker START touched the hub:\n" + text


@pytest.fixture()
def mirror(tmp_path) -> Path:
    return _mirror(_cache_env.shared_cache_dir(), tmp_path / "cache-mirror")


@requires_real_model
def test_warm_cache_worker_start_zero_requests(tmp_path, mirror):
    hub, port, log = start_hub(tmp_path, "record")
    try:
        env = _child_env(tmp_path, _shim(tmp_path), mirror, port)
        status = _run_child("status", tmp_path, [], env, timeout=120)
        assert status["ready"] is True and status["repaired"] is False
        _assert_zero_requests(log)
        out = _run_child("initialize", tmp_path,
                         [str(_config_home(tmp_path))], env, timeout=240)
        assert out["client_none"] is False, "warm cache must keep memory ON"
        assert out["elapsed"] < START_BAR_S, out
        _assert_zero_requests(log)
    finally:
        hub.kill()


@requires_real_model
def test_cold_cache_worker_start_under_blackhole_hub(tmp_path):
    """THE card leg: a hub that accepts nothing must not delay the start by
    more than 10 s. If the gate were removed, this child would reach the
    SDK and hang into the subprocess timeout."""
    home = _config_home(tmp_path)
    cold = tmp_path / "cold-cache"
    cold.mkdir()

    hub, port, _log = start_hub(tmp_path, "blackhole")
    try:
        env = _child_env(tmp_path, _shim(tmp_path), cold, port)
        out = _run_child("initialize", tmp_path, [str(home)], env, timeout=60)
        assert out["client_none"] is True, "memory must be OFF, not built"
        assert "no snapshot" in out["reason"]
        assert out["elapsed"] < GATE_BAR_S, (
            f"worker start took {out['elapsed']:.1f}s under a hung hub "
            f"(bar {GATE_BAR_S}s)")
    finally:
        hub.kill()


@requires_real_model
def test_incident_posture_repairs_then_starts_zero_request(tmp_path, mirror):
    """The 09:02 posture — real download minus the one file the hub cannot
    supply. Before the fix, the SDK construction INSIDE initialize is what
    re-requested that file and hung without network; after it, the status
    check writes the file locally and the start is zero-request."""
    snap = _cache_env.pick_snapshot(mirror)
    (snap / _cache_env.SENTENCE_BERT_FILENAME).unlink()

    hub, port, log = start_hub(tmp_path, "record")
    try:
        env = _child_env(tmp_path, _shim(tmp_path), mirror, port)
        status = _run_child("status", tmp_path, [], env, timeout=120)
        assert status["ready"] is True and status["repaired"] is True
        _assert_zero_requests(log)
        out = _run_child("initialize", tmp_path,
                         [str(_config_home(tmp_path))], env, timeout=240)
        assert out["client_none"] is False
        assert out["elapsed"] < START_BAR_S, out
        _assert_zero_requests(log)
    finally:
        hub.kill()
