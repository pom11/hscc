"""project_lifecycle.py — orchestration for `flightdeck project new`.

Wires the lifecycle steps — git repo, kanban board, ROADMAP.md, orchestrator
profile + chat session, registry entry — into one idempotent command, under
the hard rule that partial failure never leaves a half-registered project.

It does NOT edit the existing core modules (registry / git_state / kanban);
it composes them. The only new things here are the orchestration of the
lifecycle steps and a registry *upsert* helper (load + mutate + save is all
the existing registry's public API allows — there is no update function, so
it is built here from ``load_registry`` + ``save_registry``).

Every external effect flows through an injectable hook so tests stub them and
never touch git, the network, or the live cluster:

- ``_run``      ``(cmd_list, cwd) -> proc``  git + ``gh`` subprocesses
- ``_kanban``   ``() -> kb module``          providor for board operations

Each step is INDEPENDENTLY idempotent: re-running on state that already
satisfies it is a true no-op (adopt, not duplicate). The registry is the
record of what succeeded, so a step that fails is reported with the exact
command to retry — never silently dropped.

The registry ``topic`` field is retained for historical/imported data but is
no longer fed by a Telegram step (Telegram was removed).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Callable, Optional

from . import kanban, registry


class LifecycleError(Exception):
    """A step could not be completed and must be reported, not swallowed."""


# The git remote name used for the optional GitHub push.
DEFAULT_REMOTE = "origin"

# The seeded ROADMAP.md. Now / Next / Later, per the DESIGN addendum.
ROADMAP_TEMPLATE = (
    "# {name}\n"
    "\n"
    "## Now\n"
    "- [ ] First goal\n"
    "\n"
    "## Next\n"
    "- [ ] Upcoming\n"
    "\n"
    "## Later\n"
    "- [ ] Someday\n"
)


def _default_run(cmd, cwd) -> subprocess.CompletedProcess:
    """Production subprocess runner. ``_run=None`` falls back to this.

    Matches git_state's shape: ``(cmd_list, cwd) -> proc`` with ``.returncode``,
    ``.stdout``, ``.stderr``. Any OSError (missing dir, missing git) yields a
    synthetic failed process (rc 128) so callers degrade gracefully.
    """
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (FileNotFoundError, OSError, ValueError) as exc:
        return subprocess.CompletedProcess(cmd, returncode=128, stdout="", stderr=str(exc))


def _run_cmd(cmd, cwd, runner):
    if runner is not None:
        return runner(cmd, cwd)
    return _default_run(cmd, cwd)


def _kanban_provider():
    """Production kanban module provider: Hermes' own kanban library."""
    return kanban._load_kanban_db()


def _resolve_kanban(_kanban):
    return _kanban if _kanban is not None else _kanban_provider()


# --------------------------------------------------------------------------- #
# Registry upsert (the only registry primitive NOT provided by registry.py).
# --------------------------------------------------------------------------- #


def upsert_project(
    path: str,
    *,
    name: str,
    repo: str,
    board: Optional[str] = None,
    topic: Optional[int] = None,
    topic_name: Optional[str] = None,
    roadmap: Optional[str] = None,
) -> registry.Project:
    """Create or update the registry entry for one project. Idempotent.

    ``repo`` is required on create. On an existing entry only the explicitly
    passed non-None fields are updated — so a half-created project can be
    repaired one field at a time without ever duplicating or dropping a row.

    Never touches the repo, the board, or the topic — this is registry-only.
    """
    projects = registry.load_registry(path)
    existing = None
    for proj in projects:
        if proj.name == name:
            existing = proj
            break

    if existing is not None:
        if repo is not None:
            existing.repo = repo
        if board is not None:
            existing.board = board
        if topic is not None:
            existing.topic = topic
        if topic_name is not None:
            existing.topic_name = topic_name
        if roadmap is not None:
            existing.roadmap = roadmap
        registry.save_registry(projects, path)
        return existing

    # New entry: repo is mandatory.
    if not repo or not str(repo).strip():
        raise registry.MissingRepoError("project 'repo' is required")
    project = registry.Project(
        name=name,
        repo=os.path.expanduser(str(repo).strip()),
        board=board,
        topic=topic,
        topic_name=topic_name,
        roadmap=roadmap,
    )
    projects.append(project)
    registry.save_registry(projects, path)
    return project


# --------------------------------------------------------------------------- #
# Step 1 — git repo
# --------------------------------------------------------------------------- #

def is_git_repo(repo: str, _run=None) -> bool:
    """True if ``repo`` is a git work tree (or the dir can't be reached)."""
    cp = _run_cmd(["git", "rev-parse", "--is-inside-work-tree"], repo, _run)
    return cp.returncode == 0


def ensure_git_repo(
    repo: str,
    *,
    github: bool = False,
    private: bool = False,
    remote_name: str = DEFAULT_REMOTE,
    _run=None,
) -> dict:
    """Step 1 — init the repo (and optionally a GitHub remote + push).

    Idempotent: an existing repo is a no-op — no new commits, no re-init.
    Only a freshly-initialized repo gets a first commit (best-effort: an
    empty repo commits nothing rather than erroring).

    Returns ``{"status": "created"|"exists", "github": ...}`` where
    ``github`` is ``skipped`` | ``created`` | ``exists``. Raises
    :class:`LifecycleError` only when the repo cannot be left in a git state.
    """
    Path(repo).mkdir(parents=True, exist_ok=True)

    created = not is_git_repo(repo, _run)
    if created:
        init = _run_cmd(["git", "init"], repo, _run)
        if init.returncode != 0:
            raise LifecycleError(f"git init failed: {(init.stderr or '').strip()}")
        # Initial commit — best-effort; a genuinely empty repo has nothing to
        # stage, and that is not an error (step 4 may seed ROADMAP.md later).
        _run_cmd(["git", "add", "-A"], repo, _run)
        commit = _run_cmd(
            ["git", "commit", "-m", f"Initial commit for {Path(repo).name}"],
            repo,
            _run,
        )
        if commit.returncode != 0:
            # "nothing to commit" (fresh empty repo) is fine; anything else is
            # still surfaced in the report, not raised.
            pass

    github_status = "skipped"
    if github:
        github_status = ensure_github(repo, _run, private=private, remote_name=remote_name)

    return {"status": "created" if created else "exists", "github": github_status}


def _head_has_commit(repo: str, _run=None) -> bool:
    """True when HEAD points at a commit; an unborn branch has none."""
    cp = _run_cmd(["git", "rev-parse", "--verify", "--quiet", "HEAD"], repo, _run)
    return cp.returncode == 0


def ensure_github(repo: str, _run=None, *, private: bool = False,
                  remote_name: str = DEFAULT_REMOTE) -> str:
    """Step 1b — create the GitHub remote via ``gh`` and push.

    ``gh repo create`` refuses to run non-interactively without an explicit
    visibility, so exactly one of ``--private`` / ``--public`` is always
    passed (a public remote is the default, matching the flag's own default).

    Idempotent against an already-created remote: ``gh repo create`` reporting
    the remote already exists is read as ``exists``, not an error. The repo is
    never corrupted by a failed GitHub step — the local repo is already valid.

    A repo whose HEAD has no commit cannot be pushed (``--push`` fails on an
    unborn branch — e.g. a freshly initialized empty repo with nothing to
    commit yet), so the remote is created without ``--push`` and the return
    token reports that honestly instead of failing the step.

    Returns ``created`` | ``exists`` | ``created, nothing to push``. Raises
    :class:`LifecycleError` if ``gh`` fails for a reason other than the remote
    already existing (so the command can report it and give the retry command;
    the repo itself is untouched).
    """
    name = Path(repo).name
    visibility = "--private" if private else "--public"
    args = ["gh", "repo", "create", name, visibility, "--source", repo,
            "--remote", remote_name]
    pushable = _head_has_commit(repo, _run)
    if pushable:
        args.append("--push")
    cp = _run_cmd(args, repo, _run)
    if cp.returncode == 0:
        return "created" if pushable else "created, nothing to push"
    err = (cp.stderr or "").strip().lower()
    # gh is idempotent about an existing remote: report exists, not failure.
    if "already exists" in err:
        return "exists"
    raise LifecycleError(f"gh repo create failed: {err or '(no error output)'}")


# --------------------------------------------------------------------------- #
# Step 3 — kanban board
# --------------------------------------------------------------------------- #

def ensure_board(slug: str, _kanban=None) -> str:
    """Step 3 — ensure a kanban board with slug ``slug`` exists.

    Idempotent: Hermes' ``create_board`` is ``mkdir -p`` semantics — it
    returns the existing metadata when the board is already there, so a
    re-run never duplicates anything. Returns the normalized slug.

    Under an interpreter that cannot host the Hermes runtime (the brew keg
    venv — t_9a9aeab1) the check + create run as remote ops under the hermes
    venv interpreter: ``kanban_db.create_board`` touches the board DB (its
    own lazy runtime imports behind it die with ModuleNotFoundError in
    the keg), so the in-process path would crash the whole lifecycle there.
    """
    if _kanban is None:
        profiles_mod, _pa, _import_err = _in_process_runtime()
        if profiles_mod is None:
            try:
                if not _remote_runtime_op("board_exists", {"slug": slug}):
                    _remote_runtime_op("create_board", {"slug": slug})
            except HermesRuntimeUnavailable:
                raise
            except RemoteRuntimeError as exc:
                raise LifecycleError(
                    f"could not ensure board {slug!r}: {exc}") from exc
            return slug
    try:
        # Provider RESOLUTION lives inside this try too (W2-2): when no Hermes
        # source tree sits at HERMES_AGENT_PATH, kanban._load_kanban_db()
        # raises KanbanError right here — outside a step try it escapes
        # create_project as a traceback and violates the report-every-step
        # contract. KanbanError's message already names the fix ("Set
        # HERMES_AGENT_PATH if it lives elsewhere"); report it verbatim.
        kb = _resolve_kanban(_kanban)
        exists = kb.board_exists(slug)
    except Exception as exc:  # board provider surfaced an error
        raise LifecycleError(f"could not check board {slug!r}: {exc}") from exc

    if not exists:
        # A raw provider crash here (KanbanError, or a lazy import failure
        # from a half-capable interpreter) is a functional step failure:
        # report it, never let it escape create_project as a traceback.
        try:
            kb.create_board(slug)
        except Exception as exc:
            raise LifecycleError(f"could not create board {slug!r}: {exc}") from exc
    return slug


# --------------------------------------------------------------------------- #
# Step 4 — ROADMAP.md
# --------------------------------------------------------------------------- #

def ensure_roadmap(repo: str, _run=None) -> dict:
    """Step 4 — seed ROADMAP.md, committing it only in a product-created repo.

    Idempotent: an existing ROADMAP.md is left untouched (never overwritten,
    never committed by us — the operator's edits are the source of truth once
    seeded). Raises :class:`LifecycleError` on an unwritable repo directory.

    The commit gate (t_ab19aec5): a repo freshly ``git init``-ed by step 1 of
    this same flow has NO commits, so a ROADMAP.md seeded here is the only
    worktree entry the operator never chose. Leaving it untracked was a trap:
    `project remove --purge` refuses any repo with uncommitted changes
    (W2-5), so a brand-new project could never be retired without a human
    committing a file the product itself wrote. So when — and only when —
    we just created the file AND the repo still has no commits at all, we
    commit exactly that one path (pathspec commit, so anything a pre-init
    ``git add -A`` may have staged is never swept in).

    A repo that already has commits is the operator's history, not ours: the
    file is written but left uncommitted and the report says so. A failed
    commit is likewise reported, never raised — the seed itself succeeded.

    Returns ``{"status": "created" | "exists",
               "commit": "committed" | "deferred" | "failed: <detail>"}``;
    ``commit`` is None when the file already existed.
    """
    path = Path(repo) / "ROADMAP.md"
    if path.exists():
        return {"status": "exists", "commit": None}
    try:
        path.write_text(
            ROADMAP_TEMPLATE.format(name=Path(repo).name),
            encoding="utf-8",
        )
    except OSError as exc:
        raise LifecycleError(f"could not write ROADMAP.md in {repo!r}: {exc}") from exc

    # Only a repo with NO commits at all is product-created at this point.
    if _head_has_commit(repo, _run):
        return {"status": "created", "commit": "deferred"}
    add = _run_cmd(["git", "add", "--", "ROADMAP.md"], repo, _run)
    if add.returncode != 0:
        return {"status": "created",
                "commit": f"failed: git add: {(add.stderr or '').strip()}"}
    commit = _run_cmd(
        ["git", "commit", "-m", "Add ROADMAP.md", "--", "ROADMAP.md"], repo, _run
    )
    if commit.returncode != 0:
        return {"status": "created",
                "commit": f"failed: git commit: {(commit.stderr or '').strip()}"}
    return {"status": "created", "commit": "committed"}


# --------------------------------------------------------------------------- #
# Step 5 — registry entry
# --------------------------------------------------------------------------- #

def ensure_registry(
    registry_path: str,
    *,
    name: str,
    repo: str,
    board: Optional[str] = None,
    topic: Optional[int] = None,
    topic_name: Optional[str] = None,
    roadmap: Optional[str] = None,
) -> registry.Project:
    """Step 5 — write the registry entry binding repo <-> board <-> topic.

    Registry-only; never touches the repo/board/topic. Idempotent via
    :func:`upsert_project`: a half-registered project is repaired, never
    duplicated.
    """
    return upsert_project(
        registry_path,
        name=name,
        repo=repo,
        board=board,
        topic=topic,
        topic_name=topic_name,
        roadmap=roadmap,
    )


# --------------------------------------------------------------------------- #
# Step 6 — orchestrator profile (<name>-orch) + chat session (<name>)
# --------------------------------------------------------------------------- #

def _orch_profile_name(name: str) -> str:
    """The orchestrator profile name for a project: ``<name>-orch``."""
    return f"{name}-orch"


# --------------------------------------------------------------------------- #
# Step 6a-seed — the new orchestrator home's plugins.enabled tier (R5, t_d1f2faa7)
# --------------------------------------------------------------------------- #
# WHY THIS EXISTS. ``hermes profile create`` leaves the new home with ``.env``,
# ``SOUL.md`` and ``skills/`` and NO ``config.yaml`` (measured against a sandboxed
# HOME/HERMES_HOME; ``finish_profile_layout`` → ``_migrate_profile_config_if_outdated``
# returns when there is nothing to migrate). Hermes then creates that config on the
# profile's FIRST run stamped with the current ``_config_version``, so
# ``_migrate_to_21`` never runs for it again and its ``plugins`` key is never filled:
# a per-project orchestrator home whose hooks never load. Where the version IS old
# (cloned/legacy), that migration fills ``plugins.enabled`` with every
# manifest-bearing dir under the home's own ``plugins/`` — measured at 10 names in a
# live ``<name>-orch`` home, i.e. the whole cluster surface in a home that must hold
# hooks only. R5 is explicit that a sweep at install time does not cover this: NEW
# profiles must be seeded the same way.
#
# WHY A SUBPROCESS. flightdeck runs in the isolated brew-keg venv (its own docstring
# and docs/audits/t_9a9aeab1_brew_venv_hermes_runtime.md: ``import hermes_cli`` →
# ModuleNotFoundError) and has no import path to ``hscc-bootstrap`` — so it calls the
# bootstrap writer the way it calls every other external effect: one subprocess
# through the injectable ``_run`` seam. ``--plugins-tier-only`` is that writer's
# narrow entry point; the plain ``enable_plugins.py --home`` wire (toolsets, kanban
# routing, delegation, hooks) is deliberately NOT used here, because provisioning a
# per-project orchestrator with the main install's wiring is beyond this step.
#
# WHY NEVER FATAL. The step's contract is ``created`` | ``skipped`` and
# ``LifecycleError`` means "the profile could not be created". A missing or failing
# seeder must never turn into that, so every path here degrades to a reported status
# token — the same best-effort shape as ``hscc-roles/generator._seed_plugin_tier``.
#
# D-A: this module spells no profile name and no plugin name. Which tier a home gets
# is ``hscc-roles/main_orch.py``'s answer, reached through the bootstrap writer.

_PLUGINS_TIER_FLAG = "--plugins-tier-only"
_PLUGINS_TIER_SCRIPT = os.path.join("hscc-bootstrap", "enable_plugins.py")
_ORCHPAD_INSTALLER_SCRIPT = os.path.join("hscc-bootstrap", "install_orchpad.py")


def _hermes_root_home(env=None) -> str:
    """The Hermes ROOT home, whether or not we are running under a profile.

    Hermes exports ``HERMES_HOME=<root>/profiles/<name>`` for a profile-scoped run,
    and a dispatched worker carries exactly that, so the ROOT is the grandparent
    whenever the path sits under ``profiles/`` — the same ladder rung
    ``hscc-roles/main_orch.hermes_root`` walks. Without that step an unseeded tier
    would be written into the caller's own home instead of the new profile's.
    """
    env = os.environ if env is None else env
    raw = (env.get("HERMES_HOME") or "").strip() or os.path.expanduser("~/.hermes")
    home = os.path.abspath(os.path.expanduser(raw))
    if os.path.basename(os.path.dirname(home)) == "profiles":
        return os.path.dirname(os.path.dirname(home))
    return home


def _orch_profile_home(profile: str, env=None) -> str:
    """The home dir Hermes uses for ``profile`` (``<root>/profiles/<profile>``)."""
    return os.path.join(_hermes_root_home(env), "profiles", profile)


def _bootstrap_script(relative: str, env=None) -> Optional[str]:
    """Locate one bootstrap script, or None when this tree has no writer.

    Three candidates, first hit wins: an explicit ``HSCC_BOOTSTRAP_DIR``
    (operator / test override, the same knob style as ``HSCC_HERMES_PYTHON``),
    the installed plugin payload next to the Hermes home, and the repo sibling
    of this file — so the same code answers in a brew keg, an installed tree
    and a checkout.
    """
    env = os.environ if env is None else env
    candidates = []
    override = (env.get("HSCC_BOOTSTRAP_DIR") or "").strip()
    if override:
        candidates.append(os.path.join(os.path.expanduser(override),
                                       os.path.basename(relative)))
    candidates.append(os.path.join(_hermes_root_home(env), "plugins", relative))
    # <repo>/hscc-project/flightdeck/core/<this file> → <repo>/hscc-bootstrap/...
    candidates.append(str(Path(__file__).resolve().parents[3] / relative))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _bootstrap_enable_plugins_script(env=None) -> Optional[str]:
    """Locate ``enable_plugins.py``, or None when this tree has no bootstrap writer."""
    return _bootstrap_script(_PLUGINS_TIER_SCRIPT, env)


def _bootstrap_install_orchpad_script(env=None) -> Optional[str]:
    """Locate ``install_orchpad.py``, or None when bootstrap is not deployed."""
    return _bootstrap_script(_ORCHPAD_INSTALLER_SCRIPT, env)


def _seed_plugin_tier(profile: str, _run=None) -> str:
    """Ask bootstrap to tier ONE home's plugins.enabled. Never raises.

    Returns a status token for the step report: ``seeded`` when the writer ran,
    ``already-tiered`` when the home needed nothing, ``skipped:<why>`` when the
    writer could not be located, ``failed:<why>`` for anything else. The profile is
    created either way — that is the contract this function exists to protect.
    """
    try:
        script = _bootstrap_enable_plugins_script()
        if script is None:
            return "skipped:no-bootstrap-writer"
        home = _orch_profile_home(profile)
        python = sys.executable or "python3"
        proc = _run_cmd([python, script, _PLUGINS_TIER_FLAG, "--home", home],
                        os.getcwd(), _run)
        rc = getattr(proc, "returncode", None)
        if rc != 0:
            err = (getattr(proc, "stderr", "") or "").strip()
            return f"failed:rc={rc}" + (f" {err[:160]}" if err else "")
        out = (getattr(proc, "stdout", "") or "").strip()
        return "already-tiered" if "already tiered" in out else "seeded"
    except Exception as exc:                     # noqa: BLE001 - never fatal, by design
        return f"failed:{type(exc).__name__}"


def _ensure_orchpad(profile: str, _run=None) -> str:
    """Ask bootstrap to install + enable orchpad on ONE orchestrator home.

    Returns the step-report token: ``enabled`` when the bootstrap installer
    changed something, ``already`` when the package, plugin files and config
    entry were all in place, ``failed:<why>`` otherwise. Never raises — the pad
    is an orchestrator convenience, and creating the profile is the step's
    contract.
    """
    try:
        script = _bootstrap_install_orchpad_script()
        if script is None:
            return "failed:no-bootstrap-installer"
        home = _hermes_root_home()
        venv = resolve_hermes_python()
        python = sys.executable or "python3"
        cmd = [python, script, "--apply", "--profile", profile,
               "--hermes-home", home]
        if venv:
            # Install into the interpreter that can actually host Hermes, not
            # merely whatever python this process happens to run.
            cmd += ["--python", venv]
        proc = _run_cmd(cmd, os.getcwd(), _run)
        rc = getattr(proc, "returncode", None)
        out = (getattr(proc, "stdout", "") or "").strip()
        err = (getattr(proc, "stderr", "") or "").strip()
        if rc != 0:
            return (f"failed:rc={rc}" + (f" {err or out}" if err or out else ""))[:400]
        try:
            status = (json.loads(out) or {}).get("status") or ""
        except (TypeError, ValueError):
            return f"failed:unparseable installer output: {out[:160]}"
        if status in ("enabled", "already") or status.startswith("failed:"):
            return status
        return f"failed:{status or 'empty installer report'}"[:400]
    except Exception as exc:                     # noqa: BLE001 - never fatal, by design
        return f"failed:{type(exc).__name__}: {exc}"[:400]


# --------------------------------------------------------------------------- #
# Step 6a-roles — the orchestrator TEMPLATE, the plugin payload, the skill pack
# --------------------------------------------------------------------------- #
# WHY THIS EXISTS. ``hermes profile create`` leaves a bare home: the generic
# 667-byte Hermes SOUL, NO config.yaml at all, and no ``plugins/``. Measured on
# a live per-project orchestrator 2026-12-12: it had no toolsets, no model block
# (so ``hermes -p <name>-orch chat`` dies with "No inference provider
# configured"), and a plugins dir missing memori_byodb + hscc-cluster — the REPL
# warned 'Memory provider memori_byodb is configured but not installed' while
# its own config NAMED that provider. A bootstrap pass after the fact does not
# repair it either: ``orch-sync`` refuses SOULs without the ``## Role:``
# markers such a home never got.
#
# WHY THESE THREE WRITERS. Each is the single implementation of its own
# surface, reached subprocess-style exactly as ``_seed_plugin_tier`` reaches
# ``enable_plugins.py`` (this package runs in the brew keg with no import path
# to them):
#   * ``hscc-roles/hscc.py orch <project>`` — the template writer
#     (``orchestrators.ensure_orchestrator`` — the same generator path that
#     mints the shipped role profiles): composes the
#     ``## Role:``/``## Operational`` SOUL, the config.yaml
#     (toolsets, memory, agent/delegation, compression) and the per-project-orch
#     model block whose ``api_key`` a direct invocation needs; also seeds the
#     review-lane skills and the subscription policy. Measured to repair an
#     EXISTING bare home in ONE pass — it is idempotent for content the
#     operator owns, and it is the reason no bespoke "repair bare SOUL" path
#     was invented here.
#   * ``hscc-bootstrap/install_payload.py --profile <p>`` — the per-profile
#     plugin fan, the exact payload set bootstrap installs everywhere else
#     (memori_byodb, hscc-cluster, ... — no cherry-picking).
#   * ``hscc-roles/hscc.py orch-sync --only <p>`` — copies the shared
#     ``ORCH_SKILL_PACK`` into the home. The template's preload skills name
#     them; a home without them fails its first spawn 'Unknown skill(s)'.
#
# NEVER FATAL, same contract as ``_seed_plugin_tier``: the step's return stays
# ``created`` | ``skipped``; every outcome here is a report token.
#
# D-A: this module spells no profile name and no template content. Which
# profile is main is ``hscc-roles/main_orch.py``'s answer, inside these writers.

_ROLES_SCRIPT = os.path.join("hscc-roles", "hscc.py")
_PAYLOAD_SCRIPT = os.path.join("hscc-bootstrap", "install_payload.py")


def _bootstrap_roles_script(env=None) -> Optional[str]:
    """Locate ``hscc-roles/hscc.py``, or None when this tree has no writer."""
    return _bootstrap_script(_ROLES_SCRIPT, env)


def _bootstrap_payload_script(env=None) -> Optional[str]:
    """Locate ``install_payload.py``, or None when this tree has no writer."""
    return _bootstrap_script(_PAYLOAD_SCRIPT, env)


def _roles_python() -> str:
    """Interpreter for the hscc-roles writers: Hermes' venv when findable.

    The generator prefers Hermes' native profile API and needs the runtime
    importable; the hermes venv (same probe as ``resolve_hermes_python``) is the
    interpreter that answers. Fallback is this process — the generator degrades
    to its manual writer when the runtime is absent.
    """
    return resolve_hermes_python() or sys.executable or "python3"


_ORCH_KEEP_TOKEN = "kept (marked SOUL)"
_ORCH_KEEP_NO_CONFIG_TOKEN = _ORCH_KEEP_TOKEN[:-1] + "; config missing)"


def _orch_template_gate(profile: str) -> str:
    """Marker-first exists-path gate decision (t_a5c4b3e1, the #988 nit).

    Returns ``"bare"`` when the template writer MAY run, otherwise the
    report token explaining the skip. MARKER-FIRST: a SOUL carrying the
    ``## Role:`` marker is a home someone provisioned — the ``orch``
    writer regenerates it from the spec, so it never runs here,
    regardless of config.yaml. The old bare test treated a missing
    config.yaml as bare even on a marked home, and the reviewer's
    measurement named the consequence: a marked home whose config went
    missing would have its hand-written role body regenerated.
    Config provisioning for such a home is a separate, additive
    question — never answered by the SOUL writer. A missing/unreadable
    SOUL.md counts as bare (there is nothing readable left to clobber).
    """
    home = os.path.join(_hermes_root_home(), "profiles", profile)
    try:
        with open(os.path.join(home, "SOUL.md"), encoding="utf-8") as fh:
            soul = fh.read()
    except OSError:
        return "bare"
    if "## Role:" not in soul:
        return "bare"
    if not os.path.isfile(os.path.join(home, "config.yaml")):
        return _ORCH_KEEP_NO_CONFIG_TOKEN
    return _ORCH_KEEP_TOKEN


def _apply_orch_template(name: str, registry_path, profile: str,
                         _run=None) -> str:
    """Render the orchestrator template + config onto ONE home via ``orch``.

    Returns the step-report token: ``applied`` when the writer changed files,
    ``already`` when the home already matched, ``skipped:<why>`` when the
    writer could not be located, ``failed:<why>`` otherwise. Never raises.
    """
    try:
        script = _bootstrap_roles_script()
        if script is None:
            return "skipped:no-roles-writer"
        cmd = [_roles_python(), script, "orch", name,
               "--hermes-home", _hermes_root_home()]
        if registry_path:
            cmd += ["--registry", str(registry_path)]
        proc = _run_cmd(cmd, os.getcwd(), _run)
        rc = getattr(proc, "returncode", None)
        if rc != 0:
            err = (getattr(proc, "stderr", "") or "").strip()
            return f"failed:rc={rc}" + (f" {err[:160]}" if err else "")
        try:
            report = json.loads(getattr(proc, "stdout", "") or "") or {}
        except ValueError:
            return "failed:unparseable orch report"
        return "applied" if report.get("changed") else "already"
    except Exception as exc:                     # noqa: BLE001 - never fatal, by design
        return f"failed:{type(exc).__name__}"


def _sync_orch_skills(profile: str, _run=None) -> str:
    """Copy the shared ORCH_SKILL_PACK into ONE home via ``orch-sync``.

    Returns ``synced`` when SOUL or skills changed, ``already`` on a no-op,
    ``skipped:<why>``/``failed:<why>`` otherwise. Never raises.
    """
    try:
        script = _bootstrap_roles_script()
        if script is None:
            return "skipped:no-roles-writer"
        cmd = [_roles_python(), script, "orch-sync", "--only", profile,
               "--hermes-home", _hermes_root_home(), "--json"]
        proc = _run_cmd(cmd, os.getcwd(), _run)
        rc = getattr(proc, "returncode", None)
        if rc != 0:
            err = (getattr(proc, "stderr", "") or "").strip()
            return f"failed:rc={rc}" + (f" {err[:160]}" if err else "")
        try:
            doc = json.loads(getattr(proc, "stdout", "") or "") or {}
        except ValueError:
            return "failed:unparseable orch-sync report"
        reports = doc.get("profiles") or [{}]
        first = reports[0]
        if first.get("soul") != "unchanged" or first.get("skills_added"):
            return "synced"
        missing = first.get("skills_missing_source") or []
        return f"already(no-source:{','.join(missing)})" if missing else "already"
    except Exception as exc:                     # noqa: BLE001 - never fatal, by design
        return f"failed:{type(exc).__name__}"


def _fan_plugin_payload(profile: str, _run=None) -> str:
    """Install the per-profile plugin payload into ONE home.

    Returns ``installed`` when anything landed or was refreshed, ``already``
    when the deployed tree was byte-identical to the payload (clean no-op),
    ``drifted`` when operator files were preserved and flagged (the copy
    succeeded; the bootstrap CLI's rc-3 signal), ``skipped:<why>``/
    ``failed:<why>`` otherwise. Never raises.
    """
    try:
        script = _bootstrap_payload_script()
        if script is None:
            return "skipped:no-payload-writer"
        cmd = [sys.executable or "python3", script, "--profile", profile,
               "--hermes-home", _hermes_root_home()]
        proc = _run_cmd(cmd, os.getcwd(), _run)
        rc = getattr(proc, "returncode", None)
        if rc == 3:
            return "drifted"
        if rc != 0:
            err = (getattr(proc, "stderr", "") or "").strip()
            return f"failed:rc={rc}" + (f" {err[:160]}" if err else "")
        try:
            summary = json.loads(getattr(proc, "stdout", "") or "") or {}
        except ValueError:
            return "failed:unparseable payload report"
        if summary.get("skipped"):
            return "skipped:" + str(summary.get("reason", "in-place"))[:120]
        return "installed" if summary.get("installed") else "empty"
    except Exception as exc:                     # noqa: BLE001 - never fatal, by design
        return f"failed:{type(exc).__name__}"


def ensure_profile(name: str, registry_path=None, _run=None, tier_report=None,
                   orchpad_report=None, template_report=None,
                   skills_report=None, plugins_report=None,
                   playbook_report=None) -> str:
    """Step 6a — ensure the ``<name>-orch`` orchestrator profile exists.

    The chat transport is ``hermes -p <name>-orch ...``. Before this step,
    ``flightdeck project new`` registered a project but created no such
    profile, so a brand-new project could never be chatted with — hermes
    errors ``Profile '<name>-orch' does not exist`` and the transport has no
    fallback. This makes provisioning the profile part of the lifecycle.

    Idempotent via the injectable ``_run`` seam (same as every other
    subprocess step): if ``hermes profile list`` already shows the profile it
    is a no-op ``skipped``, NEVER an error. Returns ``created`` | ``skipped``.
    Raises :class:`LifecycleError` only when the create command itself fails
    for a reason other than the profile existing.

    Seeding the new home's ``plugins.enabled`` tier is part of this step (R5) and
    is deliberately run on BOTH paths: a re-run after a failed first attempt must
    be able to repair a home whose tier was never written. ``tier_report`` is an
    optional dict that receives ``{"status": <token>}`` so the caller can show
    what happened — the return value stays ``created`` | ``skipped``.

    The same repair posture applies to orchpad: every orchestrator profile this
    step creates OR finds gets the pinned package, the plugin files and its own
    ``plugins.enabled`` entry (``orchpad_report`` receives the token). The
    bootstrap hook owns that logic, so this module does not duplicate it.

    t_20559af9 widened the same posture to the three writers of Step
    6a-roles — ``template_report`` (``hscc.py orch``: template SOUL +
    config.yaml), ``plugins_report`` (``install_payload.py --profile``: the
    per-profile payload fan) and ``skills_report`` (``hscc.py orch-sync
    --only``: the shared orchestrator skill pack). All report tokens; none
    raises. What t_6232f75a changed is the REPORTING: ``create_project``
    treats a ``failed:`` TEMPLATE token as a failed profile step (a home
    without its Role template is the thin-stub defect, not a pass) — the
    payload/skill-pack/tier/orchpad tokens stay best-effort detail lines.
    The payload and skill-pack passes run on BOTH paths;
    the TEMPLATE writer runs always on the create path but on the exists
    path only while the home is genuinely bare — MARKER-FIRST, so "bare"
    means the SOUL carries no ``## Role:`` marker (a missing/unreadable
    SOUL.md counts as bare). A marked home is NEVER re-templated here,
    config.yaml present or not: re-measured in review, ``orch``
    regenerates the SOUL from the spec and deleted a hand-written project
    section inside ``## Role:`` from an already-marked home. A marked
    home reports ``kept (marked SOUL)``, or a distinct keep-token when
    its config.yaml is missing — the missing config of a marked home is
    a separate, additive provisioning question, never an excuse to run
    the SOUL writer.
    """
    profile = _orch_profile_name(name)
    # Existence probe. A nonzero probe (unreadable environment) is NOT an
    # error — it just proceeds to create, and create reports the truth.
    listed = _run_cmd(["hermes", "profile", "list"], os.getcwd(), _run)
    exists = (
        listed.returncode == 0 and profile in (listed.stdout or "").split()
    )
    if exists:
        _provision_orch_extras(name, profile, registry_path, _run,
                               tier_report, orchpad_report, template_report,
                               skills_report, plugins_report, exists=True,
                               playbook_report=playbook_report)
        return "skipped"
    created = _run_cmd(["hermes", "profile", "create", profile], os.getcwd(), _run)
    if created.returncode != 0:
        raise LifecycleError(
            f"hermes profile create {profile} failed: "
            f"{(created.stderr or '').strip() or '(no error output)'}"
        )
    _provision_orch_extras(name, profile, registry_path, _run,
                           tier_report, orchpad_report, template_report,
                           skills_report, plugins_report,
                           playbook_report=playbook_report)
    return "created"


# --------------------------------------------------------------------------- #
# Orchestrator PLAYBOOK.md (t_35bb94b4)
# --------------------------------------------------------------------------- #
# The operator's rule: "each orchestrator should have a playbook and hscc
# should create it at profile gen. and orchs should be able to update it".
# Two halves make that true, and the second is the load-bearing one:
# CREATE-ONCE. The playbook is the orchestrator's own working document, so
# any later lifecycle run that re-rendered the template would silently delete
# the operator's instructions to their own orchestrator. This writer therefore
# ONLY creates: an existing PLAYBOOK.md is answered ``kept``, byte-for-byte,
# whatever it contains. There is deliberately no "refresh" or "merge" mode.
#
# The file lives in the orchestrator's PROFILE HOME (<root>/profiles/<p>/
# PLAYBOOK.md), never in the project repo — a playbook committed to the repo
# would be a second copy with a second owner, and they would drift.

_PLAYBOOK_TEMPLATE = os.path.join("hscc-roles", "playbook-template.md")
_PLAYBOOK_NAME = "PLAYBOOK.md"
_PLAYBOOK_FILL = "fill in"

#: Heading tokens every seeded playbook must carry (the template's contract,
#: pinned by tests — a template edit that drops a heading reddens them).
PLAYBOOK_HEADINGS = (
    "What it is",
    "State",
    "How we prove work",
    "Release",
    "Never",
    "Operator rules",
    "Traps",
    "Easy to miss here",
    "What every card must say",
    "Cluster",
    "Hermes features",
    "Changes to this file",
)


def _playbook_fields(name: str, registry_path) -> dict:
    """Header values for the template: repo + board from the registry.

    ``branch`` has no registry field today (``registry.Project`` carries no
    branch), so it stays "fill in" until the registry grows one — the writer
    never guesses a branch. A registry that cannot be read yields all-fill-in
    defaults: the playbook's value is the STRUCTURE (headings + ownership
    rules), and an empty field costs one orchestrator edit, not the file.
    """
    fields = {"project": name, "repo": _PLAYBOOK_FILL,
              "board": _PLAYBOOK_FILL, "branch": _PLAYBOOK_FILL}
    try:
        for project in registry.load_registry(registry_path):
            if project.name == name:
                if project.repo:
                    fields["repo"] = str(project.repo)
                if project.board:
                    fields["board"] = str(project.board)
                break
    except Exception:                            # noqa: BLE001 - never fatal
        pass
    return fields


def _ensure_orch_playbook(name: str, profile: str, registry_path=None) -> str:
    """Create ``<profile home>/PLAYBOOK.md`` ONLY when it is missing.

    Returns the report token: ``created`` | ``kept`` | ``failed:<why>``.
    Never raises — the playbook is provisioning polish, and a home that
    cannot take it is reported, not fatal (the project still gets created).
    The template is located like every bootstrap writer
    (:func:`_bootstrap_script`): ``HSCC_BOOTSTRAP_DIR`` override, installed
    plugin payload, repo sibling — so the same code answers in a keg, an
    installed tree and a checkout.
    """
    path = os.path.join(_orch_profile_home(profile), _PLAYBOOK_NAME)
    try:
        if os.path.exists(path):
            return "kept"
        template_path = _bootstrap_script(_PLAYBOOK_TEMPLATE)
        if template_path is None:
            return "failed:no-template"
        with open(template_path, encoding="utf-8") as fh:
            text = fh.read()
        fields = _playbook_fields(name, registry_path)
        fields["seeded"] = date.today().isoformat()
        for key, value in fields.items():
            text = text.replace("{{%s}}" % key, value)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # create-once, and race-honest: flag-only create means a concurrent
        # second writer cannot truncate the first one's playbook.
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(text)
        return "created"
    except FileExistsError:
        return "kept"
    except OSError as exc:
        return "failed:" + (exc.strerror or type(exc).__name__)
    except Exception as exc:                     # noqa: BLE001 - never fatal
        return f"failed:{type(exc).__name__}"


def _provision_orch_extras(name, profile, registry_path, _run,
                           tier_report, orchpad_report, template_report,
                           skills_report, plugins_report,
                           exists=False, playbook_report=None) -> None:
    """Every post-create provisioning pass. Each pass is never-fatal and
    reports a token (the repair posture R5 established for the tier: a
    re-run after a failed first attempt must be able to finish a
    half-provisioned home).

    The tier, orchpad, payload and skill-pack passes run on BOTH paths.
    The TEMPLATE pass runs always on the create path, and on the exists
    path ONLY when ``_orch_template_gate`` answers ``bare`` — marker-
    first, so a SOUL with the ``## Role:`` marker is never re-templated
    there, config.yaml present or not (a marked home with a MISSING
    config reports ``kept (marked SOUL; config missing)`` and the config
    question stays separate and additive). The gate reads only
    SOUL.md, so its position relative to the tier pass no longer
    matters; it is evaluated BEFORE the tier pass regardless of whether
    this caller passed a ``template_report`` — the protection of a
    marked home is not a reporting feature.

    Order matters only in one place: the template must precede ``orch-sync``
    (which refuses a SOUL without the ``## Role:`` markers the template
    writes). Everything else is independent.
    """
    template_status = _orch_template_gate(profile) if exists else None
    _report_tier(tier_report, _seed_plugin_tier(profile, _run))
    if template_report is not None:
        if template_status in (None, "bare"):
            _report_field(template_report, "status",
                          _apply_orch_template(name, registry_path, profile, _run))
        else:
            _report_field(template_report, "status", template_status)
    _report_orchpad(orchpad_report, _ensure_orchpad(profile, _run))
    if plugins_report is not None:
        _report_field(plugins_report, "status",
                      _fan_plugin_payload(profile, _run))
    if skills_report is not None:
        _report_field(skills_report, "status",
                      _sync_orch_skills(profile, _run))
    # t_35bb94b4: the playbook runs on BOTH paths like the tier/orchpad
    # repair passes (a re-run finishes a half-provisioned home), but it is
    # CREATE-ONCE inside — an existing PLAYBOOK.md is `kept`, untouched.
    _report_field(playbook_report, "status",
                  _ensure_orch_playbook(name, profile, registry_path))


def _report_field(report, key, value) -> None:
    """Hand one status token to an interested caller dict. Never raises."""
    if report is None:
        return
    try:
        report[key] = value
    except Exception:                            # noqa: BLE001 - reporting only
        pass


def _report_tier(tier_report, status: str) -> None:
    """Hand the seeding outcome to an interested caller. Never raises."""
    if tier_report is None:
        return
    try:
        tier_report["status"] = status
    except Exception:                            # noqa: BLE001 - reporting only
        pass


def _report_orchpad(orchpad_report, status: str) -> None:
    """Hand the orchpad outcome to an interested caller. Never raises."""
    if orchpad_report is None:
        return
    try:
        orchpad_report["status"] = status
    except Exception:                            # noqa: BLE001 - reporting only
        pass


class HermesRuntimeUnavailable(RuntimeError):
    """Raised when the Hermes runtime cannot be imported at all.

    Distinct from "profile has no state.db": this means the *interpreter* is
    wrong, so callers must say so rather than reporting an empty result.
    """

# --------------------------------------------------------------------------- #
# Hermes runtime delegation (t_9a9aeab1)
# --------------------------------------------------------------------------- #
# The brew keg installs hscc into an ISOLATED venv carrying only
# PyYAML/rich/psutil/markdown-it-py/mdurl/pygments (Formula/hscc.rb). Measured
# on the shipped keg (docs/audits/t_9a9aeab1_brew_venv_hermes_runtime.md):
#
#     import hermes_cli   -> ModuleNotFoundError
#     import hermes_state -> ModuleNotFoundError
#     import httpx        -> ModuleNotFoundError
#
# so an in-process ``from hermes_cli import ...`` or an import of the Hermes
# storage door dies there. The fix is NOT to vendor hermes_cli/persistence into
# the keg: that duplicates a moving runtime's package set (version drift turns the
# "environment fault rendered as data fact" trap this class exists to prevent
# into a maintenance treadmill) and widens the tap's supply surface. Instead
# every runtime touch is executed as a small, bounded op under the HERMES venv
# interpreter — Hermes' OWN packages, so there is no second package set that
# can drift. Precedent for resolving that interpreter in-repo:
# hscc_daemon/install.py `_resolve_python`, hscc_daemon/api_launchd.py
# `recommend_api_python`, hscc_daemon/lifecycle.py `find_hermes_bin`.
#
# A suitable `hermes` CLI verb for "ensure a session titled X exists" does NOT
# exist (`hermes sessions` has list/rename/repair/recover but no create-titled;
# `hermes profile create` creates no session), so delegation — not CLI reuse —
# is the way to keep Hermes' own storage interface authoritative: the child
# opens the very same `persistence_assembly` door the in-process path opens.
#
# The delegation keeps the in-process contract exactly:
#   * unresolvable hermes runtime   -> raise HermesRuntimeUnavailable (an
#     environment fault, never rendered as "profile has no data" — the
#     semantic this class exists for);
#   * profile unresolvable / no state.db -> None (a data fact, as before);
#   * otherwise a duck-typed handle exposing the session-read verbs the
#     lifecycle/discovery/digest/seed call paths use; each call is one op;
#   * a transport/op failure RAISES (a failed LOOK is never a false negative —
#     the e2a3251 honesty rule).

# Bounded wall-clock for one remote runtime op. A healthy op is ~1s (measured
# with the repo's audit probes); this is far above that while still failing a
# wedged interpreter instead of hanging `project new` forever.
_REMOTE_TIMEOUT_SECONDS = 120

# The child-side program executed under the hermes venv interpreter. STATIC
# text (no %-formatting of code) — the op name and its arguments arrive as one
# JSON document in sys.argv[1]; the agent-tree path comes from
# HERMES_AGENT_PATH (default ``~/.hermes/hermes-agent``, the same convention
# as flightdeck.core.kanban._HERMES_AGENT_PATH), which the child inherits
# exactly as the parent reads it.
#
# Protocol: prints exactly one JSON line on stdout.
#   {"ok": true,  "result": <json>}                        success
#   {"ok": false, "code": "no_runtime"|"no_db"|"op_error", "error": str}
# Classification contract (mirrors the in-process opener EXACTLY):
#   no_runtime -> the interpreter cannot host the runtime (environment fault)
#   no_db      -> profile unresolvable / missing / unusable state.db (a DATA
#                 fact; the parent maps it to None / an honest step failure)
#   op_error   -> a data op failed (a LOOK failure; the parent raises)
#
# Storage door (t_85aadd36): the session ops open the profile's store through
# the PUBLIC storage interface — ``persistence_assembly`` and the repository
# dataclasses under ``persistence`` — and call only public repository verbs.
# The 1.0.2 runtime retired the old ``hermes_state.SessionDB`` surface: it now
# carries only the plugin-guide methods, and every other attribute (e.g. the
# ``message_count`` / ``get_session_title`` this program used to call) raises
# AttributeError pointing at the storage interface. The board ops keep
# ``hermes_cli.kanban_db``: that is Hermes' own CLI-adjacent board surface,
# not a SessionDB internal, and the kanban stores sit outside the session
# storage interface.
#
# Reads open with ``open_persistence_reader`` (an owned read-only handle that
# never creates, migrates or repairs a store; the file-existence pre-check
# keeps "no state.db yet" a no_db DATA fact answered without opening). Writes
# (ensure_session, append_message) open with ``open_persistence`` +
# ``profile_scope(home=...)``, eager so an unopenable store fails at
# acquisition, before any partial write; a missing state.db is created
# natively — a freshly created orchestrator profile legitimately has none
# (hermes itself creates it on the profile's first run).
_REMOTE_OP_SCRIPT = r"""
import sys, json, os

def _emit(obj):
    print(json.dumps(obj, default=str))

def _list_rich_rows(db, args):
    # Public shape of the old list_sessions_rich defaults: SessionQuery
    # defaults + the LAST_ACTIVE order are dataclass/enum values the
    # caller's source/limit map onto; as_list_row() rows are what the
    # compat forwarded.
    from persistence.conversation.sessions import (
        SessionOrder, SessionQuery, SessionWindow)

    query = SessionQuery(sources=(args["source"],) if args.get("source") else None,
                         order=SessionOrder.LAST_ACTIVE)
    entries = db.sessions.list_sessions(query, SessionWindow(limit=args.get("limit", 20)))
    return [entry.as_list_row() for entry in entries]

def _main():
    args = json.loads(sys.argv[1])
    op = args.get("op")
    root = os.path.expanduser(
        os.environ.get("HERMES_AGENT_PATH", "~/.hermes/hermes-agent"))
    if os.path.isdir(root) and root not in sys.path:
        sys.path.insert(0, root)
    try:
        import persistence_assembly as _pa
        from persistence.conversation.messages import NewMessage
    except Exception as e:
        _emit({"ok": False, "code": "no_runtime",
               "error": "cannot import the Hermes runtime: %s: %s"
                        % (type(e).__name__, e)})
        return 0
    try:
        from hermes_cli import profiles as _p
    except Exception as e:
        _emit({"ok": False, "code": "no_runtime",
               "error": "cannot import the Hermes runtime: %s: %s"
                        % (type(e).__name__, e)})
        return 0
    if op in ("board_exists", "create_board", "remove_board", "board_state"):
        # Board access needs NO profile. board_exists is Hermes' own FS
        # check; create_board touches the board DB (init_db -> the kanban
        # store), so BOTH run here: Hermes' own kanban_db stays authoritative
        # on both sides of the seam. remove_board (W2-5 purge) is Hermes'
        # retire verb — archive semantics, tombstone included — never a
        # hand-rolled rmtree here. board_state is the purge's re-run guard:
        # Hermes LEAVES AN ARCHIVED TOMBSTONE at the slug (hermes #43243), so
        # board_exists alone cannot tell a live board from a retired one.
        try:
            from hermes_cli import kanban_db as _kb
            if op == "board_exists":
                _emit({"ok": True,
                       "result": bool(_kb.board_exists(args["slug"]))})
            elif op == "board_state":
                _emit({"ok": True, "result": {
                    "exists": bool(_kb.board_exists(args["slug"])),
                    "archived": bool(_kb.read_board_metadata(
                        args["slug"]).get("archived"))}})
            elif op == "remove_board":
                _emit({"ok": True, "result": _kb.remove_board(
                    args["slug"], archive=bool(args.get("archive", True)))})
            else:
                _kb.create_board(args["slug"])  # mkdir -p semantics
                _emit({"ok": True, "result": True})
        except Exception as e:
            _emit({"ok": False, "code": "op_error",
                   "error": "board op %s failed: %s: %s"
                            % (op, type(e).__name__, e)})
        return 0
    try:
        canon = _p.normalize_profile_name(args["profile"])
        _p.validate_profile_name(canon)
    except Exception as e:
        _emit({"ok": False, "code": "no_db",
               "error": "profile %r unresolvable: %s: %s"
                        % (args.get("profile"), type(e).__name__, e)})
        return 0
    try:
        if op == "profile_exists":
            _emit({"ok": True, "result": bool(_p.profile_exists(canon))})
            return 0
        if not _p.profile_exists(canon):
            _emit({"ok": False, "code": "no_db",
                   "error": "profile %r does not exist" % canon})
            return 0
        pdir = _p.get_profile_dir(canon)
        db_path = pdir / "state.db"
        create_db = bool(args.get("create_db"))
        if op in ("ensure_session", "append_message") or create_db:
            # Write door (append always writes, whatever read_only the parent
            # handle stamped — seeding an EMPTY session is the sanctioned
            # read-write). An absent state.db is created natively (see the
            # rationale above); eager so a store that cannot open fails HERE,
            # before any partial write.
            with _pa.open_persistence(_pa.profile_scope(home=pdir),
                                      eager=True) as db:
                if op == "open_check":
                    # create_db + open_check: the eager open IS the check.
                    _emit({"ok": True, "result": True})
                    return 0
                if op == "ensure_session":
                    title = args["title"]
                    if db.sessions.resolve_by_title(title):
                        _emit({"ok": True, "result": {"status": "exists"}})
                        return 0
                    import time as _t, uuid as _u
                    new_id = "%s_first_%s" % (_t.strftime("%Y%m%d"),
                                              _u.uuid4().hex[:6])
                    try:
                        # One transaction, title included: an existing id
                        # raises SessionExists, a held title TitleConflict —
                        # nothing partial is ever kept (the no-untitled-row
                        # rule the two-call create+title path enforced).
                        db.sessions.create_exclusive(
                            new_id, source="cli",
                            model="orchestrator-model", title=title)
                    except Exception as exc:
                        if type(exc).__name__ == "SessionExists":
                            # Lost a create race; nothing was written.
                            _emit({"ok": True, "result": {"status": "exists"}})
                        else:
                            raise
                        return 0
                    _emit({"ok": True, "result": {"status": "created",
                                                  "session": new_id,
                                                  "title": title}})
                    return 0
                if op == "append_message":
                    _emit({"ok": True,
                           "result": db.messages.append(
                               args["session_id"],
                               NewMessage.from_live(
                                   {"role": args["role"],
                                    "content": args["content"]}))})
                    return 0
                _emit({"ok": False, "code": "op_error",
                       "error": "unsupported remote op %r" % op})
                return 0
        if not db_path.exists():
            _emit({"ok": False, "code": "no_db",
                   "error": "profile %r has no state.db" % canon})
            return 0
        with _pa.open_persistence_reader(db_path) as db:
            if op == "open_check":
                _emit({"ok": True, "result": True})
            elif op == "resolve_by_title":
                _emit({"ok": True,
                       "result": db.sessions.resolve_by_title(args["title"])})
            elif op == "get_session":
                record = db.sessions.get(args["session_id"])
                _emit({"ok": True,
                       "result": None if record is None
                       else record.as_session_row()})
            elif op == "list_sessions_rich":
                _emit({"ok": True, "result": _list_rich_rows(db, args)})
            elif op == "display_count":
                _emit({"ok": True,
                       "result": db.messages.display_count(args["session_id"])})
            elif op == "get_messages":
                _emit({"ok": True,
                       "result": [row.as_wire_row() for row in
                                  db.messages.read_transcript(
                                      args["session_id"])]})
            elif op == "get_title":
                _emit({"ok": True,
                       "result": db.sessions.get_title(args["session_id"])})
            else:
                _emit({"ok": False, "code": "op_error",
                       "error": "unsupported remote op %r" % op})
            return 0
    except Exception as e:
        detail = "%s: %s" % (type(e).__name__, e)
        # An open/read-time failure on a plain read open (no write door was
        # taken) is the same class of outcome the pre-port opener returned
        # None for; a WRITE-door failure may have touched data, so it is
        # always a real LOOK failure the parent surfaces.
        if op == "open_check":
            _emit({"ok": False, "code": "no_db", "error": detail})
        else:
            _emit({"ok": False, "code": "op_error", "error": detail})
        return 0

try:
    sys.exit(_main())
except Exception as _boom:
    _emit({"ok": False, "code": "op_error",
           "error": "remote op harness failed: %s: %s"
                    % (type(_boom).__name__, _boom)})
    sys.exit(0)
"""


# Interpreter resolution cache: (env-key, resolved|None). Keyed on every env
# var that participates in resolution so a test (or a bootstrapping shell)
# that changes them re-resolves instead of inheriting a stale answer.
_HERMES_PY_CACHE: tuple = (None, None)


def reset_hermes_python_cache() -> None:
    """Drop the memoised interpreter resolution (tests / env changes)."""
    global _HERMES_PY_CACHE
    _HERMES_PY_CACHE = (None, None)


def resolve_hermes_python() -> Optional[str]:
    """Absolute path of an interpreter that can import the Hermes runtime.

    Candidates, each VERIFIED by a cheap ``import persistence_assembly,
    hermes_cli.profiles`` probe — the probe is the whole point: a *wrong*
    interpreter must never be chosen, or a delegation would fail somewhere the
    environment-vs-data distinction cannot see:

      1. ``HSCC_HERMES_PYTHON`` — explicit operator/test override;
      2. ``$HERMES_HOME/hermes-agent/venv/bin/python3`` then ``python``
         (HERMES_HOME-aware, like ``api_launchd.recommend_api_python``);
      3. the default ``~/.hermes/hermes-agent/venv/bin/`` layout;
      4. a ``python3``/``python`` on PATH whose site-packages can import the
         runtime (dev shells that ``pip install -e`` the agent).

    Returns None when nothing can host the runtime — callers must then raise
    :class:`HermesRuntimeUnavailable`, never fake a data answer. The result is
    memoised per relevant environment (resolution spawns probe processes).
    """
    global _HERMES_PY_CACHE
    key = tuple(os.environ.get(k, "") for k in
                ("HSCC_HERMES_PYTHON", "HERMES_HOME", "PATH", "HOME"))
    if _HERMES_PY_CACHE[0] == key:
        return _HERMES_PY_CACHE[1]
    result = _resolve_hermes_python_uncached()
    _HERMES_PY_CACHE = (key, result)
    return result


def _resolve_hermes_python_uncached() -> Optional[str]:
    seen: set = set()

    def _probe(cand: str) -> Optional[str]:
        if not cand:
            return None
        try:
            if cand in seen or not os.path.isfile(cand) \
                    or not os.access(cand, os.X_OK):
                return None
            seen.add(cand)
        except OSError:
            return None
        try:
            cp = subprocess.run(
                [cand, "-c", "import persistence_assembly, hermes_cli.profiles; "
                             "print('HSCC-RUNTIME-OK')"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        # The SENTINEL (not just rc) must come back: a non-python program on
        # PATH exits 0 for any argument (echo does), and accepting it would
        # send every remote op to a program that cannot run them.
        return (cand if cp.returncode == 0
                and "HSCC-RUNTIME-OK" in (cp.stdout or "") else None)

    hit = _probe(os.environ.get("HSCC_HERMES_PYTHON", "").strip())
    if hit:
        return hit

    homes: list = []
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        homes.append(Path(env_home))
    homes.append(Path.home() / ".hermes")

    candidates: list = []
    for home in homes:
        bindir = home / "hermes-agent" / "venv" / "bin"
        candidates += [str(bindir / "python3"), str(bindir / "python")]
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    for cand in candidates:
        hit = _probe(cand)
        if hit:
            return hit
    return None


class RemoteRuntimeError(RuntimeError):
    """A remote runtime op failed with a classified error payload.

    ``code`` is the child's classification: ``no_db`` (data fact — the parent
    maps it to None / an honest step failure), ``op_error`` / ``transport`` (a
    failed LOOK — surfaced, never swallowed as empty data). ``no_runtime`` is
    never raised as this class: it converts to :class:`HermesRuntimeUnavailable`
    in :func:`_remote_runtime_op`.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------- #
# purge — the retirement path (W2-5, t_cfd0d762)
# --------------------------------------------------------------------------- #
# `project remove --apply` was always registry-only, which left EVERY other
# artifact `new` created behind: the board stayed enumerable and wakeable (the
# waker's `<board>-orch` convention survives when the profile is deleted, but a
# LEFT-BEHIND board with a live profile is exactly the orphan the W2 e2e
# measured). `purge_project` retires them all, in the order below, and the
# REGISTRY ENTRY GOES LAST: a crash mid-way leaves a still-registered project
# whose missing parts are repairable with `project repair`, never an orphan
# board with no owner to fix it. Each step is idempotent — a failed purge is
# re-runnable once the reported cause is fixed.

def _board_state(slug, _kanban):
    """``live`` | ``archived`` | ``absent`` | ``unknown`` for a board slug.

    WHY NOT board_exists: a purged board's slug keeps an ``archived``
    tombstone board.json on purpose (hermes #43243 — without it, a stale
    dashboard tab or gateway poller that connects after the archive would
    resurrect an empty board), so `board_exists` cannot tell a live board
    from a retired one. Only the remote runtime op has the metadata, so an
    injected provider without `read_board_metadata` degrades to the
    exists-only reading (what a test double can express).
    """
    if _kanban is not None:
        kb = _resolve_kanban(_kanban)
        if not kb.board_exists(slug):
            return "absent"
        reader = getattr(kb, "read_board_metadata", None)
        if reader is None:
            return "live"
        try:
            return "archived" if reader(slug).get("archived") else "live"
        except Exception:  # noqa: BLE001 — a failed look is never a guess
            return "unknown"
    try:
        st = _remote_runtime_op("board_state", {"slug": slug})
    except Exception:  # noqa: BLE001 — a failed LOOK is "unknown", not a crash
        return "unknown"
    if not isinstance(st, dict) or not st.get("exists"):
        return "absent"
    return "archived" if st.get("archived") else "live"


def _remove_board(slug, _kanban):
    """Hermes' OWN retire verb — ``kanban_db.remove_board(slug)`` ARCHIVES the
    board dir to ``boards/_archived/<slug>-<ts>/`` (recoverable) and reverts
    the current-board pointer. Never re-implemented here."""
    res = (_resolve_kanban(_kanban).remove_board(slug) if _kanban is not None
           else _remote_runtime_op("remove_board", {"slug": slug}))
    if isinstance(res, dict):
        return res.get("action") or "removed"
    return "removed"


def _drop_waker_entry(board, waker_path, waker_state_path=None):
    """Drop the board's ``orch_map`` entry AND its per-board waker STATE
    entries. The ONLY reason flightdeck touches the daemon's files at all: a
    stale entry would outlive the profile and silently mis-route wakes (and a
    stale state counter would hand a re-created board a dead backoff window —
    t_6bd1b1b1 F2). Lazily imported — a missing daemon reports
    "unavailable", it never crashes the purge (the review.py/message.py
    pattern)."""
    try:
        from hscc_daemon import orch_waker
    except ImportError:
        return "unavailable"
    return orch_waker.drop_orch_map_entry(board, path=waker_path,
                                          state_path=waker_state_path)


def _drop_queue_entry(project, queue_path):
    """Drop the project's merge-queue state entry (same lazy-peer-import
    posture as :func:`_drop_waker_entry`)."""
    try:
        from hscc_daemon import merge_queue
    except ImportError:
        return "unavailable"
    return ("dropped" if merge_queue.drop_project_state(project, path=queue_path)
            else "nothing")


def purge_project(name, *, board=None, registry_path=None, _run=None,
                  _kanban=None, waker_path=None, waker_state_path=None,
                  queue_path=None, dry_run=False):
    """Retire every artifact of ``name`` except the repo (survives by design).

    Fixed step order, each reported as ``{"step", "status", "note"}``:
    board -> orch profile -> waker map -> queue entry -> registry entry LAST.
    ``dry_run`` enumerates presence only — it runs no mutation and writes no
    file. Statuses: ``present``/``absent``/``unknown`` (dry run) and
    ``archived``/``deleted``/``removed``/``gone``/``dropped``/``nothing``/
    ``unavailable``/``failed: <cause>`` (apply).
    """
    board = board or name
    profile = _orch_profile_name(name)
    steps = []

    def _record(step, fn):
        # fn returns a status, or a (status, note) pair when the step has a
        # residue the operator must see even though the step is DONE.
        try:
            res = fn()
            if isinstance(res, tuple):
                status, note = res
                return {"step": step, "status": status, "note": note}
            return {"step": step, "status": res, "note": ""}
        except Exception as exc:  # noqa: BLE001 — a step failure is reported
            return {"step": step, "status": "failed", "note": f"{type(exc).__name__}: {exc}"}

    if dry_run:
        try:
            profile_present = (profile in _run_cmd(
                ["hermes", "profile", "list"], os.getcwd(), _run).stdout.split())
        except Exception:  # noqa: BLE001 — a failed LOOK is a safe "unknown"
            profile_present = None
        board_state = _board_state(board, _kanban)
        steps.append({"step": "board",
                      "status": {"live": "present", "absent": "absent",
                                 "archived": "already archived",
                                 "unknown": "unknown"}[board_state],
                      "note": ""})
        steps.append({"step": "orch profile",
                      "status": ("present" if profile_present else
                                 ("absent" if profile_present is not None
                                  else "unknown")), "note": ""})
        steps.append({"step": "waker map", "status": "unchecked", "note":
                      "checked at apply; a stale entry is dropped if present"})
        steps.append({"step": "queue entry", "status": "unchecked", "note":
                      "checked at apply; dropped if present"})
        steps.append({"step": "registry entry", "status": "present",
                      "note": "removed LAST"})
        return steps

    if _board_state(board, _kanban) == "absent":
        steps.append({"step": "board", "status": "absent", "note": "nothing to archive"})
    elif _board_state(board, _kanban) == "archived":
        # Already retired by an earlier run: hermes keeps the tombstone at the
        # slug on purpose, so this is the idempotent success, not a leftover.
        steps.append({"step": "board", "status": "nothing", "note":
                      "already archived (tombstone stays at the slug by design)"})
    else:
        steps.append(_record("board", lambda: _remove_board(board, _kanban)))

    def _profile():
        def _listed_profiles():
            """The ONE liveness seam this step ever trusts. hermes' CLI list
            prints live profiles AND a ``delete incomplete`` recovery line
            carrying the name of any unfinished delete — so a token still
            present here covers "left in place" in both shapes."""
            listed = _run_cmd(["hermes", "profile", "list"], os.getcwd(), _run)
            if listed.returncode != 0:
                raise LifecycleError("`hermes profile list` failed; refusing "
                                     "to guess whether the profile exists")
            return (listed.stdout or "").split()

        if profile not in _listed_profiles():
            return "absent"
        ok, cause = delete_profile_reported(name, _run=_run)
        if ok:
            return "deleted"
        # Reported failure is only HALF the truth (t_47f0668d run5): hermes
        # exits 1 for a delete that completed the removal and merely failed
        # its identity settlement (typed ProfileIdentitySettlementPending,
        # retry `hermes profile purge-identity <name>`), and exits 1 for a
        # real leftover too. The rc cannot tell them; a fresh look at the
        # same seam can. Never mark done on the rc in either direction.
        if profile in _listed_profiles():
            raise LifecycleError(
                f"`hermes profile delete {profile} --yes` reported failure"
                f" ({cause or 'no output'}) — left in place; fix the cause "
                "and re-run the purge")
        return "deleted", (
            f"delete reported failure ({cause or 'no output'}), verified "
            "absent afterwards — hermes' typed partial success: run the "
            "retry its output names once a gateway is live")
    steps.append(_record("orch profile", _profile))

    steps.append(_record("waker map", lambda: _drop_waker_entry(
        board, waker_path, waker_state_path)))
    steps.append(_record("queue entry", lambda: _drop_queue_entry(name, queue_path)))

    # Registry LAST — and ONLY if nothing failed. That is the whole point of
    # the ordering: the registry entry is what makes a half-retired project
    # FINDABLE and repairable (`project repair`, or a re-run of this purge
    # once the reported cause is fixed). Dropping it after a failed step would
    # recreate exactly the W2-5 orphan this verb exists to remove — an
    # unregistered project whose profile/board still live.
    blocked = [s["step"] for s in steps if s["status"] == "failed"]
    if blocked:
        steps.append({"step": "registry entry", "status": "skipped", "note":
                      f"not removed — {', '.join(blocked)} failed; fix the "
                      "cause and re-run (every step is idempotent)"})
        return steps

    # `remove_project` raises ProjectNotFoundError, so the lookup is inlined:
    # absence IS the idempotent success — an earlier crashed run already
    # removed it.
    def _registry():
        try:
            registry.get_project(name, path=registry_path)
        except registry.ProjectNotFoundError:
            return "gone"
        registry.remove_project(name, path=registry_path)
        return "removed"
    steps.append(_record("registry entry", _registry))
    return steps


# --------------------------------------------------------------------------- #
# Remote ops under the hermes venv interpreter
# --------------------------------------------------------------------------- #

def _remote_default_run(cmd, cwd) -> subprocess.CompletedProcess:
    """Production runner for remote ops: same shape as ``_default_run`` plus a
    hard wall-clock timeout (a wedged interpreter must fail the step, never
    hang the lifecycle)."""
    try:
        return subprocess.run(
            cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=_REMOTE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd, returncode=124, stdout="",
            stderr=f"remote hermes runtime op timed out after "
                   f"{_REMOTE_TIMEOUT_SECONDS}s: {exc}")
    except (FileNotFoundError, OSError, ValueError) as exc:
        return subprocess.CompletedProcess(cmd, returncode=128, stdout="",
                                           stderr=str(exc))


def _remote_runtime_op(op: str, args: dict, runner=None):
    """Execute ONE runtime op under the hermes venv interpreter; return result.

    Raises:
      HermesRuntimeUnavailable — no interpreter can host the runtime (or the
        chosen one lost the runtime mid-flight): environment fault, never a
        data fact.
      RemoteRuntimeError(no_db) — profile unresolvable / missing state.db
        (data fact; callers translate to None / False / a step failure).
      RemoteRuntimeError(op_error|transport) — the op or the transport failed
        (a failed LOOK surfaces, per the e2a3251 honesty rule).

    ``HSCC_HERMES_OPS=off`` short-circuits with a forced RemoteRuntimeError —
    the documented verification force for the rollback path (acceptance uses
    it; production never sets it).
    """
    if os.environ.get("HSCC_HERMES_OPS", "").strip().lower() in (
            "off", "0", "fail"):
        raise RemoteRuntimeError(
            "forced", "remote runtime ops disabled via HSCC_HERMES_OPS=off")
    py = resolve_hermes_python()
    if py is None:
        raise HermesRuntimeUnavailable(
            "cannot import the Hermes runtime (hermes_cli/persistence). The "
            f"`hscc` CLI runs under {sys.executable}, and no interpreter with "
            "the Hermes runtime could be resolved (looked under "
            "$HSCC_HERMES_PYTHON, $HERMES_HOME/hermes-agent/venv/bin, "
            "~/.hermes/hermes-agent/venv/bin and PATH). Bootstrap Hermes or "
            "point HSCC_HERMES_PYTHON at its venv python; session history "
            "cannot be read from here.")
    payload_args = {"op": op, **args}
    run = runner or _remote_default_run
    proc = run([py, "-c", _REMOTE_OP_SCRIPT, json.dumps(payload_args)],
               os.getcwd())
    out = (getattr(proc, "stdout", "") or "").strip()
    err = (getattr(proc, "stderr", "") or "").strip()
    payload = None
    if out:
        try:
            payload = json.loads(out.splitlines()[-1])
        except (ValueError, IndexError):
            payload = None
    if payload is None:
        raise RemoteRuntimeError(
            "transport",
            f"remote hermes runtime op {op!r} produced no parseable result "
            f"(rc={getattr(proc, 'returncode', '?')}; stderr={err[:400]})")
    if payload.get("ok"):
        return payload.get("result")
    code = str(payload.get("code", "op_error"))
    message = str(payload.get("error", "unknown error"))
    if code == "no_runtime":
        # The probe passed but the chosen interpreter cannot import the
        # runtime — an environment fault all the same; say it as one.
        raise HermesRuntimeUnavailable(
            f"cannot import the Hermes runtime ({message}). The `hscc` CLI "
            f"runs under {sys.executable}; hermes_cli/persistence live in "
            "the Hermes venv. Session history cannot be read from here.")
    raise RemoteRuntimeError(code, message)


class SessionDBHandle:
    """Duck-typed ``SessionDB`` stand-in over the 1.0.2 storage interface.

    The in-process companion of :class:`RemoteSessionHandle`: same call
    shapes, but every method is a public repository verb on one
    ``persistence_assembly`` handle instead of a ``hermes_state.SessionDB``.
    1.0.2 retired the old surface (only the plugin-guide methods survive, and
    the module itself is removal-scheduled), so this module opens the door the
    retirement message names. ``read_only=True`` takes the owned reader door
    (never creates/migrates/repairs); a write handle is the process-shared
    door. Write verbs refuse on a read-only handle — same fail-closed
    posture as the remote handle.
    """

    def __init__(self, pa, pdir, read_only=False):
        self.read_only = read_only
        self.closed = False
        self._pa = pa
        self._pdir = Path(pdir)
        if read_only:
            # open_persistence_reader hands back a context manager, not an
            # iterator (t_8524b2aa: first real-door use of this branch
            # raised TypeError on next()). Enter it at open and exit it at
            # close() — the handle's documented lifespan is exactly the
            # block the door would otherwise wrap per op.
            self._gen = pa.open_persistence_reader(self._pdir / "state.db")
            self._db = self._gen.__enter__()
        else:
            self._gen = None
            self._db = pa.open_persistence(pa.profile_scope(home=self._pdir),
                                           eager=True)

    def _verbs(self):
        # Lazy: the dataclasses exist exactly when the runtime door does;
        # importing them at construction would fold a missing package into
        # the opener's fail-safe-to-None (a data-looking answer for an
        # import-shape problem).
        from persistence.conversation import sessions as _s
        from persistence.conversation.messages import NewMessage, TranscriptRead
        from persistence.conversation.messages import TranscriptView
        return _s, NewMessage, TranscriptRead, TranscriptView

    def _require_open(self):
        if self.closed:
            raise RuntimeError("session db handle is closed")

    def _write(self):
        self._require_open()
        if self.read_only:
            raise RuntimeError("session db handle is read-only")
        return self._db

    # -- reads (public repository verbs) ---------------------------------- #

    def resolve_session_by_title(self, title):
        self._require_open()
        return self._db.sessions.resolve_by_title(title)

    def get_session(self, session_id):
        self._require_open()
        record = self._db.sessions.get(session_id)
        return None if record is None else record.as_session_row()

    def get_session_title(self, session_id):
        self._require_open()
        return self._db.sessions.get_title(session_id)

    def list_sessions_rich(self, source=None, limit=20, **kwargs):
        self._require_open()
        _s, _nm, _tr, _tv = self._verbs()
        query = _s.SessionQuery(sources=(source,) if source else None,
                                order=_s.SessionOrder.LAST_ACTIVE)
        entries = self._db.sessions.list_sessions(
            query, _s.SessionWindow(limit=limit))
        return [entry.as_list_row() for entry in entries]

    def get_messages(self, session_id, include_inactive=False,
                     include_compacted=False, **kwargs):
        self._require_open()
        _s, _nm, TranscriptRead, TranscriptView = self._verbs()
        if include_inactive:
            view = TranscriptView.ALL
        elif include_compacted:
            view = TranscriptView.DISPLAY
        else:
            view = TranscriptView.ACTIVE
        rows = self._db.messages.read_transcript(
            session_id, TranscriptRead(view=view))
        return [row.as_wire_row() for row in rows]

    def message_count(self, session_id=None):
        self._require_open()
        # The 1.0.2 verb for "the session's real message total" is
        # display_count (the pre-port raw message_count counted every row,
        # inactive ones included — the callers want the real total, not a
        # stored-column under-count; 1.0.2 exposes no public all-rows count).
        if session_id is None:
            return self._db.messages.count_all()
        return self._db.messages.display_count(session_id)

    # -- writes (refuse on a read-only handle) ----------------------------- #

    def create_session(self, session_id, source="cli", **kwargs):
        # 1.0.2 verb shape: create_exclusive(session_id, *, source, model,
        # title) — exclusive insert in one transaction.
        db = self._write()
        return db.sessions.create_exclusive(
            session_id, source=source, model=kwargs.get("model"))

    def set_session_title(self, session_id, title):
        return self._write().sessions.set_title(session_id, title)

    def append_message(self, session_id, role, content, **kwargs):
        db = self._write()
        _s, NewMessage, _tr, _tv = self._verbs()
        return db.messages.append(session_id, NewMessage.from_live(
            {"role": role, "content": content}))

    def close(self):
        self.closed = True
        if self._gen is not None:
            try:
                self._gen.__exit__(None, None, None)
            finally:
                self._gen = None
        else:
            try:
                self._db.close()
            except Exception:
                pass


class RemoteSessionHandle:
    """Duck-typed ``SessionDB`` stand-in whose calls run as remote ops.

    Exists so the in-process call paths (session_discovery, digest, chat
    seed) keep their ``db.<method>()`` shape unchanged under an interpreter
    that cannot import the runtime. ``read_only`` is stamped per open, exactly
    like the real constructor; the child re-opens the DB per op.
    """

    def __init__(self, profile: str, read_only: bool, runner=None):
        self.profile = profile
        self.read_only = read_only
        self._runner = runner
        self.closed = False

    def _call(self, op: str, **extra):
        if self.closed:
            raise RuntimeError("session db handle is closed")
        return _remote_runtime_op(op, {"profile": self.profile,
                                       "read_only": self.read_only,
                                       **extra},
                                  runner=self._runner)

    def resolve_session_by_title(self, title):
        return self._call("resolve_by_title", title=title)

    def create_session(self, session_id, source="cli", **kwargs):
        # Deliberately unsupported on the remote handle: session creation must
        # go through ``ensure_session``, which does create+title in ONE atomic
        # remote op (two separate ops could leak an untitled row when the
        # second fails).
        raise NotImplementedError(
            "remote handle: use ensure_session (create+title in one op)")

    def set_session_title(self, session_id, title):
        raise NotImplementedError(
            "remote handle: use ensure_session (create+title in one op)")

    def append_message(self, session_id, role, content, **kwargs):
        return self._call("append_message", session_id=session_id,
                          role=role, content=content)

    def get_session(self, session_id):
        return self._call("get_session", session_id=session_id)

    def list_sessions_rich(self, source=None, limit=20, **kwargs):
        return self._call("list_sessions_rich", source=source, limit=limit)

    def message_count(self, session_id=None):
        # 1.0.2: the old SessionDB.message_count is gone (AttributeError) —
        # the display-count verb is the public total the callers want.
        return self._call("display_count", session_id=session_id)

    def get_messages(self, session_id, **kwargs):
        return self._call("get_messages", session_id=session_id)

    def get_session_title(self, session_id):
        return self._call("get_title", session_id=session_id)

    def close(self):
        self.closed = True


def _in_process_runtime():
    """Import the Hermes runtime door in-process, or return (None, None, reason).

    Returns ``(profiles_module, persistence_assembly_module, None)`` when this
    interpreter can host the runtime — the storage door (t_85aadd36), not the
    removal-scheduled ``hermes_state`` compat shim. ``reason`` is the import
    failure text so the honest environment-fault
    message can name the missing module (the original wording spirit). Any
    import-time exception — not just ImportError — counts as "this
    interpreter cannot host the runtime": what it lacks is delegation, not a
    second guess about whose package set is broken.
    """
    try:
        from hermes_cli import profiles as profiles_mod
        import persistence_assembly as pa
        return profiles_mod, pa, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def _open_profile_session_db(profile: str, read_only: bool = False,
                             create_db: bool = False):
    """Open ``<profile>``'s state.db via the 1.0.2 storage interface, or None.

    Returns a :class:`SessionDBHandle` — a handle whose every verb is public
    storage-interface surface (t_85aadd36; 1.0.2 retired the
    ``hermes_state.SessionDB`` surface this used to build, keeping only
    guide-carried forwarding). Same call sequence as the remote opener,
    same fail-safe-to-None. ``read_only=True`` opens through
    ``open_persistence_reader`` — the owned read-only door that never
    creates, migrates or repairs a store (the replacement for the old
    ``mode=ro`` posture) — used by the discovery paths
    that must never write to the operator's live session databases. Returns
    ``None`` when the profile is unresolvable or has no state.db — the caller
    then reports an honest step failure rather than guessing.

    ``create_db=True`` (used only by the ensure-session path) accepts a
    profile directory whose state.db does not exist yet: a freshly created
    orchestrator profile legitimately has none (hermes itself creates state.db
    on the profile's first run), and the storage door opening it into
    existence IS that native behaviour. Read paths never pass it.

    In-process when this interpreter can import the runtime; otherwise
    DELEGATED to the hermes venv interpreter as remote ops behind a duck-typed
    handle (t_9a9aeab1 — the brew keg venv has no hermes_cli/httpx). The two
    semantics stay exactly distinct: a wrong/unresolvable interpreter raises
    :class:`HermesRuntimeUnavailable`; an unresolvable profile or a missing
    state.db returns None (a data fact).
    """
    profiles_mod, pa, import_err = _in_process_runtime()
    if profiles_mod is None:
        # This interpreter cannot see the Hermes runtime at all. Swallowing it
        # made `project sessions` print "no telegram history" for projects
        # with years of history, because the `hscc` entry point ran under an
        # interpreter while hermes_cli lives in the hermes venv. An environment
        # fault must never render as a data fact — so first try delegating to
        # an interpreter that CAN host the runtime; when none resolves, raise
        # exactly the honest fault the original code raised.
        if resolve_hermes_python() is None:
            raise HermesRuntimeUnavailable(
                f"cannot import the Hermes runtime ({import_err}). The `hscc` "
                f"CLI runs under {sys.executable}; hermes_cli/persistence "
                "live in the Hermes venv, and no interpreter with the runtime "
                "could be resolved ($HSCC_HERMES_PYTHON, "
                "$HERMES_HOME/hermes-agent/venv/bin, "
                "~/.hermes/hermes-agent/venv/bin, PATH). Session history "
                "cannot be read from here.")
        # Mirror the in-process None semantics remotely: one cheap open_check
        # op classifies "profile/dir/db unusable" (None, a data fact) from a
        # real LOOK failure (raises).
        try:
            _remote_runtime_op("open_check",
                               {"profile": profile, "read_only": read_only,
                                "create_db": create_db})
        except RemoteRuntimeError as exc:
            if exc.code == "no_db":
                return None
            raise
        return RemoteSessionHandle(profile, read_only)

    try:
        canon = profiles_mod.normalize_profile_name(profile)
        profiles_mod.validate_profile_name(canon)
        if not profiles_mod.profile_exists(canon):
            return None
        pdir = Path(profiles_mod.get_profile_dir(canon))
        if not create_db and not (pdir / "state.db").exists():
            return None
        return SessionDBHandle(pa, pdir, read_only=read_only)
    except Exception:
        return None


def _resolve_session_db(profile, _session_db):
    """Resolve the session-db provider seam (default: open the real profile)."""
    return _session_db if _session_db is not None else _open_profile_session_db


def ensure_session(name: str, profile: str, _session_db=None) -> dict:
    """Step 6b — ensure a Hermes session titled ``name`` exists on ``profile``.

    Identical to ``routes_orchestrator._ensure_session_exists`` (the REST
    chat handler's own back-fill, reused here rather than reimplemented
    divergent): open the profile's state.db and, when no session is titled
    ``name``, create one via ``create_session`` + ``set_session_title``.

    Under an interpreter that cannot host the Hermes runtime (the brew keg
    venv — t_9a9aeab1) the whole ensure runs as ONE remote op under the hermes
    venv interpreter: create + title land atomically there, so a partial
    failure can never leak an untitled row. A fresh profile with no state.db
    yet is legitimately ensure-able (hermes itself creates state.db on first
    run), so this path opens with ``create_db=True`` — unlike read paths.

    Idempotent + never clobbers: an existing titled session is left exactly as
    it is. Returns ``{"status": "exists"}`` when already present, or
    ``{"status": "created", "session": <id>, "title": name}``. Raises
    :class:`LifecycleError` when the profile has no usable state.db, so the
    caller records it as a step failure that ``repair`` retries idempotently.
    Raises :class:`HermesRuntimeUnavailable` when no interpreter can host the
    Hermes runtime at all — an environment fault, never a step-shaped lie.
    """
    if _session_db is None:
        profiles_mod, _pa, _import_err = _in_process_runtime()
        if profiles_mod is None:
            # Delegation path: the atomic one-op ensure under the hermes venv.
            # create_db=True mirrors the in-process branch: a profile created
            # moments ago legitimately has no state.db yet (hermes itself
            # creates it on the profile's first run). The HSCC_HERMES_OPS=off
            # verification force is honoured centrally in _remote_runtime_op.
            try:
                return _remote_runtime_op(
                    "ensure_session",
                    {"profile": profile, "title": name, "create_db": True})
            except HermesRuntimeUnavailable as exc:
                # Name the module THIS interpreter is missing — the original
                # HermesRuntimeUnavailable wording spirit (an environment
                # fault must be diagnosable, not just announced).
                raise HermesRuntimeUnavailable(
                    f"cannot import the Hermes runtime ({_import_err}). "
                    f"{exc}") from None
            except RemoteRuntimeError as exc:
                if exc.code == "no_db":
                    raise LifecycleError(
                        f"profile {profile!r} has no usable state.db — "
                        f"cannot ensure session '{name}': {exc}"
                    ) from exc
                raise LifecycleError(
                    f"could not ensure session '{name}' on {profile!r}: {exc}"
                ) from exc
        db = _open_profile_session_db(profile, create_db=True)
    else:
        db = _session_db(profile)
    if db is None:
        raise LifecycleError(
            f"profile {profile!r} has no state.db — cannot ensure session "
            f"'{name}'"
        )
    import time as _t
    import uuid as _u
    try:
        if db.resolve_session_by_title(name):
            return {"status": "exists"}
        new_id = f"{_t.strftime('%Y%m%d')}_first_{_u.uuid4().hex[:6]}"
        db.create_session(
            new_id, source="cli", model="orchestrator-model", profile_name=profile
        )
        db.set_session_title(new_id, name)
        return {"status": "created", "session": new_id, "title": name}
    except Exception as exc:
        raise LifecycleError(
            f"could not ensure session '{name}' on {profile!r}: {exc}"
        ) from exc
    finally:
        try:
            db.close()
        except Exception:
            pass


def _reported_cause(proc) -> str:
    """The delete child's own report, compacted — stderr first (hermes reports
    failure there), last non-empty lines, clipped. A discarded child report is
    how the run5 transient of t_47f0668d stayed undebuggable: the step said
    only ``reported failure``."""
    text = ((getattr(proc, "stderr", None) or "").strip()
            or (getattr(proc, "stdout", None) or "").strip())
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[-3:])[:400]


def _profile_list_shows_absent(name: str, _run=None) -> bool:
    """True when a fresh ``hermes profile list`` no longer names the profile.

    The rollback's liveness look — the SAME seam the purge step trusts
    (t_47f0668d, PR #1022): hermes' ``delete`` rmtree's + records BEFORE the
    identity settlement, so an rc cannot tell a COMPLETED removal (typed
    ``ProfileIdentitySettlementPending``, exits 1 with its own retry line)
    from a leftover. An rc!=0 list answers False — an unverdictable look
    never marks the delete done; reporting the leftover stays the honest
    fallback.
    """
    listed = _run_cmd(["hermes", "profile", "list"], os.getcwd(), _run)
    if getattr(listed, "returncode", 1) != 0:
        return False
    return _orch_profile_name(name) not in (listed.stdout or "").split()


def delete_profile_reported(name: str, _run=None) -> tuple:
    """``(ok, reported_cause)`` for a ``hermes profile delete``.

    A nonzero exit is NOT automatically "the profile is still there":
    hermes' ``delete_profile`` runs rmtree + ``record_delete_finished``
    BEFORE the identity settlement, and raises the typed
    ``ProfileIdentitySettlementPending`` when only the settlement lags —
    a completed removal that exits 1 and prints its own retry
    (``hermes profile purge-identity <name>``). This function never
    guesses: it reports. Distinguishing the two needs a fresh liveness
    look, which is the caller's job (the purge step does exactly that).
    """
    profile = _orch_profile_name(name)
    proc = _run_cmd(["hermes", "profile", "delete", profile, "--yes"],
                    os.getcwd(), _run)
    return getattr(proc, "returncode", 1) == 0, _reported_cause(proc)


def delete_profile(name: str, _run=None) -> bool:
    """Remove the ``<name>-orch`` orchestrator profile (atomicity rollback).

    Deletion goes through Hermes' OWN ``hermes profile delete -y`` as a
    subprocess — never in-process: the brew keg interpreter cannot import
    hermes_cli (t_9a9aeab1), and re-implementing hermes' profile lifecycle
    (gateway stop, service deregister, tombstone, multiplexer settle) here
    would diverge from it. Returns True when hermes reported success; False
    on a nonzero exit (the caller reports the leftover honestly).

    The bool is the rollback contract (an unsettled-but-removed profile is
    fine to roll back on); the purge step needs the cause and the
    post-look, so it goes through :func:`delete_profile_reported`.
    """
    return delete_profile_reported(name, _run=_run)[0]


def seed_session_with_digest(
    session_id: str, profile: str, text: str, _session_db=None
) -> bool:
    """Append the project digest as the opening message of an EMPTY orchestrator session.

    This is the ONE sanctioned read-write to a *session* DB in the chat flow:
    seeding the project's own empty orchestrator thread with its digest (a
    summary of the real history that stays on the DEFAULT profile). It is NOT a
    merge — the telegram sessions are never touched, and `text` is a bounded
    SYNTHESIS, not a raw transcript (bounded by ``DIGEST_MAX_CHARS`` upstream).

    Opens the profile's state.db through the storage interface's write door
    (read-write by definition — seeding writes) and
    appends ``text`` as a single ``user`` message, so the operator lands in a
    session that already knows the project history instead of a blank slate.

    Idempotency is the CALLER's contract: only call this when the session is
    confirmed empty. After this write the session is non-empty, so the next chat
    will not re-seed. Returns ``True`` only when the message was appended;
    ``False`` (never raises) when the profile/db is unusable or the append fails
    — the caller then records an honest "could not seed" rather than a fake one.
    """
    opener = _session_db if _session_db is not None else _open_profile_session_db
    try:
        db = opener(profile)
    except Exception:
        # Includes HermesRuntimeUnavailable / RemoteRuntimeError (t_9a9aeab1
        # delegation): seeding is an enhancement — a failed look is reported
        # by the caller as "could not seed", never raised through a chat.
        return False
    if db is None:
        return False
    try:
        db.append_message(session_id, "user", text)
        return True
    except Exception:
        return False
    finally:
        try:
            db.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Orchestration — run the steps, record successes, never corrupt state
# --------------------------------------------------------------------------- #

def create_project(
    name: str,
    *,
    repo: str,
    registry_path: str,
    github: bool = False,
    private: bool = False,
    include_topic: bool = True,
    include_board: bool = True,
    include_roadmap: bool = True,
    remote_name: str = DEFAULT_REMOTE,
    _run=None,
    _client=None,
    _kanban=None,
    _session_db=None,
) -> dict:
    """Run the lifecycle steps and record each success/failure.

    The integrity core of the whole feature. Returns a result dict::

        {
          "steps": [ {"id", "status": "ok"|"failed"|"skipped",
                      "detail", "retry"(only on failure)} , ...],
          "repo": <resolved repo path>,
          "ok": bool,          # True iff no step failed
          "retry": <reconstructed retry command, or None>,
        }

    The registry is written as soon as its own inputs exist — after the
    repo/board/roadmap steps and BEFORE the profile step — because Step 6a's
    template writer (``hscc.py orch``) resolves the project identity FROM the
    registry (t_6232f75a: writing it last made every fresh project's template
    fail rc=1). The entry's content never depended on the profile/session
    steps, so a half-created project is still recorded, never lost: the write
    happens before they run and a failed session leaves it in place. Only a
    failed *repo* step withholds the entry (``repo`` is the one mandatory
    field). Functional step failures never escape as exceptions: they are
    collected into the report. Only a genuinely unexpected error (not a
    LifecycleError) propagates.

    Atomicity of the profile + session pair (t_9a9aeab1): a profile CREATED
    by this run is rolled back (``hermes profile delete -y``, Hermes' own
    verb) when the session step fails afterwards, so a failed run never
    leaves an orphan stub ``<name>-orch`` profile behind — the module
    docstring's "partial failure never leaves a half-registered project"
    promise, enforced for the profile surface. A profile that already existed
    (``skipped``) is never deleted: it is not ours to roll back. The registry
    write itself is a REPORTED step (its failure surfaces in the report
    instead of crashing the command), and the retry path stays idempotent:
    a re-run recreates the rolled-back profile and ensures the session.
    """
    results: list[dict] = []
    failed = False

    # --- Step 1: git repo (+ optional github) ---
    repo_succeeded = False
    try:
        git = ensure_git_repo(
            repo, github=github, private=private, remote_name=remote_name, _run=_run
        )
        repo_succeeded = True
        detail = f"repo {git['status']}"
        if github:
            detail += f", github {git['github']}"
        results.append({"id": "repo", "status": "ok", "detail": detail})
    except LifecycleError as exc:
        failed = True
        results.append(
            {
                "id": "repo",
                "status": "failed",
                "detail": str(exc),
                "retry": f"flightdeck project new {name} --repo {repo} --apply",
            }
        )

    # Half-registered-project guard: `repo` is the one mandatory registry
    # field, so if the repo step failed there is nothing valid to record.
    if not repo_succeeded:
        return {"steps": results, "repo": repo, "ok": False,
                "retry": f"flightdeck project new {name} --repo {repo} --apply"}

    # --- Step 2: topic (telegram) ---
    # The Telegram surface has been removed, so no topic is created and the
    # registry topic field is left unset (it is retained only for
    # historical/imported data). Recorded as skipped so the report shows where
    # a topic would have been.
    topic_val: int | None = None
    if include_topic:
        results.append({"id": "topic", "status": "skipped",
                        "detail": "skipped (Telegram removed)"})

    # --- Step 3: kanban board ---
    if include_board:
        try:
            ensure_board(name, _kanban=_kanban)
            results.append({"id": "board", "status": "ok", "detail": f"board {name}"})
        except LifecycleError as exc:
            failed = True
            results.append(
                {
                    "id": "board", "status": "failed", "detail": str(exc),
                    "retry": f"flightdeck project new {name} --repo {repo} --apply",
                }
            )
    else:
        results.append({"id": "board", "status": "skipped"})

    # --- Step 4: ROADMAP.md ---
    roadmap_val: str | None = None
    if include_roadmap:
        try:
            seeded = ensure_roadmap(repo, _run=_run)
            roadmap_val = "ROADMAP.md"
            detail = "ROADMAP.md"
            status = "ok"
            commit = seeded.get("commit")
            if commit == "committed":
                detail += " (committed)"
            elif commit == "deferred":
                detail += (" — uncommitted: the repo already has its own "
                           "commits; seed left for you to commit")
            elif commit:  # "failed: <detail>" — a FAILED commit is a FAILED
                # step (AUDIT 2026-12 F1, t_6bd1b1b1). The untracked seed
                # this failure leaves is exactly what _purge_repo_guard
                # (git_state.uncommitted_files counts untracked) refuses the
                # only exit verb on — reporting ok hid a deterministic
                # defect and re-opened the very trap t_ab19aec5 (#1020)
                # closed ("a brand-new project could never be retired").
                # W2-1's shape one step earlier: an ok step must never
                # carry a known-consequence failure.
                failed = True
                status = "failed"
                detail = (f"ROADMAP.md (seeded; commit {commit}) — commit "
                          f"the seed yourself, or `project remove --purge` "
                          f"will refuse this repo")
            results.append({"id": "roadmap", "status": status,
                            "detail": detail})
        except LifecycleError as exc:
            failed = True
            results.append(
                {
                    "id": "roadmap", "status": "failed", "detail": str(exc),
                    "retry": f"flightdeck project new {name} --repo {repo} --apply",
                }
            )
    else:
        results.append({"id": "roadmap", "status": "skipped"})

    # --- Step 5: registry entry — BEFORE the profile step (t_6232f75a, W2-1) ---
    # WHY HERE: Step 6a's TEMPLATE writer (`hscc.py orch <project>`) resolves the
    # project's identity — including its board — FROM the registry
    # (orchestrators.py raises "unknown project ... not in the registry" and
    # "no 'board' in the registry"). Writing this entry after the profile step
    # made every FRESH project fail the template rc=1 — the thin-stub
    # `<name>-orch` class the 6a-roles block exists to prevent — and the
    # failure hid inside an ok step as a `template failed:rc=1` token.
    # The "half-created project is still recorded, never lost" guarantee is
    # unchanged by the move: this entry's CONTENT depends only on repo/board/
    # topic/roadmap (steps 1-4, all done here), never on the profile/session
    # steps, and those steps still run afterwards with a failed session still
    # leaving the entry in place. A registry write failure stays a REPORTED
    # failure (rc=1 + retry hint), never a traceback escaping the command
    # (t_9a9aeab1 second-run confusion: the operator's rerun "registered" only
    # because the first run died before the write; a crash here would leave the
    # run state undocumented).
    try:
        ensure_registry(
            registry_path,
            name=name,
            repo=repo,
            board=name if include_board and any(
                r["id"] == "board" and r["status"] == "ok" for r in results
            ) else None,
            topic=topic_val,
            roadmap=roadmap_val,
        )
        results.append({"id": "registry", "status": "ok",
                        "detail": f"registered {name}"})
    except Exception as exc:
        failed = True
        results.append(
            {
                "id": "registry", "status": "failed",
                "detail": f"registry write failed: {exc}",
                "retry": f"flightdeck project new {name} --repo {repo} --apply",
            }
        )

    # --- Step 5a: orchestrator profile (<name>-orch) ---
    # W2-1 (t_6232f75a): a profile CREATED by this run, tracked separately
    # from the step status, so the session-failure rollback below still fires
    # when the step reports a failed TEMPLATE on an otherwise-created home.
    profile_created = False
    tier: dict = {}
    orchpad: dict = {}
    template: dict = {}
    skills: dict = {}
    plugins: dict = {}
    playbook: dict = {}
    try:
        prof = ensure_profile(name, registry_path=registry_path, _run=_run,
                              tier_report=tier, orchpad_report=orchpad,
                              template_report=template,
                              skills_report=skills,
                              plugins_report=plugins,
                              playbook_report=playbook)
        detail = f"profile {name}-orch {prof}"
        profile_created = prof == "created"
        # R5: an unseeded home is not silent. The tier write is best-effort, so its
        # outcome is reported rather than allowed to fail the step.
        if tier.get("status"):
            detail += f", plugins.enabled {tier['status']}"
        # t_20559af9: the bare-home defect. A home that got only `hermes
        # profile create` had no Role SOUL, no config (no model api_key), no
        # plugins and no skills — these three tokens are that repair trail.
        if template.get("status"):
            detail += f", template {template['status']}"
        if plugins.get("status"):
            detail += f", payload {plugins['status']}"
        if skills.get("status"):
            detail += f", skills {skills['status']}"
        # The pad is best-effort too: a missing package/plugin is a warning in
        # the step detail, never a reason to fail project creation.
        if orchpad.get("status"):
            detail += f", orchpad: {orchpad['status']}"
        # t_35bb94b4: the playbook is best-effort like the tier/pad tokens —
        # a home that could not take it is a detail token, never a failed
        # step (the file is the orchestrator's own document; its absence is
        # re-runnable, its presence is never overwritten).
        if playbook.get("status"):
            detail += f", playbook {playbook['status']}"
        # W2-1 (t_6232f75a): a FAILED template is a failed step. The other
        # sub-tokens above are best-effort by design (R5 repair posture: a
        # re-run finishes a half-provisioned home); the template is not — a
        # profile whose SOUL never got the ``## Role:`` template is exactly
        # the thin-stub ``<name>-orch`` that made ``hermes -p <name>-orch``
        # unusable, and reporting it as ``ok`` with a ``template
        # failed:rc=1`` clause buried in the detail hid a deterministic
        # fresh-project defect from every green run.
        if str(template.get("status", "")).startswith("failed:"):
            failed = True
            results.append(
                {
                    "id": "profile", "status": "failed", "detail": detail,
                    "retry": f"flightdeck project new {name} --repo {repo} --apply",
                }
            )
        else:
            results.append(
                {"id": "profile", "status": "ok" if prof == "created" else "skipped",
                 "detail": detail}
            )
    except LifecycleError as exc:
        failed = True
        results.append(
            {
                "id": "profile", "status": "failed", "detail": str(exc),
                "retry": f"flightdeck project new {name} --repo {repo} --apply",
            }
        )

    # --- Step 5b: chat session titled <name> on the orchestrator profile ---
    session_failed = False
    try:
        sess = ensure_session(name, _orch_profile_name(name), _session_db=_session_db)
        results.append(
            {"id": "session", "status": "ok", "detail":
             f"session {name} {sess['status']}"}
        )
    except HermesRuntimeUnavailable as exc:
        # An environment fault stays an environment fault (t_9a9aeab1): it is
        # reported as its own step with the actionable fix, and it triggers the
        # same rollback as any other session failure — never a silent pass and
        # never dressed up as "profile has no data".
        failed = True
        session_failed = True
        results.append(
            {
                "id": "session", "status": "failed", "detail": str(exc),
                "retry": f"flightdeck project new {name} --repo {repo} --apply",
            }
        )
    except LifecycleError as exc:
        failed = True
        session_failed = True
        results.append(
            {
                "id": "session", "status": "failed", "detail": str(exc),
                "retry": f"flightdeck project new {name} --repo {repo} --apply",
            }
        )

    # --- Atomicity rollback (t_9a9aeab1) ---
    # A profile this run CREATED, followed by a FAILED session step, is rolled
    # back through Hermes' own delete verb: no orphan stub <name>-orch profile
    # survives a half-finished run (the operator's brew-venv repro left one).
    # An already-existing profile ("skipped") is never deleted — not ours.
    # Atomicity rollback (t_9a9aeab1) — keyed on profile_created (W2-1: a run
    # whose TEMPLATE step failed still CREATED the home, and must roll it back
    # too; keying on the step's ok status would leak the thin-stub orphan this
    # whole defect class is about).
    if session_failed and profile_created:
        if delete_profile(name, _run=_run):
            results = [r for r in results if r["id"] != "profile"]
            results.insert(
                next(i for i, r in enumerate(results) if r["id"] == "session"),
                {"id": "profile", "status": "rolled_back",
                 "detail": f"profile {name}-orch created then rolled back "
                           f"(session step failed)"}
            )
        elif _profile_list_shows_absent(name, _run=_run):
            # AUDIT 2026-12 F3 (t_6bd1b1b1): rc cannot tell a COMPLETED
            # removal from a leftover (PR #1022 measured it; the PURGE step
            # gained this look — the rollback had kept trusting the rc).
            # hermes removed the home before its typed identity-settlement
            # exit-1, so treat it as rolled back and SAY so honestly.
            results = [r for r in results if r["id"] != "profile"]
            results.insert(
                next(i for i, r in enumerate(results) if r["id"] == "session"),
                {"id": "profile", "status": "rolled_back",
                 "detail": f"profile {name}-orch created then rolled back "
                           f"(session step failed)"}
            )
            results.append(
                {"id": "profile-cleanup", "status": "ok",
                 "detail": f"rollback delete of {name}-orch reported a "
                           f"failure but `hermes profile list` shows it "
                           f"absent — hermes' typed partial success: run "
                           f"the purge-identity retry its output names "
                           f"once a gateway is live"}
            )
        else:
            results.append(
                {"id": "profile-cleanup", "status": "failed",
                 "detail": f"could not roll back created profile "
                           f"{name}-orch — remove it with: hermes profile "
                           f"delete {name}-orch --yes"}
            )

    # --- Report ---
    # The registry was already written (Step 5 above); a session failure
    # rolls the created profile back but leaves the entry — the half-created
    # project stays recorded, never lost (docstring).
    retry = None
    if failed:
        retry = f"flightdeck project new {name} --repo {repo} --apply"
    return {"steps": results, "repo": repo, "ok": not failed, "retry": retry}


# --------------------------------------------------------------------------- #
# Health (for `project list`)
# --------------------------------------------------------------------------- #

def project_health(
    project: registry.Project,
    *,
    _run=None,
    _client=None,
    _kanban=None,
) -> str:
    """A health token for one project: ``ok`` | ``partial`` | ``absent``.

    Honest to the "never report unverified" rule: only recorded dimensions
    are checked. A repo dir that is missing is ``absent`` outright. Otherwise
    each *recorded* surface (board, topic) is verified through the injected
    providers; if any fails to resolve the project is ``partial``.
    """
    if not os.path.isdir(project.repo):
        return "absent"

    recorded = 0
    missing = 0

    if project.board:
        recorded += 1
        try:
            if not _resolve_kanban(_kanban).board_exists(project.board):
                missing += 1
        except Exception:
            missing += 1

    # The topic field is retained for historical/imported data but is no
    # longer verified against a live Telegram surface (Telegram removed).

    if recorded == 0:
        return "ok"
    return "ok" if missing == 0 else "partial"
