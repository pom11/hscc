"""One definition of "can THIS interpreter run hermes' runtime?" for the
hscc-api leg (t_02c98915; a second capability added by t_2cc3d482, a third by
t_b66740cd).

THREE capabilities, one module, one posture each way:

* ``require_hermes_state()`` — can this interpreter OPEN a real session
  store through the 1.0.2 public doors (the gateway / session family;
  t_711a587a re-probed it from "imports the compat shim" to "a real eager
  open" — the shim it is named after is itself removal-scheduled and no
  longer imported anywhere on this leg);
* ``require_hermes_profile_library()`` — can this interpreter reach
  ``hermes_cli.profiles`` at all (the ``HSCC_API_PROFILES_ROOT`` family in
  ``test_profile_root.py``);
* ``require_hermes_persistence_doors()`` — can this interpreter reach the
  1.0.2 public persistence doors at all (the 1.0.2-door reader family in
  ``test_routes_activity.py``).

They are different capabilities and must stay separately probed: ``hermes_state``
needs ``ruamel.yaml`` and nothing of the CLI's, and a thin interpreter that
lacks one does not necessarily lack the other. What they share is the posture —
a capability probe, never ``sys.version_info``, and a real ``pytest.skip()``
carrying the import error itself.

The suite's real-state-DB tests (``test_gateway_store_tail``,
``test_session_resolver``) build a genuine session store through the public
doors, which needs HERMES' own runtime deps in the *test* interpreter — the
eager open reaches ``hermes_yaml -> ruamel.yaml`` at call time (measured,
t_711a587a), which is why the probe performs that open rather than an
import.

``scripts/run_tests.sh`` selects its interpreter through ``HSCC_TEST_PY`` and the
sanctioned sibling (``~/miniconda3/envs/p313/bin/python``) is deliberately a thin
pytest env: pytest, no hermes deps. There those tests hard-failed on
``ModuleNotFoundError: No module named 'ruamel'`` while their siblings skipped —
the same missing module, two postures, and so a red sibling leg that could not be
told apart from "this branch broke 3.13". Measurement, roster and the decision to
gate rather than dep-stuff the sibling env:
``docs/audits/sibling-interpreter-hermes-gap_t_02c98915.md``.

Importable as a bare module because pytest puts this directory on ``sys.path`` —
the same way ``gateway_driver`` is imported here.

The probe is a CAPABILITY probe (can the import be made here?), never a
``sys.version_info`` check: under any interpreter that can import hermes the
gated tests run. Per GAP-D-1 (t_b82ad0fe) the skip is a real ``pytest.skip()``
carrying the import error itself, visible through the canonical runner's ``-rs``.
"""

import sys

import pytest

def hermes_state_import_error():
    """``None`` when this interpreter can ASSEMBLE AND OPEN a real session
    store through the public 1.0.2 doors, else the failure as text.

    t_711a587a re-probed this capability: the pre-port probe was
    ``from hermes_state import SessionDB``, and importing the shim happened to
    pull ``hermes_yaml -> ruamel``, which is what made a thin interpreter fail
    it. The public surface does NOT import that chain — every public name
    (``persistence_assembly``, ``NewSession``, ``NewMessage``…) imports fine on
    the thin p313 sibling, and only ``open_persistence(..., eager=True)``
    reaches the missing dependency (measured 2026-12-25, both interpreters,
    ``docs/audits/sessiondb-port-enumeration-t_711a587a.md``). So the honest
    probe ATTEMPTS A REAL EAGER OPEN of a throwaway profile: anything weaker
    under-gates, and under-gating is the exact drift GAP-D-1 exists to
    prevent (a gated case RED on the sibling, not skipped).

    A SUCCESS is cached at module level — a door that opened once cannot
    un-open for this process. A FAILURE is never cached: the hermes-agent tree
    can reach ``sys.path`` later than any one attempt (the production
    resolvers insert it themselves), and a stale "not available" would
    silently skip tests that could have run.

    The function name keeps the pre-port spelling as the fence's stable
    handle (renaming it is a card of its own); nothing imports
    ``hermes_state`` anymore.
    """
    global _OPEN_OK
    if _OPEN_OK:
        return None
    try:
        import tempfile
        from pathlib import Path
        from persistence_assembly import open_persistence, profile_scope
        with tempfile.TemporaryDirectory() as td:
            probe_home = Path(td) / "profile-gap-probe"
            probe_home.mkdir()
            store = open_persistence(profile_scope(home=probe_home),
                                     eager=True)
            store.close()
        _OPEN_OK = True
        return None
    except Exception as exc:  # noqa: BLE001 — the exception IS the report
        return f"{type(exc).__name__}: {exc}"


_OPEN_OK = False


def require_hermes_state():
    """Skip the calling test when no real store can be opened here."""
    error = hermes_state_import_error()
    if error is not None:
        pytest.skip("hermes session store not openable on this interpreter "
                    f"({error}) — needs the hermes-agent runtime / "
                    "hermes venv, not just pytest (t_02c98915, re-probed "
                    "t_711a587a)")


# --------------------------------------------------------------------------- #
# Capability 2 — can this interpreter reach hermes' OWN profile library?
# --------------------------------------------------------------------------- #

def hermes_profile_library_import_error():
    """``None`` when ``hermes_cli.profiles`` imports here, else the error as text.

    The capability ``test_profile_root.py`` needs is NOT ``SessionDB``: its
    gated cases spawn CHILDREN (``sys.executable``, an env with ``PYTHONPATH``
    and the virtualenv vars dropped — see ``_child_env``) that resolve and write
    through the REAL ``hermes_cli.profiles``:
    ``profile_root._native_profiles_dir()`` for the root answer and
    ``routes_profiles._profiles_module()`` for the write. When that import fails
    the root answers ``None``, the write raises ``ModuleNotFoundError`` and
    ``profile_root.divergence()`` omits the key — three failure shapes, one
    cause (measured: ``6 failed`` on the thin interpreter at ``72f65838``).

    Unlike :func:`hermes_state_import_error` there is no module-level attempt:
    importing the real ``hermes_cli`` into this leg's ``sys.modules`` at
    collection time is exactly what the profile tests inject a fake for
    (``fake_hermes``, ``test_c8_hermes_cli_unimportable_...``), and the probe is
    called once per gated test, so there is nothing to cache.

    The probe runs in the PARENT while the assertion runs in the CHILD, and the
    two can only disagree in the SAFE direction: the child's ``sys.path`` is a
    subset of the parent's apart from the repo dirs (``PYTHONPATH``,
    ``VIRTUAL_ENV`` and ``CONDA_PREFIX`` are dropped for the child, and the
    parent has the plugin dir plus the test dir inserted by ``conftest``), so a
    parent that cannot import it means the child cannot either, while a parent
    that CAN and a child that cannot leaves the test RUNNING and red. Under-report
    (a false skip) is not reachable; over-report keeps the gate honest.
    """
    try:
        from hermes_cli.profiles import get_profile_dir  # noqa: F401
        return None
    except Exception as exc:  # noqa: BLE001 — the exception IS the report
        return f"{type(exc).__name__}: {exc}"


def require_hermes_profile_library():
    """Skip the calling test when hermes' profile library is unreachable here.

    Same posture as :func:`require_hermes_state` — a real ``pytest.skip()``
    carrying the import error itself, visible through the canonical runner's
    ``-rs``, keyed on a capability and never on a version (t_02c98915).

    ANTI-VACUITY (the constraint this gate was written under, t_2cc3d482). The
    predicate is the one ``profile_root._native_profiles_dir()`` itself uses, so
    the gate can only fire when the assertion it guards is unsatisfiable for
    that same reason, and ``test_f1_hermes_gate_agrees_with_the_resolver_it_guards``
    pins that equality on EVERY interpreter, gated or not. The unimportable branch
    of the guard is not this gate's coverage either: ``test_c8_...`` and
    ``test_c9_...`` assert it in-process with ``roots.hermes = None`` injected,
    so they run (and must pass) on the thin interpreter too.
    """
    error = hermes_profile_library_import_error()
    if error is not None:
        pytest.skip("hermes_cli.profiles not importable on this interpreter "
                    f"({error}) — these cases spawn a child on "
                    f"{sys.executable} that resolves and writes through the "
                    "real hermes profile library; needs the hermes-agent "
                    "runtime / hermes venv, not just pytest (t_2cc3d482)")


# --------------------------------------------------------------------------- #
# Capability 3 — can this interpreter reach the 1.0.2 public persistence doors?
# --------------------------------------------------------------------------- #

def persistence_doors_import_error():
    """``None`` when the 1.0.2 read doors import here, else the error as text.

    The capability ``test_routes_activity.py`` needs for its fake-reader feed
    cases is NOT ``SessionDB``: production
    ``routes_activity._recent_tool_calls`` builds its scan requests from the
    REAL public request types
    (``persistence.conversation.messages.TranscriptRead`` and
    ``persistence.conversation.sessions.RecentBrowseQuery``). On a thin
    interpreter those imports raise INSIDE the production call, the route's
    degrade-to-honest-200 path absorbs them as an empty tool-call feed, and
    the assertions on feed CONTENT go RED instead of skipping — measured on
    the CI thin leg (run 48954970848, and reproduced locally on a
    requirements-ci-only venv, 2 failed / 10 passed / 1 skipped).

    Same no-caching posture as capability 2: the check runs at call time,
    because the hermes tree can reach ``sys.path`` later than collection.
    """
    try:
        from persistence.conversation.messages import TranscriptRead  # noqa: F401
        from persistence.conversation.sessions import RecentBrowseQuery  # noqa: F401
        return None
    except Exception as exc:  # noqa: BLE001 — the exception IS the report
        return f"{type(exc).__name__}: {exc}"


def require_hermes_persistence_doors():
    """Skip the calling test when the 1.0.2 persistence doors are unreachable.

    Same posture as :func:`require_hermes_state` — a real ``pytest.skip()``
    carrying the import error itself, visible through the canonical runner's
    ``-rs``, keyed on a capability and never on a version (t_02c98915).
    """
    error = persistence_doors_import_error()
    if error is not None:
        pytest.skip("persistence.conversation doors not importable on this "
                    f"interpreter ({error}) — routes_activity builds its "
                    "scan requests with the real 1.0.2 request types; needs "
                    "the hermes-agent runtime / hermes venv, not just pytest "
                    "(t_b66740cd)")
