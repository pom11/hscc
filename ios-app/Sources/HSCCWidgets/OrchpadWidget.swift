import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadWidget.swift — "Orchpad": the one configured pad's item rows.
//
// The section pattern is the themed widgets' own: a title row and dense
// rows, no scroll, no expand. A row is the item's title plus its note line
// (the note arrives already capped at 200 characters server-side — the
// lineLimits here are display clipping, never a second cap).
//
// ROWS. At most `OrchpadReading.largeRowLimit` rows on the large family,
// fewer on the smaller ones, always a PREFIX of the wire order. The route
// keeps the pad's own order and the pad puts pinned items first, so a prefix
// is "pinned first" without a client-side re-rank that could contradict the
// pad.
//
// READ-ONLY. One GET /v1/orchpad through WidgetDataClient; no create, no
// check-off, no url — the wire ships `has_url` booleans only, and this
// extension has no detail view to open.
// ---------------------------------------------------------------------------

// MARK: - Entry

struct OrchpadEntry: TimelineEntry {
    let date: Date
    let configured: Bool
    let feed: OrchpadFeed
    /// Set only when NOTHING usable came back.
    let failure: WidgetDataFailure?
    /// Set when real rows came from the snapshot because this read failed.
    let partialReason: WidgetDataFailure?
    /// Minutes since the stored rows were read; nil when this pass is live.
    let ageMinutes: Int?
    let refreshMinutes: Int
    let paused: Bool
    /// The clock this entry's staleness ages against, so a frozen entry can be
    /// aged against its own instant. The shipped providers all pass the real
    /// clock; only the render harness passes anything else (`StaleState.now`).
    /// Declared with the real clock as its default because this struct has no
    /// explicit init: an omitted argument then means exactly what it meant
    /// before the field existed (the #870 seam, same as NeedsMeEntry).
    var now: Date = Date()

    static let unconfigured = OrchpadEntry(
        date: .now, configured: false, feed: .empty, failure: nil,
        partialReason: nil, ageMinutes: nil,
        refreshMinutes: OrchpadTimelineProvider.defaultRefreshMinutes,
        paused: false)

    static func paused(refreshMinutes: Int) -> OrchpadEntry {
        OrchpadEntry(date: .now, configured: true, feed: .empty, failure: nil,
                     partialReason: nil, ageMinutes: nil,
                     refreshMinutes: refreshMinutes, paused: true)
    }

    // MARK: Gate copy

    var gateLine: String {
        if !configured { return "Set up the app to see the pad" }
        return "Paused in Settings"
    }

    var shortGateLabel: String {
        if !configured { return "Set up in HSCC" }
        return "Paused"
    }

    // MARK: The data's own clock

    var dataAt: Date? {
        if let ageMinutes {
            return now.addingTimeInterval(-Double(ageMinutes) * 60)
        }
        if failure != nil { return nil }
        return date
    }

    /// A failed read, an unavailable pad (the route's own `ok: false`), or a
    /// snapshot fallback — any state in which an empty list may NOT be
    /// called "clear".
    var isOffline: Bool {
        failure != nil || partialReason != nil || feed.isUnavailable
    }

    var staleState: StaleState? {
        guard configured, !paused else { return nil }
        return StaleState(dataAt: dataAt, fetchedAt: now,
                          refreshMinutes: refreshMinutes,
                          failed: isOffline || ageMinutes != nil,
                          now: now)
    }

    // MARK: The values the families draw

    var items: [OrchpadItemRow] { feed.items }
    var count: Int { feed.count }

    /// The contract's rule, same as Needs Me: empty is a claim only a
    /// successful, available read may make.
    var isPadClear: Bool {
        failure == nil && partialReason == nil && !feed.isUnavailable && feed.items.isEmpty
    }

    static var placeholder: OrchpadEntry {
        OrchpadEntry(
            date: .now, configured: true,
            feed: OrchpadFeed(items: [
                OrchpadItemRow(sampleId: 1, title: "Sample item 1",
                               note: "Sample note for the first item.",
                               boards: ["board-1"], status: "doing", hasUrl: true),
                OrchpadItemRow(sampleId: 2, title: "Sample item 2",
                               note: "Sample note for the second item.",
                               boards: ["board-1"], status: "todo", hasUrl: false),
                OrchpadItemRow(sampleId: 3, title: "Sample item 3",
                               note: "Sample note for the third item.",
                               boards: ["board-2"], status: "done", hasUrl: false),
            ], boards: ["board-1", "board-2"], count: 3, ok: true),
            failure: nil, partialReason: nil, ageMinutes: nil,
            refreshMinutes: OrchpadTimelineProvider.defaultRefreshMinutes,
            paused: false)
    }
}

/// The placeholder rows only: an `OrchpadItemRow` is built from a wire lite
/// row, and a placeholder must not fabricate one field at a time.
private extension OrchpadItemRow {
    init(sampleId id: Int, title: String, note: String, boards: [String],
         status: String, hasUrl: Bool) {
        self.init(lite: OrchpadItemLite(id: id, kind: "task",
                                        description: title, boards: boards,
                                        status: status, priority: nil,
                                        due: nil, tags: [],
                                        parent: nil, subtasks: nil,
                                        hasNotes: !note.isEmpty,
                                        hasUrl: hasUrl, notes: note,
                                        created: nil, updated: nil))
    }
}

// MARK: - Timeline provider

struct OrchpadTimelineProvider: TimelineProvider {
    static let defaultRefreshMinutes = 30

    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        guard refreshMinutes > 0 else { return nil }
        return Calendar.current.date(byAdding: .minute, value: refreshMinutes, to: now)
            ?? now.addingTimeInterval(TimeInterval(refreshMinutes * 60))
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpad)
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
                refreshMinutes: surface?.refreshMinutes ?? Self.defaultRefreshMinutes
            )
            completion(Timeline(entries: [entry],
                                policy: next.map { .after($0) } ?? .atEnd))
        }
    }

    // MARK: Fetch

    private func fetchEntry(surface: WidgetSurfaceSettings?) async -> OrchpadEntry {
        // Paused is decided before the client exists: zero requests, zero rows.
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

        let refresh = surface?.refreshMinutes ?? Self.defaultRefreshMinutes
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

struct OrchpadWidget: Widget {
    let kind = "OrchpadWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadTimelineProvider()) { entry in
            OrchpadWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad")
        .description("The configured pad's top items, pinned first, exactly as the pad lists them. Read-only.")
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge])
    }
}

struct OrchpadWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        switch family {
        case .systemLarge, .systemExtraLarge:
            LargeOrchpad(entry: entry)
        case .systemMedium:
            MediumOrchpad(entry: entry)
        default:
            SmallOrchpad(entry: entry)
        }
    }
}

// MARK: - Shared panes
//
// Internal, not private: OrchpadStatsWidget.swift renders the SAME gate,
// offline and clear copy, so "Set up", "Paused", "unavailable" and "Pad is
// clear" cannot drift between the two orchpad surfaces.

struct OrchpadGateView: View {
    let entry: OrchpadEntry

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Orchpad")
                .font(NativeStyle.label())
                .foregroundStyle(.secondary)
            Spacer(minLength: 0)
            Text(entry.shortGateLabel)
                .font(NativeStyle.hero(24))
                .foregroundStyle(.secondary)
                .lineLimit(2)
                .minimumScaleFactor(0.7)
            Text(entry.gateLine)
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
                .lineLimit(2)
            Spacer(minLength: 0)
            AsOfStamp(date: nil)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }
}

struct OrchpadOfflineView: View {
    let entry: OrchpadEntry
    var detailed = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .foregroundStyle(NativeStyle.bad)
                Text(entry.feed.isUnavailable ? "Pad unavailable"
                                              : (entry.failure?.shortLabel ?? "Offline"))
                    .font(NativeStyle.label())
                    .foregroundStyle(.primary)
            }
            Text(entry.feed.isUnavailable
                    ? "orchpad did not answer. These are not pad items."
                    : (entry.failure?.operatorLine ?? "The pad did not answer."))
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
                .lineLimit(detailed ? 3 : 2)
            Text("pad state unknown")
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
            Spacer(minLength: 0)
            AsOfStamp(date: entry.dataAt)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }
}

struct OrchpadClearView: View {
    let entry: OrchpadEntry
    var compact = false

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Orchpad")
                .font(NativeStyle.label())
                .foregroundStyle(.secondary)
            Text("Pad is clear")
                .font(NativeStyle.hero(compact ? 26 : 34))
                .foregroundStyle(NativeStyle.ok)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            Text("Nothing on the pad at \(NativeStyle.hhmm(entry.dataAt))")
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
                .lineLimit(2)
            Spacer(minLength: 0)
            AsOfStamp(date: entry.dataAt)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }
}

/// One pad row: a status bar, the title, and the note clipped to one line.
/// The note is never re-trimmed for data reasons — the 200-char cap is the
/// server's, a lineLimit is this row's typography.
private struct OrchpadRowView: View {
    let item: OrchpadItemRow
    var showNote = true

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            RoundedRectangle(cornerRadius: 1.5)
                .fill(Self.color(item.status))
                .frame(width: 3)
                .frame(maxHeight: .infinity)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 4) {
                    Text(item.title)
                        .font(NativeStyle.small())
                        .fontWeight(.semibold)
                        .foregroundStyle(OrchpadReading.isDone(item.status)
                                            ? .secondary : .primary)
                        .lineLimit(1)
                    if item.hasUrl {
                        // Honest breadcrumb: a url EXISTS. The wire never
                        // sends one, and this extension opens nothing.
                        Image(systemName: "link")
                            .font(NativeStyle.micro())
                            .foregroundStyle(.secondary)
                    }
                }
                if showNote, !item.note.isEmpty {
                    Text(item.note)
                        .font(NativeStyle.small())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            Spacer(minLength: 0)
        }
        .fixedSize(horizontal: false, vertical: true)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(item.title)\(item.note.isEmpty ? "" : ", \(item.note)")")
    }

    static func color(_ status: String?) -> Color {
        if OrchpadReading.isDone(status) { return NativeStyle.ok }
        if OrchpadReading.isInFlight(status) { return NativeStyle.warn }
        return .secondary
    }
}

// MARK: - Home Screen families

struct SmallOrchpad: View {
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
            } else {
                VStack(alignment: .leading, spacing: 6) {
                    HStack(alignment: .firstTextBaseline) {
                        Text("Orchpad")
                            .font(NativeStyle.label())
                            .foregroundStyle(.secondary)
                        Spacer(minLength: 0)
                        Text("\(entry.count)")
                            .font(NativeStyle.number(13, weight: .bold))
                            // Theme accent, like every other hero number —
                            // NativeStyle.accent is the fixed system tint and
                            // stayed blue under all five themes.
                            .foregroundStyle(style.accentColor)
                    }
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(entry.items.prefix(OrchpadReading.smallRowLimit)) { item in
                            OrchpadRowView(item: item)
                        }
                    }
                    Spacer(minLength: 0)
                    AsOfStamp(date: entry.dataAt)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                .stale(entry.staleState)
            }
        }
    }
}

struct MediumOrchpad: View {
    let entry: OrchpadEntry

    var body: some View {
        Group {
            if !entry.configured || entry.paused {
                OrchpadGateView(entry: entry)
            } else if entry.isOffline && entry.items.isEmpty {
                OrchpadOfflineView(entry: entry)
            } else if entry.isPadClear {
                OrchpadClearView(entry: entry)
            } else {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(alignment: .firstTextBaseline) {
                        Text("Orchpad · \(entry.count)")
                            .font(NativeStyle.label())
                            .foregroundStyle(.secondary)
                        Spacer(minLength: 0)
                        AsOfStamp(date: entry.dataAt)
                    }
                    VStack(alignment: .leading, spacing: 8) {
                        ForEach(entry.items.prefix(OrchpadReading.mediumRowLimit)) { item in
                            OrchpadRowView(item: item)
                        }
                    }
                    Spacer(minLength: 0)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                .stale(entry.staleState)
            }
        }
    }
}

struct LargeOrchpad: View {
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
                VStack(alignment: .leading, spacing: 8) {
                    HStack(alignment: .firstTextBaseline) {
                        Text("Orchpad · \(entry.count)")
                            .font(NativeStyle.label())
                            .foregroundStyle(.secondary)
                        Spacer(minLength: 0)
                        AsOfStamp(date: entry.dataAt)
                    }
                    VStack(alignment: .leading, spacing: 8) {
                        // The card's cap: <=6 rows, first six of the pad's
                        // own order = pinned first. No scroll, no expand.
                        ForEach(entry.items.prefix(OrchpadReading.largeRowLimit)) { item in
                            OrchpadRowView(item: item)
                        }
                    }
                    Spacer(minLength: 0)
                    AsOfStamp(date: entry.dataAt, prefix: "as of")
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                .stale(entry.staleState)
            }
        }
    }
}
