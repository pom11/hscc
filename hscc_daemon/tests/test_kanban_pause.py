"""hscc kanban pause/resume/paused/enforce — fake hermes CLI, tmp state + config."""

import json

import pytest

from hscc_daemon import kanban_pause as kp

#: Pristine loader reference: the autouse fixture below re-binds
#: kp._load_repl_inject, and a function-scoped monkeypatch undo would undo
#: every pin at once — the one test that must reach the REAL sibling module
#: uses this captured reference instead.
_REAL_LOAD_REPL = kp._load_repl_inject


class FakeHermes:
    """In-memory boards driven through the same argv the module sends."""

    def __init__(self, boards):
        self.boards = {b: {c: dict(s) for c, s in cards.items()} for b, cards in boards.items()}
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        board, verb, rest = args[1], args[2], args[3:]
        cards = self.boards[board]

        class R:
            returncode, stdout, stderr = 0, "", ""
        r = R()
        if verb == "list":
            r.stdout = json.dumps([{"id": i, "status": c["status"]} for i, c in cards.items()])
        elif verb == "reclaim":
            assert cards[rest[0]]["status"] == "running"
            cards[rest[0]]["status"] = "ready"
        elif verb == "block":
            assert rest[0] == "--kind"              # --kind must precede the id (argparse)
            cid = rest[2]
            if cards[cid]["status"] in ("todo", "triage"):
                r.returncode = 1
            else:
                cards[cid]["status"] = "blocked"
        elif verb == "unblock":
            cid = rest[0]
            if cards[cid]["status"] != "blocked":
                r.returncode = 1
            else:
                cards[cid]["status"] = "todo" if cards[cid].get("parents_open") else "ready"
        return r


@pytest.fixture(autouse=True)
def _no_real_inject(monkeypatch):
    """Never type into a real tmux pane from a test.

    t_75f17c83: the shell-out to ~/bin/hermes-inject is GONE — _inject now
    loads the repl_inject MODULE (the sibling hscc-api dir IS importable from
    this checkout, so without a pin a test could reach the real module and,
    past its seam-guard, the real tmux). The default pin makes the module
    "unavailable", which is the honest no-pane outcome for every test that
    doesn't care about delivery; tests that do install their own stub loader
    afterwards (a later monkeypatch of the same attribute wins).
    """
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_cron(monkeypatch):
    """Never touch a real profile's cron jobs from a test."""
    class R:
        returncode, stdout, stderr = 0, "No scheduled jobs.\n", ""
    monkeypatch.setattr(kp, "_run_cron", lambda profile, args: R())


@pytest.fixture
def env(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("model:\n  default: x\nkanban:\n  max_in_progress: 10\n  auto_decompose: true\n"
                   "  auto_decompose_per_tick: 3\nother:\n  auto_decompose: true\n")
    return {"state_path": str(tmp_path / "paused.json"), "config_path": str(cfg), "cfg": cfg}


def _boards():
    return FakeHermes({
        "low": {"r1": {"status": "running"}, "q1": {"status": "ready"},
                "t1": {"status": "todo"}, "b1": {"status": "blocked"},
                "x1": {"status": "triage"}, "d1": {"status": "done"}},
        "high": {"r9": {"status": "running"}}})


def test_pause_holds_running_and_ready_only(env):
    h = _boards()
    rep = kp.pause(["low"], "priority", run=h, state_path=env["state_path"],
                   config_path=env["config_path"], now=100)
    assert sorted(rep["low"]["held"]) == ["q1", "r1"] and rep["low"]["triage"] == ["x1"]
    low = h.boards["low"]
    assert low["r1"]["status"] == low["q1"]["status"] == "blocked"
    assert low["t1"]["status"] == "todo" and low["b1"]["status"] == "blocked"
    assert h.boards["high"]["r9"]["status"] == "running"       # other boards untouched
    reclaim_at = next(i for i, c in enumerate(h.calls) if c[2] == "reclaim")
    assert h.calls[reclaim_at + 1][2] == "block"                # reclaim then block, same card
    st = kp.load_state(env["state_path"])
    assert {c["id"]: c["was"] for c in st["low"]["cards"]} == {"r1": "running", "q1": "ready"}
    assert st["_auto_decompose_was"] is True
    text = env["cfg"].read_text()
    assert "  auto_decompose: false\n" in text and "other:\n  auto_decompose: true" in text


def test_resume_releases_exactly_the_paused_cards_and_restores_decompose(env):
    h = _boards()
    kp.pause(["low"], run=h, state_path=env["state_path"], config_path=env["config_path"])
    h.boards["low"]["q1"]["parents_open"] = True
    rep = kp.resume(["low"], run=h, state_path=env["state_path"], config_path=env["config_path"])
    assert sorted(rep["low"]["released"]) == ["q1", "r1"]
    assert h.boards["low"]["r1"]["status"] == "ready" and h.boards["low"]["q1"]["status"] == "todo"
    assert h.boards["low"]["b1"]["status"] == "blocked"         # pre-pause block stays
    assert kp.load_state(env["state_path"]) == {}
    assert "  auto_decompose: true\n" in env["cfg"].read_text()


def test_decompose_stays_off_until_the_last_board_resumes(env):
    h = FakeHermes({"a": {"x": {"status": "ready"}}, "b": {"y": {"status": "ready"}}})
    kw = dict(run=h, state_path=env["state_path"], config_path=env["config_path"])
    kp.pause(["a"], **kw)
    kp.pause(["b"], **kw)
    kp.resume(["a"], **kw)
    assert "  auto_decompose: false\n" in env["cfg"].read_text()
    kp.resume(["b"], **kw)
    assert "  auto_decompose: true\n" in env["cfg"].read_text()


def test_decompose_left_off_if_it_was_off(env):
    env["cfg"].write_text("kanban:\n  auto_decompose: false\n")
    h = FakeHermes({"a": {"x": {"status": "ready"}}})
    kw = dict(run=h, state_path=env["state_path"], config_path=env["config_path"])
    kp.pause(["a"], **kw)
    kp.resume(["a"], **kw)
    assert env["cfg"].read_text() == "kanban:\n  auto_decompose: false\n"


def test_enforce_holds_new_cards_on_paused_boards_only(env):
    h = _boards()
    kw = dict(run=h, state_path=env["state_path"])
    assert kp.enforce(**kw) == {}                                  # nothing paused: no-op
    kp.pause(["low"], run=h, state_path=env["state_path"], config_path=env["config_path"])
    h.boards["low"]["new"] = {"status": "ready"}
    h.boards["high"]["new2"] = {"status": "ready"}
    assert kp.enforce(**kw) == {"low": ["new"]}
    assert h.boards["low"]["new"]["status"] == "blocked"
    assert h.boards["high"]["new2"]["status"] == "ready"
    assert "new" in [c["id"] for c in kp.load_state(env["state_path"])["low"]["cards"]]
    assert kp.enforce(**kw) == {}                                  # idempotent


def test_pause_twice_does_not_double_record(env):
    h = _boards()
    kw = dict(run=h, state_path=env["state_path"], config_path=env["config_path"])
    kp.pause(["low"], **kw)
    kp.pause(["low"], **kw)
    ids = [c["id"] for c in kp.load_state(env["state_path"])["low"]["cards"]]
    assert sorted(ids) == ["q1", "r1"]


def test_resume_unknown_board(env):
    out = kp.resume(["nope"], run=_boards(), state_path=env["state_path"],
                    config_path=env["config_path"])
    assert out == {"nope": {"error": "not paused"}}


def test_cli_paused_json_and_usage(monkeypatch, tmp_path, capsys):
    from hscc_daemon import kanban_cli
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"low": {"paused_at": 1, "reason": "r", "cards": [{"id": "a", "was": "ready"}]},
                             "_auto_decompose_was": True}))
    monkeypatch.setattr(kp, "STATE_PATH", str(p))
    assert kanban_cli.cmd_kanban(["paused", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"low": {"paused_at": 1, "reason": "r", "cards": ["a"], "triage_left": []}}
    assert kanban_cli.cmd_kanban(["pause", "--json"]) != 0


def test_pause_interrupts_and_steers_the_orchestrator_resume_notifies(env):
    sent = []
    inj = lambda profile, msg, mode: sent.append((profile, mode, msg)) or {"ok": True, "error": None}
    h = _boards()
    kw = dict(run=h, state_path=env["state_path"], config_path=env["config_path"], inject=inj)
    rep = kp.pause(["low"], "ecofire first", **kw)
    assert rep["low"]["orchestrator"]["ok"]
    profile, mode, msg = sent[0]
    # The parity contract's canonical no-verb name (t_ff665ff9): `plain` is
    # what interrupts a busy pane, and a PAUSE must interrupt. The legacy
    # `interrupt` spelling must no longer be emitted.
    assert (profile, mode) == ("low-orch", "plain")
    assert "Cancel what you are doing" in msg and "ecofire first" in msg and "`low`" in msg
    kp.resume(["low"], **kw)
    profile, mode, msg = sent[1]
    assert (profile, mode) == ("low-orch", "auto") and "RESUMED" in msg and "2 card(s)" in msg


def test_missing_inject_module_is_reported_not_fatal(env):
    # The autouse _no_real_inject fixture pinned _load_repl_inject -> None.
    h = _boards()
    rep = kp.pause(["low"], run=h, state_path=env["state_path"], config_path=env["config_path"])
    assert rep["low"]["orchestrator"]["ok"] is False
    assert "repl_inject not importable" in rep["low"]["orchestrator"]["error"]
    assert sorted(rep["low"]["held"]) == ["q1", "r1"]      # the pause itself still happened


class FakeReplInject:
    """Stub of the repl_inject MODULE: records inject() calls, no tmux, no subprocess."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail                      # exception to raise, or None

    def inject(self, profile, message, mode="auto", pane_override=None, dry_run=False):
        self.calls.append({"profile": profile, "message": message, "mode": mode,
                           "pane_override": pane_override, "dry_run": dry_run})
        if self.fail:
            raise self.fail
        return {"pane": "%1", "target": "s1:0.0", "profile": profile, "busy": mode == "auto",
                "mode": "queue" if mode == "auto" else mode, "verb": "/queue add ",
                "interrupts": False, "sent_text": message}


def test_inject_path_calls_the_module_stub_and_no_subprocess_at_all(monkeypatch, env):
    """THE t_75f17c83 test: kanban_pause's inject path goes through the
    repl_inject module — never a subprocess to ~/bin/hermes-inject."""
    fake = FakeReplInject()
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: fake)

    def boom_subprocess(*a, **k):
        raise AssertionError("kanban_pause must not shell out for inject any more")
    monkeypatch.setattr(kp.subprocess, "run", boom_subprocess)

    rep = kp.pause(["low"], run=_boards(), state_path=env["state_path"],
                   config_path=env["config_path"])
    assert rep["low"]["orchestrator"] == {"ok": True, "error": None,
                                          "mode": "plain", "pane": "s1:0.0"}
    assert len(fake.calls) == 1
    assert fake.calls[0]["profile"] == "low-orch"
    assert fake.calls[0]["mode"] == "plain"
    assert "PAUSE" in fake.calls[0]["message"]
    rep = kp.resume(["low"], run=_boards(), state_path=env["state_path"],
                    config_path=env["config_path"])
    assert rep["low"]["orchestrator"]["ok"] is True
    assert fake.calls[1]["mode"] == "auto"       # resume queues if busy, never interrupts


def test_inject_refusal_is_reported_not_fatal(monkeypatch, env):
    """A pane-less / refused injection is reported in the orchestrator key;
    the board still gets held (same contract the shell-out version had)."""
    fake = FakeReplInject(fail=RuntimeError("no tmux pane running a Hermes REPL for profile"))
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: fake)
    rep = kp.pause(["low"], run=_boards(), state_path=env["state_path"],
                   config_path=env["config_path"])
    assert rep["low"]["orchestrator"]["ok"] is False
    assert "no tmux pane" in rep["low"]["orchestrator"]["error"]
    assert rep["low"]["orchestrator"]["mode"] == "plain"
    assert sorted(rep["low"]["held"]) == ["q1", "r1"]


def _inject_error(kind, message):
    """An InjectError of `kind` without importing hscc-api (a sibling plugin
    dir, importable from this checkout but NOT a dependency of hscc_daemon):
    fall back to a duck-typed exception carrying exactly the two attributes
    _inject reads (`kind`, and str() for the error text)."""
    try:
        import repl_inject
        return repl_inject.InjectError(kind, message)
    except ImportError:
        class _InjectErr(Exception):       # duck-type: _inject reads .kind + str()
            def __init__(self, kind_, message_):
                super().__init__(message_)
                self.kind = kind_
                self.message = message_
        return _InjectErr(kind, message)


class FakeMissingPaneRepl:
    """repl_inject stub with NO pane for the profile: records inject() calls,
    then raises the resolve_pane refusal — no spawn, no tmux, ever."""

    def __init__(self, kind="no_panes"):
        self.calls = []
        self.kind = kind

    def inject(self, profile, message, mode="auto", pane_override=None, dry_run=False):
        self.calls.append({"profile": profile, "message": message, "mode": mode})
        raise _inject_error(
            self.kind,
            f"no tmux pane running a Hermes REPL for profile {profile!r} (found: none).")


def _paused_low(env):
    """Pause board 'low' with inject/cron suppressed; the tests below own
    those seams themselves."""
    h = _boards()
    kp.pause(["low"], run=h, state_path=env["state_path"], config_path=env["config_path"],
             inject=None, cron=None)
    return h


def test_resume_missing_orchestrator_pane_is_a_warning_not_a_failure(monkeypatch, env):
    """t_8e1b95e4: a board whose `<board>-orch` pane does not exist released
    cleanly is SUCCESS carrying a warning that names the board and the missing
    pane — never ok:false noise. And no spawn is attempted for a missing pane."""
    fake = FakeMissingPaneRepl()
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: fake)
    h = _paused_low(env)
    rep = kp.resume(["low"], run=h, state_path=env["state_path"],
                    config_path=env["config_path"])
    low = rep["low"]
    assert sorted(low["released"]) == ["q1", "r1"]
    assert low["failed"] == []
    assert low["ok"] is True, low
    assert "orchestrator" not in low, low     # the wake note, not an error report
    assert fake.calls and fake.calls[0]["mode"] == "auto"   # the wake was ATTEMPTED
    warn = low["warning"]
    assert "low-orch" in warn and "low" in warn, warn       # names board + missing pane
    assert "spawn" not in warn.lower(), warn                # says nothing about spawning
    # The resume NEVER spawns a pane as a fallback: inject() was reached
    # through the module stub, the wake was refused, and that is where it
    # stopped — nothing else was attempted after the refusal.
    assert fake.calls[-1]["profile"] == "low-orch"


def test_resume_missing_pane_still_carries_kind_and_pane(monkeypatch, env):
    """_inject propagates InjectError.kind (the reason code) so a caller can
    classify without string-matching; pane/mode stay None on a refusal."""
    fake = FakeMissingPaneRepl()
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: fake)
    rep = kp.pause(["low"], run=_boards(), state_path=env["state_path"],
                   config_path=env["config_path"])
    orch = rep["low"]["orchestrator"]
    assert orch["ok"] is False and orch["kind"] == "no_panes"
    assert orch["pane"] is None and orch["mode"] == "plain"
    assert sorted(rep["low"]["held"]) == ["q1", "r1"]       # pause unaffected


def test_resume_genuine_failures_stay_hard_failures(monkeypatch, env):
    """The fix must not widen into silencing real errors: an ambiguous pane
    (kind=ambiguous) stays ok:false, a missing hscc-api plugin stays ok:false,
    'not paused' stays an error, and a missing-pane report does NOT mask a
    genuinely failed unblock."""
    # (a) ambiguous pane: several panes for one profile — the operator must
    # fix that, so a resume past it is a hard failure, never a warning.
    h = _paused_low(env)
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: FakeMissingPaneRepl(kind="ambiguous"))
    rep = kp.resume(["low"], run=h, state_path=env["state_path"],
                    config_path=env["config_path"])
    assert rep["low"]["ok"] is False, rep
    assert "warning" not in rep["low"], rep
    assert rep["low"]["orchestrator"]["ok"] is False
    assert rep["low"]["orchestrator"]["kind"] == "ambiguous"
    # (b) genuinely failed unblock + a missing-pane report: the REAL failure
    # still answers ok:false, and the missing pane stays a full orchestrator
    # error report (not a warning) — the two must not trade places. A card
    # that is 'ready' behind the pause's back makes `unblock` exit non-zero
    # in the fake, the same shape a real unblock refuses with.
    h2 = FakeHermes({"low": {"c2": {"status": "ready"}, "b1": {"status": "running"}}})
    kp.pause(["low"], run=h2, state_path=env["state_path"], config_path=env["config_path"],
             inject=None, cron=None)
    h2.boards["low"]["b1"]["status"] = "ready"        # released behind the pause's back
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: FakeMissingPaneRepl())
    rep = kp.resume(["low"], run=h2, state_path=env["state_path"],
                    config_path=env["config_path"])
    assert rep["low"]["failed"] == ["b1"], rep
    assert rep["low"]["ok"] is False, rep
    assert "warning" not in rep["low"], rep
    assert rep["low"]["orchestrator"]["ok"] is False
    # (c) missing hscc-api plugin (the autouse fixture's default): a broken
    # deploy is damage — ok:false, no warning.
    h3 = _paused_low(env)
    monkeypatch.setattr(kp, "_load_repl_inject", lambda: None)
    rep = kp.resume(["low"], run=h3, state_path=env["state_path"],
                    config_path=env["config_path"])
    assert rep["low"]["ok"] is False, rep
    assert "repl_inject not importable" in rep["low"]["orchestrator"]["error"]
    assert "warning" not in rep["low"], rep
    # (d) the pre-existing 'not paused' error path: unchanged shape.
    rep = kp.resume(["nope"], run=_boards(), state_path=env["state_path"],
                    config_path=env["config_path"])
    assert rep == {"nope": {"error": "not paused"}}


def test_load_repl_inject_resolves_the_sibling_hscc_api_module():
    """The loader must find the REAL hscc-api/repl_inject.py from a repo/deploy
    layout (sibling dir), and must expose the functions _inject calls."""
    repl = _REAL_LOAD_REPL()
    assert repl is not None and repl.__file__.endswith("hscc-api/repl_inject.py")
    for fn in ("inject", "resolve_pane", "deliver", "plan", "format_plan"):
        assert callable(getattr(repl, fn))


def test_enforce_reholds_a_recorded_card_released_behind_the_pause(env):
    h = _boards()
    kp.pause(["low"], run=h, state_path=env["state_path"], config_path=env["config_path"],
             inject=None, cron=None)
    h.boards["low"]["q1"]["status"] = "running"         # an in-flight orch turn unblocked it
    assert kp.enforce(run=h, state_path=env["state_path"]) == {"low": ["q1"]}
    assert h.boards["low"]["q1"]["status"] == "blocked"
    ids = [c["id"] for c in kp.load_state(env["state_path"])["low"]["cards"]]
    assert ids.count("q1") == 1


class FakeCron:
    def __init__(self, jobs):
        self.jobs = dict(jobs)          # id -> "active"/"paused"
        self.calls = []

    def __call__(self, profile, args):
        self.calls.append((profile, args))

        class R:
            returncode, stderr = 0, ""
            stdout = ""
        r = R()
        if args[0] == "list":
            r.stdout = "\n".join(f"  {j} [{st}]\n    Name: x" for j, st in self.jobs.items())
        elif args[0] in ("pause", "resume"):
            self.jobs[args[1]] = "paused" if args[0] == "pause" else "active"
        return r


def test_pause_parks_active_orchestrator_crons_and_resume_restores_them(env):
    h = _boards()
    c = FakeCron({"aaa111": "active", "bbb222": "paused"})
    kw = dict(run=h, state_path=env["state_path"], config_path=env["config_path"], inject=None, cron=c)
    rep = kp.pause(["low"], **kw)
    assert rep["low"]["crons_paused"] == ["aaa111"]
    assert c.jobs == {"aaa111": "paused", "bbb222": "paused"}
    assert all(p == "low-orch" for p, _ in c.calls)
    rep = kp.resume(["low"], **kw)
    assert rep["low"]["crons_resumed"] == ["aaa111"]
    assert c.jobs == {"aaa111": "active", "bbb222": "paused"}     # pre-paused job stays paused


# ---------------------------------------------------------------------------
# list_cards_ok — the ok/error split at the SOURCE (t_e97a0f2e, PR 1033 review)
# ---------------------------------------------------------------------------

def _cli(stdout, rc=0):
    def run(argv, env=None):
        r = _Row()
        r.returncode = rc
        r.stdout = stdout
        r.stderr = ""
        return r
    return run


class _Row:
    """CompletedProcess-shaped fake answer."""

    returncode = 0
    stdout = ""
    stderr = ""


def test_list_cards_ok_empty_board_is_ok_and_empty():
    # An EMPTY board is a concluded answer: ok=True, []. A caller that
    # counts cards from this must get 0, not UNKNOWN.
    assert kp.list_cards_ok("alpha", run=_cli("[]")) == (True, [])
    assert kp.list_cards_ok("alpha", run=_cli("")) == (True, [])


def test_list_cards_ok_read_errors_are_not_empty():
    # Every un-concluded answer is ok=False — never a bare [] that an
    # empty-board caller would read as "0 cards".
    boom = _cli('[{"id": "t_1", "status": "ready"}]')

    def raises(argv, env=None):
        raise OSError("hermes gone")

    assert kp.list_cards_ok("alpha", run=_cli("boom", rc=2)) == (False, [])
    assert kp.list_cards_ok("alpha", run=_cli("{not json")) == (False, [])
    assert kp.list_cards_ok("alpha", run=_cli('{"id": 1}')) == (False, [])
    assert kp.list_cards_ok("alpha", run=raises) == (False, [])
    # sanity: a GOOD read stays ok with its rows (the False legs above are
    # about the SHAPE, not the fake swallowing everything).
    ok, cards = kp.list_cards_ok("alpha", run=boom)
    assert ok is True and cards == [{"id": "t_1", "status": "ready"}]


def test_list_cards_contract_unchanged_rows_and_error_shapes():
    # list_cards keeps its historical contract over the new source:
    # rows on a good read, [] on a read error.
    rows = [{"id": "t_1", "status": "ready"}]
    assert kp.list_cards("alpha", run=_cli('[{"id": "t_1", "status": "ready"}]')) == rows
    assert kp.list_cards("alpha", run=_cli("boom", rc=2)) == []
    assert kp.list_cards("alpha", run=_cli("{nope")) == []
