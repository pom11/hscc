import SwiftUI

// ===========================================================================
// The trimmed popover's node tile (wave B2): one machine as GPU %, a 1 h
// GPU trend, temperature, this node's run/wait, and watts — the mockup's
// 2 x 2 grid. Every number arrives already projected (the row is the
// CLI-parity `DashboardHostRow`, the queue the wire-row sum from
// `PopoverFleetReading`, the trend the shared chart layer's reduction of the
// ONE /v1/cluster/history read); this file assembles, formats nothing, and
// paints only through `Theme.Tokens`.
// ===========================================================================

/// One node tile. Two are drawn per row, `tilesShown` per pane — the old
/// GPU table capped at six host rows; a 2 x 2 grid of tiles is what the
/// trimmed pane has room for, and the section prints "+N more hosts".
struct PopoverNodeTile: View {
    static let tilesShown = 4

    let row: DashboardHostRow
    let queue: PopoverNodeQueue?
    let trend: [Double]?
    let theme: AppTheme

    var body: some View {
        let tokens = theme.tokens
        VStack(alignment: .leading, spacing: Theme.Spacing.xxs.rawValue) {
            HStack(spacing: Theme.Spacing.xs.rawValue) {
                Text(row.label)
                    .font(font(.caption, .semibold))
                    .foregroundColor(row.isPaused ? tokens.warn : tokens.tx)
                    .lineLimit(1)
                Spacer(minLength: Theme.Spacing.xs.rawValue)
                Text(cellText(.gpuUtil))
                    .font(font(.caption, .semibold).monospacedDigit())
                    .foregroundColor(levelColor(cellLevel(.gpuUtil)))
            }
            sparkline
            // The queue gets its own line rather than a third item in the
            // bottom row: a clipped "2 run · 1…" says less than a full
            // "2 run · 1 wait", and the tile's width is fixed at half the
            // 360 pt pane. Temperature and watts — the two CLI cells that
            // never share a wide string — keep the space-between row.
            Text("\(ClusterSmallGrid.countText(queue?.run)) run · "
                 + "\(ClusterSmallGrid.countText(queue?.wait)) wait")
                .font(font(.caption2).monospacedDigit())
                .foregroundColor(queueColor(queue))
                .lineLimit(1)
            HStack(spacing: Theme.Spacing.sm.rawValue) {
                Text(cellText(.gpuTemp))
                    .foregroundColor(levelColor(cellLevel(.gpuTemp)))
                Spacer(minLength: 0)
                Text(cellText(.gpuPower))
                    .foregroundColor(tokens.tx2)
            }
            .font(font(.caption2).monospacedDigit())
            .lineLimit(1)
        }
        .padding(Theme.Spacing.sm.rawValue)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: tokens.radius).fill(tokens.bg2))
        .overlay(RoundedRectangle(cornerRadius: tokens.radius).stroke(tokens.line, lineWidth: 1))
        .accessibilityElement(children: .combine)
        .accessibilityLabel(row.accessibilityLabel
                            + ", \(ClusterSmallGrid.countText(queue?.run)) run, "
                            + "\(ClusterSmallGrid.countText(queue?.wait)) wait")
    }

    /// The 1 h GPU trend, or the dash: no panel, no samples, or an errored
    /// host all draw `-` — a flat line at zero for data that never arrived
    /// is the false green this app's §6 rule 1 refuses everywhere else.
    @ViewBuilder
    private var sparkline: some View {
        let tokens = theme.tokens
        if let trend {
            PopoverSparkline(values: trend,
                             color: levelColor(cellLevel(.gpuUtil)) ?? tokens.tx3)
                .frame(height: 22)
        } else {
            Text("-")
                .font(font(.caption2).monospacedDigit())
                .foregroundColor(tokens.tx3)
                .frame(maxWidth: .infinity, alignment: .leading)
                .frame(height: 22, alignment: .topLeading)
        }
    }

    /// Cell lookup by CLI column NAME — the same rule `DashboardFleetReading`
    /// enforces (rename a column and the cell falls back to the dash, it
    /// cannot silently mislabel the neighbour's number).
    private func cellText(_ column: ClusterSmallGrid.Column) -> String {
        row.cells.first { $0.column == column }?.text ?? CLIMonitorFormat.dash
    }

    private func cellLevel(_ column: ClusterSmallGrid.Column) -> ClusterMetricLevel? {
        row.cells.first { $0.column == column }?.level
    }

    private func font(_ style: Font.TextStyle, _ weight: Font.Weight = .regular) -> Font {
        .system(style, design: theme.tokens.fontDesign).weight(weight)
    }

    /// The view-model's verdict, painted through the theme: an `ok` cell is
    /// primary ink (exactly like `host_table`, which colours neither
    /// temperature nor wattage), a warn is warn, a critical is bad.
    private func levelColor(_ level: ClusterMetricLevel?) -> Color? {
        let tokens = theme.tokens
        switch level {
        case .critical: return tokens.bad
        case .warn: return tokens.warn
        case .ok: return tokens.tx
        case .dim: return tokens.tx2
        case .unknown, .none: return tokens.tx3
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

/// The 1 h spark: the reduced series as a polyline, normalised to its OWN
/// min/max so a host hovering at 4 % GPU still shows a trend instead of a
/// dead-flat line at the floor of a fixed 0-100 axis. The numeric cells
/// beside it stay the wire's real values, so the shape can never restate a
/// number — it is a trend, not a gauge. A perfectly flat hour draws one
/// centred line (a flat line pinned to the floor would read as a stall).
struct PopoverSparkline: View {
    let values: [Double]
    let color: Color

    var body: some View {
        GeometryReader { geo in
            let lo = values.min() ?? 0
            let hi = values.max() ?? 0
            let flat = hi - lo < 0.0001
            let stepX = values.count > 1 ? geo.size.width / CGFloat(values.count - 1) : geo.size.width
            Path { path in
                for (index, value) in values.enumerated() {
                    let x = CGFloat(index) * stepX
                    let y = flat ? geo.size.height / 2
                        : geo.size.height * (1 - CGFloat((value - lo) / (hi - lo)))
                    if index == 0 { path.move(to: CGPoint(x: x, y: y)) }
                    else { path.addLine(to: CGPoint(x: x, y: y)) }
                }
            }
            .stroke(color, lineWidth: 1.5)
        }
        .accessibilityHidden(true)
    }
}
