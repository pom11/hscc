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
}
