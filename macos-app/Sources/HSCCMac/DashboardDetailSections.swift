import AppKit
import SwiftUI

// ===========================================================================
// The full-surface sections the TRIMMED popover (wave B2) stopped drawing,
// stored intact. Nothing here renders today: `DashboardView.body` now ends
// at Boards + Footer, and these sections move into the Details window in
// B3, where they get the same theme pass the popover got in B2.
//
// They stay compiled on purpose. Deleting them is the OTHER B3 decision
// this card may not make alone: `clusterMonitorSection`/`clusterStatusSection`
// are the CLI-parity surfaces `scripts/cli_dropdown_check.sh` exists to
// protect, and the needs-you second line, per-model queue rows and per-node
// slot list are the content the card names as living "behind Details".
//
// Un-themed by choice: these are the pre-B2 strings painted through the
// un-themed `Theme.Semantic`, byte-identical to what shipped, so B3 moves
// pixels, not semantics.
// ===========================================================================

extension DashboardView {
    // MARK: - Needs you, full rows (the second body line)

    /// The old two-line alert row. Superseded in the popover by the
    /// one-line `needsYouSection`; kept for the window.
    var needsYouFullSection: some View {
        needsYouSectionFull
    }

    @ViewBuilder
    private var needsYouSectionFull: some View {
        if let failure = dashboard.snapshot.needsMeFailure {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                sectionTitle("Needs you")
                Label("Alert feed unavailable: \(failure)",
                      systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundColor(Theme.Semantic.warn)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } else if let feed = dashboard.snapshot.needsMe, !feed.items.isEmpty {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                HStack {
                    sectionTitle("Needs you")
                    Spacer()
                    Text("\(feed.count)")
                        .font(.caption.monospacedDigit().weight(.semibold))
                        .foregroundColor(Theme.Semantic.accent)
                }
                ForEach(feed.items.prefix(3)) { item in
                    HStack(alignment: .top, spacing: Theme.Spacing.sm.rawValue) {
                        Circle()
                            .fill(item.level.isUrgent
                                  ? Theme.Semantic.accent : Theme.Semantic.onSurfaceMuted)
                            .frame(width: 6, height: 6)
                            .padding(.top, 4)
                        VStack(alignment: .leading, spacing: 1) {
                            Text(item.title)
                                .font(.caption.weight(.medium))
                                .foregroundColor(Theme.Semantic.onSurface)
                                .lineLimit(1)
                            if !item.bodyFirstLine.isEmpty {
                                Text(item.bodyFirstLine)
                                    .font(.caption2)
                                    .foregroundColor(Theme.Semantic.onSurfaceMuted)
                                    .lineLimit(1)
                            }
                        }
                        Spacer(minLength: 0)
                        // Same clock as the trimmed row above (t_c7100c8d):
                        // the one deliberate delta from "byte-identical to
                        // what shipped" in this file, so B3 moves a fixed
                        // surface, not one that re-ships the wall-clock bug.
                        Text(item.ageLabel(now: Self.dataClock(in: dashboard.snapshot)))
                            .font(.caption2.monospacedDigit())
                            .foregroundColor(item.level.isUrgent
                                             ? Theme.Semantic.accent : Theme.Semantic.onSurfaceMuted)
                    }
                }
                if feed.count > 3 {
                    Text("+\(feed.count - 3) more")
                        .font(.caption2)
                        .foregroundColor(Theme.Semantic.onSurfaceMuted)
                }
            }
        }
    }

    // MARK: - Merge queue, full rows (card MQ5)

    /// The local queue's rows, in the CLI's order. Hidden when the queue is
    /// empty. The trimmed popover kept only the count in its footer line;
    /// this is the list itself, for the window.
    @ViewBuilder
    var mergeQueueSection: some View {
        if let failure = dashboard.snapshot.mergeQueueFailure {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                sectionTitle("Merge queue")
                Label("Merge queue unavailable: \(failure)",
                      systemImage: "exclamationmark.triangle.fill")
                    .font(.caption)
                    .foregroundColor(Theme.Semantic.warn)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } else if let feed = dashboard.snapshot.mergeQueue, !feed.rows.isEmpty {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                HStack {
                    sectionTitle("Merge queue")
                    Spacer()
                    Text("\(feed.queued) queued")
                        .font(.caption.monospacedDigit().weight(.semibold))
                        .foregroundColor(feed.queued > 0
                                         ? Theme.Semantic.accent : Theme.Semantic.onSurfaceMuted)
                }
                ForEach(feed.rows.prefix(4)) { row in
                    HStack(alignment: .top, spacing: Theme.Spacing.sm.rawValue) {
                        VStack(alignment: .leading, spacing: 1) {
                            Text("\(row.project) · \(row.prLabel)")
                                .font(.caption.weight(.medium).monospacedDigit())
                                .foregroundColor(Theme.Semantic.onSurface)
                                .lineLimit(1)
                            Text("\(row.cells[2]) · \(row.cells[3]) · \(row.cells[6])")
                                .font(.caption2)
                                .foregroundColor(Theme.Semantic.onSurfaceMuted)
                                .lineLimit(1)
                        }
                        Spacer(minLength: 0)
                        VStack(alignment: .trailing, spacing: 1) {
                            Text(row.state)
                                .font(.caption2.weight(.semibold))
                                .foregroundColor(mergeStateColor(row.state))
                            Text(row.ageLabel)
                                .font(.caption2.monospacedDigit())
                                .foregroundColor(Theme.Semantic.onSurfaceMuted)
                        }
                    }
                }
                if feed.rows.count > 4 {
                    Text("+\(feed.rows.count - 4) more")
                        .font(.caption2)
                        .foregroundColor(Theme.Semantic.onSurfaceMuted)
                }
            }
        }
    }

    func mergeStateColor(_ state: String) -> Color {
        switch state {
        case "merged": return Theme.Semantic.ok
        case "resolve", "failed": return Theme.Semantic.bad
        case "rebasing", "gating", "merging": return Theme.Semantic.warn
        default: return Theme.Semantic.onSurfaceMuted
        }
    }

    // MARK: - Cluster health

    var clusterSection: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.sm.rawValue) {
            sectionTitle("Cluster")
            HStack(spacing: Theme.Spacing.sm.rawValue) {
                Circle()
                    .fill(dashboard.snapshot.clusterState.color)
                    .frame(width: 8, height: 8)
                Text(dashboard.snapshot.clusterState.label)
                    .font(.subheadline.weight(.semibold))
                    .foregroundColor(Theme.Semantic.onSurface)
                Spacer()
                Text(nodesText)
                    .font(.caption.monospacedDigit())
                    .foregroundColor(Theme.Semantic.onSurfaceMuted)
            }
            HStack(spacing: Theme.Spacing.lg.rawValue) {
                metric("Models", modelsText)
                metric("Running", runningCountText)
                metric("Projects", projectCountText)
            }
        }
    }

    var nodesText: String {
        // `answered/judged`, parked machines excluded from both sides — the same
        // `FleetVerdict.tallyText` the menu bar title and the C1 tile print. A
        // parked machine is not a machine that failed, so it belongs in neither
        // half of this fraction.
        let verdict = dashboard.snapshot.fleetVerdict
        guard verdict.answered != nil, verdict.judged != nil else { return "nodes —" }
        return "\(verdict.tallyText) nodes up"
    }

    var modelsText: String {
        guard let count = dashboard.snapshot.modelCount else { return "—" }
        return count == 1 ? "1" : "\(count)"
    }

    var runningCountText: String {
        guard let running = dashboard.snapshot.running else { return "—" }
        let count = running.runningCount ?? (running.rows.isEmpty ? nil : running.rows.count)
        guard let count else { return "—" }
        return "\(count)"
    }

    var projectCountText: String {
        guard let count = dashboard.snapshot.projectCount else { return "—" }
        return "\(count)"
    }

    // MARK: - Running cards

    var runningSection: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
            sectionTitle("Running cards")
            if let running = dashboard.snapshot.running, !running.rows.isEmpty {
                ForEach(running.rows.prefix(5)) { card in
                    VStack(alignment: .leading, spacing: 1) {
                        Text(card.headline(max: 46))
                            .font(.caption)
                            .foregroundColor(Theme.Semantic.onSurface)
                            .lineLimit(1)
                        Text("\(card.workerText) · \(card.ageText)")
                            .font(.caption2)
                            .foregroundColor(Theme.Semantic.onSurfaceMuted)
                            .lineLimit(1)
                    }
                }
            } else {
                Text(dashboard.snapshot.running == nil ? "—" : "No cards running")
                    .font(.caption)
                    .foregroundColor(Theme.Semantic.onSurfaceMuted)
            }
        }
    }

    // MARK: - Board totals (all five columns)

    var boardSection: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.sm.rawValue) {
            sectionTitle("Kanban")
            if let totals = dashboard.snapshot.boardTotals {
                HStack(spacing: Theme.Spacing.md.rawValue) {
                    countCell("Todo", totals.todo, Theme.Semantic.neutral)
                    countCell("Ready", totals.ready, Theme.Semantic.accent)
                    countCell("Running", totals.running, Theme.Semantic.ok)
                    countCell("Blocked", totals.blocked, Theme.Semantic.bad)
                    countCell("Done", totals.done, Theme.Semantic.ok)
                }
            } else {
                Text("—")
                    .font(.caption)
                    .foregroundColor(Theme.Semantic.onSurfaceMuted)
            }
        }
    }

    func countCell(_ label: String, _ value: Int, _ color: Color) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text("\(value)")
                .font(.subheadline.weight(.semibold).monospacedDigit())
                .foregroundColor(color)
            Text(label)
                .font(.caption2)
                .foregroundColor(Theme.Semantic.onSurfaceMuted)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    // MARK: - Projects

    var projectsSection: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
            sectionTitle("Projects")
            if dashboard.snapshot.projects.isEmpty {
                Text(dashboard.snapshot.projectCount == nil ? "—" : "No projects")
                    .font(.caption)
                    .foregroundColor(Theme.Semantic.onSurfaceMuted)
            } else {
                ForEach(dashboard.snapshot.projects) { project in
                    HStack(spacing: Theme.Spacing.sm.rawValue) {
                        Text(project.name)
                            .font(.caption)
                            .foregroundColor(Theme.Semantic.onSurface)
                            .lineLimit(1)
                        Spacer()
                        if let board = project.board, !board.isEmpty {
                            Text(board)
                                .font(.caption2)
                                .foregroundColor(Theme.Semantic.onSurfaceMuted)
                                .lineLimit(1)
                        }
                    }
                }
            }
        }
    }

    // MARK: - Small pieces

    func metric(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(value)
                .font(.subheadline.weight(.semibold).monospacedDigit())
                .foregroundColor(Theme.Semantic.onSurface)
            Text(label)
                .font(.caption2)
                .foregroundColor(Theme.Semantic.onSurfaceMuted)
        }
    }
}
