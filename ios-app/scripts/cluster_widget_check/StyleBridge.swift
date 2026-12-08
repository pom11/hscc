import SwiftUI

// The widgetStyle environment bridge for NativeStyleKit's NativeHeader, compiled
// by scripts/cluster_widget_check.sh only. It cannot live in
// scripts/model_decode_check/ThemeStub.swift (that shim is shared by ~12
// model-only harnesses that do NOT compile SharedStore.swift — the extensions
// below reference the real SharedStore models, so in the shared shim they are
// 'cannot find WidgetColor' everywhere else) and not in main.swift either
// (declarations in a main file are not referenceable from other files).
// This unit is the only one that pairs the kit with the real SharedStore.swift.
// The widgetStyle environment bridge for NativeStyleKit's NativeHeader. It
// lives HERE, not in scripts/model_decode_check/ThemeStub.swift: that shim is
// shared by ~12 model-only harnesses (fleet_models_check et al.) that do NOT
// compile SharedStore.swift — a bridge there is 'cannot find WidgetColor' in
// every one of them. This file's compile unit is the only one that pairs the
// kit with the real SharedStore models, so the extensions bind here.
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
