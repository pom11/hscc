import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadBoardWidget.swift — "Board": the configured pad grouped by board,
// the large sibling of the list surfaces (w15-L mockup).
//
// WHY ANOTHER KIND, NOT A SETTINGS VARIANT: the family ruled this four
// times before this card (w11 stats, w12 next-due, w13 next-up, w14
// health) — a mockup row is one layout, one kind renders one layout per
// family, and the Home Screen never holds two layouts of the same kind.
// A settings variant of `.widgetOrchpad` would need a new persisted
// per-surface choice AND a variant control the registry/settings surface
// does not model today; a registry case is the flow every prior orchpad
// card ran end-to-end.
//
// THE LAYOUT. `OrchpadReading`'s flat list draws a prefix of the wire
// order; this surface draws GROUPS — one section per board name, rows in
// wire order under their own header, a "+n more" tail on a truncated
// section, and a "+N more boards" footer when whole labelled boards fall
// outside `groupLimit` (see OrchpadBoard's honesty rules). Every number
// printed is `OrchpadBoard`'s answer over the FULL group, never over the
// drawn rows.
//
// NOT DRAWN (the card's own rule, the family's §7 ruling at the same
// fields): the mockup's per-group age words ("oldest 11d", "newest
// today") need `created`/`updated`, which the stored rows deliberately
// drop, and its subtask expansions ("+5 more steps") need the subtask
// ids, which are not stored either. No number no projection serves.
//
// The provider, the `OrchpadSnapshotStore` snapshot and the
// gate/offline/clear dispatch are the orchpad family's own chain again:
// same wire, same rows, same "Set up"/"Paused"/"unavailable"/"Pad is
// clear" copy; a distinct timeline so this surface pauses and cadences
// independently.
// ---------------------------------------------------------------------------

// MARK: - Timeline provider

struct OrchpadBoardTimelineProvider: TimelineProvider {
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        OrchpadTimelineProvider.nextRefreshDate(refreshMinutes: refreshMinutes, from: now)
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpadBoard)
    }

    func placeholder(in context: Context) -> OrchpadEntry { .placeholder }

    func getSnapshot(in context: Context, completion: @escaping (OrchpadEntry) -> Void) {
        let surface = Self.surface()
        Task { completion(await fetchEntry(surface: surface)) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<OrchpadEntry>) -> Void) {
        Task {
            let surface = Self.surface()
            let entry = await fetchEntry(surface: surface)
            let next = Self.nextRefreshDate(
                refreshMinutes: surface?.refreshMinutes ?? OrchpadTimelineProvider.defaultRefreshMinutes
            )
            completion(Timeline(entries: [entry],
                                policy: next.map { .after($0) } ?? .atEnd))
        }
    }

    // MARK: Fetch — the board's rules, its own surface settings

    private func fetchEntry(surface: WidgetSurfaceSettings?) async -> OrchpadEntry {
        if let surface, !surface.isActive {
            return .paused(refreshMinutes: surface.refreshMinutes)
        }
        let client = WidgetDataClient.makeIfConfigured()
        guard let client else { return .unconfigured }

        let outcome = await WidgetData.read(
            using: client,
            lastKnown: OrchpadSnapshotStore.lastKnown
        ) { c in
            switch await c.orchpadPad() {
            case .success(let payload):
                return .success(OrchpadFeed.from(payload))
            case .failure(let failure):
                return .failure(failure)
            }
        }

        let refresh = surface?.refreshMinutes ?? OrchpadTimelineProvider.defaultRefreshMinutes
        switch outcome {
        case .live(let feed, let fetchedAt):
            OrchpadSnapshotStore.save(feed, at: fetchedAt)
            return OrchpadEntry(date: fetchedAt, configured: true, feed: feed,
                                failure: nil, partialReason: nil, ageMinutes: nil,
                                refreshMinutes: refresh, paused: false)
        case .stale(let feed, let age, let reason):
            return OrchpadEntry(date: .now, configured: true, feed: feed,
                                failure: nil, partialReason: reason,
                                ageMinutes: age,
                                refreshMinutes: refresh, paused: false)
        case .failed(let failure):
            return OrchpadEntry(date: .now, configured: true, feed: .empty,
                                failure: failure, partialReason: nil,
                                ageMinutes: nil,
                                refreshMinutes: refresh, paused: false)
        }
    }
}

// MARK: - Widget

struct OrchpadBoardWidget: Widget {
    let kind = "OrchpadBoardWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadBoardTimelineProvider()) { entry in
            OrchpadBoardWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad board")
        .description("The pad grouped by board: section tallies, rows, due words. Read-only.")
        .supportedFamilies([.systemLarge])
    }
}

struct OrchpadBoardWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // systemLarge is the ONLY shipped family; `default:` is defensive,
        // not a second layout — iOS cannot ask this widget for another.
        switch family {
        case .systemLarge:
            LargeOrchpadBoard(entry: entry)
        default:
            LargeOrchpadBoard(entry: entry)
        }
    }
}

// MARK: - The large layout

struct LargeOrchpadBoard: View {
    let entry: OrchpadEntry

    var body: some View {
        Group {
            if !entry.configured || entry.paused {
                OrchpadGateView(entry: entry)
            } else if entry.isOffline && entry.items.isEmpty {
                OrchpadOfflineView(entry: entry, detailed: true)
            } else if entry.isPadClear {
                OrchpadClearView(entry: entry)
            } else {
                content
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                    .stale(staleRule)
            }
        }
    }

    // The surface's one stale rule, bound once at the type the kit owns it
    // (`StaleState` is constructed by the entry, never here).
    private var staleRule: StaleState? { entry.staleState }

    /// The rows run on the entry's own data clock — the same frozen
    /// instant the stamp and the staleness age against (the #870 seam).
    private var clock: Date { entry.dataAt ?? entry.date }

    private var sections: OrchpadBoardSections { OrchpadBoard.sections(entry.items) }

    private var content: some View {
        VStack(alignment: .leading, spacing: 4) {
            NativeHeader(title: "Orchpad · board",
                         right: OrchpadBoard.headerTally(entry.items))
            ForEach(sections.groups, id: \.name) { group in
                BoardSection(group: group, clock: clock)
            }
            // Cut boards announce themselves: the header still counts every
            // item, so a frame drawing two of N sections stays honest only
            // while it says so. nil footer when nothing was cut — no claim
            // of a truncation that did not happen.
            if let footer = sections.footer {
                Text(footer)
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
            AsOfStamp(date: entry.dataAt)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibilitySummary)
    }

    /// One spoken line per drawn row, grouped by section name — the
    /// combine-label the visual section headers say in layout. The
    /// footer, when drawn, is spoken too: a hidden section the ear does
    /// not hear is the same dishonesty the eye must not see.
    private var accessibilitySummary: String {
        let groups = sections.groups
        let tallies = groups.map { OrchpadBoard.groupTally($0) }.joined(separator: "; ")
        let rows = groups.map { group in
            "\(group.name): " + group.rows.map { row in
                "#\(row.id) \(row.title)"
                    + (OrchpadReading.isDone(row.status)
                        ? " (done)"
                        : (OrchpadBoard.dueWord(row, now: clock).map { ", due \($0.word)" } ?? ""))
            }.joined(separator: ", ")
                + (group.hidden > 0 ? ", +\(group.hidden) more" : "")
        }.joined(separator: "; ")
        var spoken = "Orchpad board. \(OrchpadBoard.headerTally(entry.items)). \(tallies). \(rows)"
        if let footer = sections.footer { spoken += ". \(footer)" }
        return spoken
    }
}

extension OrchpadBoard {
    /// The row's due word + how far off it is — the next-up surface's own
    /// answer (`OrchpadNextUp.dueWord`), surfaced here under the board's
    /// name so the view imports one vocabulary, never a second copy.
    static func dueWord(_ item: OrchpadItemRow, now: Date,
                        calendar: Calendar = .current) -> OrchpadNextUp.DueWord? {
        OrchpadNextUp.dueWord(item, now: now, calendar: calendar)
    }
}

/// One board section: the mockup's header line (board name left, the
/// FULL-group tally right), up to `OrchpadBoard.perGroupRowLimit` rows,
/// and the "+n more" tail when the group is truncated.
private struct BoardSection: View {
    let group: OrchpadBoardGroup
    let clock: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack(alignment: .firstTextBaseline, spacing: 4) {
                Text(group.name)
                    .font(NativeStyle.label())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                Spacer(minLength: 4)
                Text(OrchpadBoard.groupTally(group))
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
            ForEach(group.rows, id: \.id) { row in
                BoardRow(item: row, clock: clock)
            }
            if group.hidden > 0 {
                Text("+\(group.hidden) more")
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
            }
        }
    }
}

/// One grouped row: a checkbox that only claims what a REAL check is
/// (`done` — OrchpadReading's own test), the title, a meta line of id ·
/// tag pills, and the relative due word on the right — OPEN rows only.
/// A row with no parseable due prints no due word — the family rule at
/// that field.
private struct BoardRow: View {
    let item: OrchpadItemRow
    let clock: Date
    @Environment(\.widgetStyle) private var style

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 5) {
            CheckMark(isDone: OrchpadReading.isDone(item.status))
            VStack(alignment: .leading, spacing: 1) {
                Text(item.title)
                    .font(NativeStyle.small())
                    .foregroundStyle(OrchpadReading.isDone(item.status)
                                        ? .secondary : .primary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                HStack(spacing: 4) {
                    Text("#\(item.id)")
                    ForEach(OrchpadNextDue.tagPills(item.tags), id: \.self) { pill in
                        BoardTagPill(text: pill)
                    }
                }
                .font(NativeStyle.micro())
                .foregroundStyle(.secondary)
            }
            Spacer(minLength: 4)
            // A due WORD is a claim about an unmet obligation — a DONE row
            // has none, so its past due day prints nothing here (the check
            // says all the wire knows: it is done).
            if !OrchpadReading.isDone(item.status),
               let due = OrchpadBoard.dueWord(item, now: clock) {
                Text(due.word)
                    .font(NativeStyle.micro())
                    .foregroundStyle(due.dayDelta < 0 ? NativeStyle.bad : style.accentColor)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
        }
    }
}

/// The mockup's checkbox, and it claims exactly one state: a DONE item
/// gets the check in the kit's ok ink, an open item gets an EMPTY box —
/// the mockup's own amber "in flight" fill is NOT drawn, because
/// "started" has no stored field the box could honestly mean (todo and
/// doing would render identical claims). `.quaternary` is the kit's own
/// track token, never a raw colour.
private struct CheckMark: View {
    let isDone: Bool

    var body: some View {
        Group {
            if isDone {
                Image(systemName: "checkmark.circle.fill")
                    .font(NativeStyle.micro())
                    .foregroundStyle(NativeStyle.ok)
            } else {
                // One switch, two concrete stroke calls: `.quaternary` is a
                // ShapeStyle, not a Color, so the ink cannot live in one value.
                RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .strokeBorder(.quaternary, lineWidth: 1.5)
                    .frame(width: 11, height: 11)
            }
        }
        .frame(width: 12, height: 12)
        .accessibilityHidden(true) // the combine-label says done in words
    }
}

/// One tag pill — the same `.quaternary` capsule in `.secondary` ink the
/// w12/w13 tiles ship (the w11 lesson: never a second ink system). Declared
/// per file like its siblings, named for THIS file's row so the three
/// orchpad list surfaces stay independently compilable; the decode gate
/// pins the PILL TEXTS through `OrchpadNextDue.tagPills`, which all draw.
private struct BoardTagPill: View {
    let text: String

    var body: some View {
        Text(text)
            .font(NativeStyle.micro())
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .truncationMode(.tail)
            .frame(maxWidth: 44, alignment: .leading)
            .padding(.horizontal, 5)
            .padding(.vertical, 1)
            .background(.quaternary, in: Capsule())
            .accessibilityHidden(true) // the combine-label above says it all
    }
}
