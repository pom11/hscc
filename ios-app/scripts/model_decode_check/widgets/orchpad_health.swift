import Foundation

/// "Pad health" surface — the board's derived counts (card t_1eb83441).
///
/// Tally, not order: the surface draws a BOARD, so every assertion pins a
/// COUNT the view prints — the shared `OrchpadStats.project` tallies plus
/// `OrchpadHealth`'s two open-filter counts. Cutoffs and calendars are
/// pinned exactly as the view builds them (the #903 lesson); the done
/// drop, the notes-flag source and the malformed-due no-date rule are each
/// witnessed by a row that would print a WRONG number if the rule broke.
func checkOrchpadHealthWidget(_ c: DecodeCheck) {
    var utc = Calendar(identifier: .gregorian)
    utc.timeZone = TimeZone(identifier: "UTC")!
    let cutoff = utc.date(from: DateComponents(year: 2026, month: 1, day: 10))!

    // The fixture (9 items): 201 p3 doing due 01-08 has-notes; 202 p2 todo
    // due 01-15 (subtasks, never drawn); 203 DONE p3 has-notes; 204 p1 todo
    // no due; 205 DONE p2; 206 p1 review due 01-09 has-notes; 207 blocked
    // p-nil due "10/01" (malformed); 208 p2 todo (child of 202) no due;
    // 209 DONE p1.
    let items: [OrchpadItemRow]
    do {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_health.json"))
        items = OrchpadFeed.from(payload).items
    } catch {
        c.expect("v1_orchpad_health.json", "fixture decodes", false, "\(error)")
        return
    }

    c.assertions("v1_orchpad_health.json", "the shared tallies are the w11 projection's answers") {
        let stats = OrchpadStats.project(items, cutoff: cutoff, calendar: utc)
        c.expect("v1_orchpad_health.json",
                 "9 wire items, 3 done rows drop to done=3, open = 9 - 3 = 6",
                 stats.total == 9 && stats.done == 3 && stats.open == 6,
                 "total=\(stats.total) done=\(stats.done) open=\(stats.open)")
        // Buckets count OPEN only: 203 (DONE p3) is the decoy that would
        // push p3 to 2, 205/209 the decoys for p2/p1.
        c.expect("v1_orchpad_health.json",
                 "open buckets are P3 1, P2 2, P1 2 — the three DONE rows "
                 + "count in no bucket",
                 stats.p3 == 1 && stats.p2 == 2 && stats.p1 == 2,
                 "p3=\(stats.p3) p2=\(stats.p2) p1=\(stats.p1)")
        c.expect("v1_orchpad_health.json",
                 "the nil-priority blocked row belongs to no bucket: open 6 "
                 + "is NOT p3+p2+p1 (5) — the board shows both numbers",
                 stats.p3 + stats.p2 + stats.p1 == 5, "sum=5, open=6")
        c.expect("v1_orchpad_health.json",
                 "one denominator: max(1, buckets) = 2, so bars compare",
                 stats.maxBucket == 2, "max=\(stats.maxBucket)")
        // 201 (01-08) and 206 (01-09) are open and due before the 01-10
        // cutoff; 203/205 are done (never overdue-counted), 202/208 are
        // future or absent, 207's malformed due is NO date (the #903 rule).
        c.expect("v1_orchpad_health.json",
                 "overdue counts the 2 open rows due strictly before the "
                 + "cutoff day; the malformed '10/01' is not overdue",
                 stats.overdue == 2, "overdue=\(stats.overdue)")
    }

    c.assertions("v1_orchpad_health.json", "the board's own two counts ride the open filter") {
        // 201 and 206 (open, has_notes) count; 203's has_notes is DONE and
        // must not; nothing else carries the flag.
        let notes = OrchpadHealth.notesCount(items)
        c.expect("v1_orchpad_health.json",
                 "notes = 2: the two OPEN has_notes rows; the DONE row's "
                 + "notes are history, not the pad's state",
                 notes == 2, "notes=\(notes)")
        let due = OrchpadHealth.dueCount(items, calendar: utc)
        c.expect("v1_orchpad_health.json",
                 "due = 3: open rows with a parseable day (01-08, 01-15, 01-09); "
                 + "nil dues and the malformed '10/01' print no count",
                 due == 3, "due=\(due)")
    }
}
