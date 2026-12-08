import Foundation

// ---------------------------------------------------------------------------
// OrchpadStats.swift — the "Orchpad stats" surface's derived tallies.
//
// The w11 mockup's hero, per-priority rows and footer are ALL counts over the
// SAME `OrchpadItemRow` list the list-widget renders — never a second read and
// never the envelope's `stats` passthrough. That dict is orchpad CLI output
// projected verbatim (`pads`/`total` are the only keys pinned by a route
// test), its full key set is not a wire promise, and `OrchpadFeed` does not
// carry it — deriving every number from the items is the only claim this
// surface can execute in `model_decode_check`.
//
// HONESTY RULES.
//   * `done` is exactly `OrchpadReading.isDone` — the one ok word; nothing
//     else counts as finished, and `open` is total − done, so a blocked item
//     is open even though it has no priority bucket.
//   * Priority buckets count OPEN items only (the mockup's 1+4+13 = its 18
//     open). An item with a nil or out-of-{1,2,3} priority belongs to no
//     bucket — never a guess.
//   * A nil or unparseable `due` is never overdue. `due` arrives as a
//     date-only ISO string ("2026-02-01"); anything else (or nil) is no date.
//   * "oldest <N>d" is NOT derivable: the stored row type deliberately drops
//     `created`/`updated` (§7 stored shape), so the surface draws no oldest
//     item. No number no projection serves, per the card's own rule.
// ---------------------------------------------------------------------------

/// One projection pass. Plain values so the render harness and the decode
/// gate read the SAME struct the view consumes.
struct OrchpadPadStats: Equatable {
    let total: Int
    let done: Int
    let open: Int
    /// Open items with priority 3 / 2 / 1. Nothing else has a bucket.
    let p3: Int
    let p2: Int
    let p1: Int
    /// Open items carrying at least one tag.
    let tagged: Int
    /// Open items whose due date is strictly before `cutoff`.
    let overdue: Int

    /// Done over TOTAL (not over open): 2 of 20 is 10 % done, the mockup's
    /// own arithmetic. nil only for an empty pad — 0/0 draws no ring.
    var doneFraction: Double? {
        total > 0 ? Double(done) / Double(total) : nil
    }

    /// The three bars share ONE denominator so their lengths compare; the
    /// largest bucket (or 1) keeps a lone "1" visible instead of invisible.
    var maxBucket: Int { max(1, max(p3, max(p2, p1))) }
}

enum OrchpadStats {
    /// The one tallies projection. `cutoff` is the day a due date must be
    /// BEFORE to count as overdue — callers pass the start of today; a gate
    /// passes a fixed instant, because a rule that re-reads `Date()` cannot
    /// be executed against committed fixtures.
    static func project(_ items: [OrchpadItemRow], cutoff: Date) -> OrchpadPadStats {
        var done = 0, p3 = 0, p2 = 0, p1 = 0, tagged = 0, overdue = 0
        for item in items {
            if OrchpadReading.isDone(item.status) {
                done += 1
                continue
            }
            switch item.priority {
            case 3: p3 += 1
            case 2: p2 += 1
            case 1: p1 += 1
            default: break // nil or unknown: no bucket, never a guess.
            }
            if !item.tags.isEmpty { tagged += 1 }
            if let due = dueDate(item.due), due < cutoff { overdue += 1 }
        }
        return OrchpadPadStats(total: items.count, done: done,
                               open: items.count - done,
                               p3: p3, p2: p2, p1: p1,
                               tagged: tagged, overdue: overdue)
    }

    /// "2026-02-01" → its UTC midnight. A wire value that is not a plain
    /// ISO date (or nil) is NO date — an unparseable due is never overdue.
    static func dueDate(_ raw: String?) -> Date? {
        guard let raw, raw.count >= 10 else { return nil }
        return isoDate.date(from: String(raw.prefix(10)))
    }

    private static let isoDate: DateFormatter = {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone(identifier: "UTC")
        f.dateFormat = "yyyy-MM-dd"
        return f
    }()
}
