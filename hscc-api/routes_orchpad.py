"""GET /v1/orchpad/overview — cross-pad orchestrator overview (read-only).

Backing is ``hscc_daemon.orchpad_overview.run_overview()`` — the SAME command
the ``orchpad_overview`` agent tool calls and the operator's own
``orchpad show --all-under``: orchpad owns the cross-pad view (operator
re-scope, t_e4e700fd), this route only exposes its JSON over HTTP. No
handler-local pad parsing; no writes (``show`` reads only).

The profiles dir is an operator-level path, resolved like every other read
here: the server's ``HSCC_API_PROFILES_ROOT`` intent when set (the D1 channel
in ``profile_root.py``), else the host default from the shared backend.
"""

from __future__ import annotations

import os
import re

from api_server import ROUTES, ApiError


def _profiles_dir() -> str:
    from profile_root import INTENT_ENV  # noqa: PLC0415 - same-package module
    intent = os.environ.get(INTENT_ENV)
    if intent:
        return str(intent)
    from hscc_daemon import orchpad_overview  # noqa: PLC0415
    return orchpad_overview.default_profiles_dir()


def handle_orchpad_overview(server, ctx, query, body):
    """GET /v1/orchpad/overview — orchpad's JSON, token-gated like every route."""
    from hscc_daemon import orchpad_overview  # noqa: PLC0415
    try:
        data = orchpad_overview.run_overview(profiles_dir=_profiles_dir())
    except Exception as exc:  # noqa: BLE001 — the backend swallows, this is belt-and-braces
        raise ApiError(500, "orchpad_overview_failed",
                       f"orchpad overview failed: {exc}",
                       "Orchpad overview unavailable.")
    return 200, data


ROUTES.append(("GET", re.compile(r"^/v1/orchpad/overview$"),
               handle_orchpad_overview))
