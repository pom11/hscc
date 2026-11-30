"""The ``orchpad_overview`` agent tool (t_e4e700fd).

A read-only cross-pad view over every orchestrator pad, delegated to
``hscc_daemon.orchpad_overview.run_overview`` — which in turn delegates to the
orchpad CLI's own ``show --all-under --json``. No pad logic lives here: the
handler exists so the registered tool, the ``GET /v1/orchpad/overview`` route
and the operator's ``orchpad show`` all read the one command (parity by
delegation, per the hscc tool pattern).

The main-orchestrator-only requirement is satisfied by the existing gate:
``register()`` in ``__init__.py`` registers this table only where the home
resolves to the configured main orchestrator (R3/D-B, ``cluster_tools_allowed``).
"""

ORCHPAD_OVERVIEW_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
}


def orchpad_overview() -> dict:
    """Cross-pad orchestrator overview — the passthrough receipt."""
    from hscc_daemon import orchpad_overview as backend  # noqa: PLC0415
    return backend.run_overview()
