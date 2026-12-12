"""Tests for the bounded project digest — `flightdeck.core.digest` + the
`project digest <name>` command wiring.

The digest is a READABLE, BOUNDED synthesis of a project's archive history: per
session title / date range / message count / a short ``decision`` extract / the
resume line, sized for a few thousand tokens. These tests build a digest from a
TEMP archive dir with a few fake session ``.md`` files + an optional
``mapping.json``, asserting:

- the digest is bounded (total chars under a cap),
- per-thread fields are present (title / date-range / count / decision / resume),
- raw transcript bytes are NOT dumped wholesale,
- an env fault (unreadable Hermes runtime) renders as ``runtime_error``, never
  as an empty digest implying "no history".

Nothing touches the operator's real ``~/.hermes`` store: every archive dir and
runtime probe is injected.
"""

import argparse
import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from flightdeck.commands import project as project_cmd
from flightdeck.core import digest as digest_core


# --------------------------------------------------------------------------- #
# Fakes / helpers
# --------------------------------------------------------------------------- #

def _session_md(session_id, title, *, source="telegram", thread_id="8891",
                project="ecofire", started="2026-07-02 10:05:16 UTC",
                ended="2026-07-02 10:30:00 UTC", msgs=None, body=""):
    """One archive .md file in the exact shape archive.py writes."""
    if not body:
        body = (
            "**user** · 2026-07-02 10:05:16\n"
            "Let's fix the fire reporting pipeline.\n\n"
            "**assistant** · 2026-07-02 10:06:00\n"
            "Agreed. We'll deploy the new ingest service.\n"
        )
    count = msgs if msgs is not None else (body.count("**") // 2)
    return (
        f"# {title}\n"
        f"\n"
        f"- **session id**: `{session_id}`\n"
        f"- **source**: {source}\n"
        f"- **thread_id**: {thread_id}\n"
        f"- **project**: {project}\n"
        f"- **started**: {started}\n"
        f"- **ended**: {ended}\n"
        f"- **message count**: {count}\n"
        f"\n"
        f"---\n"
        f"\n"
        f"{body}\n"
    )


def _write_archive(tmp_path, project, files):
    """Write fake session .md files under ``<tmp>/<project>/``; return the dir."""
    d = tmp_path / project
    d.mkdir(parents=True, exist_ok=True)
    for i, (sid, title) in enumerate(files):
        (d / f"{sid}_{title.replace(' ', '_')}.md").write_text(
            _session_md(sid, title, started=f"2026-07-0{2+i} 10:00:00 UTC"),
            encoding="utf-8",
        )
    return d


def _write_big_file(tmp_path, project, sid="big", title="Big session"):
    """A session file with a huge tool-dump body (must NOT leak into the digest)."""
    d = tmp_path / project
    d.mkdir(parents=True, exist_ok=True)
    # 500 KB of tool dump — the digest must never surface this.
    dump = "tool {n} data\n" * 20000  # ~180 KB
    body = (
        "**user** · 2026-07-03 10:00:00\n"
        "Please summarise the deploy.\n\n"
        "**tool** · 2026-07-03 10:00:01\n"
        f"_tool: fs_read_\n{dump}\n\n"
        "**assistant** · 2026-07-03 10:00:02\n"
        "Deploy looks clean, no errors.\n"
    )
    (d / f"{sid}_{title}.md").write_text(_session_md(
        sid, title, started="2026-07-03 10:00:00 UTC",
        ended="2026-07-03 10:01:00 UTC", msgs=3, body=body,
    ), encoding="utf-8")
    return d


class _FakeReader:
    """Minimal public-door reader stand-in: ``messages.read_transcript(sid,
    request)`` returns that session's ACTIVE rows as wire-row dicts (``role``,
    ``content``, ``tool_calls``, ``active``) — the shape the door's
    ``TranscriptRow.as_wire_row()`` emits. ``close`` records teardown so the
    digest's try/finally is exercised."""

    def __init__(self, by_sid):
        self.closed = False
        self.reads = []

        class _Messages:
            def read_transcript(inner, sid, request=None):
                # Default request == the ACTIVE view: only active rows pass.
                self.reads.append(sid)
                return [dict(m) for m in by_sid.get(sid, []) if m.get("active", 1)]

        self.messages = _Messages()

    def close(self):
        self.closed = True


def _session_db_provider(by_sid):
    """The seam `build_digest(_session_db=...)` expects: a callable mirroring
    ``_open_default_store_reader(profile)`` returning the fake door reader.
    Returns ONE shared reader per build (like the production door: opened
    once for the whole session loop), exposed as ``.reader`` for assertions."""

    class Provider:
        def __init__(self):
            self.reader = _FakeReader(by_sid if by_sid is not None else {})

        def __call__(self, profile):
            assert profile == "default"
            return self.reader

    return Provider()


def _default_messages():
    # Mirrors the default `_session_md` body: one user + one assistant message.
    return [
        {"id": 1, "role": "user", "active": 1,
         "content": "Let's fix the fire reporting pipeline.",
         "tool_calls": [], "created_at": "2026-07-02 10:05:16"},
        {"id": 2, "role": "assistant", "active": 1,
         "content": "Agreed. We'll deploy the new ingest service.",
         "tool_calls": [], "created_at": "2026-07-02 10:06:00"},
    ]


def _digest_args(name="ecofire", archive_dir=None, json_=False, mapping_path=None,
                 session_db=None):
    return argparse.Namespace(
        name=name, archive_dir=archive_dir, mapping_path=mapping_path,
        json=json_, runtime_error_fn=None, session_db=session_db,
    )


# --------------------------------------------------------------------------- #
# Core digest — bounded, fields present
# --------------------------------------------------------------------------- #

def test_core_digest_fields_present(tmp_path):
    _write_archive(tmp_path, "ecofire", [
        ("s1", "Fire pipeline fix"),
        ("s2", "Deploy ingest service"),
    ])
    d = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=_session_db_provider({"s1": _default_messages(),
                                          "s2": _default_messages()}),
    )
    assert d["project"] == "ecofire"
    assert d["runtime_error"] is None
    assert len(d["sessions"]) == 2
    for e in d["sessions"]:
        assert e["title"]
        assert e["started"]           # date range start present
        assert e["resume"].startswith("hermes -p default --resume ")
        # decision is bounded to a short slice, never the whole body
        assert len(e["decision"]) <= digest_core.SLICE_MAX_CHARS
        # message_count comes from state.db ACTIVE rows, not the archive header
        assert e["message_count"] == 2
    assert d["total_messages"] == 4


def test_msg_count_reconciles_with_project_sessions(tmp_path):
    """message_count = COUNT(active=1 rows) — the exact number `project sessions`
    shows. Archival `** message count **` headers are IGNORED in favour of the
    state.db count, even when they disagree."""
    d = tmp_path / "ecofire"
    d.mkdir(parents=True, exist_ok=True)
    # Archive header claims 999; state.db has 3 active rows → digest must say 3.
    body = ("**user** · 2026-07-02 10:05:16\nFirst.\n\n"
            "**assistant** · 2026-07-02 10:06:00\nSecond.\n\n"
            "**user** · 2026-07-02 10:07:00\nThird.\n")
    (d / "s1_Mismatch.md").write_text(_session_md(
        "s1", "Mismatch", msgs=999, body=body,
        started="2026-07-02 10:00:00 UTC", ended="2026-07-02 10:07:00 UTC",
    ), encoding="utf-8")

    msgs = [
        {"id": 1, "role": "user", "active": 1, "content": "First.", "tool_calls": [],
         "created_at": "2026-07-02 10:05:16"},
        {"id": 2, "role": "assistant", "active": 1, "content": "Second.", "tool_calls": [],
         "created_at": "2026-07-02 10:06:00"},
        {"id": 3, "role": "tool", "active": 1, "content": "tool payload",
         "tool_calls": [], "created_at": "2026-07-02 10:06:01"},
        # an INACTIVE row must NOT count (matches sessions' active-where)
        {"id": 4, "role": "user", "active": 0, "content": "rewound/old", "tool_calls": [],
         "created_at": "2026-07-02 10:04:00"},
    ]
    dg = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=_session_db_provider({"s1": msgs}),
    )
    entry = dg["sessions"][0]
    assert entry["message_count"] == 3   # 3 active rows; inactive one excluded
    # the tool message is excluded from the decision (role not user/assistant)
    assert "tool payload" not in entry["decision"]
    # the inactive user row is excluded from the decision too
    assert "rewound/old" not in entry["decision"]


def test_decision_whitelist_excludes_all_leak_classes(tmp_path):
    """The decision whitelist must keep only genuinely human user/assistant
    words: tool/system rows, assistant-with-tool_calls (JSON leak), the active
    compaction notice, and inactive rows never surface in the digest."""
    d = tmp_path / "ecofire"
    d.mkdir(parents=True, exist_ok=True)
    (d / "s1_Whitelist.md").write_text(_session_md(
        "s1", "Whitelist", started="2026-07-02 10:00:00 UTC",
        ended="2026-07-02 10:10:00 UTC", msgs=6,
        body="**user** · 2026-07-02 10:00:00\nok\n",
    ), encoding="utf-8")

    msgs = [
        # INCLUDE: clean user / clean assistant
        {"id": 1, "role": "user", "active": 1, "content": "Hello.",
         "tool_calls": [], "created_at": "2026-07-02 10:00:00"},
        {"id": 2, "role": "assistant", "active": 1, "content": "Hi there.",
         "tool_calls": [], "created_at": "2026-07-02 10:00:01"},
        # EXCLUDE: assistant that carries tool_calls JSON (the leak vector)
        {"id": 3, "role": "assistant", "active": 1, "content": "",
         "tool_calls": [{"id": "c1", "name": "run_shell"}], "created_at": "2026-07-02 10:00:02"},
        # EXCLUDE: tool / system rows
        {"id": 4, "role": "tool", "active": 1, "content": "secret tool dump",
         "tool_calls": [], "created_at": "2026-07-02 10:00:03"},
        {"id": 5, "role": "system", "active": 1, "content": "system prompt pump",
         "tool_calls": [], "created_at": "2026-07-02 10:00:04"},
        # EXCLUDE: the active compaction notice (no flag marks it; match text)
        {"id": 6, "role": "assistant", "active": 1,
         "content": "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns...",
         "tool_calls": [], "created_at": "2026-07-02 10:00:05"},
        # EXCLUDE: inactive row
        {"id": 7, "role": "user", "active": 0, "content": "stale turn",
         "tool_calls": [], "created_at": "2026-07-02 10:00:00"},
    ]
    dg = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=_session_db_provider({"s1": msgs}),
    )
    decision = dg["sessions"][0]["decision"]
    assert "Hello." in decision
    assert "Hi there." in decision
    for leak in ("secret tool dump", "system prompt pump",
                 "[CONTEXT COMPACTION", "stale turn"):
        assert leak not in decision
    # count counts ALL active rows (incl. tool/system), matching `project sessions`
    assert dg["sessions"][0]["message_count"] == 6


def test_core_digest_is_bounded(tmp_path):
    # A session with a huge tool dump + long transcript must stay bounded.
    _write_big_file(tmp_path, "ecofire")
    # The leak scenario: an assistant row with tool_calls=set carries the huge
    # dump JSON. Whitelist must exclude it from the decision entirely.
    dump = "tool {n} data\n" * 20000
    big_msgs = [
        {"id": 1, "role": "user", "active": 1, "content": "Please summarise the deploy.",
         "tool_calls": [], "created_at": "2026-07-03 10:00:00"},
        {"id": 2, "role": "assistant", "active": 1, "content": "",
         "tool_calls": [{"id": "call_1", "name": "fs_read"}], "created_at": "2026-07-03 10:00:01"},
        {"id": 3, "role": "tool", "active": 1, "content": "_tool: fs_read_\n" + dump,
         "tool_calls": [], "created_at": "2026-07-03 10:00:01"},
        {"id": 4, "role": "assistant", "active": 1, "content": "Deploy looks clean, no errors.",
         "tool_calls": [], "created_at": "2026-07-03 10:00:02"},
    ]
    d = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=_session_db_provider({"big": big_msgs}),
    )
    text = digest_core.format_digest(d)
    assert len(text) <= digest_core.DIGEST_MAX_CHARS
    # The raw tool dump must NOT appear in the digest text at all.
    assert "tool {n} data" not in text
    assert "tool 0 data" not in text


def test_core_digest_decision_bounded_head_tail(tmp_path):
    """The decision extract keeps first+last user/assistant words, never all."""
    d = tmp_path / "ecofire"
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(
        f"**user** · 2026-07-02 10:{i:02d}:00\nmessage {i}\n\n"
        for i in range(12)
    )
    (d / "s1_Many.md").write_text(_session_md(
        "s1", "Many messages", started="2026-07-02 10:00:00 UTC",
        ended="2026-07-02 10:12:00 UTC", msgs=12, body=body,
    ), encoding="utf-8")
    msgs = [
        {"id": i + 1, "role": "user", "active": 1, "content": f"message {i}",
         "tool_calls": [], "created_at": f"2026-07-02 10:{i:02d}:00"}
        for i in range(12)
    ]
    digest = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=_session_db_provider({"s1": msgs}),
    )
    decision = digest["sessions"][0]["decision"]
    assert "message 0" in decision          # head present
    assert "message 11" in decision         # tail present
    # A middle message is omitted (the head+tail window), so the digest never
    # carries the full transcript — explicitly: not every message appears.
    assert "message 5" not in decision or "omitted" in decision


def test_core_digest_no_archive_dir_empty(tmp_path):
    """A project with no archive dir is genuine 'no history', NOT an error."""
    d = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path / "missing"),
        _runtime_error_fn=lambda: None,
        _session_db=_session_db_provider({}),
    )
    assert d["sessions"] == []
    assert d["runtime_error"] is None


# --------------------------------------------------------------------------- #
# Env fault vs data — an unreadable runtime is NOT empty history
# --------------------------------------------------------------------------- #

def test_core_digest_runtime_error_is_surfaced(tmp_path):
    """An unreadable Hermes runtime must render as runtime_error, never as a
    silent empty digest implying the project has no history."""
    d = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: "cannot import the Hermes runtime (test)",
    )
    assert d["runtime_error"]
    assert "cannot import" in d["runtime_error"]
    # The digest still carries the (empty) sessions list alongside the error,
    # but the caller distinguishes: error present == env fault, not no-data.


def test_cmd_digest_runtime_error_renders_and_exit_3(tmp_path, capsys):
    """The CLI renders an env fault distinctly and exits 3 — not 0 ('nothing')."""
    args = _digest_args("ecofire", archive_dir=str(tmp_path))
    # Command wiring forwards the injected runtime probe (here faked).
    args.runtime_error_fn = lambda: "cannot import the Hermes runtime (test)"
    rc = project_cmd.cmd_digest(args)
    out = capsys.readouterr().out
    assert rc == 3
    assert "cannot read session history" in out
    assert "cannot import the Hermes runtime" in out


def test_cmd_digest_runtime_error_json_exit_3(tmp_path, capsys):
    args = _digest_args("ecofire", archive_dir=str(tmp_path), json_=True)
    args.runtime_error_fn = lambda: "cannot import the Hermes runtime (test)"
    rc = project_cmd.cmd_digest(args)
    out = capsys.readouterr().out
    assert rc == 3
    payload = json.loads(out)
    assert payload["runtime_error"] and "cannot import" in payload["runtime_error"]


# --------------------------------------------------------------------------- #
# Command wiring — rendering + exit codes
# --------------------------------------------------------------------------- #

def test_cmd_digest_renders_all_fields(tmp_path, capsys):
    _write_archive(tmp_path, "ecofire", [
        ("s1", "Fire pipeline fix"),
        ("s2", "Deploy ingest service"),
    ])
    args = _digest_args("ecofire", archive_dir=str(tmp_path),
                        session_db=_session_db_provider(
                            {"s1": _default_messages(), "s2": _default_messages()}))
    # In normalized command execution build_digest runs the real probe; here we
    # inject a clean runtime so the test is deterministic.
    args.runtime_error_fn = lambda: None
    rc = project_cmd.cmd_digest(args)
    out = capsys.readouterr().out

    assert rc == 0
    assert "project ecofire — digest" in out
    assert "session(s)" in out
    # per-thread: title, dates, count, decision, resume
    assert "## Fire pipeline fix" in out or "## Deploy ingest service" in out
    assert "dates:" in out
    assert "messages:" in out
    assert "decided / outcome:" in out
    assert "hermes -p default --resume s1" in out
    assert "hermes -p default --resume s2" in out


def test_cmd_digest_json_is_clean(tmp_path, capsys):
    _write_archive(tmp_path, "ecofire", [("s1", "One session")])
    args = _digest_args("ecofire", archive_dir=str(tmp_path), json_=True,
                        session_db=_session_db_provider({"s1": _default_messages()}))
    args.runtime_error_fn = lambda: None
    rc = project_cmd.cmd_digest(args)
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["project"] == "ecofire"
    assert payload["runtime_error"] is None
    assert payload["sessions"][0]["resume"] == "hermes -p default --resume s1"


def test_cmd_digest_subcommand_registered():
    """`project digest` must be discoverable by the CLI."""
    from flightdeck.cli import build_parser
    import argparse as _argparse

    parser = build_parser()
    proj = None
    for a in parser._actions:
        if isinstance(a, _argparse._SubParsersAction):
            proj = a.choices.get("project")
            break
    assert proj is not None
    projsub = {}
    for a in proj._actions:
        if isinstance(a, _argparse._SubParsersAction):
            projsub = a.choices
    assert "digest" in projsub


# --------------------------------------------------------------------------- #
# Never a physical merge — the digest doesn't touch session state
# --------------------------------------------------------------------------- #

def test_digest_never_writes(tmp_path):
    """The digest is read-only: no files are created or mutated in the archive
    dir, no mapping.json is written, no real session DB is touched."""
    d = _write_archive(tmp_path, "ecofire", [("s1", "One")])
    before_files = sorted(p.name for p in d.iterdir())
    snapshot = {p.name: p.read_text(encoding="utf-8") for p in d.iterdir()}

    mapping = tmp_path / "proposals" / "mapping.json"
    provider = _session_db_provider({"s1": _default_messages()})
    digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path), mapping_path=str(mapping),
        _runtime_error_fn=lambda: None, _session_db=provider,
    )

    # The ONE door the digest opened was released on the way out.
    assert provider.reader.closed is True
    assert provider.reader.reads == ["s1"]

    assert sorted(p.name for p in d.iterdir()) == before_files
    for p in d.iterdir():
        assert p.read_text(encoding="utf-8") == snapshot[p.name]
    # The binding store was NOT created by a read-only digest.
    assert not mapping.exists()


# --------------------------------------------------------------------------- #
# The public storage door — REAL reader over a REAL temp store (t_6925daa4)
# --------------------------------------------------------------------------- #
#
# digest.py no longer imports hermes_state/SessionDB: production reads go
# through persistence_assembly (profile_scope + open_persistence_reader) and
# the store's messages.read_transcript. These tests exercise THAT code, not a
# fake — the same posture as test_session_discovery's real-SessionDB proofs,
# ported to the public door.

try:
    import persistence_assembly as _assembly  # noqa: F401  (the probe IS the import)
    _DOOR_ERROR = None
except Exception as _exc:  # noqa: BLE001 — the exception IS the report
    _DOOR_ERROR = f"{type(_exc).__name__}: {_exc}"


def _require_door():
    """Skip the calling test when this interpreter cannot host the door."""
    if _DOOR_ERROR is not None:
        pytest.skip("persistence/persistence_assembly not importable on this "
                    f"interpreter ({_DOOR_ERROR}) — needs the hermes-agent "
                    "runtime, not just pytest (t_02c98915 posture)")


def _seed_temp_store(home):
    """Create + seed a store under ``home`` via the PUBLIC writer door.

    session ``tg-rt`` gets 2 active rows (one user, one assistant) plus one
    assistant row carrying ``tool_calls``. Returns the session id.
    """
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession

    scope = _assembly.profile_scope(home=home)
    store = _assembly.open_persistence(scope, eager=True)
    try:
        store.sessions.create(NewSession(session_id="tg-rt", source="telegram"))
        store.messages.append("tg-rt", NewMessage(role="user", content="fix the pipeline"))
        store.messages.append("tg-rt", NewMessage(role="assistant", content="deployed, green"))
        store.messages.append("tg-rt", NewMessage(
            role="assistant", content="", tool_calls=(
                {"id": "c1", "type": "function",
                 "function": {"name": "terminal", "arguments": "{}"}},)))
    finally:
        store.close()
    return "tg-rt"


def test_real_door_round_trip_over_temp_store(tmp_path):
    """THE sanctioning proof: the production read path — digest's
    ``_open_default_store_reader`` + ``_read_active_transcript`` — over a REAL
    store created through the public writer door. No hermes_state anywhere.
    """
    _require_door()
    home = tmp_path / "home"
    home.mkdir()
    _seed_temp_store(home)
    d = _write_archive(tmp_path, "ecofire", [("tg-rt", "Real door session")])

    scope = _assembly.profile_scope(home=home)
    digest = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=lambda profile: digest_core._open_default_store_reader(scope),
    )

    assert digest["runtime_error"] is None
    assert len(digest["sessions"]) == 1
    e = digest["sessions"][0]
    # ALL appended rows are ACTIVE — the count is what the store holds, read
    # through the public door by the production reader.
    assert e["message_count"] == 3
    assert e["decision"]  # non-empty
    # The decision whitelist still bites on REAL rows: the tool_calls-carrying
    # assistant row never surfaces, and no raw tool-call JSON leaks.
    assert "terminal" not in e["decision"]
    assert "fix the pipeline" in e["decision"]
    assert "deployed, green" in e["decision"]
    assert d is not None  # the archive dir was the digest source, untouched


def test_real_door_reader_is_read_only(tmp_path):
    """Two digest reads over the same store agree, and the digest wrote
    nothing: the store file's bytes are unchanged across the reads (a reader
    door cannot create/mutate — this pins that the digest never tries)."""
    _require_door()
    home = tmp_path / "home"
    home.mkdir()
    _seed_temp_store(home)
    _write_archive(tmp_path, "ecofire", [("tg-rt", "Real door session")])

    db_file = home / "state.db"
    before = db_file.read_bytes()

    scope = _assembly.profile_scope(home=home)
    run = lambda: digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=lambda profile: digest_core._open_default_store_reader(scope),
    )
    first, second = run(), run()
    assert first["runtime_error"] is None and second["runtime_error"] is None
    assert first["total_messages"] == second["total_messages"] == 3
    assert db_file.read_bytes() == before


def test_missing_store_is_runtime_error_never_no_history(tmp_path):
    """An absent store is indistinguishable from an unopenable one through a
    reader door — the digest says so (runtime_error, exit-3 class), and the
    door's reader-open creates nothing on disk."""
    _require_door()
    missing_home = tmp_path / "no-home"
    missing_home.mkdir()
    _write_archive(tmp_path, "ecofire", [("s1", "One")])

    scope = _assembly.profile_scope(home=missing_home)
    d = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None,
        _session_db=lambda profile: digest_core._open_default_store_reader(scope),
    )
    assert d["runtime_error"]
    assert "cannot read the session store" in d["runtime_error"]
    assert d["sessions"][0]["message_count"] == 0  # defaults, but SHOUTED about
    assert not (missing_home / "state.db").exists()


def test_door_import_fault_names_the_door(monkeypatch):
    """With the door unimportable the default probe reports the honest env
    fault and names the public door — never an empty digest."""
    import builtins

    real_import = builtins.__import__

    def _blocked(name, *a, **k):
        if name in ("persistence", "persistence_assembly"):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    fault = digest_core._door_import_fault()
    assert fault and "public storage interface" in fault
    assert "persistence_assembly" in fault


def test_open_failure_surfaces_as_runtime_error(tmp_path):
    """A reader-provider that fails to open is a failed LOOK: runtime_error,
    count defaults stay 0, nothing implies 'the project has no history'."""
    _write_archive(tmp_path, "ecofire", [("s1", "One")])

    def _boom(profile):
        raise RuntimeError("store locked")

    d = digest_core.build_digest(
        "ecofire", archive_dir=str(tmp_path),
        _runtime_error_fn=lambda: None, _session_db=_boom,
    )
    assert d["runtime_error"] and "cannot read the session store" in d["runtime_error"]
    assert "store locked" in d["runtime_error"]
    assert d["sessions"][0]["message_count"] == 0


# --------------------------------------------------------------------------- #
# No-ANSI regression — the converted `project digest` must degrade to plain
# --------------------------------------------------------------------------- #

def _no_ansi(fn):
    """Run ``fn()`` with stdout redirected to a non-tty StringIO (a pipe) and
    assert no ANSI escape sequence leaks into the captured output."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        fn()
    out = buf.getvalue()
    assert "\x1b[" not in out, f"ANSI escape found in piped output: {out!r}"
    assert "\x1b" not in out, f"ANSI escape found in piped output: {out!r}"
    return out


class TestNoAnsiDigest:
    def test_human_view_is_plain(self, tmp_path):
        _write_archive(tmp_path, "ecofire", [("s1", "Fire pipeline fix")])
        args = _digest_args("ecofire", archive_dir=str(tmp_path),
                            session_db=_session_db_provider(
                                {"s1": _default_messages()}))
        args.runtime_error_fn = lambda: None
        out = _no_ansi(lambda: project_cmd.cmd_digest(args))
        # the digest content is intact under the themed panel, plain, no ANSI
        assert "project ecofire — digest" in out
        assert "## Fire pipeline fix" in out

    def test_json_stays_clean(self, tmp_path):
        _write_archive(tmp_path, "ecofire", [("s1", "One session")])
        args = _digest_args("ecofire", archive_dir=str(tmp_path), json_=True,
                            session_db=_session_db_provider(
                                {"s1": _default_messages()}))
        args.runtime_error_fn = lambda: None
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = project_cmd.cmd_digest(args)
        out = buf.getvalue()
        assert rc == 0
        assert "\x1b[" not in out
        payload = json.loads(out)
        assert payload["project"] == "ecofire"
        assert payload["sessions"][0]["resume"] == "hermes -p default --resume s1"
