"""GET /v1/orchpad/overview — cross-pad orchestrator overview (read-only).

Backing is ``hscc_daemon.orchpad_overview.run_overview()`` — the SAME command
the ``orchpad_overview`` agent tool calls and the operator's own
``orchpad show --all-under``: orchpad owns the cross-pad view (operator
re-scope, t_e4e700fd), this route only exposes its JSON over HTTP. No
handler-local pad parsing; no writes (``show`` reads only).

Reads are deliberately OUT of the profile_root write-guard's scope (D11 there);
the profiles dir is this server's ambient ``HERMES_HOME`` ladder, exactly the
default the agent tool uses, so the two surfaces resolve identically.
"""

from __future__ import annotations

import re

from api_server import ROUTES, ApiError


def handle_orchpad_overview(server, ctx, query, body):
    """GET /v1/orchpad/overview — orchpad's JSON, token-gated like every route."""
    from hscc_daemon import orchpad_overview  # noqa: PLC0415
    try:
        data = orchpad_overview.run_overview()
    except Exception as exc:  # noqa: BLE001 — the backend swallows, this is belt-and-braces
        raise ApiError(500, "orchpad_overview_failed",
                       f"orchpad overview failed: {exc}",
                       "Orchpad overview unavailable.")
    return 200, data


ROUTES.append(("GET", re.compile(r"^/v1/orchpad/overview$"),
               handle_orchpad_overview))
