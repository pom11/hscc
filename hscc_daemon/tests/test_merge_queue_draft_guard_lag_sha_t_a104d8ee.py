"""AUDIT-REPRO t_a104d8ee (AUDIT-merge-queue finding F1) — NOT a fix.

Business logic (what SHOULD happen): when the merge-step draft guard's own
read cannot be answered, ``_settle_pushed_head`` HOLDS the validated claim
fail-closed (merge_queue.py:4868-4880). The held claim must carry
``pre_push_sha`` — the SHA GitHub called the head BEFORE our push — exactly
like every other hold in the same function (:4709-4711, :4747-4749,
:4783-4785, :4813-4815, :4828-4830), because
``_pushed_head_read_state`` (:4591-4605) needs it to classify a later
lagging read as ``"stale"`` (hold, re-poll) rather than a foreign push
``"moved"`` (release) — the #742/#761 false releases fixed by #778.
The guard hold instead reads ``entry.get("pre_push_sha")`` (:4875-4876):
true on the RESUME path (the entry IS the claim), empty on the DIRECT
post-push call from ``process_entry`` (:3689-3694), where the correct
value sits unused in the ``pre_push_sha`` parameter — and
``_hold_ci_pending`` skips falsy fields (:4581-4585).

Repro (fakes + a LOCAL throwaway git pair only — gh is a FakeGh, every
``gh`` call is asserted to go through the fake; no subprocess reaches a
real network binary; the repo conftest fence applies to this file):

  1. one full tick from a fresh FIFO entry to the guard hold — the claim
     lands WITHOUT the ``pre_push_sha`` field although the push really
     moved origin;
  2. a lagging head read on the next tick then FALSELY releases the
     validated claim ("head moved from the pushed ...");
  3. control: the SAME physical reads with the field recorded (what a
     normal hold writes) HOLD instead of releasing.

Run:
  HSCC_STATE_DIR=$(mktemp -d) python -m pytest -q \
    hscc_daemon/tests/test_merge_queue_draft_guard_lag_sha_t_a104d8ee.py

AUDIT REPRO CONVENTION (reviewer 18:53): the F1/F2 repro tests below assert
the CORRECT behaviour and carry a strict xfail marker — they sit xfailed
while the bug lives and flip green when the fix card lands; the fix PR
deletes the markers. The CONTROL test already asserted correct behaviour and
stays a plain green pin (a marker on it would redden as a strict XPASS).
"""
import subprocess

import pytest

from hscc_daemon import merge_queue as mq
from hscc_daemon.tests.test_merge_queue import (
    FakeGh, _git, _registry, _repo_pair, _state)


@pytest.fixture(autouse=True)
def _isolated_hscc_home(tmp_path, monkeypatch):
    """Same isolation the main queue module pins (t_cab1f418 + friends):
    the stream STATE_DIR (import-time constant) AND the HSCC_HOME root that
    ``_file_lock``/``add_to_queue`` resolve at call time."""
    from hscc_daemon import state as daemon_state
    monkeypatch.setattr(daemon_state, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HSCC_HOME", str(tmp_path / "hscc-home"))


def _gate_stub(monkeypatch):
    def gate(command, worktree, timeout_s, **extra):
        return "pass", ""

    monkeypatch.setattr(mq, "_run_gate", gate)


def _tick(tmp_path, registry, gh, state, log):
    return mq.tick(state_path=state, root=str(tmp_path / "queue"),
                   registry_path=registry, gh_runner=gh,
                   git_runner=subprocess.run, log=log)


def _drive_to_guard_hold(tmp_path, monkeypatch):
    """One full tick, direct path, to the draft-guard read-failed hold.

    The guard's own read is the THIRD ``pr_view_settled`` of the tick
    (pre-push grade read, post-push settle read, then the guard's — the
    same counter-shape the merge-module test at test_merge_queue.py:3613
    pins, extended by the two reads the direct path makes).
    """
    monkeypatch.setattr(mq, "HEAD_READ_POLL_DELAY_S", 0.0)
    pair = _repo_pair(tmp_path)
    registry = _registry(tmp_path, pair["repo"], gates=["true"])
    _gate_stub(monkeypatch)
    gh = FakeGh({41: {"headRefName": pair["branch"],
                      "headRefOid": pair["head"]}})
    state = _state(tmp_path)
    mq.add_to_queue("alpha", 41, card="t_a104d8ee", assignee="worker",
                    branch=pair["branch"], path=state)

    real = mq.pr_view_settled
    calls = {"n": 0}

    def _settled_view(repo, pr, runner=None):
        calls["n"] += 1
        if calls["n"] == 3:          # the guard's own read cannot answer
            return None
        return real(repo, pr, runner=runner)

    monkeypatch.setattr(mq, "pr_view_settled", _settled_view)
    logged = []
    result = _tick(tmp_path, registry, gh, state,
                   lambda msg, *a, **k: logged.append(msg))
    assert calls["n"] == 3, calls     # the guard really made its own read
    assert result["processed"][0]["result"] == "ci-pending", result
    # Every gh call went through the fake (no real gh binary was reached).
    assert gh.calls and all(c[0] == "gh" for c in gh.calls)

    ps = mq.load_state(state)["projects"]["alpha"]
    claim = ps["in_flight"]
    assert claim is not None and claim["pr"] == 41
    origin_sha = _git(pair["repo"], "rev-parse",
                      f"refs/remotes/origin/{pair['branch']}")
    assert origin_sha != pair["head"]          # the push really moved origin
    assert claim.get("pushed_sha") == origin_sha
    return pair, registry, gh, state, claim


@pytest.mark.xfail(strict=True, reason="AUDIT t_a104d8ee F1: direct-path "
                   "draft-guard hold drops the pre_push_sha it has in hand")
def test_guard_hold_on_the_direct_path_records_the_lag_sha(tmp_path,
                                                           monkeypatch):
    """CORRECT behaviour, tick 1 (finding F1): the direct-path guard hold
    RECORDS ``pre_push_sha`` — the ``pre_push_sha`` parameter of
    ``_settle_pushed_head`` it already has in hand — on the claim, exactly
    like every other hold in that function. Today it instead reads the
    FIFO ENTRY field, which the direct caller never fills (only a resumed
    claim carries it), and ``_hold_ci_pending`` skips falsy fields."""
    pair, _registry_path, _gh, _state_path, claim = \
        _drive_to_guard_hold(tmp_path, monkeypatch)
    assert claim.get("pre_push_sha") == pair["head"], claim


@pytest.mark.xfail(strict=True, reason="AUDIT t_a104d8ee F1: a lagging head "
                   "read after the field-less guard hold falsely releases "
                   "the validated claim")
def test_lagged_read_after_the_direct_hold_holds_the_claim(
        tmp_path, monkeypatch):
    """CORRECT behaviour, tick 2 (finding F1): after the fixed direct-path
    hold has recorded the lag sha, a head read still serving the pre-push
    sha classifies "stale" and HOLDS the validated claim (gates passed,
    head pushed) — no release, no re-grade from scratch. Today the missing
    field makes the same read a false "moved" release — the #742/#761
    class the #778 lag-fix exists to prevent."""
    pair, registry, _gh, state, _claim = \
        _drive_to_guard_hold(tmp_path, monkeypatch)

    # Next tick: GitHub still serving the PRE-push head (same lagged reads
    # across the whole poll window, like the CONTROL below).
    gh2 = FakeGh({41: {"headRefName": pair["branch"],
                       "headRefOid": pair["head"]}},
                 views={41: [{"headRefOid": pair["head"]} for _ in range(
                     1 + max(1, int(mq.HEAD_READ_POLL_ATTEMPTS)) + 2)]})
    logged2 = []
    result2 = _tick(tmp_path, registry, gh2, state,
                    lambda msg, *a, **k: logged2.append(msg))
    assert result2["processed"][0]["result"] == "ci-pending", result2
    ps = mq.load_state(state)["projects"]["alpha"]
    assert ps["in_flight"] is not None                   # claim HELD
    assert not any("head moved" in line for line in logged2), logged2


def test_control_same_reads_with_the_field_hold(tmp_path, monkeypatch):
    """CONTROL: the identical physical reads against the equivalent claim
    that DID record the lag sha (every other hold writes it) classify
    "stale" and HOLD the claim — the difference is only the field.

    NO xfail marker by design: this already asserts the correct
    behaviour and passes today (and after the fix); a strict marker on a
    passing test reddens it as an XPASS."""
    pair, registry, _gh, state, claim = \
        _drive_to_guard_hold(tmp_path, monkeypatch)

    # What a normal hold would have written for this exact push.
    doc = mq.load_state(state)
    doc["projects"]["alpha"]["in_flight"]["pre_push_sha"] = pair["head"]
    mq.save_state(doc, state)

    stale = {"headRefOid": pair["head"]}
    gh2 = FakeGh({41: {"headRefName": pair["branch"],
                       "headRefOid": pair["head"]}},
                 views={41: [dict(stale) for _ in range(
                     1 + max(1, int(mq.HEAD_READ_POLL_ATTEMPTS)) + 2)]})
    logged2 = []
    result2 = _tick(tmp_path, registry, gh2, state,
                    lambda msg, *a, **k: logged2.append(msg))
    assert result2["processed"][0]["result"] == "ci-pending", result2
    ps = mq.load_state(state)["projects"]["alpha"]
    assert ps["in_flight"] is not None                   # claim HELD
    assert not any("head moved" in line for line in logged2), logged2


# ── F2: the 24 h expiry pass is the one path that acts on a DRAFT ──────────


@pytest.mark.xfail(strict=True, reason="AUDIT t_a104d8ee F2: the expiry pass "
                   "drops a draft with a 'never went green' misdiagnosis "
                   "and an impossible re-add prescription")
def test_draft_waiting_expiry_never_misdiagnoses_the_draft(tmp_path):
    """CORRECT behaviour (finding F2): the expiry pass must never tell a
    DRAFT "its checks never went green" (a draft's CI typically never ran
    — that story is the misdiagnosis) nor prescribe
    ``hscc merge-queue add`` (``_pr_ready`` refuses drafts, so the
    prescription cannot work). Every other red-action path (:3793,
    :3966) refuses to touch a draft — "a comment there is noise".
    Whether the fix skips the draft on expiry or drops it with a
    draft-aware comment is the fix card's call; either way the comment
    must never misdiagnose. (Today: exactly one comment, saying both.)"""
    pair = _repo_pair(tmp_path)
    registry = _registry(tmp_path, pair["repo"], gates=["true"],
                         waiting_max_age_s=60)
    state = _state(tmp_path)
    doc = mq.load_state(state)
    ps = mq._project_state(doc, "alpha")
    ps["waiting"] = [{
        "pr": 51, "card": "t_draft", "assignee": "worker",
        "branch": pair["branch"],
        "enqueued_at": "2020-01-01T00:00:00+00:00",   # far past any budget
    }]
    mq.save_state(doc, state)

    gh = FakeGh({51: {"headRefName": pair["branch"],
                      "headRefOid": pair["head"]}},
                views={51: [{"isDraft": True}]})
    cfg = mq.project_config("alpha", registry_path=registry)
    logged = []
    moved = mq._drain_waiting("alpha", cfg, state_path=state,
                              git_runner=subprocess.run, gh_runner=gh,
                              log=lambda msg, *a, **k: logged.append(msg))
    assert moved == []                                   # never promoted
    for c in gh.calls:
        if c[:3] == ["gh", "pr", "comment"]:
            body = c[c.index("--body") + 1]
            assert "never went green" not in body, body
            assert "hscc merge-queue add alpha 51" not in body, body
