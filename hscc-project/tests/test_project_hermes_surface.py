"""Audit gate: the ``project`` COMMAND layer stays off the Hermes internals.

B-flightdeck (t_c1c51563) audited ``flightdeck/commands/project.py`` against the
Hermes 1.0.2 storage cutover and closed it as ALREADY SANCTIONED: the module has
no Hermes runtime import, never opens a ``state.db``, and never dereferences a
db handle — it hands the ``_session_db`` / ``_default_db`` seams straight to
``session_discovery`` / ``project_lifecycle``. These tests are the regression
gate for that verdict, plus the measured proof of the premise it rests on.

t_09ef54c3 re-probed that premise onto the door production ACTUALLY opens
since t_85aadd36: ``project_lifecycle.SessionDBHandle`` (public
``persistence_assembly`` doors), not the removal-scheduled
``hermes_state.SessionDB`` compat shim the pre-port runtime tests measured.
Two consequences, both measured: the guide verbs the flow needs are callable
on the door (unchanged verdict, re-measured), and the door's OWN fail-closed
fences are the live ones — a write verb on a read-only handle, or any verb on
a closed one, refuses. The compat-era "fenced verbs raise AttributeError"
premise retired with the shim: ``message_count``/``get_session_title`` ARE
carried by the door, so they stay FORBIDDEN at the command layer by the
static rule, not by a runtime fence nobody can lean on.

Nothing here reads the operator's ``~/.hermes`` tree: the static tests parse
this repo's own source, and the runtime tests build a throw-away store in
``tmp_path``.
"""

import argparse
import ast
from pathlib import Path

import pytest

from hermes_gap import require_hermes_state

from flightdeck.commands import project as project_cmd

PROJECT_PY = (Path(__file__).resolve().parent.parent
              / "flightdeck" / "commands" / "project.py")

# Anything that would put Hermes' storage machinery INSIDE a command module.
# ``persistence_assembly`` is deliberately in here too: it is the 1.0.2 entry
# point, but reaching it from a COMMAND module means a command started owning
# storage — the exact drift this file must not reintroduce. If a real need
# arises, this allowlist is the decision to change, with a card against it.
FORBIDDEN_ROOTS = {
    "hermes_state", "hermes_cli", "hermes_agent",
    "persistence", "persistence_assembly", "sqlite3",
}

# Verbs that read as ordinary accessors and once failed only at runtime (the
# compat-era fence). The production door CARRIES both now (t_09ef54c3
# measured), which is precisely why the command layer still may not reach
# them: an un-fenced accessor at the command layer fails silently-to-wrong,
# not loudly. The static ban below is the rule; the runtime re-measure lives
# at the bottom of this file.
FENCED_VERBS = {"message_count", "get_session_title"}

# The 1.0.2 plugin-guide verbs the flightdeck flow depends on. If Hermes renames
# one, the core callers break — and this tells us first, at the boundary.
GUIDE_VERBS = {
    "create_session", "set_session_title", "resolve_session_by_title",
    "append_message", "get_messages", "list_sessions_rich", "get_session",
    "close",
}


def _tree() -> ast.Module:
    return ast.parse(PROJECT_PY.read_text(encoding="utf-8"),
                     filename=str(PROJECT_PY))


def _imported_roots(tree):
    """(root, lineno) for every ABSOLUTE import in the module, any depth."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: a sibling inside flightdeck, not Hermes
                continue
            yield (node.module or "").split(".")[0], node.lineno


# --------------------------------------------------------------------------- #
# Static audit (runs everywhere — no Hermes needed)
# --------------------------------------------------------------------------- #

def test_no_hermes_runtime_import():
    """No Hermes storage/runtime module may be imported by a command module."""
    hits = [(root, lineno) for root, lineno in _imported_roots(_tree())
            if root in FORBIDDEN_ROOTS]
    assert not hits, (
        "commands/project.py must not import Hermes storage internals — it is "
        f"the command layer, and 1.0.2 fences them: {hits}"
    )


def test_no_private_attribute_is_dereferenced():
    """The fenced surface is private/compat-only, so no stray ``_foo`` here.

    ``hermes_state._SessionDB`` used to leak helpers (``_read_one`` and friends)
    that callers reached through; 1.0.2 answers any of them with AttributeError.
    A command module free of private-attribute access cannot reach that class of
    call at all, whatever Hermes names it next.

    The one allowance is argparse's own ``_SubParsersAction`` — an annotation on
    the CLI's own builder, in stdlib, with no Hermes relation. Adding to it is a
    decision, so it stays a named exception rather than a blurred rule.
    """
    allowed = {"argparse._SubParsersAction"}
    bad = [f"{ast.unparse(node.value)}.{node.attr} (line {node.lineno})"
           for node in ast.walk(_tree())
           if isinstance(node, ast.Attribute)
           and node.attr.startswith("_") and not node.attr.startswith("__")
           and f"{ast.unparse(node.value)}.{node.attr}" not in allowed]
    assert not bad, f"private attribute access in the command module: {bad}"


def test_no_fenced_sessiondb_verb_is_called():
    """No call to a verb measured outside the 1.0.2 compat surface."""
    bad = [f"line {node.lineno}: .{node.attr}()"
           for node in ast.walk(_tree())
           if isinstance(node, ast.Attribute) and node.attr in FENCED_VERBS]
    assert not bad, (
        "these verbs are 1.0.2-fenced on a SessionDB handle (see the runtime "
        f"tests below) and must not be called from a command: {bad}"
    )


def test_seams_default_to_none_so_production_uses_the_real_opener():
    """Production never injects a db opener from the command layer.

    ``run`` attaches ``session_db`` / ``default_db`` as test seams and defaults
    them to None, which is what routes production to the core opener. A default
    that silently became an opener would move storage INTO the command layer
    without changing a single call site's shape.
    """
    seen = {}

    def _record(args):
        seen["session_db"] = args.session_db
        seen["default_db"] = args.default_db
        return 0

    assert project_cmd.run(
        argparse.Namespace(func=_record), registry_path="unused.json") == 0
    assert seen == {"session_db": None, "default_db": None}


# --------------------------------------------------------------------------- #
# Runtime premise (temp-dir store only; skipped on a thin pytest interpreter)
# --------------------------------------------------------------------------- #
# The gate is the leg's owner module, tests/hermes_gap.py (folded out of this
# file's private copy by t_09ef54c3, t_02c98915 posture): a REAL eager open of
# a throwaway store decides, so the sanctioned thin sibling skips rather than
# hard-fails.

@pytest.fixture()
def temp_session_door(tmp_path):
    """A production 1.0.2 session door (``SessionDBHandle``, write posture)
    over a throw-away, temp-dir profile — the handle production's
    ``_open_profile_session_db`` builds, class for class.

    ``tmp_path`` is the profile HOME; the door owns ``<home>/state.db`` and
    an eager write open of a fresh home creates it (hermes' own native
    behaviour — see ``project_lifecycle`` ``create_db`` docs).
    """
    require_hermes_state()
    import persistence_assembly as pa
    from flightdeck.core.project_lifecycle import SessionDBHandle
    handle = SessionDBHandle(pa, tmp_path)
    try:
        handle.create_session("20261212_gate", source="cli")
        yield handle
    finally:
        handle.close()


def test_door_fail_closed_fences_are_real(tmp_path, temp_session_door):
    """The audit's premise, measured on the door that replaced the shim.

    The compat fence (AttributeError for non-guide names) retired with the
    compat class; the LIVE fences are the door's own fail-closed refusals,
    and the audit leans on THOSE — a green here means a caller that ignores
    the seam discipline gets a loud refusal, not plausible wrong data.

    If a future door ever lets a write through on a read-only or closed
    handle, this goes red and the audit is re-read.
    """
    import persistence_assembly as pa
    from flightdeck.core.project_lifecycle import SessionDBHandle

    # 1. A read-only handle refuses every write verb.
    ro = SessionDBHandle(pa, tmp_path, read_only=True)
    try:
        with pytest.raises(RuntimeError, match="read-only"):
            ro.set_session_title("20261212_gate", "should-fail")
        with pytest.raises(RuntimeError, match="read-only"):
            ro.append_message("20261212_gate", "user", "should-fail")
        with pytest.raises(RuntimeError, match="read-only"):
            ro.create_session("20261212_other", source="cli")
    finally:
        ro.close()

    # 2. A closed handle refuses everything, read or write — one arg-per-verb
    # table would TypeError inside some signatures before the fence speaks,
    # so each guide verb is exercised with a legal call.
    closed_calls = {
        "create_session": lambda db: db.create_session("20261212_other"),
        "set_session_title":
            lambda db: db.set_session_title("20261212_gate", "t"),
        "resolve_session_by_title":
            lambda db: db.resolve_session_by_title("t"),
        "append_message": lambda db: db.append_message(
            "20261212_gate", "user", "should-fail"),
        "get_messages": lambda db: db.get_messages("20261212_gate"),
        "list_sessions_rich": lambda db: db.list_sessions_rich(),
        "get_session": lambda db: db.get_session("20261212_gate"),
    }
    # The loop must cover the WHOLE guide set or the audit silently shrinks.
    assert set(closed_calls) == GUIDE_VERBS - {"close"}
    temp_session_door.close()
    for verb in sorted(closed_calls):
        with pytest.raises(RuntimeError, match="closed"):
            closed_calls[verb](temp_session_door)


def test_guide_verbs_the_flow_needs_are_callable(temp_session_door):
    """The verbs the flightdeck flow DOES call are carried by the door.

    The audit closed as sanctioned because the reads/writes that survive are
    guide-listed on the handle production opens; that is only true while the
    door keeps them. Re-measured t_09ef54c3 onto ``SessionDBHandle`` (was:
    the compat shim's importable surface).
    """
    missing = sorted(v for v in GUIDE_VERBS if not callable(getattr(
        temp_session_door, v, None)))
    assert not missing, f"door verbs no longer callable: {missing}"
