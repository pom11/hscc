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
    static func footerStatus(mergeQueue: MergeQueueFeed?,
                             mergeQueueFailure: String?,
                             autodownEnabled: Bool?) -> String {
        let queue: String
        if let feed = mergeQueue, mergeQueueFailure == nil {
            queue = feed.queued > 0 ? "merge queue \(feed.queued)" : "merge queue empty"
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
