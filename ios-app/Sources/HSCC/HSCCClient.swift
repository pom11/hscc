import Foundation

/// HSCC HTTP API client — async/await URLSession.
///
/// Talks to the HSCC API (Phase A) which lives on the owner's Tailscale tailnet
/// at a configurable host + port. Tailscale is the encrypted transport, so the
/// app uses plain `http://` URLs — no TLS, no pinning, no certificate handling
/// (design §D explicitly rules TLS out of scope).
///
/// Behaviors this client guarantees:
///   * `Authorization: Bearer <token>` is sent on EVERY request (reads included)
///     — the API authenticates reads too.
///   * URLs are built from the caller-supplied host + port each call, so the
///     client always reflects the current settings.
///   * The unified error shape `{ "error": { code, message, speak } }` is
///     decoded and surfaced as a readable `HSCCError` (401 → "check your
///     token"; connection failure → "can't reach the cluster — is Tailscale
///     connected?").
///   * Read responses expose the `speak` field via the `Speakable` models
///     (B5 consumes it).
///   * The token is NEVER logged — not in this file, not in debug output.
struct HSCCClient {
    /// Primary + fallbacks, in SAVED order. Each request walks
    /// `HostFailover.orderedHosts` so the last-working address is tried first.
    private let hosts: [String]
    private let port: Int
    private let token: String
    private let session: URLSession
    /// Background push registration talks to EVERY saved cluster, not just the
    /// active one; its failures must not repaint the connection banner with a
    /// non-active endpoint's state. Foreground/ordinary clients keep the
    /// default `true`.
    private let monitorsConnection: Bool

    /// The session a caller gets when it passes none: always `.shared`.
    /// (The debug fixture session that a capture launch used to swap in is
    /// retired with the console — t_0f3f70e6.)
    static func defaultSession() -> URLSession {
        return .shared
    }

    /// Build a client for one saved cluster. `fallbacks` are tried, in order,
    /// only when a transport attempt fails (see `HostFailover`).
    init(host: String, fallbacks: [String] = [], port: Int, token: String,
         session: URLSession = HSCCClient.defaultSession(),
         monitorsConnection: Bool = true) {
        self.hosts = HostFailover.orderedHosts(primary: host, fallbacks: fallbacks)
        self.port = port
        self.token = token
        self.session = session
        self.monitorsConnection = monitorsConnection
    }

    /// Build from the shared settings read, so app/extension clients share the
    /// exact same address list and the same failover order.
    init(config: APIConfig,
         session: URLSession = HSCCClient.defaultSession(),
         monitorsConnection: Bool = true) {
        self.init(host: config.host, fallbacks: config.fallbackHosts,
                  port: config.port, token: config.token, session: session,
                  monitorsConnection: monitorsConnection)
    }

    // MARK: - URL building (host + port, no hardcoded tailnet address)

    /// Build a URL for `path` (e.g. "/v1/ping") against one address + the port.
    private func url(for path: String, host: String) throws -> URL {
        var components = URLComponents()
        components.scheme = "http"
        components.host = host
        components.port = port
        components.path = path
        guard let url = components.url else {
            throw HSCCError.invalidURL
        }
        return url
    }

    /// Build a URL with explicit query items (never embedded in `path`).
    ///
    /// The plain `url(for:)` used by the core `get` sets `components.path` to
    /// the whole string; if that string contains a literal `?` it is
    /// percent-encoded into `%3F` and silently becomes part of the path. Query
    /// parameters that matter — like a paging `before` cursor — must go
    /// through `URLQueryItem`, which percent-encodes name/value and keeps the
    /// path clean.
    private func url(for path: String, host: String,
                     queryItems: [URLQueryItem]) throws -> URL {
        var components = URLComponents()
        components.scheme = "http"
        components.host = host
        components.port = port
        components.path = path
        components.queryItems = queryItems
        guard let url = components.url else {
            throw HSCCError.invalidURL
        }
        return url
    }

    /// Percent-encode a single path segment (project names etc.) so it is safe
    /// to interpolate into a URL path.
    func pathComponent(_ value: String) -> String {
        value.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? value
    }

    // MARK: - Request construction

    /// Build a request. `timeout` overrides URLSession's 60s default — the
    /// orchestrator chat shells out to `hermes chat` and a real answer takes
    /// 30-90s (measured floor: 16.8s for a two-word reply), so the default
    /// would abort a request the server is still successfully working on.
    private func request(for path: String, host: String,
                         timeout: TimeInterval? = nil) throws -> URLRequest {
        try request(for: try url(for: path, host: host), timeout: timeout)
    }

    /// Build a request from an already-constructed `URL` (used by the
    /// query-string GET variant).
    private func request(for url: URL, timeout: TimeInterval? = nil) throws -> URLRequest {
        var req = URLRequest(url: url)
        if let timeout { req.timeoutInterval = timeout }
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        return req
    }

    // MARK: - Core GET helper

    /// The ONE transport loop every request in this client goes through.
    ///
    /// Two laws, both proven by `scripts/client_failover_check.sh`:
    ///
    ///   * READS walk the full W20 failover (same as WidgetDataClient): a 404
    ///     or 5xx from one address is an answer this address cannot serve —
    ///     try the next, never pin it. Auth answers (401/403) stop the loop.
    ///   * MUTATING requests (`idempotent: false`, i.e. `post`) are NEVER
    ///     re-issued after an unknown outcome (audit PR 1067 F-4): a request
    ///     that timed out may already have run, and a 5xx may be the tail of a
    ///     half-applied mutation — re-sending the same `confirm: true` body to
    ///     the next address is an at-least-once mutation with no idempotency
    ///     key. Only a 404 — the route itself is absent, so nothing ran — may
    ///     move to the next address. And a mutating request keeps its OWN
    ///     timeout: the 4 s per-attempt cap exists to leave budget for the
    ///     next address, and a mutation that gets no next address must not be
    ///     cut at 4 s (the orchestrator chat POST has a measured 16.8 s
    ///     floor — the old clamp made a healthy answer impossible).
    ///
    /// An HTTP answer is REACHABLE even when unusable: the unreachable alarm
    /// fires only when every address died at transport (ConnectionMonitor's
    /// own passive rule).
    private func send(idempotent: Bool = true,
                      _ build: (String) throws -> URLRequest)
        async throws -> (data: Data, http: HTTPURLResponse, host: String) {
        let hostCount = hosts.count
        // Value carries the answering host so a terminal `.failed` can still
        // name the address that reached the API (banner honesty).
        let outcome = await HostFailover.run(hosts: hosts)
            { host -> HostFailover.Attempt<(Data, HTTPURLResponse, String)> in
            do {
                var req = try build(host)
                if idempotent {
                    req.timeoutInterval = HostFailover.attemptTimeout(base: req.timeoutInterval,
                                                                     hostCount: hostCount)
                }
                let (data, response) = try await session.data(for: req)
                guard let http = response as? HTTPURLResponse else {
                    // "We never got to the API" — a transport-class outcome.
                    let error = URLError(.badServerResponse)
                    return idempotent ? .transport(error) : .mustNotRetry(error: error, value: nil)
                }
                let status = http.statusCode
                if status == 404 {
                    // Route absent here ⇒ the request cannot have RUN. Safe
                    // to try the next address; this one is never pinned.
                    return .answeredUnusable((data, http, host))
                }
                if status >= 500 {
                    // READ: a broken/older address must not shadow a healthy
                    // one (W20). MUTATION: it may already have run — surface,
                    // never replay (F-4).
                    return idempotent ? .answeredUnusable((data, http, host))
                                      : .mustNotRetry(error: nil, value: (data, http, host))
                }
                // 2xx, and every other 4xx (401/403 token-everywhere, 409
                // confirm refused, 400 bad request): a real answer, stop here.
                return .answered((data, http, host))
            } catch {
                // URL construction failed for this host (`invalidURL`) or a
                // transport error. A bad URL is deterministic and safe to
                // re-try per host; anything else is unknown-outcome.
                if error is HSCCError {
                    return .transport(error)
                }
                return idempotent ? .transport(error) : .mustNotRetry(error: error, value: nil)
            }
        }
        switch outcome {
        case .success(let pair, let host):
            if monitorsConnection {
                ConnectionMonitor.shared.requestSucceeded(host: host)
            }
            return (pair.0, pair.1, host)
        case .failed(let lastError, let lastValue):
            if let answered = lastValue {
                // Some address ANSWERED — just never usefully. It is still
                // reachability (the passive rule), and the caller surfaces
                // the last real HTTP status, not "unreachable".
                if monitorsConnection {
                    ConnectionMonitor.shared.requestSucceeded(host: answered.2)
                }
                return (answered.0, answered.1, answered.2)
            }
            if monitorsConnection {
                // Every address failed the TRANSPORT: one honest unreachable alarm.
                ConnectionMonitor.shared.requestFailed()
            }
            if let error = lastError as? HSCCError, error == .invalidURL {
                throw error
            }
            throw HSCCError.transport(underlying: lastError)
        }
    }

    /// Perform a GET and decode into `T` (a Decodable read response).
    ///
    /// `cache` (default `true`) persists the body as last-known state. Pass
    /// `false` for PER-RESOURCE reads (a card, a job, a diff): the
    /// 40-entry StateCache exists for the offline last-known state of
    /// endpoint reads, and a per-resource body keyed by its id is never read
    /// back — it only EVICTS the canonical state the offline feature depends
    /// on (audit PR 1067 F-2). Reads that DO have a read-back consumer
    /// (`projectDetail`, `profileEditor` — their views pass the same path as
    /// `Offline.load(cacheKey:)`) keep the default.
    ///
    /// - Throws: `HSCCError` on transport failure, HTTP error, or decoding failure.
    func get<T: Decodable>(_ path: String, as type: T.Type = T.self,
                           cache: Bool = true) async throws -> T {
        let (data, http, _) = try await send { host in
            try self.request(for: path, host: host)
        }

        let status = http.statusCode
        // 2xx: decode the body into the requested type.
        if (200...299).contains(status) {
            do {
                let decoded = try Self.decoder.decode(T.self, from: data)
                // Persist as last-known state so an unreachable cluster can
                // still surface this data, clearly marked stale (offline
                // feature). Only successful reads are cached — never a
                // failure, and never an id-path read nothing will re-read.
                if cache {
                    StateCache.store(data, for: path)
                }
                return decoded
            } catch {
                throw HSCCError.decoding(String(describing: error))
            }
        }

        // Non-2xx: attempt to decode the unified error shape.
        throw Self.error(from: data, status: status)
    }

    /// Perform a GET with explicit query items and decode into `T`.
    ///
    /// Same semantics as `get(_:as:)` but builds the URL via `URLQueryItem`s
    /// (see `url(for:queryItems:)`). The response is cached under the plain
    /// `path` except when it is a PAGING (`before`) read, so the offline
    /// last-known cache always holds the freshest page and an older-page read
    /// never clobbers it.
    ///
    /// This is the offline-fallback fix: single-shot query reads (sessions by
    /// profile, fleet stats by days, kanban stale by older_than, memory by
    /// profile, activity feed by limit) each stabilize on a canonical path
    /// their view already passes to `Offline.load` as `cacheKey`. Previously
    /// the guard was `if queryItems.isEmpty`, so NONE of these ever wrote to
    /// the cache and their offline fallback (`.stale`) was dead — on a
    /// cold-start offline they surfaced `.failed` instead of last-known data.
    /// The `before` rule outlived its last producer: `sessionEvents` (the chat
    /// log pager) left with the chat family in t_9d5a30c9 and no other method
    /// here pages by `before`, so today the branch is defensive — it stays
    /// because the next pager must not clobber the tail, and because
    /// `scripts/offline_cache_fix_check.sh` cases 2 + 5 still assert the rule
    /// (that harness explains why no live gate can force a real cursor).
    func get<T: Decodable>(path: String,
                           queryItems: [URLQueryItem],
                           as type: T.Type = T.self,
                           cache: Bool = true) async throws -> T {
        let (data, http, _) = try await send { host in
            try self.request(for: try self.url(for: path, host: host,
                                               queryItems: queryItems))
        }

        let status = http.statusCode
        if (200...299).contains(status) {
            do {
                let decoded = try Self.decoder.decode(T.self, from: data)
                // Cache the last-known value under the plain path, EXCEPT for a
                // paging (`before`) read which must not overwrite the freshest
                // page. Query single-shot reads cache here so their offline
                // fallback (Offline.load → .stale) actually has a value to show.
                // `cache: false` opts the read out entirely — the rule
                // `cardDiff`'s comment has always claimed (diffs are read-once
                // review data); before this parameter it was only true because
                // the branch was missing (audit PR 1067 F-2).
                let isPaging = queryItems.contains { $0.name == "before" }
                if !isPaging && cache {
                    StateCache.store(data, for: path)
                }
                return decoded
            } catch {
                throw HSCCError.decoding(String(describing: error))
            }
        }

        throw Self.error(from: data, status: status)
    }

    // MARK: - Core POST helper (mutating, confirm-gated)

    /// Perform a mutating POST with a JSON body and decode into `T`.
    ///
    /// Every B4 mutating endpoint requires `"confirm": true` in the body and
    /// returns 409 without it. Each mutating method below ALWAYS includes
    /// `confirm: true`, so there is no code path in this client that can send a
    /// mutating request without an explicit confirmation — the caller (the view)
    /// is responsible for gating the call behind the confirm UI first.
    ///
    /// - Throws: `HSCCError` on transport failure, HTTP error (409 for a missing
    ///   confirm, 502 for a failed merge/apply/stop), or decoding failure. A
    ///   non-2xx NEVER yields a decoded success value.
    func post<T: Decodable>(_ path: String,
                            body: [String: Any],
                            as type: T.Type = T.self,
                            timeout: TimeInterval? = nil) async throws -> T {
        let (data, http, _) = try await send(idempotent: false) { host in
            var req = try self.request(for: path, host: host, timeout: timeout)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            do {
                req.httpBody = try JSONSerialization.data(withJSONObject: body)
            } catch {
                throw HSCCError.decoding(String(describing: error))
            }
            return req
        }

        let status = http.statusCode
        if (200...299).contains(status) {
            do {
                return try Self.decoder.decode(T.self, from: data)
            } catch {
                throw HSCCError.decoding(String(describing: error))
            }
        }

        // Non-2xx (409 confirm missing/refused, 502 merge/apply/stop failed):
        // surface the real error. Never a success value. We DID reach the API,
        // so this is not a reachability failure — `send` already kept the
        // banner honest (any HTTP answer is reachable). A POST that died at
        // transport or was answered 5xx was NEVER re-sent to another address
        // (F-4) — surface that honestly rather than double-applying it.
        throw Self.error(from: data, status: status)
    }

    // MARK: - Error decoding (design §C)

    /// Decode the unified error envelope `{ "error": { code, message, speak } }`.
    private static func error(from data: Data, status: Int) -> HSCCError {
        if let envelope = try? decoder.decode(APIErrorEnvelope.self, from: data) {
            return .api(code: envelope.error.code,
                        message: envelope.error.message,
                        status: status)
        }
        // Fall back to a transport-style error when the body isn't the expected
        // error shape (e.g. a proxy or firewall returned something opaque).
        return .api(code: "http_\(status)", message: "HTTP \(status)", status: status)
    }

    private static let decoder: JSONDecoder = {
        let d = JSONDecoder()
        return d
    }()

    // MARK: - Offline last-known-state cache accessors

    /// The last-known decoded value for a read `path` (e.g. "/v1/projects"),
    /// or nil if that endpoint was never fetched successfully. Used by
    /// `Offline.load` to show stale data when the cluster is unreachable.
    func cachedValue<T: Decodable>(_ type: T.Type, for path: String) -> T? {
        StateCache.value(type, for: path)
    }

    /// The age in seconds of the last-known value for `path`, or nil if never
    /// fetched.
    func cacheAge(for path: String) -> TimeInterval? {
        StateCache.age(for: path)
    }

    /// Whether `path` was ever fetched successfully (has last-known data).
    func hasCache(for path: String) -> Bool {
        StateCache.hasValue(for: path)
    }

    // MARK: - Endpoint methods

    /// GET /v1/ping — the API's own liveness probe. Used by "Test connection".
    func ping() async throws -> PingResponse {
        try await get("/v1/ping", as: PingResponse.self)
    }

    /// GET /v1/cluster/status — workloads + idle/total hosts (B2).
    func clusterStatus() async throws -> ClusterStatusResponse {
        try await get("/v1/cluster/status", as: ClusterStatusResponse.self)
    }

    /// GET /v1/cards — kanban cards (B3).
    func cards() async throws -> CardsResponse {
        try await get("/v1/cards", as: CardsResponse.self)
    }

    /// GET /v1/cluster/hosts — registered hosts + saved clusters + live status (B2).
    func clusterHosts() async throws -> ClusterHostsResponse {
        try await get("/v1/cluster/hosts", as: ClusterHostsResponse.self)
    }

    /// GET /v1/cluster/monitor — fleet monitor snapshot (aggregate metrics).
    /// Shape is dynamic; use the generic `ReadResponse` for `speak` + payload.
    func clusterMonitor() async throws -> ReadResponse {
        try await read("/v1/cluster/monitor")
    }

    /// GET /v1/cluster/jobs — Spark job list. Shape is dynamic; `ReadResponse`.
    func clusterJobs() async throws -> ReadResponse {
        try await read("/v1/cluster/jobs")
    }

    /// GET /v1/cluster/info — cluster configuration summary. `ReadResponse`.
    func clusterInfo() async throws -> ReadResponse {
        try await read("/v1/cluster/info")
    }

    /// GET /v1/cards/{card_id} — one card's full detail (B3).
    ///
    /// `cache: false` — a per-card body keyed by its id is never read back;
    /// caching it only evicts the canonical offline state (F-2).
    func cardDetail(_ cardID: String) async throws -> CardDetailResponse {
        try await get("/v1/cards/\(cardID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? cardID)",
                      as: CardDetailResponse.self, cache: false)
    }

    /// GET /v1/standup — the daily digest (B3).
    func standup() async throws -> StandupResponse {
        try await get("/v1/standup", as: StandupResponse.self)
    }

    /// GET /v1/review/queue — cards genuinely awaiting review (B3).
    func reviewQueue() async throws -> ReviewQueueResponse {
        try await get("/v1/review/queue", as: ReviewQueueResponse.self)
    }

    /// GET /v1/review/{card_id} — DRY-RUN review facts, read-only (B3).
    /// This endpoint never merges or closes; only the confirm-gated POST in B4
    /// can mutate, and no view here calls it.
    func reviewDetail(_ cardID: String) async throws -> ReviewDetailResponse {
        try await get("/v1/review/\(cardID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? cardID)",
                      as: ReviewDetailResponse.self, cache: false)
    }

    /// GET /v1/review/{card_id}/diff — one card's per-file diff (read-only).
    /// Resolves card → project → branch and serves the unified diff as file
    /// hunks; file-level paging via `offset`/`limit` so a large diff is loaded
    /// one window at a time. 404 when the card does not resolve to a
    /// reviewable branch. Query GETs are not persisted to the StateCache —
    /// diffs are read-once review data, and since F-2 that is ENFORCED, not
    /// just claimed: `cache: false` is what the comment used to promise the
    /// helper would do on its own.
    func cardDiff(_ cardID: String,
                  offset: Int? = nil,
                  limit: Int? = nil) async throws -> DiffDetailResponse {
        var items: [URLQueryItem] = []
        if let offset { items.append(URLQueryItem(name: "offset", value: String(offset))) }
        if let limit { items.append(URLQueryItem(name: "limit", value: String(limit))) }
        let path = "/v1/review/\(cardID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? cardID)/diff"
        return try await get(path: path, queryItems: items, as: DiffDetailResponse.self,
                             cache: false)
    }

    /// GET /v1/qa/queue — the pre-merge QA queue + manual-QA store (B3).
    func qaQueue() async throws -> QAQueueResponse {
        try await get("/v1/qa/queue", as: QAQueueResponse.self)
    }

    /// GET /v1/health — fleet smoke test (B2).
    func health() async throws -> HealthResponse {
        try await get("/v1/health", as: HealthResponse.self)
    }

    /// GET /v1/fleet/stats?days=N — fleet completions & tool activity (B2).
    func fleetStats(days: Int = 7) async throws -> FleetStatsResponse {
        try await get(path: "/v1/fleet/stats",
                      queryItems: [URLQueryItem(name: "days", value: String(days))],
                      as: FleetStatsResponse.self)
    }

    /// GET /v1/fleet/throughput — vLLM token throughput + per-node queue depth (B2).
    func fleetThroughput() async throws -> FleetThroughputResponse {
        try await get("/v1/fleet/throughput", as: FleetThroughputResponse.self)
    }

    /// GET /v1/fleet/streams — daemon stream health (B2).
    func fleetStreams() async throws -> FleetStreamsResponse {
        try await get("/v1/fleet/streams", as: FleetStreamsResponse.self)
    }

    /// GET /v1/autoscale — scaling advice, read-only (B2).
    func autoscale() async throws -> AutoscaleResponse {
        try await get("/v1/autoscale", as: AutoscaleResponse.self)
    }

    /// Generic read for endpoints without a dedicated typed model yet.
    /// Every read carries `speak` (design §B), so callers always get a speech
    /// summary even before the strong type exists.
    func read(_ path: String) async throws -> ReadResponse {
        try await get(path, as: ReadResponse.self)
    }

    // MARK: - Logs (t_2eda26a6)

    /// GET /v1/logs?source=…&limit=… — the bounded daemon/API/worker log tail.
    ///
    /// Only requests the most recent `limit` lines (the view bounds this to a
    /// small constant); the server must never return an unbounded file. The
    /// server is expected to redact before serving, but the view still applies
    /// `LogRedactor` on display (defence in depth).
    ///
    /// - Parameters:
    ///   - source: which log to tail (daemon | api | worker).
    ///   - limit: how many recent lines to request (capped client-side).
    func logs(source: LogSource, limit: Int = 200) async throws -> LogsResponse {
        let capped = min(max(limit, 1), 200)
        return try await get(path: "/v1/logs",
                             queryItems: [
                                URLQueryItem(name: "source", value: source.rawValue),
                                URLQueryItem(name: "limit", value: String(capped)),
                             ],
                             as: LogsResponse.self)
    }

    /// GET /v1/daemon/history?limit=… — the automated-action timeline (watchdog
    /// restarts, pipeline blocks, autodown transitions, recovery relaunches).
    ///
    /// The server reverse-scans a bounded window of daemon.log and returns the
    /// DISTINCT automated decisions (collapsed runs) with timestamps, outcomes
    /// and especially ``repeats``/``last_ts`` for a multi-cycle held state.
    /// Read-only and bounded (limit clamped to [1, 500] client-side).
    ///
    /// - Parameter limit: how many distinct events to request (bounded).
    func daemonHistory(limit: Int = 100) async throws -> HistoryResponse {
        let capped = min(max(limit, 1), 500)
        return try await get(path: "/v1/daemon/history",
                             queryItems: [
                                URLQueryItem(name: "limit", value: String(capped)),
                             ],
                             as: HistoryResponse.self)
    }

    /// GET /v1/commands — the server-driven slash-command catalog for the chat
    /// palette. Read-only; sourced from the authoritative `hscc-commands`
    /// plugin registration (not a hardcoded list).
    func commands() async throws -> CommandsResponse {
        try await get("/v1/commands", as: CommandsResponse.self)
    }

    // MARK: - C6 reads (autodown / projects / ops / board hygiene / fleet control)

    /// GET /v1/autodown/status — the autodown report (operator's most-used surface).
    func autodownStatus() async throws -> AutodownStatusResponse {
        try await get("/v1/autodown/status", as: AutodownStatusResponse.self)
    }

    /// GET /v1/projects — the registry list.
    func projects() async throws -> ProjectsResponse {
        try await get("/v1/projects", as: ProjectsResponse.self)
    }

    /// GET /v1/projects/{name} — per-project detail.
    func projectDetail(_ name: String) async throws -> ProjectDetailResponse {
        try await get("/v1/projects/\(name.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? name)",
                      as: ProjectDetailResponse.self)
    }

    /// GET /v1/verify — same shape as /v1/health ({ok, checks, speak}).
    func verify() async throws -> VerifyResponse {
        try await get("/v1/verify", as: VerifyResponse.self)
    }

    /// GET /v1/daemon/status — daemon + every health stream.
    func daemonStatus() async throws -> DaemonStatusResponse {
        try await get("/v1/daemon/status", as: DaemonStatusResponse.self)
    }

    /// GET /v1/cron/list — the scheduled-job roster (active AND paused).
    ///
    /// Read-only (no `confirm`). Returns every Hermes cron job with schedule,
    /// next/last run, and last outcome so the operator can see what's scheduled
    /// from the phone. `jobs` may be absent when the store is unreadable (the
    /// backend degrades to a 200 with only a `speak` summary).
    func cronList() async throws -> CronListResponse {
        try await get("/v1/cron/list", as: CronListResponse.self)
    }

    /// GET /v1/triggers — trigger rules + last run + recent events.
    func triggers() async throws -> TriggersResponse {
        try await get("/v1/triggers", as: TriggersResponse.self)
    }

    /// GET /v1/escalate — pending escalations (read-only).
    func escalations() async throws -> EscalationsResponse {
        try await get("/v1/escalate", as: EscalationsResponse.self)
    }

    /// POST /v1/triggers/run — force re-evaluate all trigger rules now.
    /// Body: `{ confirm: true }`. Returns the fresh read state after the run.
    func triggersRun() async throws -> TriggersResponse {
        try await post("/v1/triggers/run", body: ["confirm": true],
                       as: TriggersResponse.self)
    }

    /// POST /v1/escalate — actually perform pending failure escalations
    /// (reassign + notify), not the read-only dry-run.
    /// Body: `{ confirm: true }`. Returns the actions taken.
    func escalateRun() async throws -> EscalationsResponse {
        try await post("/v1/escalate", body: ["confirm": true],
                       as: EscalationsResponse.self)
    }

    /// GET /v1/profiles — running task counts per profile.
    func profiles() async throws -> ProfilesResponse {
        try await get("/v1/profiles", as: ProfilesResponse.self)
    }

    /// GET /v1/profiles/list — the full profile roster (any profile, running
    /// or not).
    ///
    /// Unlike `/v1/profiles` (which only lists profiles currently running a
    /// task), this route returns EVERY profile the API can see — the memory
    /// picker uses it so the operator can select any profile by name, not just
    /// the ones busy at this instant. The list is large (~40 entries), never
    /// truncated on the server.
    func profileList() async throws -> ProfileListResponse {
        try await get("/v1/profiles/list", as: ProfileListResponse.self)
    }

    // MARK: - Profile editor (per-project profile read / edit)

    /// GET /v1/profile/editor/{profile} — read a profile's editable fields.
    ///
    /// The per-project editor targets the orchestrator's `<project>-orch`
    /// profile (the project's bot). Read-only (no `confirm`). The profile
    /// name is URL-encoded so a slash can't break the path.
    func profileEditor(profile: String) async throws -> ProfileEditorResponse {
        let encoded = profile.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)
            ?? profile
        return try await get("/v1/profile/editor/\(encoded)", as: ProfileEditorResponse.self)
    }

    /// POST /v1/profile/editor/{profile} — edit a profile's editable fields.
    ///
    /// Body: `{ model?, provider?, toolsets?, preload_skills?, description?,
    /// compression?, confirm: true }`. Only supplied fields are written; the
    /// rest of each YAML file is preserved verbatim. Confirm-gated — the
    /// editor passes `confirm: true` only after the operator hits save.
    func updateProfile(_ profile: String,
                       model: String? = nil,
                       provider: String? = nil,
                       toolsets: [String]? = nil,
                       preloadSkills: [String]? = nil,
                       description: String? = nil,
                       compression: [String: Any]? = nil) async throws -> ProfileEditorResponse {
        let encoded = profile.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed)
            ?? profile
        var body: [String: Any] = ["confirm": true]
        if let model { body["model"] = model }
        if let provider { body["provider"] = provider }
        if let toolsets { body["toolsets"] = toolsets }
        if let preloadSkills { body["preload_skills"] = preloadSkills }
        if let description { body["description"] = description }
        if let compression { body["compression"] = compression }
        return try await post("/v1/profile/editor/\(encoded)", body: body,
                              as: ProfileEditorResponse.self)
    }

    // MARK: - Sessions manager (list / retire / compact)

    /// GET /v1/sessions?profile=<name> — a profile's sessions with message
    /// count, token totals, compaction signals + headroom, and a bloat verdict.
    ///
    /// Read-only (no `confirm`). Each row's `bloated`/`reason` come from the
    /// SAME verdict the orchestrator bloat-guard uses. Requires the profile
    /// whose state.db to inspect; the profile name is URL-encoded so a slash
    /// or space can't break the query string.
    func sessions(profile: String) async throws -> SessionsListResponse {
        // `?` in a path string is percent-encoded to %3F by `components.path`,
        // and "\\(" is an ESCAPED backslash — not interpolation — so this used to
        // send the literal text \(encoded) and no profile filter at all.
        return try await get(path: "/v1/sessions",
                             queryItems: [URLQueryItem(name: "profile", value: profile)],
                             as: SessionsListResponse.self)
    }

    /// POST /v1/sessions/{id}/retire — non-destructive retirement.
    ///
    /// Body: `{ profile, confirm: true }`. Retitles the session to
    /// `<title>-retired-<ts>` so it drops out of the live list while its full
    /// history stays on disk. Requires explicit profile + the confirm UI gate
    /// (MutationButton) before calling.
    func retireSession(id: String, profile: String) async throws -> SessionMutationResponse {
        let encoded = id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? id
        return try await post("/v1/sessions/\(encoded)/retire",
                              body: ["profile": profile, "confirm": true],
                              as: SessionMutationResponse.self)
    }

    /// POST /v1/sessions/{id}/compact — re-arm native compaction.
    ///
    /// Body: `{ profile, confirm: true }`. KEEPS the session (continuity
    /// preserved): clears the compaction-failure latch so Hermes' own
    /// compressor retakes the floor on its next turn and shrinks it for real.
    /// Requires explicit profile + the confirm UI gate before calling.
    func compactSession(id: String, profile: String) async throws -> SessionMutationResponse {
        let encoded = id.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? id
        return try await post("/v1/sessions/\(encoded)/compact",
                              body: ["profile": profile, "confirm": true],
                              as: SessionMutationResponse.self)
    }

    // MARK: - Memory viewer (list / correct / delete)

    // GET /v1/memory + POST /v1/memory/{node_id}/delete and /edit left with
    // the memory viewer (t_0f3f70e6, console retirement): delete/edit were
    // mutations (rule 2) and the list read had no other caller.

    /// GET /v1/kanban/blocked — blocked cards across all boards.
    func kanbanBlocked() async throws -> KanbanBlockedResponse {
        try await get("/v1/kanban/blocked", as: KanbanBlockedResponse.self)
    }

    /// GET /v1/kanban/stale?older_than=N — non-terminal cards (0 = all).
    func kanbanStale(olderThan: Int = 0) async throws -> KanbanStaleResponse {
        try await get(path: "/v1/kanban/stale",
                      queryItems: [URLQueryItem(name: "older_than", value: String(olderThan))],
                      as: KanbanStaleResponse.self)
    }

    // MARK: - Live agent activity feed

    /// GET /v1/activity/feed — the live agent activity feed (flight recorder).
    ///
    /// Read-only (no `confirm`): who is running, which tool they just called,
    /// on which card — newest first. ``limit`` (default 50, capped at 200 by
    /// the server) bounds the returned entries. Each entry carries the
    /// ``profile``, ``card_id`` and ``session_id`` an operator uses to
    /// tap-to-trace.
    func activityFeed(limit: Int = 50) async throws -> ActivityFeedResponse {
        // A literal `?` in the path is percent-encoded to %3F by
        // `components.path = path`, so the server never sees the query and
        // `limit` was silently ignored. Pass it as a real query item.
        try await get(path: "/v1/activity/feed",
                      queryItems: [URLQueryItem(name: "limit", value: String(limit))],
                      as: ActivityFeedResponse.self)
    }

    /// GET /v1/template/list — available cluster templates.
    func templateList() async throws -> TemplateListResponse {
        try await get("/v1/template/list", as: TemplateListResponse.self)
    }

    /// GET /v1/template/status — the currently-applied template.
    func templateStatus() async throws -> TemplateStatusResponse {
        try await get("/v1/template/status", as: TemplateStatusResponse.self)
    }

    // GET /v1/template/preview/{name} left with the template detail screen
    // (t_0f3f70e6, console retirement): its only caller was that dry-run.

    // MARK: - Mutating endpoints (B4, ALL confirm-gated)

    /// POST /v1/cards — dispatch a card (create a kanban card).
    ///
    /// Body: `{ board, title, assignee?, body?, confirm: true }`. Never fires
    /// unless the caller has walked the user through the confirm UI. B5 reuses
    /// this for voice dispatch.
    func dispatchCard(board: String,
                      title: String,
                      assignee: String? = nil,
                      body: String? = nil) async throws -> DispatchCardResponse {
        var payload: [String: Any] = [
            "board": board,
            "title": title,
            "confirm": true,
        ]
        if let assignee, !assignee.isEmpty {
            payload["assignee"] = assignee
        }
        if let body, !body.isEmpty {
            payload["body"] = body
        }
        return try await post("/v1/cards", body: payload, as: DispatchCardResponse.self)
    }

    /// POST /v1/review/{card_id}/merge — merge + close a card.
    ///
    /// Body: `{ confirm: true }`. On success returns `{ merged, card_closed }`.
    /// A 502 (merge failed) throws and the card stays open — it is NEVER
    /// presented as merged. Never fires without the confirm UI gate.
    func mergeCard(_ cardID: String) async throws -> MergeCardResponse {
        // URL-encode the card id so a slash or space can't break the route.
        let encoded = cardID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? cardID
        return try await post("/v1/review/\(encoded)/merge",
                              body: ["confirm": true],
                              as: MergeCardResponse.self)
    }

    // POST /v1/template/apply left with the template detail screen
    // (t_0f3f70e6, console retirement): a confirm-gated POST (rule 2).

    /// POST /v1/cluster/stop — stop a running workload.
    ///
    /// Body: `{ container_id, confirm: true }`. A failure throws and is surfaced
    /// as a failure. Never fires without the confirm UI gate.
    func stopCluster(containerID: String) async throws -> StopClusterResponse {
        return try await post("/v1/cluster/stop",
                              body: ["container_id": containerID, "confirm": true],
                              as: StopClusterResponse.self)
    }

    /// POST /v1/orchestrator/chat — START an async orchestrator chat job.
    ///
    /// Body: `{ project: "<name>"|null, prompt: "...", confirm: true }`.
    /// This is a MUTATION: the orchestrator can decompose the prompt and
    /// dispatch real work onto its board, so `confirm` is ALWAYS sent as `true`
    /// here and the caller (the chat view) MUST gate the call behind the same
    /// explicit confirm UI as every other mutating surface before calling.
    ///
    /// `project` may be `nil` (or `"general"`) → the catch-all `general`
    /// orchestrator (`general-orch` / `general` session / `default` board).
    /// Unknown project → 400; missing/empty prompt → 400; missing confirm →
    /// 409.
    ///
    /// Returns **immediately** (202 Accepted) with a `job_id` — NOT the reply.
    /// The actual invocation runs in a background thread on the server; collect
    /// it with `orchestratorChatPoll(jobID:)`, which reports queued/running/
    /// done + honest `elapsed` and the reply once finished. Because the POST
    /// returns in milliseconds (no 90 s dead wait), and the server keeps the
    /// job alive independently of this connection, a dropped/backgrounded
    /// connection no longer loses an answer the server is still computing.
    ///
    /// Honest failures — a non-2xx ALWAYS throws and is surfaced as a failure,
    /// never as a reply:
    ///   * 409 — confirm missing/refused (shouldn't happen here; we always send it)
    ///   * 400 bad_request / unknown_project — bad prompt or unknown project
    /// The timeout/502/503/504 conditions now surface through the JOB's terminal
    /// error state (poll), not as an HTTP error on the POST.
    func orchestratorChatStart(project: String? = nil,
                               prompt: String) async throws -> OrchestratorChatJobResponse {
        var payload: [String: Any] = ["prompt": prompt, "confirm": true]
        if let project, !project.isEmpty {
            payload["project"] = project
        }
        // `project` absent ⇒ the general orchestrator. Always confirms.
        // 30s, not the old 300s: the POST now returns in milliseconds (it only
        // validates + spawns a thread), so a 30s cap is plenty — anything
        // longer means the server itself misbehaved, and the job is still
        // running regardless so nothing is lost.
        return try await post("/v1/orchestrator/chat",
                              body: payload,
                              as: OrchestratorChatJobResponse.self,
                              timeout: 30)
    }

    /// GET /v1/orchestrator/chat/{id} — poll an async chat job.
    ///
    /// Read-only (the orchestrator was already messaged by the POST), so no
    /// `confirm` is required — only bearer auth. Returns the job's current
    /// state: `queued`/`running`, `done` (with `reply`), or a terminal failure
    /// state (`timeout`/`unavailable`/`error`) carrying a unified `error`.
    /// Unknown job id → 404 throws.
    func orchestratorChatPoll(jobID: String) async throws -> OrchestratorChatJobStatus {
        // `cache: false` — a per-job poll is the chattiest id-path read there
        // is (polled to terminal state); caching each job id under its own key
        // would cycle the 40-entry offline cache on its own (F-2).
        try await get("/v1/orchestrator/chat/\(jobID)", as: OrchestratorChatJobStatus.self,
                      cache: false)
    }

    // MARK: - C6 mutations (confirm-gated)

    // POST /v1/autodown/{enable,disable,wake,cancel} left with the Autodown
    // screen (t_0f3f70e6, console retirement): all four were confirm-gated
    // POSTs (rule 2). The read (`GET /v1/autodown/status`) stays — the widget
    // and the wake Live Activity still consume it.

    /// POST /v1/kanban/blocked/{id}/recover — recover ONE blocked card.
    ///
    /// Body: `{ reason?, confirm: true }`. Non-2xx (404 for a card that isn't
    /// blocked, 502 for a failed recover) always throws. Always confirms.
    func recoverBlockedCard(_ cardID: String, reason: String? = nil) async throws -> RecoverCardResponse {
        let encoded = cardID.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? cardID
        var payload: [String: Any] = ["confirm": true]
        if let reason, !reason.isEmpty { payload["reason"] = reason }
        return try await post("/v1/kanban/blocked/\(encoded)/recover",
                              body: payload,
                              as: RecoverCardResponse.self)
    }

    /// POST /v1/cluster/up — bring the whole serving fleet up.
    ///
    /// Body: `{ dry_run?, confirm: true }`. A 502 on a failed up always throws.
    func clusterUp() async throws -> ClusterUpResponse {
        try await post("/v1/cluster/up", body: ["confirm": true], as: ClusterUpResponse.self)
    }

    /// POST /v1/cluster/down — stop ALL workloads fleet-wide.
    ///
    /// Body: `{ confirm: true }`. A 502 on a failed down always throws.
    func clusterDown() async throws -> ClusterDownResponse {
        try await post("/v1/cluster/down", body: ["confirm": true], as: ClusterDownResponse.self)
    }
}
