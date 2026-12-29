#!/usr/bin/env python3
"""Turn dependency-bump PRs into kanban verification cards for the cluster.

The ``check-runtime-deps`` GitHub Action opens a PR (label
``needs-cluster-check``, the repo owner as reviewer) whenever hermes-agent or
sparkrun ships a new release. This watcher — run daily on the gateway — finds
those PRs and creates one kanban card per PR so a worker verifies the bump
end-to-end. Idempotent: a stable ``idempotency_key`` per PR means re-runs never
duplicate a card.

Run under the Hermes venv python (it imports ``hermes_cli.kanban_db``):

    ~/.hermes/hermes-agent/venv/bin/python scripts/dep_pr_watcher.py

Config via env (sensible defaults):
  HSCC_REPO            GitHub repo to watch          (default: pom11/hscc)
  HSCC_PR_LABEL        label the Action sets         (default: needs-cluster-check)
  HSCC_PR_REVIEWER     required review request       (default: repo owner)
  HSCC_DEP_ASSIGNEE    profile to run the card       (default: backend-engineer)
  HSCC_KANBAN_BOARD    board to create verification  (default: hscc)
  HSCC_WORKDIR         repo worktree for the card    (default: ~/dev/hscc)
"""

import argparse
import json
import os
import subprocess
import sys


def _stamp_module():
    """Load ``hscc_daemon/cron_watchers.py``, or None when it cannot be found.

    Every pass stamps through it (GAP-B-4: without a stamp a dead cron job is
    indistinguishable from a healthy idle one — the dep-watcher failed 17
    consecutive runs before anyone noticed). Resolved lazily and defensively:
    a missing stamp module must never stop the watcher's real work, it only
    loses the liveness signal, and that loss is PRINTED (see ``main()``) rather
    than kept quiet.

    Importable from both homes: the repo checkout (``scripts/../hscc_daemon``)
    and the installed runtime (``~/.hermes/plugins``). The checkout's file is
    loaded BY PATH and always wins: importing the package first let a live
    install's deployed copy shadow the tree under test — and stamp through
    older code (t_77db1513). The deployed path is only the fallback when this
    script itself runs from ``~/.hermes/scripts`` (where the sibling does not
    exist).
    """
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.path.dirname(here), "hscc_daemon", "cron_watchers.py"),
        os.path.expanduser("~/.hermes/plugins/hscc_daemon/cron_watchers.py"),
    ]
    try:
        import importlib.util
        path = next((p for p in candidates if os.path.isfile(p)), None)
        if path is None:
            return None
        spec = importlib.util.spec_from_file_location("hscc_cron_watchers", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _stamp_pass(cw, **fields):
    """Best-effort liveness stamp for one pass (GAP-B-4).

    Never raises — a broken stamp module must cost the watcher its liveness
    signal, never its real work (the watcher creating verification cards
    outranks the detector that watches it). Failures print to stderr, which
    hermes keeps in the cron run record.
    """
    if cw is None:
        return False
    try:
        if not cw.stamp("dep_pr_watcher", **fields):
            print("dep_pr_watcher: WARNING - liveness stamp write failed",
                  file=sys.stderr)
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - the stamp must never kill the pass
        print(f"dep_pr_watcher: WARNING - liveness stamp raised: {exc}",
              file=sys.stderr)
        return False


# Make ``hermes_cli`` importable however this is launched (Hermes cron, launchd,
# or a bare python3) — the card creation needs the runtime's kanban_db.
_HERMES = os.path.expanduser("~/.hermes/hermes-agent")
if os.path.isdir(_HERMES) and _HERMES not in sys.path:
    sys.path.insert(0, _HERMES)

# Make ``hscc_daemon`` importable the same way — self-located, never assumed.
# The cron shim (~/.hermes/scripts/hscc-dep-watcher.py) runpy's this file with
# sys.path[0] = the scripts dir only, so the repo root is invisible to the
# gateway interpreter; ensure_cards' ``from hscc_daemon import board_pin`` is
# NOT optional (it is what stops cards being written to the wrong board), and
# it crashed 3 consecutive 08:00 passes with ModuleNotFoundError until the
# script located its own package root (t_e9ad0ee4).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if (os.path.isdir(os.path.join(_REPO_ROOT, "hscc_daemon"))
        and _REPO_ROOT not in sys.path):
    sys.path.insert(0, _REPO_ROOT)

REPO = os.environ.get("HSCC_REPO", "pom11/hscc")
LABEL = os.environ.get("HSCC_PR_LABEL", "needs-cluster-check")
REVIEWER = os.environ.get("HSCC_PR_REVIEWER", REPO.split("/")[0])
ASSIGNEE = os.environ.get("HSCC_DEP_ASSIGNEE", "backend-engineer")
BOARD = os.environ.get("HSCC_KANBAN_BOARD", "hscc")
WORKDIR = os.path.expanduser(os.environ.get("HSCC_WORKDIR", "~/dev/hscc"))


def list_review_prs():
    """Return open PRs with the label AND the reviewer requested.

    Best-effort: any gh/parse failure yields [] (never raises), so a flaky
    network never wedges the daily run.
    """
    try:
        out = subprocess.run(
            ["gh", "pr", "list", "--repo", REPO, "--state", "open",
             "--label", LABEL, "--json", "number,title,url,reviewRequests"],
            capture_output=True, text=True, timeout=60,
        )
        if out.returncode != 0:
            print(f"gh pr list failed: {out.stderr.strip()}", file=sys.stderr)
            return []
        prs = json.loads(out.stdout or "[]")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as e:
        print(f"gh pr list error: {e}", file=sys.stderr)
        return []

    wanted = []
    for pr in prs:
        reviewers = {
            (r.get("login") or r.get("slug") or "").lower()
            for r in (pr.get("reviewRequests") or [])
        }
        if REVIEWER.lower() in reviewers:
            wanted.append(pr)
    return wanted


def _card_body(pr):
    body = (
        f"Verify the runtime dependency bump in PR {pr['url']} "
        f"(\"{pr.get('title', '')}\").\n\n"
        "Steps:\n"
        "1. Read the PR — which dependency moved and to what version.\n"
        "2. NEVER upgrade the running system. No `hermes update`, no change in "
        "~/.hermes or the live sparkrun checkout, no bootstrap, no gateway or "
        "proxy restart: this card runs INSIDE that system. The upgrade is done "
        "by a person, in a maintenance window, after this card.\n"
        "3. Put the new version in a separate folder with its own environment "
        "(a fresh clone at the new tag, HERMES_HOME set to a throwaway "
        "directory).\n"
        "4. Run every component test suite (bootstrap, cluster, commands, "
        "roles, daemon, sparkrun-hermes) against that copy.\n"
        "5. Check that the carried patches still apply to the new tag, and "
        "list what changed upstream in the parts HSCC uses.\n"
        "6. Report what works, what breaks and the steps for the upgrade "
        "window. Do NOT merge "
        "the PR — leave that to the human reviewer."
    )
    # sparkrun cards carry the fork-branch rule inline: the deployed runtime
    # is a rebased fork branch, and a worker that "reinstalls sparkrun" from
    # upstream silently loses the proxy router_settings passthrough + the
    # least-in-flight balancer. Text is shared with the CI PR body via
    # hscc_daemon/dep_bump_guard.py; if that module can't be reached the card
    # says so loudly instead of shipping a rule-less bump card.
    title = (pr.get("title") or "").lower()
    if "sparkrun" in title:
        lines = None
        try:
            import importlib.util
            here = os.path.dirname(os.path.abspath(__file__))
            # Repo checkout: scripts/../hscc_daemon/…  Installed runtime
            # (Hermes cron runs this copy from ~/.hermes/scripts/): the
            # hscc_daemon plugin payload at ~/.hermes/plugins/hscc_daemon/.
            candidates = [
                os.path.join(os.path.dirname(here), "hscc_daemon", "dep_bump_guard.py"),
                os.path.expanduser("~/.hermes/plugins/hscc_daemon/dep_bump_guard.py"),
            ]
            path = next((p for p in candidates if os.path.isfile(p)), None)
            if path is None:
                raise FileNotFoundError(candidates[0])
            spec = importlib.util.spec_from_file_location("dep_bump_guard", path)
            if spec is None or spec.loader is None:
                raise ImportError(path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            lines = mod.fork_rule_block(["sparkrun"])
        except Exception:
            lines = [
                "**GUARD UNAVAILABLE — stop before the sparkrun bump**: could "
                "not load hscc_daemon/dep_bump_guard.py; read it in the repo "
                "first. sparkrun runs from a FORK BRANCH, not upstream main.",
            ]
        body += ("\n\n**sparkrun fork-branch rule (for the upgrade window):**\n"
                 + "\n".join(f"- {ln}" for ln in lines))
    return body


def ensure_cards(prs, *, _kb=None):
    """Create one idempotent verification card per PR. Returns list of task ids."""
    if _kb is None:
        from hermes_cli import kanban_db as _kb
        # ``kanban_db.connect_closing`` is a removal-scheduled compat shim that
        # emits HermesPluginCompatWarning; bind the canonical version from the
        # new module unless a test already set it explicitly on the module.
        if "connect" not in _kb.__dict__:
            try:
                from hermes_cli import kanban_db_connect as _kbc  # noqa: PLC0415
                _kb.connect = _kbc.connect
                _kb.connect_closing = _kbc.connect_closing
            except Exception:
                pass
    created = []
    # t_b014c2b8: this writes cards into a board NAMED by HSCC_KANBAN_BOARD, and
    # under a Hermes cron / worker shell hermes resolves HERMES_KANBAN_DB ahead
    # of that board= argument — so the cards would land on whatever board the
    # pin points at while the log said BOARD. Unlike this script's best-effort
    # helpers (desktop delivery, the liveness stamp), the guard is NOT optional:
    # skipping it is the silent misdirection it exists to prevent, so a missing
    # hscc_daemon raises and GAP-B-4 stamps the pass as failed.
    from hscc_daemon import board_pin
    with board_pin.open_board(_kb, BOARD, multi=True, mode="write") as conn:
        for pr in prs:
            num = pr["number"]
            key = f"dep-check-pr-{num}"
            tid = _kb.create_task(
                conn,
                title=f"verify runtime dep bump — PR #{num}",
                body=_card_body(pr),
                assignee=ASSIGNEE,
                created_by="hscc-dep-watcher",
                session_id="hscc_dep_watcher",
                idempotency_key=key,
                board=BOARD,
            )
            conn.execute(
                "UPDATE tasks SET workspace_kind='worktree', workspace_path=? "
                "WHERE id=?",
                (WORKDIR, tid),
            )
            created.append((num, tid))
        conn.commit()
    return created


def _deliver(body):
    """Send the card-creation notice as a native desktop notification.

    hermes cron ``--deliver desktop`` resolves to no target (silent no-op), so
    the poller notifies directly. Best-effort — never raise into the cron run.
    """
    try:
        # hscc_daemon.desktop is importable when this script runs from the
        # installed HSCC plugin set; fall back to a plain print otherwise.
        from hscc_daemon import desktop

        desktop.send_desktop_notification("HSCC dep-check", body)
    except Exception:
        pass


def main():
    # Silent when idle: an idle run sends no notification. Only speak up when
    # a card is (or already was) created for a pending dep-bump PR.
    cw = _stamp_module()
    if cw is None:
        # Loud in run history (this print IS the hermes cron run record):
        # losing the stamp is losing the detector, and that must be visible.
        print("dep_pr_watcher: WARNING - liveness stamp module "
              "hscc_daemon/cron_watchers.py not importable; this pass is NOT "
              "recorded and the doctor staleness check cannot see it",
              file=sys.stderr)

    prs = list_review_prs()
    if not prs:
        # Idle pass: STILL stamp. "Ran, nothing to do" advancing the stamp is
        # what separates a healthy watcher from a dead one (GAP-B-4).
        _stamp_pass(cw, prs=0, cards=0, idle=True)
        return 0
    created = ensure_cards(prs)
    _stamp_pass(cw, prs=len(prs), cards=len(created), idle=False)
    lines = [f"🔁 HSCC dep-check: PR #{num} → kanban card {tid}"
             for num, tid in created]
    if lines:
        body = "\n".join(lines)
        print(body)  # run-history record (hermes cron runs)
        _deliver(body)  # the notification that reaches the operator
    return 0


def run_with_failure_stamp():
    """main() + the GAP-B-4 crash stamp (the __main__ contract, as a function).

    A crash is a pass that FAILED: stamp it ok=False so the doctor can tell
    "cron fired and the script raised" from "cron never fired". SystemExit is
    deliberately NOT caught — a clean exit must never be recorded as a
    failure — and the original traceback is re-raised untouched.
    """
    try:
        return main()
    except Exception as exc:  # noqa: BLE001 - stamp, then re-raise unchanged
        try:
            cw = _stamp_module()
            if cw is not None:
                cw.stamp_failure("dep_pr_watcher", exc)
        finally:
            raise


if __name__ == "__main__":
    argparse.ArgumentParser(
        allow_abbrev=False,
        description="Create kanban cards for pending dependency-bump PRs.",
    ).parse_args()
    sys.exit(run_with_failure_stamp())
