"""Unit tests for the same-session pinning resolver (design §3.1).

Card t_fd031303: a function that maps a registered HSCC project to its NAMED
Hermes session id, reading the owning <project>-orch profile's state.db the
SAME way routes_orchestrator already does for ``--continue``. Both the CLI
chat path and the WS-relay path (and, in the follow-on card t_f731de64, the
gateway driver) resolve a project's session through this primitive so they
always agree on which session a project is.

These tests are hermetic but REAL where it matters: they build an actual
session store (``state_db_seam`` over the 1.0.2 public doors, t_2f46401d) at
a temp state.db — a genuine sqlite sessions table with a known session title
-> id — and a real temp flightdeck registry
describing a project, then exercise :func:`resolve_named_session_id` and the
``GET /v1/projects/{name}/session`` endpoint over loopback HTTP. No test
touches the operator's real registry, profile tree, or hermes serve.

Acceptance covered:
  * known session -> the correct session id is returned;
  * unknown project -> a distinct "not found" (UnknownProjectError on the
    function; 404 not_found on the endpoint, matching every other
    /v1/projects/{name} endpoint);
  * project with no session yet -> an HONEST no-session result (None on the
    function; has_session:false on the endpoint — never a fake id, never a
    crash).
"""
import os
import types
from pathlib import Path

import pytest

import api_server
import routes_orchestrator
import routes_session  # noqa: F401  (registers the new /session route)
# Must stay AFTER `import routes_orchestrator`: that import puts hscc-roles on
# sys.path (routes_orchestrator's _ROLES_DIR block), and `main_orch` is the
# resolver's owner of the main-orchestrator identity — the thing the three
# project-less cases below derive their expectation from instead of restating.
import main_orch
import state_db_seam
from hermes_gap import require_hermes_state
from routes_orchestrator import (
    OrchestratorError,
    UnknownProjectError,
    resolve_named_session_id,
)


# --------------------------------------------------------------------------- #
# Helpers: build a real temp registry + a real temp session store
# --------------------------------------------------------------------------- #

def _write_registry(tmp_path: Path, projects):
    """Write a temp flightdeck registry; return its path string."""
    lines = ["projects:"]
    for p in projects:
        lines.append(f"  - name: {p['name']}")
        lines.append(f"    repo: {p.get('repo')}")
        if p.get("board"):
            lines.append(f"    board: {p['board']}")
        if p.get("session"):
            lines.append(f"    session: {p['session']}")
    reg = tmp_path / "registry.yaml"
    reg.write_text("\n".join(lines) + "\n")
    return str(reg)


def _state_db(tmp_path: Path, name: str) -> Path:
    """Return ``<tmp_path>/<name>/state.db`` — a temp store with its own home.

    The DOOR law (t_711a587a, ported from the retired shim's ctor rule): the
    public write door takes a profile HOME — the parent directory of a real
    ``state.db`` — so an EMPTY sessions table can no longer be spelled
    ``empty.db``; the emptiness is in the data (no rows), never in the file
    name. Each store still gets its own dir so it cannot be confused with a
    sibling store in the same tmp_path.
    """
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    return home / "state.db"


def _make_empty_store(state_path: Path) -> None:
    """Create an existing-but-EMPTY store at ``state_path`` (then close).

    Gated (t_02c98915) here rather than on each test because every real-DB
    case in this file — the four resolver tests and the two endpoint tests —
    opens its state.db through these helpers, so a new one cannot appear
    ungated. The three tests that never touch a state.db (unknown project,
    no board, read failure) are unaffected and keep running on a thin
    interpreter.
    """
    require_hermes_state()
    store = state_db_seam.open_state_store(state_path)  # eager
    store.close()


def _open_store(state_path: Path, read_only: bool = False):
    """A production-shaped door (``ApiSessionStore``) over ``state_path``.

    t_711a587a part 2: the retired ``SessionDB(read_only=...)`` here became
    ``state_db_seam.open_profile_store`` — production's OWN door class,
    which owns the ``open_persistence_reader`` door on a read-only open
    (never creates/migrates/repairs) and the process-shared write door
    otherwise.
    """
    require_hermes_state()
    return state_db_seam.open_profile_store(state_path, read_only=read_only)


def _assert_store_answers_no_row(state_path: Path, title: str) -> None:
    """Pin that ``state_path`` is a REAL, readable, session-free store.

    ``resolve_named_session_id`` swallows a read failure and reports an honest
    ``None`` — the behaviour ``test_resolve_read_failure_is_no_session_not_fake``
    covers on purpose. So an outer ``sid is None`` cannot by itself tell "no such
    row" apart from "the store could not be read at all", and a case that only
    checks the former goes green on a broken store. Read the SAME title through
    the same seam the resolver uses and pin that it ANSWERS ``None`` instead of
    raising: that is the "no session yet" state under test.
    """
    db = _open_store(state_path)  # read-only, as the resolver reads
    try:
        assert db.resolve_session_by_title(title) is None
    finally:
        db.close()


def _seed_session(state_path: Path, title: str, session_id: str,
                  profile: str) -> None:
    """Create + title a real session in the temp state.db, then close it.

    The leg's ONE seeder shape (``state_db_seam.seed_state_db``): public
    write door + ``NewSession`` (full fields — ``profile_name`` stamped) +
    ``set_title``, no rows.
    """
    require_hermes_state()
    state_db_seam.seed_state_db(state_path, session_id, title, profile)


def _point_profile_db_at(monkeypatch, state_path: Path):
    """Make ``resolve_named_session_id`` read the temp state.db.

    The real ``_open_profile_session_db`` resolves the profile's directory via
    ``hermes_cli.profiles`` — the operator's tree, which tests must not touch.
    We swap it for an :class:`state_store.ApiSessionStore` bound to
    ``state_path`` — production's own door class, the same live seam shape
    the resolver consumes (that boundary function is itself covered by the
    rest of the suite). ``read_only`` is passed through, so the resolver
    reads through the reader door exactly as production does — never a
    writable door that could mask a store the real read path could not open.
    """
    def _open(profile, read_only=False):
        return _open_store(state_path, read_only=read_only)
    monkeypatch.setattr(routes_orchestrator, "_open_profile_session_db", _open)


def _configure_registry(running, registry_path: str) -> None:
    """Add the temp registry to the server's api.json so ``_registry_path``
    resolves to it (mirroring how a real deployment configures the registry)."""
    hscc_dir = Path(running.server.ctx.hscc_dir)
    hscc_dir.mkdir(parents=True, exist_ok=True)
    if hscc_dir.joinpath("api.json").exists():
        # merge to avoid clobbering an arbitrary existing config
        import json
        cfg = json.loads(hscc_dir.joinpath("api.json").read_text())
    else:
        cfg = {}
    cfg["registry"] = registry_path
    hscc_dir.joinpath("api.json").write_text(
        __import__("json").dumps(cfg))


# --------------------------------------------------------------------------- #
# Resolver function — direct unit tests
# --------------------------------------------------------------------------- #

def test_resolve_returns_real_session_id(tmp_path, monkeypatch):
    """Known session in a real temp state.db -> the correct session id."""
    reg = _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])
    state = tmp_path / "state.db"
    _seed_session(state, title="hscc", session_id="20260930_real_aaa",
                  profile="hscc-orch")
    _point_profile_db_at(monkeypatch, state)

    profile, title, sid = resolve_named_session_id("hscc", registry_path=reg)
    assert profile == "hscc-orch"
    assert title == "hscc"
    assert sid == "20260930_real_aaa"


def test_resolve_unknown_project_not_found(tmp_path):
    """Unknown project -> distinct UnknownProjectError (the 404 signal)."""
    reg = _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])
    with pytest.raises(UnknownProjectError):
        resolve_named_session_id("bogus", registry_path=reg)


def test_resolve_no_session_honest_none(tmp_path, monkeypatch):
    """Registered project, but the named session row doesn't exist yet ->
    honest no-session (None), never a fake id, never a crash.

    The store lives at ``<tmp>/profile-empty/state.db``, not ``empty-state.db``:
    the public write door takes a profile HOME (see
    :func:`_state_db`), and an honest no-session case is exactly that — a real
    store whose sessions table happens to be empty.
    """
    reg = _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])
    state = _state_db(tmp_path, "profile-empty")
    _make_empty_store(state)   # an existing but empty sessions table
    _assert_store_answers_no_row(state, "hscc")
    _point_profile_db_at(monkeypatch, state)

    profile, title, sid = resolve_named_session_id("hscc", registry_path=reg)
    assert profile == "hscc-orch"
    assert title == "hscc"
    assert sid is None


@pytest.fixture
def sealed_hscc_dir(tmp_path, monkeypatch):
    """Point ``HSCC_DIR`` at an empty dir so no operator-stored name leaks in.

    The main-orchestrator identity is read from ``~/.hscc/main-orchestrator.json``
    by ``main_orch.stored_name()``. Sealing the root makes the fallback
    (:data:`main_orch.DEFAULT_NAME`) deterministic, exactly as
    ``hscc-roles/tests/test_main_orch.py``'s ``hscc_dir`` fixture does, so these
    three cases answer the same way on a bootstrapped host and on a bare one.
    """
    root = tmp_path / "hscc"
    root.mkdir()
    monkeypatch.setenv("HSCC_DIR", str(root))
    return root


def test_resolve_projectless_identity_is_the_stored_main_orchestrator(
        tmp_path, monkeypatch, sealed_hscc_dir):
    """None / 'general' resolve to the ONE named main orchestrator (no session).

    PR #432 (`f1e2477e`, "roles: one named main orchestrator") amended this
    expectation: it retired the ``general-orch`` catch-all as the DEFAULT for a
    project-less request and made the bootstrap-stored main name (``general``
    while nothing is stored) the one identity for profile, session and board —
    ``changelog.d/t_c6eccd49.md`` is the contract text. The expectation is
    DERIVED from ``main_orch``, the owner of that identity, instead of restated
    as a literal here, so a rename cannot rot this pin the way #432 rotted the
    assertion it replaced.
    """
    reg = _write_registry(tmp_path, [])
    state = tmp_path / "state.db"
    _make_empty_store(state)
    _point_profile_db_at(monkeypatch, state)

    # The precondition the fallback case stands on (the fixture sealed it).
    assert main_orch.stored_name(hscc_dir=str(sealed_hscc_dir)) is None
    name = main_orch.main_name(hscc_dir=str(sealed_hscc_dir))
    assert name == main_orch.main_profile(hscc_dir=str(sealed_hscc_dir))
    assert name == "general"        # DEFAULT_NAME, spelled once, for the reader

    for proj in (None, "general"):
        profile, title, sid = resolve_named_session_id(proj, registry_path=reg)
        assert profile == name
        assert title == name
        assert sid is None


def test_resolve_projectless_identity_follows_a_stored_main_name(
        tmp_path, monkeypatch, sealed_hscc_dir):
    """The derived expectation above is not vacuous: store a name and it moves.

    Guards against the test passing because it hardcodes the default. #432's
    contract is "the stored name IS the identity", so a resolver that ignored
    the stored document must fail here even while the default case stays green.
    """
    reg = _write_registry(tmp_path, [])
    state = tmp_path / "state.db"
    _make_empty_store(state)
    _point_profile_db_at(monkeypatch, state)

    main_orch.store_name("ops", hscc_dir=str(sealed_hscc_dir),
                         registry_path="/nonexistent.yaml",
                         profiles_dir=str(tmp_path / "profiles"))
    assert main_orch.main_profile(hscc_dir=str(sealed_hscc_dir)) == "ops"

    for proj in (None, "general", "ops"):   # the stored name is also accepted
        profile, title, sid = resolve_named_session_id(proj, registry_path=reg)
        assert profile == "ops"
        assert title == "ops"
        assert sid is None


def test_resolve_explicit_legacy_general_orch_still_resolves_catch_all(
        tmp_path, monkeypatch, sealed_hscc_dir):
    """The half of #432 that is easy to lose: an EXPLICITLY named `general-orch`
    still resolves to the legacy catch-all, never to the main orchestrator.

    #432 removed `GENERAL_PROFILE`/`GENERAL_BOARD` as the DEFAULT for a
    project-less request but kept the legacy identity reachable for an existing
    install that still spells the old name (the resolver routes it through
    `orchestrators._legacy_general_identity()`). Dropping this case would delete
    the only coverage of that path in this leg — the sibling roles coverage is
    `hscc-roles/tests/test_main_orch.py::
    test_resolver_keeps_the_explicit_legacy_catch_all_working`, which checks the
    resolver dict, not this API-side 3-tuple.

    The literals here are deliberate. A pin that read `main_orch.
    LEGACY_GENERAL_PROFILE` would still pass if that constant were renamed while
    real installs keep calling `general-orch`, so this is the one assertion in
    the file that must spell the wire name. The grep guard
    (`hscc-roles/tests/test_main_orch.py::
    test_no_hardcoded_old_profile_or_board_literals_outside_resolver`) skips
    `tests/` paths, so it stays green.
    """
    reg = _write_registry(tmp_path, [])
    state = tmp_path / "state.db"
    _make_empty_store(state)
    _point_profile_db_at(monkeypatch, state)

    profile, title, sid = resolve_named_session_id("general-orch",
                                                   registry_path=reg)
    assert profile == "general-orch"
    assert title == "general"
    assert sid is None
    # Distinct from the main orchestrator: the legacy path must not have been
    # quietly folded onto the new one.
    assert profile != main_orch.main_profile(hscc_dir=str(sealed_hscc_dir))


def test_resolve_uses_registry_persisted_session_as_title(tmp_path, monkeypatch):
    """When the registry persists a non-default session id, it is used as the
    named-session TITLE to look up in state.db (the ``--continue`` arg)."""
    # Registry persists session id "hscc-thread-42" for the project.
    reg = _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc",
         "session": "hscc-thread-42"},
    ])
    state = tmp_path / "state.db"
    _seed_session(state, title="hscc-thread-42", session_id="sid-999",
                  profile="hscc-orch")
    _point_profile_db_at(monkeypatch, state)

    profile, title, sid = resolve_named_session_id("hscc", registry_path=reg)
    assert profile == "hscc-orch"
    assert title == "hscc-thread-42"
    assert sid == "sid-999"


def test_resolve_registry_no_board_is_orchestrator_error(tmp_path):
    """A registry project with no board cannot resolve -> OrchestratorError."""
    reg = _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc"},   # no board
    ])
    with pytest.raises(OrchestratorError):
        resolve_named_session_id("hscc", registry_path=reg)


def test_resolve_read_failure_is_no_session_not_fake(tmp_path, monkeypatch):
    """A state.db read failure is reported as no-session (None), never a fake
    id (defaulting to the project name would be exactly the fake the card
    bans)."""
    reg = _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])

    def _open_raises(profile, read_only=False):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(routes_orchestrator, "_open_profile_session_db",
                        _open_raises)

    profile, title, sid = resolve_named_session_id("hscc", registry_path=reg)
    assert sid is None
    assert profile == "hscc-orch"
    assert title == "hscc"


# --------------------------------------------------------------------------- #
# Endpoint — GET /v1/projects/{name}/session over loopback HTTP
# --------------------------------------------------------------------------- #

@pytest.fixture
def running(tmp_path):
    srv = types.SimpleNamespace()
    srv.server = api_server.create_server(hscc_dir=str(tmp_path),
                                          addr=("127.0.0.1", 0))
    srv.host, srv.port = srv.server.server_address[:2]
    import threading
    thread = threading.Thread(target=srv.server.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.server.shutdown()
    srv.server.server_close()


@pytest.fixture
def token(running):
    return api_server.load_token(running.server.ctx.hscc_dir)


def _get(running, token, path):
    import http.client
    conn = http.client.HTTPConnection(running.host, running.port, timeout=5)
    conn.request("GET", path, headers={"Authorization": "Bearer " + token})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    import json
    return resp.status, json.loads(raw) if raw else None


def test_endpoint_unknown_project_404(tmp_path, running, token):
    """Unknown project -> 404 not_found, matching /v1/projects/{name}."""
    _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])
    _configure_registry(running, str(tmp_path / "registry.yaml"))
    status, payload = _get(running, token, "/v1/projects/bogus/session")
    assert status == 404
    assert payload["error"]["code"] == "not_found"


def test_endpoint_no_session_honest(tmp_path, running, token, monkeypatch):
    """Known project with no session yet -> has_session false, no fake id.

    ``tmp_path`` doubles as this server's ``HSCC_DIR``, so the store goes under
    its own ``profile-empty/`` home rather than as ``empty.db`` beside the
    config — 1.0.2 requires that shape anyway (see :func:`_state_db`).
    """
    _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])
    _configure_registry(running, str(tmp_path / "registry.yaml"))
    state = _state_db(tmp_path, "profile-empty")
    _make_empty_store(state)
    _assert_store_answers_no_row(state, "hscc")
    _point_profile_db_at(monkeypatch, state)

    status, payload = _get(running, token, "/v1/projects/hscc/session")
    assert status == 200
    assert payload["project"] == "hscc"
    assert payload["profile"] == "hscc-orch"
    assert payload["session"] is None
    assert payload["has_session"] is False
    assert "not started" in payload["speak"]


def test_endpoint_known_session_returns_id(tmp_path, running, token,
                                           monkeypatch):
    """Known project with a session -> the REAL session id, has_session true."""
    _write_registry(tmp_path, [
        {"name": "hscc", "repo": "/tmp/hscc", "board": "hscc"},
    ])
    _configure_registry(running, str(tmp_path / "registry.yaml"))
    state = tmp_path / "state.db"
    _seed_session(state, title="hscc", session_id="20260930_ep_xyz",
                  profile="hscc-orch")
    _point_profile_db_at(monkeypatch, state)

    status, payload = _get(running, token, "/v1/projects/hscc/session")
    assert status == 200
    assert payload["project"] == "hscc"
    assert payload["profile"] == "hscc-orch"
    assert payload["session"] == "20260930_ep_xyz"
    assert payload["has_session"] is True
