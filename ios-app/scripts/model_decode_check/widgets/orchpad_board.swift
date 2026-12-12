import Foundation

/// "Board" surface — the grouping + tallies projection (card t_12b50b10,
/// footer fixups t_0e8a22fd, t_22232a3d).
///
/// Groups, not order: the surface draws SECTIONS, so every assertion pins
/// the group KEY rule (first non-empty label, trimming), the first-seen
/// SECTION order, the FULL-group tallies against the TRUNCATED rows, the
/// `groupLimit` exclusion, and the FOOTER that announces every cut group:
/// "+N more boards" counts LABELLED boards only, "+K more items" counts
/// the cut no-label group (it has no name, and the header still counts its
/// rows), and the view's spoken label ends with that same shipped string.
/// All against a FIXED UTC zone (the #903 lesson) — a due count compared
/// against a self-derived cutoff only proves self-consistency.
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
        let sections = OrchpadBoard.sections(items, calendar: utc)
        let groups = sections.groups
        c.expect("v1_orchpad_board.json",
                 "groupLimit 2 draws exactly [board-1, board-2] — board-1 owns "
                 + "the topmost wire row, board-2 is the next NEW first label; "
                 + "the no-label group exists but is NOT drawn",
                 groups.map(\.name) == ["board-1", "board-2"],
                 "\(groups.map(\.name))")
        c.expect("v1_orchpad_board.json",
                 "the cut no-label group is NOT a hidden BOARD but it is never "
                 + "silent: 2 unlabelled items (204, 208) are off screen, so "
                 + "hiddenBoards stays 0, hiddenItems is 2 and the footer says "
                 + "'+2 more items' — 'boards' may only count names the wire gave",
                 sections.hiddenBoards == 0 && sections.hiddenItems == 2
                 && sections.footer == "+2 more items",
                 "hiddenBoards=\(sections.hiddenBoards) "
                 + "hiddenItems=\(sections.hiddenItems) "
                 + "footer=\(String(describing: sections.footer))")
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

    c.assertions("v1_orchpad_board_truncated.json",
                 "3 boards over groupLimit 2: the cut board is announced, not dropped") {
        // The fixture: board-a (301 todo due 01-11, 304 done), board-b
        // (302 doing), board-c (303 todo) — three LABELLED first-seen keys
        // and no no-label row, so exactly ONE labelled board falls outside
        // groupLimit. The reviewer's 3-board set for the footer.
        let three = OrchpadFeed.from(try JSONDecoder().decode(
            OrchpadLite.self,
            from: try c.load("v1_orchpad_board_truncated.json"))).items
        let sections = OrchpadBoard.sections(three, calendar: utc)
        c.expect("v1_orchpad_board_truncated.json",
                 "drawn sections stay at the budget: [board-a, board-b] in "
                 + "first-seen wire order; board-c is the ONE cut board",
                 sections.groups.map(\.name) == ["board-a", "board-b"]
                 && sections.hiddenBoards == 1,
                 "\(sections.groups.map(\.name)) hidden=\(sections.hiddenBoards)")
        c.expect("v1_orchpad_board_truncated.json",
                 "the footer is EXACTLY '+1 more boards' — the view and this "
                 + "gate print it from the one shipped `footer`, never a copy; "
                 + "and with NO unlabelled row in the fixture the hiddenItems "
                 + "clause stays at 0, so it never rides along as decoration",
                 sections.hiddenItems == 0 && sections.footer == "+1 more boards",
                 "hiddenItems=\(sections.hiddenItems) "
                 + "\(String(describing: sections.footer))")
        c.expect("v1_orchpad_board_truncated.json",
                 "the cut board's rows still ride the header tally: '4 items "
                 + "· 25% done' counts all four; the footer owns the cut",
                 OrchpadBoard.headerTally(three) == "4 items · 25% done",
                 OrchpadBoard.headerTally(three))
    }

    c.assertions("v1_orchpad_board_both_cut.json",
                 "a labelled board AND the no-label group both cut: two clauses") {
        // The fixture: 311 board-a, 312 board-b, 313 board-c, then 314 and
        // 315 with no board label — first-seen keys [a, b, c, nil], so past
        // groupLimit 2 the cut set is [c, nil]: ONE labelled board and TWO
        // unlabelled items. Two facts, so two clauses, boards first.
        let both: [OrchpadItemRow]
        do {
            both = OrchpadFeed.from(try JSONDecoder().decode(
                OrchpadLite.self,
                from: try c.load("v1_orchpad_board_both_cut.json"))).items
        } catch {
            c.expect("v1_orchpad_board_both_cut.json", "fixture decodes", false, "\(error)")
            return
        }
        let sections = OrchpadBoard.sections(both, calendar: utc)
        c.expect("v1_orchpad_board_both_cut.json",
                 "the budget still holds at 2 and BOTH cuts are seen: "
                 + "hiddenBoards 1 (board-c), hiddenItems 2 (314, 315)",
                 sections.groups.map(\.name) == ["board-a", "board-b"]
                 && sections.hiddenBoards == 1 && sections.hiddenItems == 2,
                 "\(sections.groups.map(\.name)) boards=\(sections.hiddenBoards) "
                 + "items=\(sections.hiddenItems)")
        c.expect("v1_orchpad_board_both_cut.json",
                 "one line, two clauses, boards then items, ' · ' between",
                 sections.footer == "+1 more boards · +2 more items",
                 "\(String(describing: sections.footer))")
        c.expect("v1_orchpad_board_both_cut.json",
                 "the header counts all five rows, the two cut ones included "
                 + "— which is exactly why the footer may not stay silent",
                 OrchpadBoard.headerTally(both) == "5 items · 0% done",
                 OrchpadBoard.headerTally(both))
    }

    c.assertions("v1_orchpad_board.json", "the spoken label says the cut too") {
        // The view's `accessibilityLabel` IS `OrchpadBoard.spokenSummary`
        // (OrchpadBoardWidget passes the same entry items, the same
        // sections and the entry's own clock), so running it here is what
        // the ear hears — no second copy of the sentence to drift.
        let now = utc.date(from: DateComponents(year: 2026, month: 1, day: 10, hour: 12))!
        let sections = OrchpadBoard.sections(items, calendar: utc)
        let spoken = OrchpadBoard.spokenSummary(items: items, sections: sections,
                                               now: now, calendar: utc)
        c.expect("v1_orchpad_board.json",
                 "the footer is SPOKEN: the label ends with the shipped "
                 + "'. +2 more items', the one string the frame prints",
                 spoken.hasSuffix(". +2 more items"),
                 spoken.suffix(60).description)
        c.expect("v1_orchpad_board.json",
                 "and it says 'items', never 'boards' — no count of a board "
                 + "the wire never named reaches the ear either",
                 !spoken.contains("more boards"),
                 spoken)
        c.expect("v1_orchpad_board.json",
                 "drawn rows are spoken in full, the CUT group's rows are not: "
                 + "no '#204'/'#208' in the label, only their count",
                 spoken.contains("board-1: #201 Sample board task alpha")
                 && spoken.contains("#205 Sample board task delta (done)")
                 && !spoken.contains("#204") && !spoken.contains("#208"),
                 spoken)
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
