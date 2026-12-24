"""Keep the memori SDK in every Hermes-managed Python environment (t_4b0e7956).

Hermes runs its gateway, REPLs and workers from package-manager environments
(``$HERMES_HOME/installs/<id>/environments/<env>/venv``), not from
``hermes-agent/venv``. Those environments are rebuilt on update and never carry
the memori SDK, so the memori_byodb memory provider failed to start on every
session ("Memori SDK dependency missing: memori") and no profile had memory.

The SDK cannot be declared in the plugin manifest: memori 3.3.6 (the latest)
pins ``protobuf<6`` while Hermes's Google libraries need ``protobuf>=6.33.5``,
so a resolver build would refuse the whole environment. The local BYODB path
(SQLite + fastembed + the local augmentation LLM) never imports protobuf, so the
SDK goes in with ``--no-deps`` next to its other runtime dependencies, pinned.

  ensure_memori_sdk.py            report what is missing (JSON)
  ensure_memori_sdk.py --apply    install where missing

An import that succeeds says nothing about whether the BYODB client actually
works, so every environment that passes the import check is additionally
smoked: one synthetic fact is written to a throwaway SQLite file in a temp
directory and recalled back (t_0aba2428). A smoke failure is a warning, never
an install failure: it does not move ``ok`` or the exit code.

An empty sweep is the opposite of a smoke failure and of a full report: it is
a hard fail. A run that resolves zero environments used to exit 0 with
``environments: []`` — a green indistinguishable from "every environment is
covered", which is exactly how a memori outage stayed silent (t_20a3273d).
It now fails non-zero under the named ``NO_ENVS_ERROR``, and the bootstrap
stage treats that class as fatal rather than a warning.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

#: memori's runtime dependencies other than protobuf; every other requirement it
#: declares (aiohttp, botocore, numpy, requests) is already in a Hermes env.
PINS = ("memori==3.3.6", "faiss-cpu==1.16.0", "grpcio==1.85.3", "pyfiglet==1.0.4")

Runner = Callable[[list[str]], subprocess.CompletedProcess]

#: Name of the empty-sweep hard fail. The bootstrap stage greps for this
#: token to tell "install layout wrong / nothing reachable" (fatal) from a
#: per-environment install failure (warn). Keep the two spellings in sync —
#: test_bootstrap_memori_stage.py pins the stage against THIS constant.
NO_ENVS_ERROR = "no-environments-resolved"


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=600)  # noqa: S603


def environments(hermes_home: Path) -> list[Path]:
    """Interpreters of every managed environment, current and side generations.

    Install roots marked ``test-environment`` belong to Hermes's own test runs
    (worktrees, CI checkouts), not to the live install: they are left alone.
    """
    found = sorted(hermes_home.glob("installs/*/environments/*/venv/bin/python"))
    return [p for p in found if p.exists() and not (p.parents[4] / "test-environment").exists()]


def has_sdk(python: Path, run: Runner = _run) -> bool:
    res = run([str(python), "-I", "-c", "import memori.embeddings"])
    return res.returncode == 0


#: The single synthetic fact the smoke writes to its throwaway database.
SMOKE_FACT = "The haddock pilot wears a tiny red cap."

#: Program run under each live environment's own interpreter as
#: ``python -I -c SMOKE_SOURCE <db-path>``. It mirrors the plugin's own BYODB
#: wiring (``memori_byodb/_client.py`` setup, ``local_augmentation.py`` driver
#: writes; recall embeds the query with the SDK default model unless
#: MEMORI_EMBEDDINGS_MODEL says otherwise), writes exactly one fact, and
#: exits 0 only when the recall round-trip returns it. Touches nothing
#: outside the database path it is handed: never the live db, the live
#: config or ~/.hermes. An embedded string, like the import check above, so
#: the step stays one self-contained file.
SMOKE_SOURCE = f"""\
import os
import sys

db_path = sys.argv[1]
fact = {SMOKE_FACT!r}
model = os.environ.get('MEMORI_EMBEDDINGS_MODEL', 'all-MiniLM-L6-v2')

# fastembed's default cache is the RELATIVE .fastembed_cache — the cwd of
# whichever process loads the model. Pin the provider's own rule (see
# memori_byodb/_cache_env.py): an explicit FASTEMBED_CACHE_DIR always wins,
# the fallback is the host-global ~/.cache/fastembed the provider already
# warms, so a smoke from a bare environment never mints an 87 MB cache copy
# in the caller's cwd and a warm host costs no extra download.
os.environ.setdefault('FASTEMBED_CACHE_DIR', os.path.join(os.path.expanduser('~'), '.cache', 'fastembed'))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from memori import Memori
from memori.embeddings import embed_texts

engine = create_engine('sqlite:///' + db_path)
client = Memori(conn=sessionmaker(bind=engine))
client.attribution('hscc-bootstrap-smoke', 'bootstrap')
client.config.storage.build()
driver = client.config.storage.driver
entity_id = driver.entity.create('hscc-bootstrap-smoke')
conversation_id = driver.conversation.create('hscc-bootstrap-smoke', 30)
vectors = embed_texts([fact], model=model)
driver.entity_fact.create(entity_id, [fact], [list(vectors[0])], conversation_id)
recalled = client.recall('what does the haddock pilot wear', limit=5)
sys.exit(0 if fact in str(recalled) else 1)
"""


def smoke_byodb(python: Path, run: Runner = _run,
                tmp_parent: str | os.PathLike | None = None) -> bool:
    """Write+recall round-trip against a throwaway database. True = ok.

    The database lives in a private temp directory that is removed again, so
    a smoke run cannot reach the live ``memori_byodb.db``, the live config
    or ``~/.hermes``. Any failure — a non-zero exit, a timeout, a runner
    error — is reported as False: a working import with a broken client must
    warn, not raise.
    """
    base = tempfile.mkdtemp(prefix="memori-sdk-smoke-", dir=tmp_parent)
    try:
        db = os.path.join(base, "memori-smoke.db")
        try:
            res = run([str(python), "-I", "-c", SMOKE_SOURCE, db])
            return res.returncode == 0
        except Exception:
            return False
    finally:
        shutil.rmtree(base, ignore_errors=True)


def install(python: Path, run: Runner = _run, uv: str | None = None) -> subprocess.CompletedProcess:
    uv = uv if uv is not None else shutil.which("uv")
    if uv:
        return run([uv, "pip", "install", "--quiet", "--python", str(python), "--no-deps", *PINS])
    return run([str(python), "-m", "pip", "install", "--quiet", "--no-deps", *PINS])


def ensure(hermes_home: Path, *, apply: bool, run: Runner = _run, uv: str | None = None,
           smoke: bool = False) -> dict:
    """Report (and with ``apply``, repair) every managed environment.

    ``smoke=True`` runs the write+recall smoke for every environment whose
    import check passes; failures are appended to ``report["warnings"]`` and
    leave ``report["ok"]`` — and the exit code — untouched. With
    ``smoke=False`` (the default) the report is exactly what it was before
    the smoke existed.
    """
    report: dict = {"environments": [], "ok": True}
    if smoke:
        report["warnings"] = []
    envs = environments(hermes_home)
    if not envs:
        report["ok"] = False
        report["error"] = (
            f"{NO_ENVS_ERROR}: no Hermes-managed environments under {hermes_home} "
            "(installs/*/environments/*/venv/bin/python) — nothing to check or "
            "install; an empty sweep is a failure, not a pass")
        return report
    for python in envs:
        env = {"python": str(python)}
        if has_sdk(python, run):
            env["status"] = "present"
        elif not apply:
            env["status"] = "missing"
        else:
            res = install(python, run, uv)
            if res.returncode == 0 and has_sdk(python, run):
                env["status"] = "installed"
            else:
                env["status"] = "failed"
                env["error"] = (res.stderr or res.stdout or "").strip()[-400:]
                report["ok"] = False
        if smoke and env["status"] in ("present", "installed"):
            env["smoke"] = "ok" if smoke_byodb(python, run) else "fail"
            if env["smoke"] == "fail":
                report["warnings"].append(
                    f"memori import ok but the write+recall smoke failed for {python}")
        report["environments"].append(env)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="install where missing (default: report only)")
    ap.add_argument("--hermes-home", default=os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    args = ap.parse_args(argv)
    report = ensure(Path(args.hermes_home).expanduser(), apply=args.apply, smoke=True)
    for warning in report.get("warnings", []):
        print(f"WARN {warning}", file=sys.stderr)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
