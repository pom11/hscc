import AppKit
import Foundation
import SwiftUI

// ===========================================================================
// render_harness.swift — shared body of the batch render harness (t_55290d99).
//
// Draws EVERY shipped widget surface x size x theme to PNG under
// <out>/<platform>/<theme>/<widget>-<size>.png, from a swiftc-built CLI —
// no simulator, no install, no network. This file is compiled by BOTH app
// trees' harness drivers; the per-tree main.swift owns argv and (on the
// macOS side) the popover leg.
//
// The theme axis is A1's five `AppTheme` token sets: every theme is
// `Theme.tokens(for: theme)` folded into a `WidgetStyle` plus the theme's
// font design applied through the environment — the harness themes surfaces
// with the token layer itself, never a hand-copied palette.
//
// The data axis is the committed generic fixtures (hosts 192.0.2.21..24, "Sample
// task", board-1..3): every entry is decoded/projected through the SAME
// types the shipped timeline providers use, so a render cannot disagree with
// the app about what a host, an alert or a queue row looks like.
//
// Anti-mirror rule (the render probes' own rule): nothing below re-declares
// a subject type — it only builds entries and calls the shipped views.
// ===========================================================================

struct SizeSpec {
    let slug: String
    let size: CGSize
}

/// The render geometry for one app tree. The point sizes are the brief's
/// (A3): macOS S/M/L/XL, iOS S/M/L. A render writes
/// size x RENDER_SCALE device pixels.
let RENDER_SCALE: CGFloat = 2

func renderSizes() -> [String: [SizeSpec]] {
    [
        "macos": [
            SizeSpec(slug: "s", size: CGSize(width: 170, height: 170)),
            SizeSpec(slug: "m", size: CGSize(width: 364, height: 170)),
            SizeSpec(slug: "l", size: CGSize(width: 364, height: 382)),
            SizeSpec(slug: "xl", size: CGSize(width: 768, height: 382)),
        ],
        "ios": [
            SizeSpec(slug: "s", size: CGSize(width: 158, height: 158)),
            SizeSpec(slug: "m", size: CGSize(width: 338, height: 158)),
            SizeSpec(slug: "l", size: CGSize(width: 338, height: 354)),
        ],
    ]
}

// ---------------------------------------------------------------------------
// Theme axis: AppTheme tokens -> WidgetStyle (SharedStore), + font design.
// ---------------------------------------------------------------------------

/// One 0...1 SwiftUI Color channel triple, untransformed — the only shape a
/// WidgetColor can be built from without a second rounding rule.
func components(_ color: Color) -> (Double, Double, Double, Double) {
    // Color(red:g:b:) is declared in sRGB, so folding through .sRGB is the
    // identity — no second rounding, no gamma surprise (A2 measured what a
    // wrong reader-space question looks like).
    guard let ns = NSColor(color).usingColorSpace(.sRGB) else {
        print("FATAL: a Theme token refused NSColor resolution — the harness "
              + "cannot fold it into a WidgetColor")
        exit(2)
    }
    return (Double(ns.redComponent), Double(ns.greenComponent),
            Double(ns.blueComponent), Double(ns.alphaComponent))
}

func widgetColor(_ color: Color) -> WidgetColor {
    let c = components(color)
    return WidgetColor(r: c.0, g: c.1, b: c.2, a: c.3)
}

func widgetFontDesign(_ design: Font.Design) -> WidgetStyle.FontDesign {
    switch design {
    case .monospaced: return .monospaced
    case .rounded: return .rounded
    case .serif: return .serif
    default: return .standard
    }
}

/// The theme's WidgetStyle: the tokens the render under test is ABOUT.
/// background/desk is the theme's backdrop (the widget surface sits on it);
/// text/accent/status are the token set's own roles.
func themedStyle(_ theme: AppTheme) -> WidgetStyle {
    let t = theme.tokens
    return WidgetStyle(background: widgetColor(t.bg),
                       primaryText: widgetColor(t.tx),
                       secondaryText: widgetColor(t.tx2),
                       accent: widgetColor(t.acc),
                       statusOk: widgetColor(t.ok),
                       statusWarn: widgetColor(t.warn),
                       statusBad: widgetColor(t.bad),
                       fontDesign: widgetFontDesign(t.fontDesign))
}

// ---------------------------------------------------------------------------
// Raster plumbing (measured by the render probes, reused unchanged).
// ---------------------------------------------------------------------------

struct Raster {
    let path: String
    let bytes: Int
    let wide: Int
    let high: Int
}

@MainActor
func renderPNG<V: View>(name: String, view: V, size: CGSize?,
                        scale: CGFloat, outDir: String) -> Raster? {
    let content: AnyView
    if let size {
        content = AnyView(view.frame(width: size.width, height: size.height))
    } else {
        content = AnyView(view)
    }
    let renderer = ImageRenderer(content: content)
    renderer.scale = scale
    if let size {
        renderer.proposedSize = ProposedViewSize(width: size.width, height: size.height)
    }
    guard let image = renderer.nsImage,
          let tiff = image.tiffRepresentation,
          let source = NSBitmapImageRep(data: tiff),
          let png = source.representation(using: .png, properties: [:]) else {
        return nil
    }
    let path = "\(outDir)/\(name).png"
    do {
        try png.write(to: URL(fileURLWithPath: path))
    } catch {
        print("FATAL: \(path) could not be written: \(error)")
        exit(2)
    }
    // Read the bytes back off disk: the claim is about the FILE.
    guard let onDisk = try? Data(contentsOf: URL(fileURLWithPath: path)),
          let reread = NSBitmapImageRep(data: onDisk)
    else {
        print("FATAL: \(path) did not decode back into a bitmap")
        exit(2)
    }
    let raster = Raster(path: path, bytes: png.count,
                        wide: reread.pixelsWide, high: reread.pixelsHigh)
    print("  png: \(path) \(raster.bytes) bytes \(raster.wide)x\(raster.high)")
    return raster
}

/// The themed widget surface: chrome from Theme.swift (what
/// WidgetStylePreview uses), the theme's backdrop painted behind it, its font
/// design through the environment.
@MainActor
func themedSurface<Body: View>(_ body: Body, _ theme: AppTheme,
                               _ style: WidgetStyle) -> some View {
    let tokens = theme.tokens
    return ZStack {
        themeBackdrop(tokens)
        body.widgetStyle(style).widgetSurfaceChrome(style)
    }
    .fontDesign(tokens.fontDesign)
    .preferredColorScheme(theme.preferredColorScheme)
}

@ViewBuilder
func themeBackdrop(_ tokens: Theme.Tokens) -> some View {
    switch tokens.desk.kind {
    case .solid:
        tokens.desk.colors.first ?? Color.clear
    case .linear:
        LinearGradient(colors: tokens.desk.colors,
                       startPoint: .topLeading, endPoint: .bottomTrailing)
    case .radial:
        RadialGradient(colors: tokens.desk.colors,
                       center: UnitPoint(x: 0.4, y: 0.35),
                       startRadius: 0, endRadius: 900)
    }
}

// ---------------------------------------------------------------------------
// Fixtures -> entries. Decoded/projected exactly as the shipped
// providers' fetchEntry paths do (minus the network and the snapshot store,
// which a render must never touch).
// ---------------------------------------------------------------------------

struct Fixtures {
    let monitor: MonitorResponse
    let history: ClusterHistoryResponse
    let running: KanbanRunningLite
    let blocked: KanbanBlockedLite
    let alerts: AlertsLite
    let mergeQueue: MergeQueueLite
    let summary: MobileSummaryResponse
    let orchpad: OrchpadLite
    let orchpadStats: OrchpadLite
    let orchpadNextDue: OrchpadLite
    let throughput: ClusterHistoryResponse
    let orchpadNextUp: OrchpadLite
    let orchpadHealth: OrchpadLite
    let orchpadDashboard: OrchpadLite
    let temperatures: ClusterHistoryResponse
    let orchpadBoard: OrchpadLite
    let orchpadBoardNoLabel: OrchpadLite

    static func load(from dir: String) -> Fixtures {
        func data(_ name: String) -> Data {
            let path = "\(dir)/\(name)"
            guard let d = FileManager.default.contents(atPath: path) else {
                print("FATAL: fixture \(name) not readable at \(path)")
                exit(2)
            }
            return d
        }
        func decode<T: Decodable>(_ type: T.Type, _ name: String) -> T {
            do {
                return try JSONDecoder().decode(type, from: data(name))
            } catch {
                print("FATAL: fixture \(name) did not decode as \(type): \(error)")
                exit(2)
            }
        }
        return Fixtures(
            monitor: decode(MonitorResponse.self, "monitor.json"),
            history: decode(ClusterHistoryResponse.self, "history.json"),
            running: decode(KanbanRunningLite.self, "running_cards.json"),
            blocked: decode(KanbanBlockedLite.self, "kanban_blocked.json"),
            alerts: decode(AlertsLite.self, "alerts.json"),
            mergeQueue: decode(MergeQueueLite.self, "merge_queue.json"),
            summary: decode(MobileSummaryResponse.self, "mobile_summary.json"),
            orchpad: decode(OrchpadLite.self, "orchpad.json"),
            orchpadStats: decode(OrchpadLite.self, "orchpad_stats.json"),
            orchpadNextDue: decode(OrchpadLite.self, "orchpad_next_due.json"),
            throughput: decode(ClusterHistoryResponse.self,
                               "throughput_history.json"),
            orchpadNextUp: decode(OrchpadLite.self, "orchpad_next_up.json"),
            orchpadHealth: decode(OrchpadLite.self, "orchpad_health.json"),
            orchpadDashboard: decode(OrchpadLite.self, "orchpad_dashboard.json"),
            temperatures: decode(ClusterHistoryResponse.self,
                                 "temperatures_history.json"),
            orchpadBoard: decode(OrchpadLite.self, "orchpad_board.json"),
            orchpadBoardNoLabel: decode(OrchpadLite.self,
                                        "orchpad_board_nolabel.json"))
    }
}

// ---------------------------------------------------------------------------
// The harness clock — DERIVED from the fixture, never restated as a literal.
//
// A fixture is a frozen sample, and it already says when: `monitor.json`'s
// `json.timestamp` is the instant it was sampled, and `ClusterWidget`'s own
// `dataDate(of:)` reads that very field as the data's clock. The harness pins
// its "now" to it for every arm, so staleness and the `stale ·` label are
// computed against the sample's own instant.
//
// This used to be `let FIXED_DATE = Date(timeIntervalSince1970: 1_796_500_000)`
// — and it was passed to some projections but NOT to the staleness rule, which
// read the wall clock inside `StaleState`. So the morning after these fixtures
// landed, all 75 iOS frames drew `stale · 21:46` at half opacity: a dimmed
// frame is not a colour sample, and every colour score of that batch was wrong.
//
// Production ships none of this. The views' staleness still reads the real
// clock unless a caller hands an ENTRY a different one, and no shipped provider
// does — only this file and the popover arm below pass the argument at all.
// ---------------------------------------------------------------------------

/// The pin, read off the same `monitor.json` every arm draws from. Both mains
/// call this ONCE, so the two legs of the macOS run cannot disagree about the
/// instant the batch was rendered at.
func harnessNow(fixturesDir: String) -> Date {
    let path = "\(fixturesDir)/monitor.json"
    guard let data = FileManager.default.contents(atPath: path) else {
        print("FATAL: fixture monitor.json not readable at \(path)")
        exit(2)
    }
    let monitor: MonitorResponse
    do {
        monitor = try JSONDecoder().decode(MonitorResponse.self, from: data)
    } catch {
        print("FATAL: fixture monitor.json did not decode: \(error)")
        exit(2)
    }
    // No usable sample stamp is a FIXTURE defect, not a licence to fall back to
    // the wall clock — that fallback is precisely the defect below.
    guard let raw = monitor.json?.timestamp, raw > 1_000_000_000 else {
        print("FATAL: monitor.json answers with no usable `json.timestamp`, so "
              + "there is no fixture instant to pin to. Refusing the wall "
              + "clock: re-include the sampled timestamp instead.")
        exit(2)
    }
    let now = Date(timeIntervalSince1970: raw)
    print("now: pinned to the fixture's own monitor.json json.timestamp "
          + "(\(raw)) = \(stamp(now)) — NOT the wall clock")
    return now
}

/// A fixture-comparable timestamp (UTC, seconds). Deliberately finer than the
/// `HH:mm` a surface prints: the printed assertion has to be checkable against
/// the JSON by eye.
func stamp(_ date: Date) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.timeZone = TimeZone(identifier: "UTC")
    formatter.dateFormat = "yyyy-MM-dd HH:mm:ss 'UTC'"
    return formatter.string(from: date)
}

/// The six shipped entries, each carrying the pinned clock. One type so the
/// render loop, the stale guard below and `widgetVariants` all draw from the
/// SAME entries — a guard that asked a second builder would prove nothing.
struct HarnessEntries {
    let cluster: ClusterEntry
    let cardsRunning: CardsRunningEntry
    let kanban: KanbanMonitorEntry
    let needsMe: NeedsMeEntry
    let mergeQueue: MergeQueueEntry
    let orchpad: OrchpadEntry
    let orchpadStats: OrchpadEntry
    let node: NodeEntry
    let orchpadNextDue: OrchpadEntry
    let throughput: ThroughputEntry
    let orchpadNextUp: OrchpadEntry
    let orchpadHealth: OrchpadEntry
    let orchpadDashboard: OrchpadEntry
    let temperatures: TemperaturesEntry
    let orchpadBoard: OrchpadEntry
    let orchpadBoardNoLabel: OrchpadEntry

    init(_ f: Fixtures, now: Date) {
        cluster = ClusterEntry(date: now,
                               fleet: FleetProjection(projecting: f.monitor),
                               monitor: ClusterMonitorViewModel.project(f.monitor,
                                                                        now: now),
                               tableData: ClusterMonitorTables.project(f.monitor,
                                                                       now: now),
                               configured: true,
                               paused: false,
                               lockScreen: CLILockScreenMetrics(f.monitor),
                               history: f.history,
                               dataAt: now,
                               refreshMinutes: 30,
                               throughput: ClusterThroughput.series(f.history),
                               now: now)
        cardsRunning = CardsRunningEntry(
            date: now, updatedAt: now,
            projection: CardsRunningProjection(running: f.running, blocked: f.blocked,
                                               now: now),
            ageMinutes: nil, failure: nil,
            configured: true, paused: false, refreshMinutes: 10, now: now)
        kanban = KanbanMonitorEntry(date: now, configured: true,
                                    rows: KanbanBoardRow.rows(from: f.summary),
                                    boardCount: f.summary.board_count,
                                    unreadableBoards: nil,
                                    maxInProgress: f.summary.max_in_progress,
                                    generatedAtRaw: f.summary.generated_at,
                                    failure: nil, partialReason: nil,
                                    ageMinutes: nil, refreshMinutes: 15,
                                    paused: false, now: now)
        needsMe = NeedsMeEntry(date: now, configured: true,
                               feed: NeedsMeFeed.from(f.alerts),
                               failure: nil, partialReason: nil,
                               ageMinutes: nil, refreshMinutes: 15,
                               paused: false, now: now)
        mergeQueue = MergeQueueEntry(date: now, configured: true,
                                     feed: MergeQueueFeed.from(f.mergeQueue),
                                     failure: nil, partialReason: nil,
                                     ageMinutes: nil, refreshMinutes: 15,
                                     paused: false, now: now)
        orchpad = OrchpadEntry(date: now, configured: true,
                               feed: OrchpadFeed.from(f.orchpad),
                               failure: nil, partialReason: nil,
                               ageMinutes: nil, refreshMinutes: 30,
                               paused: false, now: now)
        // The stats surface renders from a 20-item fixture of the SAME wire
        // shape, through the SAME shipped projection + tallies code — the
        // mockup's numbers are projections' outputs, never harness literals.
        orchpadStats = OrchpadEntry(date: now, configured: true,
                                    feed: OrchpadFeed.from(f.orchpadStats),
                                    failure: nil, partialReason: nil,
                                    ageMinutes: nil, refreshMinutes: 30,
                                    paused: false, now: now)
        // The Node surface projects through the SAME NodeReading the shipped
        // provider runs — no scope choice exists in the harness, so the
        // first-up-node fallback is what renders, exactly as on a fresh install.
        node = NodeEntry(date: now, configured: true,
                         reading: NodeReading.project(monitor: f.monitor,
                                                      history: f.history,
                                                      scopeNode: nil),
                         failure: nil, refreshMinutes: 15, paused: false,
                         now: now)
        // The next-due surface renders from a 3-item fixture of the SAME
        // wire: id13 open due 2026-12-07 — the day after the pinned clock
        // — so the shipped projection itself decides 'tomorrow'. The mockup's
        // numbers are projections' outputs, never harness literals.
        orchpadNextDue = OrchpadEntry(date: now, configured: true,
                                      feed: OrchpadFeed.from(f.orchpadNextDue),
                                      failure: nil, partialReason: nil,
                                      ageMinutes: nil, refreshMinutes: 30,
                                      paused: false, now: now)
        // The Throughput surface projects through the SAME
        // ThroughputReading.project the shipped provider runs — its own
        // 1 h history fixture, a distinct answered read, so a frame here
        // never silently shares the cluster arm's different-window answer.
        throughput = ThroughputEntry(date: now, configured: true,
                                     reading: ThroughputReading.project(
                                        history: f.throughput),
                                     failure: nil, refreshMinutes: 30,
                                     paused: false, now: now)
        // The next-up surface renders from a 6-item fixture of the SAME wire:
        // 5 open items spanning P3/P2/P1/nil-priority with due days around
        // the pinned clock, so the shipped projection itself decides which
        // 4 rows and which due words print. No surface numbers are harness
        // literals.
        orchpadNextUp = OrchpadEntry(date: now, configured: true,
                                     feed: OrchpadFeed.from(f.orchpadNextUp),
                                     failure: nil, partialReason: nil,
                                     ageMinutes: nil, refreshMinutes: 30,
                                     paused: false, now: now)
        // The health board renders from a 6-item fixture of the SAME wire:
        // 4 open items spanning P3/P2/P1 (+1 blocked nil-priority, +1 done
        // decoy), so the shipped projections alone decide every printed
        // count. No surface numbers are harness literals.
        orchpadHealth = OrchpadEntry(date: now, configured: true,
                                     feed: OrchpadFeed.from(f.orchpadHealth),
                                     failure: nil, partialReason: nil,
                                     ageMinutes: nil, refreshMinutes: 30,
                                     paused: false, now: now)
        // The dashboard surface renders from an 8-item fixture of the SAME
        // wire: two envelope boards with membership overlap, one unlisted
        // board label, a malformed due, done/doing/review statuses — the
        // shipped OrchpadDashboard/OrchpadStats/OrchpadNextUp projections
        // themselves decide every printed count. No surface numbers are
        // harness literals.
        orchpadDashboard = OrchpadEntry(date: now, configured: true,
                                        feed: OrchpadFeed.from(f.orchpadDashboard),
                                        failure: nil, partialReason: nil,
                                        ageMinutes: nil, refreshMinutes: 30,
                                        paused: false, now: now)
        // The Temperatures surface projects through the SAME
        // TemperaturesReading.project the shipped provider runs — its own
        // 1 h host fixture (4 nodes, peaks served), so the L frames show
        // the four-node budget the projection actually draws.
        temperatures = TemperaturesEntry(date: now, configured: true,
                                         reading: TemperaturesReading.project(
                                            history: f.temperatures),
                                         failure: nil, refreshMinutes: 30,
                                         paused: false, now: now)
        // The Board surface renders from a 9-item fixture of the SAME wire:
        // THREE board labels first-seen in wire order (two drawn, the third
        // cut by groupLimit) AND a no-label row the same budget excludes,
        // so the shipped footer prints BOTH of its clauses — "+1 more
        // boards · +1 more items" — and a truncated group, so the shipped
        // OrchpadBoard projection itself decides the sections, tallies and
        // the "+n more" tails. No surface numbers are harness literals.
        orchpadBoard = OrchpadEntry(date: now, configured: true,
                                    feed: OrchpadFeed.from(f.orchpadBoard),
                                    failure: nil, partialReason: nil,
                                    ageMinutes: nil, refreshMinutes: 30,
                                    paused: false, now: now)
        // Its sibling frame: the cut group is the NO-LABEL one and nothing
        // else (two labelled boards drawn, three unlabelled rows cut, one of
        // them carrying only whitespace), so the footer's ONLY clause is
        // "+3 more items" — the frame that used to print no footer at all
        // while the header counted those three rows.
        orchpadBoardNoLabel = OrchpadEntry(date: now, configured: true,
                                           feed: OrchpadFeed.from(f.orchpadBoardNoLabel),
                                           failure: nil, partialReason: nil,
                                           ageMinutes: nil, refreshMinutes: 30,
                                           paused: false, now: now)
    }

    /// Each kind's OWN staleness verdict, asked of the shipped entry — the
    /// anti-mirror rule: nothing here recomputes a stale rule to check itself.
    var staleness: [(name: String, state: StaleState?)] {
        [("cluster", cluster.c1.stale),
         ("cards-running", cardsRunning.staleState),
         ("kanban-monitor", kanban.staleState),
         ("needs-me", needsMe.staleState),
         ("merge-queue", mergeQueue.staleState),
         ("orchpad", orchpad.staleState),
         ("orchpad-stats", orchpadStats.staleState),
         ("throughput", throughput.staleState),
         ("temperatures", temperatures.staleState),
         ("node", node.staleState),
         ("orchpad-next-due", orchpadNextDue.staleState),
         ("orchpad-next-up", orchpadNextUp.staleState),
         ("orchpad-health", orchpadHealth.staleState),
         ("orchpad-board", orchpadBoard.staleState),
         ("orchpad-board-items-cut", orchpadBoardNoLabel.staleState),
         ("orchpad-dashboard", orchpadDashboard.staleState)]
    }
}

/// THE GUARD. With the clock pinned to the sample's own instant there is no
/// age left to be stale about, so a `stale ·`/`offline ·` label here is never a
/// data condition — it is the harness losing its clock, most plausibly a future
/// fixture bump that moved a surface's stamp past the derivation. It fails the
/// run and prints which surface, because 75 silently dimmed frames are
/// otherwise indistinguishable from 75 good ones: the batch still "PASSED",
/// and the colour scoring that consumes it goes quietly wrong.
func assertPinnedClock(_ entries: HarnessEntries) -> Bool {
    var flagged = 0
    // A stamp BEHIND the pin is a data condition the surfaces are built to
    // print. A stamp AFTER it is not: `ageMinutes` is `max(0, …)`, so a
    // backwards age prints `0 min` — "just now" — with no label to flag. The
    // committed set did exactly that (t_f10a4ab2: monitor.json's numeric
    // `json.timestamp` was 13 h behind the ISO stamps in the same payload), so
    // every duration in the batch read `0s` and this function still said
    // PASSED, because the only defect left was the one the clamp erases.
    var clamped = 0
    for surface in entries.staleness {
        guard let state = surface.state else {
            print("clock: \(surface.name) — no StaleState (a gated surface)")
            continue
        }
        if state.label != nil { flagged += 1 }
        // Its OWN two dates, asked of the shipped entry — not a recomputed
        // age, which would only mirror the rule under test. Equality is
        // honest: three surfaces take the pin AS their dataAt by design.
        let ahead = state.dataAt?.timeIntervalSince(state.now) ?? 0
        if ahead > 0 { clamped += 1 }
        print("clock: \(surface.name) age=\(state.ageMinutes)min "
              + "stale=\(state.isStale) offline=\(state.isOffline) "
              + "dataAt=\(stamp(state.referenceDate)) "
              + "label=\(state.label ?? "none")"
              + (ahead > 0 ? " CLAMPED — dataAt is \(Int(ahead / 60))min "
                           + "AFTER the pin, so the printed age is a lie"
                           : ""))
    }
    guard flagged == 0 else {
        print("FAIL: \(flagged) of \(entries.staleness.count) surfaces would "
              + "render a stale/offline label while pinned to the fixture "
              + "clock — the pin and the fixture stamps no longer agree.")
        return false
    }
    guard clamped == 0 else {
        print("FAIL: \(clamped) of \(entries.staleness.count) surfaces are "
              + "stamped AFTER the pinned clock and age backwards into the "
              + "clamp — no label, no stale flag, and an age printed as 0. "
              + "Re-derive the fixture set to one sample instant (see "
              + "fixtures/README.md).")
        return false
    }
    print("stale-flagged surfaces: 0 of \(entries.staleness.count) against the "
          + "pinned clock — nothing in this batch is dimmed, none clamped")
    return true
}

// ---------------------------------------------------------------------------
// The five shipped widget kinds x the platform's sizes x the five themes.
//
// The size axis calls the SAME per-family view the shipped dispatch switch
// calls (`\.widgetFamily` is a read-only key — a swiftc CLI cannot write it,
// so the dispatch is replicated here, one branch at a time, never a new
// layout: XL reuses the Large body exactly as the widgets' own
// `case .systemLarge, .systemExtraLarge:` does).
// ---------------------------------------------------------------------------

@MainActor
func widgetVariants(_ e: HarnessEntries) -> [(name: String, bySlug: [String: AnyView])] {
    let c = e.cluster
    let cr = e.cardsRunning
    let k = e.kanban
    let n = e.needsMe
    let m = e.mergeQueue
    let o = e.orchpad
    return [
        ("cluster", [
            "s": AnyView(SmallClusterWidget(entry: c)),
            "m": AnyView(MediumClusterWidget(entry: c)),
            "l": AnyView(LargeClusterWidget(entry: c)),
            "xl": AnyView(ExtraLargeClusterWidget(entry: c)),
        ]),
        ("cards-running", [
            "s": AnyView(CardsRunningSmallView(entry: cr)),
            "m": AnyView(CardsRunningMediumView(entry: cr)),
            "l": AnyView(CardsRunningLargeView(entry: cr)),
            "xl": AnyView(CardsRunningLargeView(entry: cr)),
        ]),
        ("kanban-monitor", [
            "s": AnyView(SmallKanbanMonitor(entry: k)),
            "m": AnyView(MediumKanbanMonitor(entry: k)),
            "l": AnyView(LargeKanbanMonitor(entry: k)),
            "xl": AnyView(LargeKanbanMonitor(entry: k)),
        ]),
        ("needs-me", [
            "s": AnyView(SmallNeedsMe(entry: n)),
            "m": AnyView(MediumNeedsMe(entry: n)),
            "l": AnyView(LargeNeedsMe(entry: n)),
            "xl": AnyView(LargeNeedsMe(entry: n)),
        ]),
        ("merge-queue", [
            "s": AnyView(SmallMergeQueue(entry: m)),
            "m": AnyView(MediumMergeQueue(entry: m)),
            "l": AnyView(LargeMergeQueue(entry: m)),
            "xl": AnyView(LargeMergeQueue(entry: m)),
        ]),
        ("orchpad", [
            "s": AnyView(SmallOrchpad(entry: o)),
            "m": AnyView(MediumOrchpad(entry: o)),
            "l": AnyView(LargeOrchpad(entry: o)),
            "xl": AnyView(LargeOrchpad(entry: o)),
        ]),
        // systemSmall is the ONLY shipped stats family (#886 rule): the other
        // slugs render the same small body the widget's own defensive arm
        // answers with, so the size axis proves the ONE layout it ships.
        ("orchpad-stats", [
            "s": AnyView(SmallOrchpadStats(entry: e.orchpadStats)),
            "m": AnyView(SmallOrchpadStats(entry: e.orchpadStats)),
            "l": AnyView(SmallOrchpadStats(entry: e.orchpadStats)),
            "xl": AnyView(SmallOrchpadStats(entry: e.orchpadStats)),
        ]),
        // systemSmall + systemMedium are the shipped Throughput families.
        // The l/xl slugs render the small body the widget's own `default:`
        // arm answers with (#886 rule) — honest, because that arm is what
        // would answer any other ask.
        ("throughput", [
            "s": AnyView(SmallThroughput(entry: e.throughput)),
            "m": AnyView(MediumThroughput(entry: e.throughput)),
            "l": AnyView(SmallThroughput(entry: e.throughput)),
            "xl": AnyView(SmallThroughput(entry: e.throughput)),
        ]),
        // systemLarge is the ONLY shipped Temperatures family; every slug
        // renders the one body the widget's own dispatch answers with
        // (#886 rule), so the size axis proves the ONE layout it ships.
        ("temperatures", [
            "s": AnyView(LargeTemperatures(entry: e.temperatures)),
            "m": AnyView(LargeTemperatures(entry: e.temperatures)),
            "l": AnyView(LargeTemperatures(entry: e.temperatures)),
            "xl": AnyView(LargeTemperatures(entry: e.temperatures)),
        ]),
        // systemSmall is the ONLY shipped Node family. The other slugs render
        // the same small body the widget's own `default:` arm renders —
        // honest, because that arm is what would answer any other ask.
        ("node", [
            "s": AnyView(NodeSmallView(entry: e.node)),
            "m": AnyView(NodeSmallView(entry: e.node)),
            "l": AnyView(NodeSmallView(entry: e.node)),
            "xl": AnyView(NodeSmallView(entry: e.node)),
        ]),
        // systemSmall is the ONLY shipped next-due family (#886 rule): the
        // other slugs render the same small body the widget's own defensive
        // arm answers with, so the size axis proves the ONE layout it ships.
        ("orchpad-next-due", [
            "s": AnyView(SmallOrchpadNextDue(entry: e.orchpadNextDue)),
            "m": AnyView(SmallOrchpadNextDue(entry: e.orchpadNextDue)),
            "l": AnyView(SmallOrchpadNextDue(entry: e.orchpadNextDue)),
            "xl": AnyView(SmallOrchpadNextDue(entry: e.orchpadNextDue)),
        ]),
        // systemMedium is the ONLY shipped next-up family (#886 rule again):
        // the other slugs render the same medium body the widget's own
        // defensive arm answers with, so the size axis proves the ONE
        // layout it ships.
        ("orchpad-next-up", [
            "s": AnyView(MediumOrchpadNextUp(entry: e.orchpadNextUp)),
            "m": AnyView(MediumOrchpadNextUp(entry: e.orchpadNextUp)),
            "l": AnyView(MediumOrchpadNextUp(entry: e.orchpadNextUp)),
            "xl": AnyView(MediumOrchpadNextUp(entry: e.orchpadNextUp)),
        ]),
        // systemMedium is the only shipped family: every slug arm renders
        // the one body, so the size axis proves the ONE layout it ships
        // (the #886 rule).
        ("orchpad-health", [
            "s": AnyView(MediumOrchpadHealth(entry: e.orchpadHealth)),
            "m": AnyView(MediumOrchpadHealth(entry: e.orchpadHealth)),
            "l": AnyView(MediumOrchpadHealth(entry: e.orchpadHealth)),
            "xl": AnyView(MediumOrchpadHealth(entry: e.orchpadHealth)),
        ]),
        // systemLarge is the ONLY shipped board family (#886 rule again):
        // the other slugs render the same large body the widget's own
        // defensive arm answers with, so the size axis proves the ONE
        // layout it ships.
        ("orchpad-board", [
            "s": AnyView(LargeOrchpadBoard(entry: e.orchpadBoard)),
            "m": AnyView(LargeOrchpadBoard(entry: e.orchpadBoard)),
            "l": AnyView(LargeOrchpadBoard(entry: e.orchpadBoard)),
            "xl": AnyView(LargeOrchpadBoard(entry: e.orchpadBoard)),
        ]),
        // The same view over the fixture whose ONLY cut group is the
        // no-label one: the shipped footer's one clause is "+K more items",
        // the sentence this surface used to omit entirely. A separate frame
        // because a group's noun is a data condition, not a size.
        ("orchpad-board-items-cut", [
            "s": AnyView(LargeOrchpadBoard(entry: e.orchpadBoardNoLabel)),
            "m": AnyView(LargeOrchpadBoard(entry: e.orchpadBoardNoLabel)),
            "l": AnyView(LargeOrchpadBoard(entry: e.orchpadBoardNoLabel)),
            "xl": AnyView(LargeOrchpadBoard(entry: e.orchpadBoardNoLabel)),
        ]),
        // systemExtraLarge is the ONLY shipped dashboard family (#886 rule
        // again — and the macos arm's 768x382 xl slug is the mockup frame
        // this surface is drawn for): the other slugs render the same XL
        // body the widget's own defensive arm answers with.
        ("orchpad-dashboard", [
            "s": AnyView(XLDashboard(entry: e.orchpadDashboard)),
            "m": AnyView(XLDashboard(entry: e.orchpadDashboard)),
            "l": AnyView(XLDashboard(entry: e.orchpadDashboard)),
            "xl": AnyView(XLDashboard(entry: e.orchpadDashboard)),
        ]),
    ]
}

/// The w17 clip proof (t_77c710c6, re-anchored by t_544970fb): the L header
/// is the kit's NativeHeader — a THEME-accent (style.accentColor) mark 12pt
/// inside the frame; the S/M headers stay the brand-accent chip. So the
/// scan's reference is EITHER ink, per frame; the geometry proof is
/// unchanged: the topmost accent row can never appear before y = 12pt minus
/// a 4pt tolerance. When the L stack overflowed, the VStack centred the
/// overflow and the mark's top half left the frame — a scan of the first
/// rows caught it exactly. A frame with NO accent at all is the other
/// failure: a lost header.
func clusterHeaderNotClipped(rasterPath: String, scale: CGFloat, style: WidgetStyle) -> String? {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: rasterPath)),
          let img = NSBitmapImageRep(data: data) else {
        return "clip proof could not re-read \(rasterPath)"
    }
    // Read UNTRANSFORMED components: a PNG decoded by NSBitmapImageRep
    // answers colorAt in calibrated space, and Color(red:)-built tokens land
    // there verbatim — a .sRGB re-read gamma-shifts every channel ~0.09
    // (measured, render-probe rule). The mark is a large flat fill, so a
    // 0.12 window is generous, not fragile.
    let brand = NSColor(Theme.Semantic.accent)
    let theme = NSColor(style.accentColor)
    let refs = [(brand.redComponent, brand.greenComponent, brand.blueComponent),
                (theme.redComponent, theme.greenComponent, theme.blueComponent)]
    // The mark lives at the left padding (x = 12pt, 14-16pt wide); scan only
    // the top-left block and only every 2px — a full-frame scan is not needed.
    let xLimit = min(img.pixelsWide, Int(48 * scale))
    let yLimit = min(img.pixelsHigh, Int(48 * scale))
    var firstY = -1
    var rows = 0
    var y = 0
    while y < yLimit {
        var hit = false
        var x = 0
        while x < xLimit && !hit {
            if let p = img.colorAt(x: x, y: y)?.usingColorSpace(.sRGB),
               refs.contains(where: {
                   abs(p.redComponent - $0.0) < 0.12 &&
                   abs(p.greenComponent - $0.1) < 0.12 &&
                   abs(p.blueComponent - $0.2) < 0.12
               }) {
                hit = true
            }
            x += 2
        }
        if hit {
            if firstY < 0 { firstY = y }
            rows += 1
        }
        y += 1
    }
    if firstY < 0 {
        return "no header mark (brand or theme accent) in the top block — the header row is not drawn"
    }
    if CGFloat(firstY) < (12 - 4) * scale {
        return "header mark starts at y=\(firstY)px (< \((12 - 4) * scale)px) — header clipped at the top"
    }
    // The clip signature was a TRUNCATED row profile starting at y=0; a
    // whole mark reads as a full-height block starting inside the padding.
    print("header: mark top y=\(firstY)px, \(rows) accent rows — inside frame")
    return nil
}

@MainActor
func renderWidgets(platform: String, fixturesDir: String, outRoot: String,
                   now: Date) -> Int32 {
    let f = Fixtures.load(from: fixturesDir)
    let entries = HarnessEntries(f, now: now)
    // Before a single frame: the batch is stale-free BY ASSERTION, not by the
    // eye of whoever inspects the PNGs.
    guard assertPinnedClock(entries) else { return 1 }
    let kinds = widgetVariants(entries)
    let sizes = renderSizes()[platform] ?? []

    let themesDir = "\(outRoot)/\(platform)"
    try? FileManager.default.createDirectory(atPath: themesDir,
                                             withIntermediateDirectories: true)

    var written = 0
    var failures = 0
    for theme in AppTheme.allCases {
        let style = themedStyle(theme)
        let themeDir = "\(themesDir)/\(theme.rawValue)"
        try? FileManager.default.createDirectory(atPath: themeDir,
                                                 withIntermediateDirectories: true)
        for spec in sizes {
            for (name, bySlug) in kinds {
                guard let view = bySlug[spec.slug] else {
                    failures += 1
                    print("FAIL: \(name) has no variant for size \(spec.slug)")
                    continue
                }
                let themed = themedSurface(view, theme, style)
                let out = renderPNG(name: "\(name)-\(spec.slug)", view: themed,
                                    size: spec.size, scale: RENDER_SCALE, outDir: themeDir)
                if let r = out, r.bytes > 0,
                   r.wide == Int(spec.size.width * RENDER_SCALE),
                   r.high == Int(spec.size.height * RENDER_SCALE) {
                    written += 1
                    // The w17 clip proof (t_77c710c6), asked only where a
                    // header is drawn: cluster renders one at every size,
                    // Temperatures only in its data body — the s/m slugs of
                    // this systemLarge-only surface answer with the gate
                    // pane, and a gate pane has no brand chip by design.
                    if name == "cluster"
                        || (name == "temperatures" && spec.slug == "l"),
                       let clip = clusterHeaderNotClipped(
                        rasterPath: r.path, scale: RENDER_SCALE, style: style) {
                        failures += 1
                        print("FAIL: \(name)-\(spec.slug)/\(theme.rawValue): \(clip)")
                    }
                } else {
                    failures += 1
                    print("FAIL: \(name)-\(spec.slug)/\(theme.rawValue) "
                          + "did not render at the requested pixel size")
                }
            }
        }
    }
    print("widgets: \(written) written, \(failures) failed — "
          + "\(kinds.count) kinds x \(sizes.count) sizes x \(AppTheme.allCases.count) themes")
    if failures > 0 {
        print("RENDER HARNESS WIDGETS FAILED")
        return 1
    }
    let want = kinds.count * sizes.count * AppTheme.allCases.count
    if written != want {
        print("RENDER HARNESS WIDGETS FAILED — \(written) written, expected \(want)")
        return 1
    }
    return 0
}
