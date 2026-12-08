import AppKit
import Foundation
import SwiftUI

// ===========================================================================
// popover.swift — the macOS tree's popover leg of the batch render harness.
//
// Renders the shipped menu-bar dropdown (`DashboardView`) x the five themes
// to <OUT>/macos/<theme>/popover.png at the dropdown's natural size.
//
// Two seams, both measured by render_probe_check, both supplied here and
// nowhere else:
//   * asset-catalog images do NOT resolve in a swiftc-built CLI, so the
//     header glyph is INJECTED (`headerIcon: Image(systemName:)`);
//   * the live view drives a polling `DashboardMonitor` over
//     `WidgetDataClient`, so the harness uses the monitor's
//     `init(fixedSnapshot:)` and feeds every section from the committed
//     fixtures — the SAME projections `DashboardMonitor.refresh()` runs on a
//     live answer, just with the client removed, never a second formatting
//     rule and never a request.
//
// The dropdown body is token-driven (the B-wave rule, popover.swift's own
// header states it): its theme resolves through the shipped `themeOverride`
// seam, so every surface in a frame reads the theme the loop names — a
// light theme can never render a dark floating surface. The pre-seam renders
// did exactly that (every body resolved to the DEFAULT theme, because a
// swiftc CLI has no App Group to read), which is the defect t_7ab2ca7c
// pixel-proves fixed. The `popover-actions` leg additionally samples the
// panel's padding band and refuses a frame whose ink is not its own theme.
// ===========================================================================

/// Read ONE pixel of a written raster, UNTRANSFORMED. Measured colour trap:
/// the PNG decodes back as calibrated RGB and `Color(red:g:b:)` — how every
/// token is built — lands in it verbatim, so `colorAt(...)`'s raw components
/// are the number to compare; calling `usingColorSpace(.sRGB)` here would
/// apply a second gamma on top of an already-correct value and every exact
/// claim would read false. Returns 0...1 components.
func samplePixel(_ raster: Raster, x: Int, y: Int) -> (Double, Double, Double)? {
    guard let data = try? Data(contentsOf: URL(fileURLWithPath: raster.path)),
          let rep = NSBitmapImageRep(data: data),
          let c = rep.colorAt(x: x, y: y) else {
        return nil
    }
    return (Double(c.redComponent), Double(c.greenComponent), Double(c.blueComponent))
}

/// A pixel snapped to its 8-bit byte triple as `#RRGGBB`, for a Set and for
/// the failure line. The distinctness pass tolerates rounding, nothing
/// coarser — two themes one byte apart on one channel are still two themes.
func quantize255(_ rgb: (Double, Double, Double)) -> String {
    String(format: "#%02X%02X%02X",
           Int((rgb.0 * 255).rounded()), Int((rgb.1 * 255).rounded()),
           Int((rgb.2 * 255).rounded()))
}

@MainActor
func fixtureSnapshot(fixturesDir: String, now: Date) -> DashboardSnapshot {
    func json<T: Decodable>(_ type: T.Type, _ name: String) -> T {
        let path = "\(fixturesDir)/\(name)"
        guard let data = FileManager.default.contents(atPath: path) else {
            print("FATAL: fixture \(name) not readable at \(path)")
            exit(2)
        }
        do {
            return try JSONDecoder().decode(type, from: data)
        } catch {
            print("FATAL: fixture \(name) did not decode: \(error)")
            exit(2)
        }
    }

    let monitor = json(MonitorResponse.self, "monitor.json")
    let status = json(ClusterStatusResponse.self, "status.json")
    let history = json(ClusterHistoryResponse.self, "history.json")
    let running = json(KanbanRunningLite.self, "running_cards.json")
    let summary = json(MobileSummaryResponse.self, "mobile_summary.json")
    let projects = json(ProjectsLite.self, "projects.json")
    let alerts = json(AlertsLite.self, "alerts.json")
    let mergeQueue = json(MergeQueueLite.self, "merge_queue.json")
    let autoscale = json(AutodownStatusResponse.self, "autoscale.json")

    // The assembly order and projections are refresh()'s, line for line:
    // autotdown state, fleet verdict + CLI tables + fleet stats, status
    // panel, history, running cards, board totals, projects, alerts, queue.
    var snap = DashboardSnapshot()
    snap.configured = true
    let autoState: String? = autoscale.state
    switch autoState?.lowercased() {
    case "up", "serving": snap.clusterState = .serving
    case "waking": snap.clusterState = .waking
    case "down": snap.clusterState = .down
    default: snap.clusterState = .unknown
    }
    snap.fleetVerdict = FleetVerdict(rows: FleetProjection(projecting: monitor)?.nodes)
    if let hosts = monitor.json?.hosts, !hosts.isEmpty {
        let ids = Set(hosts.flatMap { $0.workloads ?? [] }.compactMap { $0.cluster_id })
        snap.modelCount = ids.count
    }
    // Pinned like every other projection in either arm (t_b77aabd9): `now`
    // reaches `CLIMonitorServingRow(row:parked:now:)`; no host here is
    // parked, so this changes no pixel today — it removes the one way a
    // future parked-host fixture could age against the wall clock.
    let view = ClusterMonitorViewModel.project(monitor, now: now)
    snap.monitorResponse = monitor
    // The tile's parked-node verdicts age against `now`; passed explicitly so
    // the dropdown cannot state a parked minute count against the wall clock.
    snap.fleetTile = DashboardFleetReading.tile(from: view, response: monitor,
                                                now: now)
    snap.fleetEmptyText = monitor.speak
    snap.fleetStats = MenuBarFleet.Stats.project(view)
    snap.statusPanel = ClusterStatusReading.panel(status: status,
                                                  hosts: monitor.json?.hosts)
    snap.statusError = status.error
    snap.history = DashboardHistory(response: history)
    // The B2 trimmed-popover projections, same calls refresh() makes.
    snap.autodownEnabled = autoscale.enabled
    snap.popoverSummary = PopoverFleetReading.summary(from: monitor)
    snap.popoverQueues = PopoverFleetReading.queuesByNode(from: monitor)
    snap.popoverRoles = PopoverNodeReading.roles(from: monitor)
    snap.popoverBoards = PopoverFleetReading.boardRows(from: summary)
    snap.popoverBoardsOmitted = summary.omitted_boards
    snap.running = CardsRunningProjection(running: running, blocked: nil,
                                          now: now)
    snap.boardTotals = BoardTotals(summary: summary)
    snap.projectCount = projects.count ?? projects.projects.count
    snap.projects = projects.rows(limit: 6)
    snap.needsMe = NeedsMeFeed.from(alerts)
    snap.mergeQueue = MergeQueueFeed.from(mergeQueue)
    // The dropdown's own clock fields, pinned like every other arm's: the
    // header prints `lastRefresh`, and an aged `menuBarDataAt` behind
    // `menuBarStale` is what dims a retained menu-bar number.
    snap.lastRefresh = now
    snap.menuBarDataAt = now
    return snap
}

@MainActor
func renderPopover(fixturesDir: String, outRoot: String, now: Date) -> Int32 {
    let snap = fixtureSnapshot(fixturesDir: fixturesDir, now: now)
    // Checked, not assumed: the one flag that dims this surface is
    // `menuBarStale`, and a harness that set it would print a dropdown of
    // half-faded numbers under the same "PASSED" banner.
    guard !snap.menuBarStale else {
        print("FAIL: popover: the fixture snapshot sets `menuBarStale` — "
              + "a dimmed dropdown is not a colour sample.")
        return 1
    }
    print("popover: now=\(stamp(now)) — lastRefresh=\(stamp(snap.lastRefresh ?? .distantPast)) "
          + "menuBarDataAt=\(stamp(snap.menuBarDataAt ?? .distantPast)) "
          + "menuBarStale=false")
    let monitor = DashboardMonitor(fixedSnapshot: snap)

    // The age-chip copy this render draws, at the snapshot's own clock
    // (t_c7100c8d). Printed for the record: a wall-clock chip is a
    // different number on every render day; a snapshot-clocked chip is the
    // same number every run, and it is the value the shipped view now
    // computes, through the view's own `dataClock`, not a copy of the rule.
    let chipClock = DashboardView.dataClock(in: snap)
    let chips = (snap.needsMe?.items.prefix(3) ?? [])
        .map { $0.ageLabel(now: chipClock) }
        .joined(separator: " ")
    print("popover: age chips @ \(chipClock.formatted(date: .omitted, time: .shortened)) -> \(chips)")

    var written = 0
    var actionsWritten = 0
    var failures = 0
    // The band-sample per theme, in file order for the distinctness pass.
    var bandSamples: [(theme: String, rgb: (Double, Double, Double))] = []
    // BEFORE pixels, the non-vacuity half of the claim: each theme's
    // opaque bg2 must differ from every other, or "the panel samples its
    // own theme" could never distinguish those two frames. Graphite's bg2
    // is translucent by design (the frosted-glass reference), so it is
    // exempt from exactness here — and from the exact match below — and
    // covered instead by the pairwise-distinct SAMPLES pass, whose
    // pre-seam witness is this: without `themeOverride` every frame
    // resolves to the default theme and the samples collide by identity.
    var bg2Refs: [(theme: String, rgb: (Double, Double, Double), opaque: Bool)] = []
    for t in AppTheme.allCases {
        let (r, g, b, a) = components(t.tokens.bg2)
        let opaque = a > 0.99
        for prev in bg2Refs where prev.opaque && opaque {
            if abs(r - prev.rgb.0) < 2.0 / 255, abs(g - prev.rgb.1) < 2.0 / 255,
               abs(b - prev.rgb.2) < 2.0 / 255 {
                print("FAIL: themes \(prev.theme)/\(t.rawValue) share an opaque bg2 — "
                      + "the panel sample cannot tell those frames apart")
                return 1
            }
        }
        bg2Refs.append((t.rawValue, (r, g, b), opaque))
    }
    for theme in AppTheme.allCases {
        let tokens = theme.tokens
        let themeDir = "\(outRoot)/macos/\(theme.rawValue)"
        try? FileManager.default.createDirectory(atPath: themeDir,
                                                 withIntermediateDirectories: true)
        // Injected glyph (SF Symbol): the asset-catalog `MenuBarIcon` answers
        // nil in a swiftc CLI. Injected fixture cluster name: the live
        // `settings.activeCluster` is the operator's, never a harness input.
        // The footer/badge branch reads `updates` unconditionally, so the
        // instance must be injected even though a harness render never taps
        // a button and its availableVersion stays nil: under the swiftc
        // build (no canImport(Sparkle)) the class is a trivially-empty
        // ObservableObject — no controller, no timer, no network.
        let view = DashboardView(dashboard: monitor,
                                 headerIcon: Image(systemName: "h.square.fill"),
                                 clusterName: "Sample cluster",
                                 themeOverride: theme)
            .environmentObject(SparkleUpdater())
            .padding(.vertical, 2)
            .background(themeBackdrop(tokens))
            .fontDesign(tokens.fontDesign)
        // Natural size: no frame. The dropdown's own
        // `.frame(width: 360)` + section stack decide the height, so the
        // render proves what the fixture fleet actually occupies.
        let out = renderPNG(name: "popover", view: view, size: nil,
                            scale: RENDER_SCALE, outDir: themeDir)
        if let r = out, r.bytes > 0, r.wide >= 720, r.high > 200 {
            written += 1
        } else {
            failures += 1
            print("FAIL: popover/\(theme.rawValue) did not render a full dropdown")
        }
        // The gear's actions panel, pinned open (t_c728f7e0): the footer
        // carries no native row any more, so the four actions are only
        // reachable behind the gear — and a CLI render cannot tap. The
        // view's own `actionsPinnedOpen` seam draws the shipped panel, so
        // its copy (Settings…, Refresh, the update check, Quit) has a
        // frame like every other claim this harness makes.
        let openView = DashboardView(dashboard: monitor,
                                     headerIcon: Image(systemName: "h.square.fill"),
                                     clusterName: "Sample cluster",
                                     actionsPinnedOpen: true,
                                     themeOverride: theme)
            .environmentObject(SparkleUpdater())
            .padding(.vertical, 2)
            .background(themeBackdrop(tokens))
            .fontDesign(tokens.fontDesign)
        let openOut = renderPNG(name: "popover-actions", view: openView, size: nil,
                                scale: RENDER_SCALE, outDir: themeDir)
        if let r = openOut, r.bytes > 0, r.wide >= 720, r.high > 200 {
            actionsWritten += 1
            // The pixel claim (t_7ab2ca7c): a point inside the panel's
            // BOTTOM PADDING BAND must read this theme's own ink. The band
            // is empty by construction (`sm` of padding under the last
            // row), so the sample can never land on a glyph — and it sits
            // 80 px inside the panel's right edge, clear of the largest
            // corner radius (22 pt = 44 px) and clear of the 1 px stroke.
            // Geometry: the render tree is the view (width 360, frame's
            // own) + 2 pt of outer vertical padding, at RENDER_SCALE 2;
            // the panel's bottom edge sits xl(24)+2 pt above the render's,
            // its right edge sm(8) inside it.
            if let band = samplePixel(r, x: r.wide - 96, y: r.high - 61) {
                bandSamples.append((theme.rawValue, band))
                if let ref = bg2Refs.first(where: { $0.theme == theme.rawValue }),
                   ref.opaque {
                    let d = max(abs(band.0 - ref.rgb.0), abs(band.1 - ref.rgb.1),
                                abs(band.2 - ref.rgb.2))
                    if d > 3.0 / 255 {
                        failures += 1
                        print("FAIL: popover-actions/\(theme.rawValue): panel band reads "
                              + "(\(band.0), \(band.1), \(band.2)) — not this theme's bg2 "
                              + "(\(ref.rgb.0), \(ref.rgb.1), \(ref.rgb.2)); a mismatch here "
                              + "is the dark-panel-on-a-light-theme defect, unmasked.")
                    }
                }
            } else {
                failures += 1
                print("FAIL: popover-actions/\(theme.rawValue): band sample point unreadable")
            }
        } else {
            failures += 1
            print("FAIL: popover-actions/\(theme.rawValue) did not render")
        }
    }
    // The graphite clause, stated as a fact about the SAMPLES rather than a
    // recomposited colour: five frames from five themes that all resolve
    // their surfaces per-theme must yield five different band reads. Pre-
    // seam this pass could not exist — every band was the default theme's,
    // byte for byte.
    let distinct = Set(bandSamples.map {
        quantize255($0.rgb)
    })
    if distinct.count != bandSamples.count {
        failures += 1
        print("FAIL: popover-actions band samples are not theme-distinct: "
              + bandSamples.map { "\($0.theme)=\(quantize255($0.rgb))" }.joined(separator: " "))
    }
    print("popover: \(written) written, \(failures) failed — 1 surface x "
          + "\(AppTheme.allCases.count) themes (+ \(actionsWritten) pinned-open action frames)")
    return failures == 0 && written == AppTheme.allCases.count
        && actionsWritten == AppTheme.allCases.count ? 0 : 1
}
