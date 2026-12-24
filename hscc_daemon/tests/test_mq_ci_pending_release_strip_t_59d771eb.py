"""AUDIT t_a104d8ee F3: a released ci-pending claim must not carry its flight
fields onto the wait-list entry (fix card t_59d771eb).

The finding: every ci-pending RELEASE path hands the CLAIM dict to
``_requeue_waiting``, which appends it without dropping the fields that belong
to an in-flight claim (``stage``, ``pushed_sha``, ``ci_since``, ``ci_base``,
``pre_push_sha``, the gate bookkeeping). The tick keys its recovery and resume
blocks purely on ``stage == "ci-pending"``, and the claim step promotes the
entry verbatim into ``in_flight`` — so an entry that still LOOKS like a parked
claim is resumed instead of re-graded, on a ``pushed_sha`` that belongs to a
head which may no longer exist.

Law pinned here, in the release's own words: an entry that leaves the claim
slot is a plain queue entry again. Its validation is dead the moment it is
released; only a fresh grade may re-establish it.

The third case is not a bug-pin: the 24 h budget's ``enqueued_at`` is stamped
only at enqueue and never re-stamped by a re-queue, so the budget is TOTAL
queue time across wait-list rounds. That is the behaviour, and it is the
behaviour the ``waiting_budget_s`` docstring now states — pinned with no
xfail marker on purpose (a passing test under strict xfail is a red suite).
"""
import pytest

from hscc_daemon import merge_queue as mq

# Self-contained: the queue fixtures in ``test_merge_queue.py`` are
# module-private by design, and the two this repro needs are the ledger path
# and a one-project registry.
def _state(tmp_path):
    return str(tmp_path / "merge-queue-state.json")


def _registry(tmp_path, repo, *, name="alpha", gates=None, base_branch=None):
    path = tmp_path / "registry.yaml"
    mq_cfg = {"enabled": True}
    if gates is not None:
        mq_cfg["gates"] = gates
    if base_branch is not None:
        mq_cfg["base_branch"] = base_branch
    body = {"projects": [{"name": name, "repo": str(repo),
                          "merge_queue": mq_cfg}]}
    try:
        import yaml
        path.write_text(yaml.safe_dump(body, sort_keys=False))
    except ImportError:  # pragma: no cover - the daemon's deps carry yaml
        pytest.skip("PyYAML is required to write the registry fixture")
    return str(path)


#: What ``_update_flight`` writes onto a claim, plus what the push path
#: records around it. A plain queue/waiting entry has none of these.
FLIGHT_FIELDS = ("stage", "pushed_sha", "ci_since", "ci_base", "pre_push_sha",
                 "capacity_reruns", "pgid", "gate")


@pytest.fixture(autouse=True)
def _redirect_stream_state_dir(tmp_path, monkeypatch):
    """Keep every health-stream stamp inside ``tmp_path`` for this module.

    ``tick()`` stamps the stream from inside the run and ``STATE_DIR`` is an
    import-time constant in ``hscc_daemon.state``: unredirected, an invented
    PR number here would land as a real in-flight merge in ``~/.hscc/state``.
    """
    from hscc_daemon import state as daemon_state
    monkeypatch.setattr(daemon_state, "STATE_DIR", str(tmp_path / "state"))


def _poisoned_claim_entry(pr, *, pushed_sha, stage="ci-pending", card="t_x"):
    """An entry carrying exactly what a ci-pending release leaves today."""
    return {
        "pr": pr,
        "card": card,
        "branch": "wt/some-card",
        "enqueued_at": mq._now_iso(),
        "attempts": 0,
        "stage": stage,
        "pushed_sha": pushed_sha,
        "ci_base": "main",
        "ci_since": mq._now_iso(),
        "pre_push_sha": "f" * 40,
    }


def _plant(state, project, entries, *, source="queue"):
    """Put ``entries`` straight into one list of the ledger."""
    doc = mq.load_state(state)
    ps = mq._project_state(doc, project)
    ps[source] = list(entries)
    mq.save_state(doc, state)


def _view(**over):
    """A readable, non-draft OPEN PR view."""
    info = {"state": "OPEN", "headRefName": "wt/some-card",
            "mergeable": "MERGEABLE", "isDraft": False,
            "statusCheckRollup": [{"__typename": "CheckRun",
                                   "status": "COMPLETED",
                                   "conclusion": "SUCCESS"}]}
    info.update(over)
    return info


@pytest.mark.xfail(strict=True, reason="AUDIT t_a104d8ee F3: a ci-pending "
                   "release appends the CLAIM dict to the wait list — stage "
                   "and the stale pushed_sha survive the release")
def test_a_released_ci_pending_claim_is_stripped_of_its_flight_fields(
        tmp_path, monkeypatch):
    """F3: the release path re-appends a PLAIN entry, never the claim."""
    state = _state(tmp_path)
    pushed = "a" * 40
    # Plant the claim exactly as the daemon leaves one parked on CI.
    doc = mq.load_state(state)
    ps = mq._project_state(doc, "alpha")
    ps["in_flight"] = _poisoned_claim_entry(31, pushed_sha=pushed)
    mq.save_state(doc, state)

    # A THIRD sha: not the head we pushed, not the head we pushed from. Only a
    # foreign push reads this way, and the queue may no longer merge the SHA it
    # validated — so it releases the claim to the wait list.
    monkeypatch.setattr(mq, "pr_view_settled",
                        lambda repo, pr, runner=None: _view(
                            headRefOid="b" * 40))

    def no_runner(argv, **kwargs):
        raise AssertionError(f"no git/gh work is due on this path: {argv}")

    cfg = {"repo": str(tmp_path / "repo"), "base_branch": "main",
           "enabled_declared": True, "enabled": True}
    result = mq._resume_ci_pending("alpha", cfg, dict(ps["in_flight"]),
                                   state_path=state, git_runner=no_runner,
                                   gh_runner=no_runner,
                                   log=lambda *a, **k: None)

    assert result["result"] == "waiting", result
    ps = mq._project_state(mq.load_state(state), "alpha")
    assert ps["in_flight"] is None, ps
    assert [e["pr"] for e in ps["waiting"]] == [31], ps["waiting"]
    released = ps["waiting"][0]
    # The claim's identity survives — it is the claim's BOOKKEEPING that must not.
    assert released["pr"] == 31 and released["card"] == "t_x"
    assert released["branch"] == "wt/some-card"
    for field in FLIGHT_FIELDS:
        assert field not in released, (
            f"a released entry still reports {field}="
            f"{released[field]!r}: the next daemon reads it as a live "
            f"pushed-head claim")
    # `enqueued_at` is deliberately NOT one of them: the 24 h budget is TOTAL
    # queue time, so a wait-list round must never re-stamp it.
    assert released["enqueued_at"]


@pytest.mark.xfail(strict=True, reason="AUDIT t_a104d8ee F3: the claim step "
                   "promotes a poisoned FIFO entry verbatim into in_flight, "
                   "so a restart in the claim -> first stage-stamp window "
                   "resumes the merge off the STALE pushed_sha")
def test_a_claimed_entry_never_enters_in_flight_carrying_flight_fields(
        tmp_path, monkeypatch):
    """F3, the harm itself, driven through a real ``tick()``.

    The poisoned FIFO entry is not hypothetical: it is precisely what the
    release path leaves in the ledger today, and what a state file written by
    an older daemon already holds after an upgrade. The first head read raises
    — the window the finding names, one ``gh pr view`` wide, before
    ``process_entry`` gets as far as stamping ``stage="rebasing"`` — and the
    snapshot taken INSIDE that window is what a restarted daemon would read.
    """
    state = _state(tmp_path)
    registry = _registry(tmp_path, tmp_path / "repo", gates=["true"],
                         base_branch="main")
    pushed = "a" * 40
    _plant(state, "alpha", [_poisoned_claim_entry(32, pushed_sha=pushed)])

    seen = {}

    def raising_view(repo, pr, runner=None):
        flight = mq._project_state(mq.load_state(state),
                                   "alpha").get("in_flight") or {}
        seen["in_flight"] = dict(flight)
        raise RuntimeError("gh pr view died mid-claim")

    monkeypatch.setattr(mq, "pr_view_settled", raising_view)

    result = mq.tick(state_path=state, root=str(tmp_path / "queue"),
                     registry_path=registry,
                     git_runner=lambda argv, **kw: _no_git(argv),
                     log=lambda *a, **k: None)

    assert [row["pr"] for row in result["processed"]] == [32], result
    # The window was really hit: the entry was already the claim when it died.
    assert seen["in_flight"].get("pr") == 32, seen
    # Correct law: a fresh claim carries no flight bookkeeping, whatever the
    # entry it was promoted from carried.
    for field in FLIGHT_FIELDS:
        assert field not in seen["in_flight"], (
            f"the claim entered in_flight carrying {field}="
            f"{seen['in_flight'][field]!r} — a daemon restarting here reads "
            f"stage={seen['in_flight'].get('stage')!r} as a LIVE pushed-head "
            f"claim and decides on the stale pushed_sha")
    # And the retry that hands it back to the FIFO is a release too.
    ps = mq._project_state(mq.load_state(state), "alpha")
    assert [e["pr"] for e in ps["queue"]] == [32], ps
    for field in FLIGHT_FIELDS:
        assert field not in ps["queue"][0], ps["queue"][0]


def _no_git(argv):
    raise AssertionError(f"no git work is due before the first head read: "
                         f"{argv}")


def test_a_requeued_entry_keeps_its_enqueue_stamp_so_the_budget_is_total(
        tmp_path):
    """The 24 h budget is TOTAL queue time — a wait-list round re-stamps nothing.

    Not a bug-pin: this is today's behaviour AND the law the
    ``waiting_budget_s`` docstring states (it used to say "seconds an entry
    may stay in project's wait list", which is a different quantity). Pinned
    so a future re-stamp on re-queue — which would let a never-green PR sit in
    the queue forever — has to disagree with this test and the docstring.
    """
    state = _state(tmp_path)
    stamp = "2026-12-01T00:00:00+00:00"
    entry = _poisoned_claim_entry(33, pushed_sha="a" * 40)
    entry["enqueued_at"] = stamp
    doc = mq.load_state(state)
    ps = mq._project_state(doc, "alpha")
    ps["in_flight"] = entry
    mq.save_state(doc, state)

    mq._requeue_waiting(state, "alpha", entry)

    waiting = mq._project_state(mq.load_state(state), "alpha")["waiting"]
    assert [e["pr"] for e in waiting] == [33], waiting
    assert waiting[0]["enqueued_at"] == stamp, (
        "a wait-list round re-stamped enqueued_at: the expiry budget would "
        "restart every round and never expire a never-green PR")
