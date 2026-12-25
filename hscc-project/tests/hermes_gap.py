"""One definition of "can THIS interpreter open a real Hermes session store?"
for the hscc-project leg (t_02c98915; re-probed onto the public doors by
t_711a587a; folded out of this leg's two private gate copies by t_09ef54c3).

WHY A MODULE. Both gated files here used to carry their own private
``_require_hermes_state`` copy (probe = ``from hermes_state import
SessionDB``). The api-leg fence
(``hscc-api/tests/test_hermes_gap_single_posture.py``) forbids exactly that
private-copy shape — one gate per capability per leg, in the owner module —
and a per-leg-policed copy drifting a second time is how the api leg's
"RED on the sibling" incidents happened. This is that owner module, the same
pattern ``hscc-cluster`` and ``hscc-roles`` carry.

Capability 1 — ``require_hermes_state()`` — can this interpreter ASSEMBLE AND
OPEN a real session store through the public 1.0.2 doors (the
``test_session_discovery`` real-store family and
``test_project_hermes_surface`` runtime-premise family). It is a real
eager-open probe, not an import probe, for the reason t_711a587a measured
(``docs/audits/sessiondb-port-enumeration-t_711a587a.md``): every public
name imports fine on the thin p313 sibling and only the OPEN reaches the
missing dependency — a pure-import gate under-gates, which is the drift
GAP-D-1 (t_02c98915) exists to prevent.

The function names keep the pre-port spelling as the fleet's stable fence
handle (renaming is a deliberate cross-leg sweep, t_711a587a decision);
nothing imports ``hermes_state`` anymore.

Importable as a bare module because pytest puts this directory on
``sys.path`` — the way ``rich_layout`` is imported here.
"""

import pytest


def hermes_state_import_error():
    """``None`` when this interpreter can ASSEMBLE AND OPEN a real session
    store through the public 1.0.2 doors, else the failure as text.

    Same probe as the api-leg copy (t_711a587a re-probe, verbatim posture):
    ATTEMPT A REAL EAGER OPEN of a throwaway profile. A SUCCESS is cached at
    module level — a door that opened once cannot un-open for this process. A
    FAILURE is never cached: the hermes-agent tree can reach ``sys.path``
    later than any one attempt (the production resolvers insert it
    themselves), and a stale "not available" would silently skip tests that
    could have run.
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
    """Skip the calling test when no real store can be opened here.

    A real ``pytest.skip()`` carrying the failure itself, visible through the
    canonical runner's ``-rs``, keyed on a capability and never on a version
    (t_02c98915).
    """
    error = hermes_state_import_error()
    if error is not None:
        pytest.skip("hermes session store not openable on this interpreter "
                    f"({error}) — needs the hermes-agent runtime / "
                    "hermes venv, not just pytest (t_02c98915, re-probed "
                    "t_711a587a)")
