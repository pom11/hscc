import AppKit
import SwiftUI

/// The dropdown behind the menu bar H — the trimmed popover (wave B2), shaped
/// to mockup w01: a status pill, the top three alerts, four node tiles with
/// 1 h GPU sparks, the boards' actionable counts, and a ONE-line footer —
/// the merge-queue/autodown status, the Details affordance, and the four
/// app actions (Settings, Refresh, the manual update check, Quit) behind a
/// trailing gear. What the old popover also drew — the recipe-carrying workload
/// table, the per-node slot list, the since-start token totals, the CLI host
/// and serving tables, and the eight chart pairs — is NOT drawn here any
/// more; those section views still compile (`DashboardDetailSections.swift`
/// et al.) and move into the dashboard window in B3.
///
/// The one data path is `DashboardMonitor`'s shared `WidgetDataClient`; no
/// number here is formatted by a second owner, and a value the route did not
/// send renders `-`, never `0`.
///
/// THEME: every colour, corner and font design below comes from
/// `AppThemeSelection.current().tokens` (`Theme.Tokens` in
/// `ios-app/Sources/HSCC/Views/Theme.swift`) — the shared App-Group key the
/// iOS Appearance picker writes, so one setting drives the phone, the
/// widgets and this pane. No raw colour: a themed surface that pasted a hex
/// would be exactly the drift `check_theme.sh` exists to refuse.
struct DashboardView: View {
    @ObservedObject var dashboard: DashboardMonitor
    @EnvironmentObject private var settings: SettingsStore
    /// Sparkle state (t_2a1e5913): the update badge/item and the manual check.
    @EnvironmentObject private var updates: SparkleUpdater

    /// The header glyph (t_55290d99). The app passes nothing and gets the
    /// asset-catalog `MenuBarIcon` exactly as before; the render harness
    /// (`macos-app/scripts/render_harness`) passes an SF Symbol because
    /// asset-catalog images do NOT resolve in a swiftc-built CLI. The
    /// harness also feeds a fixed snapshot, which is why the two seams below
    /// are the whole public surface a non-app caller touches.
    var headerIcon: Image = Image("MenuBarIcon")

    /// The header subtitle override (t_55290d99): a fixture name in the
    /// harness, the ACTIVE cluster's name in the app. When non-nil,
    /// `settings` is not read at all.
    var clusterName: String?

    /// Seam for the render harness only: the actions panel drawn open, so
    /// the gear's contents have a pixel proof (a CLI render cannot tap).
    /// The live dropdown never passes it — the panel opens from
    /// `actionsShown` when the gear is tapped.
    var actionsPinnedOpen: Bool = false

    /// Seam for the render harness only: THIS render's theme (t_7ab2ca7c).
    /// The selection lives in the shared App-Group key, which a swiftc-CLI
    /// render can neither inject nor be pointed at — and a harness that
    /// WROTE that key would flip the operator's live selection for the app
    /// and every widget. So the per-theme loop hands each render its theme
    /// here instead, exactly like `headerIcon` supplies a glyph the CLI
    /// cannot resolve from a catalog. The app passes nothing and keeps the
    /// live read below.
    var themeOverride: AppTheme?

    /// Whether the footer's gear panel is currently open (the live path).
    @State private var actionsShown = false

    /// This render's theme. The dropdown is rebuilt every time it opens (the
    /// same fact `onAppear` relies on for a Settings write), so a theme
    /// change in the iOS app or this app's Appearance pane is visible on the
    /// next open — no observers, no refresh plumbing, one read per render.
    /// The render harness resolves each frame's theme through
    /// `themeOverride` instead, because a swiftc CLI has no App Group
    /// (t_7ab2ca7c) — without that seam every themed surface in this pane
    /// silently renders at the DEFAULT theme no matter which theme the
    /// harness loop names, which is exactly the dark-on-paper defect.
    var theme: AppTheme { themeOverride ?? AppThemeSelection.current() }

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.md.rawValue) {
            header(theme)

            updateBadge(theme)

            if !dashboard.snapshot.configured {
                setupInvite(theme)
            } else {
                needsYouSection(theme)
                nodesSection(theme)
                boardsSection(theme)
            }

            if let failure = dashboard.snapshot.failure {
                Label(failure, systemImage: "exclamationmark.triangle.fill")
                    .font(themeFont(.caption, theme))
                    .foregroundColor(theme.tokens.warn)
                    .fixedSize(horizontal: false, vertical: true)
            }

            footer(theme)
        }
        .padding(Theme.Spacing.lg.rawValue)
        .frame(width: 360)
        .background(ThemeBackdrop(backdrop: theme.tokens.desk))
        .preferredColorScheme(theme.isLight ? .light : .dark)
        // The gear's panel floats over the whole pane, with a scrim that
        // closes it on an outside tap — the live affordance a native Menu
        // would have provided for free, rebuilt so a render can see it.
        .overlay {
            if actionsPinnedOpen || actionsShown {
                ZStack(alignment: .bottomTrailing) {
                    Color.clear
                        .contentShape(Rectangle())
                        .onTapGesture { actionsShown = false }
                        .accessibilityHidden(true)
                    actionsPanel(theme)
                        .padding(.trailing, Theme.Spacing.sm.rawValue)
                        .padding(.bottom, Theme.Spacing.xl.rawValue)
                }
            }
        }
        // The dropdown is rebuilt every time it opens, so a Settings write
        // (cluster switch, cadence, appearance) is visible on the next open
        // instead of waiting for the menu bar loop's next tick.
        .onAppear {
            Task { await dashboard.refresh() }
        }
    }

    // MARK: - Theme plumbing (one owner)

    /// The clock every age chip in this pane ages against: the snapshot's
    /// own data clock — the same instant the header prints — never the
    /// machine's. An alert's timestamp is the moment the ROUTE observed it,
    /// so "how old is this alert" honestly means "how old was it when this
    /// data was fetched"; aging it against the wall clock adds the time
    /// since the fetch, which no route measured. It is also the iOS rule
    /// (`NeedsMeWidget` draws `item.ageLabel(now: entry.date)` against the
    /// timeline date), and the only shape a fixture-fed render can reach:
    /// the harness feeds `snap.lastRefresh` and cannot inject a default
    /// argument through a shipped view. The `Date()` tail keeps a live
    /// dropdown honest when a snapshot somehow carries no clock at all.
    static func dataClock(in snap: DashboardSnapshot) -> Date {
        snap.lastRefresh ?? snap.menuBarDataAt ?? Date()
    }

    /// A font at the given text style, in THIS theme's typeface
    /// (`--wfont`). Every Text in the popover gets its font through this —
    /// phosphor's monospaced design can otherwise only be honoured by
    /// repeating `design:` at each call site, which is how a theme rots.
    func themeFont(_ style: Font.TextStyle, _ theme: AppTheme,
                   weight: Font.Weight = .regular) -> Font {
        .system(style, design: theme.tokens.fontDesign).weight(weight)
    }

    /// The section header style the trimmed popover draws. Internal on
    /// purpose: `private` is file-scoped, and a second copy of the header
    /// style would be a second design system. The themed half; see the
    /// 1-arg form below for what the stored (un-drawn) sections compile with.
    func sectionTitle(_ title: String, _ theme: AppTheme) -> some View {
        Text(title.uppercased())
            .font(themeFont(.caption2, theme, weight: .semibold))
            .foregroundColor(theme.tokens.tx3)
    }

    /// The 1-arg form the two stored section files (`DashboardFleetSection`,
    /// `DashboardGraphsView`) still call. They are not drawn by this popover
    /// any more — B3 hosts them in the dashboard window and themes them
    /// there — so this keeps them compiling on the old unthemed ink without
    /// a second header STYLE (same font, same muted role).
    func sectionTitle(_ title: String) -> some View {
        Text(title.uppercased())
            .font(.caption2.weight(.semibold))
            .foregroundColor(Theme.Semantic.onSurfaceMuted)
    }

    // MARK: - Header (icon, cluster + time, status pill)

    private func header(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        return HStack(spacing: Theme.Spacing.sm.rawValue) {
            headerIcon
                .renderingMode(.template)
                .resizable()
                .scaledToFit()
                .frame(width: 20, height: 20)
                .foregroundColor(tokens.acc)
            VStack(alignment: .leading, spacing: Theme.Spacing.xxs.rawValue) {
                HStack(spacing: Theme.Spacing.xs.rawValue) {
                    Text("HSCC")
                        .font(themeFont(.headline, theme, weight: .bold))
                        .foregroundColor(tokens.tx)
                    // The spinner rides the title, not the pill column: the
                    // w01 header keeps the state pill alone on the right.
                    if dashboard.isRefreshing {
                        ProgressView()
                            .controlSize(.small)
                    }
                }
                Text(subtitle())
                    .font(themeFont(.caption, theme).monospacedDigit())
                    .foregroundColor(tokens.tx2)
                    .lineLimit(1)
            }
            Spacer()
            statusPill(theme)
        }
    }

    /// The one-line w01 subtitle: the active cluster, then the data clock
    /// once a fetch has happened. Before the first fetch there is no time
    /// to show, so nothing is appended — the name alone, as before. The
    /// time is `dataClock`'s instant (the snapshot's own), the same seam
    /// the age chips age against: a render fed a pinned snapshot always
    /// prints that pin, never the machine's wall clock.
    private func subtitle() -> String {
        let name = clusterName ?? settings.activeCluster?.name ?? "No cluster selected"
        guard let updated = dashboard.snapshot.lastRefresh else { return name }
        return "\(name) · \(updated.formatted(date: .omitted, time: .shortened))"
    }

    /// The state dot + label + fleet tally, on a raised chip. The tally is
    /// `FleetVerdict.tallyText` — the same `answered/judged` fraction the C1
    /// tile and the menu bar title print, parked machines excluded from
    /// both sides.
    private func statusPill(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        let state = dashboard.snapshot.clusterState
        let verdict = dashboard.snapshot.fleetVerdict
        let tally = (verdict.answered != nil && verdict.judged != nil) ? verdict.tallyText : nil
        return HStack(spacing: Theme.Spacing.xs.rawValue) {
            Circle()
                .fill(stateColor(state, tokens))
                .frame(width: 6, height: 6)
            Text(tally.map { "\(state.label) \($0)" } ?? state.label)
                .font(themeFont(.caption2, theme, weight: .semibold).monospacedDigit())
                .foregroundColor(stateColor(state, tokens))
                .lineLimit(1)
        }
        .padding(.horizontal, Theme.Spacing.sm.rawValue)
        .padding(.vertical, Theme.Spacing.xxs.rawValue)
        .background(Capsule().fill(tokens.bg2))
        .overlay(Capsule().stroke(tokens.line, lineWidth: 1))
        .accessibilityLabel("Cluster \(state.label)\(tally.map { ", \($0) nodes up" } ?? "")")
    }

    /// State to colour, by ROLE, never by hex: the four states the CLI
    /// vocabulary has (serving / waking / down / unreachable-and-unknown).
    private func stateColor(_ state: ClusterState, _ tokens: Theme.Tokens) -> Color {
        switch state {
        case .serving: return tokens.ok
        case .waking: return tokens.warn
        case .down: return tokens.bad
        case .unreachable, .unknown: return tokens.tx3
        }
    }

    // MARK: - Sparkle badge (kept from the previous popover, themed)

    @ViewBuilder
    private func updateBadge(_ theme: AppTheme) -> some View {
        if let version = updates.availableVersion {
            Button {
                updates.checkForUpdates()
            } label: {
                HStack(spacing: Theme.Spacing.sm.rawValue) {
                    Label("Update \(version) available", systemImage: "arrow.down.circle.fill")
                        .font(themeFont(.caption, theme, weight: .semibold))
                    Spacer()
                    Text("Install…")
                        .font(themeFont(.caption, theme))
                }
                .foregroundColor(theme.tokens.acc)
            }
            .buttonStyle(.plain)
            .accessibilityHint("Opens Sparkle's update window")
        }
    }

    // MARK: - Setup

    private func setupInvite(_ theme: AppTheme) -> some View {
        VStack(alignment: .leading, spacing: Theme.Spacing.sm.rawValue) {
            Label("No cluster configured", systemImage: "plus.circle")
                .font(themeFont(.subheadline, theme, weight: .semibold))
                .foregroundColor(theme.tokens.tx)
            Text("Add a host, port and token in Settings. Saved clusters keep their own Keychain token and fall back through every address you list.")
                .font(themeFont(.caption, theme))
                .foregroundColor(theme.tokens.tx2)
                .fixedSize(horizontal: false, vertical: true)
            SettingsLink {
                Text("Open HSCC Settings…")
            }
            .buttonStyle(.borderedProminent)
            .tint(theme.tokens.acc)
        }
    }

    // MARK: - Needs you (top three, one line each)

    /// The main orchestrator's unacknowledged alerts, ONE LINE each — the
    /// second (body) line is full-surface copy that belongs behind Details.
    /// Hidden when the feed is empty — there is no "nothing needs you" row
    /// in a menu an operator opens to look at work. A failed read is not
    /// empty: it says why, in the shared client's address-free words.
    @ViewBuilder
    private func needsYouSection(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        if let failure = dashboard.snapshot.needsMeFailure {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                sectionTitle("Needs you", theme)
                Label("Alert feed unavailable: \(failure)",
                      systemImage: "exclamationmark.triangle.fill")
                    .font(themeFont(.caption, theme))
                    .foregroundColor(tokens.warn)
                    .fixedSize(horizontal: false, vertical: true)
            }
        } else if let feed = dashboard.snapshot.needsMe, !feed.items.isEmpty {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                HStack {
                    sectionTitle("Needs you", theme)
                    Spacer()
                    Text("\(feed.count)")
                        .font(themeFont(.caption, theme, weight: .semibold).monospacedDigit())
                        .foregroundColor(tokens.acc)
                }
                ForEach(feed.items.prefix(3)) { item in
                    HStack(spacing: Theme.Spacing.sm.rawValue) {
                        Circle()
                            .fill(item.level.isUrgent ? tokens.bad : tokens.tx3)
                            .frame(width: 6, height: 6)
                        Text(item.title)
                            .font(themeFont(.caption, theme))
                            .foregroundColor(tokens.tx)
                            .lineLimit(1)
                        Spacer(minLength: Theme.Spacing.sm.rawValue)
                        Text(item.ageLabel(now: Self.dataClock(in: dashboard.snapshot)))
                            .font(themeFont(.caption2, theme).monospacedDigit())
                            .foregroundColor(item.level.isUrgent ? tokens.bad : tokens.tx3)
                    }
                }
                if feed.count > 3 {
                    Text("+\(feed.count - 3) more")
                        .font(themeFont(.caption2, theme))
                        .foregroundColor(tokens.tx2)
                }
            }
        }
    }

    // MARK: - Nodes (fleet line + four tiles)

    /// The mockup's Nodes section: the header row carries the fleet line
    /// (slots / waiting / tok-s), the body four 2 x 2 tiles. Every part of
    /// the fleet line is independently nil-able and drops its separator
    /// with it (`PopoverFleetReading` owns which numbers are told).
    private func nodesSection(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        let summary = dashboard.snapshot.popoverSummary
        var parts: [String] = []
        if let busy = summary.slotsBusy, let total = summary.slotsTotal {
            parts.append("\(busy)/\(total) slots")
        }
        if let waiting = summary.waiting {
            parts.append(ClusterSmallGrid.countText(waiting) + " waiting")
        }
        if let tps = summary.tokPerS {
            parts.append(String(format: "%.0f tok/s", tps))
        }
        return VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
            HStack {
                sectionTitle("Nodes", theme)
                Spacer()
                // w01 draws the fleet line in the same caps as the section
                // title it hangs off — one voice for the header row.
                Text(parts.isEmpty ? "-" : parts.joined(separator: " · ").uppercased())
                    .font(themeFont(.caption2, theme).monospacedDigit())
                    .foregroundColor(tokens.tx2)
            }
            let rows = dashboard.snapshot.fleetTile?.rows ?? []
            if rows.isEmpty {
                Text(dashboard.snapshot.fleetEmptyText ?? "-")
                    .font(themeFont(.caption, theme))
                    .foregroundColor(tokens.tx2)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                let tiles = Array(rows.prefix(PopoverNodeTile.tilesShown))
                VStack(spacing: Theme.Spacing.xs.rawValue) {
                    ForEach(Array(stride(from: 0, to: tiles.count, by: 2)), id: \.self) { index in
                        HStack(alignment: .top, spacing: Theme.Spacing.sm.rawValue) {
                            PopoverNodeTile(row: tiles[index],
                                            queue: dashboard.snapshot.popoverQueues[tiles[index].id],
                                            role: dashboard.snapshot.popoverRoles[tiles[index].id],
                                            trend: sparkValues(for: tiles[index].id, theme: theme),
                                            theme: theme)
                            if index + 1 < tiles.count {
                                PopoverNodeTile(row: tiles[index + 1],
                                                queue: dashboard.snapshot.popoverQueues[tiles[index + 1].id],
                                                role: dashboard.snapshot.popoverRoles[tiles[index + 1].id],
                                                trend: sparkValues(for: tiles[index + 1].id, theme: theme),
                                                theme: theme)
                            } else {
                                Color.clear.frame(maxWidth: .infinity)
                            }
                        }
                    }
                }
                let hidden = dashboard.snapshot.fleetTile.map { $0.hiddenHosts } ?? 0
                if hidden > 0 {
                    Text("+\(hidden) more host\(hidden == 1 ? "" : "s") behind Details")
                        .font(themeFont(.caption2, theme))
                        .foregroundColor(tokens.tx2)
                }
            }
        }
    }

    /// This host's 1 h GPU-utilisation series, already pixel-reduced by the
    /// shared chart layer (`ClusterGraphReading` via `DashboardHistory`).
    /// nil = no panel or no samples — the tile draws `-`, never a flat line.
    private func sparkValues(for host: String, theme: AppTheme) -> [Double]? {
        guard let panel = dashboard.snapshot.history?.nodes.first(where: { $0.id == host })?.panel,
              let line = panel.lines.first(where: { $0.metric == ClusterSmallGrid.trendMetric }),
              line.hasValue else { return nil }
        let values = line.points.compactMap { $0.value }
        return values.isEmpty ? nil : values
    }

    // MARK: - Boards (run / ready / blocked, non-zero boards only)

    /// The boards an operator can still act on. `PopoverFleetReading.boardRows`
    /// dropped every board whose three counts are all zero and any board
    /// whose counts never arrived; a board count no route sent is not a zero.
    @ViewBuilder
    private func boardsSection(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        let rows = dashboard.snapshot.popoverBoards
        if !rows.isEmpty {
            VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
                HStack {
                    sectionTitle("Boards", theme)
                    Spacer()
                    Text("run · ready · blocked")
                        .font(themeFont(.caption2, theme, weight: .semibold))
                        .foregroundColor(tokens.tx3)
                        .accessibilityHidden(true)
                }
                ForEach(rows) { row in
                    HStack(spacing: Theme.Spacing.sm.rawValue) {
                        Text(row.board)
                            .font(themeFont(.caption, theme))
                            .foregroundColor(tokens.tx)
                            .lineLimit(1)
                        Spacer()
                        Text("\(row.running)")
                            .frame(width: 36, alignment: .trailing)
                            .foregroundColor(row.running > 0 ? tokens.ok : tokens.tx3)
                        Text("\(row.ready)")
                            .frame(width: 36, alignment: .trailing)
                            .foregroundColor(row.ready > 0 ? tokens.info : tokens.tx3)
                        Text("\(row.blocked)")
                            .frame(width: 36, alignment: .trailing)
                            .foregroundColor(row.blocked > 0 ? tokens.warn : tokens.tx3)
                    }
                    .font(themeFont(.caption, theme).monospacedDigit())
                    .accessibilityLabel("\(row.board): \(row.running) run, \(row.ready) ready, \(row.blocked) blocked")
                }
                if let omitted = dashboard.snapshot.popoverBoardsOmitted, omitted > 0 {
                    Text("+\(omitted) more board\(omitted == 1 ? "" : "s") (budget)")
                        .font(themeFont(.caption2, theme))
                        .foregroundColor(tokens.tx2)
                }
            }
        }
    }

    // MARK: - Footer (status line + Details + the actions behind a gear)

    /// w01's footer is ONE line: the fleet status left, the `Details ›`
    /// affordance right. The four app actions the old native row printed
    /// are no less reachable for being invisible until asked — they live
    /// behind the trailing gear. `update_check.sh` keeps this honest: it
    /// refuses the file once the manual-update command's literal is gone
    /// from the real code below, so the menu can never be trimmed away
    /// quietly (the comment here names the gate, never the command).
    private func footer(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        return VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
            Divider().overlay(tokens.line)
            HStack(spacing: Theme.Spacing.sm.rawValue) {
                Text(PopoverFleetReading.footerStatus(mergeQueueQueued: dashboard.snapshot.mergeQueue.map(\.queued),
                                                      mergeQueueFailure: dashboard.snapshot.mergeQueueFailure,
                                                      autodownEnabled: dashboard.snapshot.autodownEnabled))
                    .font(themeFont(.caption2, theme).monospacedDigit())
                    .foregroundColor(tokens.tx2)
                    .lineLimit(1)
                Spacer(minLength: Theme.Spacing.sm.rawValue)
                // The affordance only. The window itself is B3's scene — a
                // button that opened nothing would be the lie here, so until
                // that scene lands this is a label of where the trim went.
                // w01 paints it in the accent, like a link.
                Text("Details ›")
                    .font(themeFont(.caption2, theme, weight: .semibold))
                    .foregroundColor(tokens.acc)
                // The gear. A native `Menu` is deliberately NOT used: a
                // swiftc-CLI render draws it as a yellow placeholder tile
                // (measured on this card), so its contents could never be
                // pixel-proven — this panel is plain themed views and the
                // harness renders it open via `actionsPinnedOpen`.
                Button {
                    actionsShown.toggle()
                } label: {
                    Image(systemName: "gearshape")
                        .font(themeFont(.caption, theme))
                        .foregroundColor(tokens.tx2)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Actions")
            }
            Divider().overlay(tokens.line)
        }
    }

    /// The four app actions, on one themed card above the gear. Every
    /// control is the same command the old native row carried — one
    /// Settings scene, one refresh call, one manual Sparkle check (the
    /// wording Settings uses for the same command, which is also what
    /// `update_check.sh` refuses the file without), one terminate.
    private func actionsPanel(_ theme: AppTheme) -> some View {
        let tokens = theme.tokens
        return VStack(alignment: .leading, spacing: Theme.Spacing.xs.rawValue) {
            SettingsLink {
                actionRow("gearshape", "Settings…", theme, tokens)
            }
            .buttonStyle(.plain)
            Button {
                actionsShown = false
                Task { await dashboard.refresh() }
            } label: {
                actionRow("arrow.clockwise", "Refresh", theme, tokens)
            }
            .buttonStyle(.plain)
            .disabled(dashboard.isRefreshing)
            Button {
                actionsShown = false
                updates.checkForUpdates()
            } label: {
                actionRow("arrow.down.circle",
                          updates.isChecking ? "Checking…" : "Check for Updates…",
                          theme, tokens)
            }
            .buttonStyle(.plain)
            .disabled(updates.isChecking)
            .accessibilityHint("Opens Sparkle's update window")
            Button(role: .destructive) {
                NSApplication.shared.terminate(nil)
            } label: {
                actionRow("power", "Quit", theme, tokens)
            }
            .buttonStyle(.plain)
        }
        .padding(Theme.Spacing.sm.rawValue)
        .background(RoundedRectangle(cornerRadius: tokens.radius).fill(tokens.bg2))
        .overlay(RoundedRectangle(cornerRadius: tokens.radius).stroke(tokens.line, lineWidth: 1))
        .accessibilityElement(children: .contain)
    }

    /// One panel row: glyph + label, the tile rows' ink.
    private func actionRow(_ symbol: String, _ title: String,
                           _ theme: AppTheme, _ tokens: Theme.Tokens) -> some View {
        HStack(spacing: Theme.Spacing.sm.rawValue) {
            Image(systemName: symbol)
                .foregroundColor(tokens.tx2)
            Text(title)
                .foregroundColor(tokens.tx)
        }
        .font(themeFont(.caption, theme))
    }
}

// MARK: - Backdrop

/// A theme's `--desk` painted: solid, linear (top-left to bottom-right, like
/// the CSS) or radial. The ONE view that renders a `Theme.Backdrop`, so no
/// surface re-decides how a gradient theme is drawn.
struct ThemeBackdrop: View {
    let backdrop: Theme.Backdrop

    var body: some View {
        switch backdrop.kind {
        case .solid:
            backdrop.colors.first ?? Color.clear
        case .linear:
            LinearGradient(colors: backdrop.colors,
                           startPoint: .topLeading, endPoint: .bottomTrailing)
        case .radial:
            RadialGradient(colors: backdrop.colors,
                           center: .center, startRadius: 0, endRadius: 480)
        }
    }
}
