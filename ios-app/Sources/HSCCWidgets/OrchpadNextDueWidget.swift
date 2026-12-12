import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadNextDueWidget.swift — "Next due": the one configured pad's single
// most imminent open item (w12 mockup), NOT a list.
//
// WHY A THIRD KIND, NOT A SETTINGS VARIANT: w11's header already ruled this
// for w12 — both are systemSmall mockups of the orchpad surface with
// different layouts, and one kind can only render one small layout at a
// time, so the Home Screen could never hold both. The provider, the
// `OrchpadSnapshotStore` snapshot and the gate/offline/clear dispatch are
// the orchpad family's own chain again: same wire, same rows, same
// "Set up"/"Paused"/"unavailable"/"Pad is clear" copy; a distinct timeline
// so the three surfaces pause and cadence independently.
//
// DATA. Selection and every string come from `OrchpadNextDue` (see its
// header for the honesty rules). The mockup's progress bar and "0/7 steps"
// are NOT drawn: the stored row type drops `subtasks`/`parent` (§7 stored
// shape), so no step count exists at render time — no number no
// projection serves.
// ---------------------------------------------------------------------------

// MARK: - Timeline provider

struct OrchpadNextDueTimelineProvider: TimelineProvider {
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        OrchpadTimelineProvider.nextRefreshDate(refreshMinutes: refreshMinutes, from: now)
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpadNextDue)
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

struct OrchpadNextDueWidget: Widget {
    let kind = "OrchpadNextDueWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadNextDueTimelineProvider()) { entry in
            OrchpadNextDueWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad next due")
        .description("The pad's most imminent open item: due day, priority, tags. Read-only.")
        .supportedFamilies([.systemSmall])
    }
}

struct OrchpadNextDueWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // systemSmall is the ONLY shipped family; `default:` is defensive,
        // not a second layout — iOS cannot ask this widget for another.
        switch family {
        case .systemSmall:
            SmallOrchpadNextDue(entry: entry)
        default:
            SmallOrchpadNextDue(entry: entry)
        }
    }
}

// MARK: - The w12 layout

struct SmallOrchpadNextDue: View {
    let entry: OrchpadEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        Group {
            if !entry.configured || entry.paused {
                OrchpadGateView(entry: entry)
            } else if entry.isOffline && entry.items.isEmpty {
                OrchpadOfflineView(entry: entry)
            } else if entry.isPadClear {
                OrchpadClearView(entry: entry, compact: true)
            } else if selection == nil {
                // Real rows, none of them OPEN with a PARSEABLE due — the
                // honest answer is "no dated items", never a stale item and
                // never an empty frame pretending to be the mockup.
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

    /// The selection runs on the entry's own data clock — the same frozen
    /// instant the stamp and the staleness age against (the #870 seam).
    private var selection: OrchpadNextDueSelection? {
        let now = entry.dataAt ?? entry.date
        return OrchpadNextDue.next(entry.items, now: now)
    }

    private var content: some View {
        let sel = selection!
        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                HSCCMarkChip(size: 12)
                // The mockup's header word is 'DUE' — and it has to FIT next
                // to the right-hand 'tomorrow' at 158 pt: 'NEXT DUE'
                // truncated to 'NEXT D…' in the first render. One word wins.
                Text("DUE")
                    .font(NativeStyle.small().weight(.bold))
                    .foregroundStyle(.secondary)
                Spacer(minLength: 0)
                Text(OrchpadNextDue.relativeLabel(dayDelta: sel.dayDelta))
                    .font(NativeStyle.small())
                    .foregroundStyle(sel.dayDelta < 0 ? NativeStyle.bad : style.secondaryTextColor)
            }
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(OrchpadNextDue.weekdayText(sel.dueDay))
                    .font(NativeStyle.hero(26))
                    .foregroundStyle(style.accentColor)
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
                Text(OrchpadNextDue.dateLineText(sel))
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
                Spacer(minLength: 0)
            }
            Text(sel.item.title)
                .font(NativeStyle.sub()) // 13 pt semibold — the kit's 13-pt rung
                .foregroundStyle(.primary)
                .lineLimit(2)
                .truncationMode(.tail)
            Spacer(minLength: 0)
            HStack(spacing: 4) {
                Text("#\(sel.item.id)")
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
                ForEach(OrchpadNextDue.tagPills(sel.item.tags), id: \.self) { pill in
                    TagChip(text: pill)
                }
                Spacer(minLength: 0)
            }
            // The mockup's progress bar and "0/7 steps" are NOT drawn:
            // subtask totals are not on a stored row (§7) — see header.
            AsOfStamp(date: entry.dataAt)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Next due: \(OrchpadNextDue.relativeLabel(dayDelta: sel.dayDelta)), "
                            + "\(OrchpadNextDue.weekdayText(sel.dueDay)) "
                            + "\(OrchpadNextDue.dateLineText(sel)), \(sel.item.title)")
    }

    private var emptyContent: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                HSCCMarkChip(size: 12)
                Text("DUE")
                    .font(NativeStyle.small().weight(.bold))
                    .foregroundStyle(.secondary)
                Spacer(minLength: 0)
            }
            Spacer(minLength: 0)
            Text("No dated items")
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
            AsOfStamp(date: entry.dataAt)
        }
    }
}

/// One tag pill: a `.quaternary` capsule in `.secondary` ink — the same
/// system-fill pairing `MeterBar`'s track ships, so it reads on every theme
/// without a raw colour (the w11 lesson: never a second ink system).
private struct TagChip: View {
    let text: String

    var body: some View {
        Text(text)
            .font(NativeStyle.small())
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .truncationMode(.tail)
            .frame(maxWidth: 44, alignment: .leading)
            .padding(.horizontal, 5)
            .padding(.vertical, 2)
            .background(.quaternary, in: Capsule())
            .accessibilityHidden(true) // the combine-label above says it all
    }
}
