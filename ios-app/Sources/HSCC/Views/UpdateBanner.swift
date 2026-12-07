import SwiftUI

/// The dismissible update banner at the top of the main screen.
///
/// It only appears when the last successful check found a newer release that
/// has not been dismissed for that exact version. "What's new" opens the
/// published notes page; "Install" opens the release's install URL in Safari
/// (the feed currently points at the Ad Hoc install page, which is also where
/// the `itms-services` manifest lives).
struct UpdateBanner: View {
    @EnvironmentObject private var updates: UpdateChecker
    @Environment(\.openURL) private var openURL
    /// Rendered only inside ConfigView (the Settings root), so it themes with
    /// that screen. If a console-era screen ever adopts it, that screen's own
    /// theming wave decides.
    @Environment(\.appTheme) private var appTheme

    private var tokens: Theme.Tokens { appTheme.tokens }

    var body: some View {
        if let update = updates.bannerUpdate {
            VStack(alignment: .leading, spacing: Theme.Spacing.sm.rawValue) {
                HStack(spacing: Theme.Spacing.sm.rawValue) {
                    Image(systemName: "arrow.down.circle.fill")
                        .foregroundColor(tokens.acc)
                    Text("Update \(update.version) available")
                        .font(.subheadline.weight(.semibold))
                        .foregroundColor(tokens.tx)
                    Spacer(minLength: 0)
                    Button {
                        updates.dismiss(update)
                    } label: {
                        Image(systemName: "xmark")
                            .foregroundColor(tokens.tx2)
                    }
                    .buttonStyle(.borderless)
                    .accessibilityLabel("Dismiss update \(update.version)")
                }

                HStack(spacing: Theme.Spacing.md.rawValue) {
                    Button("What's new") {
                        openURL(update.notesURL)
                    }
                    .buttonStyle(.bordered)

                    Button {
                        openURL(update.installURL)
                    } label: {
                        Text("Install")
                            .frame(minWidth: 72)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(tokens.acc)
                }
            }
            .padding(.vertical, Theme.Spacing.xs.rawValue)
        }
    }
}
