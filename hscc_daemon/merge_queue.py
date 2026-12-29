"""Local merge queue for project PRs (MQ1).

The daemon owns a FIFO of green PRs per repo. One PR is processed per repo
per tick, in a dedicated git worktree under
``~/.hscc/merge-queue/<project>/`` — never the operator's checkout:

    fetch origin -> rebase PR head onto origin/<base> -> project gates ->
    push --force-with-lease -> gh pr merge --squash --delete-branch

SAFETY INVARIANT — a DRAFT PR is never readied and never merged by the queue.
Draft state is checked at every gate (`_pr_ready`) AND one last time at the
merge step itself (``_merge_draft_guard``, whose own read must answer before
the merge runs; an unreadable answer HOLDS the claim). ``gh pr ready`` — the
command that UN-drafts a PR — is not and must never be a verb this module
runs: converting a PR out of draft belongs to the reviewer, never to the
merge engine.

``<base>`` is the repo's default branch (detected from ``origin/HEAD``, so a
``master`` repo works too) unless the registry declares
``merge_queue.base_branch``. A PR whose ``baseRefName`` is not that branch is
refused once with a clear reason, never retried. Cross-repository (fork) PRs
are refused the same way: the queue only pushes branches in the project's own
repo. Projects that share one repo path share one FIFO and one per-repo lock,
so two registry names cannot run two PRs against the same checkout at once.

A conflict or a red gate aborts cleanly, comments on the PR, hands the card
back to its worker as a resolve step, and drops the PR from the queue.
Everything the queue needs to survive a daemon restart is persisted in
``~/.hscc/merge-queue-state.json`` (atomic replace + fsync); a run that dies
mid-flight is recovered to the head of its project's queue on the next tick.

A PR that is not green yet sits in ``waiting``; EVERY tick re-checks that list
(one cheap ``gh pr view`` per entry) and returns the green ones to the FIFO,
whether or not the active queue is empty.  That drain is the ONLY door back:
the claim step never takes an entry out of ``waiting`` itself, because anything
still there was probed on this same tick and found not green.  A wait-listed
PR whose checks are ``red`` on the CURRENT head — a terminal fail on the
exact sha, not a run a newer commit cancelled, not a FAILED still reported
for a superseded head — gets its branch updated onto the current base with
``gh pr update-branch``, which re-runs CI on a base that may since have been
fixed; the entry records the base sha it was refreshed onto, so this happens
at most once per base commit per PR and cannot loop.  After a push the new
head's CI is usually pending, so the entry keeps its in-flight claim at
``ci-pending`` and
is re-read each tick until green (merge that exact SHA), red (hand back) or the
CI budget expires (release to the rechecked wait list) — never re-gated on the
same pushed head. GitHub answers ``mergeable: UNKNOWN`` for a few seconds after
the base moves; that is re-polled, and a still-undecided entry keeps the head
slot instead of being parked in ``waiting``.

The queue is **on by default** for a project that has all three of: a git
checkout at its registry ``repo``, a ``github.com`` ``origin`` remote, and
declared gates (``merge_queue.gates``) or hscc's built-in gates::

    merge_queue:
      # Optional explicit override; omit to follow the default-on rule.
      # enabled: false
      gates: ["python3 scripts/address_guard.py --tracked", "bash scripts/run_tests.sh"]
      timeout_s: 3600

A project missing one of the three stays off and ``hscc merge-queue status``
prints why (``no repo`` / ``no GitHub remote`` / ``no gates``). The ``hscc``
project gets its own defaults (address guard + pytest legs, plus
``build_check.sh`` for whichever app tree the PR touched) when the registry
entry does not declare gates. An explicit ``enable``/``disable`` from the CLI
is stored in the ledger and always wins over the default.

The local pytest gate is deliberately narrow: for hscc's built-in defaults it
runs only the test legs whose directories the rebased diff touches, through
``HSCC_TEST_LEGS``. A diff that touches a shared harness file (the runner,
conftest, CI config, changelog tooling, requirements, the install payload) or
more than :data:`MAX_LOCAL_TEST_LEGS` legs falls back to the whole roster.
Nothing is lost by that: GitHub CI runs the full suite on the pushed head, and
:func:`_post_push_ready` refuses to merge unless the PR's checks are green on
that exact SHA.

This module is deliberately a plain git + gh implementation: no GitHub org,
no GitHub merge queue. Tests inject the ``git``/``gh`` runners and use a
throwaway bare origin + clone, so no test touches a real repository.
"""

from __future__ import annotations

import contextlib
import datetime
import getpass
import hashlib
import inspect
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse

STREAM_NAME = "merge_queue"
STATE_VERSION = 1

DEFAULT_GATE_TIMEOUT_S = 3600
DEFAULT_PROCESS_TIMEOUT_S = 120
MAX_GATE_TAIL_LINES = 40
MAX_ERROR_ATTEMPTS = 3

#: How long a gate group orphaned by a daemon restart gets to honour SIGTERM
#: before it is SIGKILLed (see :func:`_reclaim_orphan_gate`).  The gate runs in
#: its own session, so the kernel does not take it down with the daemon.
ORPHAN_GATE_TERM_GRACE_S = 5.0
ORPHAN_GATE_TERM_POLLS = 20

#: Cap on the retry error kept in ``last_error``. The first line stays the
#: exception type + message (what a surface renders), followed by the tail of
#: the traceback; the cap keeps a pathological traceback out of the ledger.
MAX_LAST_ERROR_CHARS = 2000

#: How much of a red gate's output the engine keeps for AFTER-THE-FACT triage
#: (t_5655fdfd: PR #1074's 00:45Z leg went red inside the daemon and NOTHING was
#: written down — the WARN line named only the command, and the same head came
#: back 12/12 green from the reviewer's shell two hours later. With nothing
#: kept, "flaky leg" vs "real break" is unanswerable and the only remedy is to
#: re-run and hope.)
#:
#: Two sinks, because they answer two different readers: the DAEMON LOG is what
#: an operator greps at the moment of failure, so it gets the tail inline; the
#: per-attempt FILE is what survives log rotation and is what a card written an
#: hour later can still quote.
#:
#: 200 lines, not 40: the 40-line handback tail is a comment body and is
#: deliberately short (see :data:`MAX_GATE_TAIL_LINES`); an archived evidence
#: file has no such cost, and a 12-leg run buries its failing leg far deeper
#: than 40 lines.
MAX_LOG_TAIL_LINES = 200

#: Provenance labels for the two sinks. These are not decoration: the reader of
#: a red-gate artifact hours later decides *whether a line the file does not
#: contain was ever printed* from this label alone, so the label must describe
#: exactly what the runner kept.
#:
#: The window is cut inside :func:`_run_gate`, where the raw text still exists.
#: What the runner RETURNS on a fail is :func:`_gate_report` — a curated digest
#: of a 3-regex failure-line harvest plus a 40-line tail — and the line that
#: names the problem is usually prose the harvest does not match, sitting far
#: above the 40-line window. Feeding the sinks that digest and calling it
#: "stdout+stderr" is how an evidence file ends up lying about the run.
RAW_TAIL_SOURCE = (f"verbatim tail of the last {MAX_LOG_TAIL_LINES} lines of "
                   f"raw stdout+stderr")
#: The fallback, and the honest wording for it: a digest is still worth keeping,
#: it just is not the raw run.
REPORT_TAIL_SOURCE = (f"curated digest only: failure lines + the last "
                      f"{MAX_GATE_TAIL_LINES} lines (no raw window)")

#: How many evidence files a project keeps. The dir lives with the queue, so it
#: is bounded the way the queue is: a red PR retried every tick must not grow
#: the directory without limit (the files are per-attempt, and a leg prints a
#: whole suite).
GATE_TAIL_FILES_KEPT = 10

#: Dir name under the queue root. Dotted so it can never be confused with a
#: project's worktree, which is also a direct child of the queue root.
GATE_TAIL_DIRNAME = ".gate-tails"

#: Age after which a `.gate-tail-*.tmp` in that dir is a crashed write rather
#: than one in flight (see :func:`_prune_gate_tails`). The queue runs one gate
#: per project at a time, so nothing legitimately lives here for a minute.
GATE_TAIL_TMP_STALE_S = 60

#: How many verbatim failure lines a red handback carries ahead of the tail.
#:
#: The tail alone cannot name a failing test: `scripts/run_tests.sh` runs 12
#: legs, so a leg that goes red in the middle has ~60 lines of later legs and
#: trailing stderr printed after its own `FAILED path::test` line, and the
#: 40-line window is already full of them (measured on PR #673, 2026-11-23).
#: Reading the FULL output is therefore the fix, and this cap is what keeps
#: that safe: a branch whose fixture blew up can print hundreds of `FAILED`
#: rows, and a card comment is a triage surface, not a log file.
MAX_FAILURE_LINES = 25

#: Per-line cap. A pytest short-summary line ends with the failure reason, and
#: the reason is unbounded (`assert` can carry a whole dict). The part triage
#: reads — `FAILED path::test` — is at the front, so a long line is shortened
#: rather than dropped.
MAX_FAILURE_LINE_CHARS = 300

#: GitHub answers ``mergeable: "UNKNOWN"`` for every open PR for a few seconds
#: after the base branch moves (measured: all 13 open PRs, then MERGEABLE /
#: CONFLICTING on a second ``gh pr view``).  That is "not decided yet", not
#: "not ready": re-poll a bounded number of times before believing it.
#: Read at CALL time so a test can retune/zero the delay.
MERGEABLE_POLL_ATTEMPTS = 3
MERGEABLE_POLL_DELAY_S = 5.0

#: The same read-after-write lag exists for ``headRefOid`` itself: for a few
#: seconds after a push ``gh pr view`` still answers the head from BEFORE it.
#: The queue pushes heads constantly (its own force-push before a merge), so
#: this one is expensive — measured 2026-11-25 on 2.17.5, the daemon read the
#: pre-push head of its OWN push twice (#742 at 00:53:49Z, #761 at 00:09:56Z)
#: and called it "a worker pushed over us", releasing a claim whose ~75-minute
#: gate had already passed.  A lagging read is re-polled a bounded number of
#: times and then HELD, never released; see ``_settle_pushed_head``.
#: Read at CALL time so a test can retune/zero the delay.
HEAD_READ_POLL_ATTEMPTS = 5
HEAD_READ_POLL_DELAY_S = 3.0

#: The in-flight stage of a PR whose head the queue pushed and whose CI has not
#: answered yet.  The claim is HELD here (no re-rebase, no re-gate) and
#: re-read on every tick until the checks are green or red.
CI_PENDING_STAGE = "ci-pending"

#: The in-flight stage of a claim the operator removed while its gate was
#: still running.  The claim is HELD here on purpose (see
#: :func:`remove_from_queue`): the work is live, so the ledger must not report
#: an idle repo.  The running processing settles it at its next checkpoint,
#: and the dead-run recovery drops it instead of requeuing it.
CANCELLING_STAGE = "cancelling"

#: Set on an in-flight claim that a ``remove`` deferred. Its presence — not the
#: stage — is what ``_cancel_reason`` and the recovery read.
CANCEL_KEY = "cancel_requested"

#: How long a pushed head may keep the claim while CI stays silent.  Past this
#: the entry goes back to the wait list (which every tick rechecks), never
#: terminal: a CI that never reported is not a verdict about the code.  A
#: project overrides it with ``ci_pending_timeout_s`` in its registry
#: ``merge_queue`` block (seconds).  The default is deliberately generous:
#: GitHub's macOS runners are regularly backlogged for 30+ minutes, and a
#: shorter budget only re-claims and re-gates the same PR.
CI_PENDING_TIMEOUT_S = 3600
CI_PENDING_TIMEOUT_KEY = "ci_pending_timeout_s"

#: How long an entry may stay in the wait list before the queue drops it.  The
#: wait list re-reads every waiting PR on every tick and, since cards 1 and 2,
#: even refreshes and hands one back — but until now it never gave up, so a PR
#: nobody was pushing any more waited on nobody forever.  A project overrides it
#: with ``waiting_max_age_s`` in its registry ``merge_queue`` block (seconds).
WAITING_MAX_AGE_S = 24 * 3600
WAITING_MAX_AGE_KEY = "waiting_max_age_s"

#: Rows the red-drop self-heal watch (:func:`_watch_red_dropped`) keeps at
#: most, newest first. The 24 h budget already ages rows out; this bounds
#: the ledger against one project whose branch is red forever.
WATCH_RED_DROPPED_KEPT = 20

#: The gate runs at the daemon's OWN scheduling posture: no `taskpolicy` prefix.
#:
#: There used to be one.  The daemon's launchd job set `ProcessType =>
#: Background`, everything under it was scheduled as background work, and
#: `t_7bccacef` wrapped the gate in `taskpolicy -c utility` to lift it out.  That
#: clamp did nothing, and the numbers below are from real launchd rather than
#: from a shell that only looks like it (2026-11-25, throwaway probe jobs
#: bootstrapped into this host's `gui/<uid>` domain, each running a fixed
#: 40-million-iteration CPU loop; `docs/audits/merge-queue-gate-leg-timings_t_fdc2bff0.md`
#: §3 reached the same conclusion modelling Background with `taskpolicy -b`):
#:
#:   launchd ProcessType | gate leg                      | `ps -o pri` |  it/s
#:   ------------------- | ----------------------------- | ----------- | -------
#:   Background          | plain                         | 4           |  5.5 M
#:   Background          | `taskpolicy -c utility`       | **4**       |  5.6 M
#:   Standard            | plain                         | 20          | 39.1 M
#:   Standard            | `taskpolicy -c utility`       | 20          | 41.9 M
#:
#: Two things follow.  Under Background the elevation does not take: a clamped
#: child keeps pri 4 and pays the whole ~7x, so the clamp was never the
#: protection it read as.  Under `Standard` — the posture the operator moved the
#: daemon to (t_ae87b783) — the job's children already sit in the utility band,
#: so asking for utility is a no-op rather than an upgrade.  And it cannot be
#: repaired: `taskpolicy -c` parses only `utility`, `background` and
#: `maintenance` (`-c default` answers "Could not parse 'default' as a QoS
#: clamp"), so there is no clamp meaning "standard" to ask for at all.
#:
#: The single lever that reaches the tax is the operator-owned plist key, and it
#: is `Standard` in every emitter now — com.hermes.hscc_daemon.plist.template,
#: install.py and hscc-project/flightdeck/commands/daemon_install.py — each
#: pinned by a test, because a bootstrap that reintroduced `Background` costs
#: every gate 3-7x silently (measured: a 1323 s roster ran ~75 min in the gate).
#: Re-add a clamp here only with new measurements showing it moves `ps -o pri`.

#: How often a running gate re-stamps the health stream (see
#: :class:`_GateLiveness`). 30 s is 1/20 of verify's 600 s staleness budget for
#: this stream, so one lost heartbeat costs a stamp, never the verdict.
#: Read at CALL time (not bound into a default argument), so a test or an
#: operator can retune it by rebinding the module attribute.
LIVENESS_STAMP_S = 30

#: Every heartbeat thread is named with this prefix — the "no heartbeat
#: outlives the gate" contract is asserted by looking for live threads by name.
_LIVENESS_THREAD_PREFIX = "mq-gate-liveness"

#: How often a live gate leg re-reads the ledger to ask whether the entry it is
#: gating still exists (see :class:`_GateCancelWatch`). This bounds how long a
#: *cancelled* leg may keep running; it can never end a leg the queue still
#: wants, because the decision is the ledger's answer, not this timer's.
#: Read at CALL time, so a test can retune it without waiting 30 s.
GATE_CANCEL_POLL_S = 30

#: Same lookup and same contract as ``_LIVENESS_THREAD_PREFIX``: a cancellation
#: watcher must not outlive the leg it watches.
_CANCEL_THREAD_PREFIX = "mq-gate-cancel"

#: How often an overlapping local gate asks GitHub whether the pushed head's
#: checks have gone red (see :class:`_OverlapCiWatch`).  Each poll is one
#: ``gh pr view``, so this deliberately matches the gate's own cancellation
#: cadence: a red CI is caught within one poll without turning a long gate into
#: hundreds of API reads.  Read at CALL time, so a test can retune it.
OVERLAP_CI_POLL_S = 30

#: Project whose queue overlaps its local gate with GitHub CI when its registry
#: row does not say either way.  Every other project keeps the sequential order.
OVERLAP_CI_DEFAULT_PROJECT = "hscc"

#: The PR URL shape workers leave in a card comment (same shape Hermes'
#: respawn guard recognises). Owner/repo are captured too: auto-enqueue must
#: only accept a URL from the project's OWN origin remote.
PR_URL_RE = re.compile(
    r"https?://github\.com/(?P<owner>[^/\s]+)/(?P<repo>[^/\s]+)/pull/"
    r"(?P<number>[1-9][0-9]*)")

#: Card statuses that mean "no worker will ever pick this up again". Hermes
#: closes (``done``) a card when its PR opens, so this is the common case for a
#: queued PR: commenting on that card and reassigning it is a no-op and the red
#: PR is stranded. ``archived`` is the same from the other end.
CLOSED_CARD_STATUSES = ("done", "archived")

#: Priority for a fix card the queue has to cut because the handed-back card
#: is gone. Same as the operator's own "fix this red PR" cards (2).
FIX_CARD_PRIORITY = 2

#: A project's ``origin`` remote, as github.com/<owner>/<repo> (https or ssh).
_REMOTE_SLUG_RE = re.compile(
    r"github\.com[/:](?P<owner>[^/\s]+)/(?P<repo>[^/\s]+?)(?:\.git)?/?$")

#: A github.com remote URL: https(s), ssh, git, or scp-like (``git@github.com:``).
_GITHUB_REMOTE_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/\s]+@)?github\.com[/:]",
    re.IGNORECASE)

#: The gate name in :data:`DEFAULT_HSCC_GATES` that leg selection rewrites.
RUN_TESTS_GATE = "bash scripts/run_tests.sh"

#: hscc's own default gates. The app build legs are appended only when the PR
#: actually touched that tree (see :func:`_resolve_gates`).
DEFAULT_HSCC_GATES = (
    "python3 scripts/address_guard.py --tracked",
    RUN_TESTS_GATE,
)
APP_BUILD_GATES = {
    "ios-app/": "bash ios-app/scripts/build_check.sh",
    "macos-app/": "bash macos-app/scripts/build_check.sh",
}

#: Changed paths that can alter how EVERY leg runs, so a local gate may not
#: narrow to the leg that owns the directory. A prefix without a trailing slash
#: is also a prefix match (``requirements`` covers ``requirements-ci.txt``).
SHARED_GATE_PATHS = (
    "scripts/run_tests.sh",
    "scripts/leg_heartbeat.sh",
    "conftest.py",
    "pytest.ini",
    "requirements",
    "install/",
    ".github/",
    ".githooks/",
    "scripts/changelog_fragments.py",
    "scripts/migrate_changelog_fragments.py",
)

#: Above this many legs a narrowed local gate stops being a saving, so the
#: queue runs the whole roster instead.
MAX_LOCAL_TEST_LEGS = 3

#: Changed paths whose only Python reader is scripts/tests. Mirrors the prose and
#: Apple-client arms of .github/scripts/leg_select.py::_RULES — the two tables
#: must stay in step, pinned by test_local_selection_agrees_with_leg_select.
NARROW_TO_SCRIPTS_LEG = ("changelog.d/", "docs/", "site/", "README",
                         "AGENTS.md", "macos-app/", "ios-app/")

#: The leg that parses and lints them (scripts/tests), per that same map.
SCRIPTS_LEG = "scripts"

#: A leg name that is safe to put in the gate's shell string verbatim
#: (``.github/scripts`` is a real roster entry, hence the leading-dot arm).
_LEG_NAME_RE = re.compile(r"^[A-Za-z0-9.][A-Za-z0-9._/-]*$")

_PR_JSON_FIELDS = (
    "number,state,isDraft,mergeable,headRefName,headRefOid,baseRefName,"
    "isCrossRepository,url,statusCheckRollup,mergeCommit,reviewDecision"
)

_lock = threading.RLock()


# ── paths ───────────────────────────────────────────────────────────────────

def _hscc_root():
    """The hscc state root: ``$HSCC_HOME``, then ``$HSCC_DIR``, then ~/.hscc.

    Resolved at CALL time (like :func:`hscc_daemon.alerts.hscc_root`), so a
    temp/sandboxed instance never reads or writes the live ledger or worktrees.
    """
    env = (os.environ.get("HSCC_HOME")
           or os.environ.get("HSCC_DIR") or "").strip()
    return os.path.expanduser(env or "~/.hscc")


def state_file():
    """Queue ledger path (atomic writer; survives daemon restarts)."""
    return os.path.join(_hscc_root(), "merge-queue-state.json")


def queue_root():
    """Root of the per-project queue worktrees."""
    return os.path.join(_hscc_root(), "merge-queue")


def gate_lifecycle_file(project, root=None):
    """Where ``project``'s gate runner publishes its lifecycle (t_2ae3ae18).

    ``<queue root>/.gate-lifecycle/<project>.json`` — a DOTTED SIBLING of
    the per-project worktrees, never inside one (a file in a worktree is a
    dirty tree to the queue's own ``git status``). Written by the gate's
    ``scripts/run_tests.sh`` (``scripts/gate_lifecycle.sh``), at runner
    start/finish and at every leg start/finish; this module only decides
    the path and hands it down via ``GATE_LIFECYCLE_FILE``, so computing
    it is inert in a sealed test — no directory is ever created here.

    The reader this exists for is a WORKER about to kill a pid it did not
    record: a pid listed here (or a child of one) is not its own. A
    queue gate had to die rc=143 under a worker's wildcard-shaped kill
    sweep before the fleet gave it a file to say who it was.
    """
    return os.path.join(root or queue_root(), ".gate-lifecycle",
                        f"{str(project).replace('/', '-')}.json")


def worktree_path(project):
    """The queue worktree for ``project`` (never the operator's checkout)."""
    safe = str(project).strip()
    if not safe or safe in (".", "..") or os.sep in safe:
        raise ValueError(f"invalid project name for a worktree: {project!r}")
    return os.path.join(queue_root(), safe)


def repo_identity(repo):
    """Canonical identity of a repo path (symlinks and ``..`` resolved)."""
    return os.path.realpath(os.path.expanduser(str(repo or "")))


def repo_lock_path(repo, root=None):
    """Lock file shared by every project whose ``repo`` is the same path."""
    canonical = repo_identity(repo)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return os.path.join(root or _hscc_root(), "merge-queue-locks",
                        f"{digest}.lock")


@contextlib.contextmanager
def _repo_lock(repo, root=None):
    """Serialize processing for one repo across projects and processes."""
    path = repo_lock_path(repo, root=root)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    f = open(path, "a+")
    try:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        f.close()


# ── state ───────────────────────────────────────────────────────────────────

def _empty_state():
    return {"version": STATE_VERSION, "projects": {}}


def _atomic_write_json(path, doc):
    """Write ``doc`` as JSON with fsync + atomic replace (mode 0600)."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".merge-queue-", suffix=".tmp",
                               dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load_state(path=None):
    """Load the persisted queue, returning a well-formed (possibly empty) doc."""
    path = path or state_file()
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        return _empty_state()
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(doc, dict):
        return _empty_state()
    doc.setdefault("version", STATE_VERSION)
    projects = doc.get("projects")
    if not isinstance(projects, dict):
        doc["projects"] = {}
    return doc


def save_state(doc, path=None):
    """Persist the ledger, stamping the write time the surfaces read as freshness."""
    doc["generated_at"] = _now_iso()
    _atomic_write_json(path or state_file(), doc)


def drop_project_state(project, path=None):
    """Remove the WHOLE per-project entry from the ledger (the W2-5 purge step).

    `project remove --purge` calls this so a retired project cannot leave a
    queue entry (queue/waiting/held/in_flight) behind for the daemon tick to
    keep acting on. Takes the same cross-process `_file_lock` every other
    writer takes, so a purge cannot race a queue mutation. Absent file or
    absent project is ``False`` and writes NOTHING — dropping nothing must
    not stamp a fresh ``generated_at`` or create a file the daemon never had.
    Returns True when an entry was actually removed.
    """
    target = path or state_file()
    with _file_lock():
        doc = load_state(target)
        projects = doc.get("projects")
        if str(project) not in projects:
            return False
        del projects[str(project)]
        save_state(doc, target)
        return True


@contextlib.contextmanager
def _file_lock(path=None):
    """Cross-process lock so CLI writes cannot race the daemon tick."""
    path = path or os.path.join(_hscc_root(), "merge-queue.lock")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    f = open(path, "a+")
    try:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        f.close()


def _project_state(doc, project):
    ps = doc.setdefault("projects", {}).setdefault(str(project), {})
    if not isinstance(ps, dict):
        # A hand-edited or half-written ledger can hold anything under a project
        # name, and every reader below calls `.get` on this value. Garbage is an
        # empty state, not a crash: one bad value must not wedge
        # `hscc merge-queue list`, `GET /v1/merge-queue` or a monitor.
        ps = doc["projects"][str(project)] = {}
    ps.setdefault("enabled", None)       # None = registry/default-on decides
    ps.setdefault("paused", False)
    ps.setdefault("queue", [])
    # A non-green head moves here so it cannot block the FIFO behind it. It is
    # retried only when the active queue is empty (or when auto-enqueue sees
    # the PR become green), never in the head slot.
    ps.setdefault("waiting", [])
    # A per-PR HOLD lives here, in the SAME document as `enabled`/`paused`:
    # `[{pr, reason, held_at}]`. Project-wide `pause` stops a whole board to park
    # one PR; a hold is the per-PR lever (t_662753d6). Unlike the red-gate
    # suppression it is NOT lifted by a head change — only by `unhold`.
    ps.setdefault("held", [])
    # The fix card the queue cut for a PR whose own card was already done:
    # `{ "<pr>": {card, assignee, at} }`. It outlives the queue entry (a red
    # gate drops the PR), so a later failure of the same PR reuses the card
    # instead of cutting a duplicate one.
    ps.setdefault("fix_cards", {})
    # PRs the queue dropped on a terminal `red-ci` verdict, WATCHED for a
    # self-heal: `[{pr, card, assignee, branch, head_sha, dropped_at}]`.
    # The 1076 incident: a 0-step kill graded the pushed head red, the
    # verdict released the claim, and a green re-run later NOTHING brought
    # the PR back — every existing self-heal path re-drives only an
    # IN-FLIGHT claim. The watch re-admits on an UNCHANGED green head only;
    # a moved head was never gated and stays out (see
    # :func:`_watch_red_dropped`).
    ps.setdefault("red_dropped", [])
    ps.setdefault("in_flight", None)
    ps.setdefault("last", None)
    return ps


def _queue(doc, project):
    return _project_state(doc, project)["queue"]


def _find_entry(queue, pr):
    for entry in queue:
        if int(entry.get("pr", 0)) == int(pr):
            return entry
    return None


def _entry_pr(entry):
    """The PR number of a queue/wait-list entry as an int, or None.

    Entries come back out of JSON, so a ``pr`` can be a string, a float or junk
    from an older ledger. Anything that compares against it goes through here
    instead of assuming ``int``.
    """
    if not isinstance(entry, dict):
        return None
    value = entry.get("pr")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def add_to_queue(project, pr, card=None, assignee=None, branch=None,
                 state=None, path=None):
    """Append a PR to ``project``'s FIFO (idempotent by PR number)."""
    with _lock, _file_lock():
        doc = state if state is not None else load_state(path)
        ps = _project_state(doc, project)
        q = ps["queue"]
        existing = _find_entry(q, pr)
        if existing is None:
            # A manual re-add of a waiting PR is an explicit retry: move the
            # entry back into the active FIFO instead of duplicating it.
            waiting = _find_entry(ps["waiting"], pr)
            if waiting is not None:
                ps["waiting"].remove(waiting)
                if branch and not waiting.get("branch"):
                    waiting["branch"] = branch
                q.append(waiting)
            else:
                q.append({
                    "pr": int(pr),
                    "card": card,
                    "assignee": assignee,
                    "branch": branch,
                    "enqueued_at": _now_iso(),
                    "attempts": 0,
                })
        elif branch and not existing.get("branch"):
            existing["branch"] = branch
        save_state(doc, path)
        return doc


def remove_from_queue(project, pr, state=None, path=None):
    """Remove a PR from ``project``'s queue, deferring an in-flight removal.

    The FIFO and the wait list lose the entry immediately. A claim this PR
    still holds is NOT nulled: its gate is live, and nulling the claim (as
    this function used to) makes the repo look idle while a gate still holds
    the worktree and the per-repo lock, leaves the post-gate path writing a
    ``last`` row for a PR that no longer exists anywhere in the ledger, and
    lets the next tick claim a second PR against the same checkout.

    Instead the claim is marked (:data:`CANCEL_KEY`,
    :data:`CANCELLING_STAGE`) and kept — a *deferred* removal, the same shape
    ``pause``/``disable`` already leave behind. The running processing sees
    the mark at its next :func:`_cancel_reason` checkpoint and settles it
    through :func:`_stop_cancelled`, which drops the entry; a daemon that
    dies first has the mark dropped, not requeued, by the tick's dead-run
    recovery. Either way the operator's removal is final; only its bookkeeping
    waits for the gate.
    """
    with _lock, _file_lock():
        doc = state if state is not None else load_state(path)
        ps = _project_state(doc, project)
        ps["queue"] = [e for e in ps["queue"]
                       if int(e.get("pr", 0)) != int(pr)]
        ps["waiting"] = [e for e in ps["waiting"]
                         if int(e.get("pr", 0)) != int(pr)]
        flight = ps.get("in_flight")
        if isinstance(flight, dict) and int(flight.get("pr", 0)) == int(pr):
            if not flight.get(CANCEL_KEY):
                flight[CANCEL_KEY] = _now_iso()
                flight["stage"] = CANCELLING_STAGE
        save_state(doc, path)
        return doc


def set_paused(project, paused, state=None, path=None):
    with _lock, _file_lock():
        doc = state if state is not None else load_state(path)
        _project_state(doc, project)["paused"] = bool(paused)
        save_state(doc, path)
        return doc


def set_enabled(project, enabled, state=None, path=None):
    with _lock, _file_lock():
        doc = state if state is not None else load_state(path)
        _project_state(doc, project)["enabled"] = bool(enabled)
        save_state(doc, path)
        return doc


def _hold_of(ps, pr):
    """The hold record covering ``pr`` in a project state, or ``None``."""
    try:
        want = int(pr)
    except (TypeError, ValueError):
        return None
    for hold in (ps or {}).get("held") or []:
        if isinstance(hold, dict) and int(hold.get("pr") or 0) == want:
            return hold
    return None


def is_held(project, pr, state=None, path=None):
    """True when ``pr`` sits on ``project``'s hold list (a read)."""
    doc = state if state is not None else load_state(path)
    return _hold_of(_project_state(doc, project), pr) is not None


def hold_pr(project, pr, reason=None, state=None, path=None):
    """Park ``pr`` on ``project`` until an operator ``unhold``s it.

    A hold is a pull that STICKS. :func:`remove_from_queue` takes a PR out of
    the FIFO and the next empty tick's auto-enqueue puts it straight back: the
    only existing suppression covers a PR that just failed a RED GATE on the
    same head SHA, so the push a review request causes is exactly the event that
    lifts it. Auto-enqueue, the every-tick wait-list drain and the claim all
    honour a hold REGARDLESS of the head SHA, and skip it before the PR's
    readiness is probed, so a held PR costs the queue nothing.

    Like ``remove``, it also pulls the PR out of the queue, the wait list and a
    live claim — which is what stops a gate that is running right now. Nothing
    here releases a hold: not a push, not green checks, not elapsed time. That
    is the point; the release is the operator's :func:`unhold_pr`.
    """
    pr = int(pr)
    with _lock, _file_lock():
        doc = state if state is not None else load_state(path)
        ps = _project_state(doc, project)
        ps["queue"] = [e for e in ps["queue"] if int(e.get("pr", 0)) != pr]
        ps["waiting"] = [e for e in ps["waiting"] if int(e.get("pr", 0)) != pr]
        if ps.get("in_flight") and int(ps["in_flight"].get("pr", 0)) == pr:
            ps["in_flight"] = None
        held = [h for h in ps.get("held") or []
                if isinstance(h, dict) and int(h.get("pr") or 0) != pr]
        held.append({"pr": pr,
                     "reason": " ".join(str(reason or "").split()) or None,
                     "held_at": _now_iso()})
        ps["held"] = held
        save_state(doc, path)
        return doc


def unhold_pr(project, pr, state=None, path=None):
    """Release a hold — the ONLY way one ends.

    The PR is not put back by this call: it re-enters the queue the ordinary
    way, by the next tick's auto-enqueue or an explicit ``merge-queue add``.
    """
    pr = int(pr)
    with _lock, _file_lock():
        doc = state if state is not None else load_state(path)
        ps = _project_state(doc, project)
        ps["held"] = [h for h in ps.get("held") or []
                      if isinstance(h, dict) and int(h.get("pr") or 0) != pr]
        save_state(doc, path)
        return doc


# ── registry config ─────────────────────────────────────────────────────────

def _registry_module():
    from . import autodown
    return autodown._registry_module()


def load_projects(registry_path=None):
    """Registry projects as dicts, or ``[]`` when the registry is unavailable."""
    mod = _registry_module()
    if mod is None:
        return []
    path = registry_path or os.environ.get("FLIGHTDECK_REGISTRY")
    try:
        return [{
            "name": p.name,
            "repo": p.repo,
            "board": getattr(p, "board", None),
            "merge_queue": getattr(p, "merge_queue", None),
        } for p in mod.load_registry(path)]
    except Exception:
        return []


def _config_from_row(row):
    """The effective queue config from one ``load_projects`` row.

    ``enabled_declared`` records whether the registry itself set ``enabled``;
    only then is that an explicit override. Without it the project follows the
    default-on eligibility rule (:func:`default_reason`).
    """
    raw = row.get("merge_queue")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg["name"] = row["name"]
    cfg["repo"] = row["repo"]
    cfg["board"] = row.get("board")
    cfg["enabled_declared"] = "enabled" in cfg
    cfg["enabled"] = bool(cfg.get("enabled", False))
    cfg["default_reason"] = default_reason(cfg)
    cfg["default_enabled"] = cfg["default_reason"] is None
    return cfg


def _overlap_ci_enabled(cfg):
    """True when this entry's local gate should overlap GitHub CI.

    ``merge_queue.overlap_ci`` is the switch; absent, hscc's own queue overlaps
    by default and every other project keeps the sequential order.  Strings are
    accepted so a hand-written registry cannot turn "false" into True.
    """
    raw = cfg.get("overlap_ci")
    if raw is None:
        return str(cfg.get("name") or "") == OVERLAP_CI_DEFAULT_PROJECT
    if isinstance(raw, str):
        return raw.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(raw)


def _gate_comments_enabled(cfg):
    """True when a gate-failure comment may be POSTED to GitHub.

    ``merge_queue.gate_comments`` is the switch; the default is OFF.  Every
    failure comment the queue used to post is a GitHub POST of captured
    command output (HOME-seal lines, tmp paths, host fragments); redaction on
    the way out is best-effort, so the class is stopped at the SOURCE: with no
    key (or any false-ish string) the verdict stays local — the ledger
    (``last``), the health stream, the fix card and the board hand-back all
    still carry it.  Strings are accepted, same lenient shape as
    :func:`_overlap_ci_enabled`, so a hand-written registry cannot turn
    "false" into True.

    The decision is made per hand-back from the tick's ``cfg``, which
    :func:`tick` re-reads from the registry EVERY cycle (:func:`project_config`
    -> :func:`load_projects` -> ``load_registry``, a fresh file read per
    tick — never a startup snapshot). A registry flip therefore takes effect
    from the next processed entry without touching any code.
    """
    raw = (cfg or {}).get("gate_comments")
    if isinstance(raw, str):
        return raw.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(raw)


def _git_checkout(repo):
    """The expanded ``repo`` path when it is a git work-tree root, else None.

    Pure filesystem check (``.git`` is a directory in a clone and a file in a
    linked worktree/submodule), so a non-repo project costs no subprocess.
    """
    path = os.path.expanduser(str(repo or "").strip())
    if not path or not os.path.isdir(path):
        return None
    if not os.path.exists(os.path.join(path, ".git")):
        return None
    return path


def _repo_origin(repo, git_runner=None):
    """``(is_git_root, origin_url)`` for ``repo``; reads local config only.

    ``is_git_root`` is false when the path is missing or is not the root of a
    git work tree (a subdirectory of some other checkout is not this project's
    repo). The origin URL is the raw configured value, so a ``url.*.insteadOf``
    mirror does not hide a GitHub origin.
    """
    path = _git_checkout(repo)
    if path is None:
        return False, None
    runner = git_runner or _default_runner
    try:
        top = _git(["rev-parse", "--show-toplevel"], path, runner)
        if top is None or top.returncode != 0:
            return False, None
        root = (top.stdout or "").strip()
        if not root or os.path.realpath(root) != os.path.realpath(path):
            return False, None
        proc = _git(["config", "--get", "remote.origin.url"], path, runner)
    except Exception:
        return False, None
    if proc is None or proc.returncode != 0:
        return True, None
    return True, ((proc.stdout or "").strip() or None)


def _github_remote(url):
    """True when ``url`` is a github.com remote (https, ssh, git, git@)."""
    return bool(_GITHUB_REMOTE_RE.match(str(url or "").strip()))


def _project_has_gates(cfg):
    """Declared gates, or hscc's built-in gates, make a project runnable.

    An explicit ``gates: []`` means no gates for every project (including
    hscc): the built-in list applies only when the key is absent, matching
    :func:`_resolve_gates`.
    """
    if not isinstance(cfg, dict):
        return False
    gates = cfg.get("gates")
    if gates is not None:
        return isinstance(gates, (list, tuple)) and any(
            str(g).strip() for g in gates)
    return str(cfg.get("name") or "") == "hscc"


def default_reason(cfg, *, git_runner=None):
    """Why default-on does not apply, or None when the project is eligible.

    Default-on requires a git checkout at the registry ``repo``, a
    ``github.com`` ``origin`` remote, and gates (``merge_queue.gates`` or
    hscc's built-in gates). The three reason strings are printed by
    ``hscc merge-queue status``.
    """
    if not isinstance(cfg, dict):
        return "no repo"
    repo = str(cfg.get("repo") or "").strip()
    if _git_checkout(repo) is None:
        return "no repo"
    if not _project_has_gates(cfg):
        return "no gates"
    is_repo, origin = _repo_origin(repo, git_runner)
    if not is_repo:
        return "no repo"
    if not _github_remote(origin):
        return "no GitHub remote"
    return None


def default_enabled(cfg, *, git_runner=None):
    """True when the project meets the default-on conditions."""
    return default_reason(cfg, git_runner=git_runner) is None


def enabled_source(cfg, ps):
    """Where the on/off decision came from: ``cli``, ``registry`` or ``default``."""
    if (ps or {}).get("enabled") is not None:
        return "cli"
    if (cfg or {}).get("enabled_declared"):
        return "registry"
    return "default"


def effective_enabled(cfg, ps):
    """The project's on/off state.

    An explicit CLI override in the ledger wins over everything (including a
    ``disable`` that must survive restarts); a registry ``enabled`` is the next
    explicit answer; otherwise the default-on eligibility rule decides.
    """
    if not cfg:
        return False
    override = (ps or {}).get("enabled")
    if override is not None:
        return bool(override)
    if cfg.get("enabled_declared"):
        return bool(cfg.get("enabled"))
    if "default_enabled" in cfg:
        return bool(cfg["default_enabled"])
    return default_enabled(cfg)


def project_config(project, registry_path=None):
    """The effective queue config for ``project`` (registry + defaults)."""
    for row in load_projects(registry_path):
        if row["name"] == project:
            return _config_from_row(row)
    return None


# ── read-only rows (CLI monitor + GET /v1/merge-queue) ─────────────────────

#: States a row can carry. ``queued``/``merged``/``resolve``/``failed`` are
#: ledger outcomes; ``rebasing``/``gating``/``merging``/``ci-pending``/
#: ``timeout`` are the live stages the daemon stamps on its in-flight claim as
#: it moves through the queue. ``timeout`` is a stage, never an outcome state: a
#: gate that ran out of budget re-enters the wait list, so its row renders
#: ``waiting`` (see ``_OUTCOME_STATES``), and nothing that timed out may render
#: ``resolve``.
MERGE_QUEUE_STATES = (
    "queued", "waiting", "rebasing", "gating", "merging", "ci-pending",
    "resolve", "merged", "failed", "timeout",
)

_OUTCOME_STATES = {
    "merged": "merged",
    "already-merged": "merged",
    "conflict": "resolve",
    "red-gate": "resolve",
    # CI failed on the head the queue itself pushed: the local gates passed,
    # so this is a real verdict about the code and needs the worker.
    "red-ci": "resolve",
    "refused": "failed",
    "error": "failed",
    # Budget exhaustion is not a verdict about the code, so it must not render
    # as a failure the author is sent to fix: the entry is back in the wait
    # list, and the read model says so.
    "gate-timeout": "waiting",
    # Same for a pushed head whose CI never answered: release to waiting (the
    # wait list is rechecked every tick), not a resolve the worker must chase.
    "ci-timeout": "waiting",
    # ── the wait-list sweep (card 3) ──
    # It landed, just not through us: the same row an in-flight PR reports when
    # it is found already merged.
    "merged-elsewhere": "merged",
    # The queue gave up on it. A budget, not a verdict on the code, so it must
    # not render `resolve` (nothing is being asked of the author but a re-add) —
    # and not `timeout` either, which this module reserves for the live stage
    # stamped on an in-flight claim (see MERGE_QUEUE_STATES).
    "expired": "failed",
    # The author closed it: nothing landed and nothing is left to resolve.
    "closed": "failed",
}


def outcome_state(result):
    """Map a recorded ledger result to a row state in ``MERGE_QUEUE_STATES``."""
    return _OUTCOME_STATES.get(str(result or ""), "failed")


def _epoch(iso_value):
    if not iso_value:
        return None
    try:
        stamp = datetime.datetime.fromisoformat(str(iso_value))
    except (TypeError, ValueError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return stamp.timestamp()


def _age_seconds(iso_value, now_s):
    stamp = _epoch(iso_value)
    if stamp is None:
        return None
    return max(0, int(now_s - stamp))


def _row(project, state, *, entry=None, last=None, position=None, now_s):
    """One merge-queue row: the table's columns, plus the fields JSON needs."""
    entry = entry if isinstance(entry, dict) else {}
    last = last if isinstance(last, dict) else None
    if last is not None:
        stamp = last.get("at")
        last_result = last.get("result")
        detail = last.get("error") or last.get("gate")
        conflicted = last.get("conflicted")
        if conflicted:
            detail = ", ".join(str(c) for c in conflicted)
    else:
        stamp = entry.get("enqueued_at")
        last_result = "retry" if entry.get("last_error") else None
        detail = entry.get("last_error")
    return {
        "project": project,
        "position": position,
        "pr": entry.get("pr") if entry.get("pr") is not None
              else (last or {}).get("pr"),
        "card": entry.get("card") or (last or {}).get("card"),
        "branch": entry.get("branch") or (last or {}).get("branch"),
        "state": state,
        "age_s": _age_seconds(stamp, now_s),
        "enqueued_at": stamp,
        "last_result": last_result,
        "detail": detail,
        "assignee": entry.get("assignee"),
        "attempts": int(entry.get("attempts") or 0),
        "is_last": last is not None,
        # A waiting row says WHY it waits (t_cab1f418). Absent on every
        # other state: the engine only stamps entries it probed and left.
        "waiting_reason": entry.get("waiting_reason"),
        "waiting_detail": entry.get("waiting_detail"),
    }


def view(*, registry_path=None, state_path=None, board=None, now=None):
    """The merge queue's rows — ONE read for the CLI monitor and the API route.

    Returns every known project in registry order (then state-only projects)
    with the queue entries at their FIFO positions, the in-flight claim in its
    recorded stage, and the last terminal outcome when it is not already one of
    those rows. ``board`` narrows to the project whose registry ``board``
    matches, mirroring ``hscc kanban monitor --board``.
    """
    doc = load_state(state_path)
    project_rows = load_projects(registry_path)
    configs = {row["name"]: _config_from_row(row) for row in project_rows}
    names = [row["name"] for row in project_rows]
    names.extend(name for name in doc.get("projects", {})
                 if name not in names)
    names = list(dict.fromkeys(names))
    now_s = float(time.time() if now is None else now)

    out = {}
    all_rows = []
    for name in names:
        ps = _project_state(doc, name)
        cfg = configs.get(name)
        if board is not None and (cfg or {}).get("board") != board:
            continue
        enabled = effective_enabled(cfg, ps)
        last = ps.get("last") if isinstance(ps.get("last"), dict) else None
        rows = []
        shown = set()
        queue = list(ps.get("queue") or [])
        for position, entry in enumerate(queue, 1):
            rows.append(_row(name, "queued", entry=entry, position=position,
                             now_s=now_s))
            if entry.get("pr") is not None:
                shown.add(int(entry["pr"]))
        waiting = list(ps.get("waiting") or [])
        for entry in waiting:
            rows.append(_row(name, "waiting", entry=entry, now_s=now_s))
            if entry.get("pr") is not None:
                shown.add(int(entry["pr"]))
        flight = ps.get("in_flight")
        if isinstance(flight, dict) and flight:
            rows.append(_row(name, flight.get("stage") or "rebasing",
                             entry=flight, now_s=now_s))
            if flight.get("pr") is not None:
                shown.add(int(flight["pr"]))
        if last and last.get("pr") is not None:
            pr = int(last["pr"])
            if pr in shown:
                for row in rows:
                    if row.get("pr") is not None and int(row["pr"]) == pr:
                        row["last_result"] = last.get("result")
                        row["detail"] = (last.get("error") or last.get("gate")
                                         or row.get("detail"))
            else:
                rows.append(_row(
                    name, outcome_state(last.get("result")),
                    entry={"pr": pr, "card": last.get("card"),
                           "branch": last.get("branch")},
                    last=last, now_s=now_s))
        held = [dict(h) for h in (ps.get("held") or [])
                if isinstance(h, dict)]
        out[name] = {
            "enabled": enabled,
            "enabled_source": enabled_source(cfg, ps),
            "default_enabled": bool((cfg or {}).get("default_enabled")),
            "default_reason": (cfg or {}).get("default_reason"),
            "paused": bool(ps.get("paused")),
            "repo": (cfg or {}).get("repo"),
            "queue_len": len(queue),
            "waiting_len": len(waiting),
            # A hold is not a queue row: it is a parked PR with a reason, shown
            # beside the queue rather than inside it (t_662753d6).
            "held_len": len(held),
            "held": held,
            "rows": rows,
            "last": last,
        }
        all_rows.extend(rows)
    return {
        "ok": True,
        # The ledger's write time, NOT this read: two view() calls with no tick
        # or state write between them must report the same timestamp, so a
        # widget cannot present stale rows as freshly generated.
        "generated_at": doc.get("generated_at"),
        # "How long since the last engine tick" belongs ON the surface
        # (t_cab1f418): an operator must not have to stat the state files by
        # hand to tell a healthy idle from a stalled engine.
        "engine": engine_liveness(doc, health=read_health_stamp(),
                                  now=now_s),
        "projects": out,
        "rows": all_rows,
        "count": len(all_rows),
        "queued": sum(1 for row in all_rows if row["state"] == "queued"),
        "waiting": sum(1 for row in all_rows if row["state"] == "waiting"),
    }


def card_states(*, registry_path=None, state_path=None, now=None):
    """``{card_id: row}`` for the cards currently visible in the queue view."""
    states = {}
    for row in view(registry_path=registry_path, state_path=state_path,
                    now=now)["rows"]:
        card = row.get("card")
        if card:
            states[str(card)] = row
    return states


def default_branch(repo, git_runner=None, *, probe_remote=True):
    """The repo's default branch, or None when it cannot be determined.

    ``origin/HEAD`` is authoritative and free; when the clone does not have it,
    an existing ``origin/main``/``origin/master`` is accepted. Only then (and
    only when ``probe_remote`` is true) does this ask the remote, so a sandboxed
    test repo with no refs never touches the network.
    """
    runner = git_runner or _default_runner
    try:
        proc = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                    repo, runner)
    except Exception:
        proc = None
    if proc is not None and proc.returncode == 0:
        ref = (proc.stdout or "").strip()
        if ref.startswith("origin/") and len(ref) > len("origin/"):
            return ref.split("/", 1)[1]
    for name in ("main", "master"):
        try:
            proc = _git(["rev-parse", "--verify", "--quiet",
                         f"refs/remotes/origin/{name}"], repo, runner)
        except Exception:
            proc = None
        if proc is not None and proc.returncode == 0:
            return name
    if not probe_remote:
        return None
    try:
        proc = _git(["ls-remote", "--symref", "origin", "HEAD"], repo, runner)
    except Exception:
        return None
    if proc is None or proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("ref:"):
            ref = line.split()[1] if len(line.split()) > 1 else ""
            if ref.startswith("refs/heads/"):
                return ref[len("refs/heads/"):]
    return None


def expected_base(cfg, git_runner=None, *, probe_remote=True):
    """The branch this queue rebases onto: configured, else repo default."""
    declared = str((cfg or {}).get("base_branch") or "").strip()
    if declared:
        return declared
    return default_branch((cfg or {}).get("repo"), git_runner,
                          probe_remote=probe_remote)


def refusal_reason(info, base):
    """Why this PR must not be processed here, or None when it may be.

    Base is checked against the queue's branch (repo default unless
    ``merge_queue.base_branch``). A cross-repository PR is unsupported: its
    head branch does not exist in the project's own ``origin``.
    """
    if not isinstance(info, dict):
        return None
    if info.get("isCrossRepository"):
        return ("cross-repository (fork) PR: the merge queue only pushes "
                "branches in the project's own repo; open the PR from a "
                "branch pushed to this repo instead")
    pr_base = str(info.get("baseRefName") or "").strip()
    if base and pr_base and pr_base != base:
        return (f"PR targets {pr_base!r}, not this queue's base {base!r}; "
                "retarget it (or declare merge_queue.base_branch)")
    return None


def _test_leg_roster(worktree):
    """The runner's ``DIRS`` roster from the queue worktree, or None.

    Read from the worktree, not this module's install tree: the roster that
    matters is the one the PR's head would land. An unreadable or malformed
    roster means the caller must fall back to the full suite.
    """
    path = os.path.join(worktree, "scripts", "run_tests.sh")
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None
    match = re.search(r"^DIRS=\((?P<body>[^)]*)\)", text, re.MULTILINE)
    if match is None:
        return None
    legs = match.group("body").split()
    return legs or None


#: A top-level changelog fragment (``changelog.d/*.md``). The one non-test
#: file a test-only diff may carry; the archived tree is not a fragment.
_CHANGELOG_FRAGMENT_RE = re.compile(r"^changelog\.d/[^/]+\.md$")


def _is_test_file(path, leg):
    """Whether ``path`` is a test file owned by ``leg``.

    ``<leg>/tests/**`` is the suite layout this repo uses (a conftest under
    that tree included), and ``<leg>/**/test_*.py`` covers a test that sits
    beside the module it pins. Anything else — a source file, a leg-root
    conftest, a fixture with another name — is not a test-only path.
    """
    root = leg.rstrip("/") + "/"
    if not path.startswith(root):
        return False
    rel = path[len(root):]
    if rel.startswith("tests/"):
        return True
    parts = rel.split("/")
    if parts[-1] == "conftest.py" and "tests" in parts[:-1]:
        return True
    return parts[-1].startswith("test_") and parts[-1].endswith(".py")


def _test_only_legs(paths, roster):
    """Legs that own a wholly test-only diff, or ``None`` for today's rule.

    Test-only means every path is a test file owned by a roster leg or a
    top-level changelog fragment. A fragment selects no leg: it is data the
    ``scripts`` leg parses, not a test this PR can break, so a test-only diff
    skips that leg and any cross-leg expansion entirely. A diff with no owned
    test file, a path no leg owns, or more than :data:`MAX_LOCAL_TEST_LEGS`
    owning legs returns ``None`` so the caller keeps the ordinary rule: under-
    selection is the failure mode this gate must not have.
    """
    chosen = set()
    for path in paths:
        if _CHANGELOG_FRAGMENT_RE.match(path):
            continue
        owners = [leg for leg in roster if _is_test_file(path, leg)]
        if not owners:
            return None
        chosen.update(owners)
    if not chosen or len(chosen) > MAX_LOCAL_TEST_LEGS:
        return None
    return [leg for leg in roster if leg in chosen]


def _local_test_legs(changed, roster, log=None):
    """Legs a narrowed local gate may run, or ``None`` for the full suite.

    A wholly test-only diff selects exactly the legs that own those test files
    (plus the changelog fragments it carries, which select nothing); GitHub CI
    still runs the full roster on every push to main, so the backstop is
    unchanged. Any other diff keeps the ordinary rule: a path under a leg's
    own directory selects that leg. Repo prose and the Apple client trees
    select :data:`SCRIPTS_LEG`, mirroring ``.github/scripts/leg_select.py`` —
    ``scripts/tests`` is their only Python reader (it parses ``changelog.d/``
    and ``CHANGELOG.md``, lints the README and docs index, and reads/executes
    the app publishers). A shared harness path, an unreadable/odd roster, a
    roster without :data:`SCRIPTS_LEG` for such a path, an empty diff, a path
    no rule claims, or more than :data:`MAX_LOCAL_TEST_LEGS` distinct legs
    widen to ``None`` (full suite): under-selection is the failure mode this
    gate must not have.
    """
    if not roster or any(not _LEG_NAME_RE.match(leg) for leg in roster):
        return None
    paths = [p.strip().replace("\\", "/") for p in changed if p.strip()]
    if not paths:
        return None
    for path in paths:
        if any(path == shared or path.startswith(shared)
               for shared in SHARED_GATE_PATHS):
            return None
    test_only = _test_only_legs(paths, roster)
    if test_only is not None:
        if log is not None:
            log("legs: test-only diff -> %s" % " ".join(test_only), "INFO")
        return test_only
    chosen = set()
    for path in paths:
        claimed = {leg for leg in roster
                   if path.startswith(leg.rstrip("/") + "/")}
        # Root-anchored like leg_select: hscc-api/docs/x.md is hscc-api's.
        if any(path.startswith(prefix) for prefix in NARROW_TO_SCRIPTS_LEG):
            if SCRIPTS_LEG not in roster:
                return None
            claimed.add(SCRIPTS_LEG)
        if not claimed:
            return None
        chosen |= claimed
    if not chosen or len(chosen) > MAX_LOCAL_TEST_LEGS:
        return None
    return [leg for leg in roster if leg in chosen]


def _selected_leg_gate(legs):
    """The runner command with ``HSCC_TEST_LEGS`` narrowed to ``legs``."""
    return 'HSCC_TEST_LEGS="%s" %s' % (" ".join(legs), RUN_TESTS_GATE)


def _resolve_gates(cfg, worktree, git_runner, base="main", log=None):
    """Gate command list for this PR, including hscc's conditional app builds.

    Declared gates are used verbatim. For hscc's built-in defaults the pytest
    gate is narrowed to the legs the rebased diff touches (a wholly test-only
    diff to exactly the legs that own its tests; see
    :func:`_local_test_legs`); app build gates still come from that same diff.
    The full suite is not lost with the narrowed local gate: GitHub CI runs it
    on the pushed head and :func:`_post_push_ready` refuses to merge until that
    exact SHA is green.
    """
    declared = cfg.get("gates")
    if declared is not None:
        return [str(g) for g in declared]
    if cfg.get("name") != "hscc":
        return []
    gates = list(DEFAULT_HSCC_GATES)
    changed = _changed_files(worktree, git_runner, base=base)
    legs = _local_test_legs(changed, _test_leg_roster(worktree), log=log)
    if legs:
        gates[gates.index(RUN_TESTS_GATE)] = _selected_leg_gate(legs)
    for prefix, cmd in APP_BUILD_GATES.items():
        if any(f.startswith(prefix) for f in changed):
            gates.append(cmd)
    return gates


def _changed_files(worktree, git_runner, base="main"):
    proc = _git(["diff", "--name-only", f"origin/{base}...HEAD"], worktree,
                git_runner, timeout=DEFAULT_PROCESS_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return []
    return [line.strip() for line in (proc.stdout or "").splitlines()
            if line.strip()]


# ── process helpers ─────────────────────────────────────────────────────────

def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _default_runner(argv, **kwargs):
    # _git/_gh already pass capture_output/text/timeout; passing them again
    # here duplicated the keywords and raised TypeError on every production
    # call (the tests all injected a runner, which hid it).
    return subprocess.run(argv, **kwargs)


def _git(args, cwd, runner, timeout=DEFAULT_PROCESS_TIMEOUT_S):
    return runner(["git", *args], cwd=cwd, capture_output=True, text=True,
                  timeout=timeout)


#: Markers for the two identity values that have no natural short form
#: ($HOME becomes the familiar ``~``).  Pinned verbatim by
#: tests/test_merge_queue_redaction.py.
_USER_MARKER = "[user]"
_HOST_MARKER = "[host]"
_NAME_MARKER = "[name]"

#: The mDNS suffix macOS `gethostname()` appends; gate text historically
#: also carried the BARE name, so both spellings are redaction values.
_LOCAL_SUFFIX = ".local"

#: `scutil --get LocalHostName` is a local read; a hang must never hold a
#: comment open (a timeout, like every other failure, means '' = skip).
_SCUTIL_TIMEOUT_S = 5


def _privacy_values():
    """``(home, account, host)`` for this machine, computed at CALL time.

    Never hardcoded: the queue runs under whatever account and host build
    the gate, and a test seam must be able to swap the values without
    reimporting the module. These are the values redaction EXISTS to hide
    — callers must never log or embed them (t_6554fc49).
    """
    try:
        home = os.path.expanduser("~")
    except Exception:
        home = ""
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    try:
        host = socket.gethostname()
    except Exception:
        host = ""
    return home, user, host


def _local_host_name():
    """``scutil --get LocalHostName`` on darwin; ``''`` whenever the answer
    is not readable: other platforms, absent binary, non-zero exit, timeout.

    Tolerant by design: this feeds redaction, and a redactor that raises
    would BLOCK the very comment it exists to sanitize.
    """
    if sys.platform != "darwin":
        return ""
    try:
        proc = subprocess.run(["scutil", "--get", "LocalHostName"],
                              capture_output=True, text=True,
                              timeout=_SCUTIL_TIMEOUT_S)
    except Exception:
        return ""
    if getattr(proc, "returncode", 1) != 0:
        return ""
    return (getattr(proc, "stdout", "") or "").strip()


def _host_forms(host):
    """Every spelling of the build host that gate text has been seen to
    carry, deduped, order-preserving: the value as returned by
    ``gethostname`` (which on macOS ends in ``.local``), its short form
    with that suffix stripped, and the darwin ``LocalHostName``.
    """
    forms = []
    short = ""
    if host.endswith(_LOCAL_SUFFIX) and len(host) > len(_LOCAL_SUFFIX):
        short = host[: -len(_LOCAL_SUFFIX)]
    for value in (host, short, _local_host_name()):
        if value and value not in forms:
            forms.append(value)
    return forms


def _guard_names_path():
    """The runtime private-names file — the SAME file the commit-msg hook
    passes to the address guard (#892's mechanism): ``~/.hscc/
    guard-banned-names.txt``, one name per line, blank lines and ``#``
    comments ignored. The LOCATION is public repo fact; the CONTENTS are
    never read into a constant, logged, or reported anywhere here.
    """
    return os.path.join(os.path.expanduser("~"), ".hscc",
                        "guard-banned-names.txt")


def _private_name_patterns():
    """Word-bounded, case-insensitive patterns for the runtime names file.

    Mirrors the guard's loader (#892 ``load_names_file`` /
    ``private_name_patterns``) with the commit-msg hook's LENIENCY: an
    absent or unreadable file yields NO patterns — redaction degrades to
    its pre-#892 behaviour rather than blocking a comment (the guard
    fails CLOSED on a named-but-missing file because its job is to
    refuse; a redactor's job is to clean, so it skips). Boundaries match
    the guard's: a name mid-word is prose, but a ``-``-joined compound
    still leaks the identity and so still fires.
    """
    try:
        with open(_guard_names_path(), encoding="utf-8",
                  errors="replace") as handle:
            raw = handle.read()
    except OSError:
        return []
    patterns = []
    for line in raw.splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        patterns.append(re.compile(
            r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])",
            re.IGNORECASE))
    return patterns


def redact_github_text(text):
    """Strip this machine's identity from ANY string posted to GitHub.

    Gate text carried into queue comments — HOME-seal lines, pytest tmp
    paths, leg-heartbeat child command lines — leaked the home path, the
    local account name and the build host hostname into public PR
    comments. On the way out, substitute:

    * ``$HOME`` -> ``~``
    * the local account name -> ``[user]``
    * the build host's hostname, in EVERY form ``_host_forms`` knows
      (as-returned, ``.local``-stripped, darwin ``LocalHostName``) ->
      ``[host]``
    * each name in the runtime guard-names file (the #892 list) ->
      ``[name]``

    String substitutions run longest-first, so a home path is replaced
    whole before one of its own components (typically the account name)
    can claim it, and a ``.local``-suffixed host is replaced whole before
    its bare short form can half-claim it. Name patterns run after the
    strings, word-bounded and case-insensitive. All values come from
    their sources at call time and are never logged. Non-strings pass
    through untouched.
    """
    if not isinstance(text, str) or not text:
        return text
    home, user, host = _privacy_values()
    pairs = [(home, "~"), (user, _USER_MARKER)]
    pairs += [(form, _HOST_MARKER) for form in _host_forms(host)]
    out = text
    for value, marker in sorted(
        pairs,
        key=lambda pair: len(pair[0]),
        reverse=True,
    ):
        if value:
            out = out.replace(value, marker)
    for pattern in _private_name_patterns():
        out = pattern.sub(_NAME_MARKER, out)
    return out


def _redact_gh_bodies(args):
    """Redact every ``--body`` value in a ``gh`` argv.

    All free text this queue posts to GitHub travels in a ``--body``
    argument (today: only ``_comment_pr``), so the redaction lives at the
    gh boundary itself — a future call site cannot forget it.
    """
    argv = list(args)
    for i, arg in enumerate(argv):
        if arg == "--body" and i + 1 < len(argv):
            argv[i + 1] = redact_github_text(argv[i + 1])
    return argv


def _gh(args, cwd, runner, timeout=DEFAULT_PROCESS_TIMEOUT_S):
    return runner(["gh", *_redact_gh_bodies(args)],
                  cwd=cwd, capture_output=True, text=True,
                  timeout=timeout)


def _tail(text, lines=MAX_GATE_TAIL_LINES):
    rows = (text or "").strip().splitlines()
    return "\n".join(rows[-lines:])


def _pr_commit_author_identities(repo, pr, runner):
    """Distinct-author identities a squash of PR ``pr`` would Co-author.

    Reads ``gh api repos/<repo>/pulls/<pr>/commits`` (the same authorship
    GitHub composes the squash trailer from). ``None`` when the answer
    cannot be read — callers STAY LENIENT: a gh hiccup must not park the
    FIFO, only a CONFIRMED outsider identity may withhold a merge.
    """
    proc = _gh(["api", f"repos/{repo}/pulls/{pr}/commits"], None, runner)
    if proc is None or proc.returncode != 0:
        return None
    try:
        commits = json.loads(proc.stdout or "[]")
    except ValueError:
        return None
    if not isinstance(commits, list):
        return None
    identities = []
    for item in commits:
        author = ((item or {}).get("commit") or {}).get("author") or {}
        name = author.get("name")
        if name:
            identities.append((str(name), str(author.get("email") or "")))
    return identities


def _disallowed_pr_author_identities(repo, pr, runner):
    """Commit authors on the PR outside the fleet identity set (may be [])."""
    identities = _pr_commit_author_identities(repo, pr, runner)
    if not identities:
        return []
    from . import commit_identity
    return commit_identity.disallowed_identities(identities)


#: A gate's own words for "this went red", matched at the START of a line so a
#: progress line, a dot line or prose that merely mentions a failure cannot join
#: the digest.  Two buckets, because they answer two different questions:
#:
#: * `_TEST_FAILURE_RE` — `FAILED <path>::<test> - <reason>` / `ERROR ...`:
#:   pytest's short test summary, printed by `-q` (`run_tests.sh` adds `-rs` for
#:   the skips). This is the name of the thing that broke.
#: * `_LEG_FAILURE_RES` — `  ✗ <leg> (pytest exit N)` and `N failed, M passed in
#:   Xs`: `scripts/run_tests.sh`'s own summary row and pytest's per-leg count
#:   line. Together they say WHICH leg went red and HOW MANY it lost.
_TEST_FAILURE_RE = re.compile(r"^(?:FAILED|ERROR)\s")
_LEG_FAILURE_RES = (
    re.compile(r"^✗\s"),
    re.compile(r"^\d+ failed\b"),
)


def _failure_lines(text, *, cap=MAX_FAILURE_LINES):
    """The failure lines of a gate's output, VERBATIM, capped.

    Read from the FULL text, never from the tail.  That is the whole point:
    `_tail` keeps the last 40 lines of one 12-leg run, and a leg failing in the
    middle has the legs after it — plus the stderr the API appends — sitting on
    top of its `FAILED` line.  PR #673's handback measured as a run whose only
    red evidence was `✗ hscc-api (pytest exit 1)`: enough to know the suite was
    red, not enough to say whether the test or the branch broke.

    Verbatim is also the point.  A paraphrase ("hscc-api failed") is what the
    summary row already said and cannot be trusted for a flake call; the exact
    `path::test - reason` line is what a re-queue-vs-fix decision is made from,
    and it is what the author can grep their own tree for.

    Ordering is by kind, not by position, and that is deliberate: the leg rows
    lead, then the failing tests in the order pytest printed them.  A branch
    with 40 failures is capped, and the rows printed last (the summary block)
    would otherwise be the cap's first casualty — losing exactly the line that
    names the leg.  Leading indentation is dropped: this is a list of failure
    lines, not a transcript.

    De-duplicated, capped at ``cap`` distinct lines, each line capped at
    :data:`MAX_FAILURE_LINE_CHARS`; when anything is hidden the last entry says
    how many, so a short digest never looks like a complete one.
    """
    legs, tests, seen = [], [], set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if _TEST_FAILURE_RE.match(line):
            bucket = tests
        elif any(p.match(line) for p in _LEG_FAILURE_RES):
            bucket = legs
        else:
            continue
        if len(line) > MAX_FAILURE_LINE_CHARS:
            line = line[:MAX_FAILURE_LINE_CHARS - 1].rstrip() + "…"
        if line in seen:
            continue
        seen.add(line)
        bucket.append(line)
    legs = legs[:cap]
    room = cap - len(legs)
    kept = legs + tests[:room]
    if len(tests) > room:
        kept.append(f"… {len(tests) - room} more failure line(s) not shown …")
    return kept


def _gate_report(text, *, note=None):
    """What a gate that did not pass hands back: the failure lines, then the tail.

    The digest LEADS because the reader of a card comment reads from the top,
    and in a 12-leg run the tail is the least informative part of the output: it
    is mostly the legs that passed after the failure.  The tail itself is still
    the plain :func:`_tail` of the full text — the digest is added to it, never
    substituted for it — so nothing that used to be visible went away.

    ``note`` is appended after the tail, which is where the timeout path's
    `timeout after {N}s` line has always been read.
    """
    tail = _tail(text)
    if note:
        tail = f"{tail}\n{note}" if tail else note
    lines = _failure_lines(text)
    if not lines:
        return tail
    header = "━━━ Failed lines from the full gate output (verbatim) ━━━"
    return "\n".join([header, *lines, "", tail])


def gate_tail_dir(project, root=None):
    """Where a project's red-gate evidence files live (sibling of its worktree).

    Under the queue's OWN dir, next to the worktrees :func:`ensure_worktree`
    creates — never inside one, where the next `git status` would call the
    evidence a dirty tree. Dotted name, so it cannot collide with a project.
    """
    safe = str(project).strip()
    if not safe or safe in (".", "..") or os.sep in safe:
        raise ValueError(f"invalid project name for a gate-tail dir: {project!r}")
    return os.path.join(root or queue_root(), GATE_TAIL_DIRNAME, safe)


def _prune_gate_tails(directory, *, keep=GATE_TAIL_FILES_KEPT):
    """Delete all but the ``keep`` newest evidence files. Never raises.

    Bounded by COUNT, not age: the queue has no clock on this path (a red PR can
    be retried minutes apart or days apart), and the thing being bounded is what
    a directory of 200-line files costs. Newest-by-mtime is the honest order
    when two attempts land in the same second.

    The write goes through a `.gate-tail-*.tmp` renamed into place, so a run
    killed mid-write leaves one behind — invisible to the `.txt` bound above and
    never read by anyone. Sweeping them is bounded the same way the queue is:
    anything younger than :data:`GATE_TAIL_TMP_STALE_S` may still belong to a
    write in flight and is left alone.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return
    now = time.time()
    rows = []
    for name in names:
        path = os.path.join(directory, name)
        if name.startswith(".gate-tail-") and name.endswith(".tmp"):
            try:
                if now - os.stat(path).st_mtime > GATE_TAIL_TMP_STALE_S:
                    os.unlink(path)
            except OSError:
                pass
            continue
        if name.endswith(".txt"):
            rows.append(path)
    if len(rows) <= keep:
        return
    scored = []
    for path in rows:
        try:
            scored.append((os.stat(path).st_mtime, path))
        except OSError:
            continue
    for _, path in sorted(scored, reverse=True)[keep:]:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _gate_tail_header(source, written, *, project, pr, attempt, gate):
    """The header block of an evidence file — with an honest ``source``.

    The last line is the provenance of everything below it, and it is the part
    that must never over-claim. An after-the-fact reader decides "the gate never
    printed this" from this line alone, so a file holding a 40-line curated
    digest may not say it holds 200 lines of raw output.
    """
    return (f"# merge-queue gate evidence\n"
            f"# project: {project}\n"
            f"# pr: {int(pr)}    attempt: {int(attempt)}\n"
            f"# gate: {gate}\n"
            f"# written: {written}\n"
            f"# {source} (the full run was not kept)\n\n")


def _persist_gate_tail(output, *, project, pr, gate, attempt, root=None,
                       log=None, source=REPORT_TAIL_SOURCE):
    """Archive the tail of a red gate's output. Returns the path, or None.

    ``source`` says what ``output`` actually is (see :data:`RAW_TAIL_SOURCE`);
    the default is the WEAKER claim, so a caller that forgets to say can
    understate the evidence but never inflate it.

    Nothing about an evidence write may change the queue's verdict: a read-only
    dir, a full disk or a name clash all answer None and the caller logs that
    the evidence was LOST rather than dying inside the failure path it is
    reporting on (the same rule as :func:`_stream_stamp`).
    """
    log = log or (lambda *a, **k: None)
    try:
        directory = gate_tail_dir(project, root=root)
        os.makedirs(directory, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y%m%dT%H%M%S.%fZ")
        path = os.path.join(directory,
                           f"pr{int(pr)}-attempt{int(attempt)}-{stamp}.txt")
        header = _gate_tail_header(source, _now_iso(), project=project,
                                   pr=pr, attempt=attempt, gate=gate)
        body = _tail(output, MAX_LOG_TAIL_LINES)
        fd, tmp = tempfile.mkstemp(prefix=".gate-tail-", suffix=".tmp",
                                   dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(header + body + "\n")
            os.replace(tmp, path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        os.chmod(path, 0o600)
        _prune_gate_tails(directory)
        return path
    except Exception as exc:
        log(f"merge-queue {project}: PR #{pr} gate evidence could not be "
            f"written: {type(exc).__name__}: {exc}", "WARN")
        return None


def _gate_log_tail(output):
    """The tail a red-gate log line carries: :data:`MAX_LOG_TAIL_LINES`, verbatim.

    Deliberately NOT :func:`_failure_lines`: the log is the after-the-fact
    record, and the whole lesson of #1074 is that the two lines a grep would
    have matched were exactly the ones a curated digest drops. The line-count
    bound is what makes that affordable; nothing here rewrites a line.
    """
    return _tail(output, MAX_LOG_TAIL_LINES)


def _red_gate_log(project, pr, command, output, evidence_path, *,
                  source=REPORT_TAIL_SOURCE):
    """The WARN line for a red gate, WITH its evidence.

    The first line is byte-for-byte the one the queue has always written, so
    every existing grep and monitor pattern still lands; the tail is appended
    below it as a block, the way :func:`_tick_failure` appends a traceback.

    ``source`` labels what that block actually is, for the same reason the
    evidence file's header labels itself: this line is often the only thing an
    after-the-fact reader has, and an unlabeled block is read as the whole run.
    """
    head = (f"merge-queue {project}: PR #{pr} gate failed: {command}")
    where = (f"full tail kept: {evidence_path}" if evidence_path
             else "full tail could NOT be written — this is all that is left")
    return (f"{head}\n"
            f"  gate output — {source} ({where}):\n"
            f"{_gate_log_tail(output)}")


#: Conclusions that read as "this run finished green enough".
_PASSING_CONCLUSIONS = ("SUCCESS", "NEUTRAL", "SKIPPED")

#: What GitHub reports for a run a newer commit pushed aside
#: (``cancel-in-progress: true`` on the PR workflow, an operator's Cancel
#: button, or a queue's own ``update-branch`` push). NOT a verdict about the
#: code, and not a terminal one: the successor run on the new head is the
#: answer. A cancelled entry is therefore a re-wait, never a red — grading
#: it red is the cancel-in-progress hand-back race (t_2de75d30, the shapes
#: measured on #1002/#1017: branch updated, run cancelled, card handed back
#: ~60 s later with no test failure anywhere).
CANCELLED_CONCLUSION = "CANCELLED"


def _check_outcome(entry):
    """"pass", "fail", "cancelled" for one rollup row; None while pending.

    Single grading source for the two shapes ``statusCheckRollup`` mixes.
    "fail" means TERMINALLY failed: a still-queued or running row answers
    None, and a cancelled row answers "cancelled" so callers can tell
    "not green yet" from "will answer" from "answered red".
    """
    if not isinstance(entry, dict):
        return None
    # CheckRun shape
    if "conclusion" in entry or entry.get("__typename") == "CheckRun":
        conclusion = (entry.get("conclusion") or "").upper()
        if not conclusion:
            return None                    # QUEUED / IN_PROGRESS: no verdict
        if conclusion in _PASSING_CONCLUSIONS:
            return "pass"
        if conclusion == CANCELLED_CONCLUSION:
            return "cancelled"
        return "fail"
    # StatusContext shape (legacy commit status: SUCCESS/FAILURE/ERROR/
    # PENDING — a PENDING status is still running, which the old read
    # graded as not-green-and-red; it is neither, it is pending)
    state = (entry.get("state") or "").upper()
    if not state:
        return None
    if state in _PASSING_CONCLUSIONS:
        return "pass"
    if state == "PENDING":
        return None
    return "fail"


def _truthy_check(entry):
    """True/False/None for one statusCheckRollup entry (None = still pending).

    Kept for the green-scan callers (:func:`_checks_green`): a cancelled
    row is NOT green (False) even though it is no longer red — the
    tri-state that separates those is :func:`_checks_verdict`.
    """
    outcome = _check_outcome(entry)
    if outcome is None:
        return None
    return outcome == "pass"


def _checks_green(rollup, *, required_checks=False):
    """True when every reported check is green.

    An empty rollup is only green when the repo has NO required checks
    configured (``required_checks is False``). ``None`` means "could not
    determine", which is not positive evidence, so an empty rollup stays not
    green — GitHub may still be waiting for checks the queue never saw.
    """
    if not rollup:
        return required_checks is False
    if not isinstance(rollup, list):
        return False
    for entry in rollup:
        verdict = _truthy_check(entry)
        if verdict is not True:
            return False
    return True


def _checks_verdict(info, *, required_checks=False):
    """``"green"``, ``"pending"`` or ``"red"`` for a PR's reported checks.

    The tri-state the queue needs AFTER it pushed: "not green yet" conflates a
    check still running (hold the claim, look again) with a check that failed
    (hand back to the worker). An empty rollup is only green when GitHub
    positively said the base requires no checks, mirroring :func:`_checks_green`.

    "red" requires a TERMINAL failure: a run a newer commit cancelled
    contributes "pending", not "red" — the successor on the new head is what
    will answer, and grading the cancelled row red is what handed #1002/#1017
    back ~60 s after the queue's own push. A FAILED row still answers red here
    even though it may belong to a superseded commit: this function is
    PR-wide and cannot tell (the ``gh`` rollup carries no ``headSha`` —
    measured, do not re-guess it); the CALLER that is about to act on a red
    confirms it on the current head via :func:`_head_check_run_state`.
    """
    rollup = (info or {}).get("statusCheckRollup")
    if not rollup:
        return "green" if required_checks is False else "pending"
    if not isinstance(rollup, list):
        return "pending"
    pending = False
    for entry in rollup:
        outcome = _check_outcome(entry)
        if outcome == "fail":
            return "red"
        if outcome != "pass":
            # still running, or cancelled by a newer commit: not green,
            # and NOT an answer about the code yet.
            pending = True
    return "pending" if pending else "green"


def _mergeable_unknown(info):
    """True when GitHub has not decided ``mergeable`` yet (absent or UNKNOWN)."""
    return str((info or {}).get("mergeable") or "").upper() in ("", "UNKNOWN")


def _pr_ready(info, *, required_checks=False):
    """Open, non-draft, mergeable, not changes-requested, checks green."""
    if not isinstance(info, dict):
        return False
    return (
        str(info.get("state", "")).upper() == "OPEN"
        and not bool(info.get("isDraft"))
        and str(info.get("mergeable", "")).upper() == "MERGEABLE"
        and str(info.get("reviewDecision") or "").upper()
        != "CHANGES_REQUESTED"
        and _checks_green(info.get("statusCheckRollup"),
                          required_checks=required_checks)
    )


def _merge_draft_guard(repo, pr, runner=None):
    """The merge step's own answer to "may this PR land right now?".

    Returns ``(ok, final_info)`` — never ``True`` unless a read made AT THIS
    STEP says the PR is not a draft. Draft state is already one of
    :func:`_pr_ready`'s conditions, so every queue gate honours it; what this
    closes is the LAST window: the readiness read that authorised the merge
    can be minutes old (the whole CI wait ran between it and this call), and
    a PR can be converted back to draft inside that window. A merge
    authorised on a stale non-draft read is exactly the incident shape this
    guard exists for.

    A read that cannot be answered (None/non-dict) is NOT a green light:
    it returns ``False``, and the caller HOLDS the claim. Fail-closed is the
    only safe default for a merge authority.
    """
    final_info = pr_view_settled(repo, pr, runner=runner)
    if not isinstance(final_info, dict):
        return False, None
    if final_info.get("isDraft"):
        return False, final_info
    return True, final_info


# ── waiting reason: a refusal that names itself ───────────────────────────
#
# 2026-11-27 incident: an operator read `merge-queue list hscc`, saw two
# waiting PRs exposed as bare `{pr, attempts}` rows, and filed an
# escalation. The engine had been correctly REFUSING both every tick —
# GitHub answered `mergeable: CONFLICTING` for each — and said nothing
# anywhere that surface reads. A queue that refuses work silently is
# indistinguishable from a queue that stopped taking work.
#
# These codes exist to be ASSERTED and RENDERED, not logged: the surfaces
# carry them, and no log line is required to see one. Classification is
# reporting only — no queue decision may branch on it.

#: A dirty head and failing checks are different work; conflating them sent
#: people to CI for a conflict (t_cab1f418).
WAITING_REASON_CLOSED = "closed"
WAITING_REASON_DRAFT = "draft"
WAITING_REASON_DIRTY_HEAD = "dirty-head"
WAITING_REASON_CHECKS_FAILING = "checks-failing"
WAITING_REASON_CHANGES_REQUESTED = "changes-requested"
WAITING_REASON_CHECKS_PENDING = "checks-pending"
WAITING_REASON_MERGE_UNKNOWN = "merge-unknown"

#: Not red, and not the ordinary "still running" either: a run a newer
#: commit cancelled has no successor yet, or a rollup red has been CONFIRMED
#: (by the drain's :func:`_head_check_run_state` read) to belong to a
#: superseded head. The work to wait for is the terminal run on the CURRENT
#: head — nothing on this PR needs clearing, and nothing needs handing back.
WAITING_REASON_ON_CURRENT_HEAD = "waiting-on-current-head"


def _waiting_reason(info, *, required_checks=None):
    """Why a ``gh pr view`` answer makes this PR not ready: ``(code, detail)``.

    A pure classifier over fields ``pr_view`` already fetches — it decides
    nothing and fetches nothing, and answers None for a PR that IS
    :func:`_pr_ready`. The branch order is the actionable order: a
    CONFLICTING head stays dirty-headed whatever CI says, and an operator
    reading ``dirty-head`` rebases while one reading ``checks-failing``
    opens the checks. Those two (plus "another PR holds the claim", which is
    the in-flight row, not a waiting reason) looked like one state on
    2026-11-27; they never may again.

    ``required_checks`` is tri-state exactly as :func:`_pr_ready` and
    :func:`_checks_verdict` take it: False = no required checks, None =
    could not determine. Pass the caller's answer through verbatim —
    normalizing None would call an empty rollup green when the answer is
    merely unknown, exactly the misclassification this exists to prevent.
    """
    if not isinstance(info, dict):
        return None
    if _pr_ready(info, required_checks=required_checks):
        return None
    state = str(info.get("state") or "").upper()
    if state and state != "OPEN":
        return WAITING_REASON_CLOSED, f"GitHub says state={state}"
    if info.get("isDraft"):
        return WAITING_REASON_DRAFT, "the PR is a draft"
    mergeable = str(info.get("mergeable") or "").upper()
    checks = _checks_verdict(info, required_checks=required_checks)
    if mergeable == "CONFLICTING":
        return (WAITING_REASON_DIRTY_HEAD,
                "mergeable=CONFLICTING — the head does not apply onto the "
                "base as it stands; rebase the branch")
    if checks == "red":
        names = _failing_check_names(info)
        return (WAITING_REASON_CHECKS_FAILING,
                "CI is red" + (f": {', '.join(names)}" if names else ""))
    if str(info.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED":
        return WAITING_REASON_CHANGES_REQUESTED, \
            "reviewDecision=CHANGES_REQUESTED"
    if checks == "pending":
        names = _cancelled_check_names(info)
        if names:
            return (WAITING_REASON_ON_CURRENT_HEAD,
                    f"run(s) cancelled by a newer commit ({', '.join(names)}); "
                    "waiting for the terminal run on the current head")
        return WAITING_REASON_CHECKS_PENDING, "CI is still running"
    if mergeable in ("", "UNKNOWN"):
        return WAITING_REASON_MERGE_UNKNOWN, \
            "GitHub has not decided `mergeable` yet"
    return None


def _waiting_reason_patch(reason):
    """The entry fields for one classified reason (None passes through)."""
    if reason is None:
        return None
    return {"waiting_reason": reason[0], "waiting_detail": reason[1],
            "waiting_reason_at": _now_iso()}


def _record_waiting_reason(state_path, project, pr, info, *,
                           required_checks=None):
    """Stamp WHY this PR waits onto the entry itself (a read-surface field).

    Purely reporting: it moves nothing, and no queue decision reads it. The
    caller has already parked the entry; the wait-list drain re-probes and
    refreshes the reason every tick after.
    """
    pr_no = _entry_pr({"pr": pr})
    patch = _waiting_reason_patch(
        _waiting_reason(info, required_checks=required_checks))
    if pr_no is None or patch is None:
        return
    _stamp_waiting(state_path, project, {pr_no: patch})


def pr_view(repo, pr, runner=None):
    """``gh pr view`` JSON for one PR, or None when it cannot be read."""
    runner = runner or _default_runner
    try:
        proc = _gh(["pr", "view", str(pr), "--json", _PR_JSON_FIELDS],
                   repo, runner)
    except Exception:
        return None
    if proc is None or proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except (TypeError, ValueError):
        return None


def pr_view_settled(repo, pr, runner=None):
    """``gh pr view`` that gives GitHub a bounded moment to compute mergeability.

    Right after the base moves, GitHub reports ``mergeable: UNKNOWN`` for every
    open PR until it recomputes. Treating that as "not ready" parked the PR in
    the wait list, which only drained when the queue was empty — a livelock.
    Re-poll a few times with a short backoff; a still-UNKNOWN answer is returned
    as-is and the caller leaves the entry at the head of the queue.
    """
    attempts = max(1, int(MERGEABLE_POLL_ATTEMPTS))
    info = pr_view(repo, pr, runner=runner)
    for attempt in range(1, attempts):
        if info is None or not _mergeable_unknown(info):
            break
        delay = max(0.0, float(MERGEABLE_POLL_DELAY_S))
        if delay:
            time.sleep(delay)
        info = pr_view(repo, pr, runner=runner)
    return info


# ── git worktree / rebase ───────────────────────────────────────────────────

def ensure_worktree(cfg, root=None, git_runner=None, base="main"):
    """Ensure the project's queue worktree exists at ``queue_root()/<name>``.

    ``origin`` is fetched on EVERY call, not just when the worktree is first
    created: a merged PR advances the base branch on GitHub, and the next entry
    must rebase and gate on that new base (the worktree's remote-tracking ref
    would otherwise stay at the commit it was created from).
    """
    git_runner = git_runner or _default_runner
    repo = cfg["repo"]
    path = (os.path.join(root, cfg["name"]) if root
            else worktree_path(cfg["name"]))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cwd = path if (os.path.isdir(os.path.join(path, ".git"))
                   or os.path.isfile(os.path.join(path, ".git"))) else repo
    fetch = _git(["fetch", "origin", "--prune"], cwd, git_runner)
    if fetch is None or fetch.returncode != 0:
        raise RuntimeError(
            f"could not fetch origin in {cwd}: "
            f"{_tail(fetch.stderr if fetch else 'git not runnable', 10)}")
    if cwd == path:
        return path

    proc = _git(["worktree", "add", "--detach", path, f"origin/{base}"],
                repo, git_runner)
    if proc is None or proc.returncode != 0:
        raise RuntimeError(
            f"could not create queue worktree {path}: "
            f"{_tail(proc.stderr if proc else 'git not runnable', 10)}")
    return path


def _prepare_head(worktree, info, git_runner):
    """Fetch + detach onto the PR head. Returns an error string or None."""
    branch = info.get("headRefName")
    if not branch:
        return "gh pr view returned no headRefName"
    fetch = _git(["fetch", "origin", branch], worktree, git_runner)
    if fetch is None or fetch.returncode != 0:
        return f"git fetch origin {branch} failed: {_tail(fetch.stderr if fetch else '', 10)}"
    checkout = _git(["checkout", "--detach", "--force", "FETCH_HEAD"],
                    worktree, git_runner)
    if checkout is None or checkout.returncode != 0:
        return f"git checkout FETCH_HEAD failed: {_tail(checkout.stderr if checkout else '', 10)}"
    return None


def _conflicted_files(worktree, git_runner):
    proc = _git(["diff", "--name-only", "--diff-filter=U"], worktree,
                git_runner)
    if proc is None or proc.returncode != 0:
        return []
    return [line.strip() for line in (proc.stdout or "").splitlines()
            if line.strip()]


def _rebase_onto(worktree, base, git_runner):
    """Real ``git rebase origin/<base>``; returns (ok, conflicted, output).

    Nothing-to-rebase is detected BEFORE invoking rebase (t_075ed406): when
    ``origin/<base>`` is already an ANCESTOR of HEAD, the head contains the
    base, and a rebase there only replays commits — flattening any merge
    commit the branch carries (``git rebase`` drops merges by default),
    which reports a conflict for a branch GitHub calls CLEAN. The caller
    then merges that exact head after the SAME gates: the legs run on this
    head either way, so no gate gets weaker.
    """
    anc = _git(["merge-base", "--is-ancestor", f"origin/{base}", "HEAD"],
               worktree, git_runner)
    if anc is not None and anc.returncode == 0:
        return True, [], ""
    proc = _git(["rebase", f"origin/{base}"], worktree, git_runner,
                timeout=DEFAULT_GATE_TIMEOUT_S)
    if proc is not None and proc.returncode == 0:
        return True, [], ""
    conflicted = _conflicted_files(worktree, git_runner)
    _git(["rebase", "--abort"], worktree, git_runner)
    output = (proc.stdout or "") + (proc.stderr or "") if proc else ""
    return False, conflicted, _tail(output, 20)


# ── health-stream liveness ────────────────────────────────────────────────
# ``check_merge_queue`` is a 60 s daemon stream (daemon_ops.PERIODIC_INTERVALS)
# and ``hscc verify`` calls ``state/merge_queue.json`` stale after
# ``max(600, 2*60+90)`` = 600 s.  A tick that holds a claim can spend the WHOLE
# gate budget inside a single leg (:data:`DEFAULT_GATE_TIMEOUT_S` is 3600 s), so
# a stamp written only once ``tick()`` returns goes RED on a runner that is
# demonstrably alive — the "cries wolf on a healthy thing" anti-pattern
# ``verify.py`` documents.  These writers stamp from INSIDE the work instead:
# ``_stream_stamp`` at every stage transition, :class:`_GateLiveness` around
# each gate leg.
#
# The fix is deliberately on the STAMPING side, never the judging side: verify's
# budget is untouched and there is no verify-side in-flight exemption, so a
# heartbeat can only ever tell the truth.  It proves "the daemon process is
# alive AND a gate subprocess is running".  It cannot mask a dead process (a
# daemon thread dies with its process) and cannot mask a tick deadlocked
# OUTSIDE a gate (nothing heartbeats there), so both still go RED within the
# same 600 s.

def _stream_stamp(*, project, pr, stage, gate=None, elapsed_s=None):
    """Mirror one in-flight queue moment onto the health stream. Never raises.

    Two different files, two different jobs: the LEDGER
    (``~/.hscc/merge-queue-state.json``) is the queue's durable truth across
    restarts, the STREAM (``~/.hscc/state/merge_queue.json``) is what
    ``hscc verify`` reads for daemon liveness.  This touches only the stream —
    never queue state — and carries the same ``in_flight`` row the ledger
    holds, so the health stamp and the queue can never disagree about what the
    in-flight PR is doing.

    ``ok=True`` is honest here: reaching a stage transition *is* a healthy
    queue.  ``check_merge_queue`` still overwrites the file with the tick's
    real verdict (ok=False included) the moment the tick returns, and a stamp
    whose writer died stops advancing and goes stale like any other.
    """
    from .state import write_state
    try:
        return write_state(STREAM_NAME, {
            "ok": True,
            "in_flight": {
                "project": project,
                "pr": pr,
                "stage": stage,
                "gate": gate,
                "elapsed_s": elapsed_s,
            },
        })
    except Exception:
        # check_merge_queue has always swallowed a failed stamp; a mirror
        # written from inside the run must be at least as forgiving — a
        # health-reporting write must never fail the work it reports on.
        return None


def read_health_stamp():
    """This stream's last stamp, or None. Never raises; read-only."""
    try:
        from .state import read_state
        return read_state(STREAM_NAME)
    except Exception:
        return None


def engine_liveness(doc, *, health=None, now=None):
    """How long ago the engine last proved it is alive, from BOTH stamps.

    Neither stamp alone answers "is the engine alive": the LEDGER
    (``generated_at``) advances on every tick that RETURNS — every tick
    while the queue is idle — but freezes at the leg's start through a gate
    leg as long as :data:`DEFAULT_GATE_TIMEOUT_S`; the health STAMP
    advances from INSIDE a leg (:class:`_GateLiveness`) but says nothing
    between legs. The fresher of the two is the honest "seconds since last
    engine activity": no claim with a fresh number is a healthy idle, a
    stale one is not (t_cab1f418: a healthy busy queue read as a 4-hour
    livelock precisely because no surface showed either clock).
    """
    now_s = float(time.time() if now is None else now)
    ledger_at = doc.get("generated_at") if isinstance(doc, dict) else None
    health_at = (health or {}).get("timestamp") if isinstance(health,
                                                              dict) else None
    ledger_age = _age_seconds(ledger_at, now_s)
    health_age = _age_seconds(health_at, now_s)
    ages = [age for age in (ledger_age, health_age) if age is not None]
    flight = ((health or {}).get("in_flight")
              if isinstance(health, dict) else None)
    return {
        "ledger_written_at": ledger_at,
        "ledger_age_s": ledger_age,
        "health_written_at": health_at,
        "health_age_s": health_age,
        "seconds_since_last_write": min(ages) if ages else None,
        "in_flight": flight if isinstance(flight, dict) else None,
    }


class _GateLiveness:
    """Context manager: re-stamp the stream every ``LIVENESS_STAMP_S`` while
    one gate leg runs.

    Use it as ``with _GateLiveness(project, pr, command): _run_gate(...)`` —
    started immediately before the leg and stopped in a ``finally`` immediately
    after it, so a heartbeat can only ever be running while a gate subprocess
    is live (see the rationale above :func:`_stream_stamp`).  The thread is a
    daemon thread and the stop is a joined ``Event``, so nothing here can
    outlive the tick or keep the interpreter alive.
    """

    def __init__(self, project, pr, gate, *, stage="gating", interval=None):
        self.project = project
        self.pr = pr
        self.gate = gate
        self.stage = stage
        # Resolved here (call time), not in the signature, so rebinding the
        # module constant still takes effect.
        self.interval = LIVENESS_STAMP_S if interval is None else interval
        self._stop = threading.Event()
        self._thread = None
        self._started = time.monotonic()

    def _stamp(self):
        _stream_stamp(project=self.project, pr=self.pr, stage=self.stage,
                      gate=self.gate,
                      elapsed_s=round(time.monotonic() - self._started, 1))

    def _run(self):
        # One stamp immediately: the span from the leg starting to the first
        # interval boundary is exactly the dark window this class exists to
        # close, and the caller's stage stamp may already be seconds old.
        self._stamp()
        # Event.wait, not sleep: stop() has to release the loop at once rather
        # than after another whole interval.
        while not self._stop.wait(self.interval):
            self._stamp()

    def __enter__(self):
        self._thread = threading.Thread(
            target=self._run,
            name=f"{_LIVENESS_THREAD_PREFIX}-{self.pr}", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

    def stop(self):
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            # The loop waits on the event, so set() releases it immediately and
            # the join is cheap; it is also what makes "no heartbeat outlives
            # the gate" a fact instead of a hope.  Bounded so a wedged stream
            # write can never hang the tick that is only trying to finish.
            thread.join(timeout=max(5.0, self.interval + 5.0))


#: The interpreter a gate's shell string runs under.  ``shell=True`` resolves to
#: this same ``/bin/sh`` (``subprocess.unix_shell`` on POSIX) and deliberately
#: NOT to ``$SHELL``, so naming it by hand keeps an operator's gate scripts
#: behaving exactly as they did before the (since removed) QoS prefix.
GATE_SHELL = "/bin/sh"


def _gate_shell_argv(command):
    """Argv that runs the operator's shell string, unmodified, in a shell.

    The shape is ``[/bin/sh, -c, <command>]``, spawned with ``shell=False``.
    There is deliberately nothing in front of the shell: the gate runs at the
    daemon's own scheduling posture, which is ``Standard`` since the operator
    moved the launchd job there (see the block above
    ``LIVENESS_STAMP_S`` for the measurements that killed the old
    ``taskpolicy -c utility`` prefix — it could not lift a Background job and is
    a no-op under Standard).

    The two load-bearing details of the shape are unchanged by that removal:

    * the shell must be the *program* that gets exec'd, with the operator's
      command reaching it as ONE argument.

    The tempting one-line diff — a list argv with ``shell=True`` still set — does
    the opposite of both.  On POSIX ``shell=True`` runs
    ``/bin/sh -c <argv[0]> <argv[1]> ...``, so only ``argv[0]`` is the command and
    whatever followed silently became the shell's own ``$0 $1 $2``.  Measured on
    this host when the QoS prefix was in front of the shell: the gate then ran a
    bare `taskpolicy`, printed its usage and exited **64** — which the queue would
    have recorded as `red-gate` on every PR on the Mac, against code that was
    never even compiled.  An injected fake ``Popen`` cannot see that, because it
    never execs anything, which is why
    :func:`test_the_gate_argv_actually_runs_the_operators_command` executes the
    real argv instead of only reading its shape.
    """
    return [GATE_SHELL, "-c", command]


def _stream_text(stream):
    """``TimeoutExpired.stdout``/``.stderr`` as text, whatever Python handed us.

    These are `bytes` when the child ran without text mode and `str` with it —
    and on 3.14 `TimeoutExpired.stdout` came back as empty `bytes` even for a
    `text=True` request.  The old `isinstance(x, str)` test silently discarded
    the bytes case, which is the whole reason a timed-out gate's handback
    measured as `['', '', 'timeout after 1800s']`: real output was there and
    was thrown away.  `errors="replace"` keeps one truncated multi-byte
    sequence at the kill point from losing the whole tail.
    """
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="replace")
    return stream or ""


def _kill_gate_group(proc, *, reap=True):
    """Best-effort: kill the timed-out gate's WHOLE process group, then reap it.

    The gate runs `start_new_session=True`, so its pid is also its process-group
    id and `killpg` reaches the `sh` *and* the pytest it spawned.  Killing only
    the shell — what an ungrouped kill does — left pytest running: measured, the
    queue re-gated 68 s later and attempt 2 competed with attempt 1's orphan.

    `os.killpg` is looked up on the module at call time, which is also what lets
    a test record which group the kill was aimed at without any real process
    being spawned.

    `reap=False` is for the caller that is itself blocked in
    ``proc.communicate()`` right now (:class:`_GateCancelWatch`).  Two threads
    must not ``communicate()`` the same `Popen`: each closes the pipe fds in its
    own teardown, the second one closes a descriptor the first already freed,
    and the blocked reader surfaces `OSError(9, 'Bad file descriptor')` — which
    `_run_gate` would report as "could not run gate" for a gate that ran fine.
    The blocked reader reaps on its own as soon as the group dies: EOF, then
    `_wait()`, then the exit status.  `reap=True` stays the default because the
    timeout path calls this *after* `communicate()` has already raised and
    handed the descriptors back.

    Best-effort by design, for two reasons.  A process can die between the kill
    and the reap (the `ESRCH` case), and the group can already be gone; and
    `proc` may be an injected test fake whose pid belongs to no OS process at
    all.  None of those may turn a timeout into an exception escaping the
    daemon's tick — the caller's `timeout` verdict and its requeue are what
    protect the PR, never this cleanup.
    """
    try:
        pid = proc.pid
        if pid:
            os.killpg(pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    if not reap:
        return
    try:
        # Reaps the shell so a killed gate leaves no zombie behind for the
        # daemon's own lifetime.
        proc.communicate()
    except Exception:
        pass


def _gate_group_alive(pgid, kill_runner=None):
    """True when process group ``pgid`` still has a live member.

    Signal 0 asks the kernel without delivering anything.  ``kill_runner`` is
    the same injection point :func:`_reclaim_orphan_gate` uses, so a test can
    answer "alive" / "gone" without any real process existing.
    """
    kill = kill_runner or os.killpg
    try:
        kill(int(pgid), 0)
    except ProcessLookupError:
        return False
    except Exception:
        # PermissionError means the group exists but is not ours to signal;
        # for an unreadable/odd error, trying the TERM is still the safer
        # answer than declaring a possibly-running suite gone.
        return True
    return True


def _reclaim_orphan_gate(flight, *, project=None, log=None, kill_runner=None,
                         pause=None):
    """TERM then KILL the gate group a PREVIOUS daemon left in the ledger.

    ``launchctl bootout/bootstrap`` kills the daemon, but a gate it spawned runs
    with ``start_new_session=True``: the kernel reparents it to launchd instead
    of taking it down.  Measured on 2.17.6 (2026-11-25): after a daemon restart
    ``bash scripts/run_tests.sh`` ran with ppid 1 and its pytest child kept the
    gate worktree busy while the new daemon started its own gate in that same
    checkout.

    The ledger is the only thing that survives the restart, so the gate's pgid
    is written there the moment the leg starts (``_run_gate(on_start=...)``).
    This sends TERM, waits :data:`ORPHAN_GATE_TERM_GRACE_S` (bounded polls),
    then KILL, and logs both steps.

    It refuses to signal our OWN process group or pid: a ledger written by a
    still-live tick must never make recovery kill the daemon itself.  Anything
    that is not an integer, not a group (``<= 1``), or already gone is a no-op.

    Returns True when the group was signalled (or TERMed to death).
    """
    log = log or (lambda *a, **k: None)
    try:
        pgid = int(flight.get("pgid") or 0)
    except (AttributeError, TypeError, ValueError):
        return False
    if pgid <= 1 or pgid in (os.getpid(), os.getpgrp()):
        return False
    kill = kill_runner or os.killpg
    if not _gate_group_alive(pgid, kill):
        return False
    pr = flight.get("pr")
    log(f"merge-queue {project}: gate process group {pgid} from the previous "
        f"daemon is still alive (PR #{pr}); sending TERM", "WARN")
    try:
        kill(pgid, signal.SIGTERM)
    except Exception:
        pass
    pause = pause or time.sleep
    polls = max(1, int(ORPHAN_GATE_TERM_POLLS))
    for _ in range(polls):
        if not _gate_group_alive(pgid, kill):
            log(f"merge-queue {project}: orphaned gate group {pgid} exited on "
                "TERM", "INFO")
            return True
        pause(ORPHAN_GATE_TERM_GRACE_S / polls)
    log(f"merge-queue {project}: orphaned gate group {pgid} survived TERM; "
        "sending KILL", "WARN")
    try:
        kill(pgid, signal.SIGKILL)
    except Exception:
        pass
    return True


class _GateCancelWatch:
    """Stop a gate leg whose entry has left the queue, group and all.

    ``process_entry`` re-reads the claim through :func:`_cancel_reason` at every
    stage boundary — before the gates, after them, before the push, after the
    push. A stage boundary is simply unreachable while a leg runs:
    ``communicate(timeout=timeout_s)`` hands back only on the budget, the exit,
    or an ``OSError``. Measured on 2026-11-24 that gap was the whole hour: PR
    #725 was merged by hand at 05:48:44Z and removed from the ledger while its
    full-suite leg kept running as a child of the daemon, with `in_flight`
    already null and the tick parked in ``communicate``.

    So the check runs *beside* the leg, on a daemon thread, and asks the exact
    question the existing checkpoints ask — same predicate, same arguments, just
    polled. Three rules this class exists to honour:

    * **Elapsed time may never cancel a gate.** The decision reads only the
      ledger: the claim must no longer belong to this PR (``removed``,
      ``paused``, ``disabled``). ``poll_s`` bounds how long a *cancelled* leg
      lingers, never whether it is cancelled, so a slow leg on a still-pending
      PR is observed and left alone. That is the difference between this and a
      second timeout, and the reason a second timeout is not the fix.
    * **A failed read means proceed.** :func:`_cancel_reason` takes the file
      lock, and a lock hiccup or a torn read must not kill a legitimately
      running gate. The exception path answers "may proceed".
    * **The kill is the group, not the shell.** It reuses
      :func:`_kill_gate_group`, the one place that already reaches the
      ``pytest`` grandchild — the part that actually burns the box.

    Mirror image of :class:`_GateLiveness`: same daemon thread, same joined
    ``Event`` stop, same "cannot outlive the leg" guarantee, same
    thread-name-prefix contract. Different because it must poll *first-thing
    after* the boundary the caller already checked, so the loop waits before its
    first read rather than stamping immediately.
    """

    def __init__(self, proc, cancel_check, *, poll_s=None):
        self.proc = proc
        self.cancel_check = cancel_check
        # Resolved at call time, like _GateLiveness does its interval, so
        # rebinding the module constant (or a test's monkeypatch) takes effect.
        self.poll_s = GATE_CANCEL_POLL_S if poll_s is None else poll_s
        self._stop = threading.Event()
        self._fired = threading.Event()
        self._thread = None
        self.reason = None

    @property
    def fired(self):
        """True when this watch killed the leg (as opposed to merely polling)."""
        return self._fired.is_set()

    def _run(self):
        while not self._stop.wait(self.poll_s):
            try:
                reason = self.cancel_check()
            except Exception:
                # Fail open, always: see the second rule above.
                continue
            if reason:
                # Set before the kill, so `_run_gate` can never observe a dead
                # group without the reason it died for.
                self.reason = reason
                self._fired.set()
                # `reap=False`: the tick thread is inside `communicate()` on this
                # very proc, and it is the one that will read the EOF and collect
                # the exit status. A second reader here would double-close the
                # pipes — see _kill_gate_group.
                _kill_gate_group(self.proc, reap=False)
                return

    def start(self):
        # No predicate, or no interval, means no watcher — which is how the
        # three-argument `_run_gate` call keeps its pre-existing behaviour.
        if self.cancel_check is None or not self.poll_s:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=f"{_CANCEL_THREAD_PREFIX}-{self.proc.pid}", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            # Bounded for the same reason _GateLiveness bounds its join: a
            # watcher stuck on the file lock may not hang the tick.
            thread.join(timeout=max(5.0, self.poll_s + 5.0))


class _OverlapCiWatch:
    """Ask GitHub whether CI on the pushed head has gone RED beside a gate.

    When overlap is on, ``process_entry`` pushes the rebased head BEFORE the
    local gate, so GitHub's checks are already running on that exact SHA.  The
    existing cancellation watcher (:class:`_GateCancelWatch`) polls this beside
    the running leg, and a red answer cancels the leg through the same path a
    removed claim takes (#749) instead of spending the rest of the budget on a
    head CI has already rejected.

    Only red is a verdict here.  Pending is "not yet", green leaves the merge
    answer to ``_settle_pushed_head`` (the exact-SHA authority), and a reported
    head that is not ours is the caller's release path — never this watcher's.
    A failed read answers "proceed", exactly like ``_GateCancelWatch``: a flaky
    ``gh`` must not kill a gate.
    """

    RED = "ci-red"

    def __init__(self, cfg, pr, head_sha, required, *, gh_runner=None,
                 poll_s=None):
        self.cfg = cfg
        self.pr = pr
        self.head_sha = head_sha
        self.required = required
        self.gh_runner = gh_runner
        self.poll_s = OVERLAP_CI_POLL_S if poll_s is None else poll_s
        self._next = 0.0
        self.red = False

    def check(self):
        if self.red:
            return self.RED
        now = time.monotonic()
        if now < self._next:
            return None
        # Stamped before the read: a slow gh is one poll, never a burst.
        self._next = now + self.poll_s
        try:
            info = pr_view_settled(self.cfg["repo"], self.pr,
                                   runner=self.gh_runner)
        except Exception:
            return None
        if not isinstance(info, dict):
            return None
        if str(info.get("headRefOid") or "") != self.head_sha:
            return None
        if _checks_verdict(info, required_checks=self.required) == "red":
            self.red = True
            return self.RED
        return None


def _run_gate(command, worktree, timeout_s, cancel_check=None,
              *, cancel_poll_s=None, on_start=None, raw_tail_sink=None,
              lifecycle_file=None):
    """Run one shell gate; returns ``(verdict, output)``.

    ``verdict`` is one of ``"pass"``, ``"fail"``, ``"timeout"`` or
    ``"cancelled"``.  The third one is the whole point of the budget: running
    out of it is NOT a verdict about the code — the gate never got to answer.
    Flattening it into ``fail`` made a slow queue look like a broken PR, dropped
    the PR from the queue and told the author to go fix code that was never
    shown to be broken.  The fourth is the same distinction one step further:
    the queue stopped wanting the answer at all (see
    :class:`_GateCancelWatch`), which is neither a verdict about the code nor an
    exhausted budget, and must not be reported as either.  ``"cancelled"`` is
    only ever returned when ``cancel_check`` is supplied.

    Three things this leg must get right, all learned from a 1800 s budget that
    a 1092.6 s suite kept failing (see the block above ``LIVENESS_STAMP_S``,
    :func:`_kill_gate_group` and :func:`_stream_text`):

    1. do not run at a **throttled scheduling posture**, which measured 3-7x
       slower and is what actually exhausted the budget.  The posture is the
       launchd job's `ProcessType` — a user-space `taskpolicy` clamp was tried
       for it and cannot move it, so the fix lives in the plist emitters;
    2. do not leave the gate's pytest **alive after the timeout**, or the next
       attempt competes with the previous attempt's orphan;
    3. carry the **real last lines** into the handback, so a timeout is
       distinguishable from a test failure by reading the PR comment.

    And a fourth, learned from the other side of the same comment: the last
    lines are not enough to name a failure.  A 12-leg run buries its
    `FAILED path::test` line under everything printed after it, so a non-passing
    leg goes through :func:`_gate_report`, which puts the verbatim failure lines
    ahead of the tail.

    That fourth rule is why the RETURNED string cannot be the archival evidence,
    and why ``raw_tail_sink`` exists.  `_gate_report` is a handback comment —
    harvest + 40 lines, sized for a human reading a card — and a leg that dies
    in the daemon needs a wider window than a comment can carry.  The window is
    cut HERE, off `full`, the only place the raw text is still in hand; a
    downstream sink handed the returned digest would archive 40 lines and, per
    #1074, be the last thing anyone ever had.  The sink is called with the last
    :data:`MAX_LOG_TAIL_LINES` raw lines on a `fail` only — a green leg prints a
    whole suite nobody reads, and a timeout or a cancel is not a verdict the
    archive should pretend to hold.  A sink that raises is swallowed for the
    same reason `on_start` is: nothing about evidence may change a verdict.

    Internal contract only (``process_entry`` is the sole caller plus injected
    test runners); nothing outside this module parses this tuple.
    """
    def _keep_raw(text):
        # Best-effort by contract. An evidence sink that dies must not replace a
        # real gate verdict with its own exception, and a caller that passed no
        # sink costs nothing.
        if raw_tail_sink is None:
            return
        try:
            raw_tail_sink(text)
        except Exception:
            pass

    argv = _gate_shell_argv(command)
    # Bound before the try: `TimeoutExpired` is raised from *inside* Popen on
    # some paths, and reading an unbound name there would replace the timeout
    # verdict with a NameError.
    stdout = stderr = ""
    env = None
    if lifecycle_file:
        # The gate's runner publishes its runner + live-leg pids at this
        # path (scripts/gate_lifecycle.sh, sourced by run_tests.sh) so a
        # worker about to kill anything can CHECK the file first — the
        # queue gate that died rc=143 under a wildcard-shaped kill sweep
        # was invisible in exactly this way (t_2ae3ae18). Env-only: an
        # unset pin keeps today's plain inheritance, byte for byte.
        env = dict(os.environ)
        env["GATE_LIFECYCLE_FILE"] = str(lifecycle_file)
    try:
        proc = subprocess.Popen(argv, shell=False, cwd=worktree,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                start_new_session=True, env=env)
        if on_start is not None:
            # The pgid exists only once Popen ran, and a gate that later
            # outlives the daemon can only be found through the ledger.  A
            # bookkeeping failure must never stop the gate: the runner's
            # cleanup is best-effort by the same rule as _kill_gate_group.
            try:
                on_start(int(proc.pid))
            except Exception:
                pass
        watch = _GateCancelWatch(proc, cancel_check, poll_s=cancel_poll_s)
        watch.start()
        try:
            # communicate() rather than run(timeout=): the timeout must be able
            # to reach the process group, and `subprocess.run` throws its Popen
            # handle away before it raises TimeoutExpired.
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired as exc:
            _kill_gate_group(proc)
            # Prefer what communicate() salvaged, fall back to whatever the
            # exception carries: they differ by Python version and by how far
            # the kill raced the pipes, and the whole bug was picking one.
            out = _stream_text(stdout) or _stream_text(exc.stdout)
            err = _stream_text(stderr) or _stream_text(exc.stderr)
            return "timeout", _gate_report(f"{out}\n{err}",
                                           note=f"timeout after {timeout_s}s")
        finally:
            # Never a watcher without a live leg, on ANY way out of the leg —
            # including the timeout path, which returns from inside the except.
            watch.stop()
        if watch.fired and proc.returncode == -signal.SIGKILL:
            # Stopped at the poll boundary because the entry left the queue.
            # Keyed on OUR signal rather than on `fired` alone: a leg that
            # answered for itself a moment before the poll landed keeps its own
            # verdict, so a passing suite is never retroactively un-passed and a
            # real red is never relabelled.
            return "cancelled", _tail(
                f"{_stream_text(stdout)}\n{_stream_text(stderr)}\n"
                f"gate cancelled ({watch.reason}) before it finished")
        verdict = "pass" if proc.returncode == 0 else "fail"
        full = _stream_text(stdout) + _stream_text(stderr)
        if verdict == "fail":
            # The one place the raw run is still in hand. Cut the archival
            # window here, from the raw text, BEFORE `_gate_report` curates it
            # down to a comment — see the docstring.
            _keep_raw(_tail(full, MAX_LOG_TAIL_LINES))
        # A passing leg keeps the plain tail it always kept — the digest is
        # triage evidence for a red run, and scanning 12 green legs for markers
        # would only risk reformatting output nobody reads.
        return verdict, (_tail(full) if verdict == "pass"
                         else _gate_report(full))
    except OSError as exc:
        # The gate could not be started at all.  That is a real failure with a
        # readable reason, and it must NOT be reported as a timeout: a timeout
        # requeues and retries forever, which is how a broken gate becomes an
        # invisible one.
        #
        # The reason goes NO further than the return value: there is no raw
        # stdout/stderr of a run that never started, so handing this
        # runner-CONSTRUCTED message to `raw_tail_sink` would have the archive
        # and the WARN label a fabricated line as a "verbatim tail of ... raw
        # stdout+stderr" — the false-provenance artifact this whole path exists
        # to kill.  With the raw list left empty, the caller archives the
        # returned digest under REPORT_TAIL_SOURCE, which is exactly what it
        # is (pinned end-to-end by
        # test_a_gate_that_never_starts_archives_a_digest_never_a_raw_claim).
        return "fail", _tail(f"could not run gate: {exc}")


def _push_branch(worktree, info, git_runner):
    branch = info.get("headRefName")
    expected = info.get("headRefOid")
    lease = f"refs/heads/{branch}:{expected}" if expected else f"refs/heads/{branch}"
    proc = _git(["push", f"--force-with-lease={lease}", "origin",
                 f"HEAD:refs/heads/{branch}"], worktree, git_runner,
                timeout=DEFAULT_GATE_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return f"git push --force-with-lease failed: {_tail(proc.stderr if proc else '', 10)}"
    return None


# ── card handback ───────────────────────────────────────────────────────────

def _hermes_cli():
    """The hermes binary a handback may run, or None (same seam as before)."""
    try:
        from .lifecycle import find_hermes_bin
        return find_hermes_bin()
    except Exception:
        return None


def _default_kanban_runner(argv, **kwargs):
    return subprocess.run(argv, **kwargs)


def _kanban_run(args, runner=None):
    """One ``hermes kanban`` call, or None when hermes cannot be started."""
    hermes = _hermes_cli()
    if not hermes:
        return None
    runner = runner or _default_kanban_runner
    try:
        return runner([hermes, "kanban", *args], capture_output=True,
                      text=True, timeout=60)
    except Exception:
        return None


def _card_on_board(card, board, runner=None):
    """``(exists, status, assignee)`` for ``card`` on ``board``.

    ``exists`` is ``None`` when the board could not be read at all — that is
    NOT "no such card", so the caller must never cut a duplicate on a transient
    read error. ``show --json`` answers ``{"task": {...}}``.
    """
    if not card or not board:
        return False, None, None
    proc = _kanban_run(["--board", str(board), "show", str(card), "--json"],
                       runner=runner)
    if proc is None:
        return None, None, None
    if proc.returncode != 0:
        err = str(getattr(proc, "stderr", "") or "").lower()
        if "no such task" in err or "not found" in err:
            return False, None, None
        return None, None, None
    try:
        doc = json.loads(proc.stdout or "{}")
    except (TypeError, ValueError):
        return None, None, None
    task = doc.get("task") if isinstance(doc, dict) else None
    if not isinstance(task, dict):
        task = doc if isinstance(doc, dict) else {}
    status = str(task.get("status") or "").strip().lower() or None
    who = str(task.get("assignee") or "").strip() or None
    return True, status, who


def _fix_card_policy(cfg):
    """``(park, assignee)`` from the registry's ``merge_queue.fix_card`` block.

    ``park`` cuts the fix card BLOCKED under an ``[opencode]`` title so the
    cluster dispatcher cannot claim it; ``assignee`` overrides the hand-back's
    fallback (``<board>-orch``) for the card the queue creates. Both default to
    today's behaviour when the block is absent.
    """
    raw = (cfg or {}).get("fix_card")
    block = raw if isinstance(raw, dict) else {}
    assignee = str(block.get("assignee") or "").strip() or None
    return bool(block.get("park")), assignee


def _fix_card_reason(body):
    """The title suffix for a queue-cut fix card: the body's first line."""
    first = next((line.strip() for line in (body or "").splitlines()
                  if line.strip()), "")
    first = re.sub(r"^merge queue:\s*", "", first, flags=re.IGNORECASE)
    return (first.rstrip(".").strip() or "needs a fix")[:80]


def _fix_card_body(body, branch=None):
    """The queue's failure body plus the one rule a fix card's worker must know.

    The worker's checklist ENDS at the hand-back: readies, merges and queue
    adds are the reviewer's steps (t_4596666d). The old tail told the worker to
    run the queue's own ``add`` verb, and PR #916 was self-requeued by its own
    fix card's run following it -- the reviewer's step can never be templated
    into a worker's checklist, so it is absent from this text by test.
    """
    where = f" (`{branch}`)" if branch else ""
    return (f"{(body or '').rstrip()}\n\n"
            "---\n"
            f"Fix on the PR branch{where}, push, report the new head sha and "
            "the green-gate evidence on this card, then hand it back to the "
            "reviewer. Never ready, merge, or re-add the PR yourself -- "
            "those are the reviewer's steps, not a worker's.\n")


def _remembered_fix_card(state_path, project, pr):
    """``(card, assignee)`` recorded for this PR's fix card, if any."""
    if not state_path or not project or pr is None:
        return None, None
    try:
        ps = _project_state(load_state(state_path), project)
        fixes = ps.get("fix_cards")
        record = (fixes.get(str(int(pr)))
                  if isinstance(fixes, dict) else None)
    except (TypeError, ValueError, OSError):
        return None, None
    if not isinstance(record, dict):
        return None, None
    return record.get("card"), record.get("assignee")


def _remember_fix_card(entry, cfg, card, assignee, *, state_path, project):
    """Put the created card on the entry AND in the project's by-PR map.

    The entry is what a second hand-back in the same wait-list lifetime reads;
    the map is what survives a red gate dropping the entry, so a re-added PR
    comments on its existing fix card instead of cutting another.
    """
    entry["card"] = card
    if assignee:
        entry["assignee"] = assignee
    if not state_path or not project:
        return
    pr = _entry_pr(entry)
    if pr is None:
        return
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        for holder in (ps.get("queue") or [], ps.get("waiting") or []):
            found = _find_entry(holder, pr)
            if found is not None:
                found["card"] = card
                if assignee:
                    found["assignee"] = assignee
        flight = ps.get("in_flight")
        if isinstance(flight, dict) and _entry_pr(flight) == pr:
            flight["card"] = card
            if assignee:
                flight["assignee"] = assignee
        last = ps.get("last")
        if isinstance(last, dict) and _entry_pr(last) == pr:
            last["card"] = card
        fixes = ps.get("fix_cards")
        if not isinstance(fixes, dict):
            fixes = ps["fix_cards"] = {}
        fixes[str(pr)] = {"card": card, "assignee": assignee,
                          "at": _now_iso()}
        save_state(doc, state_path)


def _ensure_fix_card(entry, cfg, body, reason=None, *, state_path=None,
                     project=None, log=None, runner=None):
    """``(card, assignee)`` a hand-back can actually reach.

    An OPEN card is reused exactly as today. A missing card, or one already
    ``done``/``archived``, has no worker behind it: the queue creates a new
    fix card on the project's board through the sanctioned hermes CLI, with the
    failure body and the "fix, push, re-add" rule, and records its id on the
    entry and in the project's by-PR map.
    """
    log = log or (lambda *a, **k: None)
    cfg = cfg or {}
    project = project or cfg.get("name")
    board = str(cfg.get("board") or "").strip()
    pr = _entry_pr(entry)
    card = entry.get("card")
    assignee = entry.get("assignee")
    if not board or pr is None:
        return card, assignee

    remembered, remembered_who = _remembered_fix_card(state_path, project, pr)
    candidates = []
    for candidate in (card, remembered):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    card_assignee = None
    for candidate in candidates:
        exists, status, who = _card_on_board(candidate, board, runner=runner)
        if who and not card_assignee:
            card_assignee = who
        if exists is not False and status not in CLOSED_CARD_STATUSES:
            resolved = assignee or who or remembered_who
            if candidate != card:
                # Reused from the by-PR map after the entry was dropped: put it
                # back on the entry (and the ledger) so every later hand-back
                # reaches it directly. It may also be the live fix card while
                # the entry still names the ORIGINAL card, which is done.
                _remember_fix_card(entry, cfg, candidate, resolved,
                                   state_path=state_path, project=project)
            return candidate, resolved
    park, fix_card_assignee = _fix_card_policy(cfg)
    assignee = assignee or card_assignee or remembered_who or f"{board}-orch"
    if fix_card_assignee:
        assignee = fix_card_assignee

    reason = str(reason or _fix_card_reason(body)).strip() or "needs a fix"
    title = f"PR #{pr} red in merge queue: {reason}"
    if park:
        title = f"[opencode] {title}"
    text = _fix_card_body(body, branch=entry.get("branch"))
    fd, path = tempfile.mkstemp(prefix="merge-queue-fix-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        create = [
            "--board", board, "create", title,
            "--body-file", path,
            "--assignee", str(assignee),
            "--priority", str(FIX_CARD_PRIORITY)]
        if park:
            create += ["--initial-status", "blocked"]
        create.append("--json")
        proc = _kanban_run(create, runner=runner)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)

    new_card = None
    if proc is not None and proc.returncode == 0:
        try:
            doc = json.loads(proc.stdout or "{}")
        except (TypeError, ValueError):
            doc = {}
        if isinstance(doc, dict):
            new_card = doc.get("id") or doc.get("task_id")
    if not new_card:
        detail = _tail(getattr(proc, "stderr", "") if proc is not None
                       else "hermes not found", 3)
        log(f"merge-queue: could not create a fix card for PR #{pr} on board "
            f"{board!r}: {detail or 'no task id in hermes output'}", "WARN")
        return card, entry.get("assignee")

    new_card = str(new_card)
    if park:
        typed = _kanban_run([
            "--board", board, "block", "--kind", "capability", new_card,
            "parked for an OpenCode pane; do not dispatch"], runner=runner)
        if typed is None or typed.returncode != 0:
            detail = _tail(getattr(typed, "stderr", "") if typed is not None
                           else "hermes not found", 3)
            log(f"merge-queue: fix card {new_card} for PR #{pr} was created "
                f"blocked but not typed capability: "
                f"{detail or 'unknown error'}", "WARN")
    _remember_fix_card(entry, cfg, new_card, assignee,
                       state_path=state_path, project=project)
    log(f"merge-queue: PR #{pr} had no live card; created fix card "
        f"{new_card} on board {board!r} for {assignee}"
        f"{' (parked)' if park else ''}", "WARN")
    return new_card, assignee


def _accepts_kwarg(fn, name):
    """Does ``fn`` take keyword ``name``? Explicit ``<name>_capable`` wins.

    Every handback fake is written against the original three positional
    arguments, so the board is handed only to a callable that says it can take
    it — a ``TypeError`` swallowed by the handback's own ``except`` would lose
    the comment silently.
    """
    flag = getattr(fn, f"{name}_capable", None)
    if flag is not None:
        return bool(flag)
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    for param in params.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY):
            return True
    return False


def default_handback(card, assignee, message, *, board=None, parked=False):
    """Comment + reassign (+ unblock) through the sanctioned hermes CLI.

    Mirrors ``escalate_watcher._default_reassign``: the daemon never writes a
    board directly for a handback. ``board`` names the project's board
    explicitly — the same one the fix card was created on — because the
    daemon's current hermes board is not necessarily that board. ``parked``
    cards stay blocked for an OpenCode pane: they are never unblocked here, or
    the cluster dispatcher would claim the card the queue meant to park.
    Returns True when the comment landed.
    """
    if not card:
        return False
    hermes = _hermes_cli()
    if not hermes:
        return False
    prefix = ["--board", str(board)] if board else []

    def run(args):
        try:
            return subprocess.run([hermes, "kanban", *prefix, *args],
                                  capture_output=True, text=True,
                                  timeout=60)
        except Exception:
            return None

    result = run(["comment", str(card), message])
    if result is None or result.returncode != 0:
        return False
    if assignee:
        run(["reassign", str(card), str(assignee), "--reclaim"])
    # A card parked in blocked/scheduled by the failure resumes with the
    # worker; a ready/running card just gets an error from the CLI, harmless.
    # A card the queue parked for OpenCode must stay blocked.
    if not parked:
        run(["unblock", str(card)])
    return True


def _comment_pr(repo, pr, body, gh_runner, log=None):
    """Post a PR comment.  Redaction is NOT here: ``_gh`` rewrites every
    ``--body`` on the way to the runner, so no call site can leak a local
    identity value into GitHub text (t_6554fc49).
    """
    log = log or (lambda *a, **k: None)
    try:
        _gh(["pr", "comment", str(pr), "--body", body], repo, gh_runner)
    except Exception as exc:
        log(f"merge-queue: PR #{pr} comment failed: "
            f"{type(exc).__name__}: {exc}", "WARN")


def resolve_instructions(branch, base="main"):
    """The resolve step a handed-back card's worker must follow (MQ3).

    The PR's head branch IS the card branch (``wt/<card>`` or the branch the
    card recorded), so it is the only ref the worker may force-push. The
    pre-push guard (``.githooks/pre-push``) refuses main and every other
    branch, so this text and the fence agree.
    """
    target = branch or "the branch recorded on your card"
    return (
        "Resolve it as this card's worker:\n"
        "1. In your own card worktree: `git fetch origin && git rebase "
        f"origin/{base}`.\n"
        "2. Fix the conflicted files / the failing gate, then re-run the "
        "gate until it is green.\n"
        f"3. Push back to YOUR card branch only: `git push --force-with-lease "
        f"origin {target}`.\n"
        "   Never force-push main or any other branch — the pre-push guard "
        "refuses it.\n"
        "4. Comment the result on the card and hand it back for review.\n"
    )


# ── auto-enqueue ────────────────────────────────────────────────────────────

def _pr_url(text):
    """``(owner, repo, pr)`` for the first GitHub PR URL in ``text``, or None."""
    match = PR_URL_RE.search(text or "")
    if not match:
        return None
    return (match.group("owner"), match.group("repo"),
            int(match.group("number")))


def _origin_slug(repo, git_runner=None):
    """The project repo's ``origin`` as ``owner/repo`` (lower-case), or None.

    Auto-enqueue compares this against the owner/repo in a card's PR URL so a
    cross-repo link can never enqueue an unrelated same-numbered PR.
    """
    runner = git_runner or _default_runner
    try:
        proc = _git(["remote", "get-url", "origin"], repo, runner)
    except Exception:
        return None
    if proc is None or proc.returncode != 0:
        return None
    match = _REMOTE_SLUG_RE.search((proc.stdout or "").strip())
    if not match:
        return None
    return f"{match.group('owner')}/{match.group('repo')}".lower()


def _required_checks(cfg, base, git_runner=None, gh_runner=None, info=None):
    """Does the PR's base branch require status checks?

    ``True``/``False`` when GitHub answers, ``None`` when it cannot be
    determined. Only a positive ``False`` (the required-status-checks endpoint
    is absent, HTTP 404) makes an empty rollup green; a permission error or an
    unparseable answer stays unknown and therefore not green.
    """
    link = _pr_url((info or {}).get("url") or "")
    slug = (f"{link[0]}/{link[1]}".lower() if link
            else _origin_slug((cfg or {}).get("repo"), git_runner))
    if not slug or not base:
        return None
    gh_runner = gh_runner or _default_runner
    quoted = urllib.parse.quote(str(base), safe="")
    try:
        proc = _gh([
            "api", f"repos/{slug}/branches/{quoted}/protection/"
                   "required_status_checks"], cfg["repo"], gh_runner)
    except Exception:
        return None
    if proc is None:
        return None
    if proc.returncode != 0:
        err = getattr(proc, "stderr", "") or ""
        if "404" in err or "Not Found" in err:
            return False
        return None
    try:
        data = json.loads(proc.stdout or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return bool(data.get("contexts") or data.get("checks"))


def _required_for_info(cfg, base, info, git_runner=None, gh_runner=None):
    """Required-check answer, but only asked when the rollup is empty."""
    if isinstance(info, dict) and info.get("statusCheckRollup"):
        return False
    return _required_checks(cfg, base, git_runner, gh_runner, info=info)


def _auto_enqueue_suppressed(doc, project, cand, cfg, gh_runner=None):
    """True when a red-gated PR is still sitting on the same head SHA.

    Dropping a red-gate PR from the queue must not make the next empty tick
    pick it straight back up: that reruns the gate, comments and reassigns the
    card every minute. Auto-enqueue is suppressed until the PR head changes
    (a worker push) or the operator adds it again explicitly.

    A per-PR HOLD is checked FIRST and is not the same kind of thing: it does
    not expire when the head moves, and only ``unhold_pr`` lifts it. Checking it
    here, ahead of the probe, is what keeps a held PR off the network too.
    """
    if _hold_of(_project_state(doc, project), cand.get("pr")) is not None:
        return True
    last = _project_state(doc, project).get("last")
    if not isinstance(last, dict) or last.get("result") != "red-gate":
        return False
    if int(last.get("pr") or 0) != int(cand.get("pr") or 0):
        return False
    gated_sha = str(last.get("head_sha") or "")
    if not gated_sha:
        return False
    info = pr_view(cfg["repo"], cand["pr"], runner=gh_runner)
    if not isinstance(info, dict):
        # Cannot prove the head moved; keep it out rather than re-run a gate.
        return True
    return str(info.get("headRefOid") or "") == gated_sha


def _discover_ready_cards(cfg, gh_runner=None, kanban_db=None, git_runner=None):
    """Cards on the project board whose latest PR URL is ready to merge.

    Read-only: enumerates the board through the SAME seam autodown uses and
    reads comments through ``board_pin.open_board_ro``. A card URL whose
    owner/repo is not the project's own ``origin`` is ignored, so a foreign
    repo's PR can never be enqueued under this project. Fork PRs and PRs whose
    base is not the repo default (or configured base) are skipped here as well
    as in :func:`process_entry`, so a refusal is never auto-re-added every
    tick. Returns ``[{pr, card, assignee, branch}]``.
    """
    board = cfg.get("board")
    if not board:
        return []
    want_repo = _origin_slug(cfg["repo"], git_runner)
    if want_repo is None:
        return []
    # Local refs only: discovery must stay free of extra network probes.
    base = expected_base(cfg, git_runner, probe_remote=False)
    try:
        from . import autodown, board_pin
        kb = kanban_db or autodown._load_kanban_db_or_default()
        if kb is None:
            return []
        boards, multi = autodown._enum_board_names(kb, registered_only=True)
        label = str(board)
        if label not in [b if b else "default" for b in boards]:
            return []
        with board_pin.open_board_ro(kb, label, multi=multi) as conn:
            # Only cards that are actively in flight: a blocked/scheduled/todo
            # card (or one already done/archived) is not mergeable just because
            # its PR looks green.
            rows = conn.execute(
                "SELECT id, assignee, body FROM tasks "
                "WHERE status IN ('running', 'ready', 'review')").fetchall()
            found = []
            for row in rows:
                comments = conn.execute(
                    "SELECT body FROM task_comments WHERE task_id = ? "
                    "ORDER BY id DESC LIMIT 20", (row["id"],)).fetchall()
                link = None
                for text in [row["body"] or ""] + [
                        c["body"] or "" for c in comments]:
                    link = _pr_url(text)
                    if link:
                        break
                if link is None:
                    continue
                owner, repo_name, pr = link
                if f"{owner}/{repo_name}".lower() != want_repo:
                    continue
                found.append((row["id"], row["assignee"], pr))
    except Exception:
        return []

    ready = []
    seen = set()
    for card, assignee, pr in found:
        if pr in seen:
            continue
        info = pr_view(cfg["repo"], pr, runner=gh_runner)
        required = _required_for_info(cfg, base, info, git_runner, gh_runner)
        if (_pr_ready(info, required_checks=required)
                and refusal_reason(info, base) is None):
            seen.add(pr)
            ready.append({"pr": pr, "card": card, "assignee": assignee,
                          "branch": info.get("headRefName")})
    return ready


# ── one PR ──────────────────────────────────────────────────────────────────

def _update_flight(state_path, project, pr, **fields):
    """Stamp progress on the in-flight claim (fresh read, under the lock).

    The monitor reads ``stage`` so "rebasing" is not reported as "merging";
    the branch is recorded here too, since a manually enqueued PR has no
    branch until ``gh pr view`` answers.

    A ``stage`` change is mirrored onto the HEALTH STREAM at the same moment it
    reaches the LEDGER, from the same still-holds-the-claim condition — one
    writer, one truth.  Without it the stream only advances when ``tick()``
    returns, which is minutes (up to the whole gate budget) after the stage the
    queue is actually in.
    """
    stage = None
    with _file_lock():
        doc = load_state(state_path)
        flight = _project_state(doc, project).get("in_flight")
        if flight and int(flight.get("pr", 0)) == int(pr):
            flight.update(fields)
            save_state(doc, state_path)
            if "stage" in fields:
                stage = fields["stage"]
    if stage is not None:
        # Outside the file lock: the stream is a separate file and a health
        # stamp must never extend how long the CLI waits on this lock.
        _stream_stamp(project=project, pr=pr, stage=stage)


#: Fields that belong to an in-flight CLAIM and to nothing else: how far the
#: grade got, which SHA was pushed and validated, what CI is being waited on
#: and for how long, which gate process owns the checkout.
#:
#: They are a snapshot of ONE attempt on ONE head. An entry that leaves the
#: claim slot has no live validation any more — the SHA these describe may
#: have moved — so carrying them onto a queue or wait-list row means the next
#: reader still believes that attempt is in progress. It is not a cosmetic
#: field leak: the tick decides whether a claim is a live pushed head by
#: reading ``stage`` alone, and the claim step promotes an entry verbatim, so
#: a released entry that still reports ``stage="ci-pending"`` plus an old
#: ``pushed_sha`` gets resumed on that stale SHA instead of re-graded
#: (AUDIT t_a104d8ee F3).
#:
#: Deliberately NOT here: ``enqueued_at``, the 24 h expiry budget, which must
#: survive every round precisely because it measures TOTAL queue time, and
#: ``attempts`` / ``last_error``, which count retries across rounds.
CLAIM_ONLY_FIELDS = ("stage", "pushed_sha", "ci_since", "ci_base",
                     "pre_push_sha", "capacity_reruns", "pgid", "gate")


def _entry_without_flight(entry):
    """Return ``entry`` as a plain queue/wait-list row (AUDIT t_a104d8ee F3).

    A COPY, so a caller may keep using its own dict for the rest of the tick.
    Every writer that moves a claim back into ``queue`` / ``waiting`` runs the
    entry through here, and so does the claim step on the way the other way:
    the poison can reach a fresh round either from this daemon's own release,
    or from a ledger an older daemon already wrote.
    """
    return {k: v for k, v in (entry or {}).items()
            if k not in CLAIM_ONLY_FIELDS}


def _handback(entry, cfg, body, handback, gh_runner, log=None, *,
              reason=None, create=True, state_path=None, project=None,
              kanban_runner=None):
    """Comment on the PR, then hand its card back to a worker.

    ``create`` is false for a non-verdict hand-back (a gate timeout): there is
    nothing for a fix card's worker to do, so the queue must not cut one.

    The GitHub PR comment is OFF by default (``merge_queue.gate_comments``,
    read LIVE from this tick's cfg — see :func:`_gate_comments_enabled`).
    Skipped or not, the failure is already LOCAL at this point: every caller
    has stamped the ledger verdict (``last``) before calling, and the fix card
    plus ``handback`` carry the same body to the board. Only with the key
    explicitly enabled does the captured-output body also go to GitHub.
    """
    log = log or (lambda *a, **k: None)
    parked, _ = _fix_card_policy(cfg)
    post_pr_comment = _gate_comments_enabled(cfg)
    card, assignee = entry.get("card"), entry.get("assignee")
    if not parked and post_pr_comment:
        _comment_pr(cfg["repo"], entry["pr"], body, gh_runner, log=log)
    if create:
        try:
            card, assignee = _ensure_fix_card(
                entry, cfg, body, reason, state_path=state_path,
                project=project or cfg.get("name"), log=log,
                runner=kanban_runner)
        except Exception as exc:
            log(f"merge-queue: PR #{entry.get('pr')} card hand-back failed: "
                f"{type(exc).__name__}: {exc}", "WARN")
    if parked and post_pr_comment:
        pr_body = body
        if card:
            pr_body = (f"{body.rstrip()}\n\n"
                       f"Parked for an OpenCode pane as `{card}`: the card is "
                       "blocked and will not be dispatched to a cluster "
                       "worker.\n")
        _comment_pr(cfg["repo"], entry["pr"], pr_body, gh_runner, log=log)
    try:
        kwargs = {}
        if _accepts_kwarg(handback, "board"):
            kwargs["board"] = (cfg or {}).get("board")
        if _accepts_kwarg(handback, "parked"):
            kwargs["parked"] = parked
        handback(card, assignee, body, **kwargs)
    except Exception:
        pass


def _last_record(result, entry, **fields):
    """The one shape of a ``ps["last"]`` row, shared by every terminal outcome."""
    return {
        "pr": entry.get("pr"),
        "card": entry.get("card"),
        "branch": entry.get("branch"),
        "result": result,
        "at": _now_iso(),
        **fields,
    }


def _finish(doc, project, state_path, ps, result, entry, *, log=None,
            **fields):
    """Record a terminal outcome on a FRESH ledger read.

    The tick may spend minutes in gates; a CLI ``add``/``remove`` can land in
    that window. Re-reading before writing keeps those edits instead of
    clobbering them with the tick's older copy.

    A verdict is stamped only on a PR the queue still holds — in flight, in the
    FIFO, or in the wait list. ``remove_from_queue`` clears the in-flight claim
    while the gate that claim was running keeps running, and stamping that late
    verdict is precisely how the FIFO and ``last`` come apart: the measured case
    was ``remove hscc 696`` mid-gate followed by ``-> red-gate`` for a PR that
    was in no list at all (t_8c461597). Such a verdict is dropped, loudly, and
    the outcome is NOT recorded. Returns True when it was.
    """
    log = log or (lambda *a, **k: None)
    pr = int(entry.get("pr") or 0)
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        held = bool(
            (flight and int(flight.get("pr", 0)) == pr)
            or _find_entry(ps["queue"], pr) is not None
            or _find_entry(ps["waiting"], pr) is not None)
        if not held:
            log(f"merge-queue {project}: PR #{pr} verdict '{result}' dropped: "
                "the claim was removed while it ran", "WARN")
            return False
        if flight and int(flight.get("pr", 0)) == pr:
            ps["in_flight"] = None
        ps["last"] = _last_record(result, entry, **fields)
        save_state(doc, state_path)
    return True


def _refuse_entry(doc, state_path, project, entry, reason, cfg, gh_runner,
                  log=None):
    """Record a terminal refusal (base/fork) and say why on the PR."""
    body = ("Merge queue: refusing this PR.\n\n"
            f"{reason}\n\n"
            "It stays out of the queue until it is retargeted (base branch) "
            "or re-opened from a branch in this repo.\n")
    _comment_pr(cfg["repo"], entry["pr"], body, gh_runner, log=log)
    _finish(doc, project, state_path, None, "refused", entry, error=reason,
            log=log)
    return {"pr": entry["pr"], "result": "refused", "error": reason}


def _cancel_reason(state_path, project, entry, cfg):
    """Why this claim must stop now, or None when it may proceed.

    A ``remove`` clears the claim; ``pause``/``disable`` leave it but change the
    project. All three can land while a rebase or a gate is running, so this is
    a FRESH read under the file lock — never the tick's older snapshot.

    A removal that landed while this PR held the claim does not clear it (see
    :func:`remove_from_queue`): the mark is the cancellation here, so the
    still-running processing stops at the next checkpoint and settles the claim
    instead of carrying on as if nothing had happened.
    """
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        if not (flight
                and int(flight.get("pr", 0)) == int(entry.get("pr", 0))):
            return "removed"
        if flight.get(CANCEL_KEY):
            return "removed"
        if ps.get("paused"):
            return "paused"
        if cfg is not None and not effective_enabled(cfg, ps):
            return "disabled"
        return None


def _stop_cancelled(state_path, project, entry, reason):
    """Stop a cancelled claim: drop on remove, keep the entry on pause/disable."""
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        if (flight
                and int(flight.get("pr", 0)) == int(entry.get("pr", 0))):
            ps["in_flight"] = None
            if (reason != "removed"
                    and _find_entry(ps["queue"], entry.get("pr")) is None):
                ps["queue"].insert(0, _entry_without_flight(entry))
        save_state(doc, state_path)
    return {"pr": entry.get("pr"), "result": reason}


def process_entry(project, cfg, entry, *, doc=None, state_path=None,
                  root=None, git_runner=None, gh_runner=None,
                  handback=None, log=None, pre_gated=False):
    """Process one claimed PR entry. Returns a small result dict.

    ``pre_gated`` is set by the batch path after the combined tree already ran
    the union of every member's gates: the per-PR rebase/push/CI/merge below
    still runs, only the local gate legs are skipped.
    """
    doc = doc if doc is not None else load_state(state_path)
    ps = _project_state(doc, project)
    git_runner = git_runner or _default_runner
    gh_runner = gh_runner or _default_runner
    handback = handback or default_handback
    log = log or (lambda *a, **k: None)

    base = expected_base(cfg, git_runner) or "main"
    info = pr_view_settled(cfg["repo"], entry["pr"], runner=gh_runner)
    if info is None:
        # A GitHub read that could not be answered is NOT a verdict and
        # NOT an attempt (t_9e80430b: during an internet outage this path
        # was `_retry_or_drop`, which spent MAX_ERROR_ATTEMPTS ticks a
        # few minutes apart and then DROPPED the entry from the ledger —
        # entries vanished while GitHub was simply unreachable). The PR
        # keeps its FIFO slot, `attempts` stays unspent, and the next
        # tick asks again.
        _release_to_head(state_path, project, entry)
        log(f"merge-queue {project}: PR #{entry['pr']} gh pr view could "
            "not be read (network or gh) — not a verdict; the entry "
            "stays queued, no attempt spent", "WARN")
        return {"pr": entry["pr"], "result": "read-failed",
                "error": "gh pr view failed"}
    if info.get("headRefName"):
        entry["branch"] = info["headRefName"]
    state = str(info.get("state", "")).upper()
    if state in ("MERGED", "CLOSED"):
        # Terminal BEFORE any work is attempted: a merged PR's branch is deleted
        # on merge, so anything past here rebases a ref that no longer exists and
        # can spend the whole gate budget on a commit already on main.  The tell
        # is the PR's state, not that git error.
        result = "already-" + state.lower()
        _finish(doc, project, state_path, ps, result, entry,
                sha=info.get("headRefOid"), log=log)
        return {"pr": entry["pr"], "result": result}
    reason = refusal_reason(info, base)
    if reason:
        # Terminal: a fork or wrong-base PR is not transient, so retrying (and
        # auto-enqueue re-adding it) can never make it mergeable here.
        log(f"merge-queue {project}: PR #{entry['pr']} refused: {reason}",
            "WARN")
        return _refuse_entry(doc, state_path, project, entry, reason, cfg,
                             gh_runner, log=log)
    required = _required_for_info(cfg, base, info, git_runner, gh_runner)
    if not _pr_ready(info, required_checks=required):
        if _mergeable_unknown(info):
            # Not decided yet is NOT not-ready: keep the head slot so the next
            # tick looks again instead of parking it in a wait list.
            _release_to_head(state_path, project, entry)
            log(f"merge-queue {project}: PR #{entry['pr']} mergeable UNKNOWN "
                f"after {MERGEABLE_POLL_ATTEMPTS} polls; left at the head of "
                "the queue", "WARN")
            return {"pr": entry["pr"], "result": "mergeable-unknown"}
        # Not green yet: leave it at the head of the queue, no handback.
        _requeue_waiting(state_path, project, entry)
        _record_waiting_reason(state_path, project, entry.get("pr"), info,
                               required_checks=required)
        log(f"merge-queue {project}: PR #{entry['pr']} checks not green; "
            "moved to the wait list", "INFO")
        return {"pr": entry["pr"], "result": "waiting"}

    cancel = _cancel_reason(state_path, project, entry, cfg)
    if cancel:
        return _stop_cancelled(state_path, project, entry, cancel)

    _update_flight(state_path, project, entry["pr"], stage="rebasing",
                   branch=entry.get("branch"))
    try:
        worktree = ensure_worktree(cfg, root=root, git_runner=git_runner,
                                   base=base)
    except Exception as exc:
        return _retry_or_drop(doc, state_path, project, entry, str(exc))

    err = _prepare_head(worktree, info, git_runner)
    if err:
        return _retry_or_drop(doc, state_path, project, entry, err)

    ok, conflicted, output = _rebase_onto(worktree, base, git_runner)
    if not ok:
        names = ", ".join(conflicted) if conflicted else "(files not reported)"
        body = (f"Merge queue: rebase onto origin/{base} conflicted.\n\n"
                f"Conflicted files: {names}\n\n"
                f"{resolve_instructions(info.get('headRefName'), base)}\n"
                f"{output}")
        _finish(doc, project, state_path, ps, "conflict", entry,
                conflicted=conflicted, log=log)
        _handback(entry, cfg, body, handback, gh_runner, log=log,
                  reason="rebase conflict", state_path=state_path,
                  project=project)
        log(f"merge-queue {project}: PR #{entry['pr']} conflict in {names}",
            "WARN")
        return {"pr": entry["pr"], "result": "conflict",
                "conflicted": conflicted}

    cancel = _cancel_reason(state_path, project, entry, cfg)
    if cancel:
        return _stop_cancelled(state_path, project, entry, cancel)

    gates = ([] if pre_gated
             else _resolve_gates(cfg, worktree, git_runner, base=base,
                                 log=log))
    _update_flight(state_path, project, entry["pr"],
                   stage="gating" if gates else "merging")
    timeout_s = int(cfg.get("timeout_s") or DEFAULT_GATE_TIMEOUT_S)
    overlap = _overlap_ci_enabled(cfg)
    pushed_sha = ""
    pushed_at = None
    overlap_watch = None
    if overlap:
        # Push the rebased head FIRST so GitHub CI runs on the exact SHA the
        # local gate is judging.  Same lease-pinned force-push and same head
        # re-read as the sequential order used after the gate; both answering
        # green for this SHA is still required, and `_settle_pushed_head` below
        # remains the only merge authority.
        err = _push_branch(worktree, info, git_runner)
        if err:
            return _retry_or_drop(doc, state_path, project, entry, err)
        sha = _git(["rev-parse", "HEAD"], worktree, git_runner)
        pushed_sha = (sha.stdout or "").strip() if sha is not None else ""
        if not pushed_sha:
            return _retry_or_drop(doc, state_path, project, entry,
                                  "could not read the pushed head SHA")
        pushed_at = _now_iso()
        overlap_watch = _OverlapCiWatch(
            cfg, entry["pr"], pushed_sha, required, gh_runner=gh_runner)

    def _gate_cancel_check():
        # The ledger answer comes first, exactly as before: remove/pause/disable
        # must keep winning over a CI red.
        reason = _cancel_reason(state_path, project, entry, cfg)
        if reason or overlap_watch is None:
            return reason
        return overlap_watch.check()

    for command in gates:
        overlap_note = (f" (overlapping CI on {pushed_sha[:12]})"
                        if pushed_sha else "")
        # Name the leg BEFORE it runs. It can hold the whole queue for its
        # entire budget, and until now the first line the log ever got about it
        # was the verdict at the far end — the measured 65 minutes of silence
        # was exactly one such leg (t_8c461597).
        log(f"merge-queue {project}: PR #{entry['pr']} gate start{overlap_note}: "
            f"{command} (budget {timeout_s}s)", "INFO")
        # One gate leg can hold the entire DEFAULT_GATE_TIMEOUT_S budget, so the
        # stream is heartbeated from around the call, not after it: the wrapper
        # starts the heartbeat immediately before the leg and stops it in a
        # finally immediately after (see _GateLiveness).  The `with` closes
        # BEFORE the verdict branch below, so a heartbeat can never outlive the
        # leg it reports on — including the timeout path that requeues.
        # The only cancellation source a RUNNING leg can reach. The checkpoint
        # above and the one after this loop are both unreachable while
        # `communicate()` is blocked inside this call — that gap is how a gate
        # ran a full suite for a PR merged 32 minutes earlier (t_6c3ae143) — so
        # the predicate is handed IN and polled from beside the leg.  Same
        # function, same arguments as the checkpoints: a mid-leg answer cannot
        # disagree with the one the leg was started on.
        # The leg's pgid goes into the ledger the moment Popen returns it, and
        # is removed in the finally.  A daemon restart kills the daemon but not
        # this session (start_new_session=True), so the ledger is the only way
        # the next tick can find and kill the orphan before re-gating
        # (t_593c32a4).  Cleared on every way out of the leg, so a finished
        # gate can never leave a recycled pgid behind for recovery to signal.
        gate_pgids = []
        #: The leg's raw archival window, cut inside `_run_gate`. One leg at a
        #: time, so a fresh list per command: a sink that outlived its leg would
        #: let a later red be evidenced with an earlier leg's output.
        raw_tails = []

        def _record_gate_pgid(pid):
            gate_pgids.append(int(pid))
            _update_flight(state_path, project, entry["pr"],
                           pgid=int(pid), gate=command)

        try:
            with _GateLiveness(project, entry["pr"], command):
                verdict, output = _run_gate(
                    command, worktree, timeout_s,
                    cancel_check=_gate_cancel_check,
                    on_start=_record_gate_pgid,
                    raw_tail_sink=raw_tails.append,
                    lifecycle_file=gate_lifecycle_file(project))
        finally:
            if gate_pgids:
                try:
                    _update_flight(state_path, project, entry["pr"],
                                   pgid=None)
                except Exception:
                    pass
        if verdict != "cancelled":
            # A removal that landed while this leg ran now DEFERS instead of
            # clearing the claim (see remove_from_queue), so the mark — not a
            # missing claim — is the tell.  A leg that answered before the
            # watcher's poll boundary must not stamp that answer against a PR
            # the operator took out of the queue (t_7cf67395).
            reason = _cancel_reason(state_path, project, entry, cfg)
            if reason:
                if verdict != "pass":
                    log(f"merge-queue {project}: PR #{entry['pr']} verdict "
                        f"'{verdict}' dropped: the claim was removed while "
                        "it ran", "WARN")
                return _stop_cancelled(state_path, project, entry, reason)
        if verdict == "cancelled":
            if overlap_watch is not None and overlap_watch.red:
                # CI rejected the pushed head while the local gate was still
                # running.  The gate was stopped through the same path a
                # removed claim takes (#749); the verdict is CI's, so hand the
                # card back exactly as the post-gate red-CI path does and do
                # not spend the rest of the budget waiting for the gate.
                body = (
                    f"Merge queue: CI is red on the pushed head "
                    f"{pushed_sha[:12]}.\n\n"
                    "The local gate was still running when GitHub reported the "
                    "PR's own checks red on that head, so it was cancelled. "
                    "The repository's checks are a real verdict on this code.\n\n"
                    f"{resolve_instructions(entry.get('branch'), base)}\n")
                _finish(None, project, state_path, None, "red-ci", entry,
                        head_sha=pushed_sha, log=log)
                _record_red_drop(state_path, project, entry, pushed_sha,
                                 log=log)
                _handback(entry, cfg, body, handback, gh_runner, log=log,
                          reason="CI red", state_path=state_path,
                          project=project)
                log(f"merge-queue {project}: PR #{entry['pr']} CI red on "
                    f"pushed head {pushed_sha[:12]}; local gate cancelled",
                    "WARN")
                return {"pr": entry["pr"], "result": "red-ci",
                        "head_sha": pushed_sha}
            # The entry left the queue while the leg ran. Resolve it through the
            # same `_stop_cancelled` a checkpoint uses — drop on `removed`,
            # requeue on `paused`/`disabled` — and stop there.  Not a `red-gate`,
            # and no handback: the leg was not allowed to answer, there is
            # nothing to report about the code, and the PR may be merged already.
            reason = (_cancel_reason(state_path, project, entry, cfg)
                      or "removed")
            return _stop_cancelled(state_path, project, entry, reason)
        if verdict == "timeout":
            # Out of budget is NOT out of green.  The gate never answered, so
            # nothing here is a verdict about the PR's code: the entry goes
            # back to the wait list (non-terminal) instead of being dropped,
            # and the handback must not send the author off to fix code.
            #
            # ORDER MATTERS: `_requeue_waiting` only re-appends while this PR
            # still holds the claim, and `_finish` clears `in_flight` — running
            # `_finish` first is precisely how a timeout used to drop the PR.
            _update_flight(state_path, project, entry["pr"], stage="timeout")
            _requeue_waiting(state_path, project, entry)
            # `last` is written after the requeue, so the entry is safely back
            # in the wait list before anything records an outcome.  The row
            # renders `waiting` (see _OUTCOME_STATES), never `resolve`.
            _finish(doc, project, state_path, ps, "gate-timeout", entry,
                    gate=command, timeout_s=timeout_s, log=log)
            body = (
                f"Merge queue: the gate ran out of its time budget.\n\n"
                f"Gate: {command}\n"
                f"Budget: {timeout_s}s (exceeded)\n\n"
                "This is NOT a test failure. Nothing in this PR was shown to "
                "be broken — the queue simply did not get an answer from the "
                "gate before its budget was spent, and a gate that never "
                "finished cannot say whether the code is good.\n\n"
                f"The PR stays in the merge queue (back in the wait list) and "
                "the queue will look again on a later tick. No action is "
                "needed from you; do not rebase or 'fix the gate' because of "
                "this comment.\n"
                f"{output}")
            _handback(entry, cfg, body, handback, gh_runner, log=log,
                      create=False, state_path=state_path, project=project)
            log(f"merge-queue {project}: PR #{entry['pr']} gate timed out "
                f"after {timeout_s}s: {command} (not a test failure)", "WARN")
            return {"pr": entry["pr"], "result": "gate-timeout",
                    "gate": command, "timeout_s": timeout_s}
        if verdict != "pass":
            # `attempts` counts retries ALREADY SPENT (0 on a first pass), so the
            # handback reports the 1-based attempt the reader expects to see.
            attempt = int(entry.get("attempts") or 0) + 1
            # Archive BEFORE anything else can drop this verdict. The handback
            # below is a comment on a PR and a card body — neither is durable
            # evidence (comments get deleted, a fix card is rewritten by its own
            # worker), and the daemon log line used to carry nothing but the
            # command. #1074's 00:45Z leg is the case: red in the daemon, green
            # from the reviewer's shell on the same head two hours later, with
            # nothing written down either way to say which was true.
            #
            # What gets archived is the leg's RAW window from `_run_gate`, not
            # the handback digest; when a runner kept no raw window, the digest
            # is archived instead and labelled as such rather than being
            # silently upgraded to "stdout+stderr".
            raw = raw_tails[-1] if raw_tails else None
            evidence = _persist_gate_tail(
                output if raw is None else raw, project=project,
                pr=entry["pr"], gate=command, attempt=attempt, root=root,
                log=log,
                source=REPORT_TAIL_SOURCE if raw is None else RAW_TAIL_SOURCE)
            # Evidence first, boilerplate last: `output` leads with the verbatim
            # failure lines, so the comment names the broken test above the
            # resolve script instead of below six lines of it.
            body = (f"Merge queue: gate failed after rebasing onto "
                    f"origin/{base}.\n\n"
                    f"Gate: {command}\n"
                    f"Attempt: {attempt}\n\n"
                    f"{output}\n\n"
                    f"{resolve_instructions(info.get('headRefName'), base)}\n")
            _finish(doc, project, state_path, ps, "red-gate", entry,
                    gate=command, head_sha=pushed_sha or info.get("headRefOid"),
                    log=log)
            _handback(entry, cfg, body, handback, gh_runner, log=log,
                      reason="gate failed", state_path=state_path,
                      project=project)
            log(_red_gate_log(project, entry["pr"], command,
                              output if raw is None else raw, evidence,
                              source=(REPORT_TAIL_SOURCE if raw is None
                                      else RAW_TAIL_SOURCE)),
                "WARN")
            return {"pr": entry["pr"], "result": "red-gate",
                    "gate": command, "gate_log": evidence}

    # A remove/pause/disable that landed while the gates ran wins before the
    # force-push. The claim is re-read under the file lock, never from our
    # tick-start snapshot.
    cancel = _cancel_reason(state_path, project, entry, cfg)
    if cancel:
        return _stop_cancelled(state_path, project, entry, cancel)

    if not overlap:
        _update_flight(state_path, project, entry["pr"], stage="merging")
        err = _push_branch(worktree, info, git_runner)
        if err:
            return _retry_or_drop(doc, state_path, project, entry, err)

        sha = _git(["rev-parse", "HEAD"], worktree, git_runner)
        pushed_sha = (sha.stdout or "").strip() if sha is not None else ""
        if not pushed_sha:
            return _retry_or_drop(doc, state_path, project, entry,
                                  "could not read the pushed head SHA")
        pushed_at = None

    head_sha = pushed_sha

    # The force-push moved the head, so the pre-push readiness answer is stale:
    # re-read the PR itself and merge only this exact SHA while it is green.
    # The head GitHub reported BEFORE the push goes along too: for a few seconds
    # after a push `gh pr view` still answers THAT sha, and reading it as "a
    # worker pushed over us" is what released finished gates (#742, #761).
    after = pr_view_settled(cfg["repo"], entry["pr"], runner=gh_runner)
    cancel = _cancel_reason(state_path, project, entry, cfg)
    if cancel:
        return _stop_cancelled(state_path, project, entry, cancel)
    return _settle_pushed_head(
        project, cfg, entry, after, head_sha, base=base,
        state_path=state_path, cwd=worktree, git_runner=git_runner,
        gh_runner=gh_runner, handback=handback, log=log,
        ci_since=pushed_at,
        pre_push_sha=str(info.get("headRefOid") or ""))


def _requeue_waiting(state_path, project, entry):
    """Move a not-yet-green entry to the wait list, on a fresh ledger read.

    It leaves the head slot instead of being reinserted at position 0, so the
    later FIFO entries can proceed while this PR waits for its checks.
    """
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        if flight and int(flight.get("pr", 0)) == int(entry.get("pr", 0)):
            ps["in_flight"] = None
            if (_find_entry(ps["queue"], entry.get("pr")) is None
                    and _find_entry(ps["waiting"], entry.get("pr")) is None):
                # The claim dies with this write: its stage, its pushed SHA and
                # its CI budget belong to an attempt that is over (F3).
                ps["waiting"].append(_entry_without_flight(entry))
        save_state(doc, state_path)


def _release_to_head(state_path, project, entry):
    """Give a claim back at the HEAD of the FIFO, not in the wait list.

    Used when the PR's readiness is simply not decided yet (GitHub answered
    ``mergeable: UNKNOWN`` even after the bounded re-poll): parking it in
    ``waiting`` is what used to strand it, so it must keep its head slot.
    """
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        if flight and int(flight.get("pr", 0)) == int(entry.get("pr", 0)):
            ps["in_flight"] = None
            if (_find_entry(ps["queue"], entry.get("pr")) is None
                    and _find_entry(ps["waiting"], entry.get("pr")) is None):
                ps["queue"].insert(0, _entry_without_flight(entry))
        save_state(doc, state_path)


# ── stale-base auto-refresh ───────────────────────────────────────────────
#
# A red PR in the wait list was red AT THE MOMENT ITS CI RAN, and nothing ever
# looked again: PRs sat 9-18 h red because main itself was broken, or because
# one flaky leg happened to fail on their run. Neither is the PR's fault, and
# the wait list was strictly passive about it. ``gh pr update-branch`` moves the
# PR's branch onto the current base, which re-triggers CI on a base that may
# since have been fixed.
#
# The bound IS the design: at most ONE update per (PR, base sha). The sha is
# recorded on the entry the moment gh ANSWERS — updated, already current,
# conflicted, or a gh error — so the next tick reads the same sha and does
# nothing. Without that record a red PR would re-update every tick and keep CI
# busy forever. A gh that could not run at all (no runner installed, the
# process would not start) answered nothing, so it records the error and keeps
# the sha: a local fault must not write off the base for the PR.

def _remote_base_sha(repo, base, git_runner=None):
    """The CURRENT sha of ``refs/heads/<base>`` on origin, or None.

    ``ls-remote`` rather than ``git rev-parse origin/<base>`` on purpose: this
    drain does not fetch, and the case it exists for is a queue that is IDLE —
    nothing fetches then, so the local remote-tracking ref never moves and a
    stale base would never be noticed. One bounded network read, taken only
    when a red waiting entry actually needs the answer.
    """
    runner = git_runner or _default_runner
    try:
        proc = _git(["ls-remote", "--", "origin", f"refs/heads/{base}"],
                    repo, runner)
    except Exception:
        return None
    if proc is None or proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if fields and fields[0].strip():
            return fields[0].strip().lower()
    return None


def _red_on_stale_base(entry, info):
    """True when a waiting entry's checks are red AND a refresh is
    still allowed for it.

    A CANCELLED run no longer qualifies (t_2de75d30): the successor run a
    cancel-in-progress push schedules IS the answer that will arrive, so a
    cancelled-only rollup is a re-wait, not a refresh. Grading it red and
    refreshing was the loop that handed a PR back ~60 s after its own
    update-branch. A FAILED row left from a superseded head is filtered
    before it reaches here, by the drain's current-head confirmation.
    No ``required``
    answer is needed: an empty rollup reads as green or pending, never red, so
    this cannot be flipped by branch protection.  A PR that is not open, a
    draft, or a refresh that already conflicted (card 2 hands that one back) is
    left strictly alone.
    """
    if bool(entry.get("update_conflict")):
        return False
    if str(info.get("state", "")).upper() != "OPEN" or info.get("isDraft"):
        return False
    return _checks_verdict(info) == "red"


def _update_branch(repo, pr, gh_runner):
    """ONE ``gh pr update-branch <pr>``.

    Returns ``(ok, conflict, output, answered)``. ``answered`` is False only
    when ``gh`` never got to reply — no runner installed, or the process could
    not be started at all. That is a LOCAL fault rather than a verdict on this
    base, and the caller must not count it as an attempt; a non-zero exit with
    a message from GitHub IS an answer.

    Never retries — the caller decides what a conflict means.
    """
    try:
        proc = _gh(["pr", "update-branch", str(pr)], repo, gh_runner)
    except Exception as exc:
        return False, False, f"gh pr update-branch raised {exc!r}", False
    if proc is None:
        return False, False, "gh pr update-branch: gh not runnable", False
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return False, "conflict" in output.lower(), output, True
    return True, False, output, True


def _stamp_waiting(state_path, project, patches):
    """Write ``patches`` (pr -> fields) onto the entries still in the wait list.

    Shared by the refresh and the hand-back, which both stamp bookkeeping after
    a pass of network calls. It reads the ledger FRESH under the file lock and
    skips any PR that has since left ``waiting`` — a CLI ``add`` during the
    ``gh`` call moves the entry, and its history belongs wherever it landed.
    """
    if not patches:
        return
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        for entry in ps.get("waiting") or []:
            if not isinstance(entry, dict):
                continue
            pr = entry.get("pr")
            if pr is None:
                continue
            try:
                pr = int(pr)
            except (TypeError, ValueError):
                continue
            if pr in patches:
                entry.update(patches[pr])
        save_state(doc, state_path)


def _refresh_stale_red(project, cfg, base, entries, *, state_path,
                       git_runner=None, gh_runner=None, log=None,
                       base_sha=None):
    """Update red wait-listed PRs onto the current base, once per base sha.

    Returns the PR numbers this pass wrote a patch for. Only entries that are
    still in this project's wait list are written back — a CLI ``add`` during
    the ``gh`` call moves the entry out, and a moved entry's bookkeeping
    belongs to wherever it landed.

    ``base_sha`` lets the caller hand down the sha it already probed (the
    wait-list drain needs the same answer to decide the hand-back, and two
    ``ls-remote`` calls per tick for one wait list would be silly). Left None it
    probes for itself, so every other caller keeps its own behaviour.

    An entry whose ``gh`` never got to answer (no runner installed, the process
    could not start) gets ONLY ``last_update_error``: no base sha, so the next
    tick asks again. A local fault is not an attempt at this base.
    """
    log = log or (lambda *a, **k: None)
    # The daemon calls this with NO runners (``check_merge_queue`` injects
    # none), exactly like ``process_entry`` and ``_resume_ci_pending``: default
    # them here, at the seam that uses them, never inside ``_gh``/``_git``.
    # Every gh/git call below — ``pr_view``, the base probe, ``update-branch``,
    # the hand-back comment — inherits from these two lines.
    git_runner = git_runner or _default_runner
    gh_runner = gh_runner or _default_runner
    candidates = [entry for entry in entries
                  if isinstance(entry, dict) and entry.get("pr") is not None]
    if not candidates:
        return []
    sha = base_sha or _remote_base_sha(cfg["repo"], base, git_runner)
    if not sha:
        # Base unknown: doing nothing is the read-only answer, and the next
        # tick asks again — no attempt was made, so nothing is recorded.
        return []
    patches = {}
    for entry in candidates:
        if str(entry.get("refreshed_main_sha") or "") == sha:
            # Already refreshed onto exactly this base: the bound.
            continue
        pr = int(str(entry["pr"]))
        ok, conflict, output, answered = _update_branch(cfg["repo"], pr,
                                                        gh_runner)
        head = sha[:12]
        if not answered:
            # gh never got to answer — not installed, not runnable, or the call
            # raised (the None-runner crash the daemon hit every tick). That is
            # a LOCAL fault, not a verdict on this base, so the sha stays
            # unrecorded and the next tick tries again. Recording it here would
            # burn the whole base on one transient local error and the PR would
            # sit red forever, which is the trap this refresh exists to open.
            patch = {"last_update_error": _tail(output, 3) or "gh not runnable"}
            log(f"merge-queue {project}: PR #{pr} update-branch could not run "
                f"on main {head}: {patch['last_update_error']}", "WARNING")
            patches[pr] = patch
            continue
        patch = {"refreshed_main_sha": sha, "refreshed_at": _now_iso()}
        if ok:
            verb = ("branch already onto main"
                    if "already up to date" in output.lower()
                    else "updated branch onto main")
            log(f"merge-queue {project}: PR #{pr} red on stale base; "
                f"{verb} {head}", "INFO")
        elif conflict:
            patch["update_conflict"] = True
            log(f"merge-queue {project}: PR #{pr} update-branch conflicted "
                f"onto main {head}; left in the wait list for handback: "
                f"{_tail(output, 3)}", "WARNING")
        else:
            patch["last_update_error"] = _tail(output, 3) or "gh failed"
            log(f"merge-queue {project}: PR #{pr} update-branch failed on "
                f"main {head}: {patch['last_update_error']}", "WARNING")
        patches[pr] = patch
    _stamp_waiting(state_path, project, patches)
    return sorted(patches)


# ── wait-list hand-back: red for its OWN reasons ────────────────────────────
#
# The refresh above gives a red wait-listed PR one free re-run on the current
# base. When that is spent there is nothing left the queue can do by itself:
# either `update-branch` refused to move the branch at all (a conflict, which is
# never retried) or CI came back red AGAIN on the current base, which is a
# verdict on this PR's code. The wait list used to sit on those silently as
# well — the author only found out by opening the PR, which is how a card sat
# untouched for a day while its PR waited on nobody.
#
# The hand-back reuses the gating path's `_handback` (a PR comment naming what
# is red + a board handback to the card and its assignee) and the entry STAYS in
# the wait list: it is not dropped, and once its checks go green the drain
# returns it to the FIFO exactly as before.
#
# The bound is structural again — at most ONE hand-back per (PR, base sha),
# recorded on the entry as `handed_back_main_sha` — so a PR that stays red can
# not re-comment every tick. A newer base sha re-arms it, which is the intent:
# the earlier hand-back asked the author to fix a red that was partly about the
# base it was tried against.

#: How many failing check names the hand-back lists before it counts the rest.
MAX_HANDBACK_CHECK_NAMES = 8


def _waiting_own_red(entry, info, *, head_red_confirmed=True):
    """True when a wait-listed PR is red in a way only its author can clear.

    Two shapes: the checks read red ON THE CURRENT HEAD
    (``head_red_confirmed`` — the drain's :func:`_head_check_run_state`
    read answered "red", or could not be answered, in which case the
    caller keeps its fail-closed red), or the base update conflicted (a
    hard wall whatever CI says — the PR cannot land however green it is).
    A CANCELLED run belongs to neither shape any more (t_2de75d30): a
    run the refresh's own push cancelled is a re-wait for the successor,
    never a hand-back reason. A
    closed, merged or draft PR is left strictly alone: the queue has no claim on
    it and a comment there is noise.
    """
    if str(info.get("state", "")).upper() != "OPEN" or info.get("isDraft"):
        return False
    if bool(entry.get("update_conflict")):
        return True
    return _checks_verdict(info) == "red" and head_red_confirmed


def _own_red_reason(entry, base_sha):
    """``"conflict"``, ``"red-after-refresh"`` or None — why to hand it back.

    ``base_sha`` is the CURRENT sha of the base branch. Only an entry already
    refreshed onto THAT sha is handed back: if the base moved since, the red
    verdict is stale and card 1 still has an update to make, so this answers
    None and the caller routes the entry to the refresh instead. That exclusion
    is what stops the queue from blaming an author for a base that has since
    been fixed, and it is why the sha is probed once and shared by both passes.
    """
    if not base_sha:
        return None
    if str(entry.get("handed_back_main_sha") or "") == base_sha:
        return None                             # the bound: once per base sha
    if bool(entry.get("update_conflict")):
        return "conflict"
    if str(entry.get("refreshed_main_sha") or "") == base_sha:
        return "red-after-refresh"
    return None


def _failing_check_names(info, cap=MAX_HANDBACK_CHECK_NAMES):
    """The names of the checks the rollup says failed, in rollup order.

    ``name`` for a CheckRun, ``context`` for a StatusContext; a failing entry
    that reports neither still counts as ``?`` so the list can never understate
    how many checks are red. An empty answer means the rollup named nothing —
    callers must not turn that into "nothing failed".
    """
    names = []
    for item in (info or {}).get("statusCheckRollup") or []:
        if _truthy_check(item) is not False:
            continue
        if isinstance(item, dict):
            names.append(str(item.get("name") or item.get("context") or "?"))
        else:
            names.append("?")
    if len(names) <= cap:
        return names
    return names[:cap] + [f"(+{len(names) - cap} more)"]


def _cancelled_check_names(info, cap=MAX_HANDBACK_CHECK_NAMES):
    """The names of the rollup's CANCELLED runs (empty when none).

    A cancelled row is no longer graded red (see :func:`_check_outcome`);
    these are the names that make a pending rollup a *waiting for the
    successor on the current head* one rather than an ordinary
    ``checks-pending``, and they are what the waiting reason renders.
    """
    names = []
    for item in (info or {}).get("statusCheckRollup") or []:
        if _check_outcome(item) != "cancelled":
            continue
        if isinstance(item, dict):
            names.append(str(item.get("name") or item.get("context") or "?"))
        else:
            names.append("?")
    return names[:cap]


def _card_from_branch(branch):
    """The card id a PR branch name names, or None.

    The queue's own convention is that a PR branch IS the card branch
    ``wt/<card>`` (see :func:`resolve_instructions`, which tells the worker to
    push back to exactly that ref), so ``wt/t_1a2b3c`` hands back to
    ``t_1a2b3c``. A manually enqueued PR has no card on its entry and this is
    the only way to find whose work it is.
    """
    name = str(branch or "").strip()
    if not name.startswith("wt/"):
        return None
    return name[len("wt/"):] or None


def _board_card(cfg, card, kanban_db=None):
    """``(card, assignee)`` for ``card`` proven on the project's board.

    The same read-only board seam :func:`_discover_ready_cards` uses — the
    daemon never opens a board any other way. No board configured, no hermes, an
    unknown board, no such card or any error at all answers ``(None, None)``,
    which leaves the caller with a comment-only hand-back rather than a guess.
    """
    board = (cfg or {}).get("board")
    if not board or not card:
        return None, None
    try:
        from . import autodown, board_pin
        kb = kanban_db or autodown._load_kanban_db_or_default()
        if kb is None:
            return None, None
        boards, multi = autodown._enum_board_names(kb, registered_only=True)
        label = str(board)
        if label not in [b if b else "default" for b in boards]:
            return None, None
        with board_pin.open_board_ro(kb, label, multi=multi) as conn:
            row = conn.execute(
                "SELECT id, assignee FROM tasks WHERE id = ?",
                (str(card),)).fetchone()
    except Exception:
        return None, None
    if row is None:
        return None, None
    return str(row["id"]), (row["assignee"] or None)


def _handback_target(entry, cfg, branch=None):
    """``(card, assignee)`` this wait-list hand-back should reach.

    The entry's own card when it has one — that is how the entry was enqueued.
    Without one, the branch name is the card and the board fills in the
    assignee, so the reassign still has a target. A card that cannot be proved
    on the board is still passed through: the PR comment lands either way, and
    a board comment for a card that turns out not to exist fails harmlessly.
    """
    if entry.get("card"):
        return entry["card"], entry.get("assignee")
    derived = _card_from_branch(branch or entry.get("branch"))
    if not derived:
        return None, entry.get("assignee")
    found, assignee = _board_card(cfg, derived)
    return (found or derived), (assignee or entry.get("assignee"))


def _own_red_body(base, base_sha, reason, branch, checks, entry, card):
    """The hand-back text: what is red, what was already tried, how to fix it.

    Evidence first like the other handbacks: the failing checks lead, the
    resolve step for the PR's own branch follows, and the boilerplate about the
    wait list is last so a reader sees the verdict before the queue's housekeeping.
    """
    if reason == "conflict":
        lead = "Merge queue: this branch cannot be moved onto the current base."
        why = (f"`gh pr update-branch` refused to rebase it onto `{base}` "
               f"{base_sha[:12]} because of a conflict, and the queue does not "
               f"retry a conflict. The branch has to be rebased by hand.")
    else:
        lead = "Merge queue: the checks are red on the current base."
        why = (f"The queue already moved this PR onto `{base}` {base_sha[:12]} "
               f"and its checks are red again on that base, so this is a "
               f"verdict on the PR — not on a base that was broken at the time "
               f"and has since been fixed.")
    failed = ", ".join(checks) if checks else "(gh reported no failing check names)"
    body = (f"{lead}\n\n"
            f"Failing check(s): {failed}\n\n"
            f"{why}\n")
    if entry.get("last_update_error"):
        body += f"\nThe queue's own update attempt also failed: {entry['last_update_error']}\n"
    body += ("\n"
             f"{resolve_instructions(branch, base)}\n"
             f"It stays in the merge queue's wait list{' (card ' + card + ')' if card else ''}: "
             "the queue keeps looking every tick and returns it to the FIFO "
             "when its checks go green.\n")
    return body


def _waiting_capacity_tries(entry, head_sha):
    """Re-runs a WAIT entry has spent on a capacity kill at ``head_sha``.

    The count is keyed to the head, not to the waiting episode: a
    refresh (or any author push) moves the head and re-arms the budget,
    exactly as a fresh claim does on the pushed-head path.
    """
    if str(entry.get("capacity_rerun_sha") or "") != str(head_sha or ""):
        return 0
    try:
        return int(entry.get(CAPACITY_RERUN_KEY) or 0)
    except (TypeError, ValueError):
        return 0


def _hand_back_own_red(project, cfg, base, candidates, *, state_path, base_sha,
                       gh_runner=None, handback=None, log=None):
    """Comment on the PR and hand the card back; keep the entry waiting.

    ``candidates`` is ``[(entry, info, reason)]`` from :func:`_drain_waiting`.
    Returns the PR numbers handed back. Like :func:`_refresh_stale_red` the
    bookkeeping is written on a FRESH read under the file lock and only onto
    entries still in this project's wait list: a CLI ``add`` during the ``gh``
    call moves the entry, and its history belongs wherever it landed.

    Before blaming an author for a ``red-after-refresh``, the head is put
    to the 1073 capacity probe (t_6c05c81c, PR 1074): that probe used to
    run ONLY for heads the queue itself pushed (``_settle_pushed_head``),
    so a drain-confirmed pure 0-step capacity kill was handed back as an
    author verdict — a fix-card for a runner that never started. A
    proven kill re-runs the victims instead (``CAPACITY_RERUN_MAX_TRIES``
    per head, fail-closed: an unattributable or unreadable red hands
    back unchanged).
    """
    log = log or (lambda *a, **k: None)
    handback = handback or default_handback
    if not candidates:
        return []
    patches = {}
    reruns = {}
    for entry, info, reason in candidates:
        try:
            pr = int(str(entry["pr"]))
        except (TypeError, ValueError, KeyError):
            continue
        head_sha = str(info.get("headRefOid") or "")
        tries = _waiting_capacity_tries(entry, head_sha) if head_sha else 0
        if reason == "red-after-refresh" and head_sha:
            victims = _capacity_kill_job_ids(cfg["repo"], head_sha,
                                             runner=gh_runner)
            if victims and tries >= CAPACITY_RERUN_MAX_TRIES:
                # t_9e80430b: a PURE no-runner red gets NO fix card,
                # however many tries passed. One key-deduped hscc-notify
                # alert, and the entry keeps waiting — the required leg
                # still has to go green, nothing is bypassed.
                _norunner_alert(project, pr, head_sha, log)
                log(f"merge-queue {project}: PR #{pr} no-runner red after "
                    f"{CAPACITY_RERUN_MAX_TRIES} re-run tries — alerted "
                    "once, still waiting, no hand-back", "WARN")
                continue
            if victims:
                if not _capacity_rerun_paced(entry, head_sha):
                    log(f"merge-queue {project}: PR #{pr} no-runner "
                        f"re-run try {tries + 1} held: less than "
                        f"{CAPACITY_RERUN_MIN_GAP_S}s since the last one",
                        "INFO")
                    continue
                _rerun_capacity_kills(project, cfg, entry, victims, None,
                                      gh_runner, log, repo=cfg["repo"])
                reruns[pr] = {CAPACITY_RERUN_KEY: tries + 1,
                              "capacity_rerun_sha": head_sha,
                              CAPACITY_RERUN_AT_KEY: _now_iso()}
                log(f"merge-queue {project}: PR #{pr} wait-list red is a "
                    f"pure 0-step capacity kill ({len(victims)} job(s)); "
                    f"re-ran them, try {tries + 1}/"
                    f"{CAPACITY_RERUN_MAX_TRIES} on head "
                    f"{head_sha[:12]} — no hand-back", "INFO")
                continue
        branch = entry.get("branch") or info.get("headRefName")
        card, assignee = _handback_target(entry, cfg, branch=branch)
        body = _own_red_body(base, base_sha, reason, branch,
                             _failing_check_names(info), entry, card)
        if tries:
            body += (f"\nThe queue already spent {tries}/"
                     f"{CAPACITY_RERUN_MAX_TRIES} capacity re-run tries on "
                     "this head — this red is not a runner problem.\n")
        target = dict(entry)
        target["card"], target["assignee"] = card, assignee
        _handback(target, cfg, body, handback, gh_runner, log=log,
                  reason=("rebase conflict" if reason == "conflict"
                          else "checks red"),
                  state_path=state_path, project=project)
        patches[pr] = {"handed_back_at": _now_iso(),
                       "handed_back_main_sha": base_sha}
        log(f"merge-queue {project}: PR #{pr} handed back to card "
            f"{card or '(none — branch names no card)'}: {reason} on main "
            f"{base_sha[:12]}", "WARN")
    _stamp_waiting(state_path, project, {**patches, **reruns})
    return sorted(patches)


# ── wait-list expiry: the queue eventually gives up ─────────────────────────
#
# Everything above KEEPS the entry: a red PR is refreshed once per base commit,
# handed back once per base commit, and goes on waiting.  Nothing decided when
# the waiting was OVER, so a PR whose author had walked away waited on nobody
# indefinitely — the same passivity that let a broken main (#716) or one flaky
# leg (#738) hold a PR for 9-18 h while the operator guessed which of the two it
# was.
#
# Two exits, both keyed on the PR's STATE and never on whether its branch still
# resolves: a merged PR's branch is deleted on merge, so the ``fatal: bad
# revision`` it provokes reads like a broken ref and is actually "this landed".
# Keying on the branch would misread the good case as a fault.
#
#   merged or closed     out of the queue immediately and SILENTLY: the queue has
#                        no claim on it and a comment there is noise.
#   still open, too old  out with one comment — how long it waited, what was
#                        still red, and the exact command to re-add it — plus a
#                        WARN line for the daemon log.
#
# A GREEN entry is exempt whatever its age: it goes back to the FIFO, because
# releasing a PR that can land now beats dropping one the operator asked for.

def waiting_budget_s(cfg):
    """Seconds an entry may stay in ``project``'s queue at all (default 24 h).

    TOTAL queue time, not a wait-list stay: ``enqueued_at`` is stamped by
    ``add_to_queue`` (and the auto-enqueue writer) and NOTHING re-stamps it
    when an entry round-trips through the wait list and back, so an entry that
    waits, drains green, then goes back to waiting again keeps spending the
    same budget. That is deliberate — a re-stamp on every round would let a
    PR that never gets green sit in the queue indefinitely — and it is what
    the expiry line says out loud ("it entered the queue at ...").
    Pinned by ``test_a_requeued_entry_keeps_its_enqueue_stamp_...``.

    ``waiting_max_age_s`` in the registry's ``merge_queue`` block overrides it,
    so a project with slow CI can wait it out. A value that is not a positive
    number — a typo, ``0``, a ``"24h"`` string, a YAML ``true`` — falls back to
    the default rather than emptying the wait list on one bad registry line.
    """
    raw = (cfg or {}).get(WAITING_MAX_AGE_KEY)
    if raw is None or isinstance(raw, bool):
        return WAITING_MAX_AGE_S
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return WAITING_MAX_AGE_S
    return value if value > 0 else WAITING_MAX_AGE_S


def _age_span(seconds):
    """A wait-list span as one word for a log line or a PR comment."""
    seconds = int(max(0, seconds or 0))
    if seconds >= 3600:
        return f"{seconds // 3600}h"
    if seconds >= 60:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _pr_gone(info):
    """``"merged-elsewhere"`` / ``"closed"`` for a PR the queue no longer owns.

    A squash commit counts as merged even when ``state`` still reads OPEN:
    GitHub has answered OPEN for a PR whose merge commit already exists, and
    landing is landing. Everything else — OPEN, a draft, a view that could not be
    read — answers None: the queue keeps its claim, and a read that failed is
    simply asked again on the next tick.
    """
    state = str((info or {}).get("state") or "").upper()
    commit = (info or {}).get("mergeCommit")
    if state == "MERGED" or (isinstance(commit, dict) and commit.get("oid")):
        return "merged-elsewhere"
    if state == "CLOSED":
        return "closed"
    return None


def _waiting_expired(age_s, budget_s):
    """True when a wait-list entry has outlived ``budget_s``.

    A None age — no ``enqueued_at``, or one this ledger cannot parse — is NEVER
    expired: dropping a PR because the bookkeeping lost a timestamp turns a
    bookkeeping bug into lost work.
    """
    return age_s is not None and age_s > budget_s


def _expiry_body(project, pr, base, info, entry, age_s, budget_s):
    """What the queue says on a PR it gave up on: the wait, and the way back in.

    Same shape as the hand-back body — the fact first, the queue's own effort
    next, the action last — but the action here is one command, not a rebase.

    A DRAFT gets its own story (AUDIT-merge-queue F2): the ordinary one below
    asserts "its checks never went green" and prescribes a re-add, and both are
    false for a draft — ``_pr_ready`` refuses drafts, so a draft's checks are
    never scheduled and a re-added draft re-enters the wait list only to
    re-expire on the same budget.
    """
    if info.get("isDraft"):
        return (
            f"Merge queue: dropped from the merge queue after "
            f"{_age_span(age_s)} waiting.\n\n"
            f"This PR is a DRAFT — the queue does not gate or land a draft, "
            f"so this entry was never waited on for a check result. It "
            f"entered the queue at {entry.get('enqueued_at')} and outlived "
            f"this project's {_age_span(budget_s)} wait-list budget. It is "
            f"OUT of the queue now: the queue will not re-add it and will "
            f"not gate it.\n\n"
            "Nothing here says the code is wrong. A reviewer readies a PR, "
            "the queue never does — once this one is out of draft it can be "
            "queued again; re-adding it as a draft would just re-enter the "
            "wait list and re-expire on the same budget.\n")
    checks = _failing_check_names(info)
    failed = f"\nStill red: {', '.join(checks)}\n" if checks else ""
    if entry.get("handed_back_main_sha"):
        tried = ("The queue already moved this branch onto the current base and "
                 "handed the card back once.")
    elif entry.get("refreshed_main_sha"):
        tried = (f"The queue already moved this branch onto `{base}` "
                 f"{str(entry['refreshed_main_sha'])[:12]} once.")
    elif entry.get("update_conflict"):
        tried = (f"The branch could not be moved onto `{base}` — `gh pr "
                 f"update-branch` refused it with a conflict.")
    else:
        tried = (f"The queue never got a green verdict on it, and never managed "
                 f"to move it onto `{base}`.")
    return (
        f"Merge queue: dropped from the merge queue after {_age_span(age_s)} "
        f"waiting.\n\n"
        f"It entered the queue at {entry.get('enqueued_at')} and its checks "
        f"never went green on `{base}` — longer than this project's "
        f"{_age_span(budget_s)} wait-list budget. It is OUT of the queue now: "
        f"the queue will not re-add it and will not gate it.\n"
        f"{failed}\n"
        f"{tried}\n"
        "Nothing here says the code is wrong. The wait list is where a PR goes "
        "while it waits for its checks, and this one stopped being waited on.\n\n"
        f"Re-add it once green:\n\n    hscc merge-queue add {project} {pr}\n")


def _drop_waiting(state_path, project, drops):
    """Remove wait-list entries and record why.  ``drops``: pr -> (result, note).

    A FRESH read under the file lock, like every other write in this module: an
    operator's ``add``/``remove`` during the ``gh`` calls above must survive, and
    an entry that has already left the wait list is not dropped a second time —
    its history belongs wherever it landed.  ``last`` holds ONE outcome by
    design, so it carries the last drop of this pass; every dropped PR gets its
    own log line and, for an expiry, its own PR comment.
    """
    if not drops:
        return []
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        remaining, gone = [], []
        for entry in ps.get("waiting") or []:
            pr = _entry_pr(entry)
            if pr is not None and pr in drops:
                gone.append((pr, entry))
            else:
                remaining.append(entry)
        if gone:
            pr, entry = gone[-1]
            result, note = drops[pr]
            ps["last"] = _last_record(result, entry, error=note)
        ps["waiting"] = remaining
        save_state(doc, state_path)
    return [pr for pr, _ in gone]


def _drain_waiting(project, cfg, *, state_path, git_runner=None,
                   gh_runner=None, log=None, handback=None):
    """Return every wait-listed PR whose checks are green to the FIFO.

    Only a green PR LEAVES the wait list here — except for the two exits of the
    sweep below, which are also the only reasons an entry is ever REMOVED without
    going somewhere: a PR GitHub says is merged or closed, and a PR still open
    past :data:`WAITING_MAX_AGE_S`.  While looking it also drives the two red
    passes above (the stale-base refresh, then the hand-back for a PR that is red
    on its own), either of which comments and stamps the entry but leaves it
    waiting.

    Runs on EVERY tick, with a cheap ``gh pr view`` per waiting entry, and does
    not require the active queue to be empty.  Before this the wait list was
    only revisited by auto-enqueue (which runs only when every FIFO is empty),
    so one non-empty queue kept green PRs waiting forever.  Entries move in
    their original wait-list order; ``enqueued_at`` still ranks them against
    the queue's existing entries.

    The daemon calls this with NO runners (``check_merge_queue`` injects none),
    so both are defaulted at the top: every ``gh``/``git`` call below — the
    view, the base probe, ``update-branch``, the hand-back comment — inherits
    from these two lines. Without them a ``None`` runner reaches ``_gh`` and
    the ``TypeError`` escapes the drain and kills the whole tick.
    """
    log = log or (lambda *a, **k: None)
    git_runner = git_runner or _default_runner
    gh_runner = gh_runner or _default_runner
    with _file_lock():
        ps = _project_state(load_state(state_path), project)
        waiting = [dict(entry) for entry in (ps.get("waiting") or [])
                   if isinstance(entry, dict)
                   # A held PR is not handed back to the FIFO — and is not even
                   # probed for it (t_662753d6).
                   and _hold_of(ps, entry.get("pr")) is None]
    if not waiting:
        return []
    base = expected_base(cfg, git_runner) or "main"
    budget_s = waiting_budget_s(cfg)
    now_s = _epoch(_now_iso())
    ready = []
    red = []
    drops = {}
    reasons = {}
    for entry in waiting:
        info = pr_view(cfg["repo"], entry.get("pr"), runner=gh_runner)
        if not isinstance(info, dict):
            continue
        pr = _entry_pr(entry)
        required = _required_for_info(cfg, base, info, git_runner, gh_runner)
        # Green FIRST, whatever its age: a PR that can land now goes back to the
        # FIFO rather than being dropped for having waited a day to get here.
        if _pr_ready(info, required_checks=required):
            ready.append(entry)
            continue
        # Then the two exits, both BEFORE the red routing below: a PR that has
        # landed, been closed, or outlived its budget must not be refreshed onto
        # a fresh base or handed back a second time on the queue's own account.
        gone = _pr_gone(info)
        if gone is not None and pr is not None:
            drops[pr] = (gone, (f"PR #{pr} merged outside the queue"
                                if gone == "merged-elsewhere"
                                else f"PR #{pr} closed without merging"))
            log(f"merge-queue {project}: PR #{pr} {gone}; dropped from the "
                "wait list (no comment — the queue has no claim on it)", "INFO")
            continue
        age_s = _age_seconds(entry.get("enqueued_at"), now_s)
        if pr is not None and _waiting_expired(age_s, budget_s):
            # The comment goes out BEFORE the ledger write: it is a gh call, and
            # every gh call in this pass happens outside the file lock so a slow
            # GitHub cannot block the CLI. A comment that fails is logged by
            # `_comment_pr` and does not hold up the drop — the drop is the point.
            _comment_pr(cfg["repo"], pr,
                        _expiry_body(project, pr, base, info, entry,
                                     age_s, budget_s),
                        gh_runner, log=log)
            drops[pr] = ("expired", f"waited {_age_span(age_s)}, "
                                    f"budget {_age_span(budget_s)}")
            log(f"merge-queue {project}: PR #{pr} dropped from the wait list "
                f"after {_age_span(age_s)} waiting (budget "
                f"{_age_span(budget_s)}); re-add with `hscc merge-queue add "
                f"{project} {pr}` once green", "WARN")
            continue
        # Acting on a red needs a red ON THE CURRENT HEAD. The rollup is
        # PR-wide: a FAILED run a newer commit superseded, or a cancelled
        # run from the refresh's own push, reads red here indefinitely
        # (t_2de75d30 — the #1017 hand-back landed ~60 s after the queue's
        # own update-branch). Confirm once against the head THIS read
        # reports, BEFORE the refresh trigger and the hand-back below: an
        # unconfirmed red is a waiting-on-current-head entry, not an
        # actionable one. An update_conflict is a structural wall and
        # needs no confirmation.
        head_state = None
        if _checks_verdict(info) == "red" and not entry.get("update_conflict"):
            head_state = _head_check_run_state(
                cfg["repo"], info.get("headRefOid"), runner=gh_runner)
        if _waiting_own_red(entry, info,
                            head_red_confirmed=head_state != "waiting"):
            red.append((entry, info))
        # Every entry this pass probed and left waiting OWES its reason on the
        # entry itself (t_cab1f418): a wait list of bare `{pr, attempts}` rows
        # made a queue that refused work read as a queue that stopped taking
        # it. Reporting only — nothing below branches on these fields.
        if pr is not None:
            patch = _waiting_reason_patch(
                _waiting_reason(info, required_checks=required))
            if head_state == "waiting":
                # The pure classifier saw a FAILED row and cannot know it
                # belongs to a superseded commit; this read just proved it.
                # That proof is what the surface must show.
                patch = _waiting_reason_patch(
                    (WAITING_REASON_ON_CURRENT_HEAD,
                     "rollup red carries no terminal failure on the "
                     "current head; waiting for the terminal run there"))
            if patch is not None:
                reasons[pr] = patch
    if drops:
        _drop_waiting(state_path, project, drops)
    if reasons:
        # After the drops so a landed/closed PR's row is never stamped on an
        # entry the same pass removed; `_stamp_waiting` re-reads fresh and
        # skips anything that already left the wait list.
        _stamp_waiting(state_path, project, reasons)
    # Not green because its own checks are red ON THE CURRENT HEAD (the
    # confirmation above filtered cancelled/superseded reds out): the wait
    # list used to
    # be passive about that forever. Two answers, and the SAME base sha decides
    # which, so it is probed once here and handed to both passes:
    #   red on a base it has not been tried against yet -> ONE update-branch
    #     (card 1: a red may be main's fault, not the PR's).
    #   red on THIS base, or unmovable onto it -> hand it back to the author
    #     (card 2: nothing the queue can do will change that verdict).
    # An unknown base sha answers neither: doing nothing is the read-only answer
    # and the next tick asks again.
    if red:
        sha = _remote_base_sha(cfg["repo"], base, git_runner)
        if sha:
            stale_red = []
            own_red = []
            for entry, info in red:
                reason = _own_red_reason(entry, sha)
                if reason:
                    own_red.append((entry, info, reason))
                elif _red_on_stale_base(entry, info):
                    stale_red.append(entry)
            if stale_red:
                # Bounded to one update per (PR, base sha).
                _refresh_stale_red(project, cfg, base, stale_red,
                                   state_path=state_path, git_runner=git_runner,
                                   gh_runner=gh_runner, log=log, base_sha=sha)
            if own_red:
                _hand_back_own_red(project, cfg, base, own_red,
                                   state_path=state_path, base_sha=sha,
                                   gh_runner=gh_runner, handback=handback,
                                   log=log)
    if not ready:
        return []
    ready_prs = {int(entry["pr"]) for entry in ready
                 if entry.get("pr") is not None}
    moved = []
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        remaining = []
        for entry in ps.get("waiting") or []:
            try:
                pr = int(entry.get("pr"))
            except (TypeError, ValueError):
                remaining.append(entry)
                continue
            if pr not in ready_prs:
                remaining.append(entry)
                continue
            # A CLI `add` may already have returned it to the queue; either way
            # it is no longer waiting, and must not be duplicated.
            if _find_entry(ps["queue"], pr) is None:
                ps["queue"].append(_entry_without_flight(entry))
            moved.append(pr)
        ps["waiting"] = remaining
        save_state(doc, state_path)
    if moved:
        log(f"merge-queue {project}: returned green waiting PR(s) "
            f"{', '.join('#' + str(pr) for pr in moved)} to the FIFO", "INFO")
    return moved


def _red_drop_record(entry, head_sha):
    """One row of the ``red_dropped`` watch, or None when it is unprovable.

    Identity without a SHA cannot be re-checked later, so a red-ci verdict
    that never learned the head it fell on records NOTHING rather than a
    watch that would re-admit on faith.
    """
    pr = _entry_pr(entry)
    head_sha = str(head_sha or "")
    if pr is None or not head_sha:
        return None
    return {"pr": pr,
            "card": entry.get("card"),
            "assignee": entry.get("assignee"),
            "branch": entry.get("branch"),
            "head_sha": head_sha,
            "dropped_at": _now_iso()}


def _record_red_drop(state_path, project, entry, head_sha, *, log=None,
                     keep=WATCH_RED_DROPPED_KEPT):
    """Park a red-ci-dropped PR on the self-heal watch.

    Called from every terminal ``red-ci`` exit. Re-reads under the file
    lock like every other writer, and de-dupes by PR: a re-gated PR that
    falls red again REPLACES its row (the fresh ``head_sha`` is the one
    the next tick must match). The list is capped to the newest
    ``keep`` rows so a chronically red branch cannot grow the ledger
    forever; a row that ages out is forgotten, exactly as a moved head
    is (re-adding is then an explicit act).
    """
    log = log or (lambda *a, **k: None)
    record = _red_drop_record(entry, head_sha)
    if record is None:
        return
    pr = record["pr"]
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        watch = [r for r in (ps.get("red_dropped") or [])
                 if isinstance(r, dict) and r.get("pr") != pr]
        watch.append(record)
        if len(watch) > keep:
            dropped = watch[:-keep]
            watch = watch[-keep:]
            log(f"merge-queue {project}: red-drop watch kept its newest "
                f"{keep} row(s); forgot "
                f"{', '.join('#' + str(r.get('pr')) for r in dropped)}",
                "INFO")
        ps["red_dropped"] = watch
        save_state(doc, state_path)


def _watch_red_dropped(project, cfg, *, state_path, now_s=None,
                       gh_runner=None, log=None):
    """Re-read PRs the queue dropped red; return the ones it re-admitted.

    The 1076 self-heal. An entry returns to the FIFO ONLY when GitHub still
    reports the head THIS row was dropped on (identity law, the same
    head-must-equal guard the in-flight re-drive obeys — a stale read is a
    reason to skip, never a reason to guess) AND the checks on that
    unchanged head are now green. A human re-ran a killed job and nothing
    else; the queue's own 1073 capacity re-run only exists INSIDE a live
    claim, so a PR this function does not re-admit is a PR nobody re-adds.

    Everything else that resolves a row for gets, and FORGETS it:

    * the head moved (an author push, a rebase, anything) — the new head
      has never been gated, so it stays out and the queue says nothing;
      re-adding it is an explicit ``merge-queue add``.
    * the PR is merged or closed — the queue has no claim on it.
    * the row aged past ``WAITING_MAX_AGE_S`` — the watch is bounded by the
      same budget the wait list uses, so a permanently-red PR eventually
      stops costing a ``gh pr view`` every tick.

    Green is read exactly as the drain reads it, so the PR that lands here
    is the PR the FIFO would have landed anyway: this only moves it back
    INTO the FIFO. The next tick gates and merges it through the ordinary
    path; nothing here pushes, gates or merges.
    """
    log = log or (lambda *a, **k: None)
    gh_runner = gh_runner or _default_runner
    with _file_lock():
        ps = _project_state(load_state(state_path), project)
        watch = [dict(r) for r in (ps.get("red_dropped") or [])
                 if isinstance(r, dict) and _entry_pr(r) is not None]
    if not watch:
        return []
    now_s = now_s if now_s is not None else _epoch(_now_iso())
    admitted, forgotten = [], []
    for row in watch:
        pr = _entry_pr(row)
        recorded = str(row.get("head_sha") or "")
        if not recorded:
            forgotten.append((row, "no recorded head"))
            continue
        age_s = _age_seconds(row.get("dropped_at"), now_s)
        if _waiting_expired(age_s, WAITING_MAX_AGE_S):
            forgotten.append((row, f"watch budget {_age_span(age_s)}"))
            continue
        info = pr_view(cfg["repo"], pr, runner=gh_runner)
        if not isinstance(info, dict):
            continue                                   # ask again next tick
        gone = _pr_gone(info)
        if gone is not None:
            forgotten.append((row, gone))
            continue
        head = str(info.get("headRefOid") or "")
        if head != recorded:
            forgotten.append((row, "head moved"))
            continue
        if not _pr_ready(info):
            continue                                   # still red/pending
        admitted.append(row)
    for row, why in forgotten:
        _forget_red_drop(state_path, project, row, why, log=log)
    moved = []
    for row in admitted:
        if _readmit_red_dropped(state_path, project, row, log=log):
            moved.append(row["pr"])
    return moved


def _forget_red_drop(state_path, project, row, why, log):
    """Drop one watch row once its identity or claim is gone."""
    pr = _entry_pr(row)
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        watch = ps.get("red_dropped") or []
        remaining = [r for r in watch
                     if not (isinstance(r, dict) and r.get("pr") == pr
                             and str(r.get("head_sha") or "")
                             == str(row.get("head_sha") or ""))]
        if len(remaining) != len(watch):
            ps["red_dropped"] = remaining
            save_state(doc, state_path)
            log(f"merge-queue {project}: PR #{pr} left the red-drop watch "
                f"({why})", "INFO")


def _readmit_red_dropped(state_path, project, row, *, log):
    """Return a green, unchanged-head PR to the FIFO. Idempotent by PR.

    The fresh-read discipline of ``add_to_queue``: a CLI ``add`` or a
    drain that moved this PR in the meantime wins, and this writes nothing.
    """
    pr = _entry_pr(row)
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        if _hold_of(ps, pr) is not None:
            return False
        if (_find_entry(ps["queue"], pr) is not None
                or _find_entry(ps["waiting"], pr) is not None):
            return False
        entry = {
            "pr": pr,
            "card": row.get("card"),
            "assignee": row.get("assignee"),
            "branch": row.get("branch"),
            "enqueued_at": _now_iso(),
            "attempts": 0,
        }
        ps["queue"].append(entry)
        ps["red_dropped"] = [r for r in (ps.get("red_dropped") or [])
                             if not (isinstance(r, dict)
                                      and r.get("pr") == pr)]
        save_state(doc, state_path)
    log(f"merge-queue {project}: PR #{pr} checks went green on the dropped "
        f"head {str(row.get('head_sha'))[:12]} — re-admitted to the FIFO "
        "(no hand-back: this is the 1076 self-heal)", "INFO")
    return True


def _capped_error(error):
    """Cap a retry error while keeping its first line and traceback tail."""
    error = str(error)
    if len(error) <= MAX_LAST_ERROR_CHARS:
        return error
    head, _, rest = error.partition("\n")
    room = MAX_LAST_ERROR_CHARS - len(head) - 1
    if room <= 0:
        return error[:MAX_LAST_ERROR_CHARS]
    return head + "\n" + rest[-room:]


def _retry_or_drop(doc, state_path, project, entry, error):
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    error = _capped_error(error)
    entry["last_error"] = error
    with _file_lock():
        fresh = load_state(state_path)
        ps = _project_state(fresh, project)
        # The entry is ours only while it is still the in-flight claim; a CLI
        # remove during processing clears that claim and must win.
        flight = ps.get("in_flight")
        mine = bool(flight and int(flight.get("pr", 0))
                    == int(entry.get("pr", 0)))
        if mine:
            ps["in_flight"] = None
            if entry["attempts"] < MAX_ERROR_ATTEMPTS:
                if _find_entry(ps["queue"], entry.get("pr")) is None:
                    ps["queue"].insert(0, _entry_without_flight(entry))
                result = "retry"
            else:
                ps["last"] = {
                    "pr": entry.get("pr"),
                    "card": entry.get("card"),
                    "result": "error",
                    "at": _now_iso(),
                    "error": error,
                }
                result = "error"
        else:
            result = "removed"
        save_state(fresh, state_path)
    return {"pr": entry.get("pr"), "result": result, "error": error}


def ci_pending_budget_s(cfg, log=None):
    """Seconds a pushed head may hold the claim while CI stays silent.

    ``ci_pending_timeout_s`` in the registry's ``merge_queue`` block overrides
    the default.  A value that is not a positive number — a typo, ``0``, a
    ``"30m"`` string, a YAML ``true`` — falls back to the default with a WARN
    line rather than releasing every pushed head on one bad registry line.
    """
    raw = (cfg or {}).get(CI_PENDING_TIMEOUT_KEY)
    if raw is None or isinstance(raw, bool):
        return CI_PENDING_TIMEOUT_S
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        value = 0
    if value > 0:
        return value
    if log is not None:
        log(f"merge-queue {(cfg or {}).get('name') or '?'}: ignoring invalid "
            f"merge_queue.{CI_PENDING_TIMEOUT_KEY}={raw!r}; using "
            f"{CI_PENDING_TIMEOUT_S}s", "WARN")
    return CI_PENDING_TIMEOUT_S


def _ci_pending_expired(since_iso, budget_s=None):
    """True when a held pushed head has outlived the CI-pending budget."""
    since = _epoch(since_iso)
    budget = CI_PENDING_TIMEOUT_S if budget_s is None else budget_s
    return (since is not None
            and time.time() - since >= max(1, int(budget)))


def _hold_ci_pending(state_path, project, entry, *, head_sha, base, since,
                     log, pre_push_sha=None):
    """Keep the claim at ``ci-pending`` and record what it is waiting on."""
    fields = {"stage": CI_PENDING_STAGE, "pushed_sha": head_sha,
              "ci_base": base, "ci_since": since}
    if pre_push_sha:
        # What GitHub called the head when this claim was pushed: a LATER tick
        # that reads that sha again is the same read lag (see
        # ``HEAD_READ_POLL_ATTEMPTS``), not a foreign push, and must hold too.
        fields["pre_push_sha"] = pre_push_sha
    _update_flight(state_path, project, entry["pr"], **fields)
    log(f"merge-queue {project}: PR #{entry['pr']} pushed "
        f"{(head_sha or '?')[:12]}; CI pending, holding the claim", "INFO")


def _pushed_head_read_state(info, head_sha, pre_push_sha):
    """Classify one head read against the SHA the queue pushed.

    ``"ours"``    the read agrees with our push -> settle it normally.
    ``"stale"``   GitHub is still serving the head from BEFORE our push: a
                  read-after-write lag, not evidence about anyone else.
    ``"moved"``   some THIRD sha (or no head at all) -> somebody really did
                  push over the claim and the SHA we validated is gone.
    """
    reported = str((info or {}).get("headRefOid") or "")
    if reported and reported == head_sha:
        return "ours"
    if pre_push_sha and reported == pre_push_sha:
        return "stale"
    return "moved"


def _await_settled_head(project, cfg, pr, info, head_sha, *, pre_push_sha,
                        gh_runner, log):
    """Bounded re-poll of a head read that still shows the PRE-push SHA.

    Returns ``(info, state)`` for the read the caller should decide on, with
    the state from ``_pushed_head_read_state``.  A read that is not the
    pre-push sha is returned untouched — there is nothing to wait for, and a
    third sha will not be polled away.  A re-read that ``gh`` could not answer
    proves nothing about who pushed, so it keeps the last usable answer and
    the caller's bounded ``ci_since`` budget stays the backstop.
    """
    state = _pushed_head_read_state(info, head_sha, pre_push_sha)
    if state != "stale":
        return info, state
    attempts = max(1, int(HEAD_READ_POLL_ATTEMPTS))
    delay = max(0.0, float(HEAD_READ_POLL_DELAY_S))
    latest = info
    for attempt in range(1, attempts + 1):
        if delay:
            time.sleep(delay)
        again = pr_view_settled(cfg["repo"], pr, runner=gh_runner)
        if not isinstance(again, dict):
            continue
        latest = again
        state = _pushed_head_read_state(again, head_sha, pre_push_sha)
        if state != "stale":
            log(f"merge-queue {project}: PR #{pr} head read caught up with "
                f"the push after {attempt} re-read(s)", "INFO")
            return latest, state
    return latest, state


def _head_check_run_state(repo, head_sha, runner=None):
    """What the check runs of EXACTLY this sha answer: "red", "waiting", None.

    The rollup a ``gh pr view`` reports is PR-wide — it keeps showing runs
    of superseded commits and runs a newer commit cancelled — and the CLI's
    projection carries no ``headSha`` per entry (measured, not guessed).
    So "grade only the current head" needs a SHA-scoped read
    (``commits/<sha>/check-runs``), asked ONLY before a rollup red would be
    ACTED on (refresh, hand-back, red-ci). It never merges on this read:
    even an all-green answer returns "waiting", so the next tick's rollup
    says "green" through the full-view path.

    "red"     a run on this exact sha terminally failed — fail-closed
              preserved: a genuine FAILED on the current head stays red.
    "waiting" no terminal failure is proven on this sha: a run is queued
              or running, a run was cancelled, no runs are scheduled yet
              (the push has not been picked up), or every run passed
              (which only proves the PR-wide rollup is lagging).
    None      the read could not be answered. Callers KEEP their
              rollup-based red: a confirmation that cannot answer must
              never flip a genuine FAILED to non-red.
    """
    if not head_sha:
        return None
    # Pagination travels IN THE ENDPOINT: the real gh answers
    # `gh api <endpoint> --per-page 100` with "unknown flag" and rc=1
    # (measured, gh 2.106.0 — 2026-12-28). The flag form never answered,
    # so this read sat fail-closed ALL DAY and every rollup red was
    # "confirmed" without a confirmation.
    proc = _gh(["api",
                f"repos/{repo}/commits/{head_sha}/check-runs?per_page=100"],
               None, runner)
    if proc is None or proc.returncode != 0:
        return None
    try:
        body = json.loads(proc.stdout or "")
    except (TypeError, ValueError):
        return None
    runs = body.get("check_runs") if isinstance(body, dict) else None
    if not isinstance(runs, list):
        return None
    if not runs:
        return "waiting"        # nothing scheduled on this head yet
    if "fail" in [_check_outcome(run) for run in runs]:
        return "red"
    return "waiting"


#: GitHub's own annotation wording for the 0-step capacity kill, measured
#: 2026-12-22 on the macOS arm64 runner-acquisition starvation (jobs queued
#: with no runner, cancelled at ~901 s, ZERO steps): "The job was not
#: acquired by Runner of type hosted even after multiple attempts" and
#: "Due to capacity constraints, jobs targeting macOS arm64 runners may
#: experience longer queue times." Either marker, on a 0-step cancelled
#: job, proves the kill is GitHub-side capacity — not a verdict about code.
CAPACITY_KILL_MARKERS = ("capacity constraints", "not acquired")

#: Labels a FAILED row must carry to be read as a DERIVED red — an
#: aggregator restating the victims' kill instead of answering about the
#: code. Measured on run 51093284439: ``legs`` says "a leg job was
#: cancelled/timeout (matrix result abandoned) — no step reported; a
#: capacity kill, not a test failure — re-run the leg" and ``compile``
#: says "Apple build inputs changed but the compile did not succeed
#: (abandoned)". GitHub reports the needs-result of a never-acquired job
#: as `abandoned`, so both wording pairs pin that. Any other FAILED row —
#: including a "Process completed with exit code 1." alone — stays a
#: genuine red: this never masks a failure that answered.
DERIVED_RED_MARKERS = ("a capacity kill", "did not succeed (abandoned)")

#: Re-runs a claim may buy against capacity kills. Beyond the cap the
#: red-ci hand-back runs unchanged — the reviewer decides, not the queue.
CAPACITY_RERUN_MAX_TRIES = 3

#: Re-run counter field name, on two different hosts with two different
#: bounds. On an in_flight CLAIM (t_8308f8e3) it counts re-runs for THAT
#: claim — a new claim (fresh push, fresh gate) starts at 0, never
#: fleet-wide. On a WAITING entry (t_6c05c81c) it counts re-runs bought
#: before the ``red-after-refresh`` hand-back, keyed to the head it was
#: tried against via ``capacity_rerun_sha`` — a head move re-arms it.
CAPACITY_RERUN_KEY = "capacity_reruns"

#: Minimum seconds between two re-run tries against the same head
#: (reviewer card t_9e80430b, 2026-12-28): a runner-acquisition backlog
#: does not clear between ticks, and a tick every few minutes re-issuing
#: reruns is noise to GitHub and a burn of the 3-try budget for nothing.
CAPACITY_RERUN_MIN_GAP_S = 1200

#: When the last capacity re-run was issued — the pacer's stamp. Lives on
#: the same two hosts as CAPACITY_RERUN_KEY (claim / waiting entry), so a
#: daemon restart does not forget the gap.
CAPACITY_RERUN_AT_KEY = "capacity_rerun_at"


def _capacity_rerun_paced(entry, head_sha=None):
    """True when a capacity re-run may be issued for ``entry``.

    No prior stamp (or one this ledger cannot parse) is PACED — nothing
    has been tried yet. A stamp belonging to a DIFFERENT head is PACED
    too: the gap belongs to the head it was earned on, exactly like the
    try counter on the waiting side.
    """
    if (head_sha is not None
            and "capacity_rerun_sha" in entry
            and str(entry.get("capacity_rerun_sha") or "")
            != str(head_sha or "")):
        return True
    age_s = _age_seconds(entry.get(CAPACITY_RERUN_AT_KEY), _epoch(_now_iso()))
    return age_s is None or age_s >= CAPACITY_RERUN_MIN_GAP_S


def _norunner_alert(project, pr, head_sha, log):
    """ONE hscc-notify alert for a no-runner red the queue cannot clear.

    Posts through the shared alert feed (``hscc notify`` / ``/v1/alerts``);
    the key dedupes, so a PR that keeps failing to get a runner is ONE
    alert until an operator acknowledges it — not one per tick. Never
    raises: a lost alert is a WARN line, a raised one would abort the
    tick that is trying to report it.
    """
    try:
        from .alerts import post_alert
        post_alert(
            f"merge-queue {project}: PR #{pr} cannot get a runner",
            f"CI on head {str(head_sha)[:12]} is a 0-step "
            "'not acquired by Runner' cancel; the queue re-ran it "
            f"{CAPACITY_RERUN_MAX_TRIES} times and GitHub still has no "
            "runner for it. Nothing about the PR is red — there is "
            "nothing for a worker to fix. The PR stays in the merge "
            "queue's wait list.\n\n"
            f"Acknowledge with: hscc notify list / hscc notify ack <id>",
            level="action",
            key=f"merge-queue-norunner-{project}-{pr}")
    except Exception as exc:
        log(f"merge-queue {project}: PR #{pr} no-runner alert could not "
            f"be posted: {exc}", "WARN")


def _run_job_slug(html_url):
    """``(run_id, job_id)`` from a check-run's html_url, or None.

    An Actions job's check-run carries ``.../actions/runs/<run_id>/job/
    <job_id>`` (measured 2026-12-22); the check-run id IS the job id, so
    the annotations endpoint is addressed with the same number.
    """
    match = re.search(r"/actions/runs/(\d+)/job/(\d+)", str(html_url or ""))
    return (match.group(1), match.group(2)) if match else None


def _gh_json(args, runner):
    """One ``gh api`` read parsed as JSON; None when unreadable."""
    proc = _gh(args, None, runner)
    if proc is None or proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout or "")
    except (TypeError, ValueError):
        return None


def _job_has_steps(job):
    """True when a job record reports at least one step."""
    steps = job.get("steps")
    return isinstance(steps, list) and len(steps) > 0


def _capacity_kill_job_ids(repo, head_sha, runner=None):
    """Jobs to RE-RUN when this head's red is a pure 0-step capacity kill.

    Answers a sorted ``[(run_id, job_id), ...]`` — empty when the red is
    NOT a pure capacity kill, None when a read needed for the verdict is
    unreadable (fail-closed: an unprovable attribution grades red, it
    never re-runs on faith).

    The measured kill (t_42c0bb91, run 51093284439): the rollup's FAILED
    row is the needs-aggregator — the actual starvation is a sibling job
    CANCELLED with ZERO steps carrying ``CAPACITY_KILL_MARKERS``. So a
    red is a pure capacity kill exactly when every non-success,
    non-skipped job of every involved run is either (a) such a victim or
    (b) a FAILED aggregator labelled derived by ``DERIVED_RED_MARKERS``.
    A non-success job with a step that actually answered is a genuine
    failure — a 0-step never-acquired job can never be one — and grades
    red immediately: nothing here masks a real failure, and a cancelled
    row this rule cannot attribute (an operator's Cancel, say) does too.
    """
    if not head_sha:
        return None
    body = _gh_json(["api", f"repos/{repo}/commits/{head_sha}/check-runs"
                               "?per_page=100"], runner)
    rows = body.get("check_runs") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        return None
    involved = {}
    for row in rows:
        if _check_outcome(row) not in ("fail", "cancelled"):
            continue
        slug = _run_job_slug(row.get("html_url"))
        if slug is None:
            return []          # a non-Actions red is never a capacity kill
        involved.setdefault(slug[0], []).append(slug[1])
    if not involved:
        return []              # nothing non-green on this head to attribute
    victims = []
    for run_id in sorted(involved):
        jobs = _gh_json(["api",
                         f"repos/{repo}/actions/runs/{run_id}/jobs"
                         "?per_page=100"], runner)
        items = jobs.get("jobs") if isinstance(jobs, dict) else None
        if not isinstance(items, list):
            return None        # the run's own jobs ARE the verdict — unreadable
        for job in items:
            if not isinstance(job, dict) or job.get("id") is None:
                return None
            conclusion = str(job.get("conclusion") or "").upper()
            if conclusion in _PASSING_CONCLUSIONS:
                continue
            annotations = _gh_json(
                ["api", f"repos/{repo}/check-runs/{job['id']}/annotations"],
                runner)
            if not isinstance(annotations, list):
                return None    # the label is the whole question — unreadable
            texts = [str(a.get("message") or "").lower()
                     for a in annotations if isinstance(a, dict)]
            if (conclusion == CANCELLED_CONCLUSION and not _job_has_steps(job)
                    and any(any(marker in text for marker
                                in CAPACITY_KILL_MARKERS)
                            for text in texts)):
                victims.append((run_id, str(job["id"])))
                continue
            if conclusion == "FAILURE" and any(
                    any(marker in text for marker in DERIVED_RED_MARKERS)
                    for text in texts):
                continue       # a derived aggregator: it answers nothing itself
            return []          # a non-green job with an own answer: grade red
    return sorted(victims) if victims else []


def _rerun_capacity_kills(project, cfg, entry, candidates, cwd, gh_runner,
                          log, repo=None):
    """Re-issue ``gh run rerun`` for the capacity victims of a graded run.

    One call per victim job (``gh run rerun <run-id> --job <job-id>``).
    A rejected re-run is NOT a CI verdict — it is logged, costs a try
    like any other, and leaves the next tick to decide.

    ``repo`` qualifies every re-run with ``--repo`` when the caller has
    no repo cwd: the wait-list drain runs wherever the daemon happens to
    be, and gh would else resolve the repo from that cwd (t_6c05c81c).
    """
    for run_id, job_id in candidates:
        argv = ["run", "rerun", str(run_id), "--job", str(job_id)]
        if repo:
            argv += ["--repo", str(repo)]
        proc = _gh(argv, cwd, gh_runner)
        if proc is None or proc.returncode != 0:
            log(f"merge-queue {project}: PR #{entry['pr']} capacity re-run "
                f"gh run rerun {run_id} --job {job_id} was rejected: "
                f"{_tail(proc.stderr if proc else '', 3)}", "WARN")


def _settle_pushed_head(project, cfg, entry, info, head_sha, *, base,
                        state_path, cwd, git_runner, gh_runner, handback,
                        log, ci_since=None, pre_push_sha=None):
    """Decide one look at a head the queue pushed.

    Green (and still the PR head) -> merge that exact SHA.  Pending -> hold the
    claim at ``ci-pending`` and look again next tick.  Red -> comment and hand
    the card back, because the local gates passed and CI is a real verdict.
    Called both right after the force-push and on every later tick while the
    claim is parked, so a pushed PR is never re-gated from scratch for CI.

    ``pre_push_sha`` is what ``gh pr view`` called the head when this head was
    pushed (the SHA the lease was taken against).  GitHub keeps answering it for
    a few seconds after the push, so a head read of THAT sha is re-polled rather
    than taken as a foreign push — only a third sha releases the claim.
    """
    pr = entry["pr"]
    since = ci_since or _now_iso()
    budget_s = ci_pending_budget_s(cfg, log)
    if not isinstance(info, dict):
        if _ci_pending_expired(since, budget_s):
            _requeue_waiting(state_path, project, entry)
            log(f"merge-queue {project}: PR #{pr} CI still unknown after "
                f"{budget_s}s and gh pr view failed; released to "
                "the wait list", "WARN")
            return {"pr": pr, "result": "ci-timeout",
                    "error": "gh pr view failed"}
        _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                         base=base, since=since, log=log,
                         pre_push_sha=pre_push_sha)
        return {"pr": pr, "result": CI_PENDING_STAGE,
                "error": "gh pr view failed"}

    state = str(info.get("state", "")).upper()
    if state in ("MERGED", "CLOSED"):
        _finish(None, project, state_path, None, "already-" + state.lower(),
                entry, sha=info.get("headRefOid"), log=log)
        log(f"merge-queue {project}: PR #{pr} is already {state.lower()}",
            "INFO")
        return {"pr": pr, "result": "already-merged"}

    if str(info.get("headRefOid") or "") != head_sha:
        # Either GitHub has not finished serving our own push, or someone moved
        # the branch off the SHA we validated.  Those two read the same for a
        # few seconds and are NOT the same decision: releasing on the first one
        # threw away a finished gate twice on 2.17.5 (#742, #761).
        info, head_state = _await_settled_head(
            project, cfg, pr, info, head_sha, pre_push_sha=pre_push_sha,
            gh_runner=gh_runner, log=log)
        if head_state == "stale":
            # Still the sha we pushed FROM after every re-read: GitHub has not
            # caught up (or has stopped answering).  Nothing here says anyone
            # else pushed, and the claim carries a gate that already passed, so
            # hold it — the next tick looks again, and `since` bounds the hold.
            if _ci_pending_expired(since, budget_s):
                _requeue_waiting(state_path, project, entry)
                log(f"merge-queue {project}: PR #{pr} still reported the "
                    f"pre-push head after {budget_s}s; released to "
                    "the wait list", "WARN")
                return {"pr": pr, "result": "ci-timeout",
                        "timeout_s": budget_s}
            log(f"merge-queue {project}: PR #{pr} head read still reports the "
                f"pre-push head {(pre_push_sha or '?')[:12]} after "
                f"{max(1, int(HEAD_READ_POLL_ATTEMPTS))} re-read(s); holding "
                "the claim", "WARN")
            _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                             base=base, since=since, log=log,
                             pre_push_sha=pre_push_sha)
            return {"pr": pr, "result": CI_PENDING_STAGE, "stale_head": True}
        if head_state == "moved":
            # A worker (or anyone) pushed over the queue's head while it waited:
            # the queue can no longer merge the SHA it validated.
            _requeue_waiting(state_path, project, entry)
            log(f"merge-queue {project}: PR #{pr} head moved from the pushed "
                f"{(head_sha or '?')[:12]}; released to the wait list", "WARN")
            return {"pr": pr, "result": "waiting"}

    required = _required_for_info(cfg, base, info, git_runner, gh_runner)
    verdict = _checks_verdict(info, required_checks=required)
    if verdict == "red":
        # Acting on a red needs a red ON THIS SHA. The PR-wide rollup
        # reports a run the newer head cancelled, or a FAILED left from
        # before this push, for as long as the successor schedules —
        # confirming first is what keeps the queue's OWN push from
        # handing the card back for a cancellation it caused (t_2de75d30,
        # the #1002/#1017 shape: pushed 20:54:42Z, handed back 20:55:57Z).
        head_state = _head_check_run_state(cfg["repo"], head_sha,
                                           runner=gh_runner)
        if head_state == "waiting":
            if _ci_pending_expired(since, budget_s):
                _requeue_waiting(state_path, project, entry)
                log(f"merge-queue {project}: PR #{pr} no terminal failure "
                    f"on the pushed head {head_sha[:12]} after "
                    f"{budget_s}s (the rollup red belongs to a cancelled or "
                    "superseded run); released to the wait list", "WARN")
                return {"pr": pr, "result": "ci-timeout",
                        "timeout_s": budget_s,
                        "waiting_on_current_head": True}
            log(f"merge-queue {project}: PR #{pr} rollup red but no "
                f"terminal failure on the pushed head {head_sha[:12]}; "
                "waiting on the terminal run for the current head", "INFO")
            _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                             base=base, since=since, log=log,
                             pre_push_sha=pre_push_sha)
            return {"pr": pr, "result": CI_PENDING_STAGE,
                    "waiting_on_current_head": True}
        body = (
            f"Merge queue: CI is red on the pushed head {head_sha[:12]}.\n\n"
            "The project gates passed locally and the queue pushed this head, "
            "but the repository's own checks failed on the result.\n\n"
            f"{resolve_instructions(entry.get('branch'), base)}\n")
        # 0-step capacity-annotated cancels are GitHub-side runner
        # starvation (t_42c0bb91), not a verdict: re-run the victim jobs
        # and keep the claim, bounded per claim. Anything else — a job
        # whose steps answered, an unattributable cancel, an unreadable
        # probe — is graded red exactly as before: this never masks a
        # genuine failure.
        tries = int(entry.get(CAPACITY_RERUN_KEY) or 0)
        candidates = _capacity_kill_job_ids(cfg["repo"], head_sha,
                                            runner=gh_runner) or []
        if candidates and tries >= CAPACITY_RERUN_MAX_TRIES:
            # The 1073 law REPLIED a fix card once the tries were spent.
            # The reviewer card t_9e80430b replaced that for a PURE
            # no-runner red: a worker cannot fix a runner GitHub never
            # acquired. One hscc-notify alert (key-deduped), and the PR
            # waits like every other not-green PR — nothing is bypassed,
            # the required leg still has to go green to land.
            _norunner_alert(project, pr, head_sha, log)
            _requeue_waiting(state_path, project, entry)
            log(f"merge-queue {project}: PR #{pr} never got a runner "
                f"after {CAPACITY_RERUN_MAX_TRIES} re-run tries; alerted "
                "once through hscc notify and released to the wait "
                "list — no fix card", "WARN")
            return {"pr": pr, "result": "waiting",
                    "norunner_exhausted": True}
        if candidates:
            if not _capacity_rerun_paced(entry):
                # The gap between two tries is 20 minutes (t_9e80430b):
                # a backlog does not clear tick-to-tick. Hold the claim;
                # `since` is NOT re-stamped, so a backlog older than the
                # CI budget still releases to the wait list.
                log(f"merge-queue {project}: PR #{pr} no-runner re-run try "
                    f"{tries + 1} held: less than "
                    f"{CAPACITY_RERUN_MIN_GAP_S}s since the last one",
                    "INFO")
                _hold_ci_pending(state_path, project, entry,
                                 head_sha=head_sha, base=base, since=since,
                                 log=log, pre_push_sha=pre_push_sha)
                return {"pr": pr, "result": CI_PENDING_STAGE,
                        "capacity_pace": True}
            _rerun_capacity_kills(project, cfg, entry, candidates, cwd,
                                  gh_runner, log)
            _update_flight(state_path, project, pr,
                           **{CAPACITY_RERUN_KEY: tries + 1,
                              CAPACITY_RERUN_AT_KEY: _now_iso()})
            log(f"merge-queue {project}: PR #{pr} red on the pushed head is a "
                f"pure 0-step capacity kill ({len(candidates)} job(s)); "
                f"re-ran them, try {tries + 1}/"
                f"{CAPACITY_RERUN_MAX_TRIES} — holding the claim", "WARN")
            # A re-run buys a fresh CI window: re-stamp `since` so the
            # budget belongs to the attempt just issued, not to the kill.
            _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                             base=base, since=_now_iso(), log=log,
                             pre_push_sha=pre_push_sha)
            return {"pr": pr, "result": CI_PENDING_STAGE,
                    "capacity_rerun": len(candidates),
                    "capacity_try": tries + 1}
        if tries:
            body += (f"\nThe queue already spent {tries}/"
                     f"{CAPACITY_RERUN_MAX_TRIES} capacity re-run tries on "
                     "this head and the red is still standing — surfacing "
                     "to the reviewer.\n")
        _finish(None, project, state_path, None, "red-ci", entry,
                head_sha=head_sha, log=log)
        _record_red_drop(state_path, project, entry, head_sha, log=log)
        _handback(entry, cfg, body, handback, gh_runner, log=log,
                  reason="CI red", state_path=state_path, project=project)
        log(f"merge-queue {project}: PR #{pr} CI red on pushed head "
            f"{head_sha[:12]}", "WARN")
        return {"pr": pr, "result": "red-ci", "head_sha": head_sha}

    if verdict == "pending" or not _pr_ready(info, required_checks=required):
        if verdict == "pending":
            if _ci_pending_expired(since, budget_s):
                _requeue_waiting(state_path, project, entry)
                # Pending here is the checks' own answer (QUEUED/IN_PROGRESS,
                # not red), so name the runner backlog: a real hang and a
                # backlogged macOS runner look identical without it.
                log(f"merge-queue {project}: PR #{pr} CI still running after "
                    f"{budget_s}s (runner backlog); released to the wait list",
                    "WARN")
                return {"pr": pr, "result": "ci-timeout",
                        "timeout_s": budget_s}
            _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                             base=base, since=since, log=log,
                             pre_push_sha=pre_push_sha)
            return {"pr": pr, "result": CI_PENDING_STAGE}
        if _mergeable_unknown(info):
            # Checks are green but GitHub has not recomputed mergeability yet:
            # "not decided" is still not "not ready", so keep the claim rather
            # than parking a validated, pushed head in the wait list.
            if _ci_pending_expired(since, budget_s):
                _requeue_waiting(state_path, project, entry)
                log(f"merge-queue {project}: PR #{pr} mergeable still UNKNOWN "
                    f"after {budget_s}s; released to the wait list",
                    "WARN")
                return {"pr": pr, "result": "ci-timeout",
                        "timeout_s": budget_s}
            _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                             base=base, since=since, log=log,
                             pre_push_sha=pre_push_sha)
            return {"pr": pr, "result": CI_PENDING_STAGE}
        # Checks are green but the PR itself is not mergeable now (draft,
        # review requested changes, ...): not a CI verdict, park it.
        _requeue_waiting(state_path, project, entry)
        log(f"merge-queue {project}: PR #{pr} not mergeable after push; "
            "released to the wait list", "WARN")
        return {"pr": pr, "result": "waiting"}

    # Last check under the lock: never merge a PR the operator removed while
    # the post-push probe (or a later tick's re-check) was in flight.
    cancel = _cancel_reason(state_path, project, entry, cfg)
    if cancel:
        return _stop_cancelled(state_path, project, entry, cancel)

    # Identity gate: a squash-merge publishes a Co-authored-by trailer for
    # EVERY distinct commit author, and GitHub composes it server-side — so
    # a PR carrying an author outside the fleet set (pom11 / a known role
    # name, per hscc_daemon/commit_identity.py) must never squash onto
    # PUBLIC main (the #880 shape). Withhold the merge and park the entry;
    # the fix is re-authoring the branch commits with the configured
    # identity, which the pre-commit identity guard now prevents anyway.
    outsiders = _disallowed_pr_author_identities(cfg["repo"], pr, gh_runner)
    if outsiders:
        _requeue_waiting(state_path, project, entry)
        names = ", ".join(sorted({name for name, _email in outsiders}))
        log(f"merge-queue {project}: PR #{pr} commits carry author "
            f"identities outside the fleet set ({names}); merge withheld — "
            "re-author those commits with the configured pom11 identity",
            "WARN")
        return {"pr": pr, "result": "waiting"}

    # Merge-step draft guard: the LAST read of `isDraft` before the ONLY
    # merge call, after every cancel and identity gate. The readiness read
    # that authorised this merge can be minutes old — the whole CI wait ran
    # between it and here — and a PR converted back to draft inside that
    # window must NOT land (the "merged a DRAFT" incident shape). An
    # unreadable answer holds the claim instead of merging on faith.
    guard_ok, final_info = _merge_draft_guard(cfg["repo"], pr,
                                              runner=gh_runner)
    if not guard_ok:
        if final_info is None:
            # AUDIT-merge-queue F1: the lag sha is THIS function's parameter,
            # not an entry field. The direct caller (`process_entry` after the
            # push) passes a FIFO entry that never has the field, so reading it
            # off `entry` dropped the one value `_pushed_head_read_state` needs
            # to call a lagging re-read "stale" — a held claim then false-
            # released as a foreign push. On the resume path the entry IS the
            # claim, where the parameter already carries the same value.
            _hold_ci_pending(state_path, project, entry, head_sha=head_sha,
                             base=base, since=ci_since or _now_iso(),
                             log=log,
                             pre_push_sha=pre_push_sha)
            log(f"merge-queue {project}: PR #{pr} draft state unreadable at "
                "the merge step; merge withheld — holding the claim", "WARN")
            return {"pr": pr, "result": CI_PENDING_STAGE,
                    "draft_guard": "read-failed"}
        _requeue_waiting(state_path, project, entry)
        _record_waiting_reason(state_path, project, pr, final_info,
                               required_checks=required)
        log(f"merge-queue {project}: PR #{pr} is a DRAFT at the merge step; "
            "merge refused — released to the wait list (the reviewer readies "
            "a PR, the queue never does)", "WARN")
        return {"pr": pr, "result": "waiting", "draft_guard": "refused"}

    merge = _gh(["pr", "merge", str(pr), "--squash",
                 "--delete-branch", "--match-head-commit", head_sha],
                cwd, gh_runner)
    if merge is None or merge.returncode != 0:
        return _retry_or_drop(
            None, state_path, project, entry,
            f"gh pr merge failed: {_tail(merge.stderr if merge else '', 10)}")

    merged_sha = head_sha
    merged = pr_view(cfg["repo"], pr, runner=gh_runner)
    if isinstance(merged, dict) and isinstance(merged.get("mergeCommit"), dict):
        merged_sha = merged["mergeCommit"].get("oid") or merged_sha
    _finish(None, project, state_path, None, "merged", entry,
            sha=merged_sha, pushed_sha=head_sha, log=log)
    log(f"merge-queue {project}: merged PR #{pr} as {merged_sha}", "INFO")
    _emit_landing_wake(project, cfg, entry, merged_sha, log=log)
    return {"pr": pr, "result": "merged", "sha": merged_sha}


#: Event kind a queue landing appends to the project's board so the
#: orchestrator is woken. Woken by ``hscc_daemon/orch_waker.py`` only — it is
#: deliberately OUTSIDE ``GATEWAY_WAKE_KINDS``: a gateway ``notify+wake``
#: subscription must never second-drive a pane-backed orchestrator for this
#: event (2026-11-23 posture, enforced by the doctor ``orch-wake-subs`` row).
LANDING_EVENT_KIND = "queue_landed"


def _emit_landing_wake(project, cfg, entry, merged_sha, *, kanban_db=None,
                       log=None):
    """Append a ``queue_landed`` board event for a PR the queue just merged.

    WHY (t_afcf8501): the orchestrator's only wake surface is the
    ``task_events`` scan in ``orch_waker`` — its whole delivery stack
    (debounce, backoff, pane-expectation gate, the cross-emitter wake-claim
    dedupe, and the single hermes-inject driver onto the board's LIVE orch
    pane) hangs off those rows. A queue landing is a GitHub-side mutation
    that writes only the queue's own JSON ledger, so it never produced a
    board row and the waker stayed silent. Measured 2026-12-12/13: every
    queue landing needed a human message before the orchestrator re-checked
    gates; stuck gates waited silently. Appending this row makes a landing
    wake the orchestrator through the SAME single driver a card completion
    uses — no second inject path, no new delivery mechanism.

    HERMES SURFACE: no Hermes version publishes an append-event verb
    (``_append_event`` is private — same finding kanban_blocked's
    ``_record_recovery`` documents), so this is that module's sanctioned
    exception: a direct insert into the ``task_events`` table that
    ``hermes kanban tail`` reads, opened through the sanctioned write door
    ``board_pin.open_board(mode="write")`` and committed by hand
    (``connect_closing`` does not auto-commit).

    FAIL-SAFE: a landing is a SUCCESS of the queue's work; a wake that
    cannot be written (no board configured, board unregistered, card gone,
    board offline) logs and never changes the merge result. A landing with
    no resolvable card cannot wake a board at all — ``task_events.task_id``
    is NOT NULL — and says so loudly.
    """
    log = log or (lambda *a, **k: None)
    board = str((cfg or {}).get("board") or "")
    pr = int(entry.get("pr") or 0)
    if not board or not pr:
        return
    card = entry.get("card") or _card_from_branch(entry.get("branch"))
    if not card:
        log(f"merge-queue {project}: landing wake skipped — PR #{pr} has no "
            "card on the entry and no wt/<card> branch to derive one from",
            "WARN")
        return
    try:
        from . import autodown, board_pin
        kb = kanban_db or autodown._load_kanban_db_or_default()
        if kb is None:
            return
        boards, multi = autodown._enum_board_names(kb, registered_only=True)
        if board not in [b if b else "default" for b in boards]:
            log(f"merge-queue {project}: landing wake skipped — board "
                f"'{board}' is not registered", "WARN")
            return
        with board_pin.open_board(kb, board, multi=multi,
                                  mode="write") as conn:
            if conn.execute("SELECT 1 FROM tasks WHERE id = ?",
                            (str(card),)).fetchone() is None:
                log(f"merge-queue {project}: landing wake skipped — card "
                    f"'{card}' is not on board '{board}'", "WARN")
                return
            conn.execute(
                "INSERT INTO task_events (task_id, kind, payload, created_at)"
                " VALUES (?, ?, ?, ?)",
                (str(card), LANDING_EVENT_KIND,
                 json.dumps({"pr": pr, "sha": merged_sha,
                             "project": project,
                             "via": "hscc merge-queue"}),
                 int(time.time())))
            conn.commit()
        log(f"merge-queue {project}: landing wake queued on board "
            f"'{board}' for {card} (PR #{pr})", "INFO")
    except Exception as exc:  # noqa: BLE001 — a wake failure never undoes a merge
        log(f"merge-queue {project}: landing wake for PR #{pr} failed: "
            f"{type(exc).__name__}: {exc}", "WARN")



def _resume_ci_pending(project, cfg, entry, *, state_path, git_runner=None,
                       gh_runner=None, handback=None, log=None):
    """One tick's look at a claim parked on a pending pushed-head CI."""
    log = log or (lambda *a, **k: None)
    handback = handback or default_handback
    git_runner = git_runner or _default_runner
    gh_runner = gh_runner or _default_runner
    cancel = _cancel_reason(state_path, project, entry, cfg)
    if cancel:
        return _stop_cancelled(state_path, project, entry, cancel)
    head_sha = str(entry.get("pushed_sha") or "")
    if not head_sha:
        # A claim from a version that did not record the pushed SHA cannot be
        # trusted to merge anything: release it instead of guessing.
        _requeue_waiting(state_path, project, entry)
        log(f"merge-queue {project}: PR #{entry['pr']} ci-pending claim has no "
            "pushed SHA; released to the wait list", "WARN")
        return {"pr": entry["pr"], "result": "waiting"}
    base = entry.get("ci_base") or expected_base(cfg, git_runner) or "main"
    info = pr_view_settled(cfg["repo"], entry["pr"], runner=gh_runner)
    return _settle_pushed_head(
        project, cfg, entry, info, head_sha, base=base,
        state_path=state_path, cwd=cfg["repo"], git_runner=git_runner,
        gh_runner=gh_runner, handback=handback, log=log,
        ci_since=entry.get("ci_since"),
        pre_push_sha=str(entry.get("pre_push_sha") or ""))


# ── opt-in batch gating ────────────────────────────────────────────────────
#
# ``merge_queue.batch_size`` is 1 (today's one-PR path) unless the operator
# opts in. A batch exists only while the combined tree is built and gated: its
# members live in ONE in-flight record (``{"batch": true, "prs": [...]}``) so a
# daemon restart can reclaim an orphaned gate group and release the whole batch
# back to the FIFO. The per-PR rebase/push/CI/merge phase then runs through the
# ordinary single path with its local gate legs skipped, so the existing
# exact-SHA merge authority does not move.

def _batch_size(cfg):
    """``merge_queue.batch_size`` clamped to at least 1 (1 = today's path)."""
    try:
        size = int((cfg or {}).get("batch_size") or 1)
    except (TypeError, ValueError):
        return 1
    return max(1, size)


def _is_batch(flight):
    return isinstance(flight, dict) and flight.get("batch") is True


def _batch_members(flight):
    prs = (flight or {}).get("prs")
    if not isinstance(prs, list):
        return []
    return [e for e in prs if isinstance(e, dict) and e.get("pr") is not None]


def _update_batch(state_path, project, **fields):
    """Stamp the batch record (fresh read, same lock discipline as a claim)."""
    with _file_lock():
        doc = load_state(state_path)
        flight = _project_state(doc, project).get("in_flight")
        if _is_batch(flight):
            flight.update(fields)
            save_state(doc, state_path)


def _take_batch_member(state_path, project, pr, *, return_to=None):
    """Remove one member from the batch record, optionally returning it.

    ``return_to="queue"`` puts it back at the head (FIFO order); ``"waiting"``
    appends it to the wait list. The record clears when its last member leaves.
    """
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        members = _batch_members(flight)
        entry = next((e for e in members if _entry_pr(e) == int(pr)), None)
        if not _is_batch(flight) or entry is None:
            return None
        keep = [e for e in members if e is not entry]
        if keep:
            flight["prs"] = keep
            flight["pr"] = keep[0]["pr"]
        else:
            ps["in_flight"] = None
        if return_to == "waiting":
            if (_find_entry(ps["waiting"], pr) is None
                    and _find_entry(ps["queue"], pr) is None):
                ps["waiting"].append(_entry_without_flight(entry))
        elif return_to == "queue":
            if (_find_entry(ps["queue"], pr) is None
                    and _find_entry(ps["waiting"], pr) is None):
                ps["queue"].insert(0, _entry_without_flight(entry))
        save_state(doc, state_path)
        return entry


def _finish_batch_member(project, state_path, result, entry, **fields):
    """Record a terminal verdict for one member while the batch holds the rest."""
    pr = int(entry.get("pr") or 0)
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        members = _batch_members(flight)
        target = next((e for e in members if _entry_pr(e) == pr), None)
        if not _is_batch(flight) or target is None:
            return False
        keep = [e for e in members if e is not target]
        if keep:
            flight["prs"] = keep
            flight["pr"] = keep[0]["pr"]
        else:
            ps["in_flight"] = None
        ps["last"] = _last_record(result, entry, **fields)
        save_state(doc, state_path)
    return True


def _release_batch(state_path, project, *, entries=None, waiting=False):
    """Put every (remaining) member back in FIFO order at the queue head."""
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        flight = ps.get("in_flight")
        members = list(entries) if entries is not None else _batch_members(flight)
        if _is_batch(flight):
            ps["in_flight"] = None
        if waiting:
            for entry in members:
                pr = _entry_pr(entry)
                if pr is None:
                    continue
                if (_find_entry(ps["waiting"], pr) is not None
                        or _find_entry(ps["queue"], pr) is not None):
                    continue
                ps["waiting"].append(_entry_without_flight(entry))
        else:
            # Reversed insertion keeps the batch's FIFO order at the head.
            for entry in reversed(members):
                pr = _entry_pr(entry)
                if pr is None:
                    continue
                if (_find_entry(ps["queue"], pr) is not None
                        or _find_entry(ps["waiting"], pr) is not None):
                    continue
                ps["queue"].insert(0, _entry_without_flight(entry))
        save_state(doc, state_path)
        return members


def _claim_entry(state_path, project, entry):
    """Promote one released entry to the ordinary single in-flight claim."""
    pr = _entry_pr(entry)
    with _file_lock():
        doc = load_state(state_path)
        ps = _project_state(doc, project)
        for source in ("queue", "waiting"):
            found = _find_entry(ps[source], pr)
            if found is not None:
                ps[source].remove(found)
                found = _entry_without_flight(found)
                ps["in_flight"] = found
                save_state(doc, state_path)
                return found
    return None


def _process_batch(project, cfg, batch, *, state_path, root=None,
                   git_runner=None, gh_runner=None, handback=None, log=None):
    """Build + gate a combined tree once, then merge each member in order.

    A terminal/refused member leaves before any git work. A member whose stack
    rebase conflicts is handed back on the normal single-PR conflict path and
    the rest continue. A red combined gate falls back to gating the members one
    by one so the culprit is named and gets the normal red handling.
    """
    git_runner = git_runner or _default_runner
    gh_runner = gh_runner or _default_runner
    handback = handback or default_handback
    log = log or (lambda *a, **k: None)
    base = expected_base(cfg, git_runner) or "main"
    outcomes = []
    members = _batch_members(batch)

    def _single(entry, pre_gated):
        claimed = _claim_entry(state_path, project, entry)
        if claimed is None:
            return {"pr": entry.get("pr"), "result": "removed"}
        return process_entry(
            project, cfg, claimed, state_path=state_path, root=root,
            git_runner=git_runner, gh_runner=gh_runner, handback=handback,
            log=log, pre_gated=pre_gated)

    # 1. Drop what can never be in this batch (terminal, wrong base, fork).
    infos = {}
    stackable = []
    for entry in members:
        info = pr_view_settled(cfg["repo"], entry["pr"], runner=gh_runner)
        if isinstance(info, dict):
            infos[_entry_pr(entry)] = info
            if info.get("headRefName"):
                entry["branch"] = info["headRefName"]
            state = str(info.get("state") or "").upper()
            if state in ("MERGED", "CLOSED"):
                result = "already-" + state.lower()
                _finish_batch_member(project, state_path, result, entry,
                                     sha=info.get("headRefOid"))
                outcomes.append({"pr": entry["pr"], "result": result})
                continue
            reason = refusal_reason(info, base)
            if reason:
                body = ("Merge queue: refusing this PR.\n\n"
                        f"{reason}\n\n"
                        "It stays out of the queue until it is retargeted "
                        "(base branch) or re-opened from a branch in this "
                        "repo.\n")
                _comment_pr(cfg["repo"], entry["pr"], body, gh_runner, log=log)
                _finish_batch_member(project, state_path, "refused", entry,
                                     error=reason)
                outcomes.append({"pr": entry["pr"], "result": "refused",
                                 "error": reason})
                continue
        stackable.append(entry)

    # Not enough left to be a batch: the ordinary single path decides.
    if len(stackable) < 2:
        for entry in stackable:
            outcomes.append(_single(entry, False))
        return outcomes

    try:
        worktree = ensure_worktree(cfg, root=root, git_runner=git_runner,
                                   base=base)
    except Exception as exc:
        log(f"merge-queue {project}: batch worktree failed: {exc}", "WARN")
        _release_batch(state_path, project, entries=stackable)
        return outcomes + [{"pr": e["pr"], "result": "retry",
                            "error": str(exc)} for e in stackable]

    branch = f"mq/batch-{int(time.time())}"
    _update_batch(state_path, project, stage="rebasing", branch=branch)
    start = _git(["checkout", "--detach", "--force", f"origin/{base}"],
                 worktree, git_runner)
    if start is None or start.returncode != 0:
        err = f"git checkout origin/{base} failed"
        _release_batch(state_path, project, entries=stackable)
        return outcomes + [{"pr": e["pr"], "result": "retry", "error": err}
                           for e in stackable]
    _git(["checkout", "-B", branch], worktree, git_runner)

    # 2. Rebase each member, in FIFO order, onto the growing combined branch.
    kept = []
    for entry in stackable:
        info = infos.get(_entry_pr(entry)) or {}
        err = _prepare_head(worktree, info, git_runner)
        if err:
            _take_batch_member(state_path, project, entry["pr"],
                               return_to="queue")
            outcomes.append({"pr": entry["pr"], "result": "retry",
                             "error": err})
            continue
        proc = _git(["rebase", branch], worktree, git_runner,
                    timeout=DEFAULT_GATE_TIMEOUT_S)
        if proc is None or proc.returncode != 0:
            conflicted = _conflicted_files(worktree, git_runner)
            _git(["rebase", "--abort"], worktree, git_runner)
            names = (", ".join(conflicted) if conflicted
                     else "(files not reported)")
            output = _tail(((proc.stdout or "") + (proc.stderr or ""))
                           if proc else "", 20)
            body = (f"Merge queue: rebase onto origin/{base} conflicted.\n\n"
                    f"Conflicted files: {names}\n\n"
                    f"{resolve_instructions(info.get('headRefName'), base)}\n"
                    f"{output}")
            if _finish_batch_member(project, state_path, "conflict", entry,
                                    conflicted=conflicted):
                _handback(entry, cfg, body, handback, gh_runner, log=log,
                          reason="rebase conflict", state_path=state_path,
                          project=project)
            log(f"merge-queue {project}: PR #{entry['pr']} conflict in "
                f"{names}", "WARN")
            outcomes.append({"pr": entry["pr"], "result": "conflict",
                             "conflicted": conflicted})
            continue
        _git(["checkout", "-B", branch], worktree, git_runner)
        kept.append(entry)

    if not kept:
        return outcomes

    # 3. One gate run on the combined tree; the diff is the union of the
    # members' diffs, so _resolve_gates selects the union of their legs.
    gates = _resolve_gates(cfg, worktree, git_runner, base=base, log=log)
    label = " ".join(f"#{e['pr']}" for e in kept)
    log(f"merge-queue {project}: batch start: {label} legs="
        + (" | ".join(gates) if gates else "none"), "INFO")
    _update_batch(state_path, project,
                  stage="gating" if gates else "merging")
    timeout_s = int(cfg.get("timeout_s") or DEFAULT_GATE_TIMEOUT_S)
    pseudo = {"pr": kept[0]["pr"]}
    for command in gates:
        log(f"merge-queue {project}: batch gate start: {command} "
            f"(budget {timeout_s}s)", "INFO")
        gate_pgids = []

        def _record(pid):
            gate_pgids.append(int(pid))
            _update_batch(state_path, project, pgid=int(pid), gate=command)

        try:
            with _GateLiveness(project, pseudo["pr"], command):
                verdict, output = _run_gate(
                    command, worktree, timeout_s,
                    cancel_check=lambda: _cancel_reason(
                        state_path, project, pseudo, cfg),
                    on_start=_record,
                    lifecycle_file=gate_lifecycle_file(project))
        finally:
            if gate_pgids:
                try:
                    _update_batch(state_path, project, pgid=None)
                except Exception:
                    pass
        if verdict == "cancelled":
            reason = (_cancel_reason(state_path, project, pseudo, cfg)
                      or "removed")
            _release_batch(state_path, project, entries=kept)
            return outcomes + [{"pr": e["pr"], "result": reason}
                               for e in kept]
        if verdict == "timeout":
            _release_batch(state_path, project, entries=kept, waiting=True)
            body = (
                "Merge queue: the batch gate ran out of its time budget.\n\n"
                f"Gate: {command}\n"
                f"Budget: {timeout_s}s (exceeded)\n\n"
                "This is NOT a test failure. Every PR in the batch is back in "
                "the wait list and will be looked at again on a later tick.\n"
                f"{output}")
            _handback(kept[0], cfg, body, handback, gh_runner, log=log,
                      create=False, state_path=state_path, project=project)
            log(f"merge-queue {project}: batch gate timed out after "
                f"{timeout_s}s: {command} (not a test failure)", "WARN")
            return outcomes + [{"pr": e["pr"], "result": "gate-timeout",
                                "gate": command, "timeout_s": timeout_s}
                               for e in kept]
        if verdict != "pass":
            # Cheap bisect: the ordinary single path names the culprit and
            # gives it the normal red handling; the rest still proceed.
            # No evidence sink here on purpose: a batch leg going red is not a
            # verdict on any one PR, and each `_single` below re-runs its own
            # gate, where the red branch archives that leg's raw window.
            log(f"merge-queue {project}: batch red -> singles", "WARN")
            _release_batch(state_path, project, entries=kept)
            for entry in kept:
                outcomes.append(_single(entry, False))
            return outcomes

    # 4. Green: per-PR rebase onto the then-current base, push, CI, merge.
    log(f"merge-queue {project}: batch green", "INFO")
    _release_batch(state_path, project, entries=kept)
    for entry in kept:
        outcome = _single(entry, True)
        outcomes.append(outcome)
        if outcome.get("result") == CI_PENDING_STAGE:
            # That PR now owns the single in-flight slot; the rest stay queued
            # for a later tick (or batch).
            break
    return outcomes


# ── tick ────────────────────────────────────────────────────────────────────

def _repo_groups(projects, names):
    """Group project names by canonical repo path (registry order first).

    Two registry entries with the same ``repo`` (``ecofire-bc`` and
    ``ecofire-pontaje``) are ONE queue for scheduling purposes: their entries
    are ordered together and only one PR per repo is claimed per tick.
    """
    groups = {}
    order = []
    for row in projects:
        key = repo_identity(row["repo"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        if row["name"] not in groups[key]:
            groups[key].append(row["name"])
    grouped = {name for members in groups.values() for name in members}
    for name in names:
        if name not in grouped:
            key = f"project:{name}"
            groups[key] = [name]
            order.append(key)
    return order, groups


def _decline(log, project, pr, reason):
    """One line naming the queued PR this tick did NOT claim, and why.

    A tick that leaves an eligible, enabled, unpaused FIFO untouched is allowed
    — something has to decide it — but it is not allowed to be silent about it.
    The 2026-11-23 incident had ~60 such ticks and zero lines: the queue looked
    healthy (`enabled: true`, `paused: false`, `in_flight: null`) and the log
    said nothing at all about PR #716 (t_8c461597).
    """
    log(f"merge-queue {project}: PR #{pr} not claimed: {reason}", "INFO")


def _skip_reason(cfg, ps):
    """The condition that makes this tick leave a project alone."""
    if cfg is None:
        return "no registry config for this project (its state is history only)"
    if ps.get("paused"):
        return "paused"
    return "merge-queue disabled for this project"


def _note_decline(declined, project, ps, cfg):
    """Record that ``project``'s FIFO head is being left behind this tick."""
    head = (ps.get("queue") or [None])[0]
    if not isinstance(head, dict) or head.get("pr") is None:
        return
    row = (project, head["pr"], _skip_reason(cfg, ps))
    if row not in declined:
        declined.append(row)


def _outcome_line(log, project, entry, outcome):
    """The one line every processed claim gets — including why it stopped.

    ``result`` alone is not a reason: ``-> retry`` says nothing about whether
    the branch would not resolve, the worktree would not build or ``gh`` died.
    The error ``_retry_or_drop`` already carries is printed with it.
    """
    detail = outcome.get("error")
    log(f"merge-queue {project}: PR #{entry['pr']} -> {outcome.get('result')}"
        + (f": {detail}" if detail else ""))


def _tick_failure(log, result, project, where, exc):
    """Announce and record a raise inside the tick.  Never raises itself.

    The tick has always been able to die on a transient — a ``gh`` probe that
    answers oddly, a kanban read that fails, a project whose registry row
    cannot be resolved — and the daemon entry point has always swallowed that
    exception into the stream file without ever writing a log line.  That is
    the reason the 2026-11-23 wedge could not be diagnosed from the daemon
    log: a raised tick and a tick that legitimately had nothing to do looked
    identical from the outside.  A raise is now named, with its traceback, at
    the moment it happens.
    """
    detail = f"{type(exc).__name__}: {exc}"
    result["errors"].append(f"{project}: {where}: {detail}")
    with contextlib.suppress(Exception):
        log(f"merge-queue {project}: {where} raised {detail}\n"
            f"{traceback.format_exc()}", "ERROR")


def _busy_reason(project, flight):
    """Why this project's FIFO head stays put: another PR owns the repo."""
    return (f"{project} is busy with PR #{flight.get('pr')} "
            f"(stage={flight.get('stage') or 'running'})")


def _inactive_reason(cfg, ps):
    """Why this project is not being processed right now, or ``None``.

    The three conditions the tick already tested (no registry entry, paused,
    disabled) were tested and then thrown away, so a queue that sat untouched
    for an hour gave the operator nothing to read.  Same test, kept this time.
    """
    if cfg is None:
        return "no registry entry — nothing to run"
    if ps.get("paused"):
        return "the project is paused"
    if not effective_enabled(cfg, ps):
        return "the queue is disabled for this project"
    return None


def _declined(log, doc, project, reason):
    """Say which queued PR was NOT claimed this tick, and why.

    A tick that passes over an eligible PR used to write nothing at all: on
    the 2026-11-23 wedge the stream ticked 30+ times with one eligible PR and
    produced zero merge-queue lines, which made a refused claim
    indistinguishable from a daemon that had stopped.  Only a project that
    actually has an entry is announced — an idle queue is the normal state and
    a 60s stream must not fill up with ``nothing to do``.
    """
    ps = _project_state(doc, project)
    head = None
    for bucket in ("queue", "waiting"):
        for cand in (ps.get(bucket) or []):
            if isinstance(cand, dict):
                head = cand
                break
        if head is not None:
            break
    if head is None:
        return
    log(f"merge-queue {project}: PR #{head.get('pr')} not claimed: {reason}",
        "DEBUG")


def tick(*, state_path=None, root=None, registry_path=None,
         git_runner=None, gh_runner=None, handback=None, auto_source=None,
         config_loader=None, log=None, now=None, kill_runner=None,
         pause=None):
    """One daemon tick: recover, auto-enqueue, process at most one PR per repo."""
    state_path = state_path or state_file()
    log = log or (lambda *a, **k: None)
    auto_source = auto_source or _discover_ready_cards
    config_loader = config_loader or project_config
    result = {"ok": True, "projects": {}, "processed": [], "errors": []}

    with _lock:
        doc = load_state(state_path)
        projects = load_projects(registry_path)
        names = [p["name"] for p in projects]
        # A project can still be paused/disabled in state after leaving the
        # registry; keep its queue visible but do not process it.
        names.extend(n for n in doc.get("projects", {}) if n not in names)
        names = list(dict.fromkeys(names))

        # Recover a run that died mid-flight: put it back at the head.
        recovered = []
        settled = []
        for name in names:
            ps = _project_state(doc, name)
            flight = ps.get("in_flight")
            if (isinstance(flight, dict)
                    and str(flight.get("stage") or "") == CI_PENDING_STAGE):
                # A pushed head waiting on CI is NOT a dead run: its claim is
                # live and this tick re-checks it in place. Recovering it would
                # re-rebase and re-gate work that is already pushed.
                continue
            if flight:
                # A launchd restart reparents the old gate to launchd instead
                # of killing it (its own session survives the daemon), and this
                # loop is the first thing a new daemon runs. Kill that group
                # BEFORE the entry goes back to the head and re-gates in the
                # same checkout, or two suites fight over one worktree.
                _reclaim_orphan_gate(flight, project=name, log=log,
                                     kill_runner=kill_runner, pause=pause)
                # The recorded group belongs to the run that just died; the
                # re-gated leg records its own.
                flight.pop("pgid", None)
                if _is_batch(flight):
                    # A batch is ONE claim: release every member back to the
                    # FIFO in its original order (nothing is half-merged yet).
                    ps["in_flight"] = None
                    for member in reversed(_batch_members(flight)):
                        if not any(
                                int(e.get("pr", 0))
                                == int(member.get("pr", 0))
                                for e in ps["queue"]):
                            ps["queue"].insert(
                                0, _entry_without_flight(member))
                    recovered.append(name)
                    continue
                ps["in_flight"] = None
                if flight.get(CANCEL_KEY):
                    # The operator removed this PR while its gate was live and
                    # the run died before the gate settled the deferred removal.
                    # Requeuing it here would silently undo the removal and put
                    # the PR back on a repo that was told to stop touching it,
                    # so the mark wins over the recovery (t_7cf67395).
                    settled.append(name)
                    log(f"merge-queue {name}: PR #{flight.get('pr')} was "
                        "removed while in flight; the claim is dropped, not "
                        "requeued", "INFO")
                else:
                    if not any(int(e.get("pr", 0))
                               == int(flight.get("pr", 0))
                               for e in ps["queue"]):
                        # The run that owned this claim is gone; the row that
                        # goes back to the FIFO is a plain entry again, and
                        # NOT the stage / pushed_sha / gate bookkeeping that a
                        # reader would mistake for a live claim (F3).
                        ps["queue"].insert(0, _entry_without_flight(flight))
                    recovered.append(name)
        if recovered or settled:
            save_state(doc, state_path)

        cfgs = {}
        enabled = {}
        for name in names:
            try:
                cfg = config_loader(name, registry_path)
            except Exception as exc:
                # One unreadable project config is that project's problem, not
                # the whole tick's: with no config it is simply not eligible,
                # and the reason is said out loud instead of ending the tick.
                _tick_failure(log, result, name, "project config", exc)
                cfg = None
            cfgs[name] = cfg
            ps = _project_state(doc, name)
            enabled[name] = effective_enabled(cfg, ps) if cfg is not None else False
            # No registry entry: nothing to run (state is just history).
            result["projects"][name] = _project_view(
                ps, cfg, enabled[name])

        order, groups = _repo_groups(projects, names)
        for key in order:
            members = groups[key]
            active = [n for n in members
                      if cfgs.get(n) is not None and enabled.get(n)
                      and not _project_state(doc, n).get("paused")]
            if not active:
                # Nothing on this repo may run right now, but its FIFO may be
                # full: name the PR that is sitting there and what decides it.
                declined = []
                for name in members:
                    _note_decline(declined, name, _project_state(doc, name),
                                  cfgs.get(name))
                for name, pr, why in declined:
                    _decline(log, name, pr, why)
                continue

            # Every tick, whether or not the FIFO is empty: a PR whose checks
            # went green while it sat in `waiting` must be able to re-enter the
            # queue. Auto-enqueue alone only runs on an EMPTY FIFO, which is
            # exactly the livelock this drain removes.
            #
            # The drain is network+git work, and a raise in it used to take the
            # whole tick — including every other repo — down with it, silently.
            # One repo's drain failing now costs that repo this tick only.
            drained = True
            for name in active:
                try:
                    _drain_waiting(name, cfgs[name], state_path=state_path,
                                   git_runner=git_runner, gh_runner=gh_runner,
                                   log=log, handback=handback)
                except Exception as exc:
                    _tick_failure(log, result, name, "wait-list drain", exc)
                    drained = False
                    break
            if not drained:
                continue
            doc = load_state(state_path)

            # The 1076 self-heal, on the SAME per-tick cadence as the drain:
            # a PR the queue dropped on a terminal red-ci has no other way
            # back — the 1073 capacity re-run only exists inside a live
            # claim, and auto-enqueue never sees a PR whose card left the
            # ready set. Contained like the drain: one repo's watch failing
            # costs that repo this tick only.
            for name in active:
                try:
                    _watch_red_dropped(name, cfgs[name],
                                       state_path=state_path,
                                       gh_runner=gh_runner, log=log)
                except Exception as exc:
                    _tick_failure(log, result, name, "red-drop watch", exc)

            # Auto-enqueue only when this repo's whole FIFO is empty, so a
            # shared repo never stacks new work in front of queued entries.
            if not any(_queue(doc, n) for n in active):
                candidates = {}
                for name in active:
                    try:
                        found = auto_source(cfgs[name],
                                            gh_runner=gh_runner) or []
                    except Exception as exc:
                        result["errors"].append(f"{name}: auto-enqueue: {exc}")
                        found = []
                    if found:
                        candidates[name] = found
                if candidates:
                    # Suppression probes are network reads, so do them BEFORE
                    # taking the file lock: a slow `gh` must not block the CLI.
                    snapshot = load_state(state_path)
                    allowed = {}
                    for name, found in candidates.items():
                        keep = [
                            cand for cand in found
                            if not _auto_enqueue_suppressed(
                                snapshot, name, cand, cfgs[name], gh_runner)
                        ]
                        if keep:
                            allowed[name] = keep
                    candidates = allowed
                if candidates:
                    # Fresh read under the lock: a CLI `add` that landed while
                    # auto-enqueue probed the network must survive this write.
                    with _file_lock():
                        doc = load_state(state_path)
                        for name, found in candidates.items():
                            ps = _project_state(doc, name)
                            q = ps["queue"]
                            for cand in found:
                                pr = int(cand["pr"])
                                if _hold_of(ps, pr) is not None:
                                    # Re-checked against the FRESH document: a
                                    # hold that landed during the network probe
                                    # wins (t_662753d6).
                                    continue
                                if _find_entry(q, pr) is not None:
                                    continue
                                waiting = _find_entry(ps["waiting"], pr)
                                if waiting is not None:
                                    # It just became green: return it to the
                                    # active FIFO rather than duplicating it.
                                    ps["waiting"].remove(waiting)
                                    q.append(waiting)
                                    continue
                                q.append({
                                    "pr": pr,
                                    "card": cand.get("card"),
                                    "assignee": cand.get("assignee"),
                                    "branch": cand.get("branch"),
                                    "enqueued_at": _now_iso(),
                                    "attempts": 0,
                                })
                        save_state(doc, state_path)

            # A pushed head whose CI is still pending KEEPS its in-flight claim
            # (stage `ci-pending`) and is re-checked here, in place, on every
            # tick. It is not released to `waiting` and re-gated later, and it
            # is not "recovered" as a dead run.
            ci_claim = None
            with _file_lock():
                doc = load_state(state_path)
                for idx, name in enumerate(members):
                    cfg = cfgs.get(name)
                    ps = _project_state(doc, name)
                    if (cfg is None or not effective_enabled(cfg, ps)
                            or ps.get("paused")):
                        continue
                    flight = ps.get("in_flight")
                    if (isinstance(flight, dict)
                            and str(flight.get("stage") or "")
                            == CI_PENDING_STAGE):
                        ci_claim = (idx, name, dict(flight))
                        break
            if ci_claim is not None:
                _, claim_name, entry = ci_claim
                cfg = cfgs[claim_name]
                _stream_stamp(project=claim_name, pr=entry["pr"],
                              stage=CI_PENDING_STAGE)
                lock_root = os.path.dirname(os.path.abspath(state_path))
                with _repo_lock(cfg["repo"], root=lock_root):
                    try:
                        outcome = _resume_ci_pending(
                            claim_name, cfg, entry, state_path=state_path,
                            git_runner=git_runner, gh_runner=gh_runner,
                            handback=handback, log=log)
                    except Exception as exc:
                        error = (f"{type(exc).__name__}: {exc}\n"
                                 f"{traceback.format_exc()}")
                        log(f"merge-queue {claim_name}: PR #{entry['pr']} "
                            f"raised:\n{error}", "ERROR")
                        outcome = _retry_or_drop(
                            None, state_path, claim_name, entry, error)
                result["processed"].append({"project": claim_name, **outcome})
                _outcome_line(log, claim_name, entry, outcome)
                doc = load_state(state_path)
                for name in members:
                    ps = _project_state(doc, name)
                    member_cfg = cfgs.get(name)
                    result["projects"][name] = _project_view(
                        ps, member_cfg,
                        effective_enabled(member_cfg, ps)
                        if member_cfg else False)
                    # One PR per repo per tick: whatever is queued behind the
                    # pushed head waits, and says so.
                    _declined(log, doc, name,
                              f"{claim_name} holds the claim "
                              f"(PR #{entry['pr']}, "
                              f"stage={CI_PENDING_STAGE})")
                continue

            # Claim the oldest entry across every project on this repo, under
            # the lock and on a FRESH read, so an operator's `add` between our
            # earlier save and this claim is not lost. Re-reading enabled and
            # paused also makes a pause/disable raced in during discovery win.
            declined = []
            batch = None
            with _file_lock():
                doc = load_state(state_path)
                best = None
                # A claim can also be live in ANOTHER process (a CLI or API
                # tick against the same ledger), which the recovery above
                # cannot see. One PR per repo per tick holds here too — and the
                # entry that has to wait is named instead of passed over.
                busy = {}
                for name in members:
                    flight = _project_state(doc, name).get("in_flight")
                    if (isinstance(flight, dict)
                            and flight.get("pr") is not None):
                        busy[name] = flight
                for idx, name in enumerate(members):
                    cfg = cfgs.get(name)
                    ps = _project_state(doc, name)
                    if (cfg is None or not effective_enabled(cfg, ps)
                            or ps.get("paused")):
                        # A pause/disable that raced in during discovery still
                        # owes the operator a line naming the PR it left queued.
                        _note_decline(declined, name, ps, cfg)
                        continue
                    if name in busy:
                        _declined(log, doc, name,
                                  _busy_reason(name, busy[name]))
                        continue
                    for pos, entry in enumerate(ps.get("queue") or []):
                        if _hold_of(ps, entry.get("pr")) is not None:
                            # A held entry stays put — an explicit `add` can put
                            # one here — and is never claimed, while the FIFO
                            # behind it still runs (t_662753d6).
                            continue
                        rank = (str(entry.get("enqueued_at") or ""), idx, pos)
                        if best is None or rank < best[0]:
                            best = (rank, name, pos, entry)
                if best is None:
                    # Nothing is queued, so this repo group is idle for this
                    # tick. The claim step deliberately does NOT reach into
                    # `waiting`.
                    #
                    # `_drain_waiting` ran above, on THIS tick, and probed every
                    # waiting entry with the same predicate `process_entry` uses
                    # (`_pr_ready`), so anything still in the wait list here was
                    # just proved not green. Reaching for it could only end one
                    # way: `process_entry` re-reads the PR, calls it not green,
                    # and bounces the entry straight back — a `checks not green;
                    # moved to the wait list` pair per tick, forever (PR #710 on
                    # 2.17.5 burned 16 of them, and the "round-robins to the
                    # back" this used to claim never happened: the entry keeps
                    # its `enqueued_at`, so the same oldest PR won every tick).
                    # The wait list has one door back into the FIFO — a green
                    # rollup in `_drain_waiting` — plus an explicit
                    # `hscc merge-queue add`, which is an operator retry.
                    pass
                else:
                    _, claim_name, pos, entry = best
                    ps = _project_state(doc, claim_name)
                    cfg = cfgs.get(claim_name) or {}
                    size = _batch_size(cfg)
                    if pos == 0 and size > 1:
                        # Opt-in batch: claim the first N eligible FIFO entries
                        # as ONE in-flight record. A held entry at the head
                        # keeps the ordinary single-claim path.
                        candidates = list(ps["queue"][:size])
                        if (len(candidates) >= 2
                                and not any(
                                    _hold_of(ps, e.get("pr")) is not None
                                    for e in candidates)):
                            del ps["queue"][:len(candidates)]
                            batch = {
                                "batch": True,
                                "stage": "claimed",
                                "pr": candidates[0]["pr"],
                                "prs": [_entry_without_flight(e)
                                        for e in candidates],
                                "started_at": _now_iso(),
                            }
                            ps["in_flight"] = batch
                    if batch is None:
                        # A fresh claim is a fresh attempt: whatever the row
                        # carried from an earlier round is dropped here too,
                        # so a ledger an older daemon poisoned cannot be
                        # re-claimed as a live pushed-head claim (F3).
                        entry = _entry_without_flight(ps["queue"].pop(pos))
                        ps["in_flight"] = entry
                    save_state(doc, state_path)
            # Outside the file lock: a log write must not extend how long the
            # CLI waits on the ledger (same rule as `_update_flight`'s stamp).
            for name, pr, why in declined:
                _decline(log, name, pr, why)
            if best is None:
                continue

            # The claim itself is a stage worth stamping: from this instant the
            # tick may spend the whole gate budget before it returns, and the
            # stream must not sit dark across it.  "claimed" until process_entry
            # reports a real stage of its own.
            _stream_stamp(project=claim_name,
                          pr=(batch or entry)["pr"], stage="claimed")

            cfg = cfgs[claim_name]
            # One lock per repo path: two project names on the same checkout
            # can never run a rebase/gate/push concurrently.
            lock_root = os.path.dirname(os.path.abspath(state_path))
            with _repo_lock(cfg["repo"], root=lock_root):
                try:
                    if batch is not None:
                        outcomes = _process_batch(
                            claim_name, cfg, batch, state_path=state_path,
                            root=root, git_runner=git_runner,
                            gh_runner=gh_runner, handback=handback, log=log)
                    else:
                        outcomes = [process_entry(
                            claim_name, cfg, entry, doc=doc,
                            state_path=state_path, root=root,
                            git_runner=git_runner, gh_runner=gh_runner,
                            handback=handback, log=log)]
                except Exception as exc:
                    error = (f"{type(exc).__name__}: {exc}\n"
                             f"{traceback.format_exc()}")
                    log(f"merge-queue {claim_name}: "
                        f"{(batch or entry)['pr']} raised:\n{error}", "ERROR")
                    if batch is not None:
                        # Never strand a half-claimed batch: every member the
                        # record still holds goes back to its FIFO position and
                        # the next tick retries. Members already merged/conflicted
                        # before the raise are no longer in the record.
                        fresh = _project_state(load_state(state_path),
                                               claim_name).get("in_flight")
                        if _is_batch(fresh):
                            members_left = _release_batch(state_path,
                                                          claim_name)
                            outcomes = [{"pr": e["pr"], "result": "error",
                                         "error": _capped_error(error)}
                                        for e in members_left]
                        elif isinstance(fresh, dict) and fresh.get("pr"):
                            # The batch already reached its per-PR phase.
                            outcomes = [_retry_or_drop(
                                None, state_path, claim_name, fresh, error)]
                        else:
                            outcomes = []
                    else:
                        outcomes = [_retry_or_drop(
                            doc, state_path, claim_name, entry, error)]
            for outcome in outcomes:
                result["processed"].append({"project": claim_name, **outcome})
                _outcome_line(log, claim_name, {"pr": outcome.get("pr")},
                              outcome)
            doc = load_state(state_path)
            for name in members:
                ps = _project_state(doc, name)
                member_cfg = cfgs.get(name)
                result["projects"][name] = _project_view(
                    ps, member_cfg,
                    effective_enabled(member_cfg, ps) if member_cfg else False)

        result["recovered"] = recovered
        # A tick that does no work is still a tick: stamp the ledger so the
        # surfaces can tell a live-but-idle daemon from a dead one.
        with _file_lock():
            doc = load_state(state_path)
            save_state(doc, state_path)
            result["generated_at"] = doc.get("generated_at")
    return result


def _project_view(ps, cfg, enabled=None):
    return {
        "enabled": (effective_enabled(cfg, ps) if enabled is None
                    else enabled),
        "enabled_source": enabled_source(cfg, ps),
        "default_enabled": bool((cfg or {}).get("default_enabled")),
        "default_reason": (cfg or {}).get("default_reason"),
        "paused": bool(ps.get("paused")),
        "queue": list(ps.get("queue") or []),
        "waiting": list(ps.get("waiting") or []),
        "held": [dict(h) for h in (ps.get("held") or [])
                 if isinstance(h, dict)],
        "in_flight": ps.get("in_flight"),
        "last": ps.get("last"),
        "repo": (cfg or {}).get("repo"),
        "gates": (cfg or {}).get("gates"),
    }


def _daemon_log(msg, level="INFO"):
    """Write one merge-queue line to the daemon log. Never raises.

    ``tick()`` defaults ``log`` to a no-op so an injected runner/test tick never
    writes the operator's log; the daemon's own entry point
    (:func:`check_merge_queue`) passes this instead, which is why the log used
    to have zero merge-queue lines. The path follows ``HSCC_HOME`` at call time,
    so a temp instance logs to its own root.
    """
    try:
        from . import daemon_ops
        root = _hscc_root()
        os.makedirs(root, exist_ok=True)
        daemon_ops.log(msg, level,
                       log_file=os.path.join(root, "daemon.log"),
                       pid_file=os.path.join(root, "daemon.pid"))
    except Exception:
        pass


def check_merge_queue():
    """Daemon stream entry: run one tick and stamp ``state/merge_queue.json``.

    Never raises. With no project enabled this is a cheap no-op that still
    stamps, so ``hscc verify`` never reports the stream dark.

    The stamp is NOT only this final write: ``tick()`` mirrors its claim and
    every stage transition onto the same file, and :class:`_GateLiveness`
    heartbeats it around each gate leg.  That is the whole point — a tick
    holding a claim can run for the full gate budget, and a stamp written only
    here would be hours late on a runner that is alive.
    """
    from .state import write_state
    try:
        result = tick(log=_daemon_log)
    except Exception as exc:
        # The stamp is not the only record. A tick that dies before it can claim
        # left ~60 ticks with zero lines in the daemon log and the reason only in
        # `state/merge_queue.json`, which `merge-queue status` never shows
        # (t_8c461597, measured 65 minutes).
        _daemon_log(f"merge-queue tick failed: {type(exc).__name__}: {exc}",
                    "ERROR")
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        write_state(STREAM_NAME, result)
    except Exception:
        pass
    return result
