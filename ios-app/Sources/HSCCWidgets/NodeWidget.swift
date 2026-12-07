import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// NodeWidget.swift — "Node" (mockup w04, Wave-B/C), one node at a glance.
//
// systemSmall only, by design: the surface IS a single node's card, and a
// second node beside it is a second widget. The operator picks WHICH node in
// Settings (the scope picker's node list, which the shared
// `WidgetScopeNodeQuery` fills from the same monitor route); with no choice
// the first up node renders.
//
// READ-ONLY. Two GETs through WidgetDataClient per refresh —
// `/v1/cluster/monitor` (the node, its sample, its serving row) and
// `/v1/cluster/history?window=1h&metrics=gpu_temp_c` (the spark) — the
// contract's 2-request budget for a surface, spent on this row's cadence.
//
// No accessory family, so (the standing ruling for small-only widgets) there
// is deliberately NO `shortGateLabel`: a label-only copy no family can reach
// is an unreachable string, not a courtesy for symmetry.
// ---------------------------------------------------------------------------

// MARK: - Entry

struct NodeEntry: TimelineEntry {
    let date: Date
    let configured: Bool
    /// The chosen node projected for drawing. nil = there is no node to show
    /// (an empty/degraded answer that still counted as up-but-absent).
    let reading: NodeReading?
    /// Set only when a read failed outright.
    let failure: WidgetDataFailure?
    let refreshMinutes: Int
    let paused: Bool
    /// The clock this entry ages against (the NeedsMe/MergeQueue shape): the
    /// shipped providers pass the real clock; only the render harness passes
    /// the fixture instant. Defaulted because this struct has no explicit
    /// init, so an omitted argument means exactly what it meant before.
    var now: Date = Date()

    static let unconfigured = NodeEntry(
        date: .now, configured: false, reading: nil, failure: nil,
        refreshMinutes: NodeTimelineProvider.defaultRefreshMinutes, paused: false)

    static func paused(refreshMinutes: Int) -> NodeEntry {
        NodeEntry(date: .now, configured: true, reading: nil, failure: nil,
                  refreshMinutes: refreshMinutes, paused: true)
    }

    // MARK: Gate copy

    var gateLine: String {
        if !configured { return "Set up the app to watch a node" }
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

    // MARK: The values the size draws

    var label: String { reading?.label ?? NodeReading.dash }
    var role: String? { reading?.role }
    var heat: String { reading?.heat ?? NodeReading.dash }
    var gpuLine: String { reading?.gpuLine ?? NodeReading.dash }
    var wattsLine: String { reading?.wattsLine ?? NodeReading.dash }
    var servingFooter: String? { reading?.servingFooter }
    var sparkValues: [Double] { reading?.spark ?? [] }

    static var placeholder: NodeEntry {
        NodeEntry(
            date: .now, configured: true,
            reading: NodeReading(
                label: "12", host: "192.0.2.12", role: "worker",
                heat: "67°", gpuLine: "GPU 9%", wattsLine: "43 W",
                servingFooter: "2 run · 0 wait · KV 28%",
                spark: [61, 63, 66, 64, 67, 65, 68, 67]),
            failure: nil,
            refreshMinutes: NodeTimelineProvider.defaultRefreshMinutes,
            paused: false)
    }
}

// MARK: - Timeline provider

struct NodeTimelineProvider: TimelineProvider {
    static let defaultRefreshMinutes = 30

    // GATE-SLICE-BEGIN: node_cadence
    static func nextRefreshDate(refreshMinutes: Int, from now: Date = .now) -> Date? {
        guard refreshMinutes > 0 else { return nil }
        return Calendar.current.date(byAdding: .minute, value: refreshMinutes, to: now)
            ?? now.addingTimeInterval(TimeInterval(refreshMinutes * 60))
    }
    // GATE-SLICE-END: node_cadence

    private static func surface() -> WidgetSurfaceSettings? {
        AppGroupWidgetSettings.load()?.setting(for: .widgetNode)
    }

    func placeholder(in context: Context) -> NodeEntry { .placeholder }

    func getSnapshot(in context: Context, completion: @escaping (NodeEntry) -> Void) {
        let surface = Self.surface()
        Task { completion(await fetchEntry(surface: surface)) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<NodeEntry>) -> Void) {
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

    private func fetchEntry(surface: WidgetSurfaceSettings?) async -> NodeEntry {
        // Paused is decided before the client exists: zero requests, zero rows.
        if let surface, !surface.isActive {
            return .paused(refreshMinutes: surface.refreshMinutes)
        }
        let client = WidgetDataClient.makeIfConfigured()
        guard let client else { return .unconfigured }

        let refresh = surface?.refreshMinutes ?? Self.defaultRefreshMinutes
        // The monitor read IS the surface: a failure is the entry's failure,
        // carrying the client's own reason (never a re-worded second one).
        switch await client.clusterMonitor() {
        case .failure(let failure):
            return NodeEntry(date: .now, configured: true, reading: nil,
                             failure: failure, refreshMinutes: refresh,
                             paused: false)
        case .success(let monitor):
            // The spark is an enhancement: a failed history read costs the
            // line, never the node. `nil` below means exactly that.
            let history: ClusterHistoryResponse?
            if case .success(let served) = await client.clusterHistory(
                window: "1h",
                metrics: [ClusterHistoryMetric.gpuTempC.rawValue]) {
                history = served
            } else {
                history = nil
            }
            let scopeNode = AppGroupWidgetSettings.load()?
                .scope(for: .widgetNode)?.node
            let reading = NodeReading.project(monitor: monitor, history: history,
                                              scopeNode: scopeNode)
            return NodeEntry(date: .now, configured: true, reading: reading,
                             failure: nil, refreshMinutes: refresh, paused: false)
        }
    }
}

// MARK: - Widget

struct NodeWidget: Widget {
    let kind = "NodeWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: NodeTimelineProvider()) { entry in
            NodeWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Node")
        .description("One node — its heat, GPU load, watts, a temperature hour and what it is serving. Pick the node in Settings. Read-only.")
        #if os(iOS)
        .supportedFamilies([.systemSmall])
        #else
        .supportedFamilies([.systemSmall])
        #endif
    }
}

struct NodeWidgetView: View {
    let entry: NodeEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        // One shipped family. `default:` is defensive, not a second layout:
        // the widget declares only systemSmall, so nothing else can reach it.
        switch family {
        default:
            NodeSmallView(entry: entry)
        }
    }
}

// MARK: - systemSmall (w04)

struct NodeSmallView: View {
    let entry: NodeEntry
    @Environment(\.widgetStyle) private var style

    var body: some View {
        if !entry.configured || entry.paused {
            Text(entry.gateLine)
                .font(style.font(size: NativeStyle.smallSize))
                .foregroundStyle(style.secondaryTextColor)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else if entry.reading == nil {
            // Configured, live, nothing to draw: say WHICH condition, never
            // a dash-shaped guess at data that is not there.
            Text(entry.isOffline ? "offline · \(NativeStyle.hhmm(entry.dataAt))"
                                 : "no node is up")
                .font(style.font(size: NativeStyle.smallSize))
                .foregroundStyle(style.secondaryTextColor)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        } else {
            VStack(alignment: .leading, spacing: style.spacing(3)) {
                header
                heroRow
                NodeSpark(values: entry.sparkValues)
                    .fill(style.accentColor.opacity(0.14))
                    .stroke(style.accentColor, lineWidth: 1)
                    .frame(height: style.scaled(26))
                footerRow
            }
        }
    }

    private var header: some View {
        HStack(spacing: style.spacing(4)) {
            NodeMark()
            Text(entry.label)
                .font(style.font(size: NativeStyle.labelSize, weight: .bold))
                .foregroundStyle(style.primaryTextColor)
                .lineLimit(1)
            Spacer(minLength: 2)
            if let role = entry.role {
                Text(role)
                    .font(style.font(size: NativeStyle.smallSize - 1))
                    .foregroundStyle(style.secondaryTextColor)
            }
        }
    }

    private var heroRow: some View {
        HStack(alignment: .firstTextBaseline) {
            Text(entry.heat)
                .font(NativeStyle.hero(style.scaled(30)))
                .monospacedDigit()
                .foregroundStyle(style.accentColor)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            Spacer(minLength: 2)
            VStack(alignment: .trailing, spacing: 1) {
                Text(entry.gpuLine)
                Text(entry.wattsLine)
            }
            .font(style.font(size: NativeStyle.smallSize - 1))
            .monospacedDigit()
            .foregroundStyle(style.secondaryTextColor)
        }
    }

    @ViewBuilder
    private var footerRow: some View {
        if entry.isOffline {
            Text("offline · \(NativeStyle.hhmm(entry.dataAt))")
                .font(style.font(size: NativeStyle.smallSize - 2))
                .foregroundStyle(style.secondaryTextColor)
                .lineLimit(1)
        } else if let footer = entry.servingFooter {
            Text(footer)
                .font(style.font(size: NativeStyle.smallSize - 2))
                .monospacedDigit()
                .foregroundStyle(style.secondaryTextColor)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
    }
}

// MARK: - Pieces

/// The w04 corner tile: the brand mark, drawn small enough that a glyph is
/// unreadable — a plain accent square with the initial, from tokens only
/// (no asset-catalog dependency inside the widget extension).
struct NodeMark: View {
    @Environment(\.widgetStyle) private var style

    var body: some View {
        RoundedRectangle(cornerRadius: style.scaled(3), style: .continuous)
            .fill(style.accentColor)
            .frame(width: style.scaled(12), height: style.scaled(12))
            .overlay(
                Text("H")
                    .font(style.font(size: 8, weight: .heavy))
                    .foregroundStyle(style.primaryTextColor)
            )
            .accessibilityHidden(true)
    }
}

/// The 1 h temperature line. Drawn from the readable points EXACTLY as
/// `NodeReading.spark` served them — no reduction here either, so the pixels
/// cannot disagree with the projection the decode gate runs. Fewer than two
/// points is not a trend and draws nothing (an empty box, never a flat lie).
struct NodeSpark: Shape {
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
        path.move(to: point(0, values[0]))
        for i in 1 ..< values.count { path.addLine(to: point(i, values[i])) }
        return path
    }
}
