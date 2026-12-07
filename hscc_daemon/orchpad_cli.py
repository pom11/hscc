"""`hscc orchpad monitor [--live]`: the orchestrator pads, rendered by orchpad.

Thin door, by design (card t_b702f04f). orchpad is a standalone tool and OWNS
the pad format and every rendering of it — so this module owns no formatting
engine, no pad parsing and no state. It does exactly three things:

  1. resolve the ``orchpad`` binary through
     ``hscc_daemon.orchpad_overview.resolve_orchpad_bin`` (the same resolver
     the ``orchpad_overview`` tool and ``GET /v1/orchpad/overview`` use —
     PATH first, then the directory next to ``sys.executable``),
  2. resolve the configured pad root through
     ``hscc_daemon.orchpad_overview.default_profiles_dir`` (the HERMES_HOME
     ladder behind the API route's ``--all-under``; never a hard-coded path),
  3. hand off to the child process and pass its terminal through untouched.

Which command runs follows the monitor family's precedent (kanban/cards/
cluster): no flag renders ONE frame (``orchpad show --all-under <dir>``),
``--live`` refreshes until Ctrl-C (``orchpad watch --all-under <dir>``,
orchpad's own change-triggered redraw loop). Read-only by construction:
``show`` and ``watch`` read pad files and write nothing.
"""

from __future__ import annotations

import subprocess
import sys

VALID_SUBCOMMANDS = ("monitor",)

#: The two orchpad commands this door may ever run (args + ``--all-under``
#: + the resolved dir). SHOW is the one-shot frame, WATCH the live loop.
SHOW_ARGS = ["show", "--all-under"]
WATCH_ARGS = ["watch", "--all-under"]

HELP = """\
hscc orchpad monitor [--live]

Watch this host's orchestrator pads, rendered by the standalone orchpad
tool itself. A thin door: hscc resolves the orchpad binary and the
configured pad root — the same resolution behind
GET /v1/orchpad/overview — runs one orchpad read command, and passes its
terminal through untouched. No parsing, no formatting, no state here.

  (default)       one frame via `orchpad show --all-under <dir>`
  --live          refresh until Ctrl-C via `orchpad watch --all-under <dir>`

Keys (--live): Ctrl-C ends the loop (orchpad's own watcher owns the
redraw; hscc adds no key handling).

Read-only: only orchpad's own read commands are ever run — this door
never writes a pad. Needs the orchpad tool installed; `hscc doctor`
shows the orchpad row, and a missing binary is reported with how to fix
it rather than a stack trace.
"""

MISSING_BIN = (
    "orchpad is not installed — the pad view lives in the standalone "
    "orchpad tool.\n"
    "Install it via hscc-bootstrap (the installer wires it into the Hermes "
    "venv); `hscc doctor` shows the orchpad row."
)


def _parse(rest):
    """``(opts, error)`` for ``hscc orchpad monitor``. Unknown tokens error."""
    opts = {"live": False}
    for tok in rest:
        if tok == "--live":
            opts["live"] = True
        else:
            return opts, f"unknown argument for 'hscc orchpad monitor': {tok}"
    return opts, None


def _run_child(argv):
    """Foreground the child on this terminal; return a shell exit code."""
    try:
        rc = subprocess.run(argv).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        print(f"error: orchpad failed to start: {exc}", file=sys.stderr)
        return 1
    # Signal-killed children report a negative code; surface it the way a
    # shell would (128 + signal, floored at a plain failure).
    return 130 if rc < 0 else rc


def cmd_orchpad(argv) -> int:
    """``hscc orchpad`` group dispatcher. Help first, then the one verb."""
    if (not argv or argv[0] in ("-h", "--help", "help")
            or "-h" in argv or "--help" in argv):
        print(HELP, end="")
        return 0
    if argv[0] not in VALID_SUBCOMMANDS:
        print(f"unknown orchpad subcommand: {argv[0]}\n"
              f"Valid subcommands: {', '.join(VALID_SUBCOMMANDS)}",
              file=sys.stderr)
        return 2
    opts, err = _parse(argv[1:])
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 2

    # Resolution is IMPORTED, never duplicated: one resolver for binary and
    # pad root, shared with the tool and the route (t_e4e700fd's parity rule).
    from hscc_daemon import orchpad_overview

    bin_path = orchpad_overview.resolve_orchpad_bin()
    if not bin_path:
        print(MISSING_BIN, file=sys.stderr)
        return 1
    child = [bin_path, *(WATCH_ARGS if opts["live"] else SHOW_ARGS),
             orchpad_overview.default_profiles_dir()]
    return _run_child(child)
