import Foundation

/// Orchpad stats surface — the tallies projection (card t_f74f3193).
///
/// Reuses the SAME scrubbed fixtures as `checkOrchpadWidget` (`v1_orchpad.json`
/// is 4 items: 11 doing p2 due 2026-02-01 tagged, 5 done, 8 todo p1 due
/// 2026-02-05, 2 blocked no priority). Every number the w11 surface draws has
/// an assertion here; a number with no assertion is a number the view may not
/// invent either.
func checkOrchpadStatsWidget(_ c: DecodeCheck) {
    let cutoff = OrchpadStats.dueDate("2026-02-03")!

    c.assertions("v1_orchpad.json", "the tallies are counts over the projected rows") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad.json"))
        let stats = OrchpadStats.project(OrchpadFeed.from(payload).items, cutoff: cutoff)

        c.expect("v1_orchpad.json", "total 4, done 1 (only status 'done'), open 3",
                 stats.total == 4 && stats.done == 1 && stats.open == 3,
                 "total=\(stats.total) done=\(stats.done) open=\(stats.open)")
        c.expect("v1_orchpad.json",
                 "buckets count OPEN items only: id11 p2 doing → p2, id8 p1 todo → p1, "
                 + "id5 done null and id2 blocked null belong to no bucket",
                 stats.p3 == 0 && stats.p2 == 1 && stats.p1 == 1,
                 "p3=\(stats.p3) p2=\(stats.p2) p1=\(stats.p1)")
        c.expect("v1_orchpad.json", "tagged counts open items with ≥1 tag (id11 only)",
                 stats.tagged == 1, "tagged=\(stats.tagged)")
        c.expect("v1_orchpad.json",
                 "overdue against a 2026-02-03 cutoff: id11 (02-01) yes, id8 (02-05) no",
                 stats.overdue == 1, "overdue=\(stats.overdue)")
        c.expect("v1_orchpad.json",
                 "doneFraction is done/TOTAL (1 of 4 = 0.25), the mockup's 2-of-20 = 10 % rule",
                 stats.doneFraction == 0.25, "fraction=\(String(describing: stats.doneFraction))")
        c.expect("v1_orchpad.json", "maxBucket floors at 1 so a lone count still draws a bar",
                 stats.maxBucket == 1, "maxBucket=\(stats.maxBucket)")
    }

    c.assertions("v1_orchpad_not_ok.json", "an ok:false answer projects as an empty pad, not zero-claims") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_not_ok.json"))
        let stats = OrchpadStats.project(OrchpadFeed.from(payload).items, cutoff: cutoff)
        c.expect("v1_orchpad_not_ok.json",
                 "empty items: 0/0 tallies and a NIL doneFraction — 0/0 draws no ring",
                 stats.total == 0 && stats.done == 0 && stats.open == 0 && stats.doneFraction == nil,
                 "total=\(stats.total) fraction=\(String(describing: stats.doneFraction))")
        // The VIEW never draws these zeroes — the offline gate wins the
        // dispatch before the tallies are read, exactly as the list widget's
        // does. This assertion pins WHY: the numbers alone would say 'clear'.
    }

    c.assertions("v1_orchpad.json", "due parsing is strict date-only, never a guess") {
        c.expect("v1_orchpad.json", "a plain '2026-02-01' parses; a full ISO stamp does not count as due",
                 OrchpadStats.dueDate("2026-02-01") != nil && OrchpadStats.dueDate("2026-02-01T10:00:00+00:00") != nil
                    && OrchpadStats.dueDate("yesterday") == nil
                    && OrchpadStats.dueDate(nil) == nil && OrchpadStats.dueDate("") == nil,
                 "due parsing drifted")
        c.expect("v1_orchpad.json", "a timestamp-bearing due parses off its 10-char date prefix (prefix rule)",
                 OrchpadStats.dueDate("2026-02-01T10:00:00+00:00") == OrchpadStats.dueDate("2026-02-01"),
                 "prefix of a stamped due drifted")
    }

    // The #903 review round: `dueDate` used to parse to UTC MIDNIGHT while the
    // widget's cutoff is `Calendar.current.startOfDay` — a LOCAL midnight.
    // West of UTC the cutoff lands at 05:00Z of the same date string, so any
    // item due TODAY compared as already past and rendered overdue. The
    // projection now takes the calendar the cutoff came from and the due
    // parses as that calendar's day-start — pinned here at a fixed NON-UTC
    // zone, both sides of the boundary, never the machine's own.
    c.assertions("v1_orchpad.json", "the due comparison is calendar-day based, never a UTC-midnight instant") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad.json"))
        let items = OrchpadFeed.from(payload).items // open dues: id11 02-01, id8 02-05

        var west = Calendar(identifier: .gregorian)
        west.timeZone = TimeZone(identifier: "America/New_York")! // EST = UTC-5 in February
        var utc = Calendar(identifier: .gregorian)
        utc.timeZone = TimeZone(identifier: "UTC")!

        // The parse itself: a day-start, not a UTC midnight — 2026-02-05 in a
        // UTC-5 zone is 05:00Z (the old code produced 00:00Z: the bug).
        let est05 = utc.date(from: DateComponents(year: 2026, month: 2, day: 5, hour: 5))!
        c.expect("v1_orchpad.json",
                 "dueDate('2026-02-05', UTC-5) == 2026-02-05T05:00Z — the day's start, not a UTC midnight",
                 OrchpadStats.dueDate("2026-02-05", calendar: west) == est05,
                 "dueDate drifted from day-start semantics")

        // Due 'today' is NOT overdue at the cutoff of its own due day
        // (old code: 02-05T00:00Z < 02-05T05:00Z → false overdue).
        let today = OrchpadStats.dueDate("2026-02-05", calendar: west)!
        let stillToday = OrchpadStats.project(items, cutoff: today, calendar: west)
        c.expect("v1_orchpad.json",
                 "west of UTC, cutoff = start of the due day: id11 (02-01) overdue, id8 due TODAY not",
                 stillToday.overdue == 1, "overdue=\(stillToday.overdue)")

        // The boundary flips exactly at the next day's start.
        let nextDay = OrchpadStats.dueDate("2026-02-06", calendar: west)!
        let rolledOver = OrchpadStats.project(items, cutoff: nextDay, calendar: west)
        c.expect("v1_orchpad.json",
                 "west of UTC, cutoff = start of the day after the due: id8 flips to overdue",
                 rolledOver.overdue == 2, "overdue=\(rolledOver.overdue)")

        // Pin the SAME boundaries east of UTC so the rule can never flip
        // sign there unnoticed either.
        var east = Calendar(identifier: .gregorian)
        east.timeZone = TimeZone(identifier: "Europe/Bucharest")! // EET = UTC+2 in February
        c.expect("v1_orchpad.json",
                 "east of UTC, cutoff = start of the due day: same rule, 1 overdue",
                 OrchpadStats.project(items, cutoff: OrchpadStats.dueDate("2026-02-05", calendar: east)!,
                                      calendar: east).overdue == 1,
                 "east: overdue at the due-day cutoff drifted")
        c.expect("v1_orchpad.json",
                 "east of UTC, cutoff = start of the next day: 2 overdue",
                 OrchpadStats.project(items, cutoff: OrchpadStats.dueDate("2026-02-06", calendar: east)!,
                                      calendar: east).overdue == 2,
                 "east: overdue at the next-day cutoff drifted")
    }
}
