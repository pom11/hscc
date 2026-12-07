import Foundation

// ===========================================================================
// widget_data_client_check — drives the REAL Sources/Shared/WidgetDataClient
// (compiled verbatim by scripts/widget_data_client_check.sh, together with the
// real SharedModels.swift + SharedStore.swift) through a stubbed transport and
// asserts the four promises the pivot rests on:
//
//   1. READ-ONLY: the fetch allowlist is exactly the twelve audited read
//      routes, a mutating-looking path is refused BEFORE the transport sees
//      anything, and every request that does go out is a GET with the app's
//      headers.
//   2. TIMEOUT: the per-request ceiling is on the request (and clamped), so an
//      extension is never left holding URLSession's 60 s default.
//   3. FAILURE TYPES: each transport/status/decode outcome maps to the one
//      `WidgetDataFailure` case a surface can render — including the §6 rule-1
//      case (a 2xx with a missing required key is `.decoding`, never a zero).
//   4. STALE-WHILE-ERROR: `WidgetData.read` yields `.live` / `.stale(value,
//      age, reason)` / `.failed`, and NEVER falls back to a snapshot when the
//      real problem is that nobody configured a target (t_5c554c5b).
//
// It runs on macOS: the client is pure Foundation, and `URLProtocol` is the
// supported way to own the transport. Honest limits, stated rather than hidden:
// the stub transport does not itself enforce `timeoutIntervalForRequest` (that
// is URLSession's job, and it cannot be exercised headlessly) — what is proven
// here is that the client PUTS the deadline on the request and that a timed-out
// load maps to `.timeout`. No network is touched by this harness: every request
// is answered by `StubTransport`.
// ===========================================================================

// MARK: - Stub transport

final class StubTransport: URLProtocol {
    enum Outcome {
        case http(status: Int, body: Data)
        case error(Error)
    }

    /// The next request's fate. Sequential tests, so one slot is enough; the
    /// failover cases arm a SEQUENCE so host 1 can fail and host 2 answer.
    static var outcome: Outcome = .error(URLError(.cannotConnectToHost))
    static var queued: [Outcome] = []
    private(set) static var requests: [URLRequest] = []

    static func arm(_ outcome: Outcome) {
        requests = []
        queued = []
        Self.outcome = outcome
    }

    static func armSequence(_ outcomes: [Outcome]) {
        requests = []
        queued = outcomes
        outcome = outcomes.last ?? .error(URLError(.cannotConnectToHost))
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        StubTransport.requests.append(request)
        let next: Outcome
        if StubTransport.queued.count > 1 {
            next = StubTransport.queued.removeFirst()
        } else {
            next = StubTransport.queued.first ?? StubTransport.outcome
        }
        switch next {
        case .error(let error):
            client?.urlProtocol(self, didFailWithError: error)
        case .http(let status, let body):
            let url = request.url ?? URL(string: "http://cluster.test:8788/")!
            let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1",
                                           headerFields: ["Content-Type": "application/json"])!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: body)
            client?.urlProtocolDidFinishLoading(self)
        }
    }

    override func stopLoading() {}
}

func stubSession() -> URLSession {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [StubTransport.self]
    return URLSession(configuration: configuration, delegate: nil, delegateQueue: nil)
}

// MARK: - Fixtures

/// The real `/v1/projects` shape, including the two keys the widget must never
/// see: `repo` (an absolute path on the operator's machine) and `topic`.
let projectsBody = Data(#"""
{"projects":[{"name":"hscc","board":"hscc","repo":"/srv/hscc/private/checkout","topic":3},
             {"name":"inc","board":"inc","repo":"/srv/hscc/private/inc","topic":7}],
 "count":2,"speak":"2 projects"}
"""#.utf8)

/// §6's counts payload: all six statuses as integers.
let summaryBody = Data(#"""
{"generated_at":"2026-11-17T08:30:00Z",
 "boards":[{"board":"hscc","counts":{"todo":17,"ready":0,"running":3,"blocked":0,
             "done":750,"archived":114},"total":884}],
 "speak":"hscc: 20 open, 3 running, 750 done."}
"""#.utf8)


/// The same payload with `done` removed — §6 rule 1 says this must NOT be
/// readable as zero.
let summaryMissingDoneBody = Data(#"""
{"generated_at":"2026-11-17T08:30:00Z",
 "boards":[{"board":"hscc","counts":{"todo":17,"ready":0,"running":3,"blocked":0,
             "archived":114},"total":884}],
 "speak":"hscc: 20 open, 3 running."}
"""#.utf8)

/// The real `GET /v1/alerts?limit=100` shape (card R3): ascending by id, with
/// one acknowledged row. Placeholder alert text only — the live feed is private.
let alertsBody = Data(#"""
{"alerts":[{"id":1,"ts":"2026-11-19T12:00:00Z","title":"Example info alert",
            "body":"Example body line one.","level":"info","key":null,
            "acked":false,"acked_at":null},
           {"id":2,"ts":"2026-11-19T12:28:00Z","title":"Example action alert",
            "body":"Example body line one.\nExample body line two.",
            "level":"action","key":"fixture/action","acked":false,"acked_at":null},
           {"id":3,"ts":"2026-11-19T12:29:00Z","title":"Example acked alert",
            "body":"History.","level":"critical","key":null,
            "acked":true,"acked_at":"2026-11-19T12:29:30Z"}],
 "count":3,"since":null,"limit":100,"oldest_id":1,"latest_id":3,
 "next_since":3,"has_more":false,"speak":"3 alerts."}
"""#.utf8)

/// §5.5's down-state: 38 B, no `json` key. A SUCCESSFUL read with no nodes.
let monitorDownBody = Data(#"{"speak":"fleet monitor unavailable"}"#.utf8)

/// The API's unified error envelope. `message` carries server prose that must
/// not reach a rendered widget string (§7).
let errorBody = Data(#"""
{"error":{"code":"internal","message":"Traceback in /srv/hscc/private/routes.py line 12","speak":"Server error"}}
"""#.utf8)

let garbageBody = Data("<html><body>502 Bad Gateway</body></html>".utf8)

/// `/v1/kanban/running`'s envelope (§4.3): `tasks[]` + `count` + `speak`, and the
/// `pid`/`host_local`/`boards[]` keys the narrowed model does not declare.
let kanbanRunningBody = Data(#"""
{"tasks":[{"id":"t_1","board":"hscc","title":"Widget client","status":"running",
           "assignee":"ios-engineer","started_at":"2026-11-17T08:00:00Z",
           "pid":4242,"host_local":"gateway-1"}],
 "count":1,"speak":"1 running","boards":["hscc"]}
"""#.utf8)

/// `/v1/cluster/history`'s answer for `window=6h` (tier 1): the recorder's rows
/// with the recorder's own key names, including one node whose GPU never
/// reported — a `null` that must stay nil, because a 0.0 would draw a node that
/// never answered as an idle one. `store.path` is on the wire and deliberately
/// NOT declared by `ClusterHistoryStore`, so it is never decoded (§7).
/// `axis`/`source` ARE declared: which axis answered and where the rows came
/// from are facts a chart branches on, and a key the model does not declare is
/// invisible to it however much the server states it. `store.tier0_resident` is
/// `null` here and that is not a missing field: the route reads the 2 s ring only
/// inside its tier-0 branch, so at tier 1 nobody measured it
/// (`hscc-api/routes_cluster.py`, since PR #417 / `d6a2d64e`).
let historyBody = Data(#"""
{"window":"6h","window_s":21600,"axis":"window","source":"sqlite_store","tier":1,"resolution_s":60,"resolution":"60s",
 "tier_summary":"1-minute averages, with peaks for cpu_temp_c_max, gpu_temp_c_max, gpu_power_w_max",
 "max_fields":["cpu_temp_c_max","gpu_temp_c_max","gpu_power_w_max"],
 "since":1794978300,"until":1794999900,"node":"192.0.2.10",
 "metrics":["gpu_util_pct","gen_tps"],"hosts_included":true,"engines_included":true,
 "hosts":[{"tier":1,"ts":1794978300,"host":"192.0.2.10","gpu_util_pct":94.0,"gpu_power_w":160.5,"gpu_power_w_max":480.0,"n":30,"error":null},
          {"tier":1,"ts":1794978360,"host":"192.0.2.10","gpu_util_pct":0.0,"gpu_power_w":null,"gpu_power_w_max":null,"n":12,"error":"collect failed"}],
 "engines":[{"tier":1,"ts":1794978300,"node":"192.0.2.10","port":"8000","model":"org/Qwen-Test","run":2,"wait":1,"kv":12.5,"gen_tps":40.0,"n":30,"error":null}],
 "counts":{"hosts":2,"engines":1},
 "store":{"path":"/Users/hscc-fixture/.hscc/metrics/history.db","exists":true,"db_bytes":3355443,"tier0_resident":null},
 "note":"","speak":"Last 6h at 60s resolution: 2 node points, 1 engine point."}
"""#.utf8)

/// The same tier-1 answer with the "every machine" filter on it: `node` comes
/// back `all`, which is a filter value and NOT a host name. A projection that
/// treats it as one matches it against every row's `host`, finds nothing, and
/// draws an empty series that reads as an empty fleet.
let historyAllNodesBody = Data(#"""
{"window":"3600s","window_s":3600,"axis":"tier","source":"sqlite_store","tier":1,"resolution_s":60,"resolution":"60s",
 "tier_summary":"1-minute averages, with peaks for cpu_temp_c_max, gpu_temp_c_max, gpu_power_w_max",
 "max_fields":["cpu_temp_c_max","gpu_temp_c_max","gpu_power_w_max"],
 "since":1794978300,"until":1794999900,"node":"all",
 "hosts_included":true,"engines_included":true,
 "hosts":[{"tier":1,"ts":1794978300,"host":"192.0.2.10","gpu_util_pct":94.0,"gpu_power_w":160.5,"gpu_power_w_max":480.0,"n":30,"error":null},
          {"tier":1,"ts":1794978360,"host":"192.0.2.11","gpu_util_pct":0.0,"gpu_power_w":null,"gpu_power_w_max":null,"n":12,"error":"collect failed"}],
 "engines":[],
 "counts":{"hosts":2,"engines":0},
 "store":{"path":"/Users/hscc-fixture/.hscc/metrics/history.db","exists":true,"db_bytes":3355443,"tier0_resident":null},
 "note":"","speak":"Last hour at 60s resolution: 2 node points."}
"""#.utf8)

/// The same route's answer for `window=15m` (tier 0) as the deployed topology
/// serves it: the 2 s ring is the daemon's memory, so this process measured
/// `tier0_resident == false`, both series came back empty, and `note` says why.
/// Those are the answers of
/// `model_decode_check/fixtures/v1_cluster_history_15m.json`, so the two harnesses
/// cannot drift into disagreeing about what tier 0 replies. It exists because the
/// tier-1 case alone could not tell "the route answered null" from "the `store`
/// object never decoded at all" — both read as `nil`.
let historyTier0Body = Data(#"""
{"window":"15m","window_s":900,"axis":"window","source":"recorder_ring_absent","tier":0,"resolution_s":2,"resolution":"2s",
 "tier_summary":"raw 2 s samples from the recorder's in-memory ring, no averaging, and no peak columns",
 "max_fields":[],"since":1794999000,"until":1794999900,"node":"all",
 "hosts_included":true,"engines_included":true,"hosts":[],"engines":[],
 "counts":{"hosts":0,"engines":0},
 "store":{"path":"/Users/hscc-fixture/.hscc/metrics/history.db","exists":true,"db_bytes":16384,"tier0_resident":false},
 "note":"tier 0 is the sampler's in-memory ring and lives in the daemon process; this server process cannot read it, so no 2 s points are served here. Use window=1h for the durable 1-minute tier.",
 "speak":"The 15 m window is the daemon's in-memory ring and this server process does not own it. Ask for window=1h for 1-minute points."}
"""#.utf8)

// MARK: - Harness

var failures: [String] = []
func check(_ name: String, _ condition: Bool) {
    if condition { print("  ok: \(name)") }
    else { failures.append(name); print("FAIL: \(name)") }
}

let token = "sekrit-token-xyz"
let testConfig = APIConfig(host: "cluster.test", port: 8788, token: token)
func stubbedClient(timeout: TimeInterval = WidgetDataClient.defaultTimeout) -> WidgetDataClient {
    WidgetDataClient(config: testConfig, timeout: timeout, session: stubSession())
}

/// A client for ONE cluster with several addresses, all through the same
/// stubbed transport. Used by the failover cases below.
func multiClient(host: String = "host-a.example",
                 fallbacks: [String] = ["host-b.example"],
                 timeout: TimeInterval = WidgetDataClient.defaultTimeout) -> WidgetDataClient {
    let config = APIConfig(host: host, port: 8788, token: token,
                           fallbackHosts: fallbacks)
    return WidgetDataClient(config: config, timeout: timeout, session: stubSession())
}

func requestedHosts() -> [String] {
    StubTransport.requests.compactMap { $0.url?.host }
}

struct Opaque: Decodable { let anything: Int }

/// The payload types are `Decodable`, not `Equatable`, so a whole `Result` cannot
/// be compared — pull the failure out and compare that (`WidgetDataFailure` is
/// `Equatable`, which is also what a surface switches on).
func failureOf<T>(_ result: Result<T, WidgetDataFailure>) -> WidgetDataFailure? {
    if case .failure(let failure) = result { return failure }
    return nil
}

/// Clear the App Group's failover memory between cases, and flush it so the
/// next `HostFailover` read cannot see a stale value.
func forgetLastWorkingHost() {
    let defaults = UserDefaults(suiteName: AppGroup.suiteName)
    defaults?.removeObject(forKey: AppGroup.lastWorkingHostKey)
    defaults?.synchronize()
}

func runAll() async {
    let client = stubbedClient()

    // 1. The read allowlist is exactly the audited routes, and it is a closed
    //    set: adding one has to be a deliberate act in this file too.
    //
    //    Exactly ONE history read (t_447cc7fc, retired by t_2c629557). The
    //    recorder used to be reachable through `/v1/cluster/history` AND
    //    `/v1/metrics/history`, and a closed audited set with both in it would
    //    have made this list lie about the surface — and made the §2 budget of
    //    ≤ 2 requests per surface per refresh undecidable for a history card.
    let audited: Set<String> = [
        "/v1/projects", "/v1/mobile/summary",
        "/v1/kanban/running", "/v1/kanban/blocked", "/v1/kanban/stale",
        "/v1/cluster/monitor", "/v1/cluster/status", "/v1/cluster/history",
        "/v1/daemon/host", "/v1/autodown/status",
        "/v1/alerts", "/v1/merge-queue", "/v1/orchpad",
    ]
    check("allowlist is exactly the audited reads", WidgetDataPath.all == audited)
    check("the audited set carries exactly one history read",
          audited.filter { $0.hasSuffix("/history") } == ["/v1/cluster/history"])
    for path in audited { check("allowlisted \(path)", WidgetDataPath.isReadPath(path)) }
    for mutation in ["/v1/cards", "/v1/cards/ABC123/kill", "/v1/sessions/ABC/reply",
                     "/v1/kanban/ABC123/assign", "/v1/cluster/autodown/up",
                     "/v1/projects/hscc/sync"] {
        check("refused \(mutation)", !WidgetDataPath.isReadPath(mutation))
    }

    // 1b. The history read: which tier answered must survive decoding (a chart
    //     cannot tell a 2 s point from a 5 min one any other way), a stored null
    //     must stay nil, and the window must travel as a real query item.
    StubTransport.arm(.http(status: 200, body: historyBody))
    let history = await client.clusterHistory(window: "6h", node: "192.0.2.10",
                                              metrics: ["gpu_util_pct", "gen_tps"])
    switch history {
    case .success(let payload):
        check("history states the tier and resolution it served",
              payload.window == "6h" && payload.tier == 1
                && payload.resolution_s == 60 && payload.resolution == "60s")
        check("history keeps a stored null as nil, not as a zero",
              payload.hosts.count == 2 && payload.hosts[1].gpu_power_w == nil
                && payload.hosts[1].error == "collect failed")
        check("history keeps the peak the average erased",
              payload.hosts[0].gpu_power_w == 160.5
                && payload.hosts[0].gpu_power_w_max == 480.0)
        check("history names the peak columns it carried",
              payload.max_fields == ["cpu_temp_c_max", "gpu_temp_c_max", "gpu_power_w_max"])
        // `tier0_resident` is a MEASUREMENT of the 2 s ring, and the route takes
        // it only inside its tier-0 branch, so a durable window answers `null` for
        // it — a tier the route never read cannot report residency. The `store`
        // fields beside it are what give this teeth: they decoded, so the `nil`
        // below is the wire's `null` and not a `store` object that failed to
        // decode. The tier-0 case further down is the other half.
        check("a tier-1 answer leaves the 2 s ring unmeasured, not resident",
              payload.tier == 1 && payload.tier0Resident == nil
                && payload.store?.exists == true
                && payload.store?.db_bytes == 3355443)
        check("history states which axis answered and where the rows came from",
              payload.axis == "window" && payload.source == "sqlite_store")
        let historyFields = Mirror(reflecting: payload.store!).children.map { $0.label ?? "" }
        check("the store's server path is never decoded",
              !historyFields.contains("path"))
    case .failure(let failure):
        check("history should decode, got \(String(reflecting: failure))", false)
    }
    let historyRequest = StubTransport.requests.last
    check("history's window/node/metrics are real query items",
          historyRequest?.url?.query?.contains("window=6h") == true
            && historyRequest?.url?.query?.contains("node=192.0.2.10") == true
            && historyRequest?.url?.query?.contains("metrics=") == true)
    check("history's path carries no query string of its own",
          historyRequest?.url?.path == "/v1/cluster/history")

    // 1c. The tier axis. `since`/`until` are the reason this axis exists (a
    //     preset is anchored to `now` and cannot ask about last night), so they
    //     must leave as real query items — and the DEFAULTED `window` must not
    //     ride along: the route answers 400 when both axes are named, and a
    //     defaulted parameter is exactly how every refresh would 400 while the
    //     call still compiled.
    StubTransport.arm(.http(status: 200, body: historyBody))
    _ = await client.clusterHistory(node: "192.0.2.10", tier: 1,
                                    since: 1794978300, until: 1794999900)
    let tierRequest = StubTransport.requests.last
    let tierQuery = tierRequest?.url?.query ?? ""
    check("history's tier/since/until/node are real query items",
          tierQuery.contains("tier=1")
            && tierQuery.contains("since=1794978300")
            && tierQuery.contains("until=1794999900")
            && tierQuery.contains("node=192.0.2.10"))
    check("the tier axis drops the defaulted window preset (both axes = a 400 "
          + "on every refresh): \(tierQuery)",
          !tierQuery.contains("window="))
    check("the tier axis still uses the bare allowlisted path",
          tierRequest?.url?.path == "/v1/cluster/history")

    // 1d. The same field where the route DID read the ring. Without this case the
    //     tier-1 assertion above is worthless: `tier0Resident == nil` would also
    //     hold if the model simply never read the flag, or if the `store` object
    //     failed to decode. A `false` at tier 0 is a measurement, and the reason a
    //     chart draws a gap instead of a quiet fleet rides on `note` — the flag is
    //     never that reason (`ClusterHistorySeries.reason` reads `note`, and
    //     cluster_history_chart_check.sh gates that).
    StubTransport.arm(.http(status: 200, body: historyTier0Body))
    let ring = await client.clusterHistory(window: "15m", node: "192.0.2.10",
                                           metrics: ["gpu_util_pct"])
    switch ring {
    case .success(let payload):
        check("a tier-0 answer measures the 2 s ring instead of leaving it open",
              payload.tier == 0 && payload.resolution_s == 2
                && payload.tier0Resident == false)
        check("an empty tier-0 answer carries its reason on note, not on the flag",
              payload.hosts.isEmpty && payload.engines.isEmpty
                && payload.tier0Resident == false
                && (payload.note ?? "").contains("window=1h"))
        check("a tier-0 answer says as a code that the ring was not readable here",
              payload.axis == "window" && payload.source == "recorder_ring_absent")
    case .failure(let failure):
        check("tier-0 history should decode, got \(String(reflecting: failure))", false)
    }
    let ringRequest = StubTransport.requests.last
    check("the tier-0 read went out as its own request, not a replay of tier 1",
          ringRequest?.url?.path == "/v1/cluster/history"
            && ringRequest?.url?.query?.contains("window=15m") == true)

    // 2. A refused path never reaches the transport — no request, no side effect.
    StubTransport.arm(.http(status: 200, body: Data("{}".utf8)))
    let refused = await client.get("/v1/cards/ABC123/kill", as: Opaque.self)
    check("refused path yields nil from the shim", refused == nil)
    check("refused path built NO request", StubTransport.requests.isEmpty)
    let refusedTyped = await WidgetData.read(using: client,
                                            lastKnown: { nil as (ProjectsLite, Date)? },
                                            { _ in .failure(.pathNotAllowed(path: "/v1/cards")) })
    check("pathNotAllowed does not fall back to a snapshot", refusedTyped.failure != nil)
    check("pathNotAllowed reports showsStaleData false",
          !WidgetDataFailure.pathNotAllowed(path: "/v1/cards").showsStaleData)

    // 3. A real read: GET, the app's headers, http scheme, the deadline on it.
    StubTransport.arm(.http(status: 200, body: projectsBody))
    let projects = await client.projects()
    switch projects {
    case .success(let payload):
        check("projects decoded", payload.count == 2 && payload.projects.count == 2)
        let fields = Mirror(reflecting: payload.projects[0]).children.map { $0.label ?? "" }
        check("ProjectLite carries identity + board truth, never repo",
              fields == ["name", "board", "health", "counts", "lastActivity",
                         "orchestrator"])
        check("an old {name, board} row still decodes (counts nil, not zero)",
              payload.projects[0].counts == nil
                && payload.projects[0].lastActivity == nil)
        let rendered = String(describing: payload.projects)
        check("repo is not decoded anywhere in the value", !rendered.contains("/srv/hscc"))
    case .failure(let failure):
        check("projects should decode, got \(String(reflecting: failure))", false)
    }
    let request = StubTransport.requests.last
    check("exactly one request was built", StubTransport.requests.count == 1)
    check("the method is GET", request?.httpMethod == "GET")
    check("bearer auth header matches the app",
          request?.value(forHTTPHeaderField: "Authorization") == "Bearer \(token)")
    check("json accept header",
          request?.value(forHTTPHeaderField: "Accept") == "application/json")
    check("plain http (Tailscale is the transport)", request?.url?.scheme == "http")
    check("built from the configured host + port",
          request?.url?.absoluteString == "http://cluster.test:8788/v1/projects")
    check("the request carries the client's deadline",
          request?.timeoutInterval == WidgetDataClient.defaultTimeout)
    check("no body on any request this client can build", request?.httpBody == nil)

    // 4. Timeout: the ceiling is the client's, not URLSession's, and it clamps.
    check("default ceiling is 8 s", WidgetDataClient.defaultTimeout == 8)
    check("a fresh client uses the default ceiling", client.timeout == 8)
    // t_c24521ef: a refresh used to build a NEW URLSession and never invalidate
    // it, leaving one keep-alive pool per refresh until EMFILE. Production
    // clients (no injected session) must all hold the same one.
    let sharedSessionClientA = WidgetDataClient(config: testConfig)
    let sharedSessionClientB = WidgetDataClient(config: testConfig)
    check("production clients share ONE URLSession",
          sharedSessionClientA.session === sharedSessionClientB.session)
    check("a non-positive ceiling is clamped, not trusted",
          WidgetDataClient(config: testConfig, timeout: 0).timeout == 1)
    check("an explicit ceiling survives", stubbedClient(timeout: 3).timeout == 3)
    StubTransport.arm(.error(URLError(.timedOut)))
    let timedOut = await client.projects()
    check("a timed-out load maps to .timeout",
          failureOf(timedOut) == .timeout(seconds: 8))
    check(".timeout is stale-while-error", WidgetDataFailure.timeout(seconds: 8).showsStaleData)
    StubTransport.arm(.error(URLError(.timedOut)))
    let shortDeadline = await stubbedClient(timeout: 3).projects()
    check("the failure names the ceiling that expired",
          failureOf(shortDeadline) == .timeout(seconds: 3))

    // W19: a cluster read gets a ceiling above the server's own 10/15 s
    // sparkrun budgets instead of the default 8 s.
    StubTransport.arm(.error(URLError(.timedOut)))
    let clusterDeadline = await client.clusterMonitor()
    check("cluster reads use the cluster ceiling",
          failureOf(clusterDeadline) == .timeout(seconds: WidgetDataClient.clusterReadTimeout))
    check("the cluster request carries that ceiling",
          StubTransport.requests.last?.timeoutInterval == WidgetDataClient.clusterReadTimeout)

    // 5. Transport failure that is not a timeout.
    StubTransport.arm(.error(URLError(.cannotConnectToHost)))
    let unreachable = await client.projects()
    check("connection refused maps to .unreachable",
          failureOf(unreachable) == .unreachable(code: URLError.Code.cannotConnectToHost.rawValue))
    check(".unreachable is stale-while-error", WidgetDataFailure.unreachable(code: nil).showsStaleData)
    check("an unreachable failure renders no address",
          !WidgetDataFailure.unreachable(code: 1).operatorLine.contains("cluster.test"))

    // 6. Status mapping — auth, missing route, server.
    StubTransport.arm(.http(status: 401, body: errorBody))
    let unauthorized = await client.projects()
    check("401 maps to .unauthorized", failureOf(unauthorized) == .unauthorized)
    check("401 says what to fix",
          WidgetDataFailure.unauthorized.shortLabel == "Token rejected")
    check("an auth failure never renders the token",
          !WidgetDataFailure.unauthorized.operatorLine.contains(token)
            && !WidgetDataFailure.unauthorized.shortLabel.contains(token))
    StubTransport.arm(.http(status: 404, body: errorBody))
    let notFound = await client.mobileSummary()
    check("404 maps to .notFound with the route",
          failureOf(notFound) == .notFound(path: "/v1/mobile/summary"))
    StubTransport.arm(.http(status: 503, body: errorBody))
    let server = await client.projects()
    check("5xx keeps the API error code",
          failureOf(server) == .http(status: 503, code: "internal"))
    switch server {
    case .failure(let failure):
        check("5xx prose is not rendered",
              !failure.shortLabel.contains("Traceback")
                && !failure.operatorLine.contains("Traceback")
                && !failure.operatorLine.contains("/srv/hscc"))
        check("5xx still says which status", failure.shortLabel.contains("503"))
    default: check("5xx should fail", false)
    }

    // 7. A 2xx we cannot read is a failure, never a blank and never a zero.
    StubTransport.arm(.http(status: 200, body: garbageBody))
    let unreadable = await client.projects()
    if case .failure(.decoding) = unreadable {
        check("a garbage 2xx maps to .decoding", true)
    } else {
        check("a garbage 2xx maps to .decoding, got \(String(reflecting: unreadable))", false)
    }
    check(".decoding is stale-while-error",
          WidgetDataFailure.decoding(detail: "x").showsStaleData)
    check("a decode failure renders no internal detail",
          WidgetDataFailure.decoding(detail: "keyNotFound(BasicCodingKeys.done)").shortLabel == "Can't read data")

    // 8. §6 rule 1 end to end: a counts payload missing `done` must throw, so
    //    the surface keeps its last-known numbers instead of rendering 0.
    StubTransport.arm(.http(status: 200, body: summaryMissingDoneBody))
    let missingDone = await client.mobileSummary()
    if case .failure(.decoding) = missingDone {
        check("a missing `done` is a decode failure, not a zero", true)
    } else {
        check("a missing `done` is a decode failure, got \(String(reflecting: missingDone))", false)
    }
    StubTransport.arm(.http(status: 200, body: summaryBody))
    let summary = await client.mobileSummary()
    if case .success(let payload) = summary {
        check("complete counts decode", payload.entries.first?.counts?.done == 750)
        check("not degraded", !payload.degraded)
        check("open total is the server's own arithmetic",
              payload.entries.first?.openTotal == 20)
    } else {
        check("complete counts should decode, got \(String(reflecting: summary))", false)
    }

    // 9. §5.5/W5: a `speak`-only 200 is a degraded monitor, NOT an empty fleet.
    //    It must take the offline path so a daemon host cannot be counted as
    //    "serving".
    StubTransport.arm(.http(status: 200, body: monitorDownBody))
    let monitor = await client.clusterMonitor()
    if case .failure(.decoding) = monitor {
        check("a 200 degraded monitor is a failure, not an empty fleet", true)
    } else {
        check("a 200 degraded monitor should fail, got \(String(reflecting: monitor))", false)
    }

    // 10. Query items go through URLQueryItem, never welded into the path.
    StubTransport.arm(.http(status: 200, body: Data(#"{"tasks":[],"count":0,"speak":""}"#.utf8)))
    _ = await client.kanbanStale(olderThanDays: 0)
    check("stale carries older_than=0",
          StubTransport.requests.last?.url?.absoluteString.contains("older_than=0") == true)
    check("stale path stayed clean",
          StubTransport.requests.last?.url?.path == "/v1/kanban/stale")
    StubTransport.arm(.http(status: 200, body: summaryBody))
    _ = await client.mobileSummary(boards: ["hscc", "inc"])
    let scoped = StubTransport.requests.last?.url?.absoluteString ?? ""
    check("mobileSummary scopes boards", scoped.contains("boards=") && scoped.contains("hscc") && scoped.contains("inc"))

    // 10a. Dataset 7 — the operator alert feed (card R3). One GET, a real
    //      `limit` query item, and the surface projection keeps only the
    //      unacknowledged rows newest first.
    StubTransport.arm(.http(status: 200, body: alertsBody))
    let alertRead = await client.alerts(limit: 100)
    let alertURL = StubTransport.requests.last?.url?.absoluteString ?? ""
    check("alerts carries limit=100", alertURL.contains("limit=100"))
    check("alerts path stayed clean",
          StubTransport.requests.last?.url?.path == "/v1/alerts")
    if case .success(let payload) = alertRead {
        let feed = NeedsMeFeed.from(payload)
        check("the alert feed decodes and keeps only unacknowledged rows",
              payload.alerts.count == 3 && feed.count == 2)
        check("the alert projection is newest first",
              feed.items.map(\.id) == [2, 1])
        check("an alert row carries the first body line only",
              feed.items[0].bodyFirstLine == "Example body line one."
                && !feed.items[0].bodyFirstLine.contains("\n"))
        check("the alert level normalises to action",
              feed.items[0].level == .action)
    } else {
        check("alerts should decode, got \(String(reflecting: alertRead))", false)
    }

    // 10b. W15: follow has_more/next_since so an older unacknowledged alert
    //      cannot be hidden behind a newer page.
    let pageOne = Data(#"""
    {"alerts":[{"id":1,"ts":"2026-11-19T12:00:00Z","title":"Older unacked",
      "body":"one","level":"critical","key":null,"acked":false,"acked_at":null}],
     "count":1,"latest_id":2,"next_since":1,"has_more":true,"speak":""}
    """#.utf8)
    let pageTwo = Data(#"""
    {"alerts":[{"id":2,"ts":"2026-11-19T12:01:00Z","title":"Newer acked",
      "body":"two","level":"info","key":null,"acked":true,"acked_at":"2026-11-19T12:02:00Z"}],
     "count":1,"latest_id":2,"next_since":2,"has_more":false,"speak":""}
    """#.utf8)
    StubTransport.armSequence([.http(status: 200, body: pageOne),
                               .http(status: 200, body: pageTwo)])
    let paged = await client.allAlerts(limit: 1)
    check("allAlerts follows has_more to the last page",
          StubTransport.requests.count == 2
            && (StubTransport.requests.last?.url?.absoluteString.contains("since=1") ?? false))
    if case .success(let payload) = paged {
        let feed = NeedsMeFeed.from(payload)
        check("paging can still see the older unacknowledged row",
              payload.alerts.map(\.id) == [1, 2] && feed.items.map(\.id) == [1])
    } else {
        check("allAlerts should page, got \(String(reflecting: paged))", false)
    }

    //      owns are the reason it exists: a metric the node never reported stays
    //      a gap a surface can count and caption (never a flattening to 0), and a
    //      peak rides beside the average it was averaged away by — including the
    //      axis bound, which must scale by the PEAK or the throttle spike the
    //      peak column exists for is clipped off the chart.
    StubTransport.arm(.http(status: 200, body: historyBody))
    if case .success(let trendPayload) = await client.clusterHistory(window: "6h",
                                                                     node: "192.0.2.10") {
        let power = ClusterHistoryTrend.make(trendPayload, field: .gpuPowerW)
        check("the trend keeps the bucket's mean and its peak",
              power.points.count == 2 && power.points[0].value == 160.5
                && power.points[0].peak == 480.0 && power.hasPeaks)
        check("the axis scales by the peak, not the mean", power.upperBound == 480.0)
        check("a bucket that never answered is a gap, not a zero",
              power.gaps == 1 && power.points[1].value == nil
                && power.points[1].peak == nil)
        check("the caption names the gap instead of hiding it",
              power.statusLine.contains("1 not reported"))
        check("the tier and the step come from the response, not from the points",
              power.tier == 1 && power.resolutionSeconds == 60 && power.host == "192.0.2.10")
        let util = ClusterHistoryTrend.make(trendPayload, field: .gpuUtilPct)
        check("a field with no peak column claims none",
              !util.hasPeaks && util.points[0].peak == nil
                && util.points[0].value == 94.0)
        check("the peak companion exists for temps and power, and nowhere else",
              ClusterHistoryMetric.gpuPowerW.peakCompanion == .gpuPowerWMax
                && ClusterHistoryMetric.gpuTempC.peakCompanion == .gpuTempCMax
                && ClusterHistoryMetric.gpuUtilPct.peakCompanion == nil
                && ClusterHistoryMetric.gpuPowerWMax.peakCompanion == nil)
    } else {
        check("the canonical history answer should decode for the trend", false)
    }
    // `node=all` is the route's "every machine" spelling, not a machine name.
    // Matching it against a row's `host` would hand back an empty series that
    // looks exactly like an empty fleet, so the series must fall through to the
    // first host present instead.
    StubTransport.arm(.http(status: 200, body: historyAllNodesBody))
    if case .success(let allPayload) = await client.clusterHistory(node: "all", tier: 1) {
        let series = ClusterHistoryTrend.make(allPayload, field: .gpuPowerW)
        check("an `all` node filter falls through to the first host present",
              allPayload.node == "all" && allPayload.hosts.count == 2
                && series.host == "192.0.2.10" && series.points.count == 1)
        check("and the series never silently merges the second machine in",
              !series.points.contains { $0.ts == 1794978360 })
    } else {
        check("the node=all answer should decode", false)
    }
    // The tier-0 answer the deployed topology gives: an empty pair of series and
    // a `note` saying the ring is the daemon's. A chart must caption that, not
    // draw a quiet fleet — the flag is never the reason, `note` is.
    StubTransport.arm(.http(status: 200, body: historyTier0Body))
    if case .success(let ringPayload) = await client.clusterHistory(window: "15m") {
        let ring = ClusterHistoryTrend.make(ringPayload, field: .gpuTempC)
        check("an empty tier-0 series says so and carries the route's reason",
              ring.points.isEmpty && ring.hasPeaks == false
                && ring.statusLine.contains("no rows in this window")
                && (ring.tier0Notice ?? "").contains("in-memory ring"))
    } else {
        check("the tier-0 answer should decode for the trend", false)
    }
    // An out-of-range tier is a coding bug in a surface, and a 400 on every
    // refresh is worse than the chart drawing the nearest real tier: the client
    // clamps rather than forwards.
    StubTransport.arm(.http(status: 200, body: historyBody))
    _ = await client.clusterHistory(node: "192.0.2.10", tier: 9)
    check("an out-of-range tier is clamped, not forwarded",
          StubTransport.requests.last?.url?.absoluteString.contains("tier=2") == true)

    // 10c. Dataset 9 — the orchpad pad (t_24bcd722). One request, no query:
    //      WHICH pad is answered is the server's own $ORCHPAD_HOME
    //      configuration, so a pad path invented by this client would be a
    //      second source of truth. The wire promises that bind every renderer:
    //      ids are Integers, notes arrive already capped server-side, and a
    //      `url` on the wire has NO CodingKey — it must not survive decoding.
    let orchpadBody = Data(#"""
    {"ok":true,"boards":["general"],
     "stats":{"pads":1,"total":2},
     "items":[{"id":1,"kind":"task","description":"Wire the pad","boards":["general"],
       "status":"ready","priority":2,"due":null,"tags":["ui"],"parent":null,
       "subtasks":[2],"has_notes":true,"has_url":true,"notes":"capped notes",
       "url":"https://example.invalid/never-ships",
       "created":"2026-12-01T00:00:00Z","updated":"2026-12-06T00:00:00Z"},
      {"id":2,"kind":"subtask","description":"Child row","boards":["general"],
       "status":"todo","priority":null,"due":null,"tags":[],"parent":1,
       "subtasks":[],"has_notes":false,"has_url":false,"notes":null,
       "created":null,"updated":null}],
     "error":null,"speak":"2 items on the pad."}
    """#.utf8)
    StubTransport.arm(.http(status: 200, body: orchpadBody))
    let padRead = await client.orchpadPad()
    check("orchpad built exactly one GET with no body",
          StubTransport.requests.count == 1
            && StubTransport.requests.first?.httpMethod == "GET"
            && StubTransport.requests.first?.httpBody == nil)
    check("orchpad path stayed clean and unqueried",
          StubTransport.requests.first?.url?.path == "/v1/orchpad"
            && (StubTransport.requests.first?.url?.query ?? "").isEmpty)
    if case .success(let pad) = padRead {
        check("the ok/boards/stats envelope decodes with the pad's own histogram",
              pad.ok == true && pad.boards == ["general"]
                && pad.stats == ["pads": 1, "total": 2])
        check("ids stay Integers: id, parent and subtasks decode as the Int family",
              pad.items?.first?.id == 1 && pad.items?[1].parent == 1
                && pad.items?.first?.subtasks == [2])
        check("the 15-key row decodes every key the contract ships",
              pad.items?.first?.kind == "task"
                && pad.items?.first?.priority == 2
                && pad.items?.first?.tags == ["ui"]
                && pad.items?.first?.hasNotes == true
                && pad.items?.first?.hasUrl == true
                && pad.items?.first?.notes == "capped notes")
        check("a url on the wire never ships to the surface",
              !String(reflecting: pad.items ?? []).contains("example.invalid"))
        check("an explicit has_notes:false stays false and notes stays nil",
              pad.items?[1].hasNotes == false && pad.items?[1].notes == nil)
    } else {
        check("the canonical pad answer should decode, got \(String(reflecting: padRead))", false)
    }
    // An ok:false answer is data on the same six keys, not a decode surprise:
    // a surface renders "pad unavailable" from the payload itself, so it must
    // decode — raising a failure here would erase the route's own reason.
    let orchpadDownBody = Data(#"""
    {"ok":false,"boards":[],"items":[],"stats":{"pads":0,"total":0},
     "error":"orchpad not found","speak":"Pad unavailable."}
    """#.utf8)
    StubTransport.arm(.http(status: 200, body: orchpadDownBody))
    if case .success(let down) = await client.orchpadPad() {
        check("ok:false with empty collections decodes as data, not a failure",
              down.ok == false && down.items == []
                && down.error == "orchpad not found")
    } else {
        check("the ok:false pad answer should decode as data", false)
    }
    // A server regression that strings the ids must surface as .decoding,
    // never as an empty pad: an empty pad is a renderable answer, a wrong id
    // type means the route lies about its contract.
    let orchpadStringIdBody = Data(#"""
    {"ok":true,"boards":[],"items":[{"id":"1"}],"stats":{},"error":null,"speak":""}
    """#.utf8)
    StubTransport.arm(.http(status: 200, body: orchpadStringIdBody))
    if case .failure(.decoding) = await client.orchpadPad() {
        check("a string id is a decode failure, never an empty pad", true)
    } else {
        check("a string id should be rejected as .decoding, not accepted", false)
    }

    // 11. The nil-shim the two pre-pivot providers still use keeps working.
    StubTransport.arm(.http(status: 200, body: kanbanRunningBody))
    let shimmed = await client.get("/v1/kanban/running", as: KanbanRunningLite.self)
    check("the nil-shim still decodes",
          shimmed?.count == 1 && shimmed?.tasks?.first?.id == "t_1")
    let rowText = String(describing: shimmed?.tasks ?? [])
    check("running's pid/host_local/boards are never decoded",
          !rowText.contains("4242") && !rowText.contains("gateway-1") && !rowText.contains("boards"))
    StubTransport.arm(.http(status: 500, body: errorBody))
    let shimmedFail = await client.get("/v1/kanban/running", as: KanbanRunningLite.self)
    check("the nil-shim nils on failure", shimmedFail == nil)
    let aliased: ExtensionClient? = stubbedClient()
    check("ExtensionClient alias still names the client", aliased?.timeout == 8)

    // 12. The stale-while-error rule itself.
    let snapshotAt = Date().addingTimeInterval(-900)
    let snapshotValue = ProjectsLite(projects: [ProjectLite(name: "hscc", board: "hscc")],
                                     count: 1, speak: nil)
    func snapshot() -> (value: ProjectsLite, at: Date)? { (value: snapshotValue, at: snapshotAt) }

    StubTransport.arm(.http(status: 200, body: projectsBody))
    let live = await WidgetData.read(using: client, lastKnown: snapshot) { await $0.projects() }
    check("a good read is .live", { if case .live = live { return true }; return false }())
    check(".live reports no age", live.ageMinutes == nil)
    check(".live has the value", live.value?.projects.count == 2)

    StubTransport.arm(.http(status: 503, body: errorBody))
    let stale = await WidgetData.read(using: client, lastKnown: snapshot) { await $0.projects() }
    if case .stale(let value, let age, let reason) = stale {
        check("a 5xx falls back to the snapshot", value.projects.count == 1)
        check("the age is minutes since the snapshot", age == 15)
        check("the stale reason is the real failure", reason == .http(status: 503, code: "internal"))
    } else {
        check("expected .stale, got \(String(reflecting: stale))", false)
    }

    StubTransport.arm(.http(status: 503, body: errorBody))
    let noSnapshot = await WidgetData.read(using: client,
                                          lastKnown: { nil as (ProjectsLite, Date)? }) { await $0.projects() }
    check("no snapshot means .failed, not a blank", noSnapshot.failure != nil)
    check("the failure survives for the surface to name",
          noSnapshot.failure == .http(status: 503, code: "internal"))

    // t_5c554c5b, as a structural rule: an unconfigured app never renders as
    // stale data, even with a real snapshot sitting in the container.
    StubTransport.arm(.http(status: 200, body: projectsBody))  // clears the request log
    let unconfigured = await WidgetData.read(using: nil, lastKnown: snapshot) { await $0.projects() }
    check("unconfigured is .failed(.notConfigured)", unconfigured.failure == .notConfigured)
    check("unconfigured NEVER shows stale data", unconfigured.value == nil)
    check("the setup invite is honest",
          WidgetDataFailure.notConfigured.shortLabel == "Set up in HSCC")
    let clientWasUsed = !StubTransport.requests.isEmpty
    check("an unconfigured read makes no request", !clientWasUsed)

    // 13. Multi-address failover: transport advances, ANY HTTP answer does not.
    forgetLastWorkingHost()
    check("saved order is primary -> fallbacks",
          HostFailover.orderedHosts(primary: "host-a.example",
                                    fallbacks: ["host-b.example", "host-c.example"])
            == ["host-a.example", "host-b.example", "host-c.example"])
    HostFailover.remember("host-b.example")
    check("last-working address is tried first",
          HostFailover.orderedHosts(["host-a.example", "host-b.example", "host-c.example"])
            == ["host-b.example", "host-a.example", "host-c.example"])
    forgetLastWorkingHost()

    StubTransport.armSequence([.error(URLError(.cannotConnectToHost)),
                               .http(status: 200, body: projectsBody)])
    let failedOver = await multiClient().projects()
    check("a transport failure advances to the next address",
          requestedHosts() == ["host-a.example", "host-b.example"])
    if case .success(let payload) = failedOver {
        check("the second address's payload is the one returned", payload.projects.count == 2)
    } else {
        check("failover should succeed on the second address, got \(String(reflecting: failedOver))", false)
    }
    check("the answering address is remembered for next time",
          HostFailover.lastWorkingHost() == "host-b.example")

    StubTransport.arm(.http(status: 401, body: errorBody))
    let authRefusedResult = await multiClient(host: "host-c.example",
                                              fallbacks: ["host-d.example"]).projects()
    check("HTTP 401 does NOT fail over to another address",
          requestedHosts() == ["host-c.example"])
    check("HTTP 401 is still surfaced as .unauthorized",
          failureOf(authRefusedResult) == .unauthorized)

    // W20: a 404/5xx is an address this API cannot serve — try the fallback and
    // never pin the broken one as the last-working host.
    forgetLastWorkingHost()
    StubTransport.armSequence([.http(status: 503, body: errorBody),
                               .http(status: 200, body: projectsBody)])
    let badVersion = await multiClient(host: "host-m.example",
                                       fallbacks: ["host-n.example"]).projects()
    check("HTTP 5xx advances to the next address",
          requestedHosts() == ["host-m.example", "host-n.example"])
    if case .success = badVersion {
        check("the healthy fallback's payload is returned", true)
    } else {
        check("the healthy fallback's payload is returned, got \(String(reflecting: badVersion))", false)
    }
    check("a 5xx address is not remembered as working",
          HostFailover.lastWorkingHost() == "host-n.example")

    StubTransport.armSequence([.http(status: 404, body: errorBody),
                               .http(status: 200, body: projectsBody)])
    forgetLastWorkingHost()
    let missingRoute = await multiClient(host: "host-o.example",
                                         fallbacks: ["host-p.example"]).projects()
    check("HTTP 404 advances to the next address",
          requestedHosts() == ["host-o.example", "host-p.example"])
    if case .success = missingRoute {
        check("a 404 address does not pin the widget", true)
    } else {
        check("a 404 address does not pin the widget, got \(String(reflecting: missingRoute))", false)
    }
    forgetLastWorkingHost()

    StubTransport.arm(.error(URLError(.cannotConnectToHost)))
    let allDown = await multiClient(host: "host-e.example",
                                    fallbacks: ["host-f.example"]).projects()
    check("all addresses are tried exactly once each",
          requestedHosts() == ["host-e.example", "host-f.example"])
    check("all addresses down yields ONE unreachable failure",
          failureOf(allDown) == .unreachable(code: URLError.Code.cannotConnectToHost.rawValue))

    StubTransport.armSequence([.error(URLError(.timedOut)),
                               .http(status: 200, body: projectsBody)])
    let shortFirst = await multiClient(host: "host-g.example",
                                       fallbacks: ["host-h.example"]).projects()
    check("a multi-address attempt carries the short per-host deadline",
          StubTransport.requests.first?.timeoutInterval == HostFailover.perAttemptTimeout)
    if case .success = shortFirst {
        check("a timed-out first address still lets the second answer", true)
    } else {
        check("a timed-out first address should let the second answer, got \(String(reflecting: shortFirst))", false)
    }

    StubTransport.arm(.error(URLError(.timedOut)))
    let allTimedOut = await multiClient(host: "host-i.example",
                                        fallbacks: ["host-j.example"]).projects()
    check("all timed out yields ONE failure naming the per-attempt ceiling",
          failureOf(allTimedOut) == .timeout(seconds: HostFailover.perAttemptTimeout))

    HostFailover.remember("host-l.example")
    StubTransport.arm(.http(status: 200, body: projectsBody))
    _ = await multiClient(host: "host-k.example", fallbacks: ["host-l.example"]).projects()
    check("the remembered address is the first one requested",
          requestedHosts() == ["host-l.example"])
    forgetLastWorkingHost()

    // 14. Every failure case is renderable and safe: short, no token, no host.
    for failure in [WidgetDataFailure.notConfigured, .invalidURL,
                    .pathNotAllowed(path: "/v1/cards"), .timeout(seconds: 8),
                    .unreachable(code: 1), .unauthorized,
                    .notFound(path: "/v1/mobile/summary"),
                    .http(status: 503, code: "internal"),
                    .decoding(detail: "decoding detail") ] {
        check("\(String(reflecting: failure)) renders a short label",
              !failure.shortLabel.isEmpty && failure.shortLabel.count <= 18)
        check("\(String(reflecting: failure)) leaks nothing",
              !failure.shortLabel.contains(token) && !failure.operatorLine.contains(token)
                && !failure.operatorLine.contains("decoding detail"))
    }
    check("age never goes negative", WidgetData.ageMinutes(from: Date().addingTimeInterval(60)) == 0)
    check("age counts whole minutes", WidgetData.ageMinutes(from: Date().addingTimeInterval(-125)) == 2)
}

await runAll()

print("")
if failures.isEmpty {
    print("✅ REAL WidgetDataClient — read-only allowlist, timeout, failure mapping and stale-while-error all hold")
    exit(0)
} else {
    print("❌ WIDGET DATA CLIENT CHECK FAILED — \(failures.count) assertion(s): \(failures.joined(separator: " | "))")
    exit(1)
}
