import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadNextUpWidget.swift — "Next up": the configured pad's next queued
// items as a four-line list (w-BRIEF 4/M mockup), the medium sibling of the
// w12 "Next due" tile.
//
// WHY ANOTHER KIND, NOT A SETTINGS VARIANT: same ruling the w11/w12 pair
// already made for itself — two mockups of the same read at two different
// layouts cannot share one kind, because one kind renders one layout per
// family and the Home Screen would never hold both. The provider, the
// `OrchpadSnapshotStore` snapshot and the gate/offline/clear dispatch are
// the orchpad family's own chain again: same wire, same rows, same
// "Set up"/"Paused"/"unavailable"/"Pad is clear" copy; a distinct timeline
// so this surface pauses and cadences independently.
//
// DATA. The order, the tally and every string come from `OrchpadNextUp`
// (see its header for the honesty rules). The mockup's age column ("3d")
// is NOT drawn: the stored row type drops `created`/`updated` (§7 stored
// shape), so no age exists at render time — no number no projection
// serves. The subtask ☐ counter is likewise absent, the w12 ruling at the
// same missing field.
// ---------------------------------------------------------------------------

// MARK: - Timeline provider

struct OrchpadNextUpTimelineProvider: TimelineProvider {
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        OrchpadTimelineProvider.nextRefreshDate(refreshMinutes: refreshMinutes, from: now)
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpadNextUp)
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

    // MARK: Fetch — the list widget's rules, its own surface settings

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

struct OrchpadNextUpWidget: Widget {
    let kind = "OrchpadNextUpWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadNextUpTimelineProvider()) { entry in
            OrchpadNextUpWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad next up")
        .description("The pad's next queued items, by priority: id, status, tags, due. Read-only.")
        .supportedFamilies([.systemMedium])
    }
}

struct OrchpadNextUpWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // systemMedium is the ONLY shipped family; `default:` is defensive,
        // not a second layout — iOS cannot ask this widget for another.
        switch family {
        case .systemMedium:
            MediumOrchpadNextUp(entry: entry)
        default:
            MediumOrchpadNextUp(entry: entry)
        }
    }
}

// MARK: - The medium layout

struct MediumOrchpadNextUp: View {
    let entry: OrchpadEntry

    var body: some View {
        Group {
            if !entry.configured || entry.paused {
                OrchpadGateView(entry: entry)
            } else if entry.isOffline && entry.items.isEmpty {
                OrchpadOfflineView(entry: entry)
            } else if entry.isPadClear {
                OrchpadClearView(entry: entry)
            } else if rows.isEmpty {
                // Real rows, every one of them DONE — the queue is empty by
                // the same test the ranking used. The honest answer is
                // "Nothing queued", never a done row dressed as queued.
                emptyContent
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                    .stale(staleRule)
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

    private var rows: [OrchpadItemRow] { OrchpadNextUp.next(entry.items) }

    private var content: some View {
        VStack(alignment: .leading, spacing: 3) {
            // The header word and its tally are the mockup's own line:
            // title "Orchpad · next up", right "N open · P3 n · P2 n · n due".
            NativeHeader(title: "Orchpad · next up",
                         right: OrchpadNextUp.headerTally(entry.items))
            ForEach(rows, id: \.id) { row in
                NextUpRow(row: row, clock: clock)
            }
            Spacer(minLength: 0)
            AsOfStamp(date: entry.dataAt)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Orchpad next up: \(OrchpadNextUp.headerTally(entry.items)). "
                            + rows.map { "#\($0.id) \($0.title)" }.joined(separator: ", "))
    }

    private var emptyContent: some View {
        VStack(alignment: .leading, spacing: 4) {
            NativeHeader(title: "Orchpad · next up")
            Spacer(minLength: 0)
            Text("Nothing queued")
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
            AsOfStamp(date: entry.dataAt)
        }
    }
}

/// One queued item: a priority box, the title, and a meta line of
/// id · priority · status · tag pills, with the relative due word on the
/// right. Every printed piece is `OrchpadNextUp`'s answer — an absent
/// piece prints nothing rather than a guess.
private struct NextUpRow: View {
    let row: OrchpadItemRow
    let clock: Date
    @Environment(\.widgetStyle) private var style

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 5) {
            PriorityBox(priority: row.priority)
            VStack(alignment: .leading, spacing: 1) {
                Text(row.title)
                    .font(NativeStyle.small())
                    .foregroundStyle(.primary)
                    .lineLimit(1)
                    .truncationMode(.tail)
                HStack(spacing: 4) {
                    Text("#\(row.id)")
                    if let p = OrchpadNextUp.priorityLabel(row.priority) {
                        Text(p)
                            .foregroundStyle(ink)
                    }
                    if let w = OrchpadNextUp.statusWord(row.status) {
                        Text(w)
                    }
                    ForEach(OrchpadNextDue.tagPills(row.tags), id: \.self) { pill in
                        TagPill(text: pill)
                    }
                }
                .font(NativeStyle.micro())
                .foregroundStyle(.secondary)
            }
            Spacer(minLength: 4)
            if let due = OrchpadNextUp.dueWord(row, now: clock) {
                Text(due.word)
                    .font(NativeStyle.micro())
                    .foregroundStyle(due.dayDelta < 0 ? NativeStyle.bad : style.accentColor)
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
        }
    }

    /// The box border follows the same bucket test as the ranking and the
    /// P-label — one rank function deciding all three, so colour, word and
    /// position cannot disagree about what a priority IS. The neutral ink is
    /// the style's secondary text, not a system-scheme Color value (WIDGET-
    /// THEME-INK: a Color.constant of primary/secondary follows the phone).
    private var ink: Color {
        switch row.priority {
        case 3: return NativeStyle.bad
        case 2: return NativeStyle.warn
        default: return style.secondaryTextColor
        }
    }
}

/// The mockup's checkbox shape, drawn as a BORDER in the priority's ink:
/// nothing is checked, so filling it would claim a state the row does not
/// carry. `.quaternary` is the kit's own fill token (MeterBar's track),
/// never a raw colour.
private struct PriorityBox: View {
    let priority: Int?

    var body: some View {
        // One switch, three concrete stroke calls: `.quaternary` is a
        // ShapeStyle, not a Color, so the ink cannot live in one value.
        Group {
            switch priority {
            case 3:
                RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .strokeBorder(NativeStyle.bad, lineWidth: 1.5)
            case 2:
                RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .strokeBorder(NativeStyle.warn, lineWidth: 1.5)
            default:
                RoundedRectangle(cornerRadius: 3, style: .continuous)
                    .strokeBorder(.quaternary, lineWidth: 1.5)
            }
        }
        .frame(width: 11, height: 11)
        .accessibilityHidden(true) // the P-label next to it says it in words
    }
}

/// One tag pill — the same `.quaternary` capsule in `.secondary` ink the
/// w12 tile ships (the w11 lesson: never a second ink system). Declared
/// `private` per file like its w12 sibling; the two cannot drift apart in
/// SHAPE because the decode gate pins the PILL TEXTS through
/// `OrchpadNextDue.tagPills`, which both draw.
private struct TagPill: View {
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
