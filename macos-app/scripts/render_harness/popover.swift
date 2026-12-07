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
// The dropdown body still reads `Theme.Semantic` (the un-themed shipped
// look): B-wave cards make surfaces token-driven. Here the theme reaches the
// render as its backdrop + font design, exactly as it does for widgets —
// the theme axis of this harness is the token layer, and a theme that a
// surface does not consume yet is a fact to report, not to fake.
// ===========================================================================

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
                                 clusterName: "Sample cluster")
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
                                     actionsPinnedOpen: true)
            .environmentObject(SparkleUpdater())
            .padding(.vertical, 2)
            .background(themeBackdrop(tokens))
            .fontDesign(tokens.fontDesign)
        let openOut = renderPNG(name: "popover-actions", view: openView, size: nil,
                                scale: RENDER_SCALE, outDir: themeDir)
        if let r = openOut, r.bytes > 0, r.wide >= 720, r.high > 200 {
            actionsWritten += 1
        } else {
            failures += 1
            print("FAIL: popover-actions/\(theme.rawValue) did not render")
        }
    }
    print("popover: \(written) written, \(failures) failed — 1 surface x "
          + "\(AppTheme.allCases.count) themes (+ \(actionsWritten) pinned-open action frames)")
    return failures == 0 && written == AppTheme.allCases.count
        && actionsWritten == AppTheme.allCases.count ? 0 : 1
}
