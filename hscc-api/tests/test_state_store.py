"""state_store — the hscc-api state.db seam (t_8524b2aa).

Two layers, like the seam itself:

  * HERMETIC tests (no runtime door needed): the TUI classifier reuse, the
    create-race folding in ``ensure_titled_session``, the TUI scoping +
    read-only refusal in ``release_turn_lease_if_tui``, and the opener's
    fail-safe-to-None. These pin the seam's own decision rules, which the
    gateway driver tests intentionally no longer re-assert.
  * One REAL-DOOR case through the actual 1.0.2 store (gated
    ``hermes_gap.require_hermes_state``, t_02c98915): a seeded titled
    session comes back through ``get_session_by_title`` with the row keys
    the routes index (``id``, ``title``, the compression columns) — the
    row-shape contract behind ``_row_to_session`` / ``_session_bloat_verdict``.
"""

import types

import pytest

import state_store as ss
from hermes_gap import require_hermes_state


def _bare_store(read_only=False, holder=None, releases=None, coordination=None):
    """An ApiSessionStore with the door faked — the seam's decision rules
    without a store. ``holder`` is what the lease page read returns."""
    store = ss.ApiSessionStore.__new__(ss.ApiSessionStore)
    store.read_only = read_only
    store.closed = False
    store._gen = None
    if coordination is None:
        if releases is None:
            releases = []
        coordination = types.SimpleNamespace(
            release_turn_lease=lambda **kw: releases.append(kw))
    store._db = types.SimpleNamespace(coordination=coordination)
    store._read_tui_lease_holder = lambda session_id: holder
    return store


# --------------------------------------------------------------------------- #
# TUI classifier — the gateway's own, reused not re-derived
# --------------------------------------------------------------------------- #

def test_tui_classifier_is_the_gateways_own():
    """state_store does not re-derive holder parsing — it defers to
    gateway_driver._is_tui_turn_lease (whose full matrix is tested in
    test_gateway_driver.test_is_tui_turn_lease)."""
    import gateway_driver  # noqa: F401 — the deferral target must import here
    assert ss._is_tui_lease_holder("pid=9:turn=t:platform=tui") is True
    assert ss._is_tui_lease_holder("pid=9:turn=t:platform=telegram") is False
    # Fail-closed on nothing: a lease we cannot classify is never released.
    assert ss._is_tui_lease_holder(None) is False
    assert ss._is_tui_lease_holder("") is False


# --------------------------------------------------------------------------- #
# ensure_titled_session — the create-race fold
# --------------------------------------------------------------------------- #

class _Raise(Exception):
    pass


def _sessions_with(exc_type_name):
    exc = type(exc_type_name, (_Raise,), {})

    def create_exclusive(*args, **kwargs):
        raise exc("simulated race")
    return types.SimpleNamespace(create_exclusive=create_exclusive)


@pytest.mark.parametrize("race", ["SessionExists", "TitleConflict"])
def test_ensure_titled_session_folds_the_named_races(race):
    """The two named exclusive-create races fold to ("exists", None) — the
    verb's contract is nothing was written on either."""
    store = _bare_store()
    store._db = types.SimpleNamespace(sessions=_sessions_with(race))
    assert store.ensure_titled_session(
        "sid", source="cli", model="m", title="t") == ("exists", None)


def test_ensure_titled_session_propagates_any_other_error():
    store = _bare_store()
    store._db = types.SimpleNamespace(sessions=_sessions_with("OperationalError"))
    with pytest.raises(_Raise):
        store.ensure_titled_session("sid", source="cli", model="m", title="t")


def test_write_verbs_refuse_on_a_read_only_handle():
    ro = _bare_store(read_only=True)
    with pytest.raises(RuntimeError):
        ro.ensure_titled_session("sid", source="cli", model="m", title="t")
    with pytest.raises(RuntimeError):
        ro.clear_compression_latches("sid")
    with pytest.raises(RuntimeError):
        ro.release_turn_lease_if_tui("sid")


# --------------------------------------------------------------------------- #
# release_turn_lease_if_tui — TUI scoping + public-door release
# --------------------------------------------------------------------------- #

def test_release_only_for_a_tui_holder():
    releases = []
    store = _bare_store(holder="pid=9:turn=t:platform=tui", releases=releases)
    assert store.release_turn_lease_if_tui("sess-1") is True
    assert releases == [{"session_id": "sess-1",
                         "holder": "pid=9:turn=t:platform=tui"}]

    releases.clear()
    store = _bare_store(holder="pid=9:turn=t:platform=telegram",
                        releases=releases)
    assert store.release_turn_lease_if_tui("sess-1") is False
    assert releases == []

    store = _bare_store(holder=None, releases=releases)
    assert store.release_turn_lease_if_tui("sess-1") is False
    assert releases == []


def test_release_swallows_failures_never_raises():
    def _boom(**kw):
        raise RuntimeError("locked")
    store = _bare_store(holder="pid=9:turn=t:platform=tui",
                        coordination=types.SimpleNamespace(
                            release_turn_lease=_boom))
    assert store.release_turn_lease_if_tui("sess-1") is False


# --------------------------------------------------------------------------- #
# The opener — fail-safe to None, never a guess
# --------------------------------------------------------------------------- #

def test_opener_returns_none_for_an_unresolvable_profile():
    """A garbage profile name is the honest None (every caller's no-data
    branch). Needs the runtime to get as far as validate_profile_name —
    the gate also covers the thin-leg posture, where the module-level
    import path itself short-circuits to None, which is the same answer."""
    assert ss.open_profile_state("__no_such_profile__") is None


# --------------------------------------------------------------------------- #
# REAL 1.0.2 door — the row-shape contract
# --------------------------------------------------------------------------- #

def test_seeded_session_reads_back_with_route_row_keys(tmp_path):
    """Seed via the sanctioned state_db_seam (write door), read via the
    seam (reader door): get_session_by_title returns the stored row keyed
    like the routes index it (``id`` / ``title`` / the compression columns),
    None for an untitled query."""
    require_hermes_state()
    state_path = tmp_path / "state.db"
    import state_db_seam
    state_db_seam.seed_state_db(state_path, "s1", "demo", "p",
                                messages=[{"role": "user", "content": "hi"}])

    import persistence_assembly as pa
    store = ss.ApiSessionStore(pa, tmp_path, read_only=True)
    try:
        row = store.get_session_by_title("demo")
        assert row is not None
        assert row["id"] == "s1"
        assert row["title"] == "demo"
        for col in ("compression_failure_error", "compression_fallback_streak",
                    "compression_ineffective_count", "message_count",
                    "input_tokens", "started_at", "ended_at", "archived",
                    "pinned"):
            assert col in row, col
        assert store.get_session_by_title("absent") is None
        # get_messages forwards the paging kwargs (store-tail contract):
        msgs = store.get_messages("s1", after_id=0)
        assert [m["content"] for m in msgs] == ["hi"]
        assert store.get_messages("s1", latest=True, limit=1)[-1]["role"] \
            == "user"
    finally:
        store.close()


def test_ensure_titled_session_on_a_real_store(tmp_path):
    """The one-transaction verb against the real door: create reports
    created + is titled, a second call for the same title folds to exists,
    and resolve/list read it back like the routes expect."""
    require_hermes_state()
    import persistence_assembly as pa
    # The write door CREATES the store (ensure-session path: a fresh
    # profile legitimately has no state.db yet).
    store = ss.ApiSessionStore(pa, tmp_path)
    try:
        action, created = store.ensure_titled_session(
            "fresh-1", source="cli", model="orchestrator-model", title="proj")
        assert action == "created" and created == "fresh-1"
        assert store.resolve_session_by_title("proj") == "fresh-1"
        action2, _ = store.ensure_titled_session(
            "fresh-2", source="cli", model="orchestrator-model", title="proj")
        assert action2 == "exists"
        assert store.get_session_title("fresh-2") is None
        assert (store.get_session_by_title("proj") or {}).get("id") == "fresh-1"
    finally:
        store.close()
