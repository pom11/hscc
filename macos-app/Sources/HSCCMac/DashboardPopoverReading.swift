import Foundation

// ===========================================================================
// The trimmed popover's (wave B2) numeric readings, projected from the SAME
// payloads the full surfaces use. Foundation-only on purpose, like
// `DashboardFleetReading.swift`: no Color, no SwiftUI, so a harness can
// compile and run exactly what the shipped popover runs.
//
// THREE RULES, each copied from a rule this app already enforces:
//
//   1. Numbers come from the wire, never from a formatted cell. The queue
//      sums read `ServingRow.running/waiting/gen_tps` — the parsed doubles
//      and ints the route itself sends — not the CLI strings the serving
//      table prints. That is the same "never re-derive from formatted
//      strings" rule `MenuBarFleet.Stats.project` states.
//   2. "Not told" stays nil and draws `-` (§6 rule 1). No host reported a
//      slot pair is nil slots; a monitor body with no `serving` array at all
//      is nil waiting and nil tok/s, which is a different sentence from a
//      serving section that summed to 0.
//   3. No address is drawn. The per-node map is KEYED by the wire host string
//      — the same identity the host rows use — and keys are never rendered;
//      every label the popover prints is the `.NNN`-tail rule
//      (`MonitorNode.shortTail` / `displayLabel`) the rest of the app draws by.
// ===========================================================================

/// One host's serving queue, summed over that node's wire rows.
struct PopoverNodeQueue: Equatable {
    let run: Int?
    let wait: Int?
}

/// The Nodes section's one line: `8/20 slots · 0 waiting · 42 tok/s`.
/// Each half is independently nil — the view drops a nil part with its
/// separator rather than printing `0` or `?` for a read that said nothing.
struct PopoverSummaryLine: Equatable {
    let slotsBusy: Int?
    let slotsTotal: Int?
    let waiting: Int?
    let tokPerS: Double?

    static let noAnswer = PopoverSummaryLine(slotsBusy: nil, slotsTotal: nil,
                                             waiting: nil, tokPerS: nil)
}

/// The popover's board line: one row per board the operator can still act on.
struct PopoverBoardRow: Equatable, Identifiable {
    let board: String
    let running: Int
    let ready: Int
    let blocked: Int

    var id: String { board }
}

// MARK: - Node-tile display projection (mockup w01)

/// GPU load band — the mockup's `gcol`: busy from 90 %, warn from 50 %,
/// calm below. Paint only: the number is always printed beside the colour.
/// `.unknown` is the not-told reading (§6 rule 1) and paints muted, never calm.
enum PopoverLoadBand: Equatable {
    case calm, warn, busy, unknown
}

/// Temperature band — the mockup's `tcol`: hot from 75 °, warn from 65 °,
/// cool below. Same paint-only rule as `PopoverLoadBand`.
enum PopoverHeatBand: Equatable {
    case cool, warn, hot, unknown
}

/// One tile's DISPLAY strings, formatted by the popover's own w01 shapes
/// ("96%", "68°", "15 W", ".244") rather than the CLI cells: the CLI prints
/// "96", "68 C" and "41.20 W", forms the 360 pt pane's mockup rejects. The
/// numbers are still the wire's (`CLIMonitorHostRow`'s parsed doubles), never
/// re-derived from a formatted string (rule 1).
struct PopoverNodeTileReading: Equatable {
    /// The `.NNN` tail (`MonitorNode.shortTail`) — the mockup names a tile by
    /// the dot-prefixed octet, the same tail the serving-row pairing uses.
    let name: String
    let gpuText: String
    let loadBand: PopoverLoadBand
    let tempText: String
    let heatBand: PopoverHeatBand
    let wattsText: String
}

enum PopoverNodeReading {
    // The mockup's band boundaries, named so the view never carries a
    // threshold. Display bands, not hardware specs.
    static let loadWarnPct = 50.0
    static let loadBusyPct = 90.0
    static let heatWarnC = 65.0
    static let heatHotC = 75.0

    static func nodeTile(from row: CLIMonitorHostRow) -> PopoverNodeTileReading {
        PopoverNodeTileReading(
            name: MonitorNode.shortTail(row.host),
            gpuText: value(row.gpuUtilPct) { String(format: "%.0f%%", $0) },
            loadBand: loadBand(row.gpuUtilPct),
            tempText: value(row.gpuTempC) { String(format: "%.0f°", $0) },
            heatBand: heatBand(row.gpuTempC),
            wattsText: value(row.gpuPowerW) { String(format: "%.0f W", $0) })
    }

    static func loadBand(_ pct: Double?) -> PopoverLoadBand {
        guard let pct else { return .unknown }
        if pct >= loadBusyPct { return .busy }
        if pct >= loadWarnPct { return .warn }
        return .calm
    }

    static func heatBand(_ c: Double?) -> PopoverHeatBand {
        guard let c else { return .unknown }
        if c >= heatHotC { return .hot }
        if c >= heatWarnC { return .warn }
        return .cool
    }

    /// Per-node role, from that node's own serving rows (rule 1 — read, not
    /// invented): a node running the orchestrator backend is `orch`, a node
    /// serving any other model is `worker`, and a node with no serving row
    /// has NO answer and prints nothing — the rule `FleetNodeLine.isOrchestrator`
    /// states ("no match means no mark, never an invented role").
    /// Keyed by the wire host string, identity only (rule 3), exactly like
    /// `queuesByNode`.
    static func roles(from monitor: MonitorResponse?) -> [String: String] {
        guard let monitor, !monitor.isDegraded, let rows = monitor.serving else { return [:] }
        var serving: Set<String> = []
        var orchestrators: Set<String> = []
        for row in rows {
            guard let node = row.node, !node.isEmpty else { continue }
            serving.insert(node)
            if row.model?.lowercased().contains("orchestrator") == true {
                orchestrators.insert(node)
            }
        }
        var roles: [String: String] = [:]
        for node in serving {
            roles[node] = orchestrators.contains(node) ? "orch" : "worker"
        }
        return roles
    }

    /// nil is the dash, never a formatted zero (§6 rule 1).
    private static func value(_ v: Double?, _ format: (Double) -> String) -> String {
        v.map(format) ?? CLIMonitorFormat.dash
    }
}

enum PopoverFleetReading {
    /// The fleet line. Slots count only hosts the route gave BOTH halves of a
    /// slot pair for (busy without a denominator would be a bare count; a
    /// denominator built from half-reported hosts would be wrong); waiting and
    /// tok/s exist only when the route sent a serving array at all.
    static func summary(from monitor: MonitorResponse?) -> PopoverSummaryLine {
        guard let monitor, !monitor.isDegraded else { return .noAnswer }
        var busy = 0, total = 0, counted = 0
        for node in monitor.nodes {
            guard let used = node.used_slots, let free = node.free_slots else { continue }
            busy += used
            total += used + free
            counted += 1
        }
        let serving = monitor.serving
        return PopoverSummaryLine(
            slotsBusy: counted > 0 ? busy : nil,
            slotsTotal: counted > 0 ? total : nil,
            waiting: serving.map { rows in rows.reduce(0) { $0 + ($1.waiting ?? 0) } },
            tokPerS: serving.map { rows in rows.reduce(0.0) { $0 + ($1.gen_tps ?? 0) } })
    }

    /// Per-node run/wait, keyed by the wire host string (identity only, rule 3).
    /// A node with rows but every `running` nil reads nil, not 0 — the same
    /// "not told is not zero" line the serving table draws with `-`.
    static func queuesByNode(from monitor: MonitorResponse?) -> [String: PopoverNodeQueue] {
        guard let monitor, !monitor.isDegraded, let rows = monitor.serving else { return [:] }
        var runs: [String: (sum: Int, seen: Int)] = [:]
        var waits: [String: (sum: Int, seen: Int)] = [:]
        for row in rows {
            guard let node = row.node, !node.isEmpty else { continue }
            if let run = row.running {
                runs[node] = ((runs[node]?.sum ?? 0) + run, (runs[node]?.seen ?? 0) + 1)
            }
            if let wait = row.waiting {
                waits[node] = ((waits[node]?.sum ?? 0) + wait, (waits[node]?.seen ?? 0) + 1)
            }
        }
        let keys = Set(runs.keys).union(waits.keys)
        return Dictionary(uniqueKeysWithValues: keys.map { node in
            (node, PopoverNodeQueue(run: runs[node].map { $0.sum },
                                    wait: waits[node].map { $0.sum }))
        })
    }

    /// The board rows: the `/v1/mobile/summary` boards reduced to the three
    /// counts the trimmed popover prints, boards whose three are all zero
    /// dropped (a row of zeros is the mockup's "non-zero boards only" rule),
    /// and a board whose counts never arrived dropped entirely — the section
    /// says nothing it cannot support.
    static func boardRows(from summary: MobileSummaryResponse?) -> [PopoverBoardRow] {
        (summary?.boards ?? []).compactMap { board in
            guard let counts = board.counts else { return nil }
            guard counts.running + counts.ready + counts.blocked > 0 else { return nil }
            return PopoverBoardRow(board: board.board,
                                   running: counts.running,
                                   ready: counts.ready,
                                   blocked: counts.blocked)
        }
    }

    /// The footer's left sentence: the merge queue's state and the autodown
    /// switch's. Every part is tri-state (on / off / not-told renders `-`),
    /// owned here as one Copy site so the popover says it exactly once.
    /// `mergeQueueQueued` is nil when the feed never answered (a view passes
    /// `snapshot.mergeQueue.map(\.queued)`, never the feed object — this file
    /// stays free of the WidgetDataClient type graph).
    static func footerStatus(mergeQueueQueued: Int?,
                             mergeQueueFailure: String?,
                             autodownEnabled: Bool?) -> String {
        let queue: String
        if let queued = mergeQueueQueued, mergeQueueFailure == nil {
            queue = queued > 0 ? "merge queue \(queued)" : "merge queue empty"
        } else {
            queue = "merge queue -"
        }
        let autodown: String
        switch autodownEnabled {
        case .some(true): autodown = "autodown on"
        case .some(false): autodown = "autodown off"
        case nil: autodown = "autodown -"
        }
        return "\(queue) · \(autodown)"
    }
}
