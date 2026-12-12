"""Program-state (OSC 7501) block-awareness tests for repl_inject (t_c0183b8c).

Every test drives the gate through a FAKE state function — the real
reader seam returns None on every host today (the 2026-12-12 measurements in
the module's PROGRAM STATE section show why: tmux consumes the raw 7501
report, no capture-pane form leaves a trace, and the session/gateway surface
has no such field). Pinned here:

  * the decision table: every canonical state value -> allow/refuse;
  * a refused REAL delivery raises InjectError kind ``blocked`` BEFORE any
    send-keys / paste / load-buffer touches a pane;
  * a refused DRY RUN previews (never raises), like busy/interrupts do;
  * ``None`` state keeps the pre-1.0.2 path byte-identical (the whole
    existing test_repl_inject.py suite stays green untouched — that is the
    same guarantee, measured over the full delivery wire contract).
"""

import pytest

import repl_inject
from repl_inject import InjectError


PANE = {"pane": "%1", "target": "s1:0.0", "tty": "/dev/ttys003",
        "profile": "pom-orch", "cmd": "hermes -p pom-orch chat"}

# 7501 wire form exactly as hermes_cli/terminal_notify.py encodes it.
def _seq(pairs, term="esc"):
    body = "\x1b]7501;" + pairs
    return body + ("\x1b\\" if term == "esc" else "\x07")


class FakeTmux:
    def __init__(self):
        self.calls = []

    def __call__(self, *args, input_text=None):
        self.calls.append((args, input_text))
        return ""

    def mutating(self):
        return [c for c in self.calls
                if c[0][:1] in (("send-keys",), ("paste-buffer",),
                                ("load-buffer",))]


@pytest.fixture
def fake(monkeypatch):
    ft = FakeTmux()
    monkeypatch.setattr(repl_inject, "run_tmux", ft)
    monkeypatch.setattr(repl_inject, "run_ps", lambda tty: "")
    return ft


def _idle(fn=None):
    """busy_fn pinned idle (screen empty)."""
    return (fn or (lambda pane: False))


def _const(state):
    return lambda pane_id, target: state


# --------------------------------------------------------------------------- #
# the default reader — today's answer is "no state", touching nothing
# --------------------------------------------------------------------------- #

def test_default_reader_returns_none_for_any_pane():
    assert repl_inject.read_program_state("%1", "s1:0.0") is None


def test_default_reader_touches_no_seams(fake):
    repl_inject.read_program_state("%1", "s1:0.0")
    assert fake.calls == []


# --------------------------------------------------------------------------- #
# parser — 7501 wire reports in, canonical names out; noise reads as None
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("payload,want", [
    (_seq("state=idle:app=hermes"), "idle"),
    (_seq("state=working:app=hermes"), "working"),
    (_seq("state=done:app=hermes"), "done"),
    (_seq("state=error:app=hermes:msg=6ZSZ6K+v"), "error"),
    (_seq("state=blocked:app=hermes:kind=permission:msg=dHM="),
     "blocked-on-approval"),
    (_seq("state=blocked:app=hermes:kind=question"), "blocked-on-question"),
    (_seq("state=blocked:app=hermes:kind=auth"), "blocked-on-auth"),
    (_seq("state=blocked:app=hermes"), "blocked"),
    # an unknown/absent kind on blocked is the spec's bare blocked
    (_seq("state=blocked:app=hermes:kind=mystery"), "blocked"),
    # BEL terminator
    (_seq("state=blocked:app=hermes:kind=permission", term="bel"),
     "blocked-on-approval"),
    # pairs only (a mirror file would store just these)
    ("state=blocked:app=hermes:kind=permission", "blocked-on-approval"),
    # canonical names round-trip
    ("idle", "idle"),
    ("blocked-on-approval", "blocked-on-approval"),
    # clear removes the record: no state applies
    (_seq("state=clear"), None),
    # noise fails open to None (never a raise, never a refusal)
    ("", None),
    (None, None),
    ("not a report", None),
    (_seq("state=quantum:app=hermes"), None),
])
def test_parse_program_status(payload, want):
    assert repl_inject.parse_program_status(payload) == want


# --------------------------------------------------------------------------- #
# the decision table — each state value -> allow/refuse
# --------------------------------------------------------------------------- #

DECISIONS = [
    (None, False),                       # no state: today's path
    ("idle", False),
    ("working", False),
    ("done", False),
    ("error", False),
    ("blocked", True),
    ("blocked-on-approval", True),        # the 12-04 incident's exact value
    ("blocked-on-question", True),
    ("blocked-on-auth", True),
]


@pytest.mark.parametrize("state,refuse", DECISIONS)
def test_decision_table(state, refuse):
    assert repl_inject.program_state_blocks(state) is refuse


@pytest.mark.parametrize("state,refuse", DECISIONS)
def test_plan_pane_decision(state, refuse):
    p = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle(),
                              state_fn=_const(state))
    assert p["program_state"] == state
    assert p["refuse"] is refuse
    if refuse:
        assert state in p["refuse_reason"]
        assert "2026-12-04" in p["refuse_reason"]
    else:
        assert p["refuse_reason"] == ""
        # the pre-1.0.2 decision fields are untouched by this gate
        assert p["mode"] == "plain" and p["verb"] == ""


def test_plan_pane_reader_that_raises_reads_as_no_state():
    def angry(pane_id, target):
        raise RuntimeError("reader transport died")
    p = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle(),
                              state_fn=angry)
    assert p["program_state"] is None
    assert p["refuse"] is False


# --------------------------------------------------------------------------- #
# delivery — the gate fires before anything reaches the pane
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("state,refuse", DECISIONS)
def test_deliver_gate(state, refuse, fake):
    kw = dict(mode="auto", busy_fn=_idle(), state_fn=_const(state),
              sleep_fn=lambda s: None)
    if refuse:
        with pytest.raises(InjectError) as ei:
            repl_inject.deliver(PANE, "hello", **kw)
        assert ei.value.kind == "blocked"
        assert fake.mutating() == []     # refused BEFORE any pane write
    else:
        receipt = repl_inject.deliver(PANE, "hello", **kw)
        assert receipt["program_state"] == state
        assert receipt["refuse"] is False
        assert receipt["sent_text"] == "hello"
        assert fake.mutating()           # delivered as today


def test_deliver_dry_run_previews_a_refusal_without_raising(fake):
    receipt = repl_inject.deliver(
        PANE, "hello", dry_run=True, busy_fn=_idle(),
        state_fn=_const("blocked-on-approval"))
    assert receipt["dry_run"] is True
    assert receipt["refuse"] is True
    assert fake.mutating() == []
    line = repl_inject.format_plan(receipt)
    assert "REFUSED" in line
    assert "[state: blocked-on-approval]" in line


def test_inject_carries_the_gate(fake, monkeypatch):
    monkeypatch.setattr(repl_inject, "resolve_pane", lambda *a, **k: PANE)
    with pytest.raises(InjectError) as ei:
        repl_inject.inject("pom-orch", "hi",
                           state_fn=_const("blocked-on-question"))
    assert ei.value.kind == "blocked"


# --------------------------------------------------------------------------- #
# rendering — no state renders EXACTLY the pre-1.0.2 line
# --------------------------------------------------------------------------- #

def test_format_plan_with_no_state_is_unchanged():
    p = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle(),
                              state_fn=_const(None))
    assert repl_inject.format_plan(p) == \
        "target: pom-orch @ s1:0.0 (idle) -> plain"


def test_format_plan_shows_a_state():
    p = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle(),
                              state_fn=_const("working"))
    assert repl_inject.format_plan(p) == \
        "target: pom-orch @ s1:0.0 (idle) -> plain [state: working]"
