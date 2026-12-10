import SwiftUI
import WidgetKit

// ---------------------------------------------------------------------------
// Cluster widget views — Wave B/C restyle 1: the mockup's section structure
// (hscc-widget-mockups w02-S / w07-M / w17-L / w19-XL), C1 Health data.
//
// Each Home Screen family draws the mockup row's sections in the mockup's
// order, filled only with what this surface's own reads answer. The mockup
// sections whose data belongs to another surface — Needs-you, Boards, merge
// queue, the slots/waiting queues, and the per-node 1 h sparklines (no
// cluster family reads any per-node history) — are NOT drawn here;
// cluster_widget_check.sh refuses a cluster body reaching kanban data, and
// an invented curve is forbidden.
//
// small  — header + clock, a slots ring (busy/total, silent inside) beside
//          the big busy number, one util bar per node with its dotted-octet
//          label, and a dot + `4/4 up · 0 waiting` footer.
// medium — a header naming the fleet pair and carrying the status line, then
//          four node tiles: dotted name and temperature, the big GPU %, an
//          area spark, and one `run/slots · W` line. No clock footer (w07).
// large  — header, a ring + verdict block (state word, tally · tok/s ·
//          hottest, models and daemon), the node tiles as a 2x2 grid, and
//          the 2 h total-throughput chart this size pays for.
// XL     — the mockup's three-column dashboard: a throughput tile with the
//          2 h chart plus a fleet-counts tile, the node-tile column, and a
//          fleet-detail column (the mockup's third column is Needs-you and
//          merge-queue data — never cluster's — so this column answers with
//          the verdict word, parked count, models, daemon and cadence).
//
// The Lock Screen accessory bodies below are unchanged — still the
// L2 Gauges pick: a
// 0...90 °C hottest-node ring, a "CLUSTER · N TOK/S" row with four node temps,
// and "4/4 up · N tok/s" inline. They read the same C1 projection as the Home
// Screen tile, so no family can disagree about a node, a temperature or tok/s.
// ---------------------------------------------------------------------------

struct ClusterWidget: Widget {
    let kind = "ClusterWidget"

    var body: some WidgetConfiguration {
        StaticConfiguration(kind: kind, provider: ClusterTimelineProvider()) { entry in
            ClusterWidgetView(entry: entry)
                .containerBackground(NativeStyle.surface, for: .widget)
        }
        .configurationDisplayName("Cluster")
        .description("Nodes up, throughput, the hottest node and the 2 h trend.")
        #if os(iOS)
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge, .systemExtraLarge,
                            .accessoryCircular, .accessoryRectangular,
                            .accessoryInline])
        #else
        .supportedFamilies([.systemSmall, .systemMedium, .systemLarge,
                            .systemExtraLarge])
        #endif
    }
}

struct ClusterWidgetView: View {
    let entry: ClusterEntry
    @Environment(\.widgetFamily) private var family

    var body: some View {
        switch family {
        case .systemSmall:
            SmallClusterWidget(entry: entry)
        #if os(iOS)
        case .accessoryInline:
            InlineClusterWidget(entry: entry)
        case .accessoryCircular:
            CircularClusterWidget(entry: entry)
        case .accessoryRectangular:
            RectangularClusterWidget(entry: entry)
        #endif
        case .systemMedium:
            MediumClusterWidget(entry: entry)
        case .systemLarge:
            LargeClusterWidget(entry: entry)
        case .systemExtraLarge:
            ExtraLargeClusterWidget(entry: entry)
        default:
            MediumClusterWidget(entry: entry)
        }
    }
}

private enum ClusterC1Ink {
    static func headline(_ c1: ClusterC1) -> Color {
        guard let up = c1.up, let total = c1.total, total > 0 else { return .secondary }
        if up == 0 { return NativeStyle.bad }
        return up == total ? NativeStyle.ok : NativeStyle.warn
    }

    static func temperature(_ celsius: Double?) -> Color {
        NativeStyle.temperature(celsius)
    }
}

private struct ClusterC1Label: View {
    let text: String

    var body: some View {
        Text(text)
            .font(NativeStyle.label())
            .foregroundStyle(.secondary)
            .lineLimit(1)
    }
}

/// The mockup's header row (w02/w07/w17/w19): the brand chip and the
/// surface's name in CAPS. The chip is the shipped mark as a FILLED accent
/// rounded square with a WHITE H (w07, and the popover header before it) —
/// the `HSCCMark` geometry is still the app icon's three rectangles, drawn by
/// the shared `HSCCMarkChip` rather than re-drawn here.
private struct ClusterHeader: View {
    var body: some View {
        HStack(spacing: 4) {
            HSCCMarkChip(size: 14)
            Text("CLUSTER")
                .font(NativeStyle.label())
                .foregroundStyle(.secondary)
                .lineLimit(1)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Cluster")
    }
}

/// The one gate pane every Home Screen family shows when the surface cannot
/// draw data: the setup invite, "Paused", or why this refresh is not live.
private struct ClusterC1Gate: View {
    let entry: ClusterEntry

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ClusterHeader()
            Spacer(minLength: 0)
            Text(entry.shortGateLabel)
                .font(NativeStyle.hero(24))
                .foregroundStyle(.secondary)
                .lineLimit(2)
                .minimumScaleFactor(0.7)
            if let reason = entry.failure?.shortLabel {
                Text(reason)
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
            }
            Spacer(minLength: 0)
            AsOfStamp(date: nil)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
    }
}

// MARK: - Shared mockup parts

/// The 7 pt state dot the mockup prints before a status sentence.
private struct ClusterStatusDot: View {
    let color: Color

    var body: some View {
        Circle()
            .fill(color)
            .frame(width: 7, height: 7)
            .accessibilityHidden(true)
    }
}

/// The mockup's Large ring (w17): the answered/judged pair the whole app
/// tallies, printed INSIDE the ring (w17 keeps the value centered). No
/// judged nodes is no ring — a ring around nothing is an invented circle.
///
/// The system `accessoryCircular` gauge is retired here (w17 render pass,
/// t_77c710c6): on a themed card it drew its value label in the default
/// primary — near-black on all four dark themes — and its own track never
/// picked the surface's colours up. This is the kit's second sanctioned
/// custom ring, the same two-stroke shape as `ClusterSlotsRing`: a full
/// `NativeStyle.track` circle under a trimmed load arc, clockwise from
/// 12 o'clock, with the tally in `NativeStyle.text` — every ink a role
/// from the resolved surface style, nothing system-default.
private struct ClusterFleetTallyRing: View {
    let c1: ClusterC1
    @Environment(\.widgetStyle) private var style

    var body: some View {
        if let answered = c1.answered, let judged = c1.judged, judged > 0 {
            let fraction = Double(answered) / Double(judged)
            ZStack {
                // Strokes are centered on the path: a 4pt ring stroked on a
                // Circle that FILLS the 50pt frame bleeds 2pt outside its
                // bounds on every side. Insetting by half the line width
                // keeps the whole ring inside the frame it is given.
                Circle()
                    .inset(by: 2)
                    .stroke(style: StrokeStyle(lineWidth: 4))
                    .foregroundStyle(NativeStyle.track(style))
                Circle()
                    .inset(by: 2)
                    .trim(from: 0, to: fraction)
                    .stroke(style: StrokeStyle(lineWidth: 4, lineCap: .round))
                    .rotation(.degrees(-90))
                    .foregroundStyle(ClusterC1Ink.headline(c1))
                Text(c1.tally)
                    .font(NativeStyle.number(12, weight: .bold))
                    .foregroundStyle(NativeStyle.text(style))
                    .lineLimit(1)
                    .minimumScaleFactor(0.6)
            }
            .accessibilityElement(children: .ignore)
            // The ring is the only place this pair is printed (w02), so the
            // ring has to speak it rather than defer to a neighbour.
            .accessibilityLabel("\(answered) of \(judged) nodes up")
        }
    }
}

/// The mockup's small-tile ring (w02): the frame's SLOTS busy/total, not the
/// node tally — the tally moved to the footer, where the mockup prints it.
/// The ring draws nothing inside itself: the big number beside it speaks the
/// pair, and a `4/4` printed DARK inside the ring was unreadable on ember
/// (t_90125915). No answered slots is no ring — a ring around nothing is an
/// invented circle.
///
/// The w02 ring is a FULL circle (mockup review, w02 pass): a thin ring on a
/// complete dark track. The system `accessoryCircular` gauge cannot draw it —
/// it always leaves its gap at the bottom and a thicker ring — so this is the
/// kit's one sanctioned custom ring: two plain `Circle().stroke` layers, no
/// literal colour (track = system `.quaternary`, the same token `MeterBar`'s
/// empty track uses; progress = the caller's load colour). Clockwise from
/// 12 o'clock, like a gauge.
private struct ClusterSlotsRing: View {
    let busy: Int?
    let total: Int?
    let loadPercent: Double?

    var body: some View {
        if let busy, let total, total > 0 {
            let fraction = Double(busy) / Double(total)
            ZStack {
                Circle()
                    .stroke(style: StrokeStyle(lineWidth: 3))
                    .foregroundStyle(.quaternary)
                Circle()
                    .trim(from: 0, to: fraction)
                    .stroke(style: StrokeStyle(lineWidth: 3, lineCap: .round))
                    .rotation(.degrees(-90))
                    .foregroundStyle(NativeStyle.load(loadPercent))
            }
            .accessibilityLabel("\(busy) of \(total) slots busy")
        }
    }
}

/// One mockup node tile (w07/w17): the dotted-octet name and temperature
/// across the top, the big GPU % in its load colour, the recorder's per-node
/// area spark, and the ONE `run/slots · watts` line along the bottom (w07).
///
/// The spark is the SAME reduced series the small grid's GPU cell draws
/// (`ClusterNodeTrends`); a node the recorder cannot answer for keeps the
/// single-sample bar — the fallback rule `ClusterSmallGridView` already states,
/// so a tile never draws a flat line off one reading.
private struct ClusterNodeTile: View {
    let node: ClusterC1Node
    var trend: ClusterSmallGrid.Trend?

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 3) {
                Text(node.dottedLabel)
                    .font(NativeStyle.sub())
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
                Spacer(minLength: 0)
                Text(node.tempC.map { "\(Int($0.rounded()))°" } ?? "—")
                    .font(NativeStyle.number(12, weight: .bold))
                    .monospacedDigit()
                    .foregroundStyle(ClusterC1Ink.temperature(node.tempC))
                    .lineLimit(1)
            }
            // w07: the '%' is a SMALL unit after the number, not part of the
            // hero string — two Texts, the unit at caption size and secondary,
            // the number keeping its full hero size and load colour.
            HStack(alignment: .firstTextBaseline, spacing: 1) {
                Text(node.gpuPct.map { String(Int($0.rounded())) } ?? "—")
                    .font(NativeStyle.hero(24))
                    .monospacedDigit()
                    .foregroundStyle(NativeStyle.load(node.gpuPct))
                    .lineLimit(1)
                    .minimumScaleFactor(0.6)
                Text("%")
                    .font(NativeStyle.sub())
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
            }
            .accessibilityLabel(node.gpuPct.map { "\(Int($0.rounded())) percent" } ?? "no GPU reading")
            if let trend {
                ClusterNodeSparkline(segments: trend.segments,
                                     color: NativeStyle.load(node.gpuPct))
                    .frame(height: 10)
                    .accessibilityHidden(true) // the % above speaks this series
            } else {
                MeterBar(value: node.gpuPct.map { $0 / 100 },
                         tint: NativeStyle.load(node.gpuPct),
                         height: 4)
            }
            Text(node.tileFootLine)
                .font(NativeStyle.small())
                .monospacedDigit()
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// The mockup's filled-area spark (w07): a line plus a translucent fill in the
/// node's load colour, one path per segment so a period the recorder did not
/// answer stays a visible gap. The vertices arrive already normalised 0...1 by
/// `ClusterSmallGrid.Trend`; this shape only maps them into the rect.
private struct ClusterNodeSparkline: View {
    let segments: [[ClusterSmallGrid.TrendPoint]]
    let color: Color

    var body: some View {
        GeometryReader { geometry in
            ForEach(Array(segments.enumerated()), id: \.offset) { _, run in
                ClusterSparkAreaPath(points: run)
                    .fill(color.opacity(0.16))
                ClusterSparkLinePath(points: run)
                    .stroke(color, style: StrokeStyle(lineWidth: 1.2,
                                                      lineCap: .round,
                                                      lineJoin: .round))
            }
        }
        .accessibilityHidden(true)
    }
}

/// The area under a spark segment, closed to the baseline.
private struct ClusterSparkAreaPath: Shape {
    let points: [ClusterSmallGrid.TrendPoint]

    func path(in rect: CGRect) -> Path {
        var path = Path()
        guard let first = points.first, let last = points.last else { return path }
        path.move(to: CGPoint(x: rect.minX + CGFloat(first.x) * rect.width, y: rect.maxY))
        for point in points {
            path.addLine(to: ClusterSparkGeometry.vertex(point, in: rect))
        }
        path.addLine(to: CGPoint(x: rect.minX + CGFloat(last.x) * rect.width, y: rect.maxY))
        path.closeSubpath()
        return path
    }
}

/// The spark segment itself.
private struct ClusterSparkLinePath: Shape {
    let points: [ClusterSmallGrid.TrendPoint]

    func path(in rect: CGRect) -> Path {
        var path = Path()
        guard let first = points.first else { return path }
        path.move(to: ClusterSparkGeometry.vertex(first, in: rect))
        for point in points.dropFirst() {
            path.addLine(to: ClusterSparkGeometry.vertex(point, in: rect))
        }
        return path
    }
}

private enum ClusterSparkGeometry {
    /// y grows upward with the value, which a top-origin rect has to invert.
    static func vertex(_ point: ClusterSmallGrid.TrendPoint, in rect: CGRect) -> CGPoint {
        CGPoint(x: rect.minX + CGFloat(point.x) * rect.width,
                y: rect.maxY - CGFloat(point.y) * rect.height)
    }
}

/// The mockup's 4-column node grid cut to two rows of two, capped at four
/// tiles so a 5th node never reflows the row widths (the "+N" line names it).
private func clusterNodePairs(_ nodes: [ClusterC1Node]) -> [[ClusterC1Node]] {
    let visible = Array(nodes.prefix(4))
    return stride(from: 0, to: visible.count, by: 2).map {
        Array(visible[$0..<min($0 + 2, visible.count)])
    }
}

/// One centred count cell of the XL fleet-counts tile (mockup `.kan .c`).
private struct ClusterCountCell: View {
    let value: String
    let caption: String
    var tint: Color = .primary

    var body: some View {
        VStack(spacing: 1) {
            Text(value)
                .font(NativeStyle.hero(20))
                .monospacedDigit()
                .foregroundStyle(tint)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
            ClusterC1Label(text: caption)
        }
        .frame(maxWidth: .infinity)
    }
}

// MARK: - Small

struct SmallClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        if !entry.configured || entry.paused {
            ClusterC1Gate(entry: entry)
        } else {
            smallBody
        }
    }

    private var smallBody: some View {
        let c1 = entry.c1
        return VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                ClusterHeader()
                Spacer(minLength: 0)
                AsOfStamp(date: c1.dataAt)
            }

            HStack(spacing: 8) {
                // w02: the ring encodes the frame's SLOTS busy/total and says
                // nothing inside itself; the BIG number sits to its right and
                // the footer carries the node tally. No slots answer is no
                // ring, never a ring around nothing.
                ClusterSlotsRing(busy: c1.slotsBusy, total: c1.slotsTotal,
                                 loadPercent: c1.slotsLoadPercent)
                    .frame(width: 44, height: 44)
                VStack(alignment: .leading, spacing: 0) {
                    HStack(alignment: .firstTextBaseline, spacing: 2) {
                        Text(c1.slotsBusyText)
                            .font(NativeStyle.hero(30))
                            .monospacedDigit()
                            .lineLimit(1)
                            .minimumScaleFactor(0.6)
                        Text(c1.slotsTotalText)
                            .font(NativeStyle.small())
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                    }
                    ClusterC1Label(text: "slots busy")
                }
                Spacer(minLength: 0)
            }

            HStack(spacing: 4) {
                ForEach(c1.nodes.prefix(4)) { node in
                    VStack(spacing: 3) {
                        MeterBar(value: node.gpuPct.map { $0 / 100 },
                                 tint: NativeStyle.load(node.gpuPct),
                                 height: 4)
                        Text(node.dottedLabel)
                            .font(NativeStyle.small())
                            .monospacedDigit()
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    .frame(maxWidth: .infinity)
                }
            }

            Spacer(minLength: 0)

            // Mockup w02 footer: status dot + the `4/4 up · 0 waiting` line,
            // in secondary grey — the dot alone carries the state colour, so
            // the sentence stays legible on every theme. tok/s stays out of
            // this line: it would reach into the corner the StaleModifier
            // label owns bottom-trailing (visible in every stale render).
            HStack(spacing: 4) {
                ClusterStatusDot(color: ClusterC1Ink.headline(c1))
                Text(c1.statusLine)
                    .font(NativeStyle.small())
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
                Spacer(minLength: 0)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        .stale(c1.stale)
    }
}

// MARK: - Medium

struct MediumClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        if !entry.configured || entry.paused {
            ClusterC1Gate(entry: entry)
        } else {
            mediumBody
        }
    }

    private var mediumBody: some View {
        let c1 = entry.c1
        return VStack(alignment: .leading, spacing: 7) {
            HStack(alignment: .firstTextBaseline) {
                ClusterHeader()
                Spacer(minLength: 0)
                // w07: the header right is the `4/4 up · 0 waiting` status
                // line — the one sentence this surface prints. tok/s left it
                // with the de-dup pass; the time went next (w07 shows none).
                Text(c1.statusLine)
                    .font(NativeStyle.small())
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.75)
            }

            HStack(spacing: 6) {
                ForEach(c1.nodes.prefix(4)) { node in
                    Tile {
                        ClusterNodeTile(node: node, trend: entry.nodeTrends[node.label])
                    }
                    .frame(maxWidth: .infinity)
                }
                if c1.nodes.count > 4 {
                    ClusterC1Label(text: "+\(c1.nodes.count - 4)")
                        .frame(width: 22)
                }
            }

            Spacer(minLength: 0)
            // w07 has NO clock footer row under the tiles: the mockup's only
            // line here is the header's status sentence, and StaleModifier
            // still owns the bottom-trailing corner when the data is old.
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        .stale(c1.stale)
    }
}

// MARK: - Large

struct LargeClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        if !entry.configured || entry.paused {
            ClusterC1Gate(entry: entry)
        } else {
            largeBody
        }
    }

    private var largeBody: some View {
        let c1 = entry.c1
        let rows = clusterNodePairs(c1.nodes)
        // The 338x354 L frame has 330pt of content after the 12pt chrome
        // padding, and the w17 stack (header, ring row, TWO node rows, chart
        // label, 2 h chart) overflowed it: the VStack centred the overflow,
        // so the header was pushed half above the top edge on every theme
        // (t_77c710c6 render proof: the 14pt brand chip sat at y=0px, and a
        // height sweep showed the old stack needs ~46pt more than the
        // frame). The budget that fits: spacing 5, grid pitch 6, chart 36
        // with no axis row (XL keeps 58 + axis; the window name is already
        // the caption above the chart).
        return VStack(alignment: .leading, spacing: 5) {
            // w17 header line (this card): the kit's shared NativeHeader —
            // the 16pt theme-accent H mark + uppercase title — with the
            // refresh stamp on the right, exactly where w17 prints its
            // clock. The 14pt chip header (ClusterHeader) stays the S/M
            // and gate pane's w02/w07 variant; L is the re-styled kind.
            HStack(spacing: 6) {
                NativeHeader(title: "Cluster")
                AsOfStamp(date: c1.dataAt)
            }

            HStack(spacing: 10) {
                ClusterFleetTallyRing(c1: c1)
                    .frame(width: 50, height: 50)
                VStack(alignment: .leading, spacing: 2) {
                    let hot = c1.hottestC.map { "hottest \(Int($0.rounded()))°" } ?? "hottest —"
                    HStack(spacing: 5) {
                        ClusterStatusDot(color: ClusterC1Ink.headline(c1))
                        Text(c1.headline)
                            .font(NativeStyle.sub())
                            .foregroundStyle(ClusterC1Ink.headline(c1))
                            .lineLimit(1)
                    }
                    Text("\(c1.tally) up · \(c1.tokText) · \(hot)")
                        .font(NativeStyle.small())
                        .monospacedDigit()
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                    // modelLine is long (`name ×N · name ×N`); sharing one
                    // line with daemonText clipped it at the 338 pt width.
                    Text(c1.modelLine)
                        .font(NativeStyle.small())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                    Text(c1.daemonText)
                        .font(NativeStyle.small())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }

            // L's grid runs 6pt vertical pitch — the t_77c710c6 budget.
            Grid(alignment: .leading, horizontalSpacing: 8, verticalSpacing: 6) {
                ForEach(rows, id: \.first?.label) { row in
                    GridRow {
                        ForEach(row) { node in
                            Tile {
                                ClusterNodeTile(node: node, trend: entry.nodeTrends[node.label])
                            }
                            .frame(maxWidth: .infinity)
                        }
                    }
                }
            }

            if c1.nodes.count > 4 {
                ClusterC1Label(text: "+\(c1.nodes.count - 4) more nodes")
            }

            ClusterC1Label(text: "Throughput · 2 h")
            ClusterThroughputChart(points: entry.throughput, height: 36,
                                   showsAxis: false)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        .stale(c1.stale)
    }
}

struct ExtraLargeClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        if !entry.configured || entry.paused {
            ClusterC1Gate(entry: entry)
        } else {
            xlBody
        }
    }

    private var xlBody: some View {
        let c1 = entry.c1
        return VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline) {
                ClusterHeader()
                Spacer(minLength: 0)
                Text("every \(c1.refreshMinutes) min")
                    .font(NativeStyle.small())
                    .monospacedDigit()
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                AsOfStamp(date: c1.dataAt)
            }

            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 10) {
                    Tile {
                        VStack(alignment: .leading, spacing: 4) {
                            ClusterC1Label(text: "Throughput")
                            Text(c1.tokText)
                                .font(NativeStyle.hero(28))
                                .monospacedDigit()
                                .lineLimit(1)
                            ClusterThroughputChart(points: entry.throughput)
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    Tile {
                        HStack(alignment: .top) {
                            ClusterCountCell(value: c1.tally, caption: "up",
                                             tint: ClusterC1Ink.headline(c1))
                            ClusterCountCell(value: c1.hottestC.map { "\(Int($0.rounded()))°" } ?? "—",
                                             caption: "hottest",
                                             tint: ClusterC1Ink.temperature(c1.hottestC))
                            ClusterCountCell(value: c1.paused.map { "\($0)" } ?? "—",
                                             caption: "parked",
                                             tint: .secondary)
                        }
                    }
                    Spacer(minLength: 0)
                }
                .frame(maxWidth: .infinity, alignment: .leading)

                VStack(alignment: .leading, spacing: 6) {
                    Grid(alignment: .leading, horizontalSpacing: 8, verticalSpacing: 8) {
                        ForEach(clusterNodePairs(c1.nodes), id: \.first?.label) { row in
                            GridRow {
                                ForEach(row) { node in
                                    Tile {
                                        ClusterNodeTile(node: node, trend: entry.nodeTrends[node.label])
                                    }
                                    .frame(maxWidth: .infinity)
                                }
                            }
                        }
                    }
                    if c1.nodes.count > 4 {
                        ClusterC1Label(text: "+\(c1.nodes.count - 4) more nodes")
                    }
                }
                .frame(maxWidth: .infinity)

                VStack(alignment: .leading, spacing: 7) {
                    ClusterC1Label(text: "Fleet detail")
                    Text(c1.headline)
                        .font(NativeStyle.sub())
                        .foregroundStyle(ClusterC1Ink.headline(c1))
                        .lineLimit(1)
                    Text(c1.modelLine)
                        .font(NativeStyle.small())
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                        .minimumScaleFactor(0.75)
                    Text(c1.daemonText)
                        .font(NativeStyle.small())
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    Spacer(minLength: 0)
                    AsOfStamp(date: c1.dataAt)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
        .stale(c1.stale)
    }
}

/// The 2 h total-throughput area chart. Points are sums of the engine series
/// at the recorder's own timestamps; a missing point stays a gap.
private struct ClusterThroughputChart: View {
    let points: [ClusterThroughputPoint]
    /// The plot height. XL has the room and 58; the L budget
    /// (t_77c710c6) passes 36.
    var height: CGFloat = 58
    /// The `2 h ago … now` axis. XL prints it; the L budget (t_77c710c6)
    /// drops it — the caption above the chart already names the window,
    /// so at 338x354 the axis row is the row the frame cannot pay for.
    var showsAxis: Bool = true
    /// w17 prints the 2 h chart in the THEME accent (orange on ember), not a
    /// fixed blue — a fixed ink renders identical on all five themes, the
    /// same defect the review caught on the header mark. The restyled
    /// Throughput surface (#919) already takes `style.accentColor`; this
    /// chart is the last fixed ink in the cluster Large/XL frames.
    @Environment(\.widgetStyle) private var style

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            if points.count >= 2 {
                GeometryReader { geometry in
                    let maxValue = max(points.map(\.value).max() ?? 1, 1)
                    let first = points.first?.t ?? 0
                    let last = points.last?.t ?? 1
                    let span = max(last - first, 1)
                    let ink = style.accentColor
                    ZStack {
                        chartPath(in: geometry.size, maxValue: maxValue,
                                  first: first, span: span, closed: true)
                            .fill(ink.opacity(0.16))
                        chartPath(in: geometry.size, maxValue: maxValue,
                                  first: first, span: span, closed: false)
                            .stroke(ink, lineWidth: 1.6)
                    }
                }
                .frame(height: height)
                if showsAxis {
                    HStack {
                        Text("2 h ago").font(NativeStyle.small()).foregroundStyle(.secondary)
                        Spacer(minLength: 0)
                        Text("now").font(NativeStyle.small()).foregroundStyle(.secondary)
                    }
                }
            } else {
                Text("No 2 h chart")
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity, minHeight: height, alignment: .center)
            }
        }
    }

    private func chartPath(in size: CGSize, maxValue: Double, first: TimeInterval,
                           span: TimeInterval, closed: Bool) -> Path {
        var path = Path()
        for (index, point) in points.enumerated() {
            let x = CGFloat((point.t - first) / span) * size.width
            let y = size.height - CGFloat(point.value / maxValue) * (size.height - 2) - 1
            if index == 0 {
                // An open path must move explicitly — an addLine without a current point is dropped.
                path.move(to: closed ? CGPoint(x: x, y: size.height) : CGPoint(x: x, y: y))
                path.addLine(to: CGPoint(x: x, y: y))
            } else {
                path.addLine(to: CGPoint(x: x, y: y))
            }
        }
        if closed, let lastX = points.last.map({ CGFloat((($0.t - first) / span)) * size.width }) {
            path.addLine(to: CGPoint(x: lastX, y: size.height))
            path.closeSubpath()
        }
        return path
    }
}

// MARK: - Lock Screen accessories — L2 Gauges (2026-11-20)

/// The L2 ring: the hottest node's temperature on a 0...90 °C gauge, with the
/// node's short label inside the ring. No reading is an em dash, never 0 °C.
struct CircularClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        let c1 = entry.c1
        if !entry.configured || entry.paused {
            Text(entry.shortGateLabel)
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
                .minimumScaleFactor(0.6)
                .multilineTextAlignment(.center)
        } else if let node = c1.hottestNode, let celsius = node.tempC,
                  let fill = c1.hottestGaugeValue {
            L2Gauge(value: fill, range: 0...90,
                    tint: NativeStyle.temperature(celsius),
                    valueText: "\(Int(celsius.rounded()))°",
                    caption: node.label,
                    label: "Hottest \(node.hostname)")
                .stale(c1.stale)
        } else if let failure = entry.failure {
            Text(failure.shortLabel)
                .font(NativeStyle.small())
                .foregroundStyle(.primary)
                .minimumScaleFactor(0.6)
                .multilineTextAlignment(.center)
        } else {
            VStack(spacing: 0) {
                Text("—")
                    .font(NativeStyle.number(17, weight: .bold))
                Text("temp")
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
            }
            .accessibilityLabel("No node reported a temperature")
        }
    }
}

/// The L2 row: "CLUSTER · N TOK/S", then the four node temperatures in one row.
struct RectangularClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        let c1 = entry.c1
        if !entry.configured || entry.paused {
            Text(entry.shortGateLabel)
                .font(NativeStyle.small())
                .foregroundStyle(.secondary)
        } else if c1.nodes.isEmpty, let failure = entry.failure {
            VStack(alignment: .leading, spacing: 1) {
                Text("CLUSTER")
                    .font(NativeStyle.label())
                    .foregroundStyle(.secondary)
                Text(failure.shortLabel)
                    .font(NativeStyle.sub())
                    .foregroundStyle(.primary)
            }
        } else {
            VStack(alignment: .leading, spacing: 4) {
                Text(c1.rectangularHeadline)
                    .font(NativeStyle.label())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.7)
                HStack(spacing: 4) {
                    ForEach(c1.nodes.prefix(4)) { node in
                        Text(node.tempC.map { "\(Int($0.rounded()))°" } ?? "—")
                            .font(NativeStyle.number(15, weight: .bold))
                            .foregroundStyle(NativeStyle.temperature(node.tempC))
                            .lineLimit(1)
                            .minimumScaleFactor(0.7)
                            .frame(maxWidth: .infinity)
                    }
                }
                .widgetAccentable()
                Spacer(minLength: 0)
            }
            .stale(c1.stale)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Cluster, \(c1.tokText), node temperatures "
                                + c1.rectangularTemps.joined(separator: ", "))
        }
    }
}

/// One line: "4/4 up · N tok/s".
struct InlineClusterWidget: View {
    let entry: ClusterEntry

    var body: some View {
        let c1 = entry.c1
        Group {
            if !entry.configured || entry.paused {
                Text(entry.shortGateLabel)
                    .font(NativeStyle.small())
            } else if let failure = entry.failure {
                Text(failure.shortLabel)
                    .font(NativeStyle.small())
            } else {
                Text(c1.inlineL2)
                    .font(NativeStyle.small())
                    .monospacedDigit()
                    .accessibilityLabel(c1.inlineL2)
            }
        }
        .stale(c1.stale)
    }
}
