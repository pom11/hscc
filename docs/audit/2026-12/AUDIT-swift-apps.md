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

### F-1 · HSCCClient never exercises the W20 404/5xx failover that WidgetDataClient does — CONFIRMED · Severity: High

- `ios-app/Sources/HSCC/HSCCClient.swift:142-146` | business logic: the app client's
  ONE transport loop classifies ANY HTTP answer as `.answered` — a 404 or 5xx from one
  address stops the failover loop and is surfaced as the final answer. |
  Repro (static, deterministic): the only `.answeredUnusable` producer in the tree is
  `ios-app/Sources/Shared/WidgetDataClient.swift:464`
  (`grep -rn answeredUnusable ios-app/Sources` → 1 hit); `HSCCClient.send` never
  returns it. The contract at `ios-app/Sources/Shared/SharedStore.swift:502-504`
  states every client walking `HostFailover.run` must fail over on 404/5xx
  ("Pinning a broken/older address after a 404 or 500 is how a healthy fallback never
  got tried (audit W20)") — the app-side client does not honor it.
- Consequence: with a multi-address cluster (LAN + tailnet, same daemon version skew,
  or one stale address still answering), an app screen hard-fails with 404/502 while
  the same read on a widget transparently fails over to the healthy address.
- Secondary effect: `.answered` is also the pin signal —
  `SharedStore.swift:604 remember(host)` — so the app pins a 404-ing address as
  "last working", making it tried FIRST on every subsequent request from every
  process that shares the App Group key.

### F-2 · `cardDiff` persists diff payloads into the 40-entry StateCache, contradicting its own comment — CONFIRMED · Severity: Medium

- `ios-app/Sources/HSCC/HSCCClient.swift:396-397` claims "Query GETs are not persisted
  to the StateCache — diffs are read-once review data, so that's correct here", but
  `cardDiff` routes through `get(path:queryItems:)`
  (`HSCCClient.swift:217-244`), whose only cache skip is the `before`-cursor rule
  (`:233-236`). `cardDiff` sends `offset`/`limit`, so every diff window IS stored,
  keyed `/v1/review/<id>/diff` — a unique key per card.
- `StateCache` is capped at 40 entries with timestamp-eviction
  (`ios-app/Sources/HSCC/StateCache.swift:23,55-65`) and holds raw JSON blobs in
  `UserDefaults`. Business logic: each viewed card's diff page competes with the 12
  canonical offline endpoints for those 40 slots and pushes whole-diff JSON into
  UserDefaults; nothing ever reads the diff keys back (`EndpointPath`
  `StateCache.swift:101-122` has no diff entry).
- Repro (static): trace store() call sites for path `/v1/review/…/diff` — only
  reachable via the caching variant, unconditional on `offset`/`limit` requests.
- Severity rationale: no user-visible wrong data (keys are never read back), but
  defeats the "bounded" guarantee and can evict real last-known state after browsing
  a review queue; the false in-code comment will mislead the next change.

