import SwiftUI

// ===========================================================================
// The trimmed popover's node tile (wave B2, restyled to mockup w01): one
// machine as `.NNN` + role, a banded GPU %, a 1 h GPU area spark, temperature,
// this node's run/wait, and watts — the mockup's 2 x 2 grid.
//
// The tile used to print the CLI cells verbatim ("96", "68 C", "41.20 W").
// The w01 pane rejects those forms, so the display strings are the
// popover's own projection — `PopoverNodeReading` (in
// DashboardPopoverReading.swift) owns every format and band, still reading
// only the wire's parsed numbers. This file assembles and paints through
// `Theme.Tokens` only.
// ===========================================================================

/// One node tile. Two are drawn per row, `tilesShown` per pane — the old
/// GPU table capped at six host rows; a 2 x 2 grid of tiles is what the
/// trimmed pane has room for, and the section prints "+N more hosts".
struct PopoverNodeTile: View {
    static let tilesShown = 4

    let row: DashboardHostRow
    let queue: PopoverNodeQueue?
    /// "orch" / "worker" from the node's own serving rows, or nil when the
    /// route gave this node no serving row — no mark, never an invented role.
    let role: String?
    let trend: [Double]?
    let theme: AppTheme

    var body: some View {
        let tokens = theme.tokens
        let reading = row.tileReading
        VStack(alignment: .leading, spacing: Theme.Spacing.xxs.rawValue) {
            HStack(spacing: Theme.Spacing.xs.rawValue) {
                Text(reading.name)
                    .font(font(.caption, .semibold))
                    .foregroundColor(row.isPaused ? tokens.warn : tokens.tx)
                    .lineLimit(1)
                if let role {
                    Text(role)
                        .font(font(.caption2))
                        .foregroundColor(tokens.tx2)
                        .layoutPriority(-1)
                }
                Spacer(minLength: Theme.Spacing.xs.rawValue)
                Text(reading.gpuText)
                    .font(font(.caption, .semibold).monospacedDigit())
                    .foregroundColor(loadColor(reading.loadBand))
            }
            sparkline
            // The w01 bottom line: temp · queue · watts on ONE line, the
            // three segments colour-decided as before. Joined as one
            // AttributedString, never `Text + Text` — that operator is
            // deprecated on macOS 26 and this app's compile gate refuses
            // every warning. The #865 ruling gave the queue its own line
            // because a clipped "2 run · 1…" says less than the full pair;
            // at w01's compact density the joined line reclaims a row per
            // tile, and the clip risk is settled by the render harness,
            // which vision-checks exactly this string.
            Text(joinedFooter(reading: reading, tokens: tokens))
                .font(font(.caption2).monospacedDigit())
                .lineLimit(1)
        }
        .padding(Theme.Spacing.sm.rawValue)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: tokens.radius).fill(tokens.bg2))
        .overlay(RoundedRectangle(cornerRadius: tokens.radius).stroke(tokens.line, lineWidth: 1))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(accessibleSummary)
    }

    /// The spoken tile: name, role if told, and every number the eye gets.
    private var accessibleSummary: String {
        let reading = row.tileReading
        var parts = [reading.name]
        if let role { parts.append(role) }
        if row.isPaused { parts.append("paused — see the node pauses list") }
        parts.append("GPU \(reading.gpuText)")
        parts.append("\(ClusterSmallGrid.countText(queue?.run)) run, "
                     + "\(ClusterSmallGrid.countText(queue?.wait)) wait")
        parts.append(reading.tempText)
        parts.append(reading.wattsText)
        return parts.joined(separator: ", ")
    }

    /// The 1 h GPU trend, or the dash: no panel, no samples, or an errored
    /// host all draw `-` — a flat area at zero for data that never arrived
    /// is the false green this app's §6 rule 1 refuses everywhere else.
    /// The fill is the load colour at low opacity, exactly like the mockup's
    /// filled area, so a rising trend is legible as a shape, not only a line.
    @ViewBuilder
    private var sparkline: some View {
        let tokens = theme.tokens
        if let trend {
            // Same load colour as the GPU % figure above — the mockup paints
            // value and area with one `gcol` of the node's current reading.
            PopoverSparkline(values: trend,
                             color: loadColor(row.tileReading.loadBand))
                .frame(height: 22)
        } else {
            Text("-")
                .font(font(.caption2).monospacedDigit())
                .foregroundColor(tokens.tx3)
                .frame(maxWidth: .infinity, alignment: .leading)
                .frame(height: 22, alignment: .topLeading)
        }
    }

    private func font(_ style: Font.TextStyle, _ weight: Font.Weight = .regular) -> Font {
        .system(style, design: theme.tokens.fontDesign).weight(weight)
    }

    /// The one bottom line as a single AttributedString — `Text + Text` is
    /// deprecated on macOS 26 and the compile gate refuses warnings, while
    /// per-run `foregroundColor` attributes on the string carry the same
    /// per-segment colours the two-row layout painted.
    private func joinedFooter(reading: PopoverNodeTileReading,
                              tokens: Theme.Tokens) -> AttributedString {
        let queueText = "\(ClusterSmallGrid.countText(queue?.run)) run · "
            + "\(ClusterSmallGrid.countText(queue?.wait)) wait"
        var out = AttributedString()
        for segment in [(reading.tempText, heatColor(reading.heatBand)),
                        (" · ", tokens.tx3 as Color),
                        (queueText, queueColor(queue)),
                        (" · ", tokens.tx3 as Color),
                        (reading.wattsText, tokens.tx2 as Color)] {
            var part = AttributedString(segment.0)
            part.foregroundColor = segment.1
            out += part
        }
        return out
    }

    /// The mockup's load colour: calm is `ok`, warn is `warn`, the busy band
    /// is the theme accent (NOT `bad` — a busy machine is working, not wrong),
    /// and not-told is muted.
    private func loadColor(_ band: PopoverLoadBand) -> Color {
        let tokens = theme.tokens
        switch band {
        case .calm: return tokens.ok
        case .warn: return tokens.warn
        case .busy: return tokens.acc
        case .unknown: return tokens.tx3
        }
    }

    /// The mockup's heat colour: cool is `ok`, warn is `warn`, hot is `bad`,
    /// not-told is muted.
    private func heatColor(_ band: PopoverHeatBand) -> Color {
        let tokens = theme.tokens
        switch band {
        case .cool: return tokens.ok
        case .warn: return tokens.warn
        case .hot: return tokens.bad
        case .unknown: return tokens.tx3
        }
    }

    /// `_load_style` for this node's own queue: a queue is warn, a busy
    /// engine is primary ink, an idle or not-told one is muted.
    private func queueColor(_ queue: PopoverNodeQueue?) -> Color {
        let tokens = theme.tokens
        if let wait = queue?.wait, wait > 0 { return tokens.warn }
        if let run = queue?.run, run > 0 { return tokens.tx }
        return tokens.tx2
    }
}

/// The 1 h spark, drawn like the mockup's: a line plus a translucent FILLED
/// AREA of the same colour to its base. Values are normalised to their OWN
/// min/max so a host hovering at 4 % GPU still shows a trend instead of a
/// dead-flat area at the floor of a fixed 0-100 axis. The numeric cells
/// beside it stay the wire's real values, so the shape can never restate a
/// number — it is a trend, not a gauge. A perfectly flat hour draws one
/// centred line with no area (a flat area pinned to the floor would read as
/// a stall the data never showed).
struct PopoverSparkline: View {
    let values: [Double]
    let color: Color

    var body: some View {
        GeometryReader { geo in
            let lo = values.min() ?? 0
            let hi = values.max() ?? 0
            let flat = hi - lo < 0.0001
            let stepX = values.count > 1 ? geo.size.width / CGFloat(values.count - 1) : geo.size.width
            let points: [CGPoint] = values.enumerated().map { index, value in
                CGPoint(x: CGFloat(index) * stepX,
                        y: flat ? geo.size.height / 2
                            : geo.size.height * (1 - CGFloat((value - lo) / (hi - lo))))
            }
            if flat, let first = points.first, let last = points.last {
                Path { path in
                    path.move(to: first)
                    path.addLine(to: last)
                }
                .stroke(color, lineWidth: 1.5)
            } else {
                Path { path in
                    path.move(to: CGPoint(x: 0, y: geo.size.height))
                    for point in points { path.addLine(to: point) }
                    path.addLine(to: CGPoint(x: geo.size.width, y: geo.size.height))
                    path.closeSubpath()
                }
                .fill(color.opacity(0.14))
                Path { path in
                    if let first = points.first { path.move(to: first) }
                    for point in points.dropFirst() { path.addLine(to: point) }
                }
                .stroke(color, lineWidth: 1.5)
            }
        }
        .accessibilityHidden(true)
    }
}
