import Foundation

// ---------------------------------------------------------------------------
// OrchpadNextUp.swift — the "Next up" surface's ordering and copy.
//
// The medium surface draws a LIST of the next queued items, so unlike the
// w12 "Next due" tile its projection is an ORDER, not a selection. The
// order rule is the mockup's own stated vocabulary: the XL frame labels
// its next-up section "by priority", so priority buckets rank the rows —
// P3 first, P1 last — and the pad's wire order is the tie-break inside a
// bucket (the same respect the list surface owes the route's order: never
// a re-rank of items the pad already ranked against each other).
//
// HONESTY RULES.
//   * Done items are never queued (the same `OrchpadReading.isDone` the
//     next-due selection obeys — one done-test for the whole family).
//   * A nil or out-of-vocabulary priority has NO bucket: it ranks after
//     P3/P2/P1, never inside one of them, and never prints a P-word.
//   * The due COUNT and every per-row due word come only from a PARSEABLE
//     `yyyy-MM-dd` day — `OrchpadStats.dueDate` reused verbatim (the #903
//     no-guess parse), so the three orchpad surfaces cannot disagree about
//     what a due day IS.
//   * The header tally counts OPEN items: "18 open" counts the same
//     filtered list the ranking runs on, never the raw envelope count.
//   * The relative due word is `OrchpadNextDue.relativeLabel` — the w12
//     surface already pinned that vocabulary (today/tomorrow/overdue/+Nd);
//     a second copy would be free to drift.
//   * `rowLimit` is a display budget for the 158 pt medium height, proven
//     by the render harness, not a claim about the pad.
// ---------------------------------------------------------------------------

enum OrchpadNextUp {
    /// Rows the medium surface draws. The budget, not a data limit: a pad
    /// with more queued items shows this many and the stamp says when the
    /// read was taken.
    static let rowLimit = 4

    /// Priority buckets, smaller first. 1...3 are the buckets' own
    /// vocabulary (the same three `OrchpadNextDue.dateLineText` prints);
    /// anything else — nil, 0, 7, a future word — lands in the last rank
    /// rather than inventing a bucket.
    static func rank(_ priority: Int?) -> Int {
        switch priority {
        case 3: return 0
        case 2: return 1
        case 1: return 2
        default: return 3
        }
    }

    /// The full honest order: open rows by priority bucket, wire order
    /// breaking every tie (the explicit offset comparison is a stable
    /// sort's promise written down, not left to sort's implementation).
    static func ordered(_ items: [OrchpadItemRow]) -> [OrchpadItemRow] {
        let open = items.filter { !OrchpadReading.isDone($0.status) }
        return open.enumerated()
            .sorted { a, b in
                let (ra, rb) = (rank(a.element.priority), rank(b.element.priority))
                if ra != rb { return ra < rb }
                return a.offset < b.offset
            }
            .map(\.element)
    }

    /// What the surface draws.
    static func next(_ items: [OrchpadItemRow]) -> [OrchpadItemRow] {
        Array(ordered(items).prefix(rowLimit))
    }

    /// The header's right-hand tally — the mockup's "18 open · P3 1 · P2 4
    /// · 1 due" shape, every number counted over the SAME open filter the
    /// ranking runs on. A zero is a real count and prints as 0.
    ///
    /// `dueCount` counts items with a PARSEABLE due day only; an item whose
    /// `due` is nil or malformed is "no date", the #903 rule, never a 0
    /// that means "due today" nor one that means "unreadable".
    static func headerTally(_ items: [OrchpadItemRow],
                            calendar: Calendar = .current) -> String {
        let open = items.filter { !OrchpadReading.isDone($0.status) }
        let p3 = open.filter { $0.priority == 3 }.count
        let p2 = open.filter { $0.priority == 2 }.count
        let due = open.filter { OrchpadStats.dueDate($0.due, calendar: calendar) != nil }.count
        return "\(open.count) open · P3 \(p3) · P2 \(p2) · \(due) due"
    }

    /// The row's due word + how far off it is. nil when the row has no
    /// parseable due day — the row then prints no due at all, the same
    /// "no number no projection serves" rule every orchpad surface holds.
    struct DueWord: Equatable {
        let word: String
        /// Calendar days from the caller's today (0 today, <0 overdue) —
        /// the colour call only; the word itself never re-derives it.
        let dayDelta: Int
    }

    static func dueWord(_ item: OrchpadItemRow, now: Date,
                        calendar: Calendar = .current) -> DueWord? {
        guard let day = OrchpadStats.dueDate(item.due, calendar: calendar) else {
            return nil
        }
        let todayStart = calendar.startOfDay(for: now)
        let delta = calendar.dateComponents([.day], from: todayStart, to: day).day ?? 0
        return DueWord(word: OrchpadNextDue.relativeLabel(dayDelta: delta), dayDelta: delta)
    }

    /// The row's status word. The route's whole vocabulary is
    /// todo/doing/in_progress/review/done; done rows never reach a
    /// rendered line, `in_progress` is the one wire token that needs a
    /// human space, and an UNKNOWN status prints nothing — a word we
    /// cannot name is a word we would be inventing.
    static func statusWord(_ status: String?) -> String? {
        let s = status?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch s {
        case "todo": return "todo"
        case "doing": return "doing"
        case "in_progress": return "in progress"
        case "review": return "review"
        default: return nil
        }
    }

    /// "P3" only for 1...3 — the same bucket test as the ranking, so the
    /// label and the row's place can never disagree.
    static func priorityLabel(_ priority: Int?) -> String? {
        (1...3).contains(priority ?? 0) ? "P\(priority!)" : nil
    }
}
