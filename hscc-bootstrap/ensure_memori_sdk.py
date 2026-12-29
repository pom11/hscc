"""Keep the memori SDK in the Hermes-managed environment the live launcher runs.

Hermes runs its gateway, REPLs and workers from the dependency generation its
launcher selects for the runtime checkout — ``$HERMES_HOME/installs/<install_key
(checkout)>/environments/<env>/venv``, recorded in that install's
``facts.json`` — not from ``hermes-agent/venv``. Those environments are rebuilt
on update and never carry the memori SDK, so the memori_byodb memory provider
failed to start on every session ("Memori SDK dependency missing: memori") and
no profile had memory.

The SDK cannot be declared in the plugin manifest: memori 3.3.6 (the latest)
pins ``protobuf<6`` while Hermes's Google libraries need ``protobuf>=6.33.5``,
so a resolver build would refuse the whole environment. The SDK goes in with
``--no-deps`` next to its other runtime dependencies, pinned — protobuf
included and at an exact tag, so no resolver can ever move it: the memori
chain imports ``google.protobuf`` even on the local BYODB path
(measured 2026-12-24, t_36a13d5f).

  ensure_memori_sdk.py            report what is missing (JSON)
  ensure_memori_sdk.py --apply    install where missing

The ensure set is six NAMED packages: memori, faiss-cpu, grpcio, pyfiglet,
protobuf and orchpad (t_28e86fe7). orchpad is otherwise only ever installed
at bootstrap
(``install_orchpad.py``), so an env rebuilt by a Hermes update lost it with
nothing to repair it — an env missing it reads healthy while every
orchestrator surface is gone. Its pip-install obeys
``install_orchpad.package_install_refused``: under
``HSCC_ORCHPAD_NO_PACKAGE`` an install may never leave the run's Hermes root,
and a refused orchpad is reported (``missing_packages`` +
``orchpad_refused``), never forced.

An import that succeeds says nothing about whether the BYODB client actually
works, so every environment that passes the import check is additionally
smoked: one synthetic fact is written to a throwaway SQLite file in a temp
directory and recalled back (t_0aba2428). A smoke failure is a warning, never
an install failure: it does not move ``ok`` or the exit code.

An empty sweep is the opposite of a smoke failure and of a full report, and
it has two named shapes with opposite handling (t_20a3273d, split by
t_5618ce8a). A MANAGED Hermes (published ``<checkout>/.hermes/bin/hermes``)
whose environment does not resolve is a hard fail — it used to exit 0 with
``environments: []``, a green indistinguishable from "every environment is
covered", which is how a memori outage stayed silent
(``NO_ENVS_ERROR``). No managed launcher anywhere on the ladder is a
different fact: an older or hand-made install, where the memory provider is
simply off and ``hscc bootstrap`` is a legitimate UPDATE run
(``NOT_MANAGED_ERROR`` — the bootstrap stage warns and goes on).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

#: memori's runtime dependencies a Hermes env may or may not carry. Every
#: OTHER requirement it declares (aiohttp, botocore, numpy, requests) ships
#: with the runtime sync itself — PM builds every payload venv with the full
#: extras closure (``--all-packages --all-extras``, t_36a13d5f), which pulls
#: botocore via bedrock and protobuf via the google families; measured on
#: every live memori-carrying environment and a fresh v1.1.0 runtime-posture
#: sync alike. protobuf still rides pinned at 6.33.6 — the exact version
#: every live runtime venv ships — because memori's package-init chain
#: imports google.protobuf and memori's own metadata pins ``protobuf<6``.
#: Never a range here: a resolver free to move protobuf is a resolver free
#: to downgrade it past that ``<6`` and break Hermes' google-api-core.
MEMORI_PINS = ("memori==3.3.6", "faiss-cpu==1.16.0", "grpcio==1.85.3",
               "pyfiglet==1.0.4", "protobuf==6.33.6")

#: The orchestrator's pad (t_28e86fe7). Bootstrap installs it via
#: ``install_orchpad.py``, but ONLY at bootstrap: an env rebuilt by a Hermes
#: update lost it and every orchestrator surface then died with no row
#: noticing — the same class of loss as memori itself. The tag is owned by
#: install_orchpad.PIN (a test pins the parity); a tag, never a branch.
ORCHPAD_PIN = "orchpad @ git+https://github.com/pom11/orchpad@v0.3.1"

#: The named six-package ensure set.
PINS = MEMORI_PINS + (ORCHPAD_PIN,)

Runner = Callable[[list[str]], subprocess.CompletedProcess]

#: Name of the empty-sweep hard fail: a MANAGED Hermes (the launcher
#: ``<checkout>/.hermes/bin/hermes`` pm publishes exists for the runtime
#: checkout) whose environment does not resolve. The bootstrap stage greps
#: for this token to tell "install layout wrong / nothing reachable"
#: (fatal) from a per-environment install failure (warn). Keep the two
#: spellings in sync — test_bootstrap_memori_stage.py pins the stage
#: against THIS constant.
NO_ENVS_ERROR = "no-environments-resolved"

#: Name of the OTHER empty sweep (t_5618ce8a): no managed launcher on any
#: homes-ladder candidate at all — an older or hand-made Hermes install.
#: environments()=[] is legitimate for that user (there is no pm-managed
#: runtime to carry the SDK; the memory provider is simply off), and they
#: run ``hscc bootstrap`` to UPDATE hscc — dying here would strand every
#: later stage of an update that has nothing to do with memori. The
#: bootstrap stage greps this token too: it warns, loudly, and goes on.
NOT_MANAGED_ERROR = "hermes-not-managed"


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=600)  # noqa: S603


def _launcher_venv(install_root: Path) -> Path | None:
    """The venv the launcher selects from this install root, or ``None``.

    Hermes's launcher resolves its interpreter from the install's
    ``facts.json`` (``packages.venv.environment``), the same record
    ``pm.environments._read_recorded_venv`` follows: an absolute path inside
    the install's ``environments/``, its ``pyvenv.cfg`` present. That record,
    not the ``test-environment`` marker, is what a live gateway/REPL process
    actually runs — the v1.0.8 cutover put the marker on the LIVE install
    while facts.json still named a working env, and trusting the marker lost
    memori everywhere. A missing/corrupt record is simply "no launcher env":
    repair is idempotent, and the next real selection rewrites it.
    """
    try:
        data = json.loads((install_root / "facts.json").read_text(encoding="utf-8-sig"))
        value = data["packages"]["venv"]["environment"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(value, str):
        return None
    try:
        venv = Path(value).resolve()
        generations = (install_root / "environments").resolve()
    except OSError:
        return None
    if not venv.is_relative_to(generations) or not (venv / "pyvenv.cfg").is_file():
        return None
    return venv


def _install_state_dir(hermes_home: Path, agent_dir: Path) -> Path:
    """``installs/<install_key(checkout)>`` — the state folder pm resolves for
    a checkout (pm.environments.install_key: sha256 of the resolved checkout
    path, first 16 hex digits)."""
    key = hashlib.sha256(str(Path(agent_dir).resolve()).encode("utf-8")).hexdigest()[:16]
    return hermes_home / "installs" / key


def _managed_launcher(agent_dir: Path | None) -> Path | None:
    """The published launcher of one checkout, or ``None``.

    The ONE rule that splits the two empty-sweep classes (t_5618ce8a):
    pm publishes ``<checkout>/.hermes/bin/hermes`` when it manages an
    install; its absence means the checkout — however reached — is not a
    managed Hermes, whatever else it contains.
    """
    if agent_dir is None:
        return None
    launcher = Path(agent_dir) / ".hermes" / "bin" / "hermes"
    return launcher if launcher.is_file() else None


def _launched_agent_dir(env: dict | None = None) -> Path | None:
    """The runtime checkout a published launcher exists for, via the shared
    homes ladder (same candidates as ``apply_patches.agent_dir_candidates``;
    a raw ``$HERMES_HOME`` join is not a ladder — it resolves nothing from a
    profile session, t_8579fba4)."""
    import apply_patches

    for cand in apply_patches.agent_dir_candidates(env):
        if _managed_launcher(Path(cand)) is not None:
            return Path(cand)
    return None


def empty_sweep_error(hermes_home: Path, *, agent_dir: Path | None = None,
                      env: dict | None = None) -> str:
    """The named message for an empty :func:`environments` result.

    The empty list has two honest shapes with opposite meanings, and
    bootstrap.sh routes on the name (t_5618ce8a): a MANAGED checkout whose
    environment does not resolve is a broken install layout (fatal — it is
    the silent-outage class of 1076), while NO managed launcher anywhere on
    the ladder is an older or hand-made install: a legitimate posture whose
    memory provider stays off by design, with the move-to-managed command
    named so the user can tell why.
    """
    if agent_dir is not None:
        managed = _managed_launcher(agent_dir) is not None
        where = f"the named checkout {agent_dir}"
    else:
        managed = _launched_agent_dir(env) is not None
        where = "any homes-ladder checkout"
    if managed:
        return (f"{NO_ENVS_ERROR}: the live launcher resolved no environment for the "
                f"runtime checkout under {hermes_home} (1076 law: "
                "<checkout>/.hermes/bin/hermes published, installs/<install_key>/"
                "facts.json names a live venv) — nothing to check or install; an "
                "empty sweep is a failure, not a pass")
    return (f"{NOT_MANAGED_ERROR}: no managed Hermes launcher "
            f"(<checkout>/.hermes/bin/hermes) at {where} — this Hermes is not "
            "a managed install, so there is no managed environment to carry "
            "the memori SDK and the memory provider stays OFF. Move to a "
            "managed install with the official quick-install "
            "(curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash), "
            "then re-run hscc bootstrap to install the SDK")


def environments(hermes_home: Path, *, agent_dir: Path | None = None,
                 env: dict | None = None) -> list[Path]:
    """The interpreter the live launcher actually runs, or ``[]``.

    Resolution mirrors pm for the RUNTIME CHECKOUT only: a published
    ``<checkout>/.hermes/bin/hermes``, then that checkout's install state
    ``installs/<install_key(checkout)>/facts.json`` and pm's own checks on the
    record (see ``_launcher_venv``). Every other install stays out — a
    ``test-environment`` marker never has to be consulted, because a second
    install's launcher record describes a launcher no process on this machine
    executes. On the real home, 19 installs each carry a valid record and
    exactly 1 of them is the checkout's; globbing them was the 1076
    over-broadening this scope closes.
    """
    if agent_dir is None:
        agent_dir = _launched_agent_dir(env)
    if _managed_launcher(agent_dir) is None:
        return []
    agent_dir = Path(agent_dir)
    venv = _launcher_venv(_install_state_dir(hermes_home, agent_dir))
    if venv is None:
        return []
    python = venv / "bin" / "python"
    return [python] if python.exists() else []


def has_sdk(python: Path, run: Runner = _run) -> bool:
    res = run([str(python), "-I", "-c", "import memori.embeddings"])
    return res.returncode == 0


def has_orchpad(python: Path, run: Runner = _run) -> bool:
    """Same import law as :func:`has_sdk`, over the orchpad module."""
    res = run([str(python), "-I", "-c", "import orchpad"])
    return res.returncode == 0


def _orchpad_refused(python: Path, hermes_home: Path) -> str | None:
    """Why an orchpad pip-install into *python* must be refused right now;
    None = allowed. Delegates to the one guard that owns this question,
    ``install_orchpad.package_install_refused`` (#997): while
    ``HSCC_ORCHPAD_NO_PACKAGE`` marks an isolated run, no install may leave
    that run's Hermes root — a symlinked-venv spelling that resolves into the
    shared/live venv is exactly what leaked orchpad there once, and the
    memori-side ensure loop runs unconditionally enough that it must inherit
    the same discipline for the shared package."""
    import install_orchpad

    return install_orchpad.package_install_refused(str(python), str(hermes_home))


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


# ── model-cache warm (t_f28a2f97) ──────────────────────────────────────────
#
# A worker's FIRST start on a new machine has no embedding model. The memori
# SDK would download it lazily inside ``EngineHandle.__new__`` — in the
# worker's own process, holding the Python lock across hub connects that
# never time out (2026-12-28: without network, every worker froze at start
# and died at 5 min, exit 130). So the provider refuses to build the SDK on
# an incomplete cache (memori_byodb provider gate) and the FIRST fetch is
# THIS function's job: one subprocess with the live env's own interpreter,
# a hard wall-clock limit, a clear warning when it cannot finish.
#
# The child embeds ONE sentence — the smallest action that forces the whole
# model into the shared fastembed cache via fastembed's own downloader, so
# the cache layout is exactly what a worker start expects. Afterwards the
# parent writes the one file the hub can never supply (see the mirror note
# on :data:`SENTENCE_BERT_TEXT`).

MODEL_CACHE_DIRNAME = "models--Qdrant--all-MiniLM-L6-v2-onnx"

#: Mirrors ``memori_byodb/_cache_env.SENTENCE_BERT_CONFIG_TEXT`` — bootstrap
#  cannot import the plugin, so the value is copied and a drift pin in
#  tests/test_warm_model_cache.py greps BOTH sources and fails on drift
#  (the same mirror+pin idiom ``doctor_memori.py`` uses for log strings).
SENTENCE_BERT_TEXT = '{"max_seq_length": 512, "do_lower_case": false}\n'
SENTENCE_BERT_NAME = "sentence_bert_config.json"

#: Wall-clock limit for the whole fetch (≈90 MB over a good line, minutes on
#  a bad one). Past it the child is killed: a half-downloaded snapshot is
#  left as-is — the provider gate reads it as NOT ready, so a worker still
#  starts clean and the next bootstrap retries.
MODEL_WARM_TIMEOUT_SECS = 600

#: Run as ``python -I -c WARM_SOURCE <cache-dir>`` under the live env's own
#  interpreter. cwd is a temp dir (``-c`` puts it on sys.path; nothing here
#  must be importable from it). Exits non-zero on any embed failure.
WARM_SOURCE = """\
import os
import sys

os.environ['FASTEMBED_CACHE_DIR'] = sys.argv[1]
from memori.embeddings import embed_texts
embed_texts(['memori bootstrap model warm'],
            model=os.environ.get('MEMORI_EMBEDDINGS_MODEL', 'all-MiniLM-L6-v2'))
"""


def _run_capped(argv: list[str],
                timeout: float = MODEL_WARM_TIMEOUT_SECS,
                ) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=timeout)  # noqa: S603


def repair_sentence_bert(cache_dir: Path) -> bool:
    """Mirror of the provider's repair for a just-warmed snapshot.

    Returns True when this call created the file; an existing file is never
    touched, a fault is a warning and False. This is the ONLY state a warm
    may write — the snapshot selection rule (refs/main, else newest) is the
    same as ``_cache_env.pick_snapshot``.
    """
    base = cache_dir / MODEL_CACHE_DIRNAME / "snapshots"
    try:
        revisions = [p for p in base.iterdir() if p.is_dir()]
        if not revisions:
            return False
        snap = None
        try:
            rev = (cache_dir / MODEL_CACHE_DIRNAME / "refs"
                   / "main").read_text(encoding="utf-8").strip()
        except OSError:
            rev = ""
        if rev and (base / rev).is_dir():
            snap = base / rev
        if snap is None:
            snap = max(revisions, key=lambda p: p.stat().st_mtime)
        target = snap / SENTENCE_BERT_NAME
        if target.exists():
            return False
        tmp = target.with_name(f".{SENTENCE_BERT_NAME}.tmp.{os.getpid()}")
        with tmp.open("x", encoding="utf-8") as handle:
            handle.write(SENTENCE_BERT_TEXT)
        os.replace(tmp, target)
        return True
    except OSError as exc:
        print(f"WARN could not write {SENTENCE_BERT_NAME}: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return False


def default_fastembed_cache_dir() -> Path:
    """The provider's rule, mirrored: explicit env wins, else
    ``~/.cache/fastembed`` (``memori_byodb/_cache_env.shared_cache_dir``)."""
    explicit = (os.environ.get("FASTEMBED_CACHE_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".cache" / "fastembed"


def warm_model_cache(python: Path, run: Callable = _run_capped,
                     cache_dir: Path | None = None,
                     timeout: float = MODEL_WARM_TIMEOUT_SECS) -> dict:
    """Fetch the embedding model ONCE, outside any worker. Never raises.

    ``{"status": "warm" | "timeout" | "failed" | "skipped", ...}``. A
    non-``warm`` status carries a ``warning`` — the one clear message the
    operator sees; memory stays off for workers until a warm succeeds,
    which is a DEGRADED state, not a broken one.
    """
    cache_dir = Path(cache_dir) if cache_dir else default_fastembed_cache_dir()
    out: dict = {"status": "failed", "cache_dir": str(cache_dir)}
    try:
        res = run([str(python), "-I", "-c", WARM_SOURCE, str(cache_dir)],
                  timeout=timeout)
    except subprocess.TimeoutExpired:
        out["status"] = "timeout"
        out["warning"] = (
            f"memori model warm killed after {timeout:g}s into "
            f"{cache_dir} — no worker will block on the download; its memory "
            "stays OFF until a warm finishes (retry when the line is good)")
        return out
    except OSError as exc:
        out["warning"] = f"memori model warm could not start: {exc}"
        return out
    if getattr(res, "returncode", 1) != 0:
        out["warning"] = (
            "memori model warm failed (the worker path stays memory-off): "
            + ((res.stderr or res.stdout or "").strip()[-300:]))
        return out
    out["status"] = "warm"
    out["repaired"] = repair_sentence_bert(cache_dir)
    return out


def install(python: Path, run: Runner = _run, uv: str | None = None,
            pins: tuple[str, ...] = PINS) -> subprocess.CompletedProcess:
    uv = uv if uv is not None else shutil.which("uv")
    if uv:
        return run([uv, "pip", "install", "--quiet", "--python", str(python), "--no-deps", *pins])
    return run([str(python), "-m", "pip", "install", "--quiet", "--no-deps", *pins])


def ensure(hermes_home: Path, *, apply: bool, run: Runner = _run, uv: str | None = None,
           smoke: bool = False, agent_dir: Path | None = None) -> dict:
    """Report (and with ``apply``, repair) the live launcher's environment.

    ``agent_dir`` names the runtime checkout; omit it to resolve one through
    the homes ladder (see :func:`_launched_agent_dir`).

    ``smoke=True`` runs the write+recall smoke for every environment whose
    import check passes; failures are appended to ``report["warnings"]`` and
    leave ``report["ok"]`` — and the exit code — untouched. With
    ``smoke=False`` (the default) the report is exactly what it was before
    the smoke existed.
    """
    report: dict = {"environments": [], "ok": True}
    if smoke:
        report["warnings"] = []
    envs = environments(hermes_home, agent_dir=agent_dir)
    if not envs:
        report["ok"] = False
        report["error"] = empty_sweep_error(hermes_home, agent_dir=agent_dir)
        return report
    for python in envs:
        env = {"python": str(python)}
        missing: list[str] = []
        if not has_sdk(python, run):
            missing.append("memori")
        if not has_orchpad(python, run):
            missing.append("orchpad")
        refused = _orchpad_refused(python, hermes_home) if "orchpad" in missing else None
        installed = False
        if missing and apply:
            if "memori" in missing or refused is None:
                # One command, the named set — re-installing a present pin is
                # the module's idempotent-repair law, unchanged. A refused
                # orchpad is EXCLUDED from the set, never forced.
                pins = PINS if refused is None else MEMORI_PINS
                res = install(python, run, uv, pins)
                ok = (res.returncode == 0
                      and has_sdk(python, run)
                      and (refused is not None or has_orchpad(python, run)))
                if res.returncode != 0:
                    env["error"] = (res.stderr or res.stdout or "").strip()[-400:]
                elif not ok:
                    env["error"] = "install exited 0 but the named set is still not importable"
                else:
                    installed = True
                    if refused and "orchpad" in missing:
                        missing = ["orchpad"]  # excluded from the set by the guard
                    else:
                        missing = []          # repair confirmed
                if not installed:
                    env["status"] = "failed"
                    report["ok"] = False
        if "status" not in env:
            env["status"] = "installed" if installed else ("missing" if missing else "present")
        if missing:
            env["missing_packages"] = missing
        if refused:
            env["orchpad_refused"] = refused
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
    ap.add_argument("--warm-model", action="store_true",
                    help="fetch the embedding model ONCE into the shared "
                         "fastembed cache and write its "
                         "sentence_bert_config.json (t_f28a2f97); workers "
                         "never download — memory stays OFF until this runs")
    ap.add_argument("--hermes-home", default=os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    args = ap.parse_args(argv)
    home = Path(args.hermes_home).expanduser()
    if args.warm_model:
        envs = environments(home)
        if not envs:
            print("WARN no live launcher environment found — nothing to "
                  "warm the model from", file=sys.stderr)
            print(json.dumps({"status": "skipped",
                              "warning": "no live launcher environment"}))
            return 1
        result = warm_model_cache(envs[0])
        if "warning" in result:
            print(f"WARN {result['warning']}", file=sys.stderr)
        print(json.dumps(result))
        return 0 if result["status"] == "warm" else 1
    report = ensure(home, apply=args.apply, smoke=True)
    for warning in report.get("warnings", []):
        print(f"WARN {warning}", file=sys.stderr)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
