import Foundation
import Security

// ---------------------------------------------------------------------------
// The App Group container + the typed stores every HSCC target shares.
//
// PIVOT (2026-11-17): `ios-app/` is now a widget + Live Activity client. The
// app keeps only connection settings and a small widget/Live Activity config
// screen; the widget and the Live Activity extensions read everything about
// that configuration through THIS file. `SharedModels.swift` beside it is for
// the Codable wire payloads only: anything that is STORED belongs here,
// anything that is DECODED belongs there.
//
// Compiled into ALL four targets (HSCC, HSCCWidgets, HSCCLiveActivity,
// HSCCLiveActivityMonitor) through each target's `sources:` list in
// project.yml. It imports Foundation + Security only — no
// SwiftUI, no app-only code — so an extension can compile it on its own.
//
// THE CONTRACT (binding on every surface that touches the group):
//
//   1. ONE IDENTIFIER. `AppGroup.suiteName` is the only App Group reader in
//      Swift source. It comes from the `HSCCAppGroup` Info.plist key, which
//      project.yml derives ONCE from `HSCC_BUNDLE_PREFIX`; the four iOS
//      entitlements and the macOS entitlement name the same build setting.
//      `scripts/shared_store_check.sh` guards the discipline around it.
//
//   2. NO SECRETS IN THE STORE. Nothing credential-bearing is ever written to
//      the suite. The bearer token lives in the app's own secure storage (the
//      keychain, written by `KeychainStore`) and is only ever REFERENCED from
//      here — by `AppGroup.keychainService` + `AppGroup.keychainAccount`
//      (per-cluster items are `api-token.<uuid>`). `KeychainShared.readToken()`
//      and `APIConfig.load()` resolve that reference per request and never copy
//      the token into the group. A key added to `AppGroup` must hold a fact,
//      never a credential.
//
//   3. EXTENSIONS NEVER FALL BACK. The app may fall back to `.standard` so it
//      keeps working when the container is missing, but it must then surface
//      that (`SettingsStore.appGroupUnavailable`). An extension reads the
//      shared suite with NO fallback and accepts `nil`: a widget that cannot
//      open the group says "not configured", it never silently reads the app's
//      private defaults.
//
//   4. PERSIST THE PROJECTION, NEVER THE RESPONSE. The typed structs below are
//      the storage shape. No raw server body, no absolute paths, no node
//      addresses — ios-app/docs/WIDGET_DATA_CONTRACT.md section 7 is the
//      binding exclusion list.
//
//   5. WRITES ARE THE APP'S, READS ARE EVERYONE'S. Only the app's config screen
//      calls the save paths; the widget and both Live Activities only read and
//      render what is there.
// ---------------------------------------------------------------------------

/// The App Group container and the shared read/write discipline.
enum SharedStore {
    /// The App Group identifier every target shares. Delegates to
    /// `AppGroup.suiteName`, the one runtime reader of the Info.plist value.
    static let appGroupID = AppGroup.suiteName

    /// The shared suite, or nil when the App Group is unavailable.
    ///
    /// Deliberately NOT `?? .standard`: a caller that cannot open the group has
    /// to see `nil` and behave honestly. The app's own `SettingsStore` is the
    /// one place allowed to fall back, and it publishes `appGroupUnavailable`
    /// when it does — `shared_store_check.sh` enforces both halves.
    static var suite: UserDefaults? { UserDefaults(suiteName: appGroupID) }

    /// True when the App Group container is actually provisioned here.
    ///
    /// `UserDefaults(suiteName:)` hands back an object even for a group that was
    /// never provisioned, so this — not a nil check — is the honest signal.
    /// Device-only in practice: macOS auto-creates group containers, which is
    /// why no compile-time gate can assert it and the app shows a banner
    /// instead (see `shared_store_check.sh` for the full history).
    static var containerAvailable: Bool {
        FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: appGroupID) != nil
    }

    /// Whether a `UserDefaults` handle for THIS build's group can be opened.
    ///
    /// The honest PAIR of the app's one permitted fallback: that fallback
    /// fires on a NIL handle, so the flag reporting it has to be asked about
    /// the same condition and not about a neighbouring one.
    ///
    /// `containerAvailable` alone could not have caught the apps-1.5.1 macOS
    /// defect: an entitled-but-unauthorized iOS-style name resolves a
    /// container URL there — macOS hands back a path for a group it will not
    /// grant — while the suite handle still came back nil, which is exactly
    /// when `SettingsStore` began writing to `.standard`. Two conditions, two
    /// signals; the flag needs both.
    static var suiteOpens: Bool { UserDefaults(suiteName: appGroupID) != nil }
}

// ---------------------------------------------------------------------------
// Connection settings (App Group UserDefaults + shared keychain reference)
// ---------------------------------------------------------------------------

/// A saved cluster the operator can connect to: a named host/port/token set.
///
/// The app holds a LIST of these (SettingsStore) so an operator can keep
/// several clusters around — a test cluster, a colleague's cluster, their own
/// production one — and switch between them without destroying settings.
///
/// The bearer token is NOT stored here (never in UserDefaults/source): it lives
/// in the Keychain, one item per cluster, keyed by `id` (see KeychainStore).
/// This struct only carries the non-secret connection facts + connection
/// history used by the settings UI and the cluster picker.
struct SavedCluster: Identifiable, Codable, Equatable {
    var id: UUID
    /// Human-friendly name the operator picks ("Production", "Test DGX", …).
    var name: String
    /// Primary hostname or IP (tailnet name, e.g. `dgx-tailscale`). Never a
    /// default. Kept as the FIRST address for compatibility with every older
    /// reader (`hscc.host`, the settings form's Host field).
    var host: String
    /// Extra addresses for the SAME daemon, tried in order after `host` when a
    /// transport attempt fails (automatic failover). Same port and token.
    ///
    /// Optional-by-absence on decode: saved data written before this field
    /// existed has no key, and must keep decoding as an empty list rather than
    /// failing (no data loss, no migration prompt). The explicit `init(from:)`
    /// below is what gives the absent key its `[]` default — a synthesized
    /// decoder would throw `keyNotFound` instead.
    var fallbackHosts: [String]
    /// The HSCC API port (8778 usually; default 8788). Shared by every address.
    var port: Int
    /// When the cluster last answered a ping successfully. nil = never.
    var lastConnected: Date?
    /// Result of the last connection test. nil = never tested; true/false =
    /// the ping outcome (drives the health dot). A successful *use* of the
    /// cluster also sets this to true.
    var lastTestSuccess: Bool?

    init(id: UUID = UUID(), name: String, host: String, fallbackHosts: [String] = [],
         port: Int, lastConnected: Date? = nil, lastTestSuccess: Bool? = nil) {
        self.id = id
        self.name = name
        self.host = host
        self.fallbackHosts = fallbackHosts
        self.port = port
        self.lastConnected = lastConnected
        self.lastTestSuccess = lastTestSuccess
    }

    private enum CodingKeys: String, CodingKey {
        case id, name, host, fallbackHosts, port, lastConnected, lastTestSuccess
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(UUID.self, forKey: .id)
        name = try c.decode(String.self, forKey: .name)
        host = try c.decode(String.self, forKey: .host)
        // The whole backward-compatibility promise: old saved blobs have no
        // `fallbackHosts` key, so this is [] and the cluster keeps working with
        // its one address exactly as before.
        fallbackHosts = try c.decodeIfPresent([String].self, forKey: .fallbackHosts) ?? []
        port = try c.decode(Int.self, forKey: .port)
        lastConnected = try c.decodeIfPresent(Date.self, forKey: .lastConnected)
        lastTestSuccess = try c.decodeIfPresent(Bool.self, forKey: .lastTestSuccess)
    }

    /// The full ordered address list: primary first, then the fallbacks, with
    /// blanks and duplicates folded away. This is the shape mirrored to the
    /// App Group and exposed by `APIConfig`; the last-working reordering is
    /// `HostFailover.orderedHosts`'s job at request time.
    var hosts: [String] {
        HostFailover.orderedHosts(primary: host, fallbacks: fallbackHosts)
    }

    /// The connection health derived from `lastTestSuccess` — the color shown
    /// as the health dot in the cluster list and picker.
    var health: ClusterHealth {
        guard let s = lastTestSuccess else { return .unknown }
        return s ? .ok : .failed
    }
}

/// The health of a saved cluster — drives the colored dot in the list/picker.
enum ClusterHealth {
    case unknown   /// never tested (gray)
    case ok        /// last test / use succeeded (green)
    case failed    /// last test failed (red)
}

/// The App Group that the app and all extensions share for preferences +
/// Keychain access, so the widget and Live Activity see the operator's
/// connection settings and last-known cluster state.
enum AppGroup {
    /// The shared UserDefaults suite / Keychain access group identifier.
    ///
    /// ONE runtime reader: the `HSCCAppGroup` key Xcode expands into every
    /// target's Info.plist from project.yml's `HSCC_APP_GROUP`, itself derived
    /// from `HSCC_BUNDLE_PREFIX`. Nothing in Swift names the group.
    ///
    /// The fallback exists for the headless swiftc harnesses (`scripts/*.sh`)
    /// that compile this file as a bare executable with no Info.plist. An app
    /// or extension always has the key; a bare harness has no bundle id either,
    /// so it keeps the historical default group the gates have always used.
    ///
    /// A shipped UI that writes shared state must NOT rely on the fallback:
    /// a build whose `HSCCAppGroup` key is missing, empty or unexpanded
    /// derives its fallback group from its OWN bundle id, and the targets have
    /// different bundle ids — so the writer and the readers land in different
    /// groups with no error anywhere. Those surfaces gate on
    /// `configuredSuiteName == nil` and show an error instead of writing.
    static var configuredSuiteName: String? {
        suiteNameForInfoKey("HSCCAppGroup")
    }

    /// The container an OLDER build of this target used, when the release
    /// configures one (macOS only — see `HSCCLegacyAppGroup` in
    /// macos-app/project.yml). nil on iOS, where the group never moved.
    static var legacyConfiguredSuiteName: String? {
        suiteNameForInfoKey("HSCCLegacyAppGroup")
    }

    /// The shared rule for both plist keys: a name must be present, non-empty,
    /// expanded, and — for the team-prefixed macOS form — carry an actual
    /// team. An unset `DEVELOPMENT_TEAM` expands to the empty string, which
    /// would otherwise hand back `.com.hscc.mac`: a name as silently wrong as
    /// the missing-key case this guard was written for.
    private static func suiteNameForInfoKey(_ key: String) -> String? {
        guard let configured = Bundle.main.object(forInfoDictionaryKey: key) as? String,
              !configured.isEmpty,
              !configured.hasPrefix("$("),
              !configured.hasPrefix(".") else {
            return nil
        }
        return configured
    }

    static var suiteName: String {
        configuredSuiteName ?? "group." + (Bundle.main.bundleIdentifier ?? "com.hscc.ios")
    }
    /// Keychain item identity (service/account) shared by app + extensions.
    static let keychainService = "com.hscc.ios"
    /// The legacy "current" token account. This holds the ACTIVE cluster's
    /// token so the extensions/intents (which read this single item) always see
    /// the cluster the operator is connected to. Per-cluster tokens live under
    /// the derived account `api-token.<uuid>` (see KeychainStore).
    static let keychainAccount = "api-token"
    // Preference keys stored in the shared suite.
    static let hostKey = "hscc.host"
    static let portKey = "hscc.port"
    /// The ACTIVE cluster's full ordered address list (primary first), mirrored
    /// next to `hscc.host` so every extension sees every address. `hscc.host`
    /// stays the primary for older readers.
    static let fallbackHostsKey = "hscc.fallbackHosts"
    /// The address that most recently answered ANY HTTP response, so widgets
    /// and the next app request start with the link that actually works.
    static let lastWorkingHostKey = "hscc.lastWorkingHost"
    // Multi-cluster list + which cluster is currently active.
    static let clustersKey = "hscc.clusters"
    static let activeClusterIDKey = "hscc.activeClusterID"
    // Last-known cluster snapshot keys (see SnapshotStore below).
    static let snapStateKey = "hscc.snap.state"
    static let snapModelCountKey = "hscc.snap.model_count"
    static let snapIdleMinutesKey = "hscc.snap.idle_minutes"
    static let snapNodes = "hscc.snap.nodes"
    static let snapTimestampKey = "hscc.snap.timestamp"
    static let snapErrorKey = "hscc.snap.error"
    // Last-known board work counts (see ClusterWidget fetch): cards running,
    // card queue depth, and blocked cards (the failure indicator). Persisted so
    // an unreachable window can still show the last-known work with its age.
    static let snapRunningKey = "hscc.snap.running"
    static let snapQueueKey = "hscc.snap.queue"
    static let snapBlockedKey = "hscc.snap.blocked"
    // Widgets & Live Activities shared settings (t_dea36c48): one JSON blob
    // keyed by surface kind, read by every widget / Live Activity extension.
    static let widgetSettingsKey = "hscc.widgetSettings"
    // The five-theme redesign (A1): the operator's chosen theme, stored as its
    // `AppTheme.rawValue` string. A1 landed the key and the enum so both sides
    // agree on one name and one default; B1's Appearance picker is the first
    // writer (via `AppThemeSelection` below). The surfaces it will drive are
    // still separate cards — nothing renders from this key yet.
    static let themeKey = "hscc.theme"

    /// The marker `LegacyFactsMigration` writes into the NEW group once it has
    /// looked. Deliberately not in `migratableKeys`: it is bookkeeping, not a
    /// fact, and a key the extensions read is a key someone must define.
    static let legacyMigratedKey = "hscc.legacyFactsImported"

    /// Every key the first-launch import may copy
    /// (`LegacyFactsMigration.migrate`). An explicit list, in one place, built
    /// from the constants above rather than transcribed — a key that joins the
    /// store later is a one-line addition here, and
    /// `macos-app/scripts/legacy_facts_check.sh` fails the day a stored key
    /// is missing from it.
    static let migratableKeys: [String] = [
        hostKey, portKey, fallbackHostsKey, lastWorkingHostKey,
        clustersKey, activeClusterIDKey,
        snapStateKey, snapModelCountKey, snapIdleMinutesKey, snapNodes,
        snapTimestampKey, snapErrorKey, snapRunningKey, snapQueueKey, snapBlockedKey,
        widgetSettingsKey, themeKey,
    ]
}

// ---------------------------------------------------------------------------
// First-launch import of facts an OLDER build stored somewhere else
// ---------------------------------------------------------------------------
//
// Why this exists at all (apps 1.5.1 → 1.5.2, card t_b53d1281): moving macOS
// from the iOS-style container to the team-prefixed one relocates the ONLY
// place the desktop extension can read, so an upgrading operator's saved
// cluster would otherwise read as "not configured" in both the widgets AND
// the menu-bar app.
//
// The two places 1.5.1 data can actually be, tried in this order:
//
//   1. the container named by `HSCCLegacyAppGroup` — readable only on a Mac
//      where that container was really granted (it was NOT on the fleet's,
//      which is the defect this card fixes);
//   2. the app's own `.standard` defaults, which is where 1.5.1's ONE
//      permitted fallback put every value when the group handle was nil.
//
// Writes go only to the new group (contract rule 5: writes are the app's);
// neither legacy location is written to, and the whole pass runs once.
enum LegacyFactsMigration {
    /// What one pass did. Returned, not logged-and-forgotten: the caller can
    /// surface it, and a headless gate can assert it.
    struct Outcome: Equatable {
        /// False when the marker was already there — nothing was read or written.
        var ran: Bool
        /// The keys that got a value, in `AppGroup.migratableKeys` order.
        var copiedKeys: [String]
        /// One entry per copied key: which legacy source answered it.
        var sources: [String]
    }

    /// Copy every key the older build had into `target`, first source wins.
    ///
    /// PARAMETER-DRIVEN on purpose. `UserDefaults(suiteName:)` hands back a
    /// SHARED handle per suite name, so a gate that passed the same name twice
    /// would "prove" the copy by reading the same object twice — the two names
    /// must differ for the assertion to mean anything, and a caller-supplied
    /// list is what lets a gate name them at all.
    @discardableResult
    static func migrate(target: UserDefaults,
                        legacy: [(name: String, defaults: UserDefaults)],
                        keys: [String] = AppGroup.migratableKeys,
                        markerKey: String = AppGroup.legacyMigratedKey) -> Outcome {
        guard !target.bool(forKey: markerKey) else {
            return Outcome(ran: false, copiedKeys: [], sources: [])
        }
        var copied: [String] = []
        var sources: [String] = []
        for key in keys {
            for source in legacy {
                guard let value = source.defaults.object(forKey: key) else { continue }
                target.set(value, forKey: key)
                copied.append(key)
                sources.append(source.name)
                break
            }
        }
        // Set even when nothing was found: a second scan on every launch, for a
        // location that will never gain data, is a bug waiting for a future key.
        target.set(true, forKey: markerKey)
        if !copied.isEmpty {
            NSLog("HSCC: imported %d pre-team-prefix fact(s) into the App Group (%@): %@",
                  copied.count,
                  Set(sources).sorted().joined(separator: "+"),
                  copied.joined(separator: ","))
        }
        return Outcome(ran: true, copiedKeys: copied, sources: sources)
    }

    /// The app-side entry point: the new group, the legacy container where the
    /// release names one, then the app's own defaults.
    ///
    /// Runs once, at launch, BEFORE any store reads the suite. No-op when the
    /// build names no legacy group (every iOS target, and any bare harness),
    /// so an iOS build never pulls its `.standard` defaults into the group.
    @discardableResult
    static func runAtLaunch() -> Outcome {
        // No fallback here, deliberately: with no group handle there is
        // nothing to import INTO, and inventing one from `.standard` would
        // read like a success while the extensions still see nothing. The
        // missing handle is what `appGroupUnavailable` reports, not this.
        guard let suite = UserDefaults(suiteName: AppGroup.suiteName) else {
            return Outcome(ran: false, copiedKeys: [], sources: [])
        }
        var legacy: [(name: String, defaults: UserDefaults)] = []
        if let legacyName = AppGroup.legacyConfiguredSuiteName,
           let old = UserDefaults(suiteName: legacyName) {
            legacy.append((name: "group", defaults: old))
            legacy.append((name: "standard", defaults: .standard))
        }
        return migrate(target: suite, legacy: legacy)
    }
}

// ---------------------------------------------------------------------------
// Theme selection (A1: the five-theme redesign)
// ---------------------------------------------------------------------------
//
// WHICH theme the operator picked. Deliberately Foundation-only, like the rest
// of this file: the persisted form is just the `rawValue` string under
// `AppGroup.themeKey`, so a widget extension, a Live Activity or the macOS
// target can name a theme without importing anything UI-side.
//
// The colours, radius and font that a case means are its design tokens, and
// they live with every other design token — `Theme.Tokens` in
// Sources/HSCC/Views/Theme.swift — because check_theme.sh allows raw colour in
// exactly one file. Splitting the two keeps "which theme" persistable and
// "what it looks like" in one gated place.
//
// Cases are in ramp order (four dark themes, then the light one last), which is
// also the order a picker renders, since it iterates `allCases`.
enum AppTheme: String, Codable, CaseIterable {
    /// Pure black + the icon's orange. The shipped look today, so also the
    /// default: a device that never opens a picker must not change appearance.
    case ember
    /// Frosted dark glass over a blue-grey gradient, iOS-system blue accent.
    case graphite
    /// Deep navy over a violet-tinted radial, violet accent.
    case midnight
    /// Green-phosphor CRT, tight corners, monospaced type throughout.
    case phosphor
    /// Warm off-white paper. The only LIGHT theme, so `isLight` is true only
    /// here; the other four keep the app's dark-only behaviour.
    case paper

    /// The theme for "nothing stored yet" — and the one the app ships with.
    static let defaultValue: AppTheme = .ember

    /// The label every picker row and selection caption shows. A plain
    /// `rawValue.capitalized` would render "Graphite", but the design name of
    /// that theme is "Graphite glass", so the names live here instead of being
    /// derived. Deliberately EXHAUSTIVE with no `default:` — a sixth case must
    /// fail to compile until its display name is written, so no theme can ship
    /// a fallback label.
    var displayName: String {
        switch self {
        case .ember:     return "Ember"
        case .graphite:  return "Graphite glass"
        case .midnight:  return "Midnight"
        case .phosphor:  return "Phosphor"
        case .paper:     return "Paper"
        }
    }

    /// Whether this theme wants a LIGHT interface. Paper is the only one; the
    /// other four are dark, matching the app's dark-only stance today. A
    /// surface applies this as `.preferredColorScheme(isLight ? .light : .dark)`
    /// — one boolean owns the rule, so a new theme cannot silently forget it.
    var isLight: Bool {
        self == .paper
    }
}

// ---------------------------------------------------------------------------
// Theme selection storage (B1: the Appearance picker writes, wave B reads)
// ---------------------------------------------------------------------------
//
// The two calls every process uses for `AppGroup.themeKey`, so the read rule
// (absent or unknown string = the shipped default) lives once and an unset
// device renders exactly today's look with no nil-handling at each call site.
// Same Foundation-only shape as `remember()` / `lastWorkingHost()` below:
// a widget can read this moments after the app wrote it, so a write flushes
// the suite before returning.
enum AppThemeSelection {
    /// The selection as a read a call site can name inline — the wave-B
    /// surfaces write `Theme.tokens(for: AppThemeSelection.selected)`.
    /// Deliberately not SwiftUI: a widget extension resolves the same
    /// property, so it stays Foundation-only like everything here.
    static var selected: AppTheme { current() }

    /// The operator's chosen theme. Unset — or a stored string no case knows
    /// (a future case rolled back onto an older build) — reads
    /// `AppTheme.defaultValue`, never nil.
    static func current() -> AppTheme {
        let raw = UserDefaults(suiteName: AppGroup.suiteName)?
            .string(forKey: AppGroup.themeKey)
        guard let raw, let theme = AppTheme(rawValue: raw) else {
            return AppTheme.defaultValue
        }
        return theme
    }

    /// Persist the choice for every process that reads the App Group.
    static func save(_ theme: AppTheme) {
        let defaults = UserDefaults(suiteName: AppGroup.suiteName)
        defaults?.set(theme.rawValue, forKey: AppGroup.themeKey)
        defaults?.synchronize()
    }
}

// ---------------------------------------------------------------------------
// Automatic host failover — the ONE try-order every client shares
// ---------------------------------------------------------------------------
//
// A saved cluster may be reachable over several addresses (LAN IP, tailnet
// name, …). Every client walks the SAME ordered list through this helper:
// HSCCClient (app / intents / Live Activity drivers) and WidgetDataClient
// (widgets and the app-side widget drivers) both call `HostFailover.run`.
//
// The rules, in one place so they cannot drift:
//   * Start with the address that last answered (App Group), then the primary,
//     then the remaining fallbacks in their saved order.
//   * Fail over when the transport failed (timeout, cannot connect, DNS,
//     TLS/connection lost) AND when an address answered a route it cannot serve
//     (404) or a server error (5xx). Pinning a broken/older address after a 404
//     or 500 is how a healthy fallback never got tried (audit W20). Auth
//     answers (401/403) still stop the loop: the token is the same everywhere.
//   * RE-SENT REQUESTS MUST BE IDEMPOTENT (audit PR 1067 F-4): a client
//     carrying a mutating request classifies its unknown-outcome failures as
//     `mustNotRetry` and the loop stops there — a POST that timed out may
//     already have run, and replaying it to the next address is an
//     at-least-once mutation with no idempotency key.
//   * All addresses down produces ONE failure (the last transport error), or
//     the last unusable HTTP answer when every address answered but none was
//     usable.
//   * In a multi-address cluster every transport attempt gets a short ceiling,
//     so a dead first address cannot consume a widget's whole time budget.
enum HostFailover {
    /// Per-attempt ceiling when there is more than one address to try.
    static let perAttemptTimeout: TimeInterval = 4

    /// One address's result. `.answered` means the daemon answered over HTTP
    /// with a usable response and may be remembered. `.answeredUnusable` means
    /// it answered but the answer cannot serve this read (404/5xx): try the
    /// next address and never pin this one. `.transport` means try the next.
    enum Attempt<Value> {
        case answered(Value)
        case answeredUnusable(Value)
        case transport(Error?)
        /// A failure/answer for a request that MUST NOT be re-issued to the
        /// next address (audit PR 1067 F-4): a mutating request whose
        /// transport outcome is unknown (it may already have run) or whose
        /// 5xx may be the tail of a half-applied mutation. Stop the loop
        /// immediately and surface it — never replay a non-idempotent body.
        /// `value` carries the HTTP answer when one exists (reachable,
        /// surface the status); `error` when the request died in transport.
        case mustNotRetry(error: Error?, value: Value?)
    }

    /// The loop's aggregate: one value + the host that produced it, or one
    /// failure after every address was tried. `lastValue` carries the last
    /// unusable HTTP answer so a single-address cluster keeps its precise
    /// 404/5xx instead of collapsing into "unreachable".
    enum Outcome<Value> {
        case success(Value, host: String)
        case failed(lastError: Error?, lastValue: Value?)
    }

    /// Primary → fallbacks, blanks removed, duplicates folded case-insensitively.
    static func orderedHosts(primary: String, fallbacks: [String]) -> [String] {
        var seen = Set<String>()
        var out: [String] = []
        for raw in [primary] + fallbacks {
            let host = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !host.isEmpty else { continue }
            let key = host.lowercased()
            guard seen.insert(key).inserted else { continue }
            out.append(host)
        }
        return out
    }

    /// The addresses in TRY order: the last-working one first (when it belongs
    /// to this list), then primary → fallbacks exactly as saved.
    static func orderedHosts(_ hosts: [String]) -> [String] {
        let normalized = orderedHosts(primary: hosts.first ?? "",
                                      fallbacks: Array(hosts.dropFirst()))
        guard let remembered = lastWorkingHost(),
              let match = normalized.first(where: {
                  $0.caseInsensitiveCompare(remembered) == .orderedSame
              }) else {
            return normalized
        }
        return [match] + normalized.filter {
            $0.caseInsensitiveCompare(match) != .orderedSame
        }
    }

    /// The address that last answered a request, or nil when none has yet.
    static func lastWorkingHost() -> String? {
        let host = UserDefaults(suiteName: AppGroup.suiteName)?
            .string(forKey: AppGroup.lastWorkingHostKey)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard let host, !host.isEmpty else { return nil }
        return host
    }

    /// Remember the address that just answered, for the next client/process.
    static func remember(_ host: String) {
        let trimmed = host.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let defaults = UserDefaults(suiteName: AppGroup.suiteName)
        defaults?.set(trimmed, forKey: AppGroup.lastWorkingHostKey)
        // A widget can read this moments after the app wrote it; flush the
        // suite so the next process starts on the address that just worked.
        defaults?.synchronize()
    }

    /// A multi-address attempt's ceiling. With one address the caller's own
    /// deadline is unchanged; with several, cap EACH attempt so a dead first
    /// address leaves time for the rest.
    static func attemptTimeout(base: TimeInterval, hostCount: Int) -> TimeInterval {
        guard hostCount > 1 else { return base }
        return min(base, perAttemptTimeout)
    }

    /// Try the ordered hosts until one ANSWERS USABLY. Transport failures and
    /// unusable HTTP answers continue; a usable answer stops the loop and is
    /// the only outcome that records a working host.
    static func run<Value>(
        hosts: [String],
        attempt: (String) async -> Attempt<Value>
    ) async -> Outcome<Value> {
        var lastError: Error?
        var lastValue: Value?
        for host in orderedHosts(hosts) {
            switch await attempt(host) {
            case .answered(let value):
                remember(host)
                return .success(value, host: host)
            case .answeredUnusable(let value):
                lastValue = value
            case .transport(let error):
                lastError = error
            case .mustNotRetry(let error, let value):
                // A non-idempotent request stops HERE: whatever we know is
                // the honest end-state (an HTTP answer, or the transport
                // error). The loop must never re-run this request.
                return .failed(lastError: error ?? lastError, lastValue: value ?? lastValue)
            }
        }
        return .failed(lastError: lastError, lastValue: lastValue)
    }
}

// ---------------------------------------------------------------------------
// Widgets & Live Activities shared settings (t_dea36c48)
// ---------------------------------------------------------------------------
//
// The single source of truth every widget + Live Activity reads: \"when active,
// refresh rate, what to show\". Stored as ONE JSON blob in the EXISTING App
// Group suite (same defaults the cluster settings use), so the app writes it
// in Settings and each extension reads the identical store — mirroring exactly
// how APIConfig + clusters already flow to the extensions.
//
// There is deliberately NO per-surface bespoke settings: extensions look up
// their one entry by `WidgetSurfaceKind`. A surface with NO stored entry
// defaults to on (backward compatible — the Cluster widget predates this and
// must keep rendering exactly as it does today until the operator edits it).

/// The surfaces the operator controls. The raw values are the registry keys
/// stored in the App Group — stable identifiers, not display names.
///
/// The case list is GENERATED from `ios-app/widgets/*.json` by
/// `ios-app/scripts/widget_registry.py` into
/// `Sources/Shared/WidgetSurfaceKind.generated.swift`. Add or rename a surface
/// there, run `--write`, and this file is not edited: two widget cards adding
/// different surfaces therefore cannot conflict on the registry list.
///
/// The per-surface behaviour switches below (`isLiveActivity`,
/// `supportsScope`, `availableSections`) stay hand-written on purpose: they are
/// decisions, not registration, and a new case must make them compile-fail
/// until somebody judges it.
/// One surface's settings: enabled, refresh cadence, and which content
/// sections it renders. Plain Codable struct (AppleScript-agnostic).
struct WidgetSurfaceSettings: Codable, Equatable {
    /// Whether the surface is shown/enabled at all.
    var isActive: Bool
    /// Widget timeline cadence / Live Activity push cadence, in minutes.
    var refreshMinutes: Int
    /// Which content sections the surface renders (set membership, bounded).
    var showSections: Set<String>
    /// What THIS ONE surface is pointed at (t_3dd38411 — the config screen's
    /// per-widget board/project/node picker). Three states, and they are NOT
    /// interchangeable once a fleet-wide default exists:
    ///   * key absent / nil  — the operator never chose for this surface, so
    ///     it INHERITS `AppGroupWidgetSettings.scope` (what the widget's
    ///     configuration intent wrote for the whole fleet);
    ///   * `WidgetScope()`   — the operator explicitly chose All for THIS
    ///     surface: render everything, do not inherit. An empty scope encodes
    ///     as `{}`, which is why it is distinguishable from key absence;
    ///   * a named board / project / node — scoped.
    /// Optional on purpose twice over: a blob written before this field
    /// existed decodes to nil (an absent key is not a decode failure), so an
    /// old install inherits instead of breaking.
    var scope: WidgetScope? = nil
    /// Optional appearance override for THIS surface (t_444519ae). nil means
    /// "Use global": the operator never made a choice of its own, so
    /// `resolvedStyle(for:)` falls back to `AppGroupWidgetSettings.style`.
    /// Optional on purpose: a blob written before this field existed decodes
    /// to nil, and old installs keep rendering the default Theme with no
    /// migration prompt.
    var style: WidgetStyle? = nil
}

/// The full registry: one entry per surface kind. Stored as one JSON blob.
struct AppGroupWidgetSettings: Codable, Equatable {
    var surfaces: [WidgetSurfaceKind: WidgetSurfaceSettings]
    /// The board / project / node the widgets are pointed at — one fleet-wide
    /// selection, nil meaning "everything" (t_98fb8726). Optional on purpose,
    /// twice over: a blob written before this field existed decodes to nil
    /// (an absent key is not a decode failure), and nil is the honest default
    /// for a device where the operator never picked anything. Living in THIS
    /// blob — not a second key — is what keeps the config intent's write and
    /// the widgets' read one and the same code path.
    ///
    /// Since t_3dd38411 this is the FLEET DEFAULT rather than the whole
    /// answer: a single surface may override it with its own `scope` (see
    /// `WidgetSurfaceSettings.scope`), and `scope(for:)` is the one call that
    /// resolves the two. Nothing about the intent's write path changes.
    var scope: WidgetScope? = nil
    /// The GLOBAL widget appearance every surface uses unless it has its own
    /// override (t_444519ae). nil means the app Theme default — so a blob
    /// written before this field existed needs no migration and renders
    /// exactly as it did. Stored in the same blob (not a second key) so the
    /// app's write and every extension's read stay one path.
    var style: WidgetStyle? = nil

    /// The key used to store/read this blob in the App Group suite.
    static let storageKey = AppGroup.widgetSettingsKey

    /// Read the registry from the shared App-Group suite, or nil when absent /
    /// corrupt. The app and every extension read the SAME blob via this.
    ///
    /// No `.standard` fallback on purpose (matching `APIConfig`): an extension
    /// that cannot open the shared suite must read nil and behave honestly
    /// (default on / default cadence) rather than fabricate a store the app
    /// never wrote.
    static func load() -> AppGroupWidgetSettings? {
        guard let data = UserDefaults(suiteName: AppGroup.suiteName)?.data(forKey: storageKey),
              let decoded = try? JSONDecoder().decode(AppGroupWidgetSettings.self, from: data) else {
            return nil
        }
        return decoded
    }

    /// The settings for one surface, defaulting to ON when the store is absent
    /// or the surface has no entry yet (backward compatible — a surface that
    /// predates this store must keep working unchanged). Widgets default to a
    /// 30-minute cadence: WidgetKit's reload budget (~40–70/day) cannot deliver
    /// the old 5/15-minute presets, as the 2026-11-19 widget audit measured.
    /// Live Activities (push-fed) default to 15 minutes.
    func setting(for kind: WidgetSurfaceKind) -> WidgetSurfaceSettings {
        guard let s = surfaces[kind] else {
            return WidgetSurfaceSettings(isActive: true,
                                         refreshMinutes: kind.isLiveActivity ? 15 : 30,
                                         showSections: Set(kind.availableSections))
        }
        // Bound the set to the surface's known sections so a stale/foreign
        // identifier can never leak into the UI (\"bounded set sizes\").
        // refreshMinutes 0 = Off (surface shown but no scheduled refresh) is
        // preserved; only negatives are clamped to 1 so a corrupt blob cannot
        // schedule an instant refresh loop.
        return WidgetSurfaceSettings(isActive: s.isActive,
                                     refreshMinutes: max(0, s.refreshMinutes),
                                     showSections: s.showSections.intersection(Set(kind.availableSections)),
                                     // The scope survives the bounding pass.
                                     // Dropping it here would silently erase
                                     // the operator's per-widget choice on
                                     // every read (widget_settings_check.sh
                                     // pins this line with an executed case).
                                     scope: s.scope,
                                     // The appearance override rides the same
                                     // bounding pass: an unbounded read that
                                     // dropped it would silently repaint the
                                     // surface back to the global style.
                                     style: s.style)
    }

    /// The style THIS surface stores for itself, or nil when it follows the
    /// global style (t_444519ae). The nil/empty distinction is the "Use
    /// global" switch: absence means inherit, never "the default style".
    func style(for kind: WidgetSurfaceKind) -> WidgetStyle? {
        surfaces[kind]?.style
    }

    /// What one surface actually renders: its own override when set, the
    /// global style otherwise, and the app Theme default when neither exists.
    /// ONE read path for the settings preview, the widget extensions (part 2)
    /// and the Live Activity views, so no surface can disagree with the
    /// preview the operator just saw.
    func resolvedStyle(for kind: WidgetSurfaceKind) -> WidgetStyle {
        (surfaces[kind]?.style ?? style ?? WidgetStyle()).normalized
    }

    /// The scope ONE surface renders (t_3dd38411). Its own choice when the
    /// config screen made one for this surface — including the explicit
    /// `WidgetScope()` that means "All, and do not inherit" — otherwise the
    /// fleet-wide selection the surface's configuration intent wrote, and nil
    /// when neither exists (render everything). Two levels, one blob, ONE read
    /// path: a widget timeline calls this and never learns which level the
    /// answer came from, which is the whole reason the per-widget choice lives
    /// inside this blob rather than in a second key.
    func scope(for kind: WidgetSurfaceKind) -> WidgetScope? {
        surfaces[kind]?.scope ?? scope
    }

    /// The full defaults (all on, 30/15-min cadence, all sections), used to
    /// seed a brand-new store before the operator edits anything.
    static func defaults() -> AppGroupWidgetSettings {
        AppGroupWidgetSettings(surfaces: Dictionary(
            uniqueKeysWithValues: WidgetSurfaceKind.allCases.map { ($0, WidgetSurfaceSettings(
                isActive: true,
                refreshMinutes: $0.isLiveActivity ? 15 : 30,
                showSections: Set($0.availableSections))) }
        ))
    }
}

/// The three things a stored scope can name. Kept separate from the raw
/// `WidgetScope` fields so a surface can declare which pickers it honours.
enum WidgetScopeLevel: String, CaseIterable, Sendable {
    case board
    case project
    case node
}

extension WidgetSurfaceKind {
    /// True for the push-fed Live Activity surfaces (15-min default cadence).
    /// Widgets are self-fetching (30-min default).
    var isLiveActivity: Bool {
        switch self {
        case .widgetCluster, .widgetCardsRunning, .widgetKanbanMonitor,
             .widgetNode, .widgetNeedsMe, .widgetMergeQueue, .widgetOrchpad,
             .widgetOrchpadStats, .widgetOrchpadNextDue, .widgetOrchpadNextUp,
             .widgetOrchpadHealth, .widgetOrchpadBoard, .widgetOrchpadDashboard, .widgetThroughput, .widgetTemperatures:
            return false
        case .liveActivityClusterHealth: return true
        }
    }

    /// The scope levels this surface can honestly honour.
    ///
    /// Only the Boards widget reads a scope: it narrows `/v1/mobile/summary`
    /// with `?boards=<slug>` (and filters the running-title read client-side).
    /// Its project and node choices were removed with the dead controls the
    /// 2026-11-19 audit found (W4) — the route has no project or node filter,
    /// so offering those pickers would write a value nothing reads.
    ///
    /// Every other surviving surface renders the whole fleet: Cluster's monitor
    /// route has no node parameter on the widget path, `/v1/kanban/running`
    /// ignores `?board=` (WIDGET_DATA_CONTRACT §4.3), Needs Me is the global
    /// alert feed, and Merge Queue is read fleet-wide by design. Those surfaces
    /// therefore get no scope section at all rather than a control that lies.
    var scopeLevels: Set<WidgetScopeLevel> {
        switch self {
        case .widgetKanbanMonitor: return [.board]
        // The Node surface IS a single node — the operator picks which, and
        // the shared WidgetScopeNodeQuery fills the picker from the same
        // monitor route the widget reads, so the choice is never a dead
        // control: the provider's NodeReading.project filters by exactly it.
        case .widgetNode: return [.node]
        case .widgetOrchpadBoard: return []
        case .widgetOrchpadDashboard: return []
        case .widgetCluster, .widgetCardsRunning, .widgetNeedsMe,
             .widgetMergeQueue, .widgetOrchpad, .widgetOrchpadStats,
             .widgetOrchpadNextDue, .widgetOrchpadNextUp,
             .widgetOrchpadHealth,
             .widgetThroughput, .widgetTemperatures, .liveActivityClusterHealth:
            return []
        }
    }

    /// Whether this surface can render a `WidgetScope` at all.
    var supportsScope: Bool { !scopeLevels.isEmpty }

    /// The content sections this surface can render — the vocabulary the
    /// settings UI offers and the sibling cards' rendering consumes.
    ///
    /// Canonical section identifiers (stable, do not rename once shipped):
    ///   - "state"     — the headline state line (serving/waking/down…)
    ///   - "topology"  — the topology pairs/pods
    ///   - "models"    — model count / workloads
    ///   - "board"     — board work (running / queue / blocked cards)
    ///   - "nodes"     — per-node cluster monitor metrics (CPU/RAM/GPU)
    ///   - "host"      — daemon-host machine data (the machine HSCC runs on)
    ///   - "timing"    — wake timing / elapsed (Live Activities)
    ///
    /// A surface with ONE dataset and no optional part declares the empty set:
    /// the Boards widget draws one stacked bar per board and nothing optional,
    /// so every candidate section here would be a toggle that either empties
    /// the widget or does nothing — and a toggle that does nothing is a lie in
    /// the settings UI (`WidgetSurfaceEditor` hides its whole "Show Content"
    /// group for exactly this case).
    var availableSections: Set<String> {
        switch self {
        // C1 always draws the state headline, the node table and the model
        // footer; the only optional block is the per-node table itself. The
        // old "state"/"topology"/"models"/"board" toggles were dead controls
        // (audit W11) and are gone rather than left to lie.
        case .widgetCluster:    return ["nodes"]
        // One dataset, nothing optional — see the rule above. The running-cards
        // widget is the row list plus the running/blocked counts its header and
        // footer are built from; Boards is one bar per board plus the same
        // running/blocked totals. A toggle for any part would either empty the
        // surface or do nothing, and every entry here renders a Toggle — so an
        // invented id is a dead control the operator can touch.
        case .widgetCardsRunning, .widgetKanbanMonitor: return []
        // The node tile is one block drawn together — label + role, the hero
        // metric, the sparkline, the footer — and neither `NodeSmallView` nor
        // `NodeReading` reads `showSections` at all, so a toggle here would be
        // a control nothing consumes.
        case .widgetNode: return []
        // The "Needs me" tile is one list (unacknowledged alerts) with no
        // optional part: level, title, body first line and age are the row.
        // A section toggle here would either empty the surface or do nothing.
        case .widgetNeedsMe: return []
        // The graph widget is the same ruling, and the question is sharper here
        // because a chart has obvious-looking parts: a "legend" or "bands" toggle
        // would each remove something the widget's own card calls a requirement
        // (a legend on the small-multiples sizes, threshold bands for
        // temperatures), and a "min/max" toggle on the small size would empty the
        // caption that is half of what that size is for. The metric SET and the
        // window are already controls the operator can see, in the widget's own
        // configuration sheet — a second copy of either in this store would be a
        // Toggle the sheet never reads. So: nothing here is optional, and
        // `WidgetSurfaceEditor` hides its whole "Show Content" group for exactly
        // this case.
        // The merge queue is one list (FIFO rows) with no optional part: the
        // position, PR, card, branch, state, age and last result ARE the row.
        // A section toggle would either empty the surface or do nothing.
        case .widgetMergeQueue: return []
        // The orchpad pad is one list (pad rows, pinned first) with no
        // optional part: title and note ARE the row. A section toggle would
        // either empty the surface or do nothing.
        case .widgetOrchpad: return []
        // The same ruling for the stats tile: the ring, the buckets and the
        // footer are tallies over the SAME items, and dropping one would make
        // the rest read as a complete picture — a toggle that empties a
        // partial claim into a false one is worse than a dead control.
        case .widgetOrchpadStats: return []
        // The same ruling again for the next-due tile: it draws ONE item, and
        // every line on it (due, title, tags) is part of naming that item —
        // toggling any off leaves a tile that no longer says which item it is.
        case .widgetOrchpadNextDue: return []
        // The same ruling for the next-up list: every printed piece of a
        // row (id, priority, status, tags, due) is the queue's own answer
        // for that item, and the header tally counts the SAME rows the
        // list draws — toggling any off would empty a counted claim into
        // an uncounted one.
        case .widgetOrchpadNextUp: return []
        // The same ruling for the health board: every cell is one count of
        // the SAME open population the bars bucket — toggling any off would
        // empty a counted claim into an uncounted one, and no cell is
        // optional decoration.
        case .widgetOrchpadHealth: return []
        // The same ruling for the board surface: every printed piece of a
        // section (name, tally, rows, due words) is the pad's own answer
        // grouped, and the tallies count the SAME items the rows draw —
        // toggling any off would empty a counted claim into an uncounted
        // one.
        case .widgetOrchpadBoard: return []
        // The same ruling for the dashboard surface: every printed piece
        // (tally, ladder, roster counts, queue rows) is the pad's own
        // answer projected, and the columns' counts ride the SAME items —
        // toggling any off would empty a counted claim into an uncounted
        // one.
        case .widgetOrchpadDashboard: return []
        // The throughput tile is one read drawn together — the hero rate, its
        // 1 h line, and (medium) the queue rows from the SAME answer — and
        // neither size view reads `showSections` at all, so a toggle here
        // would be a control nothing consumes.
        case .widgetThroughput: return []
        // The temperatures surface is one read drawn together — every node
        // row is its line plus the hour's two peak labels — and the view
        // never reads `showSections`, so a toggle here would be a control
        // nothing consumes; dropping a node would make the frame claim the
        // fleet is cooler than the answer said.
        case .widgetTemperatures: return []
        // Only the tally is optional here. The serving state is this
        // activity's HEADLINE — every region of the Island and the Lock
        // Screen row draws from it — and there is no honest rendering of a
        // cluster-health bubble without one, so it is not offered as a
        // toggle. It is also what keeps a settings change from ever making
        // `ClusterHealthSignals.isEmpty` true: that is the state the launch
        // sweep ENDS a bubble for, and an operator switching sections off
        // must never be what deletes their surface.
        case .liveActivityClusterHealth: return ["nodes"]
        }
    }
}

// ---------------------------------------------------------------------------
// Widget scope — what a widget is pointed AT (card t_98fb8726)
// ---------------------------------------------------------------------------
//
// ONE fleet-wide selection — a board, a project, or a node — stored as one
// optional field of the SAME `hscc.widgetSettings` blob every extension
// already reads, so the config intent and the widgets share one write path,
// one storage key and one load path; two stores for one concept is how the
// two sides drift.
//
// Honesty rules:
//   * at most one field is set — the three pickers are one choice, and a
//     scope naming a board AND a node simultaneously has no honest meaning;
//   * the picker's "All" option is the `wildcard` sentinel in the SHEET only;
//     `normalized` folds it to nil, so the store never holds the sentinel and
//     a consumer never learns a magic string exists;
//   * a node is named by `MonitorNode.displayLabel` (sample hostname, else the
//     last octet) — never the address (`WIDGET_DATA_CONTRACT.md` §7:
//     `/v1/cluster/monitor` host addresses must never reach the App Group).

/// The one scope a widget renders: nil fields = "everything".
struct WidgetScope: Codable, Equatable {
    /// The sheet's "All" option id. Folded to nil by `normalized` — it never
    /// reaches the store, so absence and "All" are one state in the blob.
    static let wildcard = "*"

    /// Kanban board slug — scopes the card/kanban datasets.
    var board: String?
    /// Project name (`GET /v1/projects`) — a project lives on exactly one
    /// board, so the widget scopes the project's board itself.
    var project: String?
    /// Node label (`MonitorNode.displayLabel`), never an address (§7).
    var node: String?

    init(board: String? = nil, project: String? = nil, node: String? = nil) {
        self.board = board
        self.project = project
        self.node = node
    }

    /// Nothing chosen (or "All" chosen): every widget renders fleet-wide.
    var isAll: Bool { board == nil && project == nil && node == nil }

    /// The sentence the config intent speaks and the config screen shows —
    /// built only from the stored values, so it can never name a scope the
    /// store does not hold.
    var summaryLine: String {
        if let board { return "board \(board)" }
        if let project { return "project \(project)" }
        if let node { return "node \(node)" }
        return "all boards, projects and nodes"
    }
}

extension WidgetScope {
    /// nil for nil/blank/the sentinel — the one normalization every write goes
    /// through, so the store holds real identifiers or nothing.
    static func normalized(_ raw: String?) -> String? {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty, trimmed != wildcard else { return nil }
        return trimmed
    }

    /// The scope a configuration sheet's raw picker strings select: EXACTLY ONE
    /// real thing, board → project → node precedence, the sentinel and blanks
    /// folded away, and nil when the operator chose "All" in every picker.
    /// "Exactly one picker is set" is the sheet's rule; the fold enforces it
    /// anyway, because a stored scope naming a board AND a node has no honest
    /// meaning — the first real name wins and the rest are dropped, not
    /// silently kept. This is the intent's whole decision, as data —
    /// `widget_settings_check.sh` extracts this block and executes it verbatim
    /// against a real named suite.
    static func buildPickerSelection(board: String?, project: String?, node: String?) -> WidgetScope? {
        if let board = normalized(board) { return WidgetScope(board: board) }
        if let project = normalized(project) { return WidgetScope(project: project) }
        if let node = normalized(node) { return WidgetScope(node: node) }
        return nil
    }

    /// Persist the selection into the registry the extensions read: read-modify-
    /// write of the ONE `hscc.widgetSettings` blob, surfaces untouched. `nil`
    /// stores nil ("All") — never the sentinel. Returns false when the shared
    /// suite cannot be opened; writing through `UserDefaults.standard` instead
    /// would persist to a store no extension can read.
    @discardableResult
    static func apply(_ scope: WidgetScope?) -> Bool {
        guard let suite = UserDefaults(suiteName: AppGroup.suiteName) else { return false }
        var settings = AppGroupWidgetSettings.load() ?? AppGroupWidgetSettings.defaults()
        settings.scope = scope
        guard let data = try? JSONEncoder().encode(settings) else { return false }
        suite.set(data, forKey: AppGroupWidgetSettings.storageKey)
        return true
    }
}

// ---------------------------------------------------------------------------
// Widget appearance — one style model for every widget / Live Activity
// (card t_444519ae, part 1: model + storage + editor)
// ---------------------------------------------------------------------------
//
// The operator asked for widgets "fully customisable, colour wise, fonts and
// all". This is the stored model and the resolution rule; part 2 applies the
// SwiftUI bridge to the widget bodies themselves. Colours are hex strings
// (RGBA) so the value is stable in JSON and the App Group — a `Color` is a UI
// type and does not belong in the shared store.
//
// Resolution is two levels, matching scope: a surface's own override wins,
// otherwise the GLOBAL style, otherwise the app Theme default. Absence of the
// stored style key is the "Use global" state, never a decode failure.

/// One colour as canonical `#RRGGBBAA` — opaque by default when the operator
/// (or an older preset) supplies only six digits.
struct WidgetColor: Codable, Equatable, Hashable {
    /// Canonical uppercase `#RRGGBBAA`, the only shape ever encoded.
    let hex: String

    /// Parse `#RGB`, `#RGBA`, `#RRGGBB` or `#RRGGBBAA` (leading `#` optional)
    /// and store the canonical RGBA form. Invalid input is nil, so a corrupt
    /// blob falls back rather than rendering a random colour.
    init?(hex raw: String) {
        guard let canonical = WidgetColor.canonical(raw) else { return nil }
        self.hex = canonical
    }

    /// Components in 0...1; clamped so a slider can never store an out-of-range
    /// channel.
    init(r: Double, g: Double, b: Double, a: Double = 1) {
        self.hex = WidgetColor.formatted(red: r, green: g, blue: b, alpha: a)
    }

    /// Opaque black — the default widget background.
    static let ink = WidgetColor(r: 0, g: 0, b: 0)
    /// Opaque white — the default primary text.
    static let paper = WidgetColor(r: 1, g: 1, b: 1)
    /// Fully transparent background (alpha 0).
    static let transparent = WidgetColor(r: 0, g: 0, b: 0, a: 0)

    var red: Double { WidgetColor.components(hex).0 }
    var green: Double { WidgetColor.components(hex).1 }
    var blue: Double { WidgetColor.components(hex).2 }
    var alpha: Double { WidgetColor.components(hex).3 }

    init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        let raw = try container.decode(String.self)
        guard let colour = WidgetColor(hex: raw) else {
            throw DecodingError.dataCorruptedError(
                in: container,
                debugDescription: "Expected an #RRGGBBAA colour, got \(raw)")
        }
        self = colour
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(hex)
    }

    private static func canonical(_ raw: String) -> String? {
        var value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if value.hasPrefix("#") { value.removeFirst() }
        guard !value.isEmpty, value.allSatisfy({ $0.isHexDigit }) else { return nil }
        switch value.count {
        case 3:
            // RGB -> RRGGBB, then opaque.
            value = value.map { "\($0)\($0)" }.joined() + "FF"
        case 4:
            // RGBA -> RRGGBBAA.
            value = value.map { "\($0)\($0)" }.joined()
        case 6:
            value += "FF"
        case 8:
            break
        default:
            return nil
        }
        return "#" + value.uppercased()
    }

    private static func formatted(red: Double, green: Double, blue: Double,
                                  alpha: Double) -> String {
        func channel(_ value: Double) -> Int {
            Int((min(max(value, 0), 1) * 255).rounded())
        }
        return String(format: "#%02X%02X%02X%02X",
                      channel(red), channel(green), channel(blue), channel(alpha))
    }

    private static func components(_ hex: String) -> (Double, Double, Double, Double) {
        let digits = Array(hex.dropFirst())
        func channel(_ offset: Int) -> Double {
            guard offset + 2 <= digits.count else { return 0 }
            let pair = String(digits[offset..<(offset + 2)])
            return Double(UInt8(pair, radix: 16) ?? 0) / 255
        }
        return (channel(0), channel(2), channel(4), channel(6))
    }
}

/// The appearance of one widget / Live Activity surface. Every field has a
/// default equal to the app Theme (black + #FF5722), and partial/old data
/// decodes field-by-field to that default rather than throwing.
struct WidgetStyle: Codable, Equatable {
    enum FontDesign: String, Codable, CaseIterable {
        case standard = "default"
        case rounded
        case monospaced
        case serif

        var displayName: String {
            switch self {
            case .standard: return "Default"
            case .rounded: return "Rounded"
            case .monospaced: return "Monospaced"
            case .serif: return "Serif"
            }
        }
    }

    enum FontWeight: String, Codable, CaseIterable {
        case regular
        case medium
        case semibold
        case bold

        var displayName: String {
            switch self {
            case .regular: return "Regular"
            case .medium: return "Medium"
            case .semibold: return "Semibold"
            case .bold: return "Bold"
            }
        }
    }

    enum Density: String, Codable, CaseIterable {
        case compact
        case regular

        var displayName: String {
            switch self {
            case .compact: return "Compact"
            case .regular: return "Regular"
            }
        }
    }

    var background: WidgetColor
    var primaryText: WidgetColor
    var secondaryText: WidgetColor
    var accent: WidgetColor
    var statusOk: WidgetColor
    var statusWarn: WidgetColor
    var statusBad: WidgetColor
    var fontDesign: FontDesign
    var fontWeight: FontWeight
    /// Multiplier applied to every text size, clamped to 0.8...1.4.
    var textScale: Double
    var density: Density
    var showHeader: Bool
    var showIcons: Bool

    init(background: WidgetColor = .ink,
         primaryText: WidgetColor = .paper,
         secondaryText: WidgetColor = WidgetColor(hex: "#9A9A9AFF")!,
         accent: WidgetColor = WidgetColor(hex: "#FF5722FF")!,
         statusOk: WidgetColor = WidgetColor(hex: "#4ADE80FF")!,
         statusWarn: WidgetColor = WidgetColor(hex: "#FFC857FF")!,
         statusBad: WidgetColor = WidgetColor(hex: "#FF6B6BFF")!,
         fontDesign: FontDesign = .standard,
         fontWeight: FontWeight = .regular,
         textScale: Double = 1.0,
         density: Density = .regular,
         showHeader: Bool = true,
         showIcons: Bool = true) {
        self.background = background
        self.primaryText = primaryText
        self.secondaryText = secondaryText
        self.accent = accent
        self.statusOk = statusOk
        self.statusWarn = statusWarn
        self.statusBad = statusBad
        self.fontDesign = fontDesign
        self.fontWeight = fontWeight
        self.textScale = textScale
        self.density = density
        self.showHeader = showHeader
        self.showIcons = showIcons
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let base = WidgetStyle()
        func value<T: Decodable>(_ key: CodingKeys, _ fallback: T) -> T {
            (try? container.decode(T.self, forKey: key)) ?? fallback
        }
        background = value(.background, base.background)
        primaryText = value(.primaryText, base.primaryText)
        secondaryText = value(.secondaryText, base.secondaryText)
        accent = value(.accent, base.accent)
        statusOk = value(.statusOk, base.statusOk)
        statusWarn = value(.statusWarn, base.statusWarn)
        statusBad = value(.statusBad, base.statusBad)
        fontDesign = value(.fontDesign, base.fontDesign)
        fontWeight = value(.fontWeight, base.fontWeight)
        textScale = min(max(value(.textScale, base.textScale), 0.8), 1.4)
        density = value(.density, base.density)
        showHeader = value(.showHeader, base.showHeader)
        showIcons = value(.showIcons, base.showIcons)
    }

    /// Clamp a style that reached the model from outside the editor (a hand-
    /// written blob, a future migration) before any surface renders it.
    var normalized: WidgetStyle {
        var copy = self
        copy.textScale = min(max(textScale, 0.8), 1.4)
        return copy
    }

    /// What one surface renders, resolved through the shared store: its own
    /// override, then the global style, then the app Theme default. The ONE
    /// helper part 2's rendering applies.
    static func resolved(for kind: WidgetSurfaceKind,
                         in settings: AppGroupWidgetSettings? = AppGroupWidgetSettings.load())
        -> WidgetStyle {
        (settings ?? AppGroupWidgetSettings.defaults()).resolvedStyle(for: kind)
    }

    /// The named presets the editor offers. Kept on the model (not the view) so
    /// every preset is testable data, and "Default" is literally `WidgetStyle()`.
    struct Preset: Identifiable, Equatable {
        let id: String
        let name: String
        let style: WidgetStyle
    }

    static let presets: [Preset] = [
        Preset(id: "default", name: "Default black/orange", style: WidgetStyle()),
        Preset(id: "highContrast", name: "High contrast",
               style: WidgetStyle(primaryText: .paper,
                                  secondaryText: WidgetColor(hex: "#D7D7D7FF")!,
                                  statusOk: WidgetColor(hex: "#00FF66FF")!,
                                  statusWarn: WidgetColor(hex: "#FFD400FF")!,
                                  statusBad: WidgetColor(hex: "#FF3B30FF")!,
                                  fontWeight: .semibold,
                                  textScale: 1.05)),
        Preset(id: "transparent", name: "Transparent",
               style: WidgetStyle(background: .transparent)),
        Preset(id: "monoTerminal", name: "Mono terminal",
               style: WidgetStyle(secondaryText: WidgetColor(hex: "#7CFFB2FF")!,
                                  fontDesign: .monospaced,
                                  textScale: 0.95,
                                  density: .compact,
                                  showIcons: false)),
    ]
}

/// A lightweight read of the token from the SHARED Keychain access group.
///
/// The app writes the token. Extensions must read the SAME item through the
/// App Group's access group, not a per-bundle item. `accessGroup` is applied
/// via the shared `kSecAttrAccessGroup`; the value uses `$(AppIdentifierPrefix)`
/// which resolves at build time from entitlements.
enum KeychainShared {
    private static func accessGroup() -> String? {
        // The shared app group access group — resolved at build time from the
        // entitlements (`$(AppIdentifierPrefix)$(HSCC_APP_GROUP)`).
        KeychainConstants.keychainAccessGroup
    }

    static func readToken() -> String? {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: AppGroup.keychainService,
            kSecAttrAccount as String: AppGroup.keychainAccount,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        // Only scope by access group when one is configured — on a plain
        // simulator type-check none is material at runtime.
        if let ag = accessGroup(), !ag.isEmpty {
            query[kSecAttrAccessGroup as String] = ag
        }
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        guard status == errSecSuccess, let data = item as? Data else {
            return nil
        }
        return String(data: data, encoding: .utf8)
    }
}

/// Reads the configured endpoint (host/port/token) from the App-Group shared
/// store so the app, widget, and Live Activity all see the same connection.
///
/// Host/port come from the App-Group `UserDefaults` suite (which the app's
/// `SettingsStore` writes); the token comes from the shared Keychain access
/// group (which the app's `KeychainStore` writes). Returns nil when not fully
/// configured.
struct APIConfig {
    /// The primary address (`hscc.host`, kept for every older reader).
    let host: String
    let port: Int
    let token: String
    /// Extra addresses for the same daemon, mirrored from the active cluster.
    let fallbackHosts: [String]

    /// The full ordered list every client walks: primary → fallbacks. The
    /// last-working address is moved to the front at request time by
    /// `HostFailover.orderedHosts(_:)`, not stored in this order.
    var hosts: [String] {
        HostFailover.orderedHosts(primary: host, fallbacks: fallbackHosts)
    }

    init(host: String, port: Int, token: String, fallbackHosts: [String] = []) {
        self.host = host
        self.port = port
        self.token = token
        self.fallbackHosts = fallbackHosts
    }

    static func load() -> APIConfig? {
        let suite = UserDefaults(suiteName: AppGroup.suiteName)
        guard let host = suite?.string(forKey: AppGroup.hostKey),
              !host.trimmingCharacters(in: .whitespaces).isEmpty else { return nil }
        let port = Int(suite?.string(forKey: AppGroup.portKey) ?? "8788") ?? 8788
        let fallbacks = suite?.stringArray(forKey: AppGroup.fallbackHostsKey) ?? []
        guard let token = KeychainShared.readToken(), !token.isEmpty else { return nil }
        return APIConfig(host: host, port: port, token: token,
                         fallbackHosts: fallbacks)
    }
}

/// Constants for Keychain access sharing, kept here so both the app's
/// `KeychainStore` and the extensions' `KeychainShared` agree on the group.
enum KeychainConstants {
    /// EMPTY ON PURPOSE — do not put `$(AppIdentifierPrefix)...` here.
    ///
    /// `$(AppIdentifierPrefix)` is a BUILD SETTING placeholder. Xcode expands it
    /// in .entitlements and Info.plist files, but NEVER inside Swift source: the
    /// string stays literal at runtime, no such access group exists, and every
    /// SecItemAdd/SecItemUpdate fails with errSecMissingEntitlement (-34018).
    /// The token then reads back as nil and the app reports "Set a host, port,
    /// and token first" even though the fields are filled.
    ///
    /// When the access group is empty, `KeychainStore` omits
    /// `kSecAttrAccessGroup` and iOS uses the FIRST group in the
    /// `keychain-access-groups` entitlement — which is exactly
    /// `<team prefix>group.<HSCC_BUNDLE_PREFIX>.ios`, already shared by the app and both
    /// extensions. Same sharing, correctly resolved, no hardcoded prefix.
    static let keychainAccessGroup = ""
}

// ---------------------------------------------------------------------------
// Last-known snapshot persistence (App Group UserDefaults)
// ---------------------------------------------------------------------------

/// Persists the last-known good cluster snapshot in the App Group suite so a
/// later unreachable window can show yesterday's real state with its age — never
/// a blank or stale-looking-live widget. The app and both extensions write and
/// read this same store.
enum SnapshotStore {
    private static var suite: UserDefaults? { UserDefaults(suiteName: AppGroup.suiteName) }

    /// Serialize the nodes to a storable form (label:state per node, `;`-joined).
    ///
    /// IMPORTANT (fix t_15a88458): the node separator MUST differ from the
    /// label-state separator, or decode cannot recover the pairing. The prior
    /// code used `|` for BOTH, so `encode` produced `.244|up|.246|up|...` and
    /// `decode` split every `|` then re-split a token with no `|` inside —
    /// always recovering 0 nodes. Node labels are `.NNN` and states are words;
    /// neither contains `;` or `:`, so those are unambiguous:
    ///   label : state  (one node)   `;`  joins nodes.
    private static func encodeNodes(_ pairs: [TopologyPair]) -> String {
        pairs.flatMap { $0.nodes }.map { "\($0.label):\($0.state.rawValue)" }.joined(separator: ";")
    }

    /// Save the current successful snapshot.
    static func save(state: ClusterState, modelCount: Int?, idleMinutes: Int?, pairs: [TopologyPair],
                     running: Int?, queueDepth: Int?, blocked: Int?) {
        let d = suite
        d?.set(state.rawValue, forKey: AppGroup.snapStateKey)
        if let modelCount { d?.set(modelCount, forKey: AppGroup.snapModelCountKey) }
        if let idleMinutes { d?.set(idleMinutes, forKey: AppGroup.snapIdleMinutesKey) }
        d?.set(encodeNodes(pairs), forKey: AppGroup.snapNodes)
        d?.set(Date().timeIntervalSince1970, forKey: AppGroup.snapTimestampKey)
        d?.removeObject(forKey: AppGroup.snapErrorKey)
        // Work counts (best-effort; only written when present so a nil keeps
        // the prior last-known value rather than blanking it).
        if let running { d?.set(running, forKey: AppGroup.snapRunningKey) }
        if let queueDepth { d?.set(queueDepth, forKey: AppGroup.snapQueueKey) }
        if let blocked { d?.set(blocked, forKey: AppGroup.snapBlockedKey) }
    }

    /// Load the last-known snapshot, or nil if none was ever recorded.
    static func load() -> (state: ClusterState, modelCount: Int?, idleMinutes: Int?, nodes: [TopologyNode], timestamp: Date?)? {
        let d = suite
        guard let raw = d?.string(forKey: AppGroup.snapStateKey),
              let state = ClusterState(rawValue: raw) else { return nil }
        let modelCount = d?.object(forKey: AppGroup.snapModelCountKey) as? Int
        let idleMinutes = d?.object(forKey: AppGroup.snapIdleMinutesKey) as? Int
        let nodes = decodeNodes(d?.string(forKey: AppGroup.snapNodes))
        let timestamp: Date? = {
            guard let t = d?.object(forKey: AppGroup.snapTimestampKey) as? Double else { return nil }
            return Date(timeIntervalSince1970: t)
        }()
        return (state, modelCount, idleMinutes, nodes, timestamp)
    }

    /// Load just the last-known board work counts (running / queue depth /
    /// blocked). Each is nil when never recorded. Used by the unreachable
    /// widget view so a stale window still shows what the fleet WAS doing.
    static func workCounts() -> (running: Int?, queueDepth: Int?, blocked: Int?) {
        let d = UserDefaults(suiteName: AppGroup.suiteName)
        return (d?.object(forKey: AppGroup.snapRunningKey) as? Int,
                d?.object(forKey: AppGroup.snapQueueKey) as? Int,
                d?.object(forKey: AppGroup.snapBlockedKey) as? Int)
    }

    /// Keep the timestamp from a prior snapshot even when the current fetch
    /// fails, so we can report the last-known state's age.
    static func lastKnownTimestamp() -> Date? {
        guard let t = UserDefaults(suiteName: AppGroup.suiteName)?.object(forKey: AppGroup.snapTimestampKey) as? Double else { return nil }
        return Date(timeIntervalSince1970: t)
    }

    private static func decodeNodes(_ raw: String?) -> [TopologyNode] {
        guard let raw, !raw.isEmpty else { return [] }
        return raw.split(separator: ";").map { seg -> TopologyNode? in
            let parts = seg.split(separator: ":", maxSplits: 1)
            guard parts.count == 2, let label = parts.first, let stateRaw = parts.last,
                  let state = TopologyNode.NodeState(rawValue: String(stateRaw)) else { return nil }
            return TopologyNode(label: String(label), state: state)
        }.compactMap { $0 }
    }
}

// ---------------------------------------------------------------------------
// Last-known MONITOR snapshot (t_6d545375) — storage shape per §7 (t_438aa6ce)
// ---------------------------------------------------------------------------

/// The ONLY persisted form of a monitor node: §7's "persist the projection,
/// never the response", typed as the §3 row-5 six-field node projection.
///
/// `MonitorNode` beside it (SharedModels.swift) carries `host` — the node's LAN
/// address as the API reports it — plus `sample.sparkrun_job_names`. §7 names
/// both as fields that must never enter shared storage or a view, and the App
/// Group container is readable by every extension and outlives the app process,
/// so writing the wire type there persists a LAN address indefinitely. This
/// struct is what the container holds instead: no `host`, no job names, no raw
/// sample. `scripts/model_decode_check/main.swift` encodes a real `Snapshot` and
/// asserts no key or value in the stored JSON holds a dotted-quad.
///
/// `label` is `MonitorNode.displayLabel` — the single node-identity rule (sample
/// hostname, else the last octet), so a stored label can name a node without
/// ever naming where it lives.
struct MonitorNodeEntry: Codable, Equatable {
    /// The node's display label (`displayLabel`), never its address.
    let label: String
    let cpuUsagePct: Double?
    let memUsedPct: Double?
    let gpuUtilPct: Double?
    let usedSlots: Int?
    let freeSlots: Int?
}

/// Persists the last-known-good Monitor widget payload in the App Group suite
/// so a later unreachable window can report yesterday's real node metrics +
/// daemon-host machine data with their age — never a blank widget (mirrors
/// `SnapshotStore`). The monitor's node samples and daemon-host data are richer
/// than the topology `SnapshotStore` carries, so they live in their own blob.
///
/// What the blob holds is the PROJECTION (`MonitorNodeEntry`), not the decoded
/// response: see the struct above for why the wire type may never be written
/// here. `project(_:)` is the only path from one to the other.
enum MonitorSnapshotStore {
    private static var suite: UserDefaults? { UserDefaults(suiteName: AppGroup.suiteName) }
    static let storageKey = "hscc.monitor.snapshot"

    struct Snapshot: Codable {
        /// When this snapshot was recorded (epoch seconds).
        let date: Double
        /// The per-node monitor projection, if one had been fetched. The
        /// projected element type is the §7 guarantee — a `Snapshot` holding an
        /// address does not type-check.
        let nodes: [MonitorNodeEntry]
        /// The daemon-host machine data, if it had been fetched. Carries no
        /// address: `hostname` is the daemon host's own name, which §5.5 names
        /// as renderable (and §7 does not list). Asserted address-free by
        /// `scripts/model_decode_check/main.swift`.
        let daemonHost: MonitorDaemonHost?
    }

    /// The ONLY path from the wire type to storage. `Snapshot.nodes` is
    /// `[MonitorNodeEntry]`, so a caller that wants to persist monitor nodes
    /// must come through here, and the address is dropped on the way in — no
    /// caller can persist the wire type by accident.
    static func project(_ nodes: [MonitorNode]) -> [MonitorNodeEntry] {
        nodes.map { node in
            MonitorNodeEntry(label: node.displayLabel,
                             cpuUsagePct: node.sample?.cpuUsagePct,
                             memUsedPct: node.sample?.memUsedPct,
                             gpuUtilPct: node.sample?.gpuUtilPct,
                             usedSlots: node.used_slots,
                             freeSlots: node.free_slots)
        }
    }

    /// Save the last-known-good monitor projection. Optional-tolerant: if
    /// neither source ever returned data, nothing meaningful is persisted.
    /// Takes the projection, never `[MonitorNode]` — pass `project(nodes)`.
    static func save(nodes: [MonitorNodeEntry], daemonHost: MonitorDaemonHost?) {
        guard let d = suite, !nodes.isEmpty || daemonHost != nil else { return }
        let snap = Snapshot(date: Date().timeIntervalSince1970, nodes: nodes, daemonHost: daemonHost)
        if let data = try? JSONEncoder().encode(snap) {
            d.set(data, forKey: storageKey)
        }
    }

    /// Load the last-known monitor snapshot, or nil if none was ever recorded.
    static func load() -> Snapshot? {
        guard let data = UserDefaults(suiteName: AppGroup.suiteName)?.data(forKey: storageKey),
              let decoded = try? JSONDecoder().decode(Snapshot.self, from: data) else { return nil }
        return decoded
    }

    /// Age of the last-known monitor snapshot in minutes, or nil.
    static func ageMinutes() -> Int? {
        guard let s = load() else { return nil }
        return Int(Date().timeIntervalSince1970 - s.date) / 60
    }
}
