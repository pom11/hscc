import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadDashboardWidget.swift — "Pad dashboard": the configured pad as a
// three-column extra-large board (w16-XL mockup), the XL sibling of the
// orchpad list surfaces.
//
// WHY ANOTHER KIND, NOT A SETTINGS VARIANT: the family ruled this five
// times before this card (w11 stats, w12 next-due, w13 next-up, w14
// health, w15 board) — one mockup row is one layout, one kind renders one
// layout per family, and the Home Screen never holds two layouts of the
// same kind. A settings variant of `.widgetOrchpad` would need a new
// persisted per-surface choice AND a variant control the registry/settings
// surface does not model today; a registry case is the flow every prior
// orchpad card ran end-to-end.
//
// THE LAYOUT. Three columns over ONE wire read. LEFT: the w11 tallies
// (`OrchpadStats.project` — the open hero, the done share, the P3/P2/P1
// ladder). MIDDLE: the board roster (`OrchpadDashboard.roster` — the
// envelope's own board list, membership-counted). RIGHT: the w13 next-up
// ranking (`OrchpadNextUp.next`, same vocabulary, one rank function). No
// block recomputes what a shipped projection already owns.
//
// NOT DRAWN (the card's own rule — no number no projection serves): the
// mockup's header path string and its free-prose 'updated' line (AsOfStamp
// carries the read clock instead), the 15-day Activity chart and any age
// words ("11d") — the wire has no timestamps; the FOCUS single-item detail
// with its 0/7-step checklist — there is no per-item or subtask read; and
// the NOTES cards — only `hasNotes` ships, never note bodies.
//
// The provider, the `OrchpadSnapshotStore` snapshot and the
// gate/offline/clear dispatch are the orchpad family's own chain again:
// same wire, same rows, same "Set up"/"Paused"/"unavailable"/"Pad is
// clear" copy; a distinct timeline so this surface pauses and cadences
// independently.
// ---------------------------------------------------------------------------

// MARK: - Timeline provider

struct OrchpadDashboardTimelineProvider: TimelineProvider {
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        OrchpadTimelineProvider.nextRefreshDate(refreshMinutes: refreshMinutes, from: now)
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpadDashboard)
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

    // MARK: Fetch — the dashboard's rules, its own surface settings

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

struct OrchpadDashboardWidget: Widget {
    let kind = "OrchpadDashboardWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadDashboardTimelineProvider()) { entry in
            OrchpadDashboardWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad dashboard")
        .description("The pad as a board: tallies, per-board counts, next up. Read-only.")
        .supportedFamilies([.systemExtraLarge])
    }
}

struct OrchpadDashboardWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // systemExtraLarge is the ONLY shipped family (the "Pad" in the
        // mockup's own name); `default:` is defensive, not a second
        // layout — iOS cannot ask this widget for another.
        switch family {
        case .systemExtraLarge:
            XLDashboard(entry: entry)
        default:
            XLDashboard(entry: entry)
        }
    }
}

// MARK: - The extra-large layout

struct XLDashboard: View {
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

    private var stats: OrchpadPadStats {
        OrchpadStats.project(entry.items,
                             cutoff: Calendar.current.startOfDay(for: clock))
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: 6) {
            NativeHeader(title: "Orchpad · dashboard",
                         right: OrchpadDashboard.headerTally(entry.items))
            HStack(alignment: .top, spacing: 12) {
                SummaryColumn(stats: stats)
                    .frame(width: 150)
                RosterColumn(boards: entry.feed.boards, items: entry.items)
                    .frame(maxWidth: .infinity)
                NextUpColumn(items: entry.items, clock: clock)
                    .frame(width: 250)
            }
            .frame(maxHeight: .infinity, alignment: .top)
            AsOfStamp(date: entry.dataAt)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibilitySummary)
    }

    /// One spoken line per column — the combine-label the visual grid says
    /// in layout.
    private var accessibilitySummary: String {
        let s = stats
        let summary = "\(s.open) open of \(s.total), \(s.done) done. "
            + "P3 \(s.p3), P2 \(s.p2), P1 \(s.p1), \(s.overdue) overdue, \(s.tagged) tagged."
        let roster = OrchpadDashboard.roster(boards: entry.feed.boards, items: entry.items)
            .map { "\(OrchpadDashboard.boardTally($0)) on \($0.name)" }
            .joined(separator: "; ")
        let nextUp = OrchpadNextUp.next(entry.items).map { row in
            "#\(row.id) \(row.title)"
                + (OrchpadNextUp.priorityLabel(row.priority).map { ", \($0)" } ?? "")
                + (OrchpadNextUp.dueWord(row, now: clock).map { ", due \($0.word)" } ?? "")
        }.joined(separator: ", ")
        return "Orchpad dashboard. \(summary) \(roster). Next up: \(nextUp)"
    }
}

/// The 11 pt caption a column opens with, the mockup's uppercase section
/// labels — the header's own vocabulary, one step quieter on the right.
private struct ColumnHeader: View {
    let title: String
    var right: String? = nil

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 4) {
            Text(title)
                .font(NativeStyle.label())
                .textCase(.uppercase)
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Spacer(minLength: 4)
            if let right {
                Text(right)
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
        }
    }
}

// MARK: - Left column — the w11 tallies, re-laid-out

/// The summary column: the open hero, the done share over total, and the
/// three priority bars. Every number is `OrchpadStats.project`'s answer —
/// the ladder and the denominator are the w11 surface's own, drawn here in
/// a taller frame with room for the rows its small tile has no space for.
private struct SummaryColumn: View {
    let stats: OrchpadPadStats

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            ColumnHeader(title: "Summary", right: "\(stats.open) open")
            HStack(alignment: .firstTextBaseline, spacing: 4) {
                Text("\(stats.open)")
                    .font(NativeStyle.hero(28))
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.6)
                Text("of \(stats.total)")
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            VStack(alignment: .leading, spacing: 2) {
                MeterBar(value: stats.doneFraction, tint: NativeStyle.ok, height: 4)
                Text("\(stats.done)/\(stats.total) done")
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
            }
            VStack(alignment: .leading, spacing: 3) {
                priorityRow(3, stats.p3, stats.maxBucket)
                priorityRow(2, stats.p2, stats.maxBucket)
                priorityRow(1, stats.p1, stats.maxBucket)
            }
            .padding(.top, 2)
            VStack(alignment: .leading, spacing: 1) {
                Text("\(stats.overdue) overdue · \(stats.tagged) tagged")
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
            Spacer(minLength: 0)
        }
    }

    /// One priority rung — the w11 ladder's share of the SAME denominator
    /// (`maxBucket` keeps a lone 1 visible). The count is drawn beside the
    /// bar, never carried by its colour alone.
    @ViewBuilder
    private func priorityRow(_ priority: Int, _ count: Int, _ maxBucket: Int) -> some View {
        HStack(spacing: 4) {
            Text("P\(priority)")
                .font(NativeStyle.micro())
                .foregroundStyle(.secondary)
                .frame(width: 14, alignment: .leading)
            MeterBar(value: Double(count) / Double(maxBucket),
                     tint: priorityTint(priority), height: 4)
            Text("\(count)")
                .font(NativeStyle.micro())
                .monospacedDigit()
                .foregroundStyle(.secondary)
                .frame(width: 16, alignment: .trailing)
        }
    }

    /// P3 is the top bucket — the next-up ranking's own rank order, so the
    /// ladder and the queue cannot disagree about which rung leads.
    private func priorityTint(_ priority: Int) -> Color {
        switch priority {
        case 3: return NativeStyle.bad
        case 2: return NativeStyle.warn
        default: return NativeStyle.ok
        }
    }
}

// MARK: - Middle column — the roster

/// One row per board the envelope listed, counted over its MEMBERS (an
/// item on two boards counts under each — see OrchpadDashboard). A board
/// with no members is a real answer the envelope claimed and prints 0.
private struct RosterColumn: View {
    let boards: [String]
    let items: [OrchpadItemRow]

    var body: some View {
        let roster = OrchpadDashboard.roster(boards: boards, items: items)
        VStack(alignment: .leading, spacing: 3) {
            ColumnHeader(title: "Boards", right: "\(boards.count) boards")
            if roster.isEmpty {
                Text("No boards listed")
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
            }
            ForEach(roster, id: \.name) { board in
                RosterRow(board: board)
            }
            let hidden = OrchpadDashboard.hiddenBoards(boards: boards)
            if hidden > 0 {
                Text("+\(hidden) more")
                    .font(NativeStyle.micro())
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
    }
}

/// One roster row: the label, the membership tally, and the done share as
/// a bar so a 3/5 board reads differently from a 5/5 at a glance — the
/// numbers carry the claim, the bar only shapes it.
private struct RosterRow: View {
    let board: OrchpadDashboardBoard

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            HStack(alignment: .firstTextBaseline, spacing: 4) {
                Text(board.name)
                    .font(NativeStyle.small())
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                Spacer(minLength: 4)
                Text(OrchpadDashboard.boardTally(board))
                    .font(NativeStyle.micro())
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
            MeterBar(value: board.total > 0 ? Double(board.done) / Double(board.total) : 0,
                     tint: NativeStyle.ok, height: 3)
        }
    }
}

// MARK: - Right column — the w13 ranking, re-laid-out

/// The next-up list on its own column: the w13 ranking verbatim (P3 first,
/// wire order breaking ties, done never queued), drawn denser than the
/// medium tile with room for the priority word.
private struct NextUpColumn: View {
    let items: [OrchpadItemRow]
    let clock: Date

    var body: some View {
        let rows = OrchpadNextUp.next(items)
        VStack(alignment: .leading, spacing: 3) {
            ColumnHeader(title: "Next up", right: "by priority")
            ForEach(rows, id: \.id) { row in
                NextUpRow(item: row, clock: clock)
            }
            Spacer(minLength: 0)
        }
    }
}

/// One queued row: an open-row tick box (a DONE row never reaches this
/// list — w13's filter), the title, `#id · P-word` beneath, and the
/// relative due word on the right. No due word without a parseable day —
/// the family rule at that field.
private struct NextUpRow: View {
    let item: OrchpadItemRow
    let clock: Date
    @Environment(\.widgetStyle) private var style

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 5) {
            // One switch, two concrete stroke calls: `.quaternary` is a
            // ShapeStyle, not a Color, so the ink cannot live in one value.
            RoundedRectangle(cornerRadius: 3, style: .continuous)
                .strokeBorder(.quaternary, lineWidth: 1.5)
                .frame(width: 11, height: 11)
            VStack(alignment: .leading, spacing: 1) {
                Text(item.title)
                    .font(NativeStyle.small())
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                HStack(spacing: 4) {
                    Text("#\(item.id)")
                    if let priority = OrchpadNextUp.priorityLabel(item.priority) {
                        Text(priority)
                    }
                    if let status = OrchpadNextUp.statusWord(item.status) {
                        Text(status)
                    }
                }
                .font(NativeStyle.micro())
                .foregroundStyle(.secondary)
            }
            Spacer(minLength: 4)
            if let due = OrchpadNextUp.dueWord(item, now: clock) {
                Text(due.word)
                    .font(NativeStyle.micro())
                    .foregroundStyle(due.dayDelta < 0 ? NativeStyle.bad : style.accentColor)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
        }
    }
}
