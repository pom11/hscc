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

### F-2 · every id-path GET pollutes the 40-entry StateCache; `cardDiff`'s comment claims the opposite — CONFIRMED · Severity: Medium

- `get(path:queryItems:)` caches any non-`before` query read under the plain path
  (`ios-app/Sources/HSCC/HSCCClient.swift:229-236`), and plain `get()` caches ANY
  2xx under its path (`HSCCClient.swift:181-185`). That rule is designed for the 12
  canonical endpoints listed in `EndpointPath` (`ios-app/Sources/HSCC/StateCache.swift:101-122`)
  — but the same two helpers also serve every id-bearing path the client exposes:
  `cardDetail` (`:369-372`), `reviewDetail` (`:387-390`), `cardDiff`
  (`:398-406`), `projectDetail` (`:507-510`), `profileEditor(profile:)` (`:581-585`),
  `orchestratorChatPoll` (`:808-810`).
- Business logic: each is a key unique per card/project/job. `StateCache` is bounded
  at 40 entries with timestamp-eviction (`StateCache.swift:23,55-65`) and stores raw
  JSON blobs in `UserDefaults`. Reading a handful of cards' detail + diff windows
  evicts the offline last-known state the 12 canonical endpoints depend on — the
  offline feature silently degrades exactly for the operator who reviews the most
  cards.
- Read-back is by explicit key only — `cachedValue`/`cacheAge` consumers are
  `Views/LoadState.swift:135,148` and `Views/LogsView.swift:157`; no consumer ever
  reads an id-path key back. Every id-path store is pure cache-pollution.
- `cardDiff`'s own doc-comment says "Query GETs are not persisted to the StateCache
  — diffs are read-once review data, so that's correct here"
  (`HSCCClient.swift:396-397`). That statement is false against the helper it calls;
  the next change will trust it. (Whole-diff JSON into UserDefaults makes the size
  story worse than the count story.)
- Repro (static, deterministic): call chain `cardDiff → get(path:queryItems:) →
  isPaging guard only on name == "before" → StateCache.store(data, for:
  "/v1/review/<id>/diff")` — no branch prevents it.

### F-3 · a cluster switch with an unreadable/missing token leaves the legacy keychain mirror pointing at the PREVIOUS cluster — CONFIRMED · Severity: Medium

- `SettingsStore.publishActiveCluster()`
  (`ios-app/Sources/HSCC/SettingsStore.swift:318-338`): publishes the new
  cluster's host/port/fallbacks to the App Group keys, then
  `if let t = KeychainStore.readToken(forCluster: c.id) { KeychainStore.saveToken(t) }`
  — with NO else branch. When the new cluster's per-cluster token is absent or
  unreadable, the legacy bare `api-token` mirror keeps the PREVIOUS cluster's
  secret while host/port already name the new cluster.
- Reachable states are real, not theoretical:
  `saveCluster` activates a brand-new cluster even when its token write failed
  (`SettingsStore.swift:228-251` — `tokenSaveFailure` is surfaced but activation
  still proceeds, `:246-250`), and the legacy-import path only backfills the
  per-cluster token when a legacy one exists (`:150`).
- Who consumes the stale pair: `APIConfig.load()` reads
  `KeychainShared.readToken()` + the legacy host key
  (`ios-app/Sources/Shared/SharedStore.swift:1384-1393`) — i.e. every widget
  refresh, Live Activity driver and the macOS menu-bar app sign requests to the
  NEW host with the OLD token. Every read 401s; the surfaces render
  "check your token" (`APIError.swift:31-33`) while the operator's stored token
  for that cluster is fine — the mirror is stale.
- Secondary (hygiene): `deleteCluster` → all clusters gone clears
  host/port/fallbacks/last-working (`SettingsStore.swift:320-325`) but never
  deletes the legacy token mirror — a bearer secret persists in the Keychain with
  no cluster behind it.
- Severity rationale: wrong-token cross-cluster signing on every extension
  surface, triggered by a Keychain write failure that the app already detects;
  never a silent data-corruption, and the app-side client (per-cluster token)
  stays honest, so capped at Medium.

### F-4 · mutating POSTs are blind-retried on the next address after a 4 s transport timeout (multi-address clusters) — CONFIRMED code path, UNVERIFIED end-state · Severity: High

- The retry is in the shared loop, not per-method: `HSCCClient.post(...)` builds a
  request and hands it to `send` (`ios-app/Sources/HSCC/HSCCClient.swift:259-273`);
  `send` walks every address and re-runs `build(host)` +
  `session.data(for: req)` per host (`:135-150`), with no method check anywhere.
  `HostFailover.attemptTimeout` caps EACH attempt at 4 s once a cluster has more
  than one address (`SharedStore.swift:513,587-590`).
- Business-logic statement: for a cluster with a LAN + tailnet pair, a first
  address that is merely SLOW (>4 s to first byte) produces a transport timeout,
  and the identical POST — same `confirm: true` body — is re-sent to the second
  address. These routes are non-idempotent by design: `dispatchCard`
  (`HSCCClient.swift:713-729`) creates a kanban card, `orchestratorChatStart`
  (`:784-799`) can decompose and dispatch work, `escalateRun`/`recoverBlockedCard`
  act on cards, `mergeCard` merges. A retry-on-timeout is an at-least-once
  mutation with no idempotency key, no de-dup token, and no server-visible
  client request id to collapse duplicates with.
- `orchestratorChatStart` sets `timeout: 30` "because the POST returns in
  milliseconds" (`:791-798`) — but that 30 s is silently clamped to 4 s per
  attempt whenever the cluster has a fallback address, so a daemon that takes
  4-30 s to answer (busy GIL, cold start) exactly triggers the retry.
- Classification: the code path (POST re-issued on transport timeout) is
  deterministic from the cited lines — CONFIRMED. Whether any given route
  double-applies depends on its server-side guard; that end-state was NOT
  reproduced (Swift URLSession not executable under this lane's compile-only
  gate; driving the Python server would not exercise the Swift retry either).
  Per audit law this is capped at High, not Critical.
- Note: GET reads sharing the same retry are harmless-by-accident — every read
  route here is side-effect-free per the WIDGET_DATA_CONTRACT's read-only set.

## Method / coverage statement

- Path-registry cross-check executed and green, as a COLLECTED test:
  `hscc-api/tests/test_swift_clients_route_crosscheck_t_569e927f.py` parses every
  `ROUTES.append((...))` server registration (inline, named-constant and
  table-loop forms — 101 patterns) and all 60 client call sites
  (`HSCCClient.get/post` literals incl. interpolation fills, plus the
  `WidgetDataPath` closed set). Result at HEAD of this branch: **0 unmatched** —
  no Swift client path points at an unregistered route. Pure file parsing: no
  imports, no subprocess, no state reads (per the 12:5x directive).
- `macos-app` verified to have no second HTTP client
  (`macos-app/Sources/HSCCMac/DashboardMonitor.swift:9` — "There is no second
  HTTP client"): it consumes `WidgetDataClient`, so the F-1 asymmetry means the
  Mac surface DOES get W20 failover while the iOS app surface does not.
- Reviewed with no findings surfaced: `APIError.swift` (envelope + fallback
  shape, honest decode/transport wording), `ConnectionMonitor.swift` /
  `ConnectionProbe` (no-pin contract holds on both passive and probe paths),
  `FleetServing.swift` (pure read-model formatting, cannot issue requests),
  `StateCache.clear()` wiring on explicit switches
  (`SettingsStore.selectCluster/deleteCluster` both call
  `resetCachedStateOnSwitch`), `WidgetDataClient.load` failure taxonomy +
  `allAlerts` page-advance guard (`:358-385`, refuses non-advancing cursors),
  cron `jobs` optionality matching its documented degraded shape.

