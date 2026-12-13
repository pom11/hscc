import Foundation

// ---------------------------------------------------------------------------
// Shared display metadata for surfaces + sections
// ---------------------------------------------------------------------------
//
// UI-only presentation (name, SF Symbol icon, human section labels) for the
// settings screens. Kept separate from the data model in SharedModels.swift so
// the shared model carries NO UI concerns, while the apps (which render the
// editor) have one set of display facts both settings rows and the generic
// `WidgetSurfaceEditor` reference — no duplicated switch statements. Compiled
// into the iOS app and the macOS app, so the same surface names appear on both.

extension WidgetSurfaceKind {
    // displayName / displayIcon are GENERATED from ios-app/widgets/*.json into
    // WidgetSurfaceLabels.generated.swift. This file keeps only the shared
    // section-label vocabulary, which is not per-widget registration.

    /// The Lock Screen families this surface ships (L2 Gauges, 2026-11-20).
    /// Live Activities have no widget families, so their row omits the line.
    var lockScreenFamilies: String? {
        switch self {
        case .widgetCluster, .widgetKanbanMonitor, .widgetCardsRunning,
             .widgetNeedsMe, .widgetMergeQueue:
            return "Lock Screen: circular · rectangular · inline"
        // systemSmall-only by design (the surface IS one node's card), so it
        // ships no Lock Screen family — the row omits the line, it does not
        // claim a family it never offers.
        case .widgetNode:
            return nil
        case .liveActivityClusterHealth:
            return nil
        case .widgetOrchpad, .widgetOrchpadStats, .widgetOrchpadNextDue,
             .widgetOrchpadNextUp, .widgetOrchpadHealth, .widgetOrchpadBoard, .widgetOrchpadDashboard:
            // systemSmall/Medium/Large at most, no accessory families for
            // any orchpad surface, so the Lock Screen line is omitted
            // exactly like Live Activities.
            return nil
        case .widgetThroughput:
            // systemSmall + systemMedium only (w05-S / w09-M), no accessory
            // families, so the Lock Screen line is omitted exactly like the
            // other home-screen-only surfaces.
            return nil
        case .widgetTemperatures:
            // systemLarge only (BRIEF 3 · L row 2), no accessory families,
            // so the Lock Screen line is omitted like the other
            // home-screen-only surfaces.
            return nil
        }
    }

    /// Human label for a canonical section identifier (\"nodes\" → \"Node metrics\").
    static func displaySectionLabel(_ id: String) -> String {
        switch id {
        case "state": return "State"
        case "topology": return "Topology"
        case "models": return "Models"
        case "board": return "Board work"
        case "nodes": return "Node metrics"
        case "host": return "Host machine"
        case "timing": return "Timing"
        default: return id
        }
    }
}
