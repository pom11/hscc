import Foundation
import SwiftUI

// ===========================================================================
// THEME STUB (non-model, build-only)
//
// This is the ONLY thing in the checker that is not a real model source. The
// app's Theme.swift is iOS-only, but SharedModels.swift references
// Theme.Semantic.* in the `color` computed properties of ClusterState and
// TopologyNode.NodeState. Those colors are never rendered in a headless decode
// CLI, so we satisfy the dependency with a minimal enum.
//
// Theme is a UI design token, NOT an API response model — providing it here
// does not redeclare any model. Every actual model struct lives in the real
// source files compiled in by model_decode_check.sh:
//   Sources/HSCC/Models.swift
//   Sources/Shared/SharedModels.swift
//   Sources/HSCC/APIError.swift
//
// Values mirror the real black/orange dark-only palette (operator request
// 2026-11-18) so a stub-using check can never drift to the retired light theme.
// Every token is declared, not just the four the current call sites use, so
// adding a token to a shared model does not break these harnesses.
// ===========================================================================
private func hsccThemeColor(_ value: UInt32) -> Color {
    Color(red: Double((value >> 16) & 0xFF) / 255.0,
          green: Double((value >> 8) & 0xFF) / 255.0,
          blue: Double(value & 0xFF) / 255.0)
}

enum Theme {
    enum Palette {
        static let graphite = hsccThemeColor(0x000000)
        static let raised = hsccThemeColor(0x111111)
        static let elevated = hsccThemeColor(0x1C1C1E)
        static let accent = hsccThemeColor(0xFF5722)
        static let accentInk = hsccThemeColor(0x000000)
        static let white = hsccThemeColor(0xFFFFFF)
        static let mist = hsccThemeColor(0x9A9A9A)
        static let signal = hsccThemeColor(0x4ADE80)
        static let thermal = hsccThemeColor(0xFFC857)
        static let halt = hsccThemeColor(0xFF6B6B)
        static let hairline = hsccThemeColor(0x2A2A2A)
    }

    enum Semantic {
        static var surface: Color { Palette.graphite }
        static var surfaceRaised: Color { Palette.raised }
        static var surfaceElevated: Color { Palette.elevated }
        static var onSurface: Color { Palette.white }
        static var onSurfaceMuted: Color { Palette.mist }
        static var ok: Color { Palette.signal }
        static var warn: Color { Palette.thermal }
        static var bad: Color { Palette.halt }
        static var neutral: Color { Palette.mist }
        static var accent: Color { Palette.accent }
        static var onAccent: Color { Palette.accentInk }
        static func tintOverlay(_ base: Color) -> Color { base.opacity(0.16) }
    }
}

// The stub-side `WidgetStyle` SwiftUI bridge + `widgetStyle` environment key.
// `WidgetStyle`/`WidgetColor` themselves are the real Codable models in
// Shared/SharedStore.swift (same single-module swiftc invocation), NOT
// redeclared here — a second declaration broke the cluster_widget_check
// compile as an ambiguous lookup. NativeStyleKit is compiled into the stub-fed
// harnesses and its NativeHeader reads `@Environment(\.widgetStyle)`, so every
// stub that stands in for Theme.swift must carry this bridge or the harness
// compile dies on the environment lookup. Only what NativeHeader reads is
// bridged here — scripts/kanban_monitor_widget_check/ThemeStub.swift owns the
// fuller mirror, and a new role read by a kit-level view must be bridged in
// BOTH stubs.
extension WidgetColor {
    var color: Color { Color(red: red, green: green, blue: blue, opacity: alpha) }
}

extension WidgetStyle {
    var accentColor: Color { accent.color }
    var secondaryTextColor: Color { secondaryText.color }
}

private struct WidgetStyleEnvironmentKey: EnvironmentKey {
    static let defaultValue = WidgetStyle()
}

extension EnvironmentValues {
    var widgetStyle: WidgetStyle {
        get { self[WidgetStyleEnvironmentKey.self] }
        set { self[WidgetStyleEnvironmentKey.self] = newValue }
    }
}

extension View {
    func widgetStyle(_ style: WidgetStyle) -> some View { environment(\.widgetStyle, style) }
}
