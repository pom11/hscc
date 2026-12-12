"""Audit gate: the ``project`` COMMAND layer stays off the Hermes internals.

B-flightdeck (t_c1c51563) audited ``flightdeck/commands/project.py`` against the
Hermes 1.0.2 storage cutover and closed it as ALREADY SANCTIONED: the module has
no Hermes runtime import, never opens a ``state.db``, and never dereferences a
db handle — it hands the ``_session_db`` / ``_default_db`` seams straight to
``session_discovery`` / ``project_lifecycle``. These tests are the regression
gate for that verdict, plus the measured proof of the premise it rests on.

Why the premise needs re-measuring rather than quoting: Hermes 1.0.2 retired the
non-guide ``SessionDB`` surface, and every call site this audit points at
(``session_discovery``, ``project_lifecycle``) lives in another file — if the
fence or the guide verb list ever moves, the files that CALL it go red, but this
gate is what stops the command layer from re-importing the internals that made
them a problem in the first place.

Nothing here reads the operator's ``~/.hermes`` tree: the static tests parse
this repo's own source, and the runtime tests build a throw-away store in
``tmp_path``.
"""

import argparse
import ast
import warnings
from pathlib import Path

import pytest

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

# Verbs measured (below) to be OUTSIDE the 1.0.2 compat surface, i.e. the ones
# that read as ordinary accessors and fail only at runtime.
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
# Same posture as tests/test_session_discovery.py::_require_hermes_state
# (t_02c98915): importing hermes_state needs Hermes' own runtime deps, so the
# sanctioned thin sibling skips rather than hard-fails.

try:
    from hermes_state import SessionDB  # noqa: F401  (the probe IS the import)
    _HERMES_STATE_ERROR = None
except Exception as _exc:  # noqa: BLE001 — the exception IS the report
    _HERMES_STATE_ERROR = f"{type(_exc).__name__}: {_exc}"


def _require_hermes_state():
    if _HERMES_STATE_ERROR is not None:
        pytest.skip("hermes_state not importable on this interpreter "
                    f"({_HERMES_STATE_ERROR}) — needs the hermes-agent runtime, "
                    "not just pytest (t_02c98915)")


@pytest.fixture()
def temp_session_db(tmp_path):
    """A REAL 1.0.2 SessionDB over a throw-away, temp-dir state.db."""
    _require_hermes_state()
    with warnings.catch_warnings():
        # 1.0.2 raises DeprecationWarning on the class itself; the gate is about
        # the fence, and pytest turns the warning into noise (or an error).
        warnings.simplefilter("ignore", DeprecationWarning)
        db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db.create_session("20261212_gate", source="cli")
        yield db
    finally:
        db.close()


def test_fenced_verbs_really_raise_on_a_temp_store(temp_session_db):
    """The audit's premise, measured: the fence is real, per verb.

    If Hermes ever restores one of these as a guide method, this goes red and
    the audit is re-read — a green here means the AttributeError we route
    around in ``session_discovery`` is the 1.0.2 fence and not an accident.
    """
    for verb in sorted(FENCED_VERBS):
        with pytest.raises(AttributeError) as exc:
            getattr(temp_session_db, verb)
        assert "storage interface" in str(exc.value), (
            f"{verb} raised, but not from the 1.0.2 fence: {exc.value}"
        )


def test_guide_verbs_the_flow_needs_are_callable(temp_session_db):
    """The verbs the flightdeck flow DOES call are still on the compat surface.

    The audit closed as sanctioned because the reads/writes that survive are
    guide-listed; that is only true while Hermes keeps them listed.
    """
    missing = sorted(v for v in GUIDE_VERBS if not callable(getattr(
        temp_session_db, v, None)))
    assert not missing, f"1.0.2 guide verbs no longer callable: {missing}"
