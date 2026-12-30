import Foundation
import Combine

/// Holds the operator's SAVED CLUSTERS: a named list of host/port/token sets,
/// exactly one of which is active (the cluster the app currently connects to).
///
/// The list itself lives in the shared App-Group `UserDefaults` (as JSON), the
/// active-cluster id in the same suite, and each cluster's token in the
/// Keychain (never UserDefaults/source) — see `KeychainStore`.
///
/// Why multiple clusters: an operator may keep a production cluster and a test
/// cluster, or want to demo the app against a colleague's cluster without
/// destroying their own settings. The active cluster's host/port/token are
/// mirrored into the legacy `hscc.host`/`hscc.port` keys and the legacy
/// `api-token` Keychain item so the widget / Live Activity / Siri intents
/// (which read those single keys) keep working against the ACTIVE cluster with
/// no changes to their code.
///
/// This is an `ObservableObject` so the root view and Settings can react to
/// changes as the operator edits. It is the single source of truth for the
/// cluster list; `HSCCClient` builds each request from the active cluster.
final class SettingsStore: ObservableObject {
    // MARK: - State

    /// Suite key: the cluster id whose token import could NOT copy out of the
    /// legacy `api-token` Keychain item. For that cluster the legacy item is
    /// its ONLY home — and it is the token that cluster pairs with — so
    /// `publishActiveCluster` must not read "no per-cluster token" as
    /// "someone else's stale mirror" and delete it (that was PR 1067 F-3's
    /// own fix; this key is what stops the fix destroying a fresh-import
    /// user's only token when the first Keychain write fails).
    private static let legacyTokenUnmigratedKey = "hscc.legacyTokenUnmigrated"

    /// Every saved cluster, in the order the operator sees them.
    @Published private(set) var clusters: [SavedCluster]
    /// Which cluster is currently active (the one the app connects to).
    @Published private(set) var activeClusterID: UUID?
    /// Non-nil when the most recent `saveCluster` could not write its token to
    /// the Keychain (e.g. the device blocked the write). Surfaced in Settings
    /// so a saved host/port is never mistaken for a saved CONNECTION — the
    /// token is what makes it usable. Cleared on the next successful write.
    @Published private(set) var tokenSaveFailure: String?
    /// True when the shared App-Group `UserDefaults` suite could not be
    /// opened, so `saveCluster` fell back to the app's own `.standard` defaults.
    /// The main app still reads that fallback (so it looks configured and
    /// works), but the widget / Live Activity / Siri intents read the shared
    /// suite directly with NO fallback (see `APIConfig`) and would see
    /// nothing. Surfaced so a broken App Group never silently strands the
    /// extended surfaces while the app reports success.
    @Published private(set) var appGroupUnavailable: Bool

    /// True when THIS BUILD cannot name its App Group: the `HSCCAppGroup`
    /// Info.plist key is missing, empty or unexpanded, so
    /// `AppGroup.suiteName` silently derives a group from this target's own
    /// bundle id. Every app-side writer to the shared suite — clusters and
    /// connection settings here, `WidgetSettingsStore`'s pause/cadence/scope
    /// writes, `AppThemeSelection.save`, the snapshot stores — then lands in
    /// a group NO extension's plist names (t_139168ce).
    ///
    /// This is a build defect, not a provisioning one, and
    /// `appGroupUnavailable` cannot catch it: `containerURL` checks a
    /// group NAME, and a derived group can still resolve a container —
    /// the wrong one. `appGroupUnavailable` has a real remedy (reinstall);
    /// this one is baked into the artifact, so the copy never promises
    /// otherwise. Surfaced once, app-wide, rather than per-pane: the
    /// condition is a launch-time plist fact every writer shares, so a
    /// row per pane would repeat identical copy without new information.
    /// `shared_store_check.sh` 3b holds the published + rendered pair.
    @Published private(set) var appGroupUnconfigured: Bool

    /// The one copy for both render sites (`ConnectionBanner` and the
    /// Settings diagnostics section — same pattern as the two
    /// `appGroupUnavailable` strings). Owned by the state it describes.
    static let appGroupUnconfiguredNotice = "This build can't name its App Group, so nothing saved here can reach the widgets, Live Activities, or Siri. Reinstall from a correct build."

    /// The same pair for the OTHER failure, and the reason it is a constant
    /// rather than a string in one view: macOS renders it too
    /// (`macos-app/Sources/HSCCMac/MacSettingsView.swift`), and 1.5.1 shipped
    /// this state published-but-never-rendered on that platform — the one
    /// host where the failure was actually live.
    static let appGroupUnavailableNotice = "HSCC can't open its App Group on this Mac, so nothing saved here can reach the desktop widgets. Reinstall the app from the release; if it persists, the installed copy's entitlements do not match its provisioning."

    /// The shared suite the extensions read from too.
    ///
    /// STATIC on purpose: `init()` reads it to seed the stored properties, and a
    /// computed *instance* property would touch `self` before `clusters` are
    /// initialized — which Swift rejects. It depends on no instance state, so
    /// static is also the honest signature.
    private static var suite: UserDefaults {
        UserDefaults(suiteName: AppGroup.suiteName) ?? .standard
    }

    // MARK: - Lifecycle

    init() {
        let defaults = Self.suite

        // Detect a silent App-Group fallback BEFORE seeding state, so the flag
        // is set on the very first launch even when nothing is saved yet. A
        // missing suite means the app is about to write to its own `.standard`
        // defaults while the extensions read the (absent) shared suite.
        // `SharedStore.containerAvailable` is the canonical check (it wraps
        // `containerURL(forSecurityApplicationGroupIdentifier:)`, which returns
        // nil on a REAL device when the App-Group entitlement is absent / the
        // container isn't provisioned). (Note: on macOS it always returns a URL
        // even for an unregistered group, so this flag cannot be exercised
        // headlessly here — it is a device-only signal; the headless harness
        // instead proves the identity/save logic.)
        // Both halves of "this process cannot reach the shared suite", asked
        // about the SAME conditions the fallback below depends on
        // (t_b53d1281): a container that does not exist (real device, no
        // entitlement — the iOS case), or a suite handle that comes back nil
        // even though macOS handed out a path for the name (the 1.5.1 macOS
        // case, which this flag missed completely while `Self.suite` silently
        // switched to `.standard`).
        appGroupUnavailable = !(SharedStore.containerAvailable && SharedStore.suiteOpens)
        // The OTHER App Group failure (t_139168ce): the group this target
        // NAMES. A missing/empty/unexpanded HSCCAppGroup key means every
        // suite write below silently targets a bundle-id-derived group the
        // extensions never read. Static per launch, but published (and
        // gate-asserted) exactly like the flag above so no render site has
        // to re-derive the plist condition.
        appGroupUnconfigured = AppGroup.configuredSuiteName == nil

        // Decode the saved cluster list, tolerating a corrupt/missing value.
        if let raw = defaults.data(forKey: AppGroup.clustersKey),
           let decoded = try? JSONDecoder().decode([SavedCluster].self, from: raw) {
            self.clusters = decoded
        } else {
            self.clusters = []
        }

        // Resolve the active cluster: the saved id if it still exists,
        // otherwise the first cluster.
        if let idStr = defaults.string(forKey: AppGroup.activeClusterIDKey),
           let id = UUID(uuidString: idStr),
           clusters.contains(where: { $0.id == id }) {
            self.activeClusterID = id
        } else {
            self.activeClusterID = clusters.first?.id
        }

        // MIGRATION: fresh install of the multi-cluster build, but a legacy
        // single-cluster config exists. Import it so the operator's existing
        // settings are never lost.
        if clusters.isEmpty {
            let legacyHost = defaults.string(forKey: AppGroup.hostKey) ?? ""
            if !legacyHost.trimmingCharacters(in: .whitespaces).isEmpty {
                let legacyPort = Int(defaults.string(forKey: AppGroup.portKey) ?? "8788") ?? 8788
                let legacyToken = KeychainStore.readToken()
                var imported = SavedCluster(name: legacyHost, host: legacyHost, port: legacyPort)
                if legacyToken != nil {
                    imported.lastTestSuccess = true
                    imported.lastConnected = Date()
                }
                clusters = [imported]
                activeClusterID = imported.id
                // Copy the legacy token into the new cluster's own account.
                if let t = legacyToken {
                    KeychainStore.saveToken(t, forCluster: imported.id)
                    // Read-back: if the copy FAILED, the legacy item is this
                    // cluster's only token home — and it is exactly the token
                    // this cluster pairs with. Mark it so
                    // `publishActiveCluster` leaves that pair intact instead
                    // of deleting the user's only token (F-3's else-branch
                    // would otherwise destroy it on this build's first
                    // launch, Keychain hiccup or no hiccup).
                    if KeychainStore.readToken(forCluster: imported.id) != t {
                        defaults.set(imported.id.uuidString,
                                     forKey: Self.legacyTokenUnmigratedKey)
                    }
                }
                persistClusters()
            }
        }

        // Publish the active cluster to the legacy keys so the extensions and
        // intents see it from the very first launch.
        publishActiveCluster()
    }

    // MARK: - Active-cluster access

    /// The currently active cluster, or nil when none is configured.
    var activeCluster: SavedCluster? {
        guard let id = activeClusterID else { return nil }
        return clusters.first(where: { $0.id == id })
    }

    // Active-cluster proxy accessors. Kept with the original signatures so the
    // existing views/intents build unchanged — they read the ACTIVE cluster.

    var host: String { activeCluster?.host ?? "" }

    /// Extra addresses for the active cluster, in operator order. Same port
    /// and token as the primary — mirrors `SavedCluster.fallbackHosts`.
    var fallbackHosts: [String] { activeCluster?.fallbackHosts ?? [] }

    /// The full try-order the app's clients use: primary → fallbacks.
    var hosts: [String] { activeCluster?.hosts ?? [] }

    var port: String { activeCluster.map { String($0.port) } ?? "" }

    var token: String? {
        guard let c = activeCluster else { return nil }
        return KeychainStore.readToken(forCluster: c.id)
    }

    var hasToken: Bool { token != nil }

    /// A value that changes whenever the ACTIVE cluster's host, port, or token
    /// change. Used by the root connection banner to know when to re-probe.
    ///
    /// `isConfigured` alone is not enough: it stays `true` when an
    /// already-configured cluster's token is swapped for a wrong one (or its
    /// host changed to an unreachable address), so a banner keyed only on
    /// `isConfigured` would keep showing the last successful ping — a stale
    /// green check while the stored config is unusable. A fingerprint of
    /// the actual host/port/token catches every edit. The token is reduced to a
    /// presence/hash marker here, never the raw secret.
    var connectionIdentity: String {
        "\(host)|\(fallbackHosts.joined(separator: ","))|\(port)|\((token ?? "<none>").hashValue)"
    }

    /// True when the app is configured to be useful against the active cluster
    /// (a host and a token are both set).
    var isConfigured: Bool {
        activeCluster != nil && hasToken
    }

    /// Re-read the Keychain token presence so SwiftUI re-evaluates `hasToken` /
    /// `isConfigured` after a write from elsewhere. `hasToken` is computed, so
    /// this just nudges the object to re-publish.
    func refreshTokenPresence() {
        objectWillChange.send()
    }

    // MARK: - Mutation

    /// Upsert a cluster and store its token.
    ///
    /// A brand-new cluster (id not already saved) becomes the active cluster —
    /// connecting to it immediately after adding is the expected flow. Editing
    /// an existing cluster keeps its place and, if it was active, re-publishes
    /// the (possibly changed) host/port/token to the legacy keys.
    ///
    /// - Parameters:
    ///   - cluster: the full cluster to save (id stable across edits).
    ///   - token: the token to store for this cluster. nil/empty deletes it.
    func saveCluster(_ cluster: SavedCluster, token: String?) {
        KeychainStore.saveToken(token, forCluster: cluster.id)
        // The Keychain write reports a failure through `lastError` (it cannot
        // throw). Surface it here so the operator is told when a saved host/port
        // did NOT come with a usable token — otherwise the UI would look saved
        // while the app reads back as "not configured".
        if let token, !token.isEmpty, let status = KeychainStore.lastError {
            tokenSaveFailure = "The token could not be saved (Keychain OSStatus \(status)). Host and port were saved, but the token was not — the connection will not work."
        } else {
            tokenSaveFailure = nil
        }
        if let idx = clusters.firstIndex(where: { $0.id == cluster.id }) {
            clusters[idx] = cluster
        } else {
            clusters.append(cluster)
            // A brand-new cluster becomes active — connecting to it immediately
            // is the expected flow. That is a real cluster switch, so drop the
            // previous cluster's cached data too.
            let switched = activeClusterID != cluster.id
            activeClusterID = cluster.id
            persistClusters()
            publishActiveCluster()
            if switched { resetCachedStateOnSwitch() }
            return
        }
        persistClusters()
        publishActiveCluster()
    }

    /// Make a saved cluster the active one and publish it to the legacy keys.
    func selectCluster(_ id: UUID) {
        guard clusters.contains(where: { $0.id == id }) else { return }
        if activeClusterID == id {
            publishActiveCluster()
            return
        }
        activeClusterID = id
        persistClusters()
        publishActiveCluster()
        // A DIFFERENT cluster is now active: drop the old cluster's cached
        // data so nothing from a previous cluster is ever served (offline
        // fallback, stale banner, last-known state) under this cluster's name.
        resetCachedStateOnSwitch()
    }

    /// Delete a saved cluster and its Keychain token. If it was active, the
    /// first remaining cluster (if any) becomes active.
    func deleteCluster(_ id: UUID) {
        guard clusters.contains(where: { $0.id == id }) else { return }
        KeychainStore.deleteToken(forCluster: id)
        if legacyTokenUnmigratedID() == id {
            // The cluster that owned the unmigrated legacy token is gone;
            // nothing may claim that exemption anymore.
            Self.suite.removeObject(forKey: Self.legacyTokenUnmigratedKey)
        }
        clusters.removeAll { $0.id == id }
        let switched = activeClusterID == id
        if switched {
            activeClusterID = clusters.first?.id
        }
        persistClusters()
        publishActiveCluster()
        if switched { resetCachedStateOnSwitch() }
    }

    /// Record the outcome of a connection test / use for a cluster — drives the
    /// health dot and the "last connected" timestamp. No effect on the legacy
    /// keys (health/last are not part of them).
    func recordTestResult(for id: UUID, success: Bool, connectedAt: Date = Date()) {
        guard let idx = clusters.firstIndex(where: { $0.id == id }) else { return }
        var c = clusters[idx]
        c.lastTestSuccess = success
        if success { c.lastConnected = connectedAt }
        clusters[idx] = c
        persistClusters()
    }

    // MARK: - Persistence

    private func persistClusters() {
        let defaults = Self.suite
        if let data = try? JSONEncoder().encode(clusters) {
            defaults.set(data, forKey: AppGroup.clustersKey)
        }
        if let id = activeClusterID {
            defaults.set(id.uuidString, forKey: AppGroup.activeClusterIDKey)
        } else {
            defaults.removeObject(forKey: AppGroup.activeClusterIDKey)
        }
    }

    /// Mirror the active cluster's host/port/token into the LEGACY single-value
    /// keys that the extensions / intents / `APIConfig` read. When there is no
    /// active cluster, clear the legacy host/port so nothing keeps pointing at
    /// a dead cluster — and delete the legacy token with them, so a bearer
    /// secret never outlives every cluster behind it (PR 1067 F-3b).
    private func publishActiveCluster() {
        let d = Self.suite
        guard let c = activeCluster else {
            d.removeObject(forKey: AppGroup.hostKey)
            d.removeObject(forKey: AppGroup.portKey)
            d.removeObject(forKey: AppGroup.fallbackHostsKey)
            d.removeObject(forKey: AppGroup.lastWorkingHostKey)
            KeychainStore.deleteToken()
            return
        }
        d.set(c.host, forKey: AppGroup.hostKey)
        d.set(String(c.port), forKey: AppGroup.portKey)
        // Mirror the FULL ordered list next to hscc.host. The primary stays
        // hscc.host for every older reader; extensions use this list to try
        // the fallbacks when the primary's transport fails.
        d.set(c.hosts, forKey: AppGroup.fallbackHostsKey)
        // Mirror the active cluster's token into the legacy item the
        // extensions/intents read. The mirror must be the PAIR the extensions
        // actually sign with: publishing host B while the item still holds
        // token A makes every widget / Live Activity / menu-bar read 401
        // against B with a perfectly good TOKEN-B stored per-cluster
        // (PR 1067 F-3). A missing/unreadable per-cluster token therefore
        // DELETES the mirror — an extension with no token fails honestly
        // ("check your token" on a cluster that genuinely has none
        // reachable), never cross-cluster with a stale secret.
        if let t = KeychainStore.readToken(forCluster: c.id) {
            KeychainStore.saveToken(t)
            // A per-cluster token now exists for this cluster: any
            // unmigrated-import marker for it is stale — the canonical
            // copy succeeded (or the operator re-entered the token).
            if legacyTokenUnmigratedID() == c.id {
                d.removeObject(forKey: Self.legacyTokenUnmigratedKey)
            }
        } else if legacyTokenUnmigratedID() != c.id {
            KeychainStore.deleteToken()
        }
    }

    /// The cluster whose import could not copy its token out of the legacy
    /// Keychain item (nil once a per-cluster copy exists for it).
    private func legacyTokenUnmigratedID() -> UUID? {
        guard let raw = Self.suite.string(forKey: Self.legacyTokenUnmigratedKey) else {
            return nil
        }
        return UUID(uuidString: raw)
    }

    /// The ACTIVE cluster changed to a different one. Drop the last-known read
    /// cache from the previous cluster so `Offline.load` never serves one
    /// cluster's data under another cluster's name — that is worse than showing
    /// nothing. This is the persistence-layer half of the "switch fully resets
    /// cached state" contract; the view layer (ContentView) separately
    /// discards in-session `@State` by re-keying its content on
    /// `activeClusterID`.
    private func resetCachedStateOnSwitch() {
        StateCache.clear()
    }
}
