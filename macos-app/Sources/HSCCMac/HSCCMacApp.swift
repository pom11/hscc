import AppKit
import SwiftUI

/// Menu-bar-only entry point. LSUIElement in Info.plist removes the Dock icon;
/// the delegate repeats it as an activation-policy nudge so a Debug launch is
/// never a regular Dock app either.
final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }
}

@main
@MainActor
struct HSCCMacApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    /// apps 1.5.2 moved macOS onto a team-prefixed App Group, so the facts a
    /// 1.5.1 build left behind (in the old container, or in `.standard` where
    /// its own fallback put them) have to be re-saved into the new group
    /// BEFORE any store below reads it. Declared first, and not a @StateObject,
    /// on purpose: an `@StateObject`'s object is built the first time `body`
    /// reads it, which is necessarily after this struct's init has finished —
    /// so a plain let at the top of the list runs the import before any store
    /// can look. `runAtLaunch` NSLogs what it copied, so an operator's Console
    /// carries the evidence instead of a plist nobody can find.
    private let legacyFacts = LegacyFactsMigration.runAtLaunch()
    @StateObject private var settings = SettingsStore()
    @StateObject private var preferences = MacPreferences()
    @StateObject private var dashboard = DashboardMonitor()
    /// The shared widget/Live Activity registry and Appearance store. Same
    /// App Group blob the widget extension reads; writes reload timelines.
    @StateObject private var widgetSettings = WidgetSettingsStore()
    /// Sparkle 2 (t_2a1e5913): daily automatic checks by default, the menu
    /// item/Settings check, and the "update available" badge in the dropdown.
    @StateObject private var updates = SparkleUpdater()
    /// The theme selection, through the SAME mechanism iOS uses (t_ba13dcad),
    /// not a second copy of it. t_2afea412 gave this host its own app-root
    /// `@State` plus an injected setter because that was the iOS pattern of
    /// the day; iOS has one now, and an observed object is exactly what a
    /// second host also wants — the Appearance picker's write publishes to
    /// both apps' readers, and a host with no setter cannot forget to pair a
    /// second call.
    @StateObject private var themeState = AppThemeState.shared

    var body: some Scene {
        MenuBarExtra {
            DashboardView(dashboard: dashboard)
                .environmentObject(settings)
                .environmentObject(preferences)
                .environmentObject(updates)
        } label: {
            MenuBarLabel(dashboard: dashboard, preferences: preferences)
        }
        .menuBarExtraStyle(.window)

        Settings {
            MacSettingsView()
                .environmentObject(settings)
                .environmentObject(preferences)
                .environmentObject(widgetSettings)
                .environmentObject(dashboard)
                .environmentObject(updates)
                // The shared Appearance editor is themed (wave B): it reads the
                // injected appTheme. Without this injection the Settings window
                // would render the shipped default forever (the key's default
                // value), i.e. a dark fallback. The value and the window scheme
                // are both derived from the one observable, so the picker
                // re-themes this scene the moment its write publishes.
                .environment(\.appTheme, themeState.theme)
                .preferredColorScheme(themeState.theme.preferredColorScheme)
        }
    }
}
