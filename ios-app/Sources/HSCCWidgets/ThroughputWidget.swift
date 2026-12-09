import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// ThroughputWidget.swift — "Throughput" (mockups w05-S / w09-M, Wave-B/C),
// what the fleet decodes per second and the queue that feeds it.
//
// systemSmall + systemMedium, by design: the small tile is the rate and its
// 1 h line (w05); the medium adds the serving queue beside it (w09) —
// Running, Waiting and Prefill from the SAME history read.
//
// READ-ONLY. ONE GET through WidgetDataClient per refresh —
// `/v1/cluster/history?window=1h&metrics=gen_tps,prompt_tps,run,wait` —
// inside the contract's 2-request budget for a surface, spent on this
// surface's cadence. One read feeds every drawn number, so the hero and the
// queue can never be two different instants.
//
// What the w09 mockup draws and the wire has no field for is NOT drawn:
// the "/ 20" capacity (no route serves a queue capacity), the decimal
// Waiting (.244) (`wait` is a whole-request count), and "back off at 3"
// (no backoff field exists). The PR body says so; no invented pixels.
//
// No accessory family, so per the standing ruling for these kinds there is
// deliberately NO `shortGateLabel`: a label-only copy no family can reach is
// an unreachable string, not a courtesy for symmetry.
// ---------------------------------------------------------------------------

// MARK: - Entry

struct ThroughputEntry: TimelineEntry {
    let date: Date
    let configured: Bool
    /// The projected surface. nil only on a failed read (see `failure`).
    let reading: ThroughputReading?
    /// Set only when the read failed outright.
    let failure: WidgetDataFailure?
    let refreshMinutes: Int
    let paused: Bool
    /// The clock this entry ages against (the Node/NeedsMe shape): the
    /// shipped providers pass the real clock; only the render harness passes
    /// the fixture instant. Defaulted because this struct has no explicit
    /// init, so an omitted argument means exactly what it meant before.
    var now: Date = Date()

    static let unconfigured = ThroughputEntry(
        date: .now, configured: false, reading: nil, failure: nil,
        refreshMinutes: ThroughputTimelineProvider.defaultRefreshMinutes, paused: false)

    static func paused(refreshMinutes: Int) -> ThroughputEntry {
        ThroughputEntry(date: .now, configured: true, reading: nil, failure: nil,
                        refreshMinutes: refreshMinutes, paused: true)
    }

    /// A read that answered but served nothing readable is NOT data: the
    /// view's no-data line wins over a hero of dashes.
    static func empty(refreshMinutes: Int) -> ThroughputEntry {
        ThroughputEntry(date: .now, configured: true,
                        reading: ThroughputReading(headline: nil, spark: [],
                                                   running: nil, waiting: nil,
                                                   prefill: nil),
                        failure: nil, refreshMinutes: refreshMinutes, paused: false)
    }

    // MARK: Gate copy

    var gateLine: String {
        if !configured { return "Set up the app to watch throughput" }
        return "Paused in Settings"
    }

    // MARK: The data's own clock

    var dataAt: Date? {
        if failure != nil { return nil }
        return date
    }

    var isOffline: Bool { failure != nil }

    var staleState: StaleState? {
        guard configured, !paused else { return nil }
        return StaleState(dataAt: dataAt, fetchedAt: now,
                          refreshMinutes: refreshMinutes,
                          failed: isOffline,
                          now: now)
    }

    // MARK: The values the sizes draw

    var heroValue: String? { reading?.headline }
    var unit: String { ThroughputReading.unit }
    var sparkValues: [Double] { reading?.spark ?? [] }
    var runningLine: String { reading?.running ?? ThroughputReading.dash }
    var waitingLine: String { reading?.waiting ?? ThroughputReading.dash }
    var prefillLine: String { reading?.prefill ?? ThroughputReading.dash }
    var hasData: Bool {
        reading?.headline != nil || !(reading?.spark.isEmpty ?? true)
    }

    static var placeholder: ThroughputEntry {
        ThroughputEntry(
            date: .now, configured: true,
            reading: ThroughputReading(
                headline: "42",
                spark: [30, 36, 33, 40, 38, 42],
                running: "1", waiting: "0", prefill: "0.8k"),
            failure: nil,
            refreshMinutes: ThroughputTimelineProvider.defaultRefreshMinutes,
            paused: false)
    }
}

// MARK: - Timeline provider

struct ThroughputTimelineProvider: TimelineProvider {
    static let defaultRefreshMinutes = 30

    // GATE-SLICE-BEGIN: throughput_cadence
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        guard refreshMinutes > 0 else { return nil }
        return Calendar.current.date(byAdding: .minute, value: refreshMinutes, to: now)
            ?? now.addingTimeInterval(TimeInterval(refreshMinutes * 60))
    }
    // GATE-SLICE-END: throughput_cadence

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetThroughput)
    }

    func placeholder(in context: Context) -> ThroughputEntry { .placeholder }

    func getSnapshot(in context: Context, completion: @escaping (ThroughputEntry) -> Void) {
        let surface = Self.surface()
        Task { completion(await fetchEntry(surface: surface)) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<ThroughputEntry>) -> Void) {
        Task {
            let surface = Self.surface()
            let entry = await fetchEntry(surface: surface)
            guard let next = Self.nextRefreshDate(
                refreshMinutes: surface?.refreshMinutes ?? Self.defaultRefreshMinutes
            ) else {
                completion(Timeline(entries: [entry], policy: .atEnd))
                return
            }
            completion(Timeline(entries: [entry], policy: .after(next)))
        }
    }

    // MARK: Fetch

    private func fetchEntry(surface: WidgetSurfaceSettings?) async -> ThroughputEntry {
        // Paused is decided before the client exists: zero requests, zero rows.
        if let surface, !surface.isActive {
            return .paused(refreshMinutes: surface.refreshMinutes)
        }
        let client = WidgetDataClient.makeIfConfigured()
        guard let client else { return .unconfigured }

        let refresh = surface?.refreshMinutes ?? Self.defaultRefreshMinutes
        // The history read IS the surface: one request, so every drawn
        // number is one instant. A failure is the entry's failure, carrying
        // the client's own reason (never a re-worded second one).
        switch await client.clusterHistory(window: ThroughputReading.requestWindow,
                                           metrics: ThroughputReading.requestMetrics) {
        case .failure(let failure):
            return ThroughputEntry(date: .now, configured: true, reading: nil,
                                   failure: failure, refreshMinutes: refresh,
                                   paused: false)
        case .success(let history):
            return ThroughputEntry(date: .now, configured: true,
                                   reading: ThroughputReading.project(history: history),
                                   failure: nil, refreshMinutes: refresh,
                                   paused: false)
        }
    }
}

// MARK: - Widget

struct ThroughputWidget: Widget {
    let kind = "ThroughputWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: ThroughputTimelineProvider()) { entry in
            ThroughputWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Throughput")
        .description("Fleet decode rate, its last hour, and the serving queue — running, waiting, prefill. Read-only.")
        #if os(iOS)
        .supportedFamilies([.systemSmall, .systemMedium])
        #else
        .supportedFamilies([.systemSmall, .systemMedium])
        #endif
    }
}

struct ThroughputWidgetView: View {
    let entry: ThroughputEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // Two shipped families. `default:` is defensive, not a third layout:
        // the widget declares systemSmall + systemMedium only, so nothing
        // else can reach it — the large slugs answer with the small body
        // rather than an invented one.
        switch family {
        case .systemMedium:
            MediumThroughput(entry: entry)
        default:
            SmallThroughput(entry: entry)
        }
    }
}

// MARK: - The branch heads (shared by both sizes)

/// The `!configured || paused` copy, in one place so the two sizes can never
/// drift on what a locked tile says.
private struct ThroughputGateText: View {
    let entry: ThroughputEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        Text(entry.gateLine)
            .font(style.font(size: NativeStyle.smallSize))
            .foregroundStyle(style.secondaryTextColor)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }
}

/// The read-failed / answered-empty heads (the Node branch order, one step
/// each: gate → offline → empty → data).
private struct ThroughputStateText: View {
    let text: String
    @Environment(\.widgetStyle) private var style

    var body: some View {
        Text(text)
            .font(style.font(size: NativeStyle.smallSize))
            .foregroundStyle(style.secondaryTextColor)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }
}

// MARK: - systemSmall (w05)

struct SmallThroughput: View {
    let entry: ThroughputEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        if !entry.configured || entry.paused {
            ThroughputGateText(entry: entry)
        } else if entry.isOffline {
            // The read-failed head keeps the last data's clock (the Node
            // offline footer): a failed read is stated WITH its timestamp.
            VStack(alignment: .leading, spacing: style.spacing(3)) {
                AsOfStamp(date: entry.dataAt, prefix: "offline")
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else if !entry.hasData {
            ThroughputStateText(text: "no throughput in the \(ThroughputReading.windowLabel)")
        } else {
            VStack(alignment: .leading, spacing: style.spacing(3)) {
                NativeHeader(title: "Tokens")
                ThroughputHero(entry: entry)
                Text("decode, whole fleet")
                    .font(style.font(size: NativeStyle.smallSize))
                    .foregroundStyle(style.secondaryTextColor)
                    .lineLimit(1)
                ThroughputSpark(values: entry.sparkValues)
                    .fill(style.accentColor.opacity(0.14))
                    .stroke(style.accentColor, lineWidth: 1)
                    .frame(height: style.scaled(26))
                Spacer(minLength: 0)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
            .stale(entry.staleState)
        }
    }
}

// MARK: - systemMedium (w09)

struct MediumThroughput: View {
    let entry: ThroughputEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        if !entry.configured || entry.paused {
            ThroughputGateText(entry: entry)
        } else if entry.isOffline {
            VStack(alignment: .leading, spacing: style.spacing(3)) {
                AsOfStamp(date: entry.dataAt, prefix: "offline")
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else if !entry.hasData {
            ThroughputStateText(text: "no throughput in the \(ThroughputReading.windowLabel)")
        } else {
            VStack(alignment: .leading, spacing: style.spacing(5)) {
                NativeHeader(title: "Throughput", right: ThroughputReading.windowLabel)
                HStack(alignment: .top, spacing: style.spacing(12)) {
                    VStack(alignment: .leading, spacing: style.spacing(3)) {
                        ThroughputHero(entry: entry)
                        ThroughputSpark(values: entry.sparkValues)
                            .fill(style.accentColor.opacity(0.14))
                            .stroke(style.accentColor, lineWidth: 1)
                            .frame(height: style.scaled(34))
                    }
                    .frame(maxWidth: .infinity)
                    VStack(alignment: .leading, spacing: style.spacing(6)) {
                        ThroughputStatRow(label: "Running", value: entry.runningLine)
                        ThroughputStatRow(label: "Waiting", value: entry.waitingLine)
                        ThroughputStatRow(label: "Prefill", value: entry.prefillLine,
                                          unit: entry.unit)
                    }
                    .fixedSize()
                }
                Spacer(minLength: 0)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
            .stale(entry.staleState)
        }
    }
}

// MARK: - Pieces

/// The 119 + baseline unit, shared verbatim by both sizes so the medium is
/// the small hero plus a queue, not a second rendering of the same number.
private struct ThroughputHero: View {
    let entry: ThroughputEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 3) {
            Text(entry.heroValue ?? ThroughputReading.dash)
                .font(NativeStyle.hero(style.scaled(28)))
                .monospacedDigit()
                .foregroundStyle(style.accentColor)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            Text(entry.unit)
                .font(style.font(size: NativeStyle.smallSize))
                .foregroundStyle(style.secondaryTextColor)
        }
    }
}

/// One queue row: a gray label over a bold value (+ optional unit).
private struct ThroughputStatRow: View {
    let label: String
    let value: String
    var unit: String? = nil
    @Environment(\.widgetStyle) private var style

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(label)
                .font(style.font(size: NativeStyle.smallSize - 1))
                .foregroundStyle(style.secondaryTextColor)
            HStack(alignment: .firstTextBaseline, spacing: 2) {
                Text(value)
                    .font(style.font(size: NativeStyle.smallSize + 2, weight: .bold))
                    .monospacedDigit()
                    .foregroundStyle(style.primaryTextColor)
                    .lineLimit(1)
                if let unit {
                    Text(unit)
                        .font(style.font(size: NativeStyle.smallSize - 1))
                        .foregroundStyle(style.secondaryTextColor)
                }
            }
        }
    }
}

/// The 1 h decode line. Drawn from the readable fleet totals EXACTLY as
/// `ThroughputReading.spark` served them — no reduction here either, so the
/// pixels cannot disagree with the projection the decode gate runs. Fewer
/// than two points is not a trend and draws nothing (an empty box, never a
/// flat lie).
struct ThroughputSpark: Shape {
    let values: [Double]

    func path(in rect: CGRect) -> Path {
        var path = Path()
        guard values.count >= 2,
              let low = values.min(), let high = values.max(),
              high > low
        else { return path }
        let step = rect.width / CGFloat(values.count - 1)
        let span = CGFloat(high - low)
        // 2 pt of vertical breathing room so a peak is not flush with the edge.
        let pad: CGFloat = min(2, rect.height / 6)
        func point(_ i: Int, _ v: Double) -> CGPoint {
            CGPoint(x: rect.minX + CGFloat(i) * step,
                    y: rect.maxY - pad - CGFloat(v - low) / span * (rect.height - 2 * pad))
        }
        // A stroke must move(to:) its first point — a leading addLine with no
        // current point is silently DROPPED (t_b76beb21, pixel-proven).
        path.move(to: point(0, values[0]))
        for i in 1 ..< values.count { path.addLine(to: point(i, values[i])) }
        return path
    }
}
