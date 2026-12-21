# AUDIT — Swift app clients: state handling, error paths, served-endpoint assumptions

Card: t_569e927f · HSCC-AUDIT-2026-12 child · READ-ONLY (no fixes shipped with this doc)
Base: `main @ 59fc351808` · Branch: `audit/swift-apps-clients-t_569e927f`

## Scope / method

Surfaces audited (client layer of the two Swift apps):

- `ios-app/Sources/HSCC/` — `HSCCClient.swift` (main API client), `APIError.swift`,
  `StateCache.swift`, `ConnectionMonitor.swift`, `FleetServing.swift`,
  `ServingPlacement.swift`, `SettingsStore.swift`, `KeychainStore.swift`
- `ios-app/Sources/Shared/` — `WidgetDataClient.swift`, `OrchpadReading.swift`,
  `SharedStore.swift`, other widget reading helpers
- `macos-app/Sources/HSCCMac/` — client + state files
- Server cross-check: `hscc-api/api_server.py` `ROUTES` registry + per-route handlers,
  used to test the clients' served-endpoint assumptions (path existence, required
  params, response-shape decoding).

Method: full read of each client file; every path/query/body literal extracted and
matched against the server route registry; every non-optional decode field checked
against what the server actually emits for that route; error-path branches (non-2xx,
timeout, decode failure) traced to their user-visible outcome. Repro scripts live in
`tests/` of this branch where a claim is machine-checkable (per the 13:06 audit-law
directive: stubs asserted, no live effects, nothing touching :4000 / `~/.hscc`).

Severity grades: Critical = reproduced failure. Findings without a reproduced failure
are capped at High and labeled CONFIRMED (code path deterministic, cited) or UNVERIFIED.

## Findings

(none yet — being populated)
