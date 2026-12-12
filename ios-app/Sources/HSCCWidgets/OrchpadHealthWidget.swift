import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadHealthWidget.swift — "Pad health": the configured pad as a
// two-band board (w14-M mockup) — a 2x2 stat grid over the open population
// and the P3/P2/P1 open-bucket bars.
//
// WHY ANOTHER KIND, NOT A SETTINGS VARIANT: the family already ruled this
// three times (w11 stats, w12 next-due, w13 next-up) — mockups are one
// layout per row, one kind renders one layout per family, and the Home
// Screen never holds two layouts of the same kind. The provider, the
// `OrchpadSnapshotStore` snapshot and the gate/offline/clear dispatch are
// the orchpad family's own chain again: same wire, same rows, same
// "Set up"/"Paused"/"unavailable"/"Pad is clear" copy; a distinct
// timeline so this surface pauses and cadences independently.
//
// DATA. The tallies are `OrchpadStats.project`'s (open/done and the
// buckets — the w11 surface's own projection, not a second count) plus
// `OrchpadHealth`'s two open-filter counts (notes, due). NOT drawn, per the
// card's own rule and the family's §7 ruling: the mockup's 15-day
// added/done histogram, `Oldest open: 11d (#3-#10)` and `Stalled >7d: 9 ·
// subtasks 0/7` all need fields the stored rows deliberately drop
// (`created`/`updated`, and the subtask ids) — no number no projection
// serves. The `due` cell is the mockup's clipped 3rd column's honest
// neighbour: a count the projection DOES serve, same shape, same band.
// ---------------------------------------------------------------------------

// MARK: - Timeline provider

struct OrchpadHealthTimelineProvider: TimelineProvider {
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        OrchpadTimelineProvider.nextRefreshDate(refreshMinutes: refreshMinutes, from: now)
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpadHealth)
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

struct OrchpadHealthWidget: Widget {
    let kind = "OrchpadHealthWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadHealthTimelineProvider()) { entry in
            OrchpadHealthWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad health")
        .description("The pad's open counts and priority buckets as one board. Read-only.")
        .supportedFamilies([.systemMedium])
    }
}

struct OrchpadHealthWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // systemMedium is the ONLY shipped family; `default:` is defensive,
        // not a second layout — iOS cannot ask this widget for another.
        switch family {
        case .systemMedium:
            MediumOrchpadHealth(entry: entry)
        default:
            MediumOrchpadHealth(entry: entry)
        }
    }
}

// MARK: - The medium layout

struct MediumOrchpadHealth: View {
    let entry: OrchpadEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        Group {
            if !entry.configured || entry.paused {
                OrchpadGateView(entry: entry)
            } else if entry.isOffline && entry.items.isEmpty {
                OrchpadOfflineView(entry: entry)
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

    /// The due-day cutoff is ONE value off the entry's own clock — the same
    /// frozen instant the stamp and the staleness age against (the #870
    /// seam, the w11 pattern) — so a frozen render and a live reload apply
    /// one rule at their own instants.
    private var stats: OrchpadPadStats {
        let now = entry.dataAt ?? entry.date
        let cutoff = Calendar.current.startOfDay(for: now)
        return OrchpadStats.project(entry.items, cutoff: cutoff)
    }

    private var notes: Int { OrchpadHealth.notesCount(entry.items) }

    private var due: Int { OrchpadHealth.dueCount(entry.items) }

    private var content: some View {
        let stats = self.stats
        // Every pt is budgeted against the 158 pt Home Screen M tile:
        // header 13 + stat rows 2 x 34 + bucket rows 3 x ~16 + stamp 13
        // with 3pt bands. The mockup's right-hand histogram and meta-text
        // columns have no projection to fill them (see header) — the two
        // bands above use the FULL width they would have shared, which is
        // the honest shape of a clipped mockup column.
        return VStack(alignment: .leading, spacing: 3) {
            NativeHeader(title: "Orchpad · health")
            HStack(alignment: .top, spacing: 8) {
                statCell("\(stats.open)", label: "open", neutral: true)
                statCell("\(stats.done)", label: "done", ink: NativeStyle.ok)
                statCell("\(notes)", label: "notes", ink: style.accentColor)
                statCell("\(due)", label: "due", neutral: true)
            }
            VStack(alignment: .leading, spacing: 3) {
                bucketRow("P3", stats.p3, max: stats.maxBucket, tint: NativeStyle.bad)
                bucketRow("P2", stats.p2, max: stats.maxBucket, tint: NativeStyle.warn)
                // .secondary draws an INDISTINGUISHABLE bar on the
                // .quaternary track (pixel-proven, the w11 ember render);
                // a dimmed primary ink is the visible neutral in both themes.
                // Read from the resolved style, never the Color.primary
                // constant: a Color value of it follows the system scheme,
                // not the theme, and disappears on the dark themes
                // (WIDGET-THEME-INK, measured delta 1-15 per 255).
                bucketRow("P1", stats.p1, max: stats.maxBucket,
                          tint: style.primaryTextColor.opacity(0.55))
            }
            .padding(.top, 2)
            Spacer(minLength: 0)
            AsOfStamp(date: entry.dataAt)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("Orchpad health: \(stats.open) open, \(stats.done) done, "
                            + "\(notes) with notes, \(due) due. "
                            + "P3 \(stats.p3), P2 \(stats.p2), P1 \(stats.p1).")
    }

    /// One stat cell: the number, the word under it. The neutral cells take
    /// the SHAPE STYLE `.primary`, never the `Color.primary` constant —
    /// the constant renders surface-BLACK through ImageRenderer (pixel-
    /// proven t_7e1e2139), the shape style is what every w11 hero prints.
    /// Two concrete call sites, no ink value to carry (a ShapeStyle is not
    /// a Color, the w13 PriorityBox ruling).
    private func statCell(_ value: String, label: String, neutral: Bool = false,
                          ink: Color = NativeStyle.accent) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Group {
                if neutral {
                    Text(value)
                        .foregroundStyle(.primary)
                } else {
                    Text(value)
                        .foregroundStyle(ink)
                }
            }
            .font(NativeStyle.hero(22))
            .lineLimit(1)
            .minimumScaleFactor(0.6)
            Text(label)
                .font(NativeStyle.label())
                .foregroundStyle(.secondary)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    /// The w11 bucket row verbatim in SHAPE (label · bar · count): same
    /// tokens, same 4 pt MeterBar, one `maxBucket` denominator so the three
    /// lengths compare within this board.
    private func bucketRow(_ label: String, _ count: Int, max: Int, tint: Color) -> some View {
        HStack(spacing: 6) {
            Text(label)
                .font(NativeStyle.number(11, weight: .bold))
                .foregroundStyle(tint)
            MeterBar(value: Double(count) / Double(max), tint: tint, height: 4)
                .frame(maxWidth: .infinity)
            Text("\(count)")
                .font(NativeStyle.number(11, weight: .semibold))
                .foregroundStyle(.primary)
                .frame(minWidth: 16, alignment: .trailing)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(label): \(count) open")
    }
}
