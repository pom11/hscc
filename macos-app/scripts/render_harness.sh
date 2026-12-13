#!/bin/bash
# render_harness.sh — batch-render the macOS tree: every shipped desktop
# widget surface x size x theme, PLUS the menu-bar popover x theme, to
# <OUT>/macos/<theme>/.
#
# The widget sources are the iOS tree's (project.yml gives HSCCMacWidgets the
# path ../ios-app/Sources/HSCCWidgets), so the shared harness body is
# compiled from there; the popover leg is this app's own DashboardView, fed
# from fixtures via the harness-only DashboardMonitor(fixedSnapshot:) and
# given an injected header glyph (asset-catalog images do not resolve in a
# swiftc-built CLI — render_probe_check measured it).
#
# No simulator, no install, no network. $OUT is REQUIRED and must live
# outside both app trees.
#
# Usage: bash macos-app/scripts/render_harness.sh <out-dir> [fixtures-dir]
#   fixtures-dir defaults to the iOS tree's committed generic set.
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SELF_DIR/.." || exit 1

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?)" >&2; exit 1; }

if [ "$#" -lt 1 ] || [ -z "$1" ]; then
  echo "usage: render_harness.sh <out-dir> [fixtures-dir]" >&2
  exit 2
fi
OUT="$1"
case "$OUT" in /*) ;; *) OUT="$PWD/$OUT" ;; esac
case "$OUT" in
  "$PWD"/*|*"/ios-app/"*|*"../ios-app"*)
    echo "error: OUT must be outside both app trees (got $OUT)" >&2; exit 1 ;;
esac

IOS=../ios-app
FIX="${2:-$PWD/$IOS/scripts/render_harness/fixtures}"
case "$FIX" in /*) ;; *) FIX="$PWD/$FIX" ;; esac
[ -d "$FIX" ] || { echo "error: fixtures dir not found: $FIX" >&2; exit 1; }
for f in monitor.json history.json running_cards.json kanban_blocked.json alerts.json \
         merge_queue.json mobile_summary.json autoscale.json \
         projects.json status.json; do
  [ -f "$FIX/$f" ] || { echo "error: fixture missing: $FIX/$f" >&2; exit 1; }
done

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

if ! xcrun --sdk "$SDK" swiftc -o "$TMP/render_harness" \
     "$IOS/Sources/HSCC/Views/Theme.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterWidgetViews.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterWidgetMetrics.swift" \
     "$IOS/Sources/HSCCWidgets/NativeStyleKit.swift" \
     "$IOS/Sources/HSCC/Views/HSCCMark.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterWidget.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterSmallGrid.swift" \
     "$IOS/Sources/HSCCWidgets/CLIMonitorTableReading.swift" \
     "$IOS/Sources/HSCCWidgets/CardsRunningWidget.swift" \
     "$IOS/Sources/HSCCWidgets/KanbanMonitorWidget.swift" \
     "$IOS/Sources/HSCCWidgets/NeedsMeWidget.swift" \
     "$IOS/Sources/HSCCWidgets/MergeQueueWidget.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadWidget.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadStatsWidget.swift" \
     "$IOS/Sources/HSCCWidgets/NodeWidget.swift" \
     "$IOS/Sources/HSCCWidgets/NodeReading.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadNextDueWidget.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadNextUpWidget.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadHealthWidget.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadBoardWidget.swift" \
     "$IOS/Sources/HSCCWidgets/OrchpadDashboardWidget.swift" \
     "$IOS/Sources/HSCCWidgets/ThroughputWidget.swift" \
     "$IOS/Sources/HSCCWidgets/ThroughputReading.swift" \
     "$IOS/Sources/HSCCWidgets/TemperaturesWidget.swift" \
     "$IOS/Sources/HSCCWidgets/TemperaturesReading.swift" \
     "$IOS/Sources/Shared/ClusterMonitorViewModel.swift" \
     "$IOS/Sources/Shared/ClusterMonitorTables.swift" \
     "$IOS/Sources/Shared/ClusterNodeTally.swift" \
     "$IOS/Sources/Shared/ClusterHistorySeries.swift" \
     "$IOS/Sources/Shared/ClusterLockScreen.swift" \
     "$IOS/Sources/Shared/NeedsMeReading.swift" \
     "$IOS/Sources/Shared/MergeQueueReading.swift" \
     "$IOS/Sources/Shared/OrchpadReading.swift" \
     "$IOS/Sources/Shared/OrchpadStats.swift" \
     "$IOS/Sources/Shared/OrchpadNextDue.swift" \
     "$IOS/Sources/Shared/OrchpadNextUp.swift" \
     "$IOS/Sources/Shared/OrchpadHealth.swift" \
     "$IOS/Sources/Shared/OrchpadBoard.swift" \
     "$IOS/Sources/Shared/OrchpadDashboard.swift" \
     "$IOS/Sources/Shared/CardsRunningProjection.swift" \
     "$IOS/Sources/Shared/ClusterGraphReading.swift" \
     "$IOS/Sources/HSCCWidgets/GraphWidgetViews.swift" \
     "$IOS/Sources/HSCCWidgets/GraphWidgetMetrics.swift" \
     "$IOS/Sources/Shared/SharedModels.swift" \
     "$IOS/Sources/Shared/SharedStore.swift" \
     "$IOS/Sources/Shared/WidgetSurfaceKind.generated.swift" \
     "$IOS/Sources/Shared/WidgetDataClient.swift" \
     "$IOS/scripts/render_harness/harness.swift" \
     ../ios-app/Sources/HSCC/SettingsStore.swift \
     ../ios-app/Sources/HSCC/KeychainStore.swift \
     ../ios-app/Sources/HSCC/StateCache.swift \
     ../ios-app/Sources/HSCCWidgets/GraphWidgetEntry.swift \
     ../ios-app/Sources/HSCCWidgets/WidgetRendering.swift \
     ../ios-app/Sources/HSCCWidgets/BoardStatusReading.swift \
     ../ios-app/Sources/HSCCWidgets/ClusterSmallGridView.swift \
     Sources/HSCCMac/DashboardFleetReading.swift \
     Sources/HSCCMac/DashboardPopoverReading.swift \
     Sources/HSCCMac/PopoverNodeTile.swift \
     Sources/HSCCMac/DashboardDetailSections.swift \
     Sources/HSCCMac/DashboardFleetSection.swift \
     Sources/HSCCMac/DashboardGraphsView.swift \
     Sources/HSCCMac/DashboardMonitor.swift \
     Sources/HSCCMac/DashboardView.swift \
     Sources/HSCCMac/MacPreferences.swift \
     Sources/HSCCMac/SparkleUpdater.swift \
     scripts/render_harness/popover.swift \
     scripts/render_harness/main.swift 2>"$TMP/compile.err"; then
  echo "FAIL: the macOS render harness did not compile" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi
if [ -s "$TMP/compile.err" ]; then
  echo "FAIL: the macOS render harness compiled with diagnostics:" >&2
  sed 's/^/    /' "$TMP/compile.err" >&2
  exit 1
fi

mkdir -p "$OUT/macos" || { echo "error: cannot create $OUT/macos" >&2; exit 1; }
"$TMP/render_harness" "$FIX" "$OUT" "$PWD/$IOS/widgets"
exit $?
