import Foundation

/// "Board" surface — the grouping + tallies projection (card t_12b50b10).
///
/// Groups, not order: the surface draws SECTIONS, so every assertion pins
/// the group KEY rule (first non-empty label, trimming), the first-seen
/// SECTION order, the FULL-group tallies against the TRUNCATED rows, the
/// `groupLimit` exclusion, and the header's counted string. All against a
/// FIXED UTC zone (the #903 lesson) — a due count compared against a
/// self-derived cutoff only proves self-consistency.
func checkOrchpadBoardWidget(_ c: DecodeCheck) {
    var utc = Calendar(identifier: .gregorian)
    utc.timeZone = TimeZone(identifier: "UTC")!

    // The fixture (8 items): 201 board-1 todo due 01-09; 202 board-2 doing
    // due 01-10; 203 board-2 todo due "01/10" (malformed); 204 NO boards
    // todo; 205 board-1 DONE due 01-08; 206 board-1 DONE; 207 board-1
    // review no due; 208 boards ["   "] (whitespace label) due 01-15.
    let items: [OrchpadItemRow]
    do {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_board.json"))
        items = OrchpadFeed.from(payload).items
    } catch {
        c.expect("v1_orchpad_board.json", "fixture decodes", false, "\(error)")
        return
    }

    c.assertions("v1_orchpad_board.json", "group keys: first non-empty board, trimmed") {
        func key(_ id: Int) -> String? {
            items.first(where: { $0.id == id }).flatMap { OrchpadBoard.groupKey($0) }
        }
        c.expect("v1_orchpad_board.json",
                 "a plain label is its own key; [] and ['   '] are NO key "
                 + "(the whitespace label never becomes a section name)",
                 key(201) == "board-1" && key(204) == nil && key(208) == nil,
                 "\(String(describing: key(201))) \(String(describing: key(204)))")
    }

    c.assertions("v1_orchpad_board.json", "sections: first-seen order, full tallies, drawn prefix") {
        let groups = OrchpadBoard.groups(items, calendar: utc)
        c.expect("v1_orchpad_board.json",
                 "groupLimit 2 draws exactly [board-1, board-2] — board-1 owns "
                 + "the topmost wire row, board-2 is the next NEW first label; "
                 + "the no-label group exists but is NOT drawn",
                 groups.map(\.name) == ["board-1", "board-2"],
                 "\(groups.map(\.name))")
        let b1 = groups[0]
        c.expect("v1_orchpad_board.json",
                 "board-1's rows are the WIRE order [201,205,206] of a FULL "
                 + "group of 4 — 207 is hidden (+1 more), never re-ranked",
                 b1.rows.map(\.id) == [201, 205, 206] && b1.total == 4 && b1.hidden == 1,
                 "rows=\(b1.rows.map(\.id)) total=\(b1.total) hidden=\(b1.hidden)")
        c.expect("v1_orchpad_board.json",
                 "tallies count the FULL group: 2 of 4 done, 1 due (201; the "
                 + "done 205 is not open, the no-due 206/207 are nothing)",
                 OrchpadBoard.groupTally(b1) == "2/4 done · 1 due",
                 OrchpadBoard.groupTally(b1))
        let b2 = groups[1]
        c.expect("v1_orchpad_board.json",
                 "board-2: 2 rows both drawn (0 hidden), 0/2 done, and the "
                 + "MALFORMED due is NO date, not a zero — 202 alone counts",
                 b2.rows.map(\.id) == [202, 203] && b2.hidden == 0
                 && OrchpadBoard.groupTally(b2) == "0/2 done · 1 due",
                 "\(b2.rows.map(\.id)) \(OrchpadBoard.groupTally(b2))")
    }

    c.assertions("v1_orchpad_board.json", "the header tally divides the two wire counts") {
        // 2 done of 8 = 25 % exactly. The empty pad answers without a share.
        c.expect("v1_orchpad_board.json",
                 "8 items · 25% done — done over TOTAL, the doneFraction arithmetic",
                 OrchpadBoard.headerTally(items) == "8 items · 25% done",
                 OrchpadBoard.headerTally(items))
        c.expect("v1_orchpad_board.json",
                 "an empty pad prints its count, never a 0% it never claimed",
                 OrchpadBoard.headerTally([]) == "0 items",
                 OrchpadBoard.headerTally([]))
    }

    c.assertions("v1_orchpad_board.json", "row due words ride the next-up vocabulary") {
        // The board view draws `OrchpadBoard.dueWord`, which IS this call —
        // pinning the source function here, not a mirror of it.
        let now = utc.date(from: DateComponents(year: 2026, month: 1, day: 10, hour: 12))!
        let byId = Dictionary(uniqueKeysWithValues: items.map { ($0.id, $0) })
        let overdue = OrchpadNextUp.dueWord(byId[201]!, now: now, calendar: utc)
        c.expect("v1_orchpad_board.json",
                 "due 01-09 against a 01-10 today is 'overdue' (delta -1)",
                 overdue == OrchpadNextUp.DueWord(word: "overdue", dayDelta: -1),
                 "\(String(describing: overdue))")
        c.expect("v1_orchpad_board.json",
                 "the malformed 203 and the absent 207 print NO word",
                 OrchpadNextUp.dueWord(byId[203]!, now: now, calendar: utc) == nil
                 && OrchpadNextUp.dueWord(byId[207]!, now: now, calendar: utc) == nil)
    }
}
