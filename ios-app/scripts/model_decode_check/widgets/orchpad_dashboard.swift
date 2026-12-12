import Foundation

/// "Pad dashboard" surface — the board-roster projection (card t_580d98fe).
///
/// Membership, not grouping: the surface draws COUNTS per board, so every
/// assertion pins the MEMBERSHIP rule (an item on two boards counts under
/// each), the ENVELOPE-ONLY name list (an item filed under a name the
/// envelope omits counts nowhere), the envelope's roster order, the
/// `rosterLimit` tail against the RAW list, the open/done/due tallies
/// (malformed due = no date, the #903 rule), and the counted strings. All
/// against a FIXED UTC zone (the #903 lesson).
func checkOrchpadDashboardWidget(_ c: DecodeCheck) {
    var utc = Calendar(identifier: .gregorian)
    utc.timeZone = TimeZone(identifier: "UTC")!

    // The fixture (8 items, envelope boards [board-1, board-2]):
    // 301 b1 todo P3 due 01-09; 302 b1+b2 doing P2 due 01-10; 303 b2 todo
    // due "01/10" (malformed); 304 b1 DONE P2 due 01-08; 305 [] todo P1 due
    // 01-12; 306 b1+b2 review P3; 307 b2 DONE P1; 308 [board-3] review —
    // a name the envelope does NOT list.
    let feed: OrchpadFeed
    do {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_dashboard.json"))
        feed = OrchpadFeed.from(payload)
    } catch {
        c.expect("v1_orchpad_dashboard.json", "fixture decodes", false, "\(error)")
        return
    }
    let items = feed.items
    let boards = feed.boards

    c.assertions("v1_orchpad_dashboard.json", "roster: envelope names, envelope order") {
        let roster = OrchpadDashboard.roster(boards: boards, items: items, calendar: utc)
        c.expect("v1_orchpad_dashboard.json",
                 "exactly the envelope's two names, in the envelope's order — "
                 + "308's unlisted board-3 never becomes a row",
                 roster.map(\.name) == ["board-1", "board-2"],
                 "\(roster.map(\.name))")
        c.expect("v1_orchpad_dashboard.json",
                 "MEMBERSHIP: board-1 counts 301/302/304/306 = 4, board-2 "
                 + "counts 302/303/306/307 = 4 — 302 and 306 sit on BOTH and "
                 + "count under each (the tallies are each board's own list)",
                 roster[0].total == 4 && roster[1].total == 4,
                 "\(roster.map(\.total))")
        c.expect("v1_orchpad_dashboard.json",
                 "tallies: board-1 1 done / 3 open / 2 due (the DONE 304 is "
                 + "never open — its 01-08 day counts nowhere; 'doing' 302 "
                 + "and 'review' 306 stay open WITH their parseable days); "
                 + "board-2 1 done / 3 open / 1 due (only "
                 + "302 — the malformed 303 is NO date, 306 has none)",
                 roster[0].done == 1 && roster[0].open == 3 && roster[0].due == 2
                 && roster[1].done == 1 && roster[1].open == 3 && roster[1].due == 1,
                 "b1=\(roster[0]) b2=\(roster[1])")
    }

    c.assertions("v1_orchpad_dashboard.json", "the tallied strings, and the envelope-empty edge") {
        let roster = OrchpadDashboard.roster(boards: boards, items: items, calendar: utc)
        c.expect("v1_orchpad_dashboard.json",
                 "a due-bearing board says 'N open / M · K due'",
                 OrchpadDashboard.boardTally(roster[0]) == "3 open / 4 · 2 due",
                 OrchpadDashboard.boardTally(roster[0]))
        // 0-due case straight off the source: a board nobody filed an
        // open-dated item under prints no due clause, never a 0.
        let zeroDue = OrchpadDashboardBoard(name: "b", total: 2, done: 1, open: 1, due: 0)
        c.expect("v1_orchpad_dashboard.json",
                 "due 0 drops the clause — no '0 due' claim",
                 OrchpadDashboard.boardTally(zeroDue) == "1 open / 2",
                 OrchpadDashboard.boardTally(zeroDue))
        c.expect("v1_orchpad_dashboard.json",
                 "an empty envelope answers with NO roster (never an "
                 + "invented 'No boards' board)",
                 OrchpadDashboard.roster(boards: [], items: items).isEmpty)
    }

    c.assertions("v1_orchpad_dashboard.json", "the display budget says so out loud") {
        let many = (1...10).map { "board-\($0)" }
        let roster = OrchpadDashboard.roster(boards: many, items: items)
        c.expect("v1_orchpad_dashboard.json",
                 "10 envelope names draw 8, and the tail counts 2 — against "
                 + "the RAW list, not the already-capped roster",
                 roster.count == OrchpadDashboard.rosterLimit
                 && OrchpadDashboard.hiddenBoards(boards: many) == 2,
                 "\(roster.count)")
        c.expect("v1_orchpad_dashboard.json",
                 "a pad that fits prints 0 hidden",
                 OrchpadDashboard.hiddenBoards(boards: boards) == 0)
    }

    c.assertions("v1_orchpad_dashboard.json", "the header divides the two wire counts") {
        // 2 done of 8 = 25 % exactly. The empty pad answers without a share.
        c.expect("v1_orchpad_dashboard.json",
                 "8 items · 25% done — done over TOTAL, the doneFraction arithmetic",
                 OrchpadDashboard.headerTally(items) == "8 items · 25% done",
                 OrchpadDashboard.headerTally(items))
        c.expect("v1_orchpad_dashboard.json",
                 "an empty pad prints its count, never a 0% it never claimed",
                 OrchpadDashboard.headerTally([]) == "0 items",
                 OrchpadDashboard.headerTally([]))
    }
}
