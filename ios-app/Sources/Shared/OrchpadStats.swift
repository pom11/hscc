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
//   * A due date is a calendar DAY, never an instant: the overdue rule
//     compares the due day's start to the cutoff's day, BOTH in the same
//     calendar and timezone (the #903 review round — see `dueDate`).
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
    /// Open items due on a day strictly before the cutoff's day (both
    /// day-starts in the projection's calendar).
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
    /// The one tallies projection. `cutoff` is the instant a due day's start
    /// must be strictly BEFORE to count as overdue — callers pass the start
    /// of today, and it MUST be a day-start computed with the same `calendar`
    /// passed here (the view uses `Calendar.current` for both; a gate passes
    /// a fixed instant AND a fixed calendar, because a rule that re-reads
    /// `Date()` or the machine's timezone cannot be executed against
    /// committed fixtures).
    static func project(_ items: [OrchpadItemRow], cutoff: Date,
                        calendar: Calendar = .current) -> OrchpadPadStats {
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
            if let due = dueDate(item.due, calendar: calendar), due < cutoff { overdue += 1 }
        }
        return OrchpadPadStats(total: items.count, done: done,
                               open: items.count - done,
                               p3: p3, p2: p2, p1: p1,
                               tagged: tagged, overdue: overdue)
    }

    /// "2026-02-01" → the START OF THAT CALENDAR DAY in `calendar` — the same
    /// day-start semantics as `calendar.startOfDay(for:)`, never a UTC-midnight
    /// instant. The cutoff it is compared against is itself a local
    /// `startOfDay`; a UTC-midnight due against that cutoff reads as already
    /// past for any item due *today* west of UTC (UTC-5: the cutoff lands at
    /// 05:00Z of the same date string) — the #903 review round. A wire value
    /// that is not a plain ISO date (or nil) is NO date — an unparseable due
    /// is never overdue.
    static func dueDate(_ raw: String?, calendar: Calendar = .current) -> Date? {
        guard let raw, let (year, month, day) = dayComponents(raw) else { return nil }
        return calendar.date(from: DateComponents(year: year, month: month, day: day))
    }

    /// The 10-char date-only wire shape, validated without a formatter:
    /// strict `yyyy-MM-dd` digits around the two hyphens, month 1...12,
    /// day 1...31 (a day past the month's length rolls forward, the
    /// DateFormatter it replaces was equally lenient — no test pins it).
    /// The prefix rule survives: a stamped "2026-02-01T10:00:00+00:00" is
    /// judged on its 10-char date prefix.
    private static func dayComponents(_ raw: String) -> (Int, Int, Int)? {
        let chars = Array(raw.prefix(10))
        guard chars.count == 10, chars[4] == "-", chars[7] == "-" else { return nil }
        func number(_ slice: ArraySlice<Character>) -> Int? {
            let text = String(slice)
            guard text.allSatisfy({ $0.isNumber }), let value = Int(text) else { return nil }
            return value
        }
        guard let year = number(chars[0..<4]),
              let month = number(chars[5..<7]),
              let day = number(chars[8..<10]),
              (1...12).contains(month), (1...31).contains(day)
        else { return nil }
        return (year, month, day)
    }
}
