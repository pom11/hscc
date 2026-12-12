import Foundation

// ---------------------------------------------------------------------------
// OrchpadHealth.swift — the "Pad health" surface's derived counts.
//
// The w14 mockup is a BOARD, not a list: a 2x2 stat grid over the pad
// (open, done, notes, due) and the P3/P2/P1 open-bucket bars. Every one of
// those numbers is ALREADY the w11 surface's answer, so this projection
// calls `OrchpadStats.project` for the shared tallies rather than counting
// anything a second time — five orchpad surfaces, one open/done test, one
// priority vocabulary, one due-day parse. The only count NOT in
// `OrchpadPadStats` is the notes tally, derived here over the SAME open
// filter `OrchpadStats` buckets on.
//
// HONESTY RULES.
//   * `open`/`done` are exactly `OrchpadStats.project`'s — the one
//     `OrchpadReading.isDone` word, `open = total − done`.
//   * `notes` counts OPEN items with `hasNotes` (the mockup's stat band
//     sits over the same open population its P-buckets count; a done
//     item's notes are history, not the pad's current state). The wire
//     ships only the `has_notes` boolean, never the count of notes — a
//     row with three notes counts once.
//   * `due` counts OPEN items with a PARSEABLE `yyyy-MM-dd` day via
//     `OrchpadStats.dueDate` verbatim (the #903 no-guess parse): nil or
//     malformed is "no date", never a zero and never an overdue.
//   * The mockup's 15-day added/done histogram, `Oldest open: 11d` and
//     `Stalled >7d: 9` are NOT derivable: the stored row type deliberately
//     drops `created`/`updated` (§7 stored shape), exactly the w11/w12/w13
//     ruling at the same missing fields. Not drawn, no substitute number.
// ---------------------------------------------------------------------------

enum OrchpadHealth {
    /// Open items whose `has_notes` boolean is true — the wire's only
    /// notes promise. `note` is deliberately NOT consulted: it may be
    /// non-empty while the flag says false, and an AND/OR over two
    /// disagreeing sources is a guess about which one the route promises.
    static func notesCount(_ items: [OrchpadItemRow]) -> Int {
        items.filter { $0.hasNotes && !OrchpadReading.isDone($0.status) }.count
    }

    /// Open items with a parseable due day. The cutoff-free half of the
    /// w12/w13 due count: "has a due date", not "is overdue" —
    /// `OrchpadStats.project(…).overdue` is the other question and stays
    /// the w11 surface's to print.
    static func dueCount(_ items: [OrchpadItemRow],
                         calendar: Calendar = .current) -> Int {
        items.filter { !OrchpadReading.isDone($0.status)
            && OrchpadStats.dueDate($0.due, calendar: calendar) != nil }.count
    }
}
