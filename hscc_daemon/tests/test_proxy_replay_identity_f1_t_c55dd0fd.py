"""Replay verification proves IDENTITY, not port presence (AUDIT-proxy-watchdog F1).

WHY THIS EXISTS
---------------
``_proxy_replay_and_verify`` used to resolve its verdict with
``verified = owner is not None``: ANY listener on :4000 — foreign, untracked,
cmdline-irrelevant — made the detached replay VERIFIED. That single boolean is
consumed at the streak rule (``if r.get("verified") and ok: new_streak = 0``,
t_e2f9a9ad) and written as ``restart_state: verified`` on the durable row, so
an orphan that grabbed :4000 during a replay window ZEROED the failed-replay
streak and reported the tick OK while the replayed child silently bound
another port — the 2026-10-15 incident shape this file itself documents
(:2237-2239). Every other repair path proves identity first: the orphan
repair walks the owner's parent chain (:func:`_pid_ancestry_walk`), the adopt
accepts only PROXY_TRUSTED_KINDS, the reap refuses on an unreadable chain.
The standing rule the file states at :3182-3184 — "a FOREIGN listener is
still never trusted" — is what this pin holds the replay branch to.

THE THREE ARMS (AUDIT-proxy-watchdog LEFT-1: owner == recorded child OR a
bounded descendant; an owner with an unproven chain NEVER resolves verified)
-----------------------------------------------------------------------------
  * foreign owner (chain completes at a root without the replay child) ->
    NOT verified, and the row says WHY instead of falsely claiming the
    replay PID is listening;
  * unreadable table (``ppid`` stops answering) -> UNVERIFIED, the same
    tri-state posture as the orphan repair and the reap's kill guard —
    never silently green;
  * the positive control: an owner that IS a proven descendant of the
    replay child still resolves verified (this is not a ban on replays,
    it is a ban on strangers wearing their port).

SAFETY (the no-live rule, F5 of the same audit)
-----------------------------------------------
No child is ever spawned: ``_proxy_popen`` is replaced by a recording fake
AND the test asserts the fake was called — an argv never reaches a real
binary. No lsof, no real :4000, no real ``~/.hscc`` (the spawn log lands in
a tmp STATE_DIR), no launchctl, no ``~/.cache/sparkrun``.
"""

import pytest

from hscc_daemon import health
from hscc_daemon import state as state_mod

SPAWN_PID = 9100      # the detached replay child `_proxy_popen` "spawned"
OURS_CHILD = 9101     # a litellm child of that replay child (depth-1)
FOREIGN = 31337       # an untracked listener whose chain completes at a root
ORPHAN_CMD = "some-other-gateway --port 4000"


@pytest.fixture(autouse=True)
def no_operator_noise(monkeypatch):
    monkeypatch.setattr(health, "send_macos_notification",
                        lambda *a, **k: True)
    monkeypatch.setattr(health, "emit_event", lambda *a, **k: True)


@pytest.fixture
def spawn_calls(tmp_path, monkeypatch):
    """The F5 fence: `_proxy_popen` is a recorder; assert it was reached."""
    monkeypatch.setattr(state_mod, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(health, "_proxy_launch_env", lambda: {})
    calls = []

    def fake_popen(argv, **kw):
        calls.append(list(argv))
        return type("_Proc", (), {"pid": SPAWN_PID})()

    monkeypatch.setattr(health, "_proxy_popen", fake_popen)
    return calls


def _drive(listener_fn, ppid_fn=None):
    """One bounded replay with a manual clock (no real sleeps)."""
    return health._proxy_replay_and_verify(
        ["sparkrun", "proxy", "start", "--port", "4000"],
        wait_s=0, listener_fn=listener_fn, sleep_fn=lambda s: None,
        time_fn=(lambda: 0.0), ppid_fn=ppid_fn)


def test_foreign_owner_never_resolves_the_replay_verified(spawn_calls):
    # The F1 repro, pinned: an orphan HOLDS :4000 for the whole window. Its
    # chain completes at a root WITHOUT the replay child -> proven foreign.
    res = _drive(lambda: (FOREIGN, ORPHAN_CMD), ppid_fn=lambda pid: 1)
    assert res["verified"] is False
    assert res["ok"] is False
    assert res["identity"] == "foreign"
    # Presence is still reported honestly: the port is NOT free (this is not
    # the deadline-exceeded shape — the caller must not treat it as one).
    assert res["port_owner"] == FOREIGN
    assert res["proxy_down"] is False
    # The false identity line is gone from the row: no claim that the replay
    # PID "is listening" over a socket another process owns.
    assert "NOT PROVEN" in res["output"]
    assert f"owner PID {FOREIGN}" in res["output"]


def test_unreadable_chain_is_unverified_not_green(spawn_calls):
    # The tri-state posture shared with the orphan repair and the reap: a
    # table that stops answering is NOT proof of foreignness, and it is
    # never a licence to call the replay verified either.
    res = _drive(lambda: (FOREIGN, ORPHAN_CMD), ppid_fn=lambda pid: None)
    assert res["verified"] is False
    assert res["ok"] is False
    assert res["identity"] == "unverified"


def test_proven_descendant_of_the_replay_child_still_verifies(spawn_calls):
    # Positive control: the fleet's real shape is the replayed `sparkrun
    # proxy start` launching the uvx wrapper and a litellm child that binds
    # :4000 — a depth-1 descendant of the recorded replay PID. That stays
    # verified; only FOREIGN/UNVERIFIED lost the green.
    chain = {OURS_CHILD: SPAWN_PID}
    res = _drive(lambda: (OURS_CHILD, "litellm --config /tmp/x.yaml"),
                 ppid_fn=lambda pid: chain.get(pid))
    assert res["verified"] is True and res["ok"] is True
    assert "identity" not in res


def test_replay_child_itself_on_the_port_verifies(spawn_calls):
    # depth-0 arm: owner == the recorded replay PID.
    res = _drive(lambda: (SPAWN_PID, "sparkrun proxy start"),
                 ppid_fn=lambda pid: None)
    assert res["verified"] is True and res["ok"] is True


def test_a_replay_always_spawns_through_the_faked_popen(spawn_calls):
    # F5 discipline for this file's own rigs: the only spawn path is the
    # fake, and it MUST be the path taken.
    _drive(lambda: (None, None), ppid_fn=lambda pid: None)
    assert spawn_calls == [["sparkrun", "proxy", "start", "--port", "4000"]]
