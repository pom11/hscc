import Foundation

// ---------------------------------------------------------------------------
// WidgetDataClient.swift — the ONE read-only HTTP client for the extension
// surfaces (widget timeline providers, and the app-side drivers that feed a
// Live Activity's ContentState) and the macOS menu bar app's alert poll.
//
// The 2026-11-17 pivot made ios-app a widget + Live Activity client
// (`docs/WIDGET_DATA_CONTRACT.md` is the authority on what may be read and what
// may be rendered). This file is the only path from an extension to the cluster,
// and it is READ-ONLY BY CONSTRUCTION, three ways over:
//
//   1. it can build exactly one HTTP method — GET. `httpMethod` is a literal
//      below; there is no body parameter and no method-name parameter anywhere
//      in the type, so there is nothing to pass a mutation through.
//   2. it only fetches a path named in `WidgetDataPath.all` — the closed set of
//      routes the widget datasets are served by. Anything else fails with
//      `.pathNotAllowed` BEFORE a request is built, so a later card cannot reach
//      a mutating route by inventing a string.
//   3. it decodes into the shared payload types (`SharedModels.swift`) and hands
//      them back. It writes nothing: no App Group value, no `Data` blob of a
//      response — persisting the projection rather than the response is
//      `SharedStore.swift`'s job, per §7.
//
// Connection settings and auth are REUSED UNCHANGED, not re-derived. Host + port
// come from `APIConfig.load()` (the App Group suite the app's `SettingsStore`
// writes) and the bearer token from the shared keychain (`KeychainShared`), read
// per client — so every surface talks to the same cluster with the same
// credential the app has. The headers match `HSCCClient` exactly:
// `Authorization: Bearer <token>` + `Accept: application/json`, over plain
// `http://`, because Tailscale is the transport and design §D rules TLS out of
// scope. The token is never logged, never rendered, and never carried in a
// failure value.
//
// WHAT A TIMELINE PROVIDER GETS — the two things a nil-returning GET cannot
// express, and which every widget re-implemented by hand before this file:
//
//   * `WidgetDataFailure` — which kind of failure it was. `nil` cannot tell
//     "not configured" from "cluster down" from "the server answered and we
//     could not read it", and those three need different widgets: the first
//     invites setup, the second shows last-known data with its age, the third
//     says the app and the cluster disagree. `showsStaleData` is where that rule
//     lives, so no surface can invent its own (t_5c554c5b: an UNCONFIGURED app
//     must never render as "can't reach the cluster").
//   * `WidgetDataOutcome` + `WidgetData.read(using:lastKnown:_:)` — the ONE
//     stale-while-error rule: a successful read is `.live`; a failure that is
//     allowed to fall back yields `.stale(value, ageMinutes:, reason:)` from the
//     caller's snapshot; anything else is `.failed`. A provider switches on the
//     outcome and never has to decide whether a stale tile is honest.
//
// `timeout` is a per-request wall-clock ceiling, not URLSession's 60 s default:
// an extension that overruns its own budget is killed silently (§2), which is a
// worse outcome than a `.timeout` a surface can render.
// ---------------------------------------------------------------------------

/// The closed set of routes the widget datasets are served by (§3 plus the
/// card-R3 alert feed), and
/// nothing else. A read that is not listed here is refused — that is what makes
/// "no mutation calls at all" a property of this file rather than a promise.
enum WidgetDataPath {
    /// Dataset 1 — projects (§5.1, `reuse`).
    static let projects = "/v1/projects"
    /// Dataset 2 — board status counts (§5.2, §6). The one route no older
    /// endpoint can serve; `done` lives here or nowhere.
    static let mobileSummary = "/v1/mobile/summary"
    /// Datasets 3 + 4 — the kanban trio (§5.3, §5.4). Also the ONLY sanctioned
    /// card-list route: §8.3 forbids `/v1/cards` in an extension.
    static let kanbanRunning = "/v1/kanban/running"
    static let kanbanBlocked = "/v1/kanban/blocked"
    static let kanbanStale = "/v1/kanban/stale"
    /// Dataset 5 — cluster monitor (§5.5): the per-node sample, the daemon-host
    /// sidecar, and the two fleet-state reads a `large` cluster tile renders.
    static let clusterMonitor = "/v1/cluster/monitor"
    static let clusterStatus = "/v1/cluster/status"
    /// `GET /v1/cluster/history` — the recorder's stored series (the one route
    /// here that answers about the past instead of the present).
    static let clusterHistory = "/v1/cluster/history"
    static let daemonHost = "/v1/daemon/host"
    static let autodownStatus = "/v1/autodown/status"
    /// Dataset 7 — the operator alert feed (`GET /v1/alerts`, card R3).
    /// `hscc notify` is the writer; this is the read the "Needs me" widget and
    /// the macOS dropdown project. The route is paging-ordered ascending; the
    /// surface's own projection applies the newest-first order and the
    /// unacknowledged filter (`NeedsMeReading.swift`).
    static let alerts = "/v1/alerts"
    /// Dataset 8 — the local merge queue's read-only rows
    /// (`GET /v1/merge-queue`, card MQ4). The daemon owns the queue; this is
    /// the same projection `hscc kanban monitor` draws.
    static let mergeQueue = "/v1/merge-queue"
    /// Dataset 9 — the single configured orchpad pad as widget-safe item
    /// rows (`GET /v1/orchpad`, t_24bcd722). The server caps notes at 200
    /// chars and drops urls to booleans, so one read always fits a tile.
    static let orchpad = "/v1/orchpad"

    /// Every path this client will fetch. Additive only, and only for a read.
    static let all: Set<String> = [
        projects, mobileSummary,
        kanbanRunning, kanbanBlocked, kanbanStale,
        clusterMonitor, clusterStatus, clusterHistory,
        daemonHost, autodownStatus,
        alerts, mergeQueue,
        orchpad,
    ]

    static func isReadPath(_ path: String) -> Bool { all.contains(path) }
}

/// The read-only client. Construct one per timeline refresh (it is a value type
/// holding a reference to the process-wide session), read the datasets, hand the
/// decoded payloads to the surface's own projection — and throw the response
/// away.
struct WidgetDataClient {
    /// Per-request ceiling for a read an extension performs.
    ///
    /// 8 s, measured against the payloads §4 sizes: the largest read a surface
    /// makes is 10.7 KB (`cluster/monitor`, up-state) and the budget is ≤ 2
    /// requests per refresh (§2). 8 s each leaves an extension room to decode,
    /// project and render inside its own wall-clock ceiling instead of being
    /// killed mid-load. It is also long enough that a slow-but-working tailnet
    /// link is a `.timeout` a human can read, not a silent blank.
    static let defaultTimeout: TimeInterval = 8

    /// Cluster reads have a larger budget than the rest of the datasets.
    ///
    /// `/v1/cluster/monitor` shells out with a 10 s inner budget and
    /// `/v1/cluster/status` with 15 s (`hscc-cluster/hscc.py`). A client that
    /// shrinks a healthy read to 4 s just because a fallback address exists
    /// classifies a working daemon as "Timed out" (audit W19). The API's own
    /// 20 s snapshot cache (routes_cluster.py) makes the steady-state read
    /// cheap; this ceiling covers the cold fill.
    static let clusterReadTimeout: TimeInterval = 18

    let config: APIConfig
    /// The ceiling this client puts on every request it builds.
    let timeout: TimeInterval
    /// Internal, not private, so the headless gate can assert that two
    /// production clients really do share the one session below.
    let session: URLSession

    /// ONE session for every client in this process (t_c24521ef).
    ///
    /// A widget timeline refresh constructs a client, and this used to construct
    /// a fresh `URLSession` that was never invalidated: each refresh left its
    /// own keep-alive connection in a pool nothing could drain until the
    /// extension process died. Polling several widgets against a 256-FD
    /// launchd soft limit starved the API (EMFILE on every route). One shared
    /// session keeps a single bounded pool and reuses its keep-alives.
    private static let sharedSession: URLSession = makeSession()

    /// `session` is injectable so the headless gate
    /// (`scripts/widget_data_client_check.sh`) can drive this exact type with a
    /// stubbed transport. Production call sites pass nothing.
    init(config: APIConfig,
         timeout: TimeInterval = WidgetDataClient.defaultTimeout,
         session: URLSession? = nil) {
        // Clamped, not trusted: a 0 or negative ceiling would fall through to
        // URLSession's own 60 s default — the value this field exists to avoid.
        let ceiling = timeout > 1 ? timeout : 1
        self.config = config
        self.timeout = ceiling
        self.session = session ?? Self.sharedSession
    }

    /// A client for the shared settings, or nil when the operator has not
    /// configured a target yet (no host, or no token). Nil here is the honest
    /// "invite setup" signal — see `WidgetDataFailure.notConfigured`.
    static func makeIfConfigured(timeout: TimeInterval = WidgetDataClient.defaultTimeout) -> WidgetDataClient? {
        guard let config = APIConfig.load() else { return nil }
        return WidgetDataClient(config: config, timeout: timeout)
    }

    private static func makeSession() -> URLSession {
        let configuration = URLSessionConfiguration.default
        // The real per-read ceiling is `request.timeoutInterval`, set in
        // `load()`, so it stays meaningful for an injected/custom timeout. The
        // session-level values are only a backstop for a request this client
        // did not build (60 s matches the Foundation default this type exists
        // to avoid relying on).
        configuration.timeoutIntervalForRequest = defaultTimeout
        configuration.timeoutIntervalForResource = 60
        // One refresh reads sequentially, so a small pool per host is plenty;
        // the cap keeps a shared session from fanning out into an FD burst.
        configuration.httpMaximumConnectionsPerHost = 4
        // A refresh must resolve, not wait. `waitsForConnectivity` would hold the
        // request for a route that may never come back and spend the extension's
        // whole budget on a down tailnet.
        configuration.waitsForConnectivity = false
        // Never replay a cached 200 as if it were live: age is rendered as an age,
        // from the snapshot store, or not at all.
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.urlCache = nil
        // The API is bearer-token authenticated and stateless; no cookie should
        // ever ride along with an extension's read.
        configuration.httpShouldSetCookies = false
        return URLSession(configuration: configuration)
    }

    // MARK: - The widget datasets (§3 + the alert feed), one method each

    /// Dataset 1 — `GET /v1/projects`. `{name, board}` only is decoded
    /// (`ProjectsLite`); `repo` is an absolute local path and is never decoded,
    /// so it can neither be rendered nor reach the App Group container (§7).
    func projects() async -> Result<ProjectsLite, WidgetDataFailure> {
        await load(WidgetDataPath.projects, as: ProjectsLite.self)
    }

    /// Dataset 2 — `GET /v1/mobile/summary`, the §6 compact counts.
    /// `boards` narrows it (§6 rule 2: default is every board, one request);
    /// pass an empty array to ask for all. A response whose `degraded` is true
    /// carried no counts at all — render the snapshot, never zeros (§6 rule 7).
    func mobileSummary(boards: [String] = []) async -> Result<MobileSummaryResponse, WidgetDataFailure> {
        var query: [URLQueryItem] = []
        if !boards.isEmpty {
            query.append(URLQueryItem(name: "boards", value: boards.joined(separator: ",")))
        }
        return await load(WidgetDataPath.mobileSummary, as: MobileSummaryResponse.self, queryItems: query)
    }

    /// Dataset 3 — `GET /v1/kanban/running`. Fleet-wide: `?board=` is IGNORED by
    /// this route (measured, §4.3), so board scope happens client-side and the
    /// param is deliberately not offered here.
    func kanbanRunning() async -> Result<KanbanRunningLite, WidgetDataFailure> {
        await load(WidgetDataPath.kanbanRunning, as: KanbanRunningLite.self)
    }

    /// Dataset 3 — `GET /v1/kanban/blocked`. `why` and `comments` are not
    /// decoded: card prose may quote anything a customer, a codebase or a
    /// credential ever said (§7).
    func kanbanBlocked() async -> Result<KanbanBlockedLite, WidgetDataFailure> {
        await load(WidgetDataPath.kanbanBlocked, as: KanbanBlockedLite.self)
    }

    /// Datasets 3 + 4 — `GET /v1/kanban/stale`. `olderThanDays: 0` is every
    /// non-terminal card, which is already dataset 4's row projection
    /// (title/status/board/age_days, no `body`) — the sanctioned card list.
    func kanbanStale(olderThanDays: Int = 0) async -> Result<KanbanStaleLite, WidgetDataFailure> {
        await load(WidgetDataPath.kanbanStale, as: KanbanStaleLite.self,
                   queryItems: [URLQueryItem(name: "older_than", value: String(max(0, olderThanDays)))])
    }

    /// Dataset 5 — `GET /v1/cluster/monitor`. `output` (54% of the body, an
    /// ANSI table) is not declared in `MonitorResponse`, so it is never decoded.
    /// A degraded body (`success:false`, an `error`, or no `json`) is a failure,
    /// not an empty fleet: the route now answers 503, and an older server's 200
    /// with a `speak`-only body must take the same offline path (audit W5).
    func clusterMonitor() async -> Result<MonitorResponse, WidgetDataFailure> {
        switch await load(WidgetDataPath.clusterMonitor, as: MonitorResponse.self,
                          ceiling: max(timeout, Self.clusterReadTimeout)) {
        case .success(let response) where response.isDegraded:
            return .failure(.decoding(detail: "cluster/monitor answered without a fleet sample"))
        case let result:
            return result
        }
    }

    /// Dataset 5 — `GET /v1/cluster/status` (the `large` cluster family's
    /// host/workload line).
    func clusterStatus() async -> Result<ClusterStatusResponse, WidgetDataFailure> {
        await load(WidgetDataPath.clusterStatus, as: ClusterStatusResponse.self,
                   ceiling: max(timeout, Self.clusterReadTimeout))
    }

    /// The history surface's read — `GET /v1/cluster/history`, the recorder's
    /// stored series: the only read here that answers about the past instead of
    /// the now.
    ///
    /// IT IS A SURFACE OF ITS OWN, not a third request on the cluster tile.
    /// WIDGET_DATA_CONTRACT §2 budgets ≤ 2 requests per surface per refresh; the
    /// cluster surface already spends both of its own (§5.5: this route +
    /// `cluster/status`) and must not grow a third, so history spends **1** here,
    /// on the cadence its own registry row controls, with its `metrics=` list
    /// carrying every metric the size draws. Recorded in §2 and §5.6 of that
    /// contract by `t_08b1e1a5`, after `t_447cc7fc` made the call in prose only.
    ///
    /// `window` picks which tier the server reads — `15m` the 2 s ring,
    /// `1h`/`6h`/`24h` the 1-minute roll-ups, `7d` the 5-minute ones — and the
    /// response carries `tier`, `resolution_s`, `resolution`, `tier_summary` and
    /// `max_fields`, because a 2-second point and a 5-minute point must never be
    /// plotted as if they were the same width. `store.tier0_resident` is answered
    /// only for `15m`: the key is on the wire at every tier, but the route reads
    /// the ring inside its tier-0 branch alone, so a durable window answers `null`
    /// for it. That ring is memory-only and belongs to the daemon process, so a
    /// `false` at tier 0 means "this server cannot see it", which a chart must
    /// render as a gap with a reason, not as a quiet fleet — and `note` is where
    /// that reason is written, not the flag.
    ///
    /// TWO AXES, exactly one per call. `window` is a preset anchored to `now`;
    /// `tier` + `since`/`until` is a raw tier over an explicit span, for "the hour
    /// around last night's slow run", and anchors to nothing. The route 400s when
    /// both are named, so passing `tier:` here drops `window` rather than sending
    /// it — `window` has a default, and a defaulted preset riding along on the
    /// tier axis would 400 every refresh. `since`/`until` are inclusive
    /// epoch-second bucket starts; the server clamps the span to the tier's own
    /// retention and reports the pair it served, so read them back off the
    /// response instead of assuming the request was honoured.
    ///
    /// An out-of-range `tier` is clamped rather than forwarded: it is a coding bug
    /// in the surface, and a 400 on every refresh is worse than a chart drawing
    /// the nearest real tier.
    func clusterHistory(window: String? = "1h",
                        node: String = "all",
                        metrics: [String] = [],
                        tier: Int? = nil,
                        since: Int? = nil,
                        until: Int? = nil) async -> Result<ClusterHistoryResponse, WidgetDataFailure> {
        var query: [URLQueryItem] = [URLQueryItem(name: "node", value: node)]
        if !metrics.isEmpty {
            query.append(URLQueryItem(name: "metrics",
                                      value: metrics.joined(separator: ",")))
        }
        if let tier {
            query.append(URLQueryItem(name: "tier",
                                      value: String(min(max(tier, 0), 2))))
            if let since {
                query.append(URLQueryItem(name: "since", value: String(since)))
            }
            if let until {
                query.append(URLQueryItem(name: "until", value: String(until)))
            }
        } else if let window, !window.isEmpty {
            query.append(URLQueryItem(name: "window", value: window))
        }
        return await load(WidgetDataPath.clusterHistory,
                          as: ClusterHistoryResponse.self, queryItems: query)
    }

    /// Dataset 5 — `GET /v1/daemon/host`, the 439 B sidecar the monitor's
    /// daemon-host line renders.
    func daemonHost() async -> Result<MonitorDaemonHost, WidgetDataFailure> {
        await load(WidgetDataPath.daemonHost, as: MonitorDaemonHost.self)
    }

    /// Dataset 5 — `GET /v1/autodown/status` (fleet power state + idle minutes).
    func autodownStatus() async -> Result<AutodownStatusResponse, WidgetDataFailure> {
        await load(WidgetDataPath.autodownStatus, as: AutodownStatusResponse.self)
    }

    /// Dataset 7 — `GET /v1/alerts`, the operator feed (`hscc notify`'s read).
    /// `limit` is the page size (the route caps it at 500 and defaults to 100);
    /// `since` is the exclusive ascending cursor. Ordering and the
    /// unacknowledged filter belong to `NeedsMeFeed.from`, the one projection
    /// the widget and the macOS dropdown share.
    func alerts(since: Int? = nil, limit: Int = 100) async -> Result<AlertsLite, WidgetDataFailure> {
        var query = [URLQueryItem(name: "limit",
                                  value: String(min(max(limit, 1), 500)))]
        if let since {
            query.append(URLQueryItem(name: "since", value: String(max(0, since))))
        }
        return await load(WidgetDataPath.alerts, as: AlertsLite.self, queryItems: query)
    }

    /// Every alert the feed holds, oldest first, by following `next_since`
    /// while `has_more` is true (audit W15). The store is bounded to 500 rows,
    /// so a normal read is one request; the loop exists so a future larger
    /// store cannot make "All clear" hide an older unacknowledged alert.
    /// `maxPages` is a hard stop: a server that keeps claiming `has_more`
    /// without advancing is refused rather than looped forever.
    func allAlerts(limit: Int = 500, maxPages: Int = 8) async -> Result<AlertsLite, WidgetDataFailure> {
        var collected: [AlertLite] = []
        var cursor: Int? = 0
        var latest: Int?
        var lastSpeak: String?
        for _ in 0..<max(1, maxPages) {
            let page: AlertsLite
            switch await alerts(since: cursor, limit: limit) {
            case .success(let payload): page = payload
            case .failure(let failure): return .failure(failure)
            }
            collected.append(contentsOf: page.alerts)
            latest = page.latestID ?? latest
            lastSpeak = page.speak
            guard page.hasMore == true else {
                return .success(AlertsLite(alerts: collected,
                                           count: collected.count,
                                           latestID: latest,
                                           hasMore: false,
                                           nextSince: page.nextSince,
                                           speak: lastSpeak))
            }
            guard let next = page.nextSince, let current = cursor, next > current else {
                return .failure(.decoding(detail: "alerts has_more without advancing next_since"))
            }
            cursor = next
        }
        return .failure(.decoding(detail: "alerts paging exceeded the page ceiling"))
    }

    /// Dataset 8 — `GET /v1/merge-queue`, the local queue's read-only rows.
    /// `board` narrows to the project whose registry board matches, the same
    /// `?board=` the route and `hscc kanban monitor --board` take. Order,
    /// positions and states belong to `MergeQueueFeed.from`, the one projection
    /// the widget, the desktop tile and the menu bar dropdown share.
    func mergeQueue(board: String? = nil) async -> Result<MergeQueueLite, WidgetDataFailure> {
        var query: [URLQueryItem] = []
        if let board = board?.trimmingCharacters(in: .whitespacesAndNewlines),
           !board.isEmpty {
            query.append(URLQueryItem(name: "board", value: board))
        }
        return await load(WidgetDataPath.mergeQueue, as: MergeQueueLite.self,
                          queryItems: query)
    }

    /// Dataset 9 — `GET /v1/orchpad`, the single configured orchpad pad
    /// projected into widget-safe rows (t_24bcd722). One request, no query:
    /// WHICH pad is answered is the server's own orchpad configuration
    /// (`$ORCHPAD_HOME`, else `~/.orchpad`) — the route takes no pad path and
    /// this client must never invent one. `notes` arrive already capped at
    /// 200 characters (server-side hard rule) and urls arrive as booleans,
    /// so the payload is render-safe at every widget size without further
    /// trimming; an `ok: false` answer is the same six keys with empty
    /// collections — render it as "pad unavailable", not as an empty pad.
    func orchpadPad() async -> Result<OrchpadLite, WidgetDataFailure> {
        await load(WidgetDataPath.orchpad, as: OrchpadLite.self)
    }

    // MARK: - Core read

    /// The only place a request is built. Private, and the ONLY non-GET-free
    /// word in this type: everything above is a thin named wrapper over it.
    private func load<T: Decodable>(_ path: String, as type: T.Type,
                                    queryItems: [URLQueryItem] = [],
                                    ceiling: TimeInterval? = nil) async -> Result<T, WidgetDataFailure> {
        guard WidgetDataPath.isReadPath(path) else {
            // Refused before a URL is built, so a mutating path never reaches the
            // transport — no request, no side effect, an honest failure.
            return .failure(.pathNotAllowed(path: path))
        }

        let hosts = config.hosts
        // A cluster read brings its own ceiling that already exceeds the
        // server's cluster budgets, so it must NOT be shrunk to the 4 s
        // multi-address cap; the other datasets keep that cap.
        let attemptCeiling = ceiling
            ?? HostFailover.attemptTimeout(base: timeout, hostCount: hosts.count)
        let outcome = await HostFailover.run(hosts: hosts) { host -> HostFailover.Attempt<Result<T, WidgetDataFailure>> in
            guard let url = self.url(for: path, host: host, queryItems: queryItems) else {
                // A bad address is a transport-class failure: try the next one
                // rather than condemning the whole cluster on one typo.
                return .transport(nil)
            }

            var request = URLRequest(url: url)
            request.httpMethod = "GET"                       // the only method in this file
            request.timeoutInterval = attemptCeiling
            request.cachePolicy = .reloadIgnoringLocalCacheData
            request.setValue("Bearer \(self.config.token)", forHTTPHeaderField: "Authorization")
            request.setValue("application/json", forHTTPHeaderField: "Accept")

            do {
                let (data, response) = try await self.session.data(for: request)
                guard let http = response as? HTTPURLResponse else {
                    // A non-HTTP response is "we did not get to the API", not a
                    // status the surface can render.
                    return .answered(.failure(.unreachable(code: nil)))
                }
                guard (200...299).contains(http.statusCode) else {
                    let failure = Self.httpFailure(status: http.statusCode,
                                                   body: data, path: path)
                    // A 404/5xx is an answer this address cannot serve: try the
                    // next address and never pin it as "last working" (W20).
                    // 401/403 still stop the loop — the token is the same
                    // everywhere, so another address cannot fix it.
                    if http.statusCode == 404 || http.statusCode >= 500 {
                        return .answeredUnusable(.failure(failure))
                    }
                    return .answered(.failure(failure))
                }
                do {
                    return .answered(.success(try JSONDecoder().decode(T.self, from: data)))
                } catch {
                    // A 2xx we cannot read. The detail is kept for the gate/diagnostics
                    // ONLY — `shortLabel` and `operatorLine` never interpolate it, for
                    // the same reason `HSCCError.decoding` does not: it is internal
                    // symbol noise, and a decode failure of a 2xx body means the app
                    // and the cluster disagree on the schema.
                    return .answered(.failure(.decoding(detail: String(describing: error))))
                }
            } catch {
                // Transport only: timeout, refused, DNS, TLS/connection lost.
                return .transport(error)
            }
        }

        switch outcome {
        case .success(let result, _):
            return result
        case .failed(let lastError, let lastValue):
            // Every address failed transport or answered unusably. Prefer the
            // last precise HTTP answer (404/5xx) over collapsing it into
            // "unreachable"; otherwise emit ONE transport failure.
            if let lastValue { return lastValue }
            if let error = lastError as? URLError, error.code == .timedOut {
                return .failure(.timeout(seconds: attemptCeiling))
            }
            if lastError == nil { return .failure(.invalidURL) }
            // `code` is a URLError integer — a diagnostic, never an address, and
            // never the token. Nothing here may carry a LAN/tailnet host (§7).
            return .failure(.unreachable(code: (lastError as? URLError)?.code.rawValue))
        }
    }

    /// Nil-returning read for the two pre-pivot providers
    /// (`ClusterWidget`, `MonitorWidget`), which treat a failed read as "nil this
    /// field, keep the rest of the surface". New code should take the typed
    /// result: `nil` is exactly the ambiguity `WidgetDataFailure` removes.
    /// RETIRE (widget pivot): goes when those two providers take outcomes.
    func get<T: Decodable>(_ path: String, as type: T.Type,
                           queryItems: [URLQueryItem] = []) async -> T? {
        switch await load(path, as: type, queryItems: queryItems) {
        case .success(let value): return value
        case .failure: return nil
        }
    }

    // MARK: - URL + HTTP status

    /// Built the same way `HSCCClient` builds it: `http` scheme (Tailscale is the
    /// transport), caller-supplied host + port, query items through
    /// `URLQueryItem` so a `?` in a path can never be percent-encoded into the
    /// path itself.
    private func url(for path: String, host: String,
                     queryItems: [URLQueryItem]) -> URL? {
        var components = URLComponents()
        components.scheme = "http"
        components.host = host
        components.port = config.port
        components.path = path
        if !queryItems.isEmpty { components.queryItems = queryItems }
        return components.url
    }

    /// Status → failure, keeping the app's semantics: 401/403 is a token problem
    /// the operator can fix, 404 is a route this build does not have (`/v1/mobile
    /// /summary` answers 404 until PR #310 deploys — a real case, not a
    /// hypothesis), anything else is the server's.
    private static func httpFailure(status: Int, body: Data, path: String) -> WidgetDataFailure {
        switch status {
        case 401, 403: return .unauthorized
        case 404: return .notFound(path: path)
        default: return .http(status: status, code: errorCode(from: body))
        }
    }

    /// The API's unified error envelope is `{ "error": { "code", "message",
    /// "speak" } }`. Only `code` is kept: `message`/`speak` are server prose and
    /// §7 keeps server text out of an extension's storage and out of a widget's
    /// two lines of text.
    private static func errorCode(from body: Data) -> String? {
        struct Envelope: Decodable {
            struct Inner: Decodable { let code: String? }
            let error: Inner?
        }
        return (try? JSONDecoder().decode(Envelope.self, from: body))?.error?.code
    }
}

// ---------------------------------------------------------------------------
// The failure a surface can render
// ---------------------------------------------------------------------------

/// What went wrong reading the cluster, in the kinds a widget or a Live Activity
/// has to distinguish. Deliberately contains NO server prose, NO address and NO
/// token — a value of this type is safe to render and safe to hold.
enum WidgetDataFailure: Error, Equatable {
    /// No host, or no token in the shared keychain. Not a connectivity problem.
    case notConfigured
    /// The saved host/port cannot form a URL (a settings problem, not the cluster's).
    case invalidURL
    /// A path outside `WidgetDataPath.all` — a coding problem in this app, and
    /// proof the read-only rule is enforced rather than intended.
    case pathNotAllowed(path: String)
    /// The per-request ceiling was hit. `seconds` is the ceiling that expired.
    case timeout(seconds: TimeInterval)
    /// Never got to the API: refused, DNS, no route, connection lost. `code` is
    /// a URLError integer for diagnostics; it is never an address.
    case unreachable(code: Int?)
    /// 401/403 — the cluster is reachable and the token is not good.
    case unauthorized
    /// 404 — the route is not on this cluster (an app/cluster version skew).
    case notFound(path: String)
    /// Any other HTTP status. `code` is the API's error slug when it sent one.
    case http(status: Int, code: String?)
    /// A 2xx body that does not match the payload type. This is the case that
    /// must NEVER render as a zero: a missing required key (§6 rule 1) lands
    /// here, and the surface keeps its last-known value instead.
    case decoding(detail: String)
}

extension WidgetDataFailure {
    /// Whether a surface should keep showing its last-known snapshot with an age.
    ///
    /// The rule that used to live in each widget, in one place:
    ///   * `.notConfigured` and `.invalidURL` → NO. The operator has not given us
    ///     a target; dressing that up as "can't reach the cluster" is a lie about
    ///     whose problem it is (the fix t_5c554c5b made in `ClusterWidget`, now
    ///     structural so no new surface can get it wrong).
    ///   * `.pathNotAllowed` → NO. A bug in this app is not the cluster's outage,
    ///     and stale tiles would hide it.
    ///   * everything else → YES. The data we have is real and its age is
    ///     rendered next to it; that is stale-while-error.
    var showsStaleData: Bool {
        switch self {
        case .notConfigured, .invalidURL, .pathNotAllowed: return false
        case .timeout, .unreachable, .unauthorized, .notFound, .http, .decoding: return true
        }
    }

    /// The one short string the accessory families can afford (≤ ~15 characters).
    /// Never a number, never "0", never server prose.
    var shortLabel: String {
        switch self {
        case .notConfigured: return "Set up in HSCC"
        case .invalidURL: return "Bad host/port"
        case .pathNotAllowed: return "Read not allowed"
        case .timeout: return "Timed out"
        case .unreachable: return "No connection"
        case .unauthorized: return "Token rejected"
        case .notFound: return "Route missing"
        case .http(let status, _): return "Server \(status)"
        case .decoding: return "Can't read data"
        }
    }

    /// One honest sentence for the small/medium/large footer line: what happened
    /// and what the operator can do. Mirrors `HSCCError.localizedDescription`'s
    /// tone, shortened for a widget, and — like it — never interpolates a
    /// decoding detail or a server message.
    var operatorLine: String {
        switch self {
        case .notConfigured:
            return "Add the cluster host, port and token in HSCC to see live data."
        case .invalidURL:
            return "The saved host or port is not a valid address — fix it in HSCC settings."
        case .pathNotAllowed:
            return "This surface asked for a read the app is not allowed to make."
        case .timeout(let seconds):
            return "The cluster did not answer within \(Int(seconds)) seconds."
        case .unreachable:
            return "Can't reach the cluster — is Tailscale connected?"
        case .unauthorized:
            return "The cluster rejected the token — check it in HSCC settings."
        case .notFound(let path):
            return "This cluster has no \(path) route — the app and cluster versions disagree."
        case .http(let status, let code):
            if let code { return "The cluster returned an error (\(status): \(code))." }
            return "The cluster returned an error (\(status))."
        case .decoding:
            return "The cluster returned something this app can't read — likely an app/cluster version mismatch."
        }
    }
}

// ---------------------------------------------------------------------------
// The one stale-while-error rule a timeline provider switches on
// ---------------------------------------------------------------------------

/// The result of one widget read, already resolved against the surface's
/// last-known snapshot: fresh data, real data with its age, or a failure a
/// surface can name. There is no `.blank` case, because a blank surface is never
/// the answer — `failed` carries what to say instead.
enum WidgetDataOutcome<Value> {
    /// Read now, from the cluster.
    case live(Value, fetchedAt: Date)
    /// Real data, fetched `ageMinutes` ago, kept because this read failed in a
    /// way that honest staleness covers. `reason` says why it is not live.
    case stale(Value, ageMinutes: Int, reason: WidgetDataFailure)
    /// Nothing usable. The surface renders `failure.shortLabel` /
    /// `.operatorLine`, or the setup invite for `.notConfigured`.
    case failed(WidgetDataFailure)

    /// The value to draw, live or stale. nil means render the failure.
    var value: Value? {
        switch self {
        case .live(let value, _), .stale(let value, _, _): return value
        case .failed: return nil
        }
    }

    /// Minutes since the value was fetched; nil when it was just now (so a view
    /// can show an age only when there is one).
    var ageMinutes: Int? {
        switch self {
        case .live: return nil
        case .stale(_, let minutes, _): return minutes
        case .failed: return nil
        }
    }

    var isStale: Bool {
        if case .stale = self { return true }
        return false
    }

    var isLive: Bool {
        if case .live = self { return true }
        return false
    }

    var failure: WidgetDataFailure? {
        if case .failed(let failure) = self { return failure }
        return nil
    }
}

/// The stale-while-error path every timeline provider uses, so "fall back to the
/// snapshot" is one rule with one age formula instead of five hand-rolled ones.
enum WidgetData {
    /// Run one read and resolve it against the caller's last-known value.
    ///
    ///   - client: pass `WidgetDataClient.makeIfConfigured()`. A nil client is
    ///     `.failed(.notConfigured)` and — deliberately — NEVER `.stale`: a
    ///     snapshot sitting in the App Group does not mean the operator
    ///     configured a target (t_5c554c5b).
    ///   - lastKnown: the surface's own projection read (`SnapshotStore`,
    ///     `MonitorSnapshotStore`, …). It is consulted only when
    ///     `failure.showsStaleData` is true, and the caller decides which value
    ///     it may keep — the client never reads or writes the container.
    ///   - body: one dataset read, e.g. `{ await $0.kanbanRunning() }` (the
    ///     closure is `async`, so the `await` is written, not implied).
    static func read<Value>(
        using client: WidgetDataClient?,
        lastKnown: () -> (value: Value, at: Date)? = { nil },
        _ body: (WidgetDataClient) async -> Result<Value, WidgetDataFailure>
    ) async -> WidgetDataOutcome<Value> {
        guard let client else { return .failed(.notConfigured) }
        switch await body(client) {
        case .success(let value):
            return .live(value, fetchedAt: Date())
        case .failure(let failure) where failure.showsStaleData:
            guard let last = lastKnown() else { return .failed(failure) }
            return .stale(last.value, ageMinutes: ageMinutes(from: last.at), reason: failure)
        case .failure(let failure):
            return .failed(failure)
        }
    }

    /// Minutes since `date`, floored at zero — the same age the widgets render
    /// today, so a Live Activity and a widget cannot disagree about how old a
    /// fact is.
    static func ageMinutes(from date: Date) -> Int {
        max(0, Int(Date().timeIntervalSince(date) / 60))
    }
}

// ---------------------------------------------------------------------------
// Compatibility alias — RETIRE (widget pivot)
// ---------------------------------------------------------------------------
//
// The pre-pivot extension client was `ExtensionClient`: 57 lines, GET-only, a
// hardcoded 15 s timeout and a nil-on-any-failure `get`. It is gone rather than
// kept beside this one, because two clients for one surface is how the timeout
// and the failure semantics end up disagreeing between a widget and a Live
// Activity. The alias keeps `ClusterWidget`/`MonitorWidget` (and any widget card
// still mid-flight) compiling unchanged while they move to the typed reads.
typealias ExtensionClient = WidgetDataClient
