import Foundation

// ---------------------------------------------------------------------------
// OrchpadDashboard.swift — the "Pad dashboard" surface's board roster.
//
// The XL surface draws the pad as a DASHBOARD: a summary column (the w11
// `OrchpadStats.project` tallies, reused verbatim), a NEXT-UP column (the
// w13 `OrchpadNextUp` ranking, reused verbatim), and between them THIS
// surface's own projection — a ROSTER of the pad's boards, one row each,
// counted over every item that belongs to the board.
//
// MEMBERSHIP, not first-board. The w15 "Board" surface groups rows by an
// item's FIRST label because it draws the rows themselves, and a row drawn
// twice would read as two items. This surface draws only COUNTS, and a
// pad item filed on two boards is genuinely ONE item on each of them — so
// it counts under both, and `total` is the number of items a board lists,
// never a fleet-wide unique count. Two boards' tallies may therefore
// overlap; no row is ever double-drawn here because no row is drawn.
//
// HONESTY RULES.
//   * Board names come from the envelope's own `boards` array, in the
//     envelope's order, verbatim — never a name collected off the items,
//     never translated, merged, or invented. An item filed under a name
//     the envelope does not list counts nowhere: the roster is the
//     envelope's list, and inventing a row for an unlisted name would
//     claim a board the pad did not answer with.
//   * Every board in the envelope is drawn (`rosterLimit` is a display
//     budget the envelope's `stats.pads` never bounds — a truncation tail
//     `hiddenBoards` says so out loud when a pad outgrows the frame).
//   * "N due" counts OPEN members with a PARSEABLE `yyyy-MM-dd` day —
//     `OrchpadStats.dueDate` reused, the #903 no-guess parse, so no
//     surface in the family ever counts a malformed date.
//   * A count with no field: the mockup's per-board "2/11" bar and the
//     15-day Activity chart need history the wire never serves — not
//     drawn, anywhere on this surface (the card's own rule).
// ---------------------------------------------------------------------------

/// One board's roster row: the label plus the counts over its MEMBERS.
struct OrchpadDashboardBoard: Equatable, Sendable {
    /// The board label, verbatim from the envelope's `boards` array.
    let name: String
    /// Items carrying this label (membership — an item on two boards is a
    /// member of both).
    let total: Int
    /// Done members.
    let done: Int
    /// Open members (`total − done` — the same subtraction the summary's
    /// open count makes, stated per board).
    let open: Int
    /// Open members with a PARSEABLE due day.
    let due: Int
}

enum OrchpadDashboard {
    /// Roster rows one frame draws. The XL column fits 8 one-line rows
    /// between its header and the stamp; a pad with more boards shows 8
    /// and the tail line says how many are hidden — a budget, never a
    /// claim the pad has eight boards.
    static let rosterLimit = 8

    /// The one roster projection: the envelope's board names, in the
    /// envelope's order, each counted over the items that carry it. The
    /// count is a scan over the full item list per board (a board list is
    /// a pad's handful, not a fleet), so no intermediate index can drift
    /// from the membership rule.
    static func roster(boards: [String], items: [OrchpadItemRow],
                       calendar: Calendar = .current) -> [OrchpadDashboardBoard] {
        boards.prefix(rosterLimit).map { name in
            let members = items.filter { $0.boards.contains(name) }
            let done = members.filter { OrchpadReading.isDone($0.status) }.count
            let due = members.filter {
                !OrchpadReading.isDone($0.status)
                    && OrchpadStats.dueDate($0.due, calendar: calendar) != nil
            }.count
            return OrchpadDashboardBoard(name: name, total: members.count,
                                         done: done, open: members.count - done,
                                         due: due)
        }
    }

    /// Boards the frame cut (`roster(boards:…).count` is already capped, so
    /// the difference is taken against the RAW envelope list). 0 for every
    /// pad that fits — and only then does the surface draw no tail line.
    static func hiddenBoards(boards: [String]) -> Int {
        max(0, boards.count - rosterLimit)
    }

    /// The header's right-hand tally — "<N> items · <P>% done", done over
    /// TOTAL: the w11 `doneFraction` arithmetic, printed as whole percent
    /// (the two counts are the wire's, the quotient is arithmetic on them
    /// — never a third number). An empty pad draws no share: "0% done" of
    /// zero rows is a fraction the pad never claimed.
    static func headerTally(_ items: [OrchpadItemRow]) -> String {
        let done = items.filter { OrchpadReading.isDone($0.status) }.count
        guard !items.isEmpty else { return "\(items.count) items" }
        let percent = Int((Double(done) * 100 / Double(items.count)).rounded())
        return "\(items.count) items · \(percent)% done"
    }

    /// The row's right-hand tally — "<open> open / <total>" with the
    /// parseable-due count appended only when it is a real number above
    /// zero ("0 due" would read as a claim nobody made about rows that
    /// print no due at all; open/total is always both real).
    static func boardTally(_ board: OrchpadDashboardBoard) -> String {
        board.due > 0 ? "\(board.open) open / \(board.total) · \(board.due) due"
                      : "\(board.open) open / \(board.total)"
    }
}
