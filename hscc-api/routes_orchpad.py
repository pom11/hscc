"""Two read-only orchpad routes, one shared binary rule (t_e4e700fd, t_24bcd722).

* ``GET /v1/orchpad/overview`` — the cross-pad overview: a passthrough of
  ``orchpad show --all-under <profiles> --json``, backed by
  ``hscc_daemon.orchpad_overview.run_overview()`` — the SAME command the
  ``orchpad_overview`` agent tool calls and the operator's own terminal.
* ``GET /v1/orchpad`` — the single configured pad projected into widget-safe
  15-key item rows, backed by ``hscc_daemon.orchpad_pad.run_pad_view()``
  (``orchpad show --json``; notes capped server-side at 200 chars). The pad
  dir is orchpad's own configured one — never a request parameter, never a
  hard-coded path.

No handler-local pad parsing; no writes (``show`` reads only).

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


def _backing_run_pad_view(pad_dir=None):
    """The monkeypatch seam AND the single-pad read — the `_backing_*` rule."""
    from hscc_daemon import orchpad_pad  # noqa: PLC0415
    return orchpad_pad.run_pad_view(pad_dir=pad_dir)


def handle_orchpad(server, ctx, query, body):
    """GET /v1/orchpad — one configured pad as 15-key, widget-safe item rows.

    The single-pad sibling of /v1/orchpad/overview: that one totals across
    pads, this one projects items for a widget (notes capped at 200 chars
    server-side — the payload is render-safe by contract). The pad dir is
    never taken from the request: the backing runs ``orchpad show --json``
    and lets the orchpad CLI resolve its OWN configured pad ($ORCHPAD_HOME,
    else ~/.orchpad), so the route and the operator's terminal read one pad.
    Every degradation (missing/failing orchpad) is 200 with ok=false and the
    same key set — never a 500 on a surface a widget polls.
    """
    try:
        data = _backing_run_pad_view()
    except Exception as exc:  # noqa: BLE001 — the backend swallows, belt-and-braces
        raise ApiError(500, "orchpad_pad_failed",
                       f"orchpad pad view failed: {exc}",
                       "Orchpad pad view unavailable.")
    return 200, data


ROUTES.append(("GET", re.compile(r"^/v1/orchpad/overview$"),
               handle_orchpad_overview))
ROUTES.append(("GET", re.compile(r"^/v1/orchpad$"), handle_orchpad))
