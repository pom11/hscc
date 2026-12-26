"""Assert the memori fleet posture per orch profile (MEMORI-TRUTH 4/6, t_50067a70).

#935 WIRES ``memory.provider=memori_byodb`` (enable_plugins.py); this module
ASSERTS the whole chain that wiring was supposed to guarantee, so a hole in
any link surfaces NAMED (which profile, which assert) instead of shipping as
"config says memori, runtime silently has no memory".

Per orch profile (every ``<root>/profiles/<name>-orch`` directory):

  provider-set   config.yaml parses and ``memory.provider`` names the fleet
                 provider. A missing/blank provider or an unreadable config
                 FAILS and is named. An explicit FOREIGN provider is an
                 operator statement (#935's never-clobber doctrine): WARN,
                 never a failure, hands off.
  plugin-copy    the profile's ``plugins/memori_byodb`` sources are
                 byte-identical to the root's. ``__pycache__`` is excluded —
                 .pyc drift is expected runtime noise, not drift of the copy
                 (measured 2026-12-21: every profile differs from root only
                 in its .pyc files). THIRD comparison (AUDIT-memori-plugin
                 F1/F2): the root copy must also equal the PAYLOAD SOURCE
                 (the repo/brew-libexec ``memori_byodb/`` that
                 install_payload.py deploys, tests/ excluded — the payload
                 copy strips them). Without it, fleet-wide consistent
                 staleness — the only drift mode ever actually observed
                 (66/66 copies a stale Dec-16 snapshot) — passes green.
                 An unresolvable payload source reports
                 ``payload-source-absent`` in the detail, never a silent ok.
SDK surface (global — the fleet's envs and DB are root-level, measured
2026-12-21: 27 managed envs, ONE shared ``<root>/memori_byodb.db``):

  sdk-init       in EVERY live managed environment (ensure_memori_sdk's own
                 enumeration), the memori SDK imports and a BYODB client
                 initialises against a THROWAWAY db in a temp dir — the
                 live db, the live config and ~/.hermes are untouched.
  live-recall    ONE recall probe against the live db, whose FILE is only
                 ever opened via ``?mode=ro``: the probe SELECTs one stored
                 fact's content, takes an online sqlite3 backup into a
                 throwaway temp snapshot, and lets the SDK recall run on
                 THAT (the SDK's own recall writes an attribution row —
                 measured, see LIVE_RECALL_SOURCE). The query is a fact
                 already IN the db, which makes >0 hits deterministic
                 without writing a probe fact into the fleet's live memory.

Execution discipline:
  * every probe runs as ``python -I -c <source>`` from the environment's own
    interpreter with cwd pinned to a temp dir. ``-I`` keeps the user site and
    PYTHONPATH out; the neutral cwd keeps ``~/.hermes/plugins`` — where a
    REGULAR package named ``google`` shadows ``google.protobuf`` for anything
    that resolves it from that directory (reviewer-measured) — off ``sys.path``
    entirely (``-c`` puts the cwd on it).
  * tests inject a fake ``run`` and never touch a live db; the live db is
     ever opened only by a real bootstrap run's subprocess, only through the
     ro URIs above.

Report: JSON to stdout (``{"profiles": …, "environments": …, "recall": …}``);
every hard failure is ALSO one ``[ASSERT-FAIL] profile=<p> assert=<id>: …``
line on stderr. Foreign-provider warnings print ``[WARN]`` and never move the
exit code; any hard failure exits 1.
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

#: The fleet provider — same value enable_plugins.MEMORY_PROVIDER wires.
MEMORY_PROVIDER = "memori_byodb"

#: An orch profile is, by the project-orchestrator convention
#: (hscc-roles/orchestrators.py: profile name ``<project>-orch``), any profile
#: whose name ends in this suffix.
ORCH_SUFFIX = "-orch"

#: Plugin whose copies must match the root's.
PLUGIN = "memori_byodb"

Runner = Callable[..., subprocess.CompletedProcess]


# ── shared read helpers ─────────────────────────────────────────────────────

def _load_config_data(path: Path):
    """Parse one config read-only. Returns the mapping, or None when no
    parser accepts the file (the assert then FAILS and names it — unlike
    #935, which silently skips unreadable configs).

    ruamel first, PyYAML second — the same parser order
    enable_plugins._load_config_preserving uses, so a file that module
    considers parseable is never named unreadable here.
    """
    try:
        from ruamel.yaml import YAML
        with open(path) as fh:
            data = YAML().load(fh)
        if data is not None:
            return data
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 - fall through to the house parser
        pass
    import yaml
    try:
        with open(path) as fh:
            return yaml.safe_load(fh)
    except Exception:  # noqa: BLE001
        return None


def _sha256_py_files(root: Path) -> dict[str, str] | None:
    """relpath -> sha256 for every ``*.py`` under ``root``, ``__pycache__``
    excluded. None when ``root`` does not exist (missing copy, asserted)."""
    if not root.is_dir():
        return None
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        rel = str(p.relative_to(root))
        out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


# ── the three in-process asserts ────────────────────────────────────────────

def assert_provider(profile_dir: Path) -> tuple[str, str]:
    """provider-set for one profile dir. (status, detail)."""
    cfg_path = profile_dir / "config.yaml"
    if not cfg_path.is_file():
        return "missing", "no config.yaml"
    cfg = _load_config_data(cfg_path)
    if cfg is None or not isinstance(cfg, dict):
        return "unreadable", f"{cfg_path} does not parse to a mapping"
    mem = cfg.get("memory")
    if not isinstance(mem, dict):
        return "missing", "no memory: mapping"
    prov = mem.get("provider")
    have = str(prov).strip() if prov is not None and str(prov).strip() else ""
    if not have:
        return "missing", "memory.provider is absent/blank"
    if have != MEMORY_PROVIDER:
        return "foreign", have
    return "ok", have


def _default_payload_source() -> Path:
    """Where the deployed payload comes FROM: the repo (or brew libexec)
    checkout's ``memori_byodb/`` — the SAME resolution install_payload.py:870
    uses (``REPO_ROOT`` env > this bootstrap dir's parent), so the assert and
    the deployer can never disagree about what the source of truth is."""
    repo_root = os.environ.get("REPO_ROOT") or str(
        Path(__file__).resolve().parents[1])
    return Path(repo_root) / PLUGIN


def assert_plugin_copy(root_home: Path, profile_name: str,
                       payload_source: Path | None = None) -> tuple[str, str]:
    """plugin-copy parity for one orch profile. (status, detail).

    Two-way compare first (profile vs root — a real per-profile fault wins
    the name), then the payload-source compare the audit's F2 proved was
    missing: root vs the repo tree install_payload.py deploys from
    (``tests/`` excluded — the payload strips them, so they are not drift).
    Fleet-wide consistent staleness — every copy stale the SAME way — is
    only visible to this third comparison.
    """
    root_files = _sha256_py_files(root_home / "plugins" / PLUGIN)
    if root_files is None:
        return "root-missing", f"root has no plugins/{PLUGIN}"
    prof_files = _sha256_py_files(
        root_home / "profiles" / profile_name / "plugins" / PLUGIN)
    if prof_files is None:
        return "missing", f"profile has no plugins/{PLUGIN}"
    drift = sorted(
        f for f in set(root_files) | set(prof_files)
        if root_files.get(f) != prof_files.get(f))
    if drift:
        return "drift", f"{len(drift)} file(s) differ: {', '.join(drift[:5])}"
    if payload_source is None:
        payload_source = _default_payload_source()
    src_files = {rel: sha for rel, sha in
                 (_sha256_py_files(payload_source) or {}).items()
                 if not rel.startswith("tests/")}
    if not src_files:
        return "ok", (f"{len(root_files)} .py files identical; "
                      "payload-source-absent (repo-vs-deployed not checked)")
    stale = sorted(f for f in src_files if root_files.get(f) != src_files[f])
    if stale:
        return ("payload-stale",
                f"deployed tree lags payload source by {len(stale)} "
                f"file(s): {', '.join(stale[:5])} — re-run hscc bootstrap "
                "(install_payload.py) to deploy")
    return "ok", f"{len(root_files)} .py files identical (payload parity)"


#: Program for sdk-init, run as ``python -I -c <src> <throwaway-db>``. Mirrors
#: MemoriBYODBClient's init (memori_byodb/_client.py) minus augmentation: a
#: fresh db file in a temp dir gets the full storage.build() (a write — but
#: ONLY to the throwaway), proving import + client init work in this
#: environment. Never names the live db, the live config or ~/.hermes.
SDK_INIT_SOURCE = """\
import sys

db_path = sys.argv[1]
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from memori import Memori

engine = create_engine('sqlite:///' + db_path)
client = Memori(conn=sessionmaker(bind=engine))
client.attribution('hscc-bootstrap-assert', 'bootstrap')
client.config.storage.build()
sys.exit(0)
"""

#: Program for live-recall, run as ``python -I -c <src> <db-path>``.
#: THE LIVE FILE IS ONLY EVER OPENED READ-ONLY: sqlite3's online-backup
#: copies it to a throwaway snapshot in a temp dir, and the SDK recall runs
#: against THAT. The snapshot step is not paranoia — measured 2026-12-21 on
#: the live db: ``Memori.recall()`` itself executes
#: ``INSERT OR IGNORE INTO memori_entity`` for the attribution entity through
#: the rust-core storage bridge, so a mode=ro SDK recall dies with
#: "attempt to write a readonly database". Reading the fact is a SELECT on
#: the ro connection; >0 hits is deterministic because the query IS a fact
#: already in the db. rc 2 = db/schema not openable read-only,
#: rc 3 = schema holds no facts.
LIVE_RECALL_SOURCE = """\
import os
import sqlite3
import sys
import tempfile

db_path = sys.argv[1]
ro_uri = 'file:' + db_path + '?mode=ro'

try:
    con = sqlite3.connect(ro_uri, uri=True)
    row = con.execute(
        'SELECT f.content, e.external_id FROM memori_entity_fact f '
        'JOIN memori_entity e ON e.id = f.entity_id '
        'ORDER BY f.date_created DESC LIMIT 1'
    ).fetchone()
    tmp_fd, snap = tempfile.mkstemp(prefix='memori-assert-snap-', suffix='.db')
    os.close(tmp_fd)
    os.unlink(snap)                      # backup() wants the target absent
    dest = sqlite3.connect(snap)
    con.backup(dest)
    con.close()
    dest.close()
except sqlite3.Error as exc:
    print('DB-ERROR ' + str(exc), file=sys.stderr)
    sys.exit(2)
if not row or not str(row[0]).strip():
    print('NO-FACTS', file=sys.stderr)
    sys.exit(3)
fact = str(row[0]).strip()
# SDK recall is scoped by the ATTRIBUTED entity (measured 2026-12-21: recall
# under a foreign entity returns 0 for a fact that IS in the db). Attribute
# the fact's own owner so the round-trip is deterministic.
owner = (str(row[1]).strip() if row[1] else '') or 'default'

# fastembed cache: the provider's own rule (_cache_env.py) — an explicit
# FASTEMBED_CACHE_DIR always wins, the fallback is the host-global warm cache.
os.environ.setdefault('FASTEMBED_CACHE_DIR',
                      os.path.join(os.path.expanduser('~'), '.cache', 'fastembed'))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from memori import Memori

# rw engine on the THROWAWAY snapshot only — the live file stays ro-untouched.
engine = create_engine('sqlite:///' + snap)
client = Memori(conn=sessionmaker(bind=engine))
client.attribution(owner, 'bootstrap')
try:
    recalled = client.recall(fact[:200], limit=3)
finally:
    try:
        os.unlink(snap)
    except OSError:
        pass
sys.exit(0 if fact[:40] in str(recalled) else 1)
"""


# ── the two subprocess asserts ──────────────────────────────────────────────

def _run_probe(run: Runner, python: str | os.PathLike, source: str, db: str,
               timeout: int = 600) -> tuple[bool, str]:
    """One probe subprocess. cwd is a private temp dir (NOT the hermes home,
    NOT its plugins dir — see the module docstring's sys.path discipline).
    Returns (rc == 0, one-line failure detail)."""
    cwd = tempfile.mkdtemp(prefix="memori-assert-")
    try:
        res = run([str(python), "-I", "-c", source, db],
                  capture_output=True, text=True, timeout=timeout, cwd=cwd)
        if res.returncode == 0:
            return True, ""
        detail = (res.stderr or res.stdout or "").strip().replace("\n", " ")[-200:]
        return False, f"rc={res.returncode} {detail}".strip()
    except Exception as exc:  # noqa: BLE001 - timeout, missing interpreter
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


def assert_sdk_envs(python: str | os.PathLike, run: Runner) -> tuple[str, str]:
    """sdk-init in one live environment. (status, detail)."""
    tmp = tempfile.mkdtemp(prefix="memori-assert-init-")
    try:
        ok, detail = _run_probe(run, python, SDK_INIT_SOURCE,
                                os.path.join(tmp, "init-probe.db"))
        return ("ok", "") if ok else ("init-fail", detail)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def assert_live_recall(python: str | os.PathLike, db: Path,
                       run: Runner) -> tuple[str, str]:
    """live-recall >0 hits, read-only. (status, detail)."""
    if not db.is_file():
        return "db-missing", f"no live memori db at {db}"
    tmp = tempfile.mkdtemp(prefix="memori-assert-recall-")
    try:
        ok, detail = _run_probe(run, python, LIVE_RECALL_SOURCE, str(db))
        if ok:
            return "ok", ""
        if "rc=2" in detail:
            return "unreadable", detail
        if "rc=3" in detail:
            return "no-facts", detail
        return "no-hits", detail
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ── the pass ────────────────────────────────────────────────────────────────

def _default_runner(*args, **kwargs):
    return subprocess.run(*args, **kwargs)


def verify(hermes_home: Path, *, run: Runner | None = None,
           envs: list[str | os.PathLike] | None = None,
           live_db: Path | None = None,
           payload_source: Path | None = None) -> dict:
    """Run every assert. Hermetic under an injected ``run``/``envs``.

    ``envs`` overrides the live-environment enumeration (tests); ``live_db``
    overrides the live db path (tests; production: HSCC_MEMORI_DB_PATH env
    > ``<hermes_home>/memori_byodb.db``, the same resolution the plugin uses).
    ``payload_source`` overrides the plugin payload source root for the
    plugin-copy assert (tests; production: ``_default_payload_source()``,
    i.e. REPO_ROOT env > the bootstrap dir's parent).
    """
    run = run or _default_runner
    hermes_home = Path(hermes_home).expanduser()
    failures: list[str] = []
    warnings: list[str] = []

    # 1-2. per orch profile
    profiles_dir = hermes_home / "profiles"
    orchs = sorted(p.name for p in profiles_dir.iterdir()
                   if p.is_dir() and p.name.endswith(ORCH_SUFFIX)) \
        if profiles_dir.is_dir() else []
    profiles: dict[str, dict] = {}
    for name in orchs:
        entry: dict = {}
        status, detail = assert_provider(profiles_dir / name)
        entry["provider-set"] = {"status": status, "detail": detail}
        if status == "missing":
            failures.append(f"profile={name} assert=provider-set: {detail}")
        elif status == "unreadable":
            failures.append(f"profile={name} assert=provider-set: {detail}")
        elif status == "foreign":
            warnings.append(f"profile={name} assert=provider-set: provider is "
                            f"{detail!r}, not {MEMORY_PROVIDER!r} — left as "
                            "the operator set it")
        status, detail = assert_plugin_copy(hermes_home, name,
                                            payload_source=payload_source)
        entry["plugin-copy"] = {"status": status, "detail": detail}
        if status in ("missing", "drift", "root-missing", "payload-stale"):
            failures.append(f"profile={name} assert=plugin-copy: {detail}")
        profiles[name] = entry

    # 3. sdk-init, every live managed environment
    if envs is None:
        import ensure_memori_sdk as ems
        env_list = [str(p) for p in ems.environments(hermes_home)]
    else:
        env_list = [str(p) for p in envs]
    environments: dict[str, dict] = {}
    first_good: str | None = None
    for python in env_list:
        status, detail = assert_sdk_envs(python, run)
        environments[python] = {"status": status, "detail": detail}
        if status == "ok":
            if first_good is None:
                first_good = python
        else:
            failures.append(f"env={python} assert=sdk-init: {detail}")

    # 4. live-recall (one shared db, measured) — needs one working env
    if first_good is None:
        recall = {"status": "no-sdk-env",
                  "detail": "no environment passed sdk-init; cannot probe recall"}
        failures.append(f"assert=live-recall: {recall['detail']}")
    else:
        db = live_db or Path(os.environ.get("HSCC_MEMORI_DB_PATH")
                             or hermes_home / "memori_byodb.db").expanduser()
        status, detail = assert_live_recall(first_good, db, run)
        recall = {"status": status, "detail": detail, "db": str(db)}
        if status != "ok":
            failures.append(f"assert=live-recall ({status}): {detail}")

    for line in failures:
        print(f"[ASSERT-FAIL] {line}", file=sys.stderr)
    for line in warnings:
        print(f"[WARN] {line}", file=sys.stderr)
    return {"profiles": profiles, "environments": environments,
            "recall": recall, "failures": failures, "ok": not failures}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--hermes-home",
                    default=os.environ.get("HERMES_HOME",
                                           str(Path.home() / ".hermes")))
    ap.add_argument("--payload-source", default=None,
                    help="Plugin payload dir to compare the DEPLOYED tree "
                         "against (default: _default_payload_source() — "
                         "REPO_ROOT env > this bootstrap dir's parent /"
                         "memori_byodb, install_payload.py's own resolution)")
    args = ap.parse_args(argv)
    source = (Path(args.payload_source).expanduser() if args.payload_source
              else _default_payload_source())
    report = verify(Path(args.hermes_home).expanduser(), payload_source=source)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
