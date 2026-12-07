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
    let alerts: AlertsLite
    let mergeQueue: MergeQueueLite
    let summary: MobileSummaryResponse
    let orchpad: OrchpadLite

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
            alerts: decode(AlertsLite.self, "alerts.json"),
            mergeQueue: decode(MergeQueueLite.self, "merge_queue.json"),
            summary: decode(MobileSummaryResponse.self, "mobile_summary.json"),
            orchpad: decode(OrchpadLite.self, "orchpad.json"))
    }
}

let FIXED_DATE = Date(timeIntervalSince1970: 1_796_500_000)

func clusterEntry(_ f: Fixtures) -> ClusterEntry {
    let fleet = FleetProjection(projecting: f.monitor)
    let monitor = ClusterMonitorViewModel.project(f.monitor)
    return ClusterEntry(date: FIXED_DATE,
                        fleet: fleet,
                        monitor: monitor,
                        tableData: ClusterMonitorTables.project(f.monitor),
                        configured: true,
                        paused: false,
                        lockScreen: CLILockScreenMetrics(f.monitor),
                        history: f.history,
                        dataAt: FIXED_DATE,
                        refreshMinutes: 30,
                        throughput: ClusterThroughput.series(f.history))
}

func cardsRunningEntry(_ f: Fixtures) -> CardsRunningEntry {
    CardsRunningEntry(date: FIXED_DATE, updatedAt: FIXED_DATE,
                      projection: CardsRunningProjection(running: f.running,
                                                         blocked: nil, now: FIXED_DATE),
                      ageMinutes: nil, failure: nil,
                      configured: true, paused: false, refreshMinutes: 10)
}

func kanbanEntry(_ f: Fixtures) -> KanbanMonitorEntry {
    KanbanMonitorEntry(date: FIXED_DATE, configured: true,
                       rows: KanbanBoardRow.rows(from: f.summary),
                       boardCount: f.summary.board_count,
                       unreadableBoards: nil,
                       maxInProgress: f.summary.max_in_progress,
                       generatedAtRaw: f.summary.generated_at,
                       failure: nil, partialReason: nil,
                       ageMinutes: nil, refreshMinutes: 15, paused: false)
}

func needsMeEntry(_ f: Fixtures) -> NeedsMeEntry {
    NeedsMeEntry(date: FIXED_DATE, configured: true,
                 feed: NeedsMeFeed.from(f.alerts),
                 failure: nil, partialReason: nil,
                 ageMinutes: nil, refreshMinutes: 15, paused: false)
}

func mergeQueueEntry(_ f: Fixtures) -> MergeQueueEntry {
    MergeQueueEntry(date: FIXED_DATE, configured: true,
                    feed: MergeQueueFeed.from(f.mergeQueue),
                    failure: nil, partialReason: nil,
                    ageMinutes: nil, refreshMinutes: 15, paused: false)
}

func orchpadEntry(_ f: Fixtures) -> OrchpadEntry {
    OrchpadEntry(date: FIXED_DATE, configured: true,
                 feed: OrchpadFeed.from(f.orchpad),
                 failure: nil, partialReason: nil,
                 ageMinutes: nil, refreshMinutes: 30, paused: false)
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
func widgetVariants(_ f: Fixtures) -> [(name: String, bySlug: [String: AnyView])] {
    let c = clusterEntry(f)
    let cr = cardsRunningEntry(f)
    let k = kanbanEntry(f)
    let n = needsMeEntry(f)
    let m = mergeQueueEntry(f)
    let o = orchpadEntry(f)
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
    ]
}

@MainActor
func renderWidgets(platform: String, fixturesDir: String, outRoot: String) -> Int32 {
    let f = Fixtures.load(from: fixturesDir)
    let kinds = widgetVariants(f)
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
