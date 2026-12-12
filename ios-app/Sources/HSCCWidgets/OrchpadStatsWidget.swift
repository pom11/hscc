import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// OrchpadStatsWidget.swift — "Orchpad stats": the one configured pad as a
// dashboard (w11 mockup), NOT as rows.
//
// WHY A SECOND KIND, NOT A SETTINGS VARIANT: w11 and w12 are both
// systemSmall mockups of THIS surface with different layouts — one kind can
// only render one small layout at a time, so the Home Screen could never hold
// both. The registry's one-file-per-surface flow is also the only mechanism
// the settings store already speaks: `showSections` is a vocabulary of
// optional CONTENT sections, and this surface has no optional part — a
// Toggle for the ring or a bar would empty a stat block and make the totals
// lie. Same entry type, same provider path and the same `OrchpadReading`
// projection as the list widget; a distinct timeline so the two surfaces can
// be paused and cadenced independently.
//
// DATA. Every number is derived from the projected items by `OrchpadStats`
// (see its header for the honesty rules). The mockup's top-right board tag
// has NO per-widget identity on the wire (a pad spans N boards; naming one
// would be a fabrication) and "oldest <N>d" needs the `created` the stored
// rows deliberately drop — neither is drawn.
//
// The gate/offline/clear dispatch is the list widget's own chain, with its
// shared panes reused, so "Set up", "Paused", "unavailable" and "Pad is
// clear" read IDENTICALLY across the two orchpad surfaces.
// ---------------------------------------------------------------------------

// MARK: - Timeline provider

struct OrchpadStatsTimelineProvider: TimelineProvider {
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        OrchpadTimelineProvider.nextRefreshDate(refreshMinutes: refreshMinutes, from: now)
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetOrchpadStats)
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

struct OrchpadStatsWidget: Widget {
    let kind = "OrchpadStatsWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: OrchpadStatsTimelineProvider()) { entry in
            OrchpadStatsWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Orchpad stats")
        .description("The configured pad as tallies: open and done, priority buckets, tagged and overdue. Read-only.")
        .supportedFamilies([.systemSmall])
    }
}

struct OrchpadStatsWidgetView: View {
    let entry: OrchpadEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // systemSmall is the ONLY shipped family; `default:` is defensive,
        // not a second layout — iOS cannot ask this widget for another.
        switch family {
        case .systemSmall:
            SmallOrchpadStats(entry: entry)
        default:
            SmallOrchpadStats(entry: entry)
        }
    }
}

// MARK: - The w11 layout

struct SmallOrchpadStats: View {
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
                content
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
                    .stale(staleRule)
            }
        }
    }

    // The surface's one stale rule, bound once at the type the kit owns it
    // (`StaleState` is constructed by the entry, never here).
    private var staleRule: StaleState? { entry.staleState }

    private var stats: OrchpadPadStats {
        // The due-day cutoff is ONE value off the entry's own clock, so a
        // frozen render and a live reload apply the same rule at their own
        // instants (the #870 clock seam, same as the stale label).
        let now = entry.dataAt ?? entry.date
        let cutoff = Calendar.current.startOfDay(for: now)
        return OrchpadStats.project(entry.items, cutoff: cutoff)
    }

    private var content: some View {
        let stats = self.stats
        // The small tile fits only on tightened bands: every pt here is
        // budgeted against the 158 pt Home Screen tile — the stamp row is
        // what clips first when they loosen.
        return VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 5) {
                HSCCMarkChip(size: 12)
                // No board tag on the right: the pad spans N boards and the
                // wire gives one widget no identity to name — see header.
                Spacer(minLength: 0)
            }
            HStack(spacing: 8) {
                PadDoneRing(fraction: stats.doneFraction,
                            tint: style.accentColor,
                            lineWidth: 4)
                    .frame(width: 36, height: 36)
                VStack(alignment: .trailing, spacing: 1) {
                    Text("\(stats.open)")
                        .font(NativeStyle.hero(28))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                        .minimumScaleFactor(0.6)
                    Text(caption(stats))
                        .font(NativeStyle.small())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .minimumScaleFactor(0.7)
                }
                .frame(maxWidth: .infinity, alignment: .trailing)
            }
            VStack(alignment: .leading, spacing: 4) {
                bucketRow("P3", stats.p3, max: stats.maxBucket, tint: NativeStyle.bad)
                bucketRow("P2", stats.p2, max: stats.maxBucket, tint: NativeStyle.warn)
                // .secondary draws a MISMATCHED-INVISIBLE bar on the
                // .quaternary track (measured ember render); a dimmed ink is
                // the visible neutral that stays neutral in light and dark.
                // The dimmed ink is the SURFACE's primary, never the
                // Color.primary constant: a Color value of it follows the
                // system scheme, not the theme (WIDGET-THEME-INK: delta 1–15
                // per 255 on the four dark themes), and a tint is a Color
                // argument, so it must be read from the resolved style.
                bucketRow("P1", stats.p1, max: stats.maxBucket,
                          tint: style.primaryTextColor.opacity(0.55))
            }
            Spacer(minLength: 0)
            HStack(spacing: 6) {
                Image(systemName: "checkmark")
                    .foregroundStyle(.secondary)
                Text("\(stats.done)")
                    .foregroundStyle(.secondary)
                Image(systemName: "tag")
                    .foregroundStyle(.secondary)
                Text("\(stats.tagged)")
                    .foregroundStyle(.secondary)
                Image(systemName: "alarm")
                    .foregroundStyle(stats.overdue > 0 ? NativeStyle.bad : style.secondaryTextColor)
                Text("\(stats.overdue)")
                    .foregroundStyle(stats.overdue > 0 ? NativeStyle.bad : style.secondaryTextColor)
                Spacer(minLength: 0)
            }
            .font(NativeStyle.small())
            // "oldest 11d" is NOT drawn: it needs `created`, which the stored
            // row type drops (§7). No number the projection does not serve.
            AsOfStamp(date: entry.dataAt)
        }
    }

    /// The mockup's caption line: `open · 10% done`. One string, so it
    /// scales as one unit when 3 digits press the tile.
    private func caption(_ stats: OrchpadPadStats) -> String {
        guard let fraction = stats.doneFraction else { return "open" }
        let percent = Int((fraction * 100).rounded())
        return "open · \(percent)% done"
    }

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

/// The hero ring: a FULL track under a trimmed arc — not a system Gauge,
/// which always leaves its bottom gap (the w02 lesson, carried here). The
/// track is `.quaternary`, the same fill token `MeterBar` ships.
struct PadDoneRing: View {
    let fraction: Double?
    var tint: Color = NativeStyle.accent
    var lineWidth: CGFloat = 4

    var body: some View {
        ZStack {
            Circle()
                .stroke(.quaternary, lineWidth: lineWidth)
            if let fraction {
                Circle()
                    .trim(from: 0, to: min(max(fraction, 0), 1))
                    .stroke(tint, style: StrokeStyle(lineWidth: lineWidth, lineCap: .round))
                    .rotationEffect(.degrees(-90))
            }
        }
        .accessibilityHidden(true)
    }
}
