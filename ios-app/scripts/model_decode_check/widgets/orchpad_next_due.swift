import Foundation

/// "Next due" surface — the selection + copy projection (card t_70b6a0be).
///
/// Selection, not tally: the surface draws ONE item, so every assertion here
/// pins WHICH row wins, how far it is from today, and what strings a
/// 158 pt tile prints for it. Cutoffs are built exactly as the view builds
/// them (`calendar.startOfDay` of the entry's own clock) at a FIXED zone —
/// the #903 lesson: a rule compared against a self-derived cutoff only
/// proves self-consistency.
func checkOrchpadNextDueWidget(_ c: DecodeCheck) {
    // The new fixture (5 items): id21 DONE due 2026-01-05 (earliest date on
    // the pad), id22 doing due "01/10" (malformed), id23 todo p3 due
    // 2026-01-10 tags [ops, sample], id24 doing p1 due 2026-01-10 (TIE with
    // 23, later on the wire), id25 todo p2 due 2026-01-15.
    var utc = Calendar(identifier: .gregorian)
    utc.timeZone = TimeZone(identifier: "UTC")!
    let now = utc.date(from: DateComponents(year: 2026, month: 1, day: 10, hour: 12))!

    c.assertions("v1_orchpad_next_due.json", "the earliest OPEN parseable due wins; wire order breaks ties") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_next_due.json"))
        let items = OrchpadFeed.from(payload).items
        let sel = OrchpadNextDue.next(items, now: now, calendar: utc)

        c.expect("v1_orchpad_next_due.json",
                 "id23 wins: done id21 (due 01-05) is the EARLIEST date but never a "
                 + "candidate, malformed id22 has no date, id24 ties 23 and loses on wire order",
                 sel?.item.id == 23, "picked=\(String(describing: sel?.item.id))")
        c.expect("v1_orchpad_next_due.json",
                 "dayDelta is due-day minus today-day, both day-starts of the SAME calendar: 0",
                 sel?.dayDelta == 0, "dayDelta=\(String(describing: sel?.dayDelta))")
        c.expect("v1_orchpad_next_due.json",
                 "the due day is the START OF THE DAY, not an instant: equals the calendar's own day-start",
                 sel?.dueDay == utc.startOfDay(for: now),
                 "dueDay=\(String(describing: sel?.dueDay))")
        c.expect("v1_orchpad_next_due.json",
                 "P3 has a bucket, so the date line reads '10 Jan · P3' (fixed en-GB, fixed UTC)",
                 OrchpadNextDue.dateLineText(sel!, calendar: utc,
                                             locale: Locale(identifier: "en_GB")) == "10 Jan · P3",
                 "dateLine=\(OrchpadNextDue.dateLineText(sel!, calendar: utc, locale: Locale(identifier: "en_GB")))")
        c.expect("v1_orchpad_next_due.json",
                 "pills are the FIRST TWO wire tags, verbatim order: #ops #sample",
                 OrchpadNextDue.tagPills(sel!.item.tags) == ["#ops", "#sample"],
                 "pills=\(OrchpadNextDue.tagPills(sel!.item.tags))")
    }

    c.assertions("v1_orchpad_next_due.json", "the same instant in UTC-5 says the SAME thing") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_next_due.json"))
        let items = OrchpadFeed.from(payload).items
        // View-shaped cutoff: a fixed 12:00 LOCAL noon under a named zone —
        // how `SmallOrchpadStats` computes overdue today, pinned per #903 so
        // a UTC-midnight mutation cannot survive a green run.
        var west = Calendar(identifier: .gregorian)
        west.timeZone = TimeZone(identifier: "America/New_York")! // EST = UTC-5 in January
        let westNow = west.date(from: DateComponents(year: 2026, month: 1, day: 10, hour: 12))!
        let sel = OrchpadNextDue.next(items, now: westNow, calendar: west)
        c.expect("v1_orchpad_next_due.json",
                 "UTC-5, same wall-clock noon: still id23, still dayDelta 0 — "
                 + "a due day is a calendar day, never a UTC-midnight instant",
                 sel?.item.id == 23 && sel?.dayDelta == 0,
                 "picked=\(String(describing: sel?.item.id)) dayDelta=\(String(describing: sel?.dayDelta))")
    }

    c.assertions("v1_orchpad.json", "the shipped 4-item pad: id11 due 2026-02-01 is next, overdue at a 02-03 clock") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad.json"))
        let items = OrchpadFeed.from(payload).items
        let febNow = utc.date(from: DateComponents(year: 2026, month: 2, day: 3, hour: 9))!
        let sel = OrchpadNextDue.next(items, now: febNow, calendar: utc)
        c.expect("v1_orchpad.json",
                 "id11 (02-01) beats id8 (02-05); done id5 and undated id2 are not candidates",
                 sel?.item.id == 11, "picked=\(String(describing: sel?.item.id))")
        c.expect("v1_orchpad.json",
                 "two days PAST a 02-03 clock: dayDelta -2, and the header word is 'overdue'",
                 sel?.dayDelta == -2 && OrchpadNextDue.relativeLabel(dayDelta: -2) == "overdue",
                 "dayDelta=\(String(describing: sel?.dayDelta))")
    }

    c.assertions("v1_orchpad_not_ok.json", "an empty pad selects NOTHING — the view draws 'no dated items', never item zero") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_not_ok.json"))
        let items = OrchpadFeed.from(payload).items
        let sel = OrchpadNextDue.next(items, now: now, calendar: utc)
        c.expect("v1_orchpad_not_ok.json", "no items, no selection",
                 sel == nil, "sel=\(String(describing: sel))")
    }

    c.assertions("copy rules", "the words and pills the tile prints, pinned independent of any fixture") {
        c.expect("copy rules", "relative labels: -1 overdue, 0 today, 1 tomorrow, 5 -> +5d",
                 OrchpadNextDue.relativeLabel(dayDelta: -1) == "overdue"
                 && OrchpadNextDue.relativeLabel(dayDelta: 0) == "today"
                 && OrchpadNextDue.relativeLabel(dayDelta: 1) == "tomorrow"
                 && OrchpadNextDue.relativeLabel(dayDelta: 5) == "+5d",
                 "labels differ")
        c.expect("copy rules",
                 "pills: a wire tag that already says '#power' is not doubled; empty strings drop; cap 2",
                 OrchpadNextDue.tagPills(["#power", "", "cluster", "late"]) == ["#power", "#cluster"],
                 "pills=\(OrchpadNextDue.tagPills(["#power", "", "cluster", "late"]))")
        c.expect("copy rules", "pills: zero tags is zero pills, not a '#' stub",
                 OrchpadNextDue.tagPills([]).isEmpty, "pills non-empty")
        // "7 Dec · P3" without a bucket: a nil/unknown priority prints the
        // date ALONE — no fabricated priority word. (The tie-loser id24 is
        // p1, so this uses a hand-built row through the wire type.)
        let undated = OrchpadItemRow(lite: OrchpadItemLite(
            id: 99, kind: "task", description: "Sample no bucket", boards: ["board-1"],
            status: "todo", priority: 9, due: "2026-12-07", tags: [],
            parent: nil, subtasks: nil, hasNotes: false, hasUrl: false,
            notes: nil, created: nil, updated: nil))
        let selDay = OrchpadStats.dueDate("2026-12-07", calendar: utc)!
        let sel9 = OrchpadNextDueSelection(item: undated, dueDay: selDay, dayDelta: 0)
        c.expect("copy rules",
                 "priority 9 is NO bucket: the date line is '7 Dec' alone, never '· P9'",
                 OrchpadNextDue.dateLineText(sel9, calendar: utc,
                                             locale: Locale(identifier: "en_GB")) == "7 Dec",
                 "dateLine=\(OrchpadNextDue.dateLineText(sel9, calendar: utc, locale: Locale(identifier: "en_GB")))")
        c.expect("copy rules",
                 "the weekday of a day-start is that day's short weekday: 2026-12-07 is a Monday",
                 OrchpadNextDue.weekdayText(selDay, calendar: utc,
                                            locale: Locale(identifier: "en_GB")) == "Mon",
                 "weekday=\(OrchpadNextDue.weekdayText(selDay, calendar: utc, locale: Locale(identifier: "en_GB")))")
    }

    c.assertions("copy rules", "the formatter prints the day the CALENDAR means, never the day TimeZone.current rolls it to (#915 review round)") {
        // A DateFormatter's own timeZone defaults to the process TimeZone.current
        // and OVERRIDES the calendar it was given at print time — the #903 class,
        // formatter side. `dueDay` is a day-START of the passed calendar, so a
        // formatter still reading the host zone prints the neighbouring day
        // whenever host ≠ calendar. Asia/Tokyo DISCRIMINATES: its day-start is
        // 15:00Z of the PRECEDING day, so an unfixed formatter prints '9 Feb' on
        // any host west of +9 (this gate's host is Europe/Bucharest; UTC hosts
        // too). Bucharest and New_York pin the other zones' correctness.
        // All 2026-02-10 — a Tuesday; the zones' offsets are DST-stable in Feb.
        let gb = Locale(identifier: "en_GB")
        func zoneCal(_ zoneID: String) -> Calendar {
            var c = Calendar(identifier: .gregorian)
            c.timeZone = TimeZone(identifier: zoneID)!
            return c
        }
        let tokyo = zoneCal("Asia/Tokyo")        // +9 all year
        let buc = zoneCal("Europe/Bucharest")    // +2 in February
        let ny = zoneCal("America/New_York")     // -5 in February
        let row = OrchpadItemRow(lite: OrchpadItemLite(
            id: 98, kind: "task", description: "Zone pin", boards: ["board-1"],
            status: "todo", priority: nil, due: "2026-02-10", tags: [],
            parent: nil, subtasks: nil, hasNotes: false, hasUrl: false,
            notes: nil, created: nil, updated: nil))
        func sel(_ calendar: Calendar) -> OrchpadNextDueSelection {
            OrchpadNextDueSelection(item: row,
                                    dueDay: OrchpadStats.dueDate("2026-02-10", calendar: calendar)!,
                                    dayDelta: 0)
        }
        c.expect("copy rules",
                 "Tokyo day-start (15:00Z of 02-09) prints '10 Feb' — not the host zone's '9 Feb'",
                 OrchpadNextDue.dateLineText(sel(tokyo), calendar: tokyo, locale: gb) == "10 Feb",
                 "dateLine=\(OrchpadNextDue.dateLineText(sel(tokyo), calendar: tokyo, locale: gb))")
        c.expect("copy rules",
                 "Tokyo day-start weekday is 'Tue' — the day the calendar means, not the rolled one",
                 OrchpadNextDue.weekdayText(sel(tokyo).dueDay, calendar: tokyo, locale: gb) == "Tue",
                 "weekday=\(OrchpadNextDue.weekdayText(sel(tokyo).dueDay, calendar: tokyo, locale: gb))")
        c.expect("copy rules",
                 "Bucharest day-start (22:00Z of 02-09) prints '10 Feb' — a host west of +2 used to roll it",
                 OrchpadNextDue.dateLineText(sel(buc), calendar: buc, locale: gb) == "10 Feb",
                 "dateLine=\(OrchpadNextDue.dateLineText(sel(buc), calendar: buc, locale: gb))")
        c.expect("copy rules",
                 "New_York day-start (05:00Z of 02-10) prints '10 Feb' — west-side day-starts stay too",
                 OrchpadNextDue.dateLineText(sel(ny), calendar: ny, locale: gb) == "10 Feb",
                 "dateLine=\(OrchpadNextDue.dateLineText(sel(ny), calendar: ny, locale: gb))")
    }
}
