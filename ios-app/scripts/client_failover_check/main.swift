import Foundation

// @testable-style harness for the AUDIT-swift-apps (PR 1067) fixes. Compiles
// the REAL HSCCClient (+ HostFailover in SharedStore, StateCache,
// ConnectionMonitor, APIError, Models) and drives it through a stub URLProtocol
// — NO NETWORK is touched; every response is a fixture.
//
// The laws asserted here (each is an HSCCClient behavior that compiles
// perfectly and lay anyway before the fix):
//
//   F-1  W20 failover is the SAME law for both clients: a 404/5xx from one
//        address is an answer this address cannot serve — try the next one and
//        NEVER pin it as "last working"; 401/403 stop the loop (the token is
//        the same everywhere); a reachable-but-404 daemon is still REACHABLE
//        (ConnectionMonitor's own law: any HTTP answer clears the alarm).
//   F-2  the 40-entry StateCache is the offline last-known-state store for
//        endpoint reads. Per-resource reads (card detail, review detail,
//        diffs, chat-job polls) are never read back — caching them evicts the
//        canonical state the offline feature depends on, so they must NOT be
//        cached. Reads WITH a read-back consumer (project detail, profile
//        editor, the canonical endpoint paths) keep caching.
//   F-4  a mutating request is never re-issued to the next address. A POST
//        that times out may already have run (dispatchCard creates a card,
//        mergeCard merges); a blind re-send is at-least-once mutation. So:
//        transport failure or 5xx on a non-idempotent request stops the loop
//        and is surfaced honestly. Only a 404 — proof the route never ran —
//        may move to the next address. And a mutating request's own timeout
//        is its own: the 4 s multi-address per-attempt cap exists to leave
//        budget for the NEXT attempt; when there is no re-send, clamping a
//        legitimate 30 s orchestrator answer to 4 s is pure harm.
//
// Stays offline: no live API, no Keychain, no capture. App-Group UserDefaults
// keys it touches (last-working) are snapshotted and restored.

// MARK: - Stub transport (same pattern as widget_data_client_check)

final class StubTransport: URLProtocol {
    enum Outcome {
        case http(status: Int, body: Data)
        case error(Error)
    }

    static var queued: [Outcome] = []
    static var fallback: Outcome = .error(URLError(.cannotConnectToHost))
    private(set) static var requests: [URLRequest] = []

    static func arm(_ outcome: Outcome) {
        requests = []
        queued = [outcome]
        fallback = outcome
    }

    static func armSequence(_ outcomes: [Outcome]) {
        requests = []
        queued = outcomes
        fallback = outcomes.last ?? .error(URLError(.cannotConnectToHost))
    }

    static func requestedHosts() -> [String] {
        requests.compactMap { $0.url?.host }
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        StubTransport.requests.append(request)
        let next: Outcome
        if StubTransport.queued.count > 1 {
            next = StubTransport.queued.removeFirst()
        } else {
            next = StubTransport.queued.first ?? StubTransport.fallback
        }
        switch next {
        case .error(let error):
            client?.urlProtocol(self, didFailWithError: error)
        case .http(let status, let body):
            let url = request.url ?? URL(string: "http://host-a.test:8788/")!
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

// Documentation hosts (RFC 2606 .test), never a real address.
func twoAddressClient() -> HSCCClient {
    HSCCClient(host: "host-a.test", fallbacks: ["host-b.test"], port: 8788,
               token: "stub-token", session: stubSession())
}

func singleAddressClient() -> HSCCClient {
    HSCCClient(host: "host-a.test", port: 8788, token: "stub-token", session: stubSession())
}

// MARK: - Fixtures

let okBody = Data(#"{"ok":true,"speak":"alive"}"#.utf8)
let notFoundBody = Data(#"{"error":{"code":"not_found","message":"no such route","speak":"not found"}}"#.utf8)
let unauthorizedBody = Data(#"{"error":{"code":"unauthorized","message":"bad token","speak":"not authorized"}}"#.utf8)
let serverErrorBody = Data(#"{"error":{"code":"server_error","message":"boom","speak":"server error"}}"#.utf8)
let cardBody = Data(#"{"id":"t_red1","speak":"card detail"}"#.utf8)
let diffBody = Data(#"{"speak":"one file changed"}"#.utf8)
let reviewBody = Data(#"{"id":"t_red1","speak":"clean merge path"}"#.utf8)
let chatJobBody = Data(#"{"job_id":"job-9","status":"running","elapsed":1.5,"speak":"working"}"#.utf8)
let projectBody = Data(#"{"name":"hscc","speak":"project hscc"}"#.utf8)
let dispatchBody = Data(#"{"id":"t_new","message":"dispatched"}"#.utf8)

// MARK: - State plumbing

var failures = 0
func check(_ name: String, _ cond: Bool, _ detail: @autoclosure () -> String = "") {
    print((cond ? "PASS " : "FAIL ") + name + (cond ? "" : "  [\(detail())]"))
    if !cond { failures += 1 }
}

func isTrue(_ value: JSONValue?) -> Bool {
    if case .bool(true)? = value { return true }
    return false
}

let failoverDefaults = UserDefaults(suiteName: AppGroup.suiteName)
func rememberedHost() -> String? { HostFailover.lastWorkingHost() }
func forgetRemembered() {
    failoverDefaults?.removeObject(forKey: AppGroup.lastWorkingHostKey)
    failoverDefaults?.synchronize()
}

func isApi(_ error: Error, _ code: String, _ status: Int) -> Bool {
    guard case let HSCCError.api(actualCode, _, actualStatus) = error else { return false }
    return actualCode == code && actualStatus == status
}

// MARK: - Cases

// swiftlint:disable:next type_name
@main
struct ClientFailoverCheck {
    static func main() async {
        forgetRemembered()

        // 0. Baseline: a 2xx answer succeeds and may be pinned.
        forgetRemembered()
        StubTransport.arm(.http(status: 200, body: okBody))
        do {
            let read = try await singleAddressClient().read("/v1/ping")
            check("baseline: 2xx answers and decodes", isTrue(read.payload["ok"]), "payload \(read.payload)")
            check("baseline: a 2xx host may be remembered", rememberedHost() == "host-a.test",
                  "remembered \(rememberedHost() ?? "nil")")
        } catch {
            check("baseline: 2xx answers and decodes", false, "threw \(error)")
        }

        // 1. F-1: a 404 from the first address fails over — the W20 contract
        //    WidgetDataClient already honors and HSCCClient did not.
        forgetRemembered()
        StubTransport.armSequence([.http(status: 404, body: notFoundBody),
                                   .http(status: 200, body: okBody)])
        do {
            let read = try await twoAddressClient().read("/v1/ping")
            check("F-1: 404 on address 1 fails over to address 2", isTrue(read.payload["ok"]))
            check("F-1: both addresses were tried", StubTransport.requestedHosts() == ["host-a.test", "host-b.test"],
                  "hosts \(StubTransport.requestedHosts())")
            check("F-1: the FAILING address is not pinned — the serving one is",
                  rememberedHost() == "host-b.test", "remembered \(rememberedHost() ?? "nil")")
        } catch {
            check("F-1: 404 on address 1 fails over to address 2", false, "threw \(error)")
        }

        // 2. F-1: a single-address 404 is surfaced as the HTTP answer it is,
        //    is NOT pinned, and is NOT an unreachable alarm.
        forgetRemembered()
        StubTransport.arm(.http(status: 404, body: notFoundBody))
        do {
            _ = try await singleAddressClient().read("/v1/never")
            check("F-1: a lone 404 surfaces as the API answer", false, "no throw")
        } catch {
            check("F-1: a lone 404 surfaces as the API answer (not transport)",
                  isApi(error, "not_found", 404), "threw \(error)")
        }
        check("F-1: a 404-ing address is never pinned", rememberedHost() == nil,
              "remembered \(rememberedHost() ?? "nil")")
        check("F-1: an HTTP 404 answer is REACHABLE, not an unreachable alarm",
              ConnectionMonitor.shared.status == .reachable, "status \(ConnectionMonitor.shared.status)")

        // 3. W20 auth law (unchanged): 401 stops the loop — another address
        //    cannot fix a token problem.
        forgetRemembered()
        StubTransport.armSequence([.http(status: 401, body: unauthorizedBody),
                                   .http(status: 200, body: okBody)])
        do {
            _ = try await twoAddressClient().read("/v1/ping")
            check("auth: a 401 surfaces as the API answer", false, "no throw")
        } catch {
            check("auth: a 401 surfaces as the API answer", isApi(error, "unauthorized", 401), "threw \(error)")
        }
        check("auth: a 401 does NOT fail over to the fallback",
              StubTransport.requestedHosts() == ["host-a.test"], "hosts \(StubTransport.requestedHosts())")

        // 4. F-1: a 5xx from the first address fails over too (older/broken
        //    address must not shadow a healthy one).
        forgetRemembered()
        StubTransport.armSequence([.http(status: 502, body: serverErrorBody),
                                   .http(status: 200, body: okBody)])
        do {
            let read = try await twoAddressClient().read("/v1/ping")
            check("F-1: a 5xx on address 1 fails over to address 2", isTrue(read.payload["ok"]))
            check("F-1: the 5xx-ing address is not pinned", rememberedHost() == "host-b.test",
                  "remembered \(rememberedHost() ?? "nil")")
        } catch {
            check("F-1: a 5xx on address 1 fails over to address 2", false, "threw \(error)")
        }

        // 5. Reads keep the W20 per-attempt ceiling: a transport failure burns
        //    at most the 4 s cap, then fails over.
        forgetRemembered()
        StubTransport.armSequence([.error(URLError(.timedOut)),
                                   .http(status: 200, body: okBody)])
        do {
            _ = try await twoAddressClient().read("/v1/ping")
            check("read: transport failover succeeds", true)
        } catch {
            check("read: transport failover succeeds", false, "threw \(error)")
        }
        check("read: per-attempt ceiling is the W20 4 s cap",
              StubTransport.requests.first?.timeoutInterval == HostFailover.perAttemptTimeout,
              "timeout \(StubTransport.requests.first?.timeoutInterval ?? -1)")

        // 6. F-4: a POST that times out is NEVER re-sent to the next address.
        //    Its own timeout is honored, not clamped — a legitimate slow
        //    answer must not be cut at 4 s and then blindly replayed.
        forgetRemembered()
        StubTransport.arm(.error(URLError(.timedOut)))
        do {
            _ = try await twoAddressClient().post("/v1/cards", body: ["confirm": true],
                                                  as: DispatchCardResponse.self, timeout: 30)
            check("F-4: a POST timeout surfaces as transport", false, "no throw")
        } catch {
            if case HSCCError.transport = error {
                check("F-4: a POST timeout surfaces as transport", true)
            } else {
                check("F-4: a POST timeout surfaces as transport", false, "threw \(error)")
            }
        }
        check("F-4: a POST is NEVER re-sent after a transport timeout",
              StubTransport.requests.count == 1, "made \(StubTransport.requests.count) requests")
        check("F-4: a POST keeps its own timeout — no 4 s clamp",
              StubTransport.requests.first?.timeoutInterval == 30,
              "timeout \(StubTransport.requests.first?.timeoutInterval ?? -1)")

        // 7. F-4: a POST answered 5xx is terminal — it may already have run;
        //    surface it, do not re-send, do not pin.
        forgetRemembered()
        StubTransport.armSequence([.http(status: 502, body: serverErrorBody),
                                   .http(status: 200, body: dispatchBody)])
        do {
            _ = try await twoAddressClient().post("/v1/cards", body: ["confirm": true],
                                                  as: DispatchCardResponse.self)
            check("F-4: a POST 5xx surfaces the API error", false, "no throw")
        } catch {
            check("F-4: a POST 5xx surfaces the API error", isApi(error, "server_error", 502), "threw \(error)")
        }
        check("F-4: a POST 5xx is never re-sent to the next address",
              StubTransport.requests.count == 1, "made \(StubTransport.requests.count) requests")
        check("F-4: a POST answered 5xx does not pin its address",
              rememberedHost() == nil, "remembered \(rememberedHost() ?? "nil")")

        // 8. F-4: a POST answered 404 MAY fail over — a missing route is
        //    proof the mutation never ran at that address.
        forgetRemembered()
        StubTransport.armSequence([.http(status: 404, body: notFoundBody),
                                   .http(status: 200, body: dispatchBody)])
        do {
            let dispatched = try await twoAddressClient().post("/v1/cards", body: ["confirm": true],
                                                               as: DispatchCardResponse.self)
            check("F-4: a POST 404 (route absent, cannot have run) may fail over",
                  dispatched.id == "t_new")
            check("F-4: the POST 404 failover tried both addresses",
                  StubTransport.requestedHosts() == ["host-a.test", "host-b.test"],
                  "hosts \(StubTransport.requestedHosts())")
        } catch {
            check("F-4: a POST 404 (route absent, cannot have run) may fail over", false, "threw \(error)")
        }

        // 9. F-2: per-resource reads never enter the StateCache.
        StateCache.clear()
        forgetRemembered()
        StubTransport.arm(.http(status: 200, body: cardBody))
        _ = try? await singleAddressClient().cardDetail("t_red1")
        check("F-2: a card detail is NOT cached under its id path",
              !StateCache.hasValue(for: "/v1/cards/t_red1"))

        StubTransport.arm(.http(status: 200, body: diffBody))
        _ = try? await singleAddressClient().cardDiff("t_red1", offset: 0, limit: 20)
        check("F-2: a card diff is NOT cached under its id path (cardDiff's comment law)",
              !StateCache.hasValue(for: "/v1/review/t_red1/diff"))

        StubTransport.arm(.http(status: 200, body: reviewBody))
        _ = try? await singleAddressClient().reviewDetail("t_red1")
        check("F-2: a review detail is NOT cached under its id path",
              !StateCache.hasValue(for: "/v1/review/t_red1"))

        StubTransport.arm(.http(status: 200, body: chatJobBody))
        _ = try? await singleAddressClient().orchestratorChatPoll(jobID: "job-9")
        check("F-2: a chat-job poll is NOT cached under its id path",
              !StateCache.hasValue(for: "/v1/orchestrator/chat/job-9"))

        // 10. F-2 guards — the caching that STAYS:
        StubTransport.arm(.http(status: 200, body: projectBody))
        _ = try? await singleAddressClient().projectDetail("hscc")
        check("F-2: a project detail STAYS cached (ProjectsView reads it back)",
              StateCache.hasValue(for: "/v1/projects/hscc"))

        StubTransport.arm(.http(status: 200, body: okBody))
        _ = try? await singleAddressClient().read("/v1/projects")
        check("F-2: a canonical endpoint read is cached",
              StateCache.hasValue(for: "/v1/projects"))

        StubTransport.arm(.http(status: 200, body: okBody))
        _ = try? await singleAddressClient().get(path: "/v1/kanban/stale",
                                                 queryItems: [URLQueryItem(name: "older_than", value: "72")],
                                                 as: ReadResponse.self)
        check("F-2: a single-shot query read on a canonical path is cached",
              StateCache.hasValue(for: "/v1/kanban/stale"))

        StubTransport.arm(.http(status: 200, body: okBody))
        _ = try? await singleAddressClient().get(path: "/v1/projects",
                                                 queryItems: [URLQueryItem(name: "before", value: "2026-01-01")],
                                                 as: ReadResponse.self)
        check("F-2: a PAGING (before) read never clobbers the cache",
              StateCache.hasValue(for: "/v1/projects"))

        // 11. Transport failure on EVERY address: the honest unreachable alarm
        //     stays (ConnectionMonitor's passive rule).
        forgetRemembered()
        StubTransport.arm(.error(URLError(.cannotConnectToHost)))
        do {
            _ = try await twoAddressClient().read("/v1/ping")
            check("alarm: all-transport surfaces as transport", false, "no throw")
        } catch {
            if case HSCCError.transport = error {
                check("alarm: all-transport surfaces as transport", true)
            } else {
                check("alarm: all-transport surfaces as transport", false, "threw \(error)")
            }
        }
        check("alarm: all-transport sets the unreachable alarm",
              ConnectionMonitor.shared.status != .reachable, "status \(ConnectionMonitor.shared.status)")

        StateCache.clear()
        forgetRemembered()

        print("")
        if failures > 0 {
            print("client failover/cache law check: \(failures) FAIL")
            exit(1)
        }
        print("client failover/cache law check: all laws hold")
    }
}
