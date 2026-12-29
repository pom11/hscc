"""project.py — `flightdeck project ...` — lifecycle + registry CRUD.

Presents the project lifecycle (``new``), the read-only registry view
(``list``), and the registry-only commands (``remove``, ``repair``) on top of
:mod:`flightdeck.core.project_lifecycle` (the orchestration) and
:mod:`flightdeck.core.registry` (the store). All logic lives in core — this
module is presentation + argparse + the mutating-command ``--apply`` gate per
the DESIGN ("Mutating without --apply is refused with the plan printed").

Commands:
    new     <name>  wire repo + board + roadmap + registry (idempotent)
    list            name, repo, board, topic, health (read-only)
    remove  <name>  registry entry only by default — NEVER deletes the repo
                    or the topic; ``--purge`` is the real retirement verb
                    (W2-5, t_cfd0d762): board -> orch profile -> waker map ->
                    queue entry -> registry entry LAST
    repair  <name>  same as re-running `new` on an existing (possibly partial)
                    project — fills only what is missing
    pull/push       safe fast-forward pull / gated branch push of registered repos
    chat    [name]  open an INTERACTIVE hermes session on the project's
                    orchestrator (the permanent thread the app + WS relay use)

Hermes surface (audited for the 1.0.2 storage cutover, t_c1c51563)
    This module imports NO Hermes runtime module — not ``hermes_state``,
    ``hermes_cli``, ``persistence*`` or raw ``sqlite3`` — and it never opens or
    holds a ``state.db`` handle, so it has no private-attribute surface for the
    1.0.2 fence (``hermes_state._SessionDB.__getattr__``: anything but the
    plugin-guide verbs raises ``AttributeError("... use the storage interface
    instead")``). Hermes is reached two ways only:

      * the ``hermes`` CLI as a child process (``cmd_chat`` / ``_resume_argv``
        argv, handed to ``tmux_chat``), and
      * the ``_session_db`` / ``_default_db`` seams, which this module passes
        THROUGH unopened — the handle is opened, read and closed in
        :mod:`flightdeck.core.session_discovery` /
        :mod:`flightdeck.core.project_lifecycle`, and any further port onto the
        1.0.2 storage interface (``persistence_assembly``) belongs there.

    Pinned by ``tests/test_project_hermes_surface.py``. A new Hermes import or
    a db-handle attribute call here is that audit failing, not a detail.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ..core import git_state, project_lifecycle, registry
from ..core import session_discovery
from ..core import bindings
from ..core import digest as digest_core
from ..core import tmux_chat
from ..core import tree as tree_core
from ._theme import esc, escape, make_console, panel, status_panel, table

# --------------------------------------------------------------------------- #
# Orchestrator resolver (reused from hscc-roles so CLI/REST/WS never disagree)
# --------------------------------------------------------------------------- #
# The project → orchestrator identity resolver lives in hscc-roles/
# orchestrators.py (vendored verbatim; the REST chat handler in
# hscc-api/routes_orchestrator.py loads it the exact same way). We load it under
# the same sys.path pattern so `hscc project chat <name>` maps a project to the
# SAME {profile, session, board, repo} the iOS app and the WS relay use.
_ROLES_DIR = Path(__file__).resolve().parent.parent.parent.parent / "hscc-roles"
if _ROLES_DIR.is_dir() and str(_ROLES_DIR) not in sys.path:
    sys.path.insert(0, str(_ROLES_DIR))

from orchestrators import (                      # noqa: E402
    OrchestratorError,
    UnknownProjectError,
    resolve_orchestrator,
)
import orch_subscribe                            # noqa: E402


def _apply_orch_subscription_policy(profile):
    """A pane chat is starting: a pane-backed orch must not keep Hermes'
    gateway auto-subscribe gate on (t_31c8b258). Best-effort — opening the
    chat must never fail because the policy could not be applied."""
    try:
        return orch_subscribe.apply_subscription_policy(
            profile, pane_backed=True)
    except Exception:  # noqa: BLE001 — policy is advisory, the chat is not
        return {"action": "error", "changed": False, "profile": profile}


def _not_implemented() -> int:
    print("project: command not recognised. Try `flightdeck project --help`.", file=sys.stderr)
    return 2


# --------------------------------------------------------------------------- #
# new — the idempotent lifecycle command
# --------------------------------------------------------------------------- #

def cmd_new(args: argparse.Namespace) -> int:
    name = args.name
    repo = args.repo or os.path.expanduser(f"~/dev/{name}")
    github = bool(args.github)
    private = bool(args.private)
    apply = bool(args.apply)
    dry_run = bool(args.dry_run)

    plan_lines = [
        f"flightdeck project new {esc(name)}",
        f"  repo    {esc(repo)}" + ("  (--github --private)" if private else ("  (--github)" if github else "")),
        "  topic   forum topic named after the project",
        "  board   kanban board slug = project name",
        "  roadmap ROADMAP.md seeded with Now/Next/Later",
        "  profile <name>-orch Hermes profile, with orchpad (pinned plugin, enabled)",
        "  registry entry binding repo <-> board <-> topic",
    ]
    if dry_run or not apply:
        plan_lines.append("")
        plan_lines.append("plan printed; nothing performed.")
        plan_lines.append("pass --apply to create the project.")
        make_console().print(panel("project new — plan", "\n".join(plan_lines)))
        return 0

    result = project_lifecycle.create_project(
        name,
        repo=repo,
        registry_path=args.registry,
        github=github,
        private=private,
        _run=args.run,
        _client=args.client,
        _kanban=args.kanban,
        _session_db=args.session_db,
    )

    lines = ["\nresult:"]
    for step in result["steps"]:
        mark = {"ok": "ok ", "skipped": "-- ",
                "rolled_back": "rb  "}.get(step["status"], "FAIL")
        lines.append(f"  [{mark}] {esc(step['id']):<8} {escape(step['detail'])}")
        if step["status"] == "failed":
            lines.append(f"         retry: {escape(step.get('retry', ''))}")

    if not result["ok"]:
        retry = result.get("retry")
        lines.append("\npartial failure recorded in the registry; what succeeded is kept.")
        if retry:
            lines.append(f"retry command: {escape(retry)}")
        # A partial failure surfaces as an error-coloured status panel so the
        # operator sees at a glance the project was NOT cleanly created.
        make_console().print(panel("project new", "\n".join(lines), border_style="error"))
        return 1

    lines.append(f"\nproject {esc(repr(name))} created.")
    # The merge queue is NOT auto-registered: a new project has no declared
    # gates and enabling it without gates is a no-op (see
    # merge_queue.default_reason -> "no gates"). Name the enable command
    # instead of writing a state entry, so the operator sees the exact next
    # step (FIX W2-3) without an enabled-but-useless ledger override.
    #
    # OPERATOR CHECKLIST (FIX W2-2/W2-4, t_3f1d6772 e2e). Everything above is
    # what THIS command did; these are the steps only the operator can take.
    # The measured W2 run ended the panel at "created." — nothing named the
    # pane or the fleet-check watch, and a never-paned fresh <name>-orch is
    # exactly how the orchpad no-pane wake-retry loop was BORN (t_a5970748).
    # The waker now also holds such a board in a bounded first-run grace
    # (REASON_FRESH_GRACE), but grace is a backstop, not a delivery: the
    # wake lands only once a pane exists.
    lines.append("next steps:")
    lines.append(f"  pane: open a tmux pane for {esc(name)}-orch in your layout,")
    lines.append(f"        e.g. run `hscc project chat {esc(name)}` there — until a")
    lines.append(f"        pane runs {esc(name)}-orch, the orch waker has no target")
    lines.append("        to deliver to (deferred wakes accumulate meanwhile).")
    lines.append(f"  fleet-check: add '{esc(name)}' to the fleet-check cron's board")
    lines.append("        list if this board should be watched (external cron).")
    lines.append("  hscc merge-queue status          # shows the queue reason for every project")
    lines.append(f"  hscc merge-queue enable {esc(name)}")
    make_console().print(panel("project new", "\n".join(lines)))
    return 0


# --------------------------------------------------------------------------- #
# list — read-only
# --------------------------------------------------------------------------- #

def cmd_list(args: argparse.Namespace) -> int:
    projects = registry.load_registry(args.registry)
    if not projects:
        make_console().print(panel("projects", "[dim]No projects registered.[/dim]"))
        return 0

    if args.json:
        import json
        out = []
        for p in projects:
            out.append(
                {
                    "name": p.name,
                    "repo": p.repo,
                    "board": p.board or "unknown",
                    "topic": p.topic if p.topic is not None else "unknown",
                    "health": project_lifecycle.project_health(
                        p, _run=args.run, _client=args.client, _kanban=args.kanban
                    ),
                }
            )
        print(json.dumps(out))
        return 0

    # Human view: a themed Table (NAME/REPO/BOARD/TOPIC/HEALTH). Rich degrades
    # to plain text on a non-tty stdout — the --json path above stays untouched.
    t = table("projects")
    t.add_column("NAME")
    # REPO is a machine path, so it is the one column that can be longer than the
    # console. It must NOT be `no_wrap=True`: a no-wrap column's minimum width is
    # its full content, so on a deep repo path Rich cannot shrink REPO and shrinks
    # the four flexible columns to zero instead, then clips REPO with an ellipsis
    # anyway — the operator loses NAME/BOARD/TOPIC/HEALTH *and* the path tail
    # (measured at t_89804ce6: `project list` on a 190-char tmp root rendered as
    # `││ /private/…/… ││││`). `overflow="fold"` keeps every character: the path
    # continues on the next line, the label columns keep their content. No console
    # width is involved — `_theme.make_console` still pins 200 for a non-tty.
    t.add_column("REPO", overflow="fold")
    t.add_column("BOARD")
    t.add_column("TOPIC")
    t.add_column("HEALTH")
    for p in projects:
        health = project_lifecycle.project_health(
            p, _run=args.run, _client=args.client, _kanban=args.kanban
        )
        health_cell = f"[ok]{escape(health)}[/ok]" if health == "ok" \
            else f"[error]{escape(health)}[/error]"
        t.add_row(
            escape(p.name),
            escape(p.repo),
            escape(p.board or "unknown"),
            escape(str(p.topic) if p.topic is not None else "unknown"),
            health_cell,
        )
    make_console().print(t)
    return 0


# --------------------------------------------------------------------------- #
# remove — registry entry only by default; --purge is the full retirement (W2-5)
#
# Tree guard (NESTED 02b): a registry entry the tree points at — a `parents`
# key or an effort's `uses` — may not vanish silently: the whole tree.yaml
# becomes unreadable on the next load. `remove`/`remove --purge` name every
# such link and REFUSE, until --drop-tree-links asks them to drop exactly
# those references from the tree first (whole document re-validated, saved
# via core save_tree: backup + atomic replace). The registry file keeps the
# bytes this command always kept it — guard reads only.
# --------------------------------------------------------------------------- #

def _tree_file_next_to(reg_path):
    """tree.yaml sits next to the registry, resolved by core's own law.
    A non-yaml registry path resolves to ITSELF under resolve_tree_path
    (released quirk of the tree surface) — read that as 'no tree file'
    rather than mistaking the registry for one."""
    tp = tree_core.resolve_tree_path(reg_path)
    if reg_path is not None and tp == Path(os.path.expanduser(reg_path)):
        return None
    return tp


def _tree_links_to(name, reg_path):
    """Read-only. Returns (refs, error): human strings naming every tree
    reference to registry entry ``name``, or the read error. The schema
    parse runs WITHOUT registry cross-checks — an unrelated pre-existing
    mismatch is not this remove's business; a file that will not parse at
    all is (fail closed)."""
    tp = _tree_file_next_to(reg_path)
    if tp is None or not tp.exists():
        return [], None
    try:
        t = tree_core.load_tree(str(tp))
    except tree_core.TreeError as exc:
        return [], str(exc)
    refs = []
    if name in t.parents:
        refs.append(f"{name} -> {t.parents[name]} (tree parents link)")
    for n in t.nodes:
        if n.uses and name in n.uses:
            refs.append(f"effort {n.name!r} uses {name!r}")
    return refs, None


def _tree_drop_refs(name, reg_path):
    """Drop every reference to registry entry ``name`` from the tree file.
    Validated as a WHOLE document against the registry WITHOUT ``name``,
    then saved via core's single writer. Returns an error string or None."""
    tp = _tree_file_next_to(reg_path)
    if tp is None or not tp.exists():
        return None
    try:
        t = tree_core.load_tree(str(tp))
    except tree_core.TreeError as exc:
        return f"cannot read {tp}: {exc}"
    t.parents.pop(name, None)
    for n in t.nodes:
        if n.uses and name in n.uses:
            n.uses = [u for u in n.uses if u != name]
    names = [p.name for p in registry.load_registry(reg_path)
             if p.name != name]
    try:
        tree_core.parse_tree(t.to_doc(), names,
                             source=f"drop {name!r} from the tree")
    except tree_core.TreeError as exc:
        return str(exc)
    try:
        tree_core.save_tree(t, str(tp))
    except tree_core.TreeError as exc:
        return str(exc)
    return None


def cmd_remove(args: argparse.Namespace) -> int:
    name = args.name
    purge = bool(getattr(args, "purge", False))
    drop = bool(getattr(args, "drop_tree_links", False))

    refs, tree_err = _tree_links_to(name, args.registry)
    if tree_err is not None:
        print(f"error: refusing to remove {name!r}: cannot read the project "
              f"tree: {tree_err} — repair or remove the tree file first",
              file=sys.stderr)
        return 2
    if args.apply:
        if refs and not drop:
            print(f"error: refusing to remove {name!r}: the project tree "
                  "still points at it:", file=sys.stderr)
            for r in refs:
                print(f"  {r}", file=sys.stderr)
            print("pass --drop-tree-links to remove those references too "
                  "(the tree is re-validated and saved atomically before "
                  "anything else is touched)", file=sys.stderr)
            return 2
        if refs and drop:
            err = _tree_drop_refs(name, args.registry)
            if err is not None:
                print(f"error: refusing to remove {name!r}: cannot clean the "
                      f"project tree: {err}", file=sys.stderr)
                return 2
            for r in refs:
                print(f"dropped tree reference: {r}")
    elif refs:
        # dry-run posture: say it, change nothing.
        print(f"note: the project tree still points at {name!r}:")
        for r in refs:
            print(f"  {r}")
        print("add --drop-tree-links to remove those references when applying.")

    if not purge:
        plan_lines = [
            f"flightdeck project remove {esc(name)}",
            "  this removes the REGISTRY ENTRY only.",
            "  it does NOT delete the git repo.",
            "  (the registry 'topic' field is cleared too — Telegram is removed.)",
            "  to retire the project for real (board, orch profile, waker map,",
            "  queue entry too): add --purge.",
        ]
        if not args.apply:
            plan_lines.append("")
            plan_lines.append("plan printed; nothing performed.")
            plan_lines.append("pass --apply to remove the registry entry.")
            make_console().print(panel("project remove — plan", "\n".join(plan_lines)))
            return 0

        try:
            registry.remove_project(name, path=args.registry)
        except registry.ProjectNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        make_console().print(status_panel(
            f"removed registry entry for {esc(repr(name))}. The repo and topic are untouched.",
            status="ok", title="project remove"))
        return 0

    return _cmd_remove_purge(args, name)


def _cmd_remove_purge(args: argparse.Namespace, name: str) -> int:
    """`project remove --purge` — retire every artifact `new` created, except
    the repo (survives by design). Registry entry goes LAST so a mid-way crash
    leaves a repairable state, never an orphan (t_cfd0d762 / W2-5)."""
    try:
        proj = registry.get_project(name, path=args.registry)
    except registry.ProjectNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    board = proj.board or name

    # Guard: the 'default' board is hermes' own — never purge a project that
    # claims it (same refusal hermes' remove_board makes, made before the
    # other steps so nothing else is touched first).
    if board == "default":
        print("error: refusing to purge — the project's board is 'default', "
              "which cannot be removed.", file=sys.stderr)
        return 2

    # Guard (apply only — a dry run must always print its plan): the repo
    # must be clean/committed before anything is deleted.
    if args.apply:
        dirty_note = _purge_repo_guard(proj.repo, getattr(args, "run", None))
        if dirty_note:
            print(f"error: refusing to purge {name!r}: {dirty_note}",
                  file=sys.stderr)
            return 2

    steps = project_lifecycle.purge_project(
        name,
        board=board,
        registry_path=args.registry,
        _run=getattr(args, "run", None),
        _kanban=getattr(args, "kanban", None),
        waker_path=getattr(args, "waker_path", None),
        waker_state_path=getattr(args, "waker_state_path", None),
        queue_path=getattr(args, "queue_path", None),
        dry_run=not args.apply,
    )

    lines = [f"flightdeck project remove --purge {esc(name)}", ""]
    failed = False
    for st in steps:
        rc = st["status"]
        failed = failed or rc == "failed"
        note = f"  — {esc(st['note'])}" if st.get("note") else ""
        lines.append(f"  {st['step']:<22} {esc(rc)}{note}")
    if not args.apply:
        lines += ["", "plan printed; nothing performed.",
                  "pass --apply to purge the project."]
        make_console().print(panel("project remove --purge — plan",
                                   "\n".join(lines)))
        return 0

    make_console().print(status_panel(
        "\n".join(lines),
        status="error" if failed else "ok",
        title="project remove --purge"))
    if failed:
        print("purge completed with failures — re-run `project remove "
              "--purge --apply` after fixing the reported step (every step "
              "is idempotent).", file=sys.stderr)
        return 1
    return 0


def _purge_repo_guard(repo, _run) -> str | None:
    """Return a refusal reason when the repo is NOT clean/committed; None when
    safe (a missing repo has nothing to lose)."""
    from ..core import git_state
    if not repo or not os.path.isdir(repo):
        return None
    if not git_state.is_repo(repo, _run=_run):
        return None
    dirty = git_state.uncommitted_files(repo, _run=_run)
    if dirty:
        shown = ", ".join(dirty[:5]) + (" …" if len(dirty) > 5 else "")
        return f"repo {repo} has uncommitted changes ({shown})"
    return None


# --------------------------------------------------------------------------- #
# repair — same as re-running `new` on an existing registry project
# --------------------------------------------------------------------------- #

def cmd_repair(args: argparse.Namespace) -> int:
    name = args.name

    try:
        proj = registry.get_project(name, path=args.registry)
    except registry.ProjectNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    repo = args.repo or proj.repo
    github = bool(args.github)
    private = bool(args.private)

    plan_lines = [
        f"flightdeck project repair {esc(name)}",
        f"  repo    {esc(repo)}",
        "  .. ensures repo / topic / board / roadmap / registry are all present",
    ]
    if not args.apply:
        plan_lines.append("")
        plan_lines.append("plan printed; nothing performed.")
        plan_lines.append("pass --apply to repair the project.")
        make_console().print(panel("project repair — plan", "\n".join(plan_lines)))
        return 0

    try:
        result = project_lifecycle.create_project(
            name,
            repo=repo,
            registry_path=args.registry,
            github=github,
            private=private,
            _run=args.run,
            _client=args.client,
            _kanban=args.kanban,
            _session_db=args.session_db,
        )
    except Exception as exc:  # the exact retry needs args; surface clearly
        print(f"error: {exc}", file=sys.stderr)
        return 2

    lines = ["\nresult:"]
    for step in result["steps"]:
        mark = {"ok": "ok ", "skipped": "-- ",
                "rolled_back": "rb  "}.get(step["status"], "FAIL")
        lines.append(f"  [{mark}] {esc(step['id']):<8} {escape(step['detail'])}")
        if step["status"] == "failed":
            lines.append(f"         retry: {escape(step.get('retry', ''))}")

    if not result["ok"]:
        retry = result.get("retry")
        if retry:
            lines.append(f"\nretry command: {escape(retry)}")
        make_console().print(panel("project repair", "\n".join(lines), border_style="error"))
        return 1
    lines.append(f"\nproject {esc(repr(name))} repaired.")
    make_console().print(panel("project repair", "\n".join(lines)))
    return 0


# --------------------------------------------------------------------------- #
# pull — safe fetch + fast-forward-only pull across registered project repos
# --------------------------------------------------------------------------- #

def _target_projects(args: argparse.Namespace, cmd: str) -> list | int:
    """Resolve the projects a pull/push operates on, or an exit code.

    With ``args.name`` set, returns the one matching project (erroring with
    exit code 2 and printing to stderr if it is not in the registry). Without
    a name, returns every registered project that has a ``repo`` configured.
    Returns a list on success, an int exit code on error.
    """
    if args.name:
        try:
            return [registry.get_project(args.name, path=args.registry)]
        except registry.ProjectNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    return [p for p in registry.load_registry(args.registry) if p.repo]


def cmd_pull(args: argparse.Namespace) -> int:
    """`flightdeck project pull [name]` — safe fetch + fast-forward pull.

    Pull is deliberately NOT gated behind ``--apply``: it only ever
    fast-forwards or skips (never force, never stashes, never auto-merges,
    never touches a non-default branch or a dirty tree), so it is low-risk
    enough to run by default like ``standup`` -- a no-op experiment it cannot
    harm the user. The genuinely risky operation in this family is ``push``
    (visible to others), which IS gated behind ``--apply``; see ``cmd_push``.
    """
    resolved = _target_projects(args, "pull")
    if isinstance(resolved, int):
        return resolved
    targets = resolved

    heading = f"flightdeck project pull{esc(' ' + args.name) if args.name else ''}"
    rows = []
    for proj in targets:
        res = git_state.pull_project(proj.repo, _run=args.run)
        rows.append({
            "name": proj.name,
            "repo": proj.repo,
            "status": res["status"],
            "detail": esc(res["detail"]),
            "n": res["n"],
        })

    if getattr(args, "json", False):
        import json
        print(json.dumps(rows))
        return 0

    t = table(heading)
    t.add_column("NAME")
    t.add_column("RESULT")
    for row in rows:
        if row["status"] == "pulled":
            line = f"pulled {esc(row['n'])} commit(s)"
        elif row["status"] == "up_to_date":
            line = "already up to date"
        else:
            line = f"[warn]SKIPPED[/warn]: {escape(row['detail'])}"
        t.add_row(escape(row["name"]), line)
    make_console().print(t)
    return 0


# --------------------------------------------------------------------------- #
# push — push only the current branch, gated behind --apply (never --force)
# --------------------------------------------------------------------------- #

def cmd_push(args: argparse.Namespace) -> int:
    """`flightdeck project push [name]` — push the current branch, gated.

    Push is a \"visible to others\" action, so per the project's safety posture
    (the same gate ``review``/``release`` put behind ``--apply``) it is gated
    here too. Without ``--apply`` it only reports what WOULD be pushed (the
    ahead-count per project) and changes nothing. With ``--apply`` it pushes
    only the branch actually checked out, to its own upstream, never with
    ``--force``.
    """
    resolved = _target_projects(args, "push")
    if isinstance(resolved, int):
        return resolved
    targets = resolved

    apply = bool(args.apply)
    heading = f"flightdeck project push{esc(' ' + args.name) if args.name else ''}"
    rows = []
    for proj in targets:
        branch = git_state.current_branch(proj.repo, _run=args.run)
        upstream = (
            git_state.upstream_of(proj.repo, branch, _run=args.run)
            if branch
            else None
        )
        ahead = (
            git_state.ahead_of_upstream(proj.repo, branch, _run=args.run)
            if branch
            else 0
        )

        if apply:
            res = git_state.push_project(proj.repo, _run=args.run)
            rows.append({
                "name": proj.name,
                "repo": proj.repo,
                "branch": res["branch"],
                "upstream": res["upstream"],
                "ahead": res["n"],
                "status": res["status"],
                "detail": esc(res["detail"]),
            })
        else:
            # Dry-run: report what WOULD be pushed, push nothing.
            if branch is None:
                rows.append({
                    "name": proj.name, "repo": proj.repo, "branch": None,
                    "upstream": None, "ahead": 0,
                    "status": "skipped", "detail": "not a git repository",
                })
            elif branch == "HEAD":
                rows.append({
                    "name": proj.name, "repo": proj.repo, "branch": branch,
                    "upstream": None, "ahead": 0,
                    "status": "skipped", "detail": "detached HEAD; nothing to push",
                })
            elif not upstream:
                rows.append({
                    "name": proj.name, "repo": proj.repo, "branch": branch,
                    "upstream": None, "ahead": 0,
                    "status": "skipped",
                    "detail": f"no upstream tracking branch for {esc(branch)}; nothing to push",
                })
            elif ahead == 0:
                rows.append({
                    "name": proj.name, "repo": proj.repo, "branch": branch,
                    "upstream": upstream, "ahead": 0,
                    "status": "up_to_date", "detail": "nothing to push",
                })
            else:
                rows.append({
                    "name": proj.name, "repo": proj.repo, "branch": branch,
                    "upstream": upstream, "ahead": ahead,
                    "status": "would_push",
                    "detail": f"{esc(ahead)} commit(s) ahead of {esc(upstream)} (pass --apply to push)",
                })

    if getattr(args, "json", False):
        import json
        print(json.dumps(rows))
        return 0

    if not apply:
        # The gate note goes on its own (dim) line so a narrow Rich Table title
        # cannot wrap it mid-phrase and swallow the "nothing was pushed" signal.
        make_console().print(
            f"[dim]{esc(heading)}  (--apply not given: nothing was pushed)[/dim]")
    t = table(heading)
    t.add_column("NAME")
    t.add_column("RESULT")
    for row in rows:
        if row["status"] == "pushed":
            line = f"pushed {esc(row['ahead'])} commit(s) to {escape(row['upstream'])}"
        elif row["status"] == "would_push":
            line = f"would push {esc(row['ahead'])} commit(s) to {escape(row['upstream'])}"
        elif row["status"] == "up_to_date":
            line = "nothing to push"
        else:
            line = f"[warn]SKIPPED[/warn]: {escape(row['detail'])}"
        t.add_row(escape(row["name"]), line)
    make_console().print(t)
    return 0


# --------------------------------------------------------------------------- #
# chat — drop the operator into an INTERACTIVE hermes session on the
# project's orchestrator (the permanent thread the app + WS relay use)
# --------------------------------------------------------------------------- #

def _detect_project(args, registry_path) -> str | None:
    """Resolve the chat target project: explicit name, else detect from cwd.

    Returns the project name, or ``None`` when neither an explicit ``--name``
    nor a cwd match was available (the caller then fails loudly listing the
    valid names). An explicit choice always wins; detection is never silent.
    The detection note goes to STDOUT (the operator's TTY) alongside the
    identity banner — stderr is reserved for errors that exit non-zero.
    """
    projects = registry.load_registry(registry_path)
    explicit = getattr(args, "name", None)
    name, _detected = registry.resolve_project_arg(
        projects, explicit,
        cwd=getattr(args, "cwd", None),
        _print=print,
    )
    return name


def _valid_names(registry_path) -> list[str]:
    from orchestrators import list_registry_projects
    return list_registry_projects(registry_path)


def _resume_argv(resume_id: str, discovery: dict) -> tuple[str, list] | None:
    """Pick ``(profile, argv)`` for ``--resume <id>`` from a discovery result.

    The id may name the project's orchestrator session (on ``<name>-orch``) or
    a telegram session belonging to the project (on the DEFAULT profile). Both
    are resumable; the difference is ONLY the profile hermes must run under —
    get this wrong and `hermes --resume` looks in the wrong profile's DB and
    reports the session missing. Returns ``None`` when the id is not one of the
    project's sessions (the caller fails loudly rather than guessing).
    """
    orch = discovery.get("orchestrator") or {}
    if orch.get("id") == resume_id:
        return (discovery["orch_profile"], ["hermes", "-p", discovery["orch_profile"], "--resume", resume_id])
    for row in discovery.get("telegram", []):
        if row.get("id") == resume_id:
            return (discovery["telegram_profile"], ["hermes", "-p", discovery["telegram_profile"], "--resume", resume_id])
    return None


def _print_history_note(discovery: dict) -> None:
    """Print a TTY note when a project has Telegram history to discover.

    Does NOT auto-resume: telegram sessions are a different thread and merging
    identities silently is worse than the current behaviour. The note points at
    ``project sessions`` and ``--resume``. Writes to stdout (operator-facing),
    matching the identity banner; stderr stays reserved for fail-non-zero.
    """
    rows = discovery.get("telegram", [])
    if not rows:
        return
    total_msgs = sum(r.get("message_count") or 0 for r in rows)
    plural = "" if len(rows) == 1 else "s"
    make_console().print(
        f"[dim]note: {len(rows)} earlier telegram session{plural} for this "
        f"project ({esc(total_msgs)} msgs) — `hscc project sessions "
        f"{esc(discovery['project'])}` to list, `--resume <id>` to open[/dim]"
    )


def _runtime_unreadable_exit(name: str, discovery: dict) -> int:
    """Report an ALREADY-KNOWN environment fault; return the exit code (3).

    The honest shape for "the Hermes runtime could not be read", owned by ONE
    function because three sites must say the same thing in the same words:
    ``cmd_chat`` (before the call that raises it), ``_cmd_chat_resume`` (before
    an unreadable history gets rendered as a typo'd id) and
    :func:`_seed_empty_orchestrator` (the fail-closed backstop). Exit 3 matches
    ``project sessions`` and ``project digest``: an unreadable runtime is never
    an empty history, and never an operator-facing traceback.

    Callers reach this on a verdict discovery already returned — the point is
    that the verdict is ACTED ON before the next Hermes call, because
    :func:`project_lifecycle.ensure_session` deliberately re-raises
    :class:`project_lifecycle.HermesRuntimeUnavailable` (a RuntimeError, not a
    ``LifecycleError``) and no ``except LifecycleError`` can catch that
    (t_4ac8c669).
    """
    print(
        f"project chat: cannot read session history: {discovery['runtime_error']}",
        file=sys.stderr,
    )
    print(
        "    - retry under the Hermes venv, e.g. "
        "~/.hermes/hermes-agent/venv/bin/hscc project chat " + name,
        file=sys.stderr,
    )
    return 3


def _seed_empty_orchestrator(
    name: str, session: str, profile: str, args, discovery: dict, ensured: dict | None,
) -> int:
    """Seed the project's EMPTY orchestrator session with the digest; return an exit code.

    Idempotency is the whole point: seed ONLY when the orchestrator session is
    CONFIRMED empty — either freshly created in this command (``ensured`` is
    ``created``) or a persisted row with ``message_count == 0`` (the provisioning
    placeholder). After one seed the session has the digest message, so the next
    chat sees a non-empty session and does NOT re-seed. Never guessed at: an
    unconﬁrmable session (no row, not just-created) fails closed to no-seed.

    ENV FAULT VS DATA (mandatory): an unreadable Hermes runtime renders as
    ``runtime_error`` — never as "empty session" and never as an uninformed
    seed. When the runtime is unreadable we return 3 (matching ``sessions`` /
    ``digest``) and do NOT seed, because seeding would claim to know a history
    we could not read. ``cmd_chat`` short-circuits on that verdict before it
    even calls ``ensure_session`` (the site where the fault raises), so the
    check here is a backstop, not the primary defence.

    The digest is a SYNTHESIS, and it lands in the project's OWN orchestrator
    thread only — the Telegram sessions stay untouched on the DEFAULT profile.
    This is never a merge (no tool_call adjacency, no compaction-header hijack).

    Returns 0 to continue the attach, or a non-zero exit code to abort (3 on a
    runtime fault). All status goes to stdout (operator TTY); only a genuine
    failure goes to stderr.
    """
    # An unreadable runtime is NOT an empty session — report it and stop rather
    # than seeding an uninformed digest. Discovery already probed the runtime
    # (skip its own probe; it may be unreadable, so reuse discovery's verdict).
    # `cmd_chat` acts on this verdict BEFORE it calls ensure_session (which is
    # where the fault would otherwise surface as a traceback), so for today's
    # caller this is the fail-closed backstop — kept, and worded by the SAME
    # helper, so a future caller that reaches the seed directly cannot invent
    # its own shape (t_4ac8c669).
    if discovery.get("runtime_error"):
        return _runtime_unreadable_exit(name, discovery)

    just_created = bool(ensured and ensured.get("status") == "created")
    orch_row = discovery.get("orchestrator")
    orch_empty = just_created or bool(
        orch_row is not None and (orch_row.get("message_count") or 0) == 0
    )

    # Build the digest with the archive/mapping seams (hidden argv for tests).
    # `_runtime_error_fn` returns discovery's verdict so the digest and the
    # discovery agree about the runtime — one source of truth, no double probe.
    # The digest reads the DEFAULT(telegram) profile's messages, so its
    # session-db source is the same `_default_db` seam discovery uses (None in
    # production -> the real read-only opener).
    digest = digest_core.build_digest(
        name,
        archive_dir=getattr(args, "archive_dir", None),
        mapping_path=getattr(args, "mapping_path", None),
        _runtime_error_fn=lambda: discovery.get("runtime_error"),
        _session_db=getattr(args, "default_db", None),
    )
    digest_sessions = digest.get("sessions") or []
    digest_msgs = digest.get("total_messages", 0)

    if not orch_empty:
        # Non-empty orchestrator session: never re-seed. Honest about what we're
        # NOT doing, and only when a digest would have been seeded (so an active
        # plain session with no archive history isn't spammed on every chat).
        if digest_sessions:
            make_console().print(
                f"[dim]session '{esc(session)}' already has history — not re-seeding "
                f"the {len(digest_sessions)}-thread / {esc(digest_msgs)}-message "
                f"digest[/dim]"
            )
        return 0

    # Orchestrator session IS empty — seed the digest if there is one.
    if not digest_sessions:
        # Nothing to seed. Keep the honest empty-start messaging (a genuinely
        # new project with no archived history, or an empty project with none).
        if just_created:
            make_console().print(
                f"[label]created session '{esc(session)}' on {esc(repr(profile))} "
                f"(first use)[/label]")
        else:
            make_console().print(
                f"[label]session '{esc(session)}' has no archived history — "
                f"starting fresh[/label]")
        return 0

    # Seed: append the digest verbatim as the opening user message. This is the
    # ONE sanctioned read-write to a session DB in the chat flow, and it targets
    # ONLY this project's own empty orchestrator thread.
    # The target id: for a freshly-created session (no persisted id yet) we must
    # seed the REAL created id (``ensured["session"]``), not the name that
    # ``--continue`` happens to resolve by title — otherwise the message would
    # land on an id hermes never continues.
    #
    # The registry's ``session:`` field holds a TITLE, not an id: the
    # provisioning placeholder is ``id='seed-<name>'`` with ``title='<name>'``.
    # Seeding that name handed ``seed_session_with_digest`` an id that does not
    # exist, the write failed, and the operator landed in a blank session with
    # the failure on stderr — observed live on ecofire-bc, which silently
    # started with none of its 6 threads / 964 messages. Use the id of the row
    # DISCOVERY already resolved, so the writer and the reader agree instead of
    # deriving the target twice (the reader was fixed in 01b33a7; this path was
    # missed).
    seed_target = None
    if just_created and ensured and ensured.get("session"):
        seed_target = ensured["session"]
    elif orch_row and orch_row.get("id"):
        seed_target = orch_row["id"]
    seed_target = seed_target or session
    seeded = project_lifecycle.seed_session_with_digest(
        seed_target, profile, digest_core.format_digest(digest),
        _session_db=args.session_db,
    )
    if seeded:
        plural = "" if len(digest_sessions) == 1 else "s"
        make_console().print(
            f"[ok]seeded session '{esc(seed_target)}' with the project digest "
            f"({len(digest_sessions)} thread{plural}, {esc(digest_msgs)} messages)[/ok]"
        )
    else:
        # LOUD, not a stderr line that scrolls past as the chat opens. A silent
        # degrade makes "this project has no history" indistinguishable from
        # "its history was dropped", which is why the ecofire-bc case went
        # unnoticed for a full working session.
        plural = "" if len(digest_sessions) == 1 else "s"
        make_console().print(
            f"[warn]WARNING: could not seed session {esc(repr(seed_target))} with the "
            f"project digest (write failed).[/warn]"
        )
        make_console().print(
            f"[warn]  {len(digest_sessions)} archived thread{plural} / "
            f"{esc(digest_msgs)} messages are NOT in this session. Recover with: "
            f"hscc project digest {esc(name)}[/warn]"
            )
        print(
            f"could not seed session '{seed_target}' with the project digest "
            f"(write failed) — continuing without "
            f"{digest_msgs} messages of history",
            file=sys.stderr,
        )
    return 0


def cmd_chat(args: argparse.Namespace) -> int:
    """`hscc project chat [name] [--resume <id>] [-- <hermes args>]` — interactive hermes.

    Resolves the project → orchestrator identity exactly as the REST chat
    handler does (``resolve_orchestrator``), ensures the permanent session
    exists (creating it on first use, idempotently), prints a banner naming
    the identity the operator is about to speak as, then EXECs hermes
    interactively — a real TTY, stdout never captured, no -q/-Q.

    ``--resume <session_id>`` opens a SPECIFIC session by id instead of the
    orchestrator thread: a telegram session for the project (lives on the
    DEFAULT profile) or the orchestrator session itself. The id is validated
    against the project's discovered sessions so a typo never silently opens a
    fresh, wrong identity. When the project has Telegram history and no resume
    id is given, a note says so rather than silently starting fresh.

    Unknown project: fail loudly, exit 2, and list the valid names. We never
    fall back to a default project or the general orchestrator — silently
    talking to the wrong orchestrator is worse than an error.
    """
    name = _detect_project(args, args.registry)
    if not name:
        valid = _valid_names(args.registry)
        listed = ", ".join(valid) if valid else "(none registered)"
        print(
            f"project chat: no project given and none detected from the current "
            f"directory.\nvalid projects: {listed}",
            file=sys.stderr,
        )
        return 2

    try:
        resolved = resolve_orchestrator(name, path=args.registry)
    except UnknownProjectError as exc:
        valid = _valid_names(args.registry)
        listed = ", ".join(valid) if valid else "(none registered)"
        print(f"project chat: {exc}\nvalid projects: {listed}", file=sys.stderr)
        return 2
    except OrchestratorError as exc:
        print(f"project chat: {exc}", file=sys.stderr)
        return 2

    profile = resolved["profile"]
    session = resolved["session"]
    _apply_orch_subscription_policy(profile)

    resume_id = getattr(args, "resume_id", None)
    if resume_id:
        return _cmd_chat_resume(name, resume_id, args, resolved)

    # Read-only discovery (see session_discovery): surfaces any Telegram
    # history that belongs to the project AND the orchestrator session's own
    # row (title / message count) — the input for the empty-seed decision.
    discovery = session_discovery.list_project_sessions(
        name, path=args.registry,
        _session_db=args.session_db, _default_db=args.default_db,
    )

    # The honesty verdict is ALREADY in hand, and the very next call is the one
    # that raises this fault: `ensure_session` re-raises
    # `HermesRuntimeUnavailable` when no interpreter can host the Hermes
    # runtime (project_lifecycle.py:963-968 — deliberately, "an environment
    # fault, never a step-shaped lie"), and that type is a RuntimeError, NOT a
    # LifecycleError, so the `except LifecycleError` below cannot catch it.
    # Short-circuit here or `project chat` hands the operator a traceback where
    # `project sessions` gives an honest line (t_4ac8c669).
    if discovery.get("runtime_error"):
        return _runtime_unreadable_exit(name, discovery)

    # A brand-new project has no session yet; CREATE it on first use so the
    # subsequent `--continue <session>` resolves. Idempotent, never clobbers.
    # Fail-soft: an ensure that can't verify must not block the attach — the
    # exec'd hermes then fails honestly if the session truly doesn't exist.
    try:
        ensured = project_lifecycle.ensure_session(session, profile, _session_db=args.session_db)
    except project_lifecycle.LifecycleError:
        ensured = None

    # Seed the EMPTY orchestrator session with the project digest so the
    # operator lands in a session that already knows the history instead of a
    # blank slate. Idempotent: seed ONLY when the session is confirmed empty —
    # after one seed the session is non-empty, so a second chat never re-injects.
    # This is a SYNTHESIS seeded into the project's OWN orchestrator thread;
    # the telegram sessions stay untouched in the DEFAULT profile (no merge).
    seed_rc = _seed_empty_orchestrator(
        name, session, profile, args, discovery, ensured,
    )
    if seed_rc != 0:
        return seed_rc

    _print_history_note(discovery)

    # Banner: make the joined identity unmistakable — this is the project's
    # PERMANENT orchestrator thread, shared with the iOS app and the WS relay.
    # A worker once contaminated hscc-orch's permanent session with
    # worker-scoped context; the operator must never be in doubt who they speak
    # as. Explicit > implicit; print before exec'ing so it is on the terminal.
    make_console().print(panel(
        "project chat",
        f"[accent]project {esc(name)} -> profile {esc(profile)}, session '{esc(session)}'[/accent] "
        f"(permanent, shared with the app)"))

    argv = ["hermes", "-p", profile, "chat", "--continue", session]
    trailing = getattr(args, "extra", None) or []
    if trailing:
        argv += list(trailing)

    # tmux-aware (2026-10-13): inside tmux the chat opens here as always;
    # outside, it opens in (or attaches to) the named session hscc-<project>
    # so the iOS app's pane discovery can SEE this REPL. A non-tmux chat
    # requires an explicit Y/N — never a silent fallback. `exec_seam` keeps
    # the execvp contract for tests; `chat_env` pins the branch they test.
    return tmux_chat.launch_interactive_chat(
        name, argv,
        exec_seam=getattr(args, "exec_seam", None),
        env=getattr(args, "chat_env", None),
    )


def _cmd_chat_resume(name: str, resume_id: str, args, resolved: dict) -> int:
    """Exec hermes resuming ``resume_id`` on the project session's right profile.

    Resolves the resume target against the project's discovered sessions so a
    typo'd or foreign session id fails loudly instead of silently starting a
    fresh, wrong identity. The orchestrator session resumes on ``<name>-orch``;
    a telegram session resumes on the DEFAULT profile (get this wrong and
    ``hermes --resume`` looks in the wrong profile's DB and reports "not found").
    """
    discovery = session_discovery.list_project_sessions(
        name, path=args.registry,
        _session_db=args.session_db, _default_db=args.default_db,
    )
    # An unreadable runtime is NOT evidence the operator typo'd the id.
    # `_resume_argv` can only answer "not one of this project's sessions" from
    # the rows it managed to read, and on an env fault there are none — so this
    # branch used to exit 2 telling the operator to fix a typo that is not a
    # typo (the same could-not-look-as-data-fact shape, one branch earlier than
    # cmd_chat's; t_4ac8c669).
    if discovery.get("runtime_error"):
        return _runtime_unreadable_exit(name, discovery)
    target = _resume_argv(resume_id, discovery)
    if target is None:
        valid = (
            f"  {discovery['orch_profile']}: {discovery['orchestrator']['id']}"
            if discovery.get("orchestrator") else ""
        )
        telegram = ", ".join(
            r["id"] for r in discovery.get("telegram", [])
        ) or "(none for this project)"
        print(
            f"project chat: no session '{resume_id}' belongs to project "
            f"{name!r}.\n"
            f"  this project's sessions:\n"
            f"  {valid}\n"
            f"  {discovery['telegram_profile']} (telegram): {telegram}",
            file=sys.stderr,
        )
        return 2

    profile, argv = target
    _apply_orch_subscription_policy(profile)
    make_console().print(panel(
        "project chat",
        f"[accent]project {esc(name)} -> profile {esc(profile)}, resuming session "
        f"'{esc(resume_id)}'[/accent]"))
    # tmux-aware, same door as the plain orchestrator chat (see cmd_chat):
    # --resume opens in tmux when tmux is usable, else explicit Y/N.
    return tmux_chat.launch_interactive_chat(
        name, argv,
        exec_seam=getattr(args, "exec_seam", None),
        env=getattr(args, "chat_env", None),
    )


def cmd_sessions(args: argparse.Namespace) -> int:
    """`hscc project sessions <name>` — every session belonging to a project.

    Lists the project's sessions — the permanent CLI orchestrator session AND
    the Telegram ones whose ``thread_id`` equals the project's registry
    ``topic`` — with id, title, message count, first/last activity and source,
    newest first. Read-only, and not this command's own open either: every
    state.db is opened in :mod:`flightdeck.core.session_discovery` through
    Hermes' read-only opener and closed there; nothing is ever written.
    Post-1.0.2 that opener is the deprecated compat ``SessionDB``, which carries
    only the plugin-guide verbs, so a count here is whatever that reader could
    resolve — the numbers are discovery's, never recomputed here.

    Name & ordering: called ``sessions`` (not ``history`` / ``list``) to match
    ``hermes sessions`` — the CLI the data actually comes from — so the
    subcommand reads as "the project's view of *those* sessions". Actually
    ``sessions`` also shadows nothing in ``project`` and reads naturally:
    ``hscc project sessions <name>``.
    """
    name = args.name
    try:
        discovery = session_discovery.list_project_sessions(
            name, path=args.registry,
            _session_db=args.session_db, _default_db=args.default_db,
        )
    except UnknownProjectError as exc:
        valid = _valid_names(args.registry)
        listed = ", ".join(valid) if valid else "(none registered)"
        print(f"project sessions: {exc}\nvalid projects: {listed}", file=sys.stderr)
        return 2
    except OrchestratorError as exc:
        print(f"project sessions: {exc}", file=sys.stderr)
        return 2

    topic = discovery.get("topic")
    lines = [
        f"project {esc(name)} sessions (topic "
        f"{esc(topic) if topic is not None else '(none)'}, "
        f"telegram profile {esc(discovery['telegram_profile'])}):"
    ]
    # An unreadable runtime is NOT an empty history — say which one it is.
    if discovery.get("runtime_error"):
        lines.append(f"  cannot read session history: {esc(discovery['runtime_error'])}")
        lines.append("    - retry under the Hermes venv, e.g.")
        lines.append(f"      ~/.hermes/hermes-agent/venv/bin/hscc project sessions {esc(name)}")
        make_console().print(panel("project sessions", "\n".join(lines),
                                   border_style="error"))
        return 3

    # Orchestrator session first (the primary identity), then telegram newest-first.
    orch = discovery.get("orchestrator")
    if orch:
        lines.append(escape(_format_session_row(orch, discovery["orch_profile"], current=True)))
    else:
        lines.append(
            f"  {esc(discovery['orch_profile'])}: (no orchestrator session found)\n"
            f"    - `hscc project chat {esc(name)}` creates it on first use"
        )
    if discovery["telegram"]:
        for row in discovery["telegram"]:
            lines.append(escape(_format_session_row(row, discovery["telegram_profile"], current=True)))
    else:
        reason = (
            "project has no telegram topic"
            if topic is None
            else f"no telegram sessions on thread {esc(topic)}"
        )
        lines.append(f"  {esc(discovery['telegram_profile'])}: (no telegram history — {esc(reason)})")
    make_console().print(panel("project sessions", "\n".join(lines)))
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    """`hscc project digest <name>` — a bounded, readable digest of a project's history.

    Synthesises the project's archive markdown (``~/.hermes/archive/telegram/
    <name>/``) into a short human extract: per session, title, date range,
    message count, a bounded ``decided/outcome`` slice, and the resume line.
    Bounded to a few thousand tokens — NEVER the raw transcripts, and never a
    physical merge of sessions (synthesis only, read-only).
    """
    name = args.name
    digest = digest_core.build_digest(
        name,
        archive_dir=getattr(args, "archive_dir", None),
        mapping_path=getattr(args, "mapping_path", None),
        _runtime_error_fn=getattr(args, "runtime_error_fn", None),
        _session_db=getattr(args, "session_db", None),
    )

    if getattr(args, "json", False):
        import json
        out = {
            "project": digest["project"],
            "archive_dir": digest["archive_dir"],
            "total_messages": digest["total_messages"],
            "runtime_error": digest["runtime_error"],
            "sessions": digest["sessions"],
        }
        print(json.dumps(out, indent=2))
        # An env fault is not an empty history — even in JSON, say which one.
        return 3 if digest["runtime_error"] else 0

    text = digest_core.format_digest(digest)
    # The digest is a bounded document; render it in a themed Panel so it reads
    # as one editable block. Markup is escaped so session titles/body text that
    # happen to contain brackets render literally (never interpreted as styling).
    make_console().print(panel("project digest", escape(text)))
    return 3 if digest["runtime_error"] else 0


# --------------------------------------------------------------------------- #
# link / unlink / link --list — metadata on the canonical binding store
# --------------------------------------------------------------------------- #

def cmd_link(args: argparse.Namespace) -> int:
    """`hscc project link <project> <session-id>` — bind a session to a project.

    ``link --list [<project>]`` prints the current bindings instead of writing.
    A real link writes ONE file — the canonical ``~/.hermes/archive/telegram/
    proposals/mapping.json`` — inserting or replacing ``session-id``'s entry
    with ``project = <project>``, ``method = \"manual\"``, ``confidence = 1.0``
    (numeric), and an evidence string naming the operator and date. IDEMPOTENT:
    re-linking the same session to the same project is a no-op; linking to a
    different project overwrites (last-write-wins). It NEVER touches state.db,
    the registry, or a kanban board — fully reversible by editing the file.
    Linking is metadata only; it never physically merges sessions.
    """
    mapping_path = getattr(args, "mapping_path", None)

    if getattr(args, "list", False):
        project_filter = getattr(args, "project", None)
        store = bindings.list(mapping_path, project=project_filter)
        if not store:
            if project_filter:
                make_console().print(panel(
                    "project link", f"no bindings for {esc(repr(project_filter))}."))
            else:
                make_console().print(panel("project link", "no bindings."))
            return 0
        lines = ["project session bindings (project / session / method / confidence):"]
        if not project_filter:
            for sid in sorted(store):
                meta = store[sid]
                lines.append(f"  {escape(meta.get('project','?')):<20} {escape(sid)}  "
                             f"[{escape(meta.get('method','?'))}, {escape(str(meta.get('confidence','?')))}]")
        else:
            for sid in sorted(store):
                meta = store[sid]
                lines.append(f"  {escape(sid)}  [{escape(meta.get('method','?'))}, {escape(str(meta.get('confidence','?')))}]")
        make_console().print(panel("project link — bindings", "\n".join(lines)))
        return 0

    project = getattr(args, "project", None)
    session_id = getattr(args, "session_id", None)
    if not project or not session_id:
        print(
            "project link: need <project> <session-id> (or --list). "
            "Try `hscc project link --help`.",
            file=sys.stderr,
        )
        return 2

    entry = bindings.bind(
        session_id,
        project,
        evidence=getattr(args, "evidence", None),
        mapping_path=mapping_path,
    )
    method_conf = escape(f"[method {entry['method']}, confidence {entry['confidence']}]")
    make_console().print(panel(
        "project link",
        f"linked session {escape(session_id)} -> project {esc(repr(project))} {method_conf}\n"
        f"  evidence: {escape(entry['evidence'])}\n"
        f"  store: {escape(mapping_path or bindings.MAPPING_FILE)}"))
    return 0


def cmd_unlink(args: argparse.Namespace) -> int:
    """`hscc project unlink <project> <session-id>` — remove a binding.

    Removes ``session-id``'s entry from the canonical binding store entirely.
    If there was no such binding, says so and returns 0 (not an error). Writes
    ONLY ``mapping.json`` — never state.db, the registry, or a kanban board.
    Linking is metadata, never a physical merge of sessions.
    """
    session_id = getattr(args, "session_id", None)
    mapping_path = getattr(args, "mapping_path", None)
    if not session_id:
        print(
            "project unlink: need <project> <session-id>. "
            "Try `hscc project unlink --help`.",
            file=sys.stderr,
        )
        return 2
    removed = bindings.unbind(session_id, mapping_path=mapping_path)
    project = getattr(args, "project", None)
    if removed:
        body = (f"unlinked session {escape(session_id)} "
                + (f"from project {esc(repr(project))} " if project else "")
                + "from the binding store.")
    else:
        body = f"unlink: session {escape(session_id)} had no binding — nothing removed."
    body += f"\n  store: {escape(mapping_path or bindings.MAPPING_FILE)}"
    make_console().print(panel("project unlink", body))
    return 0


def _format_session_row(row: dict, profile: str, *, current: bool = False) -> str:
    """One human-readable ``sessions`` line: id, title, msgs, activity, source."""
    first = _fmt_time(row.get("first"))
    last = _fmt_time(row.get("last"))
    marker = " *" if current else "  "
    src = f"{row['source']} ({profile})"
    msgs = row.get("message_count", 0)
    return (
        f"{marker} {src:<24} {msgs:>4} msgs  {first} .. {last}\n"
        f"    {row.get('id')}  {row.get('title')}"
    )


def _fmt_time(ts) -> str:
    """Format a hermes timestamp (float epoch) to a compact ISO/Y-M-D, or '—'."""
    if not ts:
        return "—"
    try:
        import datetime as _dt
        return _dt.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)


# --------------------------------------------------------------------------- #
# playbook — the orchestrator's PLAYBOOK.md, printed and checked (read-only)
# --------------------------------------------------------------------------- #

def cmd_playbook(args: argparse.Namespace) -> int:
    """`hscc project playbook <name>` — print the path + text of the PLAYBOOK.md.

    t_c9c9addf (PLAYBOOK 03): visibility, strictly read-only — this command
    never seeds, fills or touches mtime; ``project new`` / ``orch-sync`` are
    the only writers. The resolver is the shared ``resolve_orchestrator``
    (so ``general`` works and CLI/REST/WS never disagree on the profile).
    ``--check`` prints the path and the four facts instead of the text:
    missing, over 8 KB, ``fill in`` left, days since last change. Exit code
    is 0 for every readable outcome — a stale playbook is a report, and the
    doctor row is the alerting surface.
    """
    # t_5ccf3607: re-assert the roles seam at CALL time, never ride the
    # header's import-time insert — this leg's path-hygienic tests
    # (test_project_lifecycle_orch_provision's _import_flat) strip
    # hscc-roles back off sys.path between cases, and a playbook case
    # after one then died ModuleNotFoundError in the merge-queue gate.
    # Same guard as the header above, same posture as the doctor-side
    # loader in hscc-bootstrap/doctor.py::_load_playbook_status.
    if str(_ROLES_DIR) not in sys.path:
        sys.path.insert(0, str(_ROLES_DIR))
    import playbook_status
    try:
        ident = resolve_orchestrator(args.name, path=args.registry)
    except OrchestratorError as exc:
        print(f"playbook: {esc(str(exc))}", file=sys.stderr)
        return 2
    path = playbook_status.playbook_path(ident["profile"])
    if args.check:
        facts = playbook_status.check_playbook(path)
        lines = [f"path: {path}"]
        if facts["missing"]:
            lines.append("file:   MISSING " + ", ".join(facts["findings"]))
        else:
            lines.append(
                f"file:   present, {facts['size_bytes']} B "
                f"({'OVER 8 KB' if facts['oversize'] else 'within 8 KB'})")
            lines.append(f"fill:   {facts['fill_in']} 'fill in' left")
            lines.append(
                f"last change: {facts['days']} d ago"
                + (" (STALE)" if facts["stale"] else ""))
        make_console().print(panel(f"playbook check — {esc(ident['profile'])}",
                                   "\n".join(lines)))
        return 0
    print(path)
    if not os.path.isfile(path):
        print(f"(missing — `hscc project repair {esc(args.name)}` or "
              "`hscc-roles orch-sync` seeds it)")
        return 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        sys.stdout.write(fh.read())
    return 0


# --------------------------------------------------------------------------- #
# argparse
# --------------------------------------------------------------------------- #

def build_subparser(sub: argparse._SubParsersAction) -> None:
    # prog pinned to the documented invocation: argparse would derive
    # `hscc project project` (parent prog + name) and every subcommand
    # usage line would double the group name even though the alias makes
    # `hscc project <verb>` the canonical spelling (t_36580090).
    p = sub.add_parser("project", prog="hscc project",
                       help="project lifecycle + registry CRUD",
                       epilog="example: hscc project list")
    subsub = p.add_subparsers(dest="project_cmd", metavar="PROJECT_CMD")

    sp = subsub.add_parser("new", help="wire repo + board + roadmap + registry",
                           epilog="example: hscc project new ecofire-app --github")
    sp.add_argument("name", help="project name (also the repo dir basename and board slug)")
    sp.add_argument("--repo", help="repo path (default ~/dev/<name>)")
    sp.add_argument("--github", nargs="?", const=True, default=False,
                    help="create a GitHub remote via `gh` and push")
    sp.add_argument("--private", action="store_true",
                    help="with --github, make the remote private")
    _add_apply(sp)
    sp.set_defaults(func=cmd_new)

    sp = subsub.add_parser("list", help="name, repo, board, topic, health (read-only)",
                           epilog="example: hscc project list")
    sp.set_defaults(func=cmd_list)

    sp = subsub.add_parser(
        "playbook",
        help="print a project orchestrator's PLAYBOOK.md path + text (read-only)",
        epilog="example: hscc project playbook hscc --check   (reports missing / over 8 KB / 'fill in' left / days since last change)")
    sp.add_argument("name", nargs="?", default=None,
                    help="project name ('general' or omitted = main orchestrator)")
    sp.add_argument("--check", action="store_true",
                    help="report the four playbook facts instead of the text")
    sp.set_defaults(func=cmd_playbook)

    sp = subsub.add_parser("remove",
                           help="remove a REGISTRY entry; --purge also retires "
                                "board/profile/waker-map/queue (never the repo)",
                           epilog="example: hscc project remove ecofire-bc --apply\n"
                                  "         hscc project remove ecofire-bc --purge --apply")
    sp.add_argument("name", help="project name in the registry")
    sp.add_argument("--purge", action="store_true",
                    help="retire EVERYTHING `new` created (except the repo): "
                         "archive the board, delete the <name>-orch profile, "
                         "drop the waker orch_map entry, drop the merge-queue "
                         "entry, then the registry entry LAST. Refused while "
                         "the repo has uncommitted changes.")
    sp.add_argument("--waker-path", dest="waker_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for purge tests
    sp.add_argument("--waker-state-path", dest="waker_state_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for purge tests
    sp.add_argument("--queue-path", dest="queue_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for purge tests
    sp.add_argument("--drop-tree-links", dest="drop_tree_links",
                    action="store_true",
                    help="also drop this entry's references from tree.yaml "
                         "(parents rows and effort uses) before removing — "
                         "validated as a whole document and saved "
                         "atomically. Without it, a remove of a linked or "
                         "used entry is refused.")
    _add_apply(sp)
    sp.set_defaults(func=cmd_remove)

    sp = subsub.add_parser("repair", help="re-run `new` on an existing registry project",
                           epilog="example: hscc project repair ecofire-app")
    sp.add_argument("name", help="project name in the registry")
    sp.add_argument("--repo", help="override the repo path (default: from registry)")
    sp.add_argument("--github", nargs="?", const=True, default=False,
                    help="also ensure a GitHub remote via `gh`")
    sp.add_argument("--private", action="store_true", help="private GitHub remote")
    _add_apply(sp)
    sp.set_defaults(func=cmd_repair)

    sp = subsub.add_parser("pull", help="safe fast-forward pull of a registered project's repo",
                           epilog="example: hscc project pull hscc   (no --apply: only ever fast-forwards or skips)")
    sp.add_argument("name", nargs="?", default=None,
                    help="project name (default: every registered project with a repo)")
    sp.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    sp.set_defaults(func=cmd_pull)

    sp = subsub.add_parser("push", help="push the current branch (gated behind --apply, never --force)",
                           epilog="example: hscc project push hscc --apply")
    sp.add_argument("name", nargs="?", default=None,
                    help="project name (default: every registered project with a repo)")
    sp.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    _add_apply(sp)
    sp.set_defaults(func=cmd_push)

    sp = subsub.add_parser("chat", help="open an INTERACTIVE hermes session on the project's orchestrator",
                           epilog="example: hscc project chat hscc   (attaches to the permanent orchestrator thread the app uses)")
    sp.add_argument("name", nargs="?", default=None,
                    help="project name (default: detect from the current directory)")
    sp.add_argument("--resume", dest="resume_id", metavar="SESSION_ID", default=None,
                    help="resume a SPECIFIC session by id (a legacy telegram session for this project, on the DEFAULT profile, or the orchestrator session) instead of attaching to the orchestrator thread")
    sp.add_argument("--archive-dir", dest="archive_dir", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for seed tests
    sp.add_argument("--mapping-path", dest="mapping_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for seed tests
    sp.add_argument("extra", nargs=argparse.REMAINDER,
                    help="trailing args passed through to hermes (after --), e.g. '-- --resume <id>'")
    sp.set_defaults(func=cmd_chat)

    sp = subsub.add_parser("sessions", help="list every session belonging to a project (orchestrator + legacy telegram threads), newest first",
                           epilog="example: hscc project sessions hscc   (resolves registry topic -> sessions.thread_id on the DEFAULT profile; read-only)")
    sp.add_argument("name", help="project name in the registry")
    sp.set_defaults(func=cmd_sessions)

    # digest — bounded, readable synthesis of the project's archive history.
    sp = subsub.add_parser("digest", help="bounded digest of a project's archive history (title/date-range/count/decision/resume per session)",
                           epilog="example: hscc project digest hscc   (reads the project's archive folder under ~/.hermes/archive/telegram/; bounded to a few thousand tokens, never raw transcripts)")
    sp.add_argument("name", help="project name in the registry")
    sp.add_argument("--json", action="store_true", help="emit machine-readable JSON (clean, not byte-exact to anything)")
    sp.add_argument("--archive-dir", dest="archive_dir", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for tests
    sp.add_argument("--mapping-path", dest="mapping_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for tests
    sp.set_defaults(func=cmd_digest)

    # link — bind a session to a project (metadata only; never merges).
    # `link --list [<project>]` prints; `link <project> <session-id>` writes.
    sp = subsub.add_parser("link", help="bind a session to a project (or --list bindings)",
                           epilog="example: hscc project link hscc <session-id>\n"
                                  "         hscc project link --list\n"
                                  "         hscc project link --list hscc  (just one project)")
    sp.add_argument("project", nargs="?", default=None,
                    help="project name (with --list: filter to this project)")
    sp.add_argument("session_id", nargs="?", default=None,
                    help="session id to bind to the project")
    sp.add_argument("--list", action="store_true",
                    help="print bindings instead of writing (optionally filtered to <project>)")
    sp.add_argument("--mapping-path", dest="mapping_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for tests
    sp.add_argument("--evidence", dest="evidence", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for deterministic tests
    sp.set_defaults(func=cmd_link)

    # unlink — remove a session's binding entry entirely.
    sp = subsub.add_parser("unlink", help="remove a session's binding from the binding store",
                           epilog="example: hscc project unlink hscc <session-id>")
    sp.add_argument("project", nargs="?", default=None,
                    help="project name the session was linked to (informational)")
    sp.add_argument("session_id", nargs="?", default=None,
                    help="session id to unbind (removed from mapping.json entirely)")
    sp.add_argument("--mapping-path", dest="mapping_path", default=None,
                    help=argparse.SUPPRESS)  # hidden seam for tests
    sp.set_defaults(func=cmd_unlink)


def _add_apply(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--apply",
        action="store_true",
        help="perform the change (mutating commands are dry-run by default)",
    )
    sp.add_argument(
        "--dry-run",
        action="store_true",
        help="print the plan and touch nothing (alias of simply omitting --apply)",
    )


def run(args: argparse.Namespace, registry_path: str) -> int:
    """Entry from cli.py: run a project subcommand.

    Attaches the injectable hooks (git runner, kanban
    provider) to args so core calls are stubbable in tests without any of
    them touching a real system.
    """
    args.registry = registry_path
    args.run = getattr(args, "run", None)
    args.client = getattr(args, "client", None)
    args.kanban = getattr(args, "kanban", None)
    args.session_db = getattr(args, "session_db", None)
    args.default_db = getattr(args, "default_db", None)
    args.cwd = getattr(args, "cwd", None)
    args.exec_seam = getattr(args, "exec_seam", None)
    args.mapping_path = getattr(args, "mapping_path", None)

    func = getattr(args, "func", None)
    if func is None:
        return _not_implemented()
    return func(args)
