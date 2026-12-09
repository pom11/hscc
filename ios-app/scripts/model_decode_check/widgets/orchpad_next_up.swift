import Foundation

/// "Next up" surface — the ordering + copy projection (card t_e3ce9829).
///
/// Order, not tally: the surface draws a LIST, so every assertion here pins
/// the FULL order (rank, tie, exclusion, limit) plus the header's counted
/// string. Cutoffs are built exactly as the view builds them at a FIXED
/// zone (the #903 lesson) — a due word compared against a self-derived
/// cutoff only proves self-consistency.
func checkOrchpadNextUpWidget(_ c: DecodeCheck) {
    var utc = Calendar(identifier: .gregorian)
    utc.timeZone = TimeZone(identifier: "UTC")!
    let now = utc.date(from: DateComponents(year: 2026, month: 1, day: 10, hour: 12))!

    // The fixture (8 items): 101 p3 doing due 01-20; 102 DONE p3 due 01-05
    // (earliest date, never queued); 103 p2 in_progress due 01-05; 104 p2
    // review no due; 105 p1 todo due "01/10" (malformed); 106 p3 due 01-20
    // (tie with 101, later on the wire); 107 DONE p2 due 01-21; 108 p-nil
    // todo due 01-04.
    let items: [OrchpadItemRow]
    do {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_next_up.json"))
        items = OrchpadFeed.from(payload).items
    } catch {
        c.expect("v1_orchpad_next_up.json", "fixture decodes", false, "\(error)")
        return
    }

    c.assertions("v1_orchpad_next_up.json", "priority buckets rank, wire order breaks ties") {
        let ids = OrchpadNextUp.ordered(items).map(\.id)
        c.expect("v1_orchpad_next_up.json",
                 "full order is [101,106,103,104,105,108]: both DONE rows drop, "
                 + "P3 before P2 before P1 before the nil-priority row, and the "
                 + "p3 tie keeps the wire's first (101 before 106)",
                 ids == [101, 106, 103, 104, 105, 108], "ids=\(ids)")
        let shown = OrchpadNextUp.next(items).map(\.id)
        c.expect("v1_orchpad_next_up.json",
                 "the surface draws the first 4 of that order",
                 shown == [101, 106, 103, 104], "shown=\(shown)")
    }

    c.assertions("v1_orchpad_next_up.json", "the header tally counts the open filter") {
        let tally = OrchpadNextUp.headerTally(items, calendar: utc)
        // 6 open; P3: 101,106; P2: 103,104; parseable due among open:
        // 101, 103, 106, 108 — the malformed 105 is NO date, not a zero-day.
        c.expect("v1_orchpad_next_up.json",
                 "6 open rows count 8 wire items minus the 2 done; the malformed "
                 + "due is not counted",
                 tally == "6 open · P3 2 · P2 2 · 4 due", "tally=\(tally)")
    }

    c.assertions("v1_orchpad_next_up.json", "row words: due, status, priority — or nothing") {
        let byId = Dictionary(uniqueKeysWithValues: items.map { ($0.id, $0) })
        let overdue = OrchpadNextUp.dueWord(byId[103]!, now: now, calendar: utc)
        c.expect("v1_orchpad_next_up.json",
                 "due 01-05 against a 01-10 today reads 'overdue' (delta -5)",
                 overdue == OrchpadNextUp.DueWord(word: "overdue", dayDelta: -5),
                 "\(String(describing: overdue))")
        let ahead = OrchpadNextUp.dueWord(byId[101]!, now: now, calendar: utc)
        c.expect("v1_orchpad_next_up.json",
                 "due 01-20 is +10 days out: '+10d', no invented weekday word",
                 ahead == OrchpadNextUp.DueWord(word: "+10d", dayDelta: 10),
                 "\(String(describing: ahead))")
        c.expect("v1_orchpad_next_up.json",
                 "the malformed due prints NO word at all (nil, never '0d')",
                 OrchpadNextUp.dueWord(byId[105]!, now: now, calendar: utc) == nil, "105")
        c.expect("v1_orchpad_next_up.json",
                 "in_progress prints 'in progress'; an unknown status prints nothing",
                 OrchpadNextUp.statusWord("in_progress") == "in progress"
                 && OrchpadNextUp.statusWord("blocked") == nil
                 && OrchpadNextUp.statusWord(nil) == nil)
        c.expect("v1_orchpad_next_up.json",
                 "P-labels exist for the 1...3 vocabulary only",
                 OrchpadNextUp.priorityLabel(3) == "P3"
                 && OrchpadNextUp.priorityLabel(nil) == nil
                 && OrchpadNextUp.priorityLabel(7) == nil)
    }
}
