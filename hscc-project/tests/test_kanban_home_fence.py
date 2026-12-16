"""The leg-level kanban fence is PINNED (t_2dd37b18).

Root cause this pins against: hermes resolves the board root through
``kanban_db.kanban_home()`` = ``HERMES_KANBAN_HOME`` env, else
``get_default_hermes_root()`` — and a PROFILE-mode ``HERMES_HOME`` (what every
dispatched worker shell carries) resolves to the operator's NATIVE
``~/.hermes``, NOT to the profile dir. So a leg that only sandboxes
``HERMES_HOME`` (the 2.20.0-era idiom this package's conftest carried) does NOT
fence board writes: a ``project new``-era smoke measured exactly that —
``boards_root()`` returned ``~/.hermes/kanban/boards`` and the residue
(``myproj``, 0 tasks) survived in the live home for months, enumerated by the
orch-waker. See hscc-project/conftest.py ``_hermetic_kanban_home``.
"""

import os


def test_kanban_root_is_pinned_off_the_live_home():
    """The conftest pin is in place AND points away from the native home.

    Non-vacuity both ways: without the conftest fixture this env var is unset
    (KeyError -> red), and a pin that pointed back into ``~/.hermes`` — e.g. a
    future editor pointing it at a profile dir, which resolves to the native
    root — is red too.
    """
    pin = os.environ["HERMES_KANBAN_HOME"]
    native = os.path.expanduser("~/.hermes")
    assert pin, "the fence must pin a non-empty root"
    assert not os.path.abspath(pin).startswith(native + os.sep), (
        f"kanban root {pin} points back into the native home — board writes "
        "would land on the operator's live boards"
    )


def test_worker_board_location_pins_are_scrubbed():
    """The runner-level board pins (a dispatched worker's live-board pins,
    see run_tests.sh SUITE_ENV_UNSET) stay out of the leg environment: they
    override the root pin entirely."""
    for key in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
                "HERMES_KANBAN_WORKSPACES_ROOT"):
        assert key not in os.environ, f"{key} would pin a live board location"
