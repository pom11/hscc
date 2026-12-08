import Foundation

// ---------------------------------------------------------------------------
// OrchpadNextDue.swift — the "Next due" surface's selection and copy.
//
// One OPEN item with the EARLIEST parseable due day, chosen from the SAME
// `OrchpadItemRow` list the list widget renders. Selection is not the list
// surface's ORDER rule in disguise: the ORDER rule forbids re-RANKING the
// rows the list draws; this surface draws no list at all, and "next due" is
// a minimum over the due day by definition. Wire order survives only as the
// TIE-BREAK — of two items due the same day, the pad's own order answers
// which one the pad itself would show first.
//
// HONESTY RULES.
//   * Done items never qualify (a finished item is not "next due"); an
//     item whose `due` is nil or not a plain `yyyy-MM-dd` day has NO date
//     and is never a candidate — the same no-guess parse `OrchpadStats`
//     was proven on (#903): `OrchpadStats.dueDate` is reused verbatim, so
//     the two surfaces cannot disagree about what a due day IS.
//   * `dayDelta` is a CALENDAR-day count (both endpoints are day-starts of
//     the same calendar), never an instant division — the #903 lesson, held
//     at the one place a day-count is drawn here.
//   * The mockup's progress bar and "0/7 steps" are NOT derivable: the
//     stored row type drops `subtasks`/`parent` (§7 stored shape), so no
//     subtask total or done-count exists at render time. Not drawn, per the
//     card's own rule — no number no projection serves.
//   * Priority prints only for 1...3 (the buckets' own vocabulary); a nil
//     or unknown priority prints nothing — never a guess.
//   * Tag pills take the FIRST TWO wire tags, display order verbatim: two
//     is a 158 pt tile budget, not a data limit, and re-sorting tags to
//     "pick better ones" would be an invention.
// ---------------------------------------------------------------------------

/// One selection pass. Plain values so the render harness and the decode
/// gate read the SAME struct the view consumes.
struct OrchpadNextDueSelection: Equatable {
    let item: OrchpadItemRow
    /// The START OF THE DUE DAY in the calendar the caller passed — a
    /// calendar day, never a UTC-midnight instant (the #903 rule).
    let dueDay: Date
    /// Due day minus the caller's today, in CALENDAR days: 0 is today, 1 is
    /// tomorrow, negative is overdue. `dateComponents(.day)` between two
    /// day-starts of one calendar is DST-safe, which an 86_400-division is not.
    let dayDelta: Int
}

enum OrchpadNextDue {
    /// The one selection. `now` is the surface clock the caller already uses
    /// (the view passes `entry.dataAt ?? entry.date`, a gate a fixed
    /// instant); today's cutoff is derived from it with the SAME calendar,
    /// exactly as `SmallOrchpadStats` derives its overdue cutoff.
    static func next(_ items: [OrchpadItemRow], now: Date,
                     calendar: Calendar = .current) -> OrchpadNextDueSelection? {
        let todayStart = calendar.startOfDay(for: now)
        var best: (row: OrchpadItemRow, day: Date)?
        for item in items {
            if OrchpadReading.isDone(item.status) { continue }
            guard let day = OrchpadStats.dueDate(item.due, calendar: calendar) else {
                continue // nil or malformed due: NO date, never a candidate.
            }
            // Strict `<` keeps the FIRST item of the pad's own order on a tie.
            if best == nil || day < best!.day {
                best = (item, day)
            }
        }
        guard let best else { return nil }
        let delta = calendar.dateComponents([.day], from: todayStart, to: best.day).day ?? 0
        return OrchpadNextDueSelection(item: best.row, dueDay: best.day, dayDelta: delta)
    }

    /// The header's right-hand word. Only `today`, `tomorrow` and `overdue`
    /// are PINNED by the mockup's vocabulary; anything further out is a
    /// compact `+Nd` so the row never invents a word the data did not say.
    static func relativeLabel(dayDelta: Int) -> String {
        if dayDelta < 0 { return "overdue" }
        switch dayDelta {
        case 0: return "today"
        case 1: return "tomorrow"
        default: return "+\(dayDelta)d"
        }
    }

    /// "Mon" — the due day's short weekday. A fixed locale is a PARAMETER
    /// (the gate pins en-GB; the view passes the user's own), because a
    /// formatter reading `autoupdatingCurrent` cannot be executed against
    /// committed fixtures.
    static func weekdayText(_ dueDay: Date, calendar: Calendar = .current,
                            locale: Locale = .autoupdatingCurrent) -> String {
        formatted("EEE", dueDay, calendar: calendar, locale: locale)
    }

    /// "7 Dec · P3" — the date and the priority ONLY when it has a bucket.
    static func dateLineText(_ selection: OrchpadNextDueSelection,
                             calendar: Calendar = .current,
                             locale: Locale = .autoupdatingCurrent) -> String {
        let date = formatted("d MMM", selection.dueDay, calendar: calendar, locale: locale)
        switch selection.item.priority {
        case 1, 2, 3: return "\(date) · P\(selection.item.priority!)"
        default: return date // nil or unknown: the date alone, never a guess.
        }
    }

    /// The pills: first two wire tags, "#"-prefixed, a wire value that
    /// already carries its own "#" is not doubled, and empty strings drop.
    static func tagPills(_ tags: [String]) -> [String] {
        var pills: [String] = []
        for tag in tags {
            let word = tag.hasPrefix("#") ? String(tag.dropFirst()) : tag
            guard !word.isEmpty else { continue }
            pills.append("#\(word)")
            if pills.count == 2 { break }
        }
        return pills
    }

    private static func formatted(_ format: String, _ date: Date,
                                  calendar: Calendar, locale: Locale) -> String {
        let f = DateFormatter()
        f.calendar = calendar
        f.locale = locale
        // #915 review: a DateFormatter's own timeZone defaults to the process
        // TimeZone.current, and at print time it overrides f.calendar's — so
        // a formatter given only the calendar renders `date` (a day-start in
        // calendar.timeZone) as the PREVIOUS/NEXT day whenever the host zone
        // disagrees with the calendar's (the #903 class, formatter side). The
        // day belongs to the calendar; the formatter must print it in it.
        f.timeZone = calendar.timeZone
        f.dateFormat = format
        return f.string(from: date)
    }
}
