import SwiftUI
import WidgetKit
#if canImport(UIKit)
import UIKit
#else
import AppKit
#endif

// ---------------------------------------------------------------------------
// Native style kit — the shared look for the apps 1.4 widgets.
//
// The operator picked "Native" in the 2026-11-20 widget redesign: system
// colours, SF Pro Rounded for numbers and headlines, colour only for state.
// This file is the one place those tokens and the four shared components live,
// so a later widget card composes the kit instead of re-typing a font or a
// threshold. Every widget root uses `containerBackground(NativeStyle.surface,
// for: .widget)`: the approved mock's solid card, white in light mode and
// #1C1C1E in dark (iOS and macOS alike). The translucent `.fill.tertiary` it
// replaced read as a washed-out grey over the wallpaper. iOS 26 still drops the
// container background on its own in the tinted and clear Home Screen modes.
//
// State bands are the contract's, not a hardware spec:
//   temperature < 70 ok (green), 70-74 warn (orange), >= 75 bad (red).
// ---------------------------------------------------------------------------

enum NativeStyle {
    static let labelSize: CGFloat = 11
    static let heroSize: CGFloat = 34
    static let subSize: CGFloat = 13
    static let smallSize: CGFloat = 11
    // Kit-level like every other size here (#877's rule): a glyph this small
    // still may not carry a .font(.system…) literal in a widget view file.
    static let microSize: CGFloat = 8

    static func label() -> Font { .system(size: labelSize, weight: .semibold) }
    static func micro() -> Font { .system(size: microSize) }
    static func hero(_ size: CGFloat = heroSize) -> Font {
        .system(size: size, weight: .bold, design: .rounded)
    }
    static func sub() -> Font { .system(size: subSize, weight: .semibold) }
    static func small() -> Font { .system(size: smallSize) }
    static func number(_ size: CGFloat = smallSize, weight: Font.Weight = .semibold) -> Font {
        .system(size: size, weight: weight).monospacedDigit()
    }

    /// The widget card: white in light mode, #1C1C1E in dark.
    ///
    /// The two fills are Theme TOKENS, not raw colour — the dark arm is
    /// `Semantic.surfaceElevated` (#1C1C1E) and the light arm is the design
    /// system's primary-text token, `Semantic.onSurface`. The dynamic provider
    /// is not something Theme can carry: Theme.swift is dark-only by design
    /// (`:60-62`, no light variants), while a widget card must resolve per
    /// trait.
    #if canImport(UIKit)
    static let surface = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(Theme.Semantic.surfaceElevated)
            : UIColor(Theme.Semantic.onSurface)
    })
    #else
    static let surface = Color(nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(Theme.Semantic.surfaceElevated)
            : NSColor(Theme.Semantic.onSurface)
    })
    #endif

    // theme-allow: the operator's 2026-11-20 "Native" style is SYSTEM colours —
    // these four ARE this style's token set, deliberately distinct from Theme
    // Semantic (ok/warn/bad have different values; accent is the system tint,
    // never Theme's orange). Moving them to Theme tokens would repaint every
    // Native widget without an approved design change.
    static let accent = Color.blue  // theme-allow: Native style = system accent, not #FF5722
    static let ok = Color.green  // theme-allow: Native style band, distinct from #4ADE80
    static let warn = Color.orange  // theme-allow: Native style band, distinct from #FFC857
    static let bad = Color.red  // theme-allow: Native style band, distinct from #FF6B6B

    static func temperature(_ celsius: Double?) -> Color {
        guard let celsius else { return .secondary }
        if celsius >= 75 { return bad }
        if celsius >= 70 { return warn }
        return ok
    }

    /// The mockup's LOAD colour for a utilisation reading (`w02`/`w07`): the
    /// brand accent when the machine is busy, `ok` when it is not — never the
    /// Native `accent` blue, which is this kit's system tint and carries no
    /// load meaning. A busy machine is working, not wrong, so high load is the
    /// accent and not `bad` (the same call the popover's w01 load band makes).
    ///
    /// This is the one place the Native kit borrows a Theme token: the mark
    /// and the load band are the brand, and `Theme.Semantic.accent` is that
    /// brand's own token, not a raw colour. Paint only — the number is always
    /// printed beside the colour.
    static func load(_ percent: Double?) -> Color {
        guard let percent else { return .secondary }
        return percent > 85 ? Theme.Semantic.accent : ok
    }

    /// The kit's TEXT role for a resolved surface style. Plain body text
    /// inherits this ink from `widgetSurfaceChrome`, but anything a SYSTEM
    /// control draws for itself (a Gauge's value label) ignores that
    /// inheritance and paints the default primary — which a themed render
    /// draws near-black on every dark theme (w17 render pass, t_77c710c6).
    /// Any text that must survive a system control's own styling takes this
    /// role explicitly.
    static func text(_ style: WidgetStyle) -> Color { style.primaryText.color }

    /// The kit's TRACK role for a resolved surface style: the unfilled
    /// remainder of a custom ring. `.quaternary` reads a themed card's
    /// surface correctly for plain shapes, but a full track has to stay
    /// legible on all five themes, so the kit resolves it from the
    /// surface's own secondary ink — light on the dark themes, dark on
    /// paper (t_77c710c6, w17).
    static func track(_ style: WidgetStyle) -> Color {
        style.secondaryText.color.opacity(0.6)
    }

    static func hhmm(_ date: Date?) -> String {
        guard let date else { return "—" }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "HH:mm"
        return formatter.string(from: date)
    }
}

/// The data's own clock: HH:mm of the sample, never of the render.
struct AsOfStamp: View {
    let date: Date?
    var prefix: String? = nil

    var body: some View {
        Text(text)
            .font(NativeStyle.small())
            .monospacedDigit()
            .foregroundStyle(.secondary)
            .lineLimit(1)
    }

    private var text: String {
        let clock = NativeStyle.hhmm(date)
        guard let prefix, !prefix.isEmpty else { return clock }
        return "\(prefix) · \(clock)"
    }
}

/// A 6 pt capsule meter. `value` is a 0…1 fraction; nil draws the empty track.
struct MeterBar: View {
    let value: Double?
    var tint: Color = NativeStyle.accent
    var height: CGFloat = 6

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                Capsule().fill(.quaternary)
                if let value {
                    Capsule()
                        .fill(tint)
                        .frame(width: geometry.size.width * min(max(value, 0), 1))
                }
            }
        }
        .frame(height: height)
        .accessibilityHidden(true)
    }
}

// The mockup's brand chip (w02/w07 header, and the popover header's
// `NativeHeader` before it): the H mark in WHITE inside a rounded square
// filled with the brand accent — not a bare glyph on the surface. This lives
// in the kit, not a widget body, because it is the shared header brand.
struct HSCCMarkChip: View {
    var size: CGFloat = 14

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: size * 0.24, style: .continuous)
                .fill(Theme.Semantic.accent)
            HSCCMark(size: size, color: .white) // theme-allow: white is the chip's fixed brand ink on the accent fill, not a surface colour
                .padding(size * 0.22)
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}

/// A 12 pt rounded content tile on the system quaternary fill.
struct Tile<Content: View>: View {
    @ViewBuilder var content: Content

    var body: some View {
        content
            .padding(10)
            .background(.quaternary, in: RoundedRectangle(cornerRadius: 12, style: .continuous))
    }
}

/// The 2026-12-06 mockup's `.hd` line: a 16 pt THEME-ACCENT H mark, the
/// UPPERCASE caption beside it, and an optional right slot (`.r`: medium
/// weight, not uppercased, the muted role dimmed one step further — the
/// mockup's `--tx3` step, which the widget token layer carries as a step of
/// `secondaryText` until `WidgetStyle` grows a tertiary role of its own).
/// Every Home Screen family re-styled to that mockup set opens with this
/// header — a restyled widget title is never a plain label any more. The
/// mark is `style.accent` (the selected theme's `--acc`: orange on ember)
/// under `Theme.Semantic.onAccent`, NOT the Native system blue — the w03/w08
/// mockups mark the header with the THEME accent, and a fixed blue rendered
/// identical on all five themes, which is how the review caught it.
struct NativeHeader: View {
    let title: String
    var right: String? = nil
    @Environment(\.widgetStyle) private var style

    var body: some View {
        HStack(spacing: 6) {
            Text("H")
                .font(.system(size: 10, weight: .heavy, design: .rounded))
                .foregroundStyle(Theme.Semantic.onAccent)
                .frame(width: 16, height: 16)
                .background(style.accentColor,
                            in: RoundedRectangle(cornerRadius: 4, style: .continuous))
            Text(title)
                .font(.system(size: 11, weight: .semibold))
                .tracking(0.3)
                .textCase(.uppercase)
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            Spacer(minLength: 4)
            if let right {
                Text(right)
                    .font(.system(size: 11, weight: .medium))
                    .monospacedDigit()
                    .foregroundStyle(style.secondaryTextColor.opacity(0.65))
                    .lineLimit(1)
            }
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(right.map { "\(title): \($0)" } ?? title)
    }
}

/// The L2 Lock Screen gauge: one system `accessoryCircular` ring with a big
/// value and a short caption inside it. `tint` is state-only; the value and
/// caption carry the reading unchanged when iOS renders the accessory vibrant
/// or monochrome, where colour is not available to tell the story.
struct L2Gauge: View {
    let value: Double
    let range: ClosedRange<Double>
    var tint: Color = NativeStyle.accent
    let valueText: String
    let caption: String
    let label: String

    var body: some View {
        Gauge(value: value, in: range) {
            Text(label)
        } currentValueLabel: {
            VStack(spacing: 0) {
                Text(valueText)
                    .font(NativeStyle.number(17, weight: .bold))
                    .lineLimit(1)
                    .minimumScaleFactor(0.55)
                Text(caption)
                    .font(NativeStyle.small())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .minimumScaleFactor(0.6)
            }
        }
        .gaugeStyle(.accessoryCircular)
        .tint(tint)
        .widgetAccentable()
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(label), \(valueText) \(caption)")
    }
}

/// The data's own age, shared by every Native widget. Stale is measured against
/// the surface's refresh interval: older than 2x means dim; a failed fetch means
/// offline. `label` names the clock of the data, never the render.
struct StaleState: Equatable {
    let dataAt: Date?
    let fetchedAt: Date
    let refreshMinutes: Int
    let failed: Bool
    /// The clock the age is measured FROM, rather than a `Date()` read in
    /// place: a caller that renders a FROZEN payload can then age it against
    /// that payload's own instant. Every shipped provider leaves it at the
    /// default — the real clock — because the age of live data on a device
    /// that stopped refreshing has to keep growing, or a surface stuck on a
    /// three-hour-old timeline would look fresh forever. The render harness is
    /// the one caller holding a fixed instant worth offering: its fixtures are
    /// committed, so the morning after a fixture lands a wall-clock age stamps
    /// `stale ·` on every frame and dims the whole batch (t_b77aabd9 — the
    /// defect that made every colour score of a batch wrong at once). The
    /// ENTRY carries it; a view never decides it.
    let now: Date

    init(dataAt: Date?, fetchedAt: Date, refreshMinutes: Int,
         failed: Bool, now: Date = Date()) {
        self.dataAt = dataAt
        self.fetchedAt = fetchedAt
        self.refreshMinutes = refreshMinutes
        self.failed = failed
        self.now = now
    }

    var referenceDate: Date { dataAt ?? fetchedAt }
    var ageMinutes: Int {
        max(0, Int(now.timeIntervalSince(referenceDate) / 60))
    }
    var isOffline: Bool { failed }
    var isStale: Bool {
        !failed && refreshMinutes > 0 && ageMinutes > 2 * refreshMinutes
    }
    var isDimmed: Bool { isOffline || isStale }
    var label: String? {
        let clock = Self.hhmm(referenceDate)
        if isOffline { return "offline · \(clock)" }
        if isStale { return "stale · \(clock)" }
        return nil
    }

    private static func hhmm(_ date: Date) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "HH:mm"
        return formatter.string(from: date)
    }
}

struct StaleModifier: ViewModifier {
    let state: StaleState?

    func body(content: Content) -> some View {
        content
            .opacity(state?.isDimmed == true ? 0.5 : 1)
            .overlay(alignment: .bottomTrailing) {
                if let label = state?.label {
                    Text(label)
                        .font(NativeStyle.small())
                        .monospacedDigit()
                        .foregroundStyle(.secondary)
                        .padding(.top, 2)
                }
            }
    }
}

extension View {
    func stale(_ state: StaleState?) -> some View {
        modifier(StaleModifier(state: state))
    }
}
