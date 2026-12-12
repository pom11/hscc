import Foundation

// ---------------------------------------------------------------------------
// OrchpadBoard.swift — the "Board" surface's grouping and tallies.
//
// The large surface draws the pad GROUPED BY BOARD (w15-L mockup): one
// section per board name, the board's rows under its header, and a
// "+n more" tail whenever a section is truncated. The group key is the
// item's FIRST board label — the same label list every other orchpad
// surface already prints — and a row with no board labels is its own
// section, because dropping it would make the board look emptier than
// the pad is.
//
// HONESTY RULES.
//   * Section names come from the wire and nothing else: no section name is
//     translated, reworded, invented, or merged. Grouping is FIRST-BOARD:
//     an item's section is the FIRST non-empty label `groupKey` finds, so
//     an item on two boards appears exactly once, under its first label —
//     never repeated under the later ones. One row per item, the same
//     shape every other orchpad surface prints.
//   * Section order = the first appearance of each first-board label in
//     the wire order. The route keeps the pad's own order, pinned items
//     first, so the first-seen rule is "the board that owns the topmost
//     pinned item first" — a sort by name would contradict the pad.
//   * Row order inside a section = wire order, verbatim: no re-rank
//     (the family-wide ORDER rule, OrchpadReading's header).
//   * The section tally counts the FULL group before truncation —
//     "0/9 done" over nine rows with three drawn is a truthful count of
//     nine, and the "+n more" tail says exactly why only three are drawn.
//     "N done / M" with M = the group's row count, the mockup's shape;
//     the due count is the family's parseable-due rule
//     (`OrchpadStats.dueDate`), so no malformed date is ever counted.
//   * A cut group is ALWAYS announced, whichever group it is, because the
//     header counts every item and a silently dropped section is a frame
//     that lies about the pad. Two nouns, because the two cuts are two
//     facts:
//       * a cut LABELLED board prints "+N more boards", N = the labelled
//         boards left off screen;
//       * a cut NO-LABEL group prints "+K more items", K = its item count.
//         It is never counted into N — it has no board name, and a footer
//         calling it "a board" would claim a board the wire never named.
//         Nor is it dropped: those rows are pad items and the header
//         already counts them, so "items" is the only true word left.
//     When BOTH fall outside the budget the footer carries both clauses,
//     boards first (the mockup's bigger claim first), joined by " · ".
//     Each word stays static at any count — the reviewer's copy, the
//     family's one string per clause, never re-inflected.
//   * NOT DRAWN (the card's own rule, the family's §7 ruling at the same
//     fields): the mockup's age words ("oldest 11d", "+5 more steps")
//     need `created`/`updated` and the subtask ids, which the stored row
//     type deliberately drops. No number no projection serves.
//   * `perGroupRowLimit` is a display budget for the large frame, proven
//     by the render harness, not a claim about the pad.
// ---------------------------------------------------------------------------

/// One board section as the surface draws it.
struct OrchpadBoardGroup: Equatable, Sendable {
    /// The board label, verbatim from the wire — or `noBoardName` when this
    /// is the no-label group.
    let name: String
    /// The rows the surface draws: at most `OrchpadBoard.perGroupRowLimit`,
    /// the group's own order, never a re-rank.
    let rows: [OrchpadItemRow]
    /// The group's FULL row count, pre-truncation — the "9" of "0/9 done".
    let total: Int
    /// Done rows among the FULL group.
    let done: Int
    /// Open rows of the FULL group with a PARSEABLE due day.
    let due: Int

    /// Rows cut for space (`total − rows.count`); 0 when nothing is hidden,
    /// in which case the surface draws no tail line.
    var hidden: Int { total - rows.count }
}

/// The grouped projection's whole answer: the sections to draw, plus what
/// the display budget hid. Carrying the hidden counts out of the
/// projection is what lets the surface announce the truncation instead of
/// dropping sections silently (the honesty rule above).
struct OrchpadBoardSections: Equatable, Sendable {
    /// Drawn sections, first-seen order, never more than `groupLimit`.
    let groups: [OrchpadBoardGroup]
    /// Labelled boards beyond `groupLimit` — the ones NOT drawn. The
    /// no-label group is never counted here: it is not a board name.
    let hiddenBoards: Int
    /// Items in the no-label group when THAT is the group cut — 0 when the
    /// group is drawn or the pad has no such group. The header counts
    /// these rows, so they get a word even though no board name is
    /// available: "items" is the only noun the wire supports.
    let hiddenItems: Int

    /// The footer line when anything is cut, nil when nothing is —
    /// "+0 more boards" would claim a truncation that did not happen.
    var footer: String? {
        var clauses: [String] = []
        if hiddenBoards > 0 { clauses.append("+\(hiddenBoards) more boards") }
        if hiddenItems > 0 { clauses.append("+\(hiddenItems) more items") }
        return clauses.isEmpty ? nil : clauses.joined(separator: " · ")
    }
}

enum OrchpadBoard {
    /// The copy name for the group of items that carry no board label.
    /// A word, not a guess: it says exactly why the group exists.
    static let noBoardName = "No board"

    /// Rows one section draws. 3 x 2 one-line rows + 2 section headers
    /// (10-12pt) + header + stat strip + stamp is the 338-354 pt large
    /// budget, proven by the render harness.
    static let perGroupRowLimit = 3

    /// Max sections drawn. Section 1 = the board of the topmost wire row,
    /// section 2 = the next NEW first-board label. "2" is a display
    /// budget, never a claim the pad has two boards.
    static let groupLimit = 2

    /// The group key: the item's FIRST board label, trimmed; nil when the
    /// row carries no usable label (the first empty label never shadows
    /// later ones).
    static func groupKey(_ item: OrchpadItemRow) -> String? {
        for board in item.boards {
            let trimmed = board.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { return trimmed }
        }
        return nil
    }

    /// The one grouped projection: sections in first-seen order, rows in
    /// wire order, tallies over the full groups, display limits applied.
    /// Every count is of the FULL group, computed before any truncation.
    /// The result carries both hidden counts so the surface can print the
    /// footer instead of cutting sections silently.
    static func sections(_ items: [OrchpadItemRow],
                         calendar: Calendar = .current) -> OrchpadBoardSections {
        var orderedKeys: [String?] = []
        var members: [String?: [OrchpadItemRow]] = [:]
        for item in items {
            let key = groupKey(item)
            if members[key] == nil { orderedKeys.append(key) }
            members[key, default: []].append(item)
        }
        let drawn = orderedKeys.prefix(groupLimit).map { key -> OrchpadBoardGroup in
            let full = members[key] ?? []
            let done = full.filter { OrchpadReading.isDone($0.status) }.count
            let due = full.filter {
                !OrchpadReading.isDone($0.status)
                    && OrchpadStats.dueDate($0.due, calendar: calendar) != nil
            }.count
            return OrchpadBoardGroup(
                name: key ?? noBoardName,
                rows: Array(full.prefix(perGroupRowLimit)),
                total: full.count,
                done: done,
                due: due)
        }
        let cut = orderedKeys.dropFirst(groupLimit)
        // Only LABELLED keys count as hidden boards — the no-label group
        // has no name to announce as a board. It is still counted, as
        // ITEMS, on the next line: dropping it silently is the defect the
        // reviewer caught (the header tallies those very rows).
        let hiddenBoards = cut.filter { $0 != nil }.count
        // Keys are unique, so at most one nil key can sit in `cut`; its
        // member list is that whole group, and its size is the K.
        let hiddenItems = cut.contains { $0 == nil } ? (members[nil]?.count ?? 0) : 0
        return OrchpadBoardSections(groups: Array(drawn),
                                    hiddenBoards: hiddenBoards,
                                    hiddenItems: hiddenItems)
    }

    /// The section header's right-hand tally — the mockup's "0/9 done · 1 due"
    /// shape over the FULL group: done rows and, after the separator, the
    /// parseable-due open rows. Zeroes are real counts and print as 0.
    static func groupTally(_ group: OrchpadBoardGroup) -> String {
        "\(group.done)/\(group.total) done · \(group.due) due"
    }

    /// The header's right-hand tally: the wire count with the done share —
    /// the mockup's "<N> items · <P>% done" shape. The two counts are the
    /// wire's; the percent is their quotient, the same done-over-TOTAL
    /// arithmetic `OrchpadPadStats.doneFraction` defines, rounded to the
    /// whole percent the frame can print. An empty pad draws no share:
    /// "0% done" of zero rows is a fraction the pad never claimed.
    static func headerTally(_ items: [OrchpadItemRow]) -> String {
        let done = items.filter { OrchpadReading.isDone($0.status) }.count
        guard !items.isEmpty else { return "\(items.count) items" }
        let percent = Int((Double(done) * 100 / Double(items.count)).rounded())
        return "\(items.count) items · \(percent)% done"
    }

    /// The row's due word + how far off it is — the next-up surface's own
    /// answer (`OrchpadNextUp.dueWord`), surfaced here under the board's
    /// name so the view and this projection import one vocabulary, never a
    /// second copy. Lives with the projection so the spoken summary below
    /// — which needs the SAME words the rows draw — is runnable.
    static func dueWord(_ item: OrchpadItemRow, now: Date,
                        calendar: Calendar = .current) -> OrchpadNextUp.DueWord? {
        OrchpadNextUp.dueWord(item, now: now, calendar: calendar)
    }

    /// The one spoken line for the whole surface: the header tally, one
    /// spoken tally per section, one per drawn row, and the FOOTER when
    /// anything is cut. The view's `accessibilityLabel` is exactly this
    /// string, so the gate that runs this function speaks what the ear
    /// hears — a hidden section the ear does not hear is the same
    /// dishonesty the eye must not see.
    static func spokenSummary(items: [OrchpadItemRow],
                              sections: OrchpadBoardSections,
                              now: Date,
                              calendar: Calendar = .current) -> String {
        let tallies = sections.groups.map { groupTally($0) }.joined(separator: "; ")
        let rows = sections.groups.map { group in
            "\(group.name): " + group.rows.map { row in
                "#\(row.id) \(row.title)"
                    + (OrchpadReading.isDone(row.status)
                        ? " (done)"
                        : (dueWord(row, now: now, calendar: calendar)
                            .map { ", due \($0.word)" } ?? ""))
            }.joined(separator: ", ")
                + (group.hidden > 0 ? ", +\(group.hidden) more" : "")
        }.joined(separator: "; ")
        var spoken = "Orchpad board. \(headerTally(items)). \(tallies). \(rows)"
        if let footer = sections.footer { spoken += ". \(footer)" }
        return spoken
    }
}
