import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// TemperaturesWidget.swift — "Temperatures" (BRIEF section 3, L row 2): one
// 1 h GPU-history row per node, each with the hour's GPU / CPU peak labels.
//
// systemLarge, by design: the L frame (338x354 iOS, 364x382 macOS) is the
// BRIEF's own geometry for four node rows, and four rows is the budget the
// projection enforces (`TemperaturesReading.maxRows`) — the LargeCluster
// 4-tile precedent, with "+N more" past it.
//
// READ-ONLY. ONE GET through WidgetDataClient per refresh —
// `/v1/cluster/history?window=1h&metrics=cpu_temp_c,gpu_temp_c,
// cpu_temp_c_max,gpu_temp_c_max` — one read feeds every line and every
// label, so a node's line and its peak can never be two different instants.
//
// The line is GPU-only, and the CPU hour is a number — see
// TemperaturesReading.swift for the measurement behind that (the shipped
// sparkline primitives are per-series self-normalizing; a second line from
// one would draw two hours on two scales as if they shared one).
//
// No accessory family, so per the standing ruling for these kinds there is
// deliberately NO `shortGateLabel`.
// ---------------------------------------------------------------------------

// MARK: - Entry

struct TemperaturesEntry: TimelineEntry {
    let date: Date
    let configured: Bool
    /// The projected surface. nil only on a failed read (see `failure`).
    let reading: TemperaturesReading?
    /// Set only when the read failed outright.
    let failure: WidgetDataFailure?
    let refreshMinutes: Int
    let paused: Bool
    /// The clock this entry ages against (the Node/NeedsMe shape): the
    /// shipped providers pass the real clock; only the render harness passes
    /// the fixture instant. Defaulted because this struct has no explicit
    /// init, so an omitted argument means exactly what it meant before.
    var now: Date = Date()

    static let unconfigured = TemperaturesEntry(
        date: .now, configured: false, reading: nil, failure: nil,
        refreshMinutes: TemperaturesTimelineProvider.defaultRefreshMinutes,
        paused: false)

    static func paused(refreshMinutes: Int) -> TemperaturesEntry {
        TemperaturesEntry(date: .now, configured: true, reading: nil,
                          failure: nil, refreshMinutes: refreshMinutes,
                          paused: true)
    }

    /// A read that answered but served nothing readable is NOT data: the
    /// view's no-data line wins over a frame of dash-rows.
    static func empty(refreshMinutes: Int) -> TemperaturesEntry {
        TemperaturesEntry(date: .now, configured: true,
                          reading: TemperaturesReading(nodes: [], moreCount: 0),
                          failure: nil, refreshMinutes: refreshMinutes,
                          paused: false)
    }

    // MARK: Gate copy

    var gateLine: String {
        if !configured { return "Set up the app to watch temperatures" }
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

    // MARK: The values the surface draws

    var nodes: [TemperaturesNode] { reading?.nodes ?? [] }
    var moreCount: Int { reading?.moreCount ?? 0 }
    var hasData: Bool {
        nodes.contains { !$0.gpuSpark.isEmpty || $0.gpuLabel != nil }
    }

    static var placeholder: TemperaturesEntry {
        TemperaturesEntry(
            date: .now, configured: true,
            reading: TemperaturesReading(
                nodes: [
                    TemperaturesNode(label: "21",
                                     gpuSpark: [50, 52, 51, 53, 55, 54],
                                     gpuLabel: "56°", cpuLabel: "57°",
                                     gpuPeak: 55.6),
                    TemperaturesNode(label: "22",
                                     gpuSpark: [64, 66, 71, 76, 70, 68],
                                     gpuLabel: "78°", cpuLabel: "74°",
                                     gpuPeak: 77.6),
                ],
                moreCount: 2),
            failure: nil,
            refreshMinutes: TemperaturesTimelineProvider.defaultRefreshMinutes,
            paused: false)
    }
}

// MARK: - Timeline provider

struct TemperaturesTimelineProvider: TimelineProvider {
    static let defaultRefreshMinutes = 30

    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        guard refreshMinutes > 0 else { return nil }
        return Calendar.current.date(byAdding: .minute, value: refreshMinutes, to: now)
            ?? now.addingTimeInterval(TimeInterval(refreshMinutes * 60))
    }

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetTemperatures)
    }

    func placeholder(in context: Context) -> TemperaturesEntry { .placeholder }

    func getSnapshot(in context: Context, completion: @escaping (TemperaturesEntry) -> Void) {
        let surface = Self.surface()
        Task { completion(await fetchEntry(surface: surface)) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<TemperaturesEntry>) -> Void) {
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

    private func fetchEntry(surface: WidgetSurfaceSettings?) async -> TemperaturesEntry {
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
        switch await client.clusterHistory(window: TemperaturesReading.requestWindow,
                                           metrics: TemperaturesReading.requestMetrics) {
        case .failure(let failure):
            return TemperaturesEntry(date: .now, configured: true, reading: nil,
                                     failure: failure, refreshMinutes: refresh,
                                     paused: false)
        case .success(let history):
            return TemperaturesEntry(date: .now, configured: true,
                                     reading: TemperaturesReading.project(history: history),
                                     failure: nil, refreshMinutes: refresh,
                                     paused: false)
        }
    }
}

// MARK: - Widget

struct TemperaturesWidget: Widget {
    let kind = "TemperaturesWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: TemperaturesTimelineProvider()) { entry in
            TemperaturesWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Temperatures")
        .description("Each node's last hour of GPU temperature, with the hour's GPU and CPU peaks. Read-only.")
        #if os(iOS)
        .supportedFamilies([.systemLarge])
        #else
        .supportedFamilies([.systemLarge])
        #endif
    }
}

struct TemperaturesWidgetView: View {
    let entry: TemperaturesEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // One shipped family. `default:` is defensive, not a second layout:
        // the widget declares systemLarge only, so nothing else can reach
        // it — the other slugs answer with the large body rather than an
        // invented one (#886 rule).
        switch family {
        case .systemLarge:
            LargeTemperatures(entry: entry)
        default:
            LargeTemperatures(entry: entry)
        }
    }
}

// MARK: - systemLarge (BRIEF 3 · L row 2)

struct LargeTemperatures: View {
    let entry: TemperaturesEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        if !entry.configured || entry.paused {
            Text(entry.gateLine)
                .font(style.font(size: NativeStyle.smallSize))
                .foregroundStyle(style.secondaryTextColor)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else if entry.isOffline {
            // The read-failed head keeps the last data's clock (the Node
            // offline footer): a failed read is stated WITH its timestamp.
            VStack(alignment: .leading, spacing: style.spacing(3)) {
                AsOfStamp(date: entry.dataAt, prefix: "offline")
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else if !entry.hasData {
            Text("no temperatures in the last 1 h")
                .font(style.font(size: NativeStyle.smallSize))
                .foregroundStyle(style.secondaryTextColor)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else {
            VStack(alignment: .leading, spacing: style.spacing(7)) {
                NativeHeader(title: "Temperatures",
                             right: TemperaturesReading.headerRight)
                ForEach(entry.nodes, id: \.label) { node in
                    TemperaturesNodeRow(node: node)
                }
                if entry.moreCount > 0 {
                    Text("+\(entry.moreCount) more nodes")
                        .font(style.font(size: NativeStyle.smallSize))
                        .foregroundStyle(style.secondaryTextColor)
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
            .stale(entry.staleState)
        }
    }
}

/// One node: the name row (`.21` + the hour's GPU / CPU peaks) over the
/// 1 h GPU line. The heights are the 330 pt L budget: header 20, four rows
/// at 63 (14 label + 3 + 46 spark), gaps 3x7, a 12 pt "+N" row — 314 of
/// 330, the LargeCluster overflow lesson (t_77c710c6) kept out by design.
private struct TemperaturesNodeRow: View {
    let node: TemperaturesNode
    @Environment(\.widgetStyle) private var style

    /// The hour's heat, one rule for both number and color, asked of the
    /// SHARED projection so the gate's thresholds and the frame's agree.
    private func heat(_ celsius: Double) -> Color {
        switch TemperaturesReading.status(celsius: celsius) {
        case .ok: return style.okColor
        case .warn: return style.warnColor
        case .bad: return style.badColor
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 4) {
                Text("." + node.label)
                    .font(style.font(size: NativeStyle.smallSize + 1, weight: .bold))
                    .foregroundStyle(style.primaryTextColor)
                    .lineLimit(1)
                Spacer(minLength: 4)
                if let gpuPeak = node.gpuPeak {
                    Text(node.gpuLabel ?? TemperaturesReading.dash)
                        .font(style.font(size: NativeStyle.smallSize + 1, weight: .bold))
                        .monospacedDigit()
                        .foregroundStyle(heat(gpuPeak))
                        .lineLimit(1)
                } else {
                    Text(TemperaturesReading.dash)
                        .font(style.font(size: NativeStyle.smallSize + 1, weight: .bold))
                        .foregroundStyle(style.secondaryTextColor)
                }
                Text("/")
                    .font(style.font(size: NativeStyle.smallSize))
                    .foregroundStyle(style.secondaryTextColor)
                Text(node.cpuLabel ?? TemperaturesReading.dash)
                    .font(style.font(size: NativeStyle.smallSize + 1, weight: .semibold))
                    .monospacedDigit()
                    .foregroundStyle(style.secondaryTextColor)
                    .lineLimit(1)
            }
            if node.gpuSpark.count >= 2, let gpuPeak = node.gpuPeak {
                // The SHIPPED sparkline primitive (the Throughput surface's
                // own): reused, not re-declared — the one line this surface
                // draws is the one line the small/medium surfaces already
                // stroke, so its padding rules cannot drift between families.
                ThroughputSpark(values: node.gpuSpark)
                    .fill(heat(gpuPeak).opacity(0.14))
                    .stroke(heat(gpuPeak), lineWidth: 1)
                    .frame(height: style.scaled(46))
            }
        }
    }
}
