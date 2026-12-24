import Foundation

// @testable-style harness for the SettingsStore legacy-token mirror
// (PR 1067 F-3). Compiles the REAL SettingsStore (+ AppGroup/SavedCluster from
// SharedStore, the real StateCache) against an in-memory STUB KeychainStore —
// no Keychain is touched — and drives the exact reachable states the audit
// named:
//
//   F-3  publishActiveCluster mirrored the new cluster's per-cluster token
//        into the legacy bare `api-token` item ONLY when that read succeeded.
//        With no else branch, a cluster switch (or a brand-new save) whose
//        token is absent/unreadable left the PREVIOUS cluster's secret
//        published next to the NEW host/port — every widget, Live Activity
//        and menu-bar read then signs the new host with the old token and
//        401s with a perfectly good stored token behind it.
//   F-3b deleteCluster to ZERO clusters cleared host/port/fallbacks but
//        never the legacy mirror — a bearer secret persists with no cluster
//        behind it.
//
// The stub KeychainStore models the failure the app already detects:
// `saveToken(_:forCluster:)` can fail (SettingsStore surfaces it as
// `tokenSaveFailure`) while activation still proceeds.
//
// App-Group UserDefaults keys are snapshotted and restored; nothing else in
// the suite is read or written.

// MARK: - Stub KeychainStore (the only stub — SettingsStore's whole secret face)

enum KeychainStore {
    private(set) static var store: [String: String] = [:]
    static var lastError: OSStatus?
    /// Accounts whose write FAILS this run — the audit's reachable state.
    static var failWritesFor: Set<String> = []

    static func reset() {
        store = [:]
        lastError = nil
        failWritesFor = []
        failAllPerClusterWrites = false
    }

    /// Models the import corner: the per-cluster account write fails for
    /// EVERY cluster (ids are minted inside SettingsStore.init, so they
    /// cannot be named in `failWritesFor` up front).
    static var failAllPerClusterWrites = false

    static func tokenAccount(for id: UUID) -> String {
        "\(AppGroup.keychainAccount).\(id.uuidString)"
    }

    static func readToken() -> String? { store[AppGroup.keychainAccount] }
    static func readToken(forCluster id: UUID) -> String? { store[tokenAccount(for: id)] }

    static func saveToken(_ token: String?) { save(token, AppGroup.keychainAccount) }
    static func saveToken(_ token: String?, forCluster id: UUID) {
        save(token, tokenAccount(for: id))
    }

    private static func save(_ token: String?, _ account: String) {
        guard let token, !token.isEmpty else {
            store.removeValue(forKey: account)
            lastError = nil
            return
        }
        if failAllPerClusterWrites, account != AppGroup.keychainAccount {
            lastError = -25308
            return
        }
        if failWritesFor.contains(account) {
            lastError = -25308 // errSecMissingEntitlement-class failure
            return
        }
        store[account] = token
        lastError = nil
    }

    static func deleteToken() { store.removeValue(forKey: AppGroup.keychainAccount) }
    static func deleteToken(forCluster id: UUID) {
        store.removeValue(forKey: tokenAccount(for: id))
    }
}

// MARK: - Plumbing

var failures = 0
func check(_ name: String, _ cond: Bool, _ detail: @autoclosure () -> String = "") {
    print((cond ? "PASS " : "FAIL ") + name + (cond ? "" : "  [\(detail())]"))
    if !cond { failures += 1 }
}

let suite = UserDefaults(suiteName: AppGroup.suiteName)
let touchedKeys = [AppGroup.clustersKey, AppGroup.activeClusterIDKey,
                   AppGroup.hostKey, AppGroup.portKey,
                   AppGroup.fallbackHostsKey, AppGroup.lastWorkingHostKey,
                   // SettingsStore.legacyTokenUnmigratedKey (private) —
                   // literal here so the harness restores it by name.
                   "hscc.legacyTokenUnmigrated"]
func snapshotSuite() -> [String: Any] {
    var out: [String: Any] = [:]
    for key in touchedKeys {
        if let value = suite?.object(forKey: key) {
            out[key] = value
        }
    }
    return out
}
let snapshot = snapshotSuite()

func wipeSuite() {
    for key in touchedKeys { suite?.removeObject(forKey: key) }
    suite?.synchronize()
}

func restoreSuite() {
    for key in touchedKeys {
        if let value = snapshot[key] {
            suite?.set(value, forKey: key)
        } else {
            suite?.removeObject(forKey: key)
        }
    }
    suite?.synchronize()
}

/// Fresh SettingsStore over a wiped suite (no clusters, no legacy import).
func freshStore() -> SettingsStore {
    wipeSuite()
    KeychainStore.reset()
    return SettingsStore()
}

func cluster(_ name: String, _ host: String) -> SavedCluster {
    SavedCluster(name: name, host: host, port: 8788)
}

@main
struct ClusterTokenMirrorCheck {
    static func main() {
        defer { restoreSuite() }

        // 1. Baseline: a save with a WORKING token publishes it as the
        //    legacy mirror — the pair stays honest.
        let a = cluster("alpha", "host-a.test")
        var store = freshStore()  // mutated via its methods' state; keep var for clarity
        store.saveCluster(a, token: "TOKEN-A")
        check("baseline: a working token is mirrored for the extensions",
              KeychainStore.readToken() == "TOKEN-A",
              "mirror \(KeychainStore.readToken() ?? "nil")")
        check("baseline: host published with its own token",
              suite?.string(forKey: AppGroup.hostKey) == "host-a.test")

        // 2. F-3: a brand-new cluster whose Keychain write FAILS still
        //    activates (that is the existing, deliberate UX). Its host is
        //    now published — the stale A mirror must NOT stay published
        //    with it.
        let b = cluster("beta", "host-b.test")
        KeychainStore.failWritesFor = [KeychainStore.tokenAccount(for: b.id)]
        store.saveCluster(b, token: "TOKEN-B")
        check("precondition: the failed write is surfaced",
              store.tokenSaveFailure != nil, "tokenSaveFailure was nil")
        check("precondition: beta is now the published host",
              suite?.string(forKey: AppGroup.hostKey) == "host-b.test",
              "host \(suite?.string(forKey: AppGroup.hostKey) ?? "nil")")
        check("F-3: a cluster switch with an unreadable token NEVER leaves the old token published",
              KeychainStore.readToken() == nil,
              "mirror still \(KeychainStore.readToken() ?? "?")")

        // 3. F-3 (select path): a saved cluster WITHOUT any per-cluster
        //    token must not inherit the previous cluster's mirror either.
        let c = cluster("gamma", "host-c.test")
        KeychainStore.failWritesFor = []
        store.saveCluster(c, token: nil)  // deliberately token-less
        check("precondition: gamma published",
              suite?.string(forKey: AppGroup.hostKey) == "host-c.test")
        check("F-3: a token-less cluster leaves NO legacy mirror",
              KeychainStore.readToken() == nil,
              "mirror \(KeychainStore.readToken() ?? "nil")")

        // 4. Switch BACK to a cluster with a good token: the mirror updates
        //    (guards the else branch from over-deleting a good mirror).
        store.selectCluster(a.id)
        check("switch-back: the good cluster's token is republished",
              KeychainStore.readToken() == "TOKEN-A",
              "mirror \(KeychainStore.readToken() ?? "nil")")

        // 5b. Import corner (the fix must not bite its own user): a fresh
        //     multi-cluster install WITH a legacy token whose per-cluster
        //     copy FAILS. The legacy item is that cluster's ONLY token and
        //     pairs with its host — deleteToken here would destroy the
        //     operator's only secret on first launch.
        wipeSuite()
        KeychainStore.reset()
        KeychainStore.saveToken("TOKEN-LEGACY")
        suite?.set("host-legacy.test", forKey: AppGroup.hostKey)
        suite?.set("8788", forKey: AppGroup.portKey)
        KeychainStore.failAllPerClusterWrites = true
        let imported = SettingsStore()
        check("import-failure: the legacy token SURVIVES — it is this cluster's only home and its correct pair",
              KeychainStore.readToken() == "TOKEN-LEGACY",
              "mirror \(KeychainStore.readToken() ?? "nil")")
        check("import-failure: the legacy host stays published beside it",
              suite?.string(forKey: AppGroup.hostKey) == "host-legacy.test")

        // 5c. The exemption is cluster-scoped: a switch to a DIFFERENT
        //     tokenless cluster must not leave TOKEN-LEGACY published — the
        //     F-3 law still rules, and the extension surfaces fail honestly.
        let plain = cluster("plain", "host-plain.test")
        imported.saveCluster(plain, token: nil)
        check("import-failure exemption does NOT leak across clusters",
              KeychainStore.readToken() == nil,
              "mirror still \(KeychainStore.readToken() ?? "?")")

        // 6. F-3b: delete EVERY cluster — host/port clear, and the bearer
        //    secret must go too.
        let last = cluster("last", "host-last.test")
        store = freshStore()
        store.saveCluster(last, token: "TOKEN-LAST")
        check("re-baseline: mirror published",
              KeychainStore.readToken() == "TOKEN-LAST",
              "mirror \(KeychainStore.readToken() ?? "nil")")
        store.deleteCluster(last.id)
        check("F-3b: all clusters gone clears the published host",
              suite?.string(forKey: AppGroup.hostKey) == nil,
              "host \(suite?.string(forKey: AppGroup.hostKey) ?? "nil")")
        check("F-3b: all clusters gone deletes the legacy token mirror",
              KeychainStore.readToken() == nil,
              "mirror still \(KeychainStore.readToken() ?? "?")")

        wipeSuite()
        print("")
        if failures > 0 {
            print("cluster token-mirror law check: \(failures) FAIL")
            exit(1)
        }
        print("cluster token-mirror law check: all laws hold")
    }
}
