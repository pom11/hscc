import Foundation
import SwiftUI

// ===========================================================================
// STYLE BRIDGE — per-unit, for THIS harness only (cluster_widget_check).
//
// NativeStyleKit's text()/track() roles read a stored WidgetStyle's colour
// (NativeStyleKit.swift, t_77c710c6). The `WidgetColor -> Color` getter lives
// in the app's Theme.swift, which this headless harness cannot compile
// (iOS-only), so the bridge is mirrored here — the same bridge
// kanban_monitor_widget_check/ThemeStub.swift already keeps in its OWN stub.
//
// Why it must NOT move into the shared model_decode_check/ThemeStub.swift:
// that shim is compiled by ~12 model-only harnesses (fleet_models_check et
// al.) that do NOT compile SharedStore.swift — the real WidgetColor type.
// An extension of an unknown type is a 'cannot find type WidgetColor'
// compile error, so the shared shim stays a pure UI-token stub (fa6b2446 on
// PR #890 established this after 4f500576 broke fleet-models in CI). The
// bridge belongs to the ONE unit that pairs the shim AND the real
// SharedStore models: this harness.
// ===========================================================================

extension WidgetColor {
    var color: Color {
        Color(red: red, green: green, blue: blue, opacity: alpha)
    }
}
