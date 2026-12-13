#!/bin/bash
# render_harness.sh — batch-render every shipped widget surface of this
# tree, BOTH platforms, every shipped size and every theme:
#   <OUT>/ios/<theme>/<widget>-<size>.png    (3 sizes: 158 / 338x158 / 338x354)
#   <OUT>/macos/<theme>/<widget>-<size>.png  (4 sizes: 170 / 364x170 /
#                                             364x382 / 768x382)
# Which (kind, size) slots are SHIPPED is read at runtime from the registry
# manifests (widgets/*.json coverage arrays) — a slot the kind does not
# ship prints an n/a line and gets NO frame. Before this fix the script
# rendered only the ios arm, so the macos geometry (including the XL-only
# orchpad dashboard's one real 768x382 frame) was never drawn by the gate,
# and the unshipped ios slugs of the single-family kinds drew clipped
# defensive bodies that counted as passes (t_fd6323de).
#
# The scaled-up sibling of render_probe_check.sh: the probe measured THAT a
# swiftc-built CLI can raster a themed widget; this harness draws ALL
# shipped frames of both arms, deterministically, from the committed generic
# fixtures
# (node-a..node-d, "Sample task", board-1..3 — never the operator's real
# numbers, and never zeros). No simulator, no install, no network.
#
# $OUT is a REQUIRED argument and must live outside this repo — a render
# harness that wrote into the tree it ships from is the same class of bug as
# a probe whose symlink lands inside the project.
#
# Usage: bash ios-app/scripts/render_harness.sh <out-dir> [fixtures-dir]
#   fixtures-dir defaults to scripts/render_harness/fixtures (the committed
#   generic set); pass a second dir to render an off-repo fixture set
#   (real mockup numbers stay off-repo, passed here by PATH).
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
  "$PWD"/*)
    echo "error: OUT must be outside the repo (got $OUT)" >&2; exit 1 ;;
esac

FIX="${2:-$PWD/scripts/render_harness/fixtures}"
case "$FIX" in /*) ;; *) FIX="$PWD/$FIX" ;; esac
[ -d "$FIX" ] || { echo "error: fixtures dir not found: $FIX" >&2; exit 1; }
for f in monitor.json history.json running_cards.json kanban_blocked.json alerts.json \
         merge_queue.json mobile_summary.json orchpad.json orchpad_stats.json \
         orchpad_next_due.json orchpad_next_up.json orchpad_health.json \
         orchpad_next_due.json orchpad_next_up.json \
         orchpad_dashboard.json \
         throughput_history.json \
         temperatures_history.json orchpad_board.json orchpad_board_nolabel.json; do
  [ -f "$FIX/$f" ] || { echo "error: fixture missing: $FIX/$f" >&2; exit 1; }
done

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

if ! xcrun --sdk "$SDK" swiftc -o "$TMP/render_harness" \
     Sources/HSCC/Views/Theme.swift \
     Sources/HSCC/Views/HSCCMark.swift \
     Sources/HSCCWidgets/ClusterWidgetViews.swift \
     Sources/HSCCWidgets/ClusterWidgetMetrics.swift \
     Sources/HSCCWidgets/NativeStyleKit.swift \
     Sources/HSCCWidgets/ClusterWidget.swift \
     Sources/HSCCWidgets/ClusterSmallGrid.swift \
     Sources/HSCCWidgets/CLIMonitorTableReading.swift \
     Sources/HSCCWidgets/CardsRunningWidget.swift \
     Sources/HSCCWidgets/KanbanMonitorWidget.swift \
     Sources/HSCCWidgets/NeedsMeWidget.swift \
     Sources/HSCCWidgets/MergeQueueWidget.swift \
     Sources/HSCCWidgets/OrchpadWidget.swift \
     Sources/HSCCWidgets/OrchpadStatsWidget.swift \
     Sources/HSCCWidgets/NodeWidget.swift \
     Sources/HSCCWidgets/NodeReading.swift \
     Sources/HSCCWidgets/OrchpadNextDueWidget.swift \
     Sources/HSCCWidgets/OrchpadNextUpWidget.swift \
     Sources/HSCCWidgets/OrchpadHealthWidget.swift \
     Sources/HSCCWidgets/OrchpadBoardWidget.swift \
     Sources/HSCCWidgets/OrchpadDashboardWidget.swift \
     Sources/HSCCWidgets/ThroughputWidget.swift \
     Sources/HSCCWidgets/ThroughputReading.swift \
     Sources/HSCCWidgets/TemperaturesWidget.swift \
     Sources/HSCCWidgets/TemperaturesReading.swift \
     Sources/Shared/ClusterMonitorViewModel.swift \
     Sources/Shared/ClusterMonitorTables.swift \
     Sources/Shared/ClusterNodeTally.swift \
     Sources/Shared/ClusterHistorySeries.swift \
     Sources/Shared/ClusterLockScreen.swift \
     Sources/Shared/NeedsMeReading.swift \
     Sources/Shared/MergeQueueReading.swift \
     Sources/Shared/OrchpadReading.swift \
     Sources/Shared/OrchpadStats.swift \
     Sources/Shared/OrchpadNextDue.swift \
     Sources/Shared/OrchpadNextUp.swift \
     Sources/Shared/OrchpadHealth.swift \
     Sources/Shared/OrchpadBoard.swift \
     Sources/Shared/OrchpadDashboard.swift \
     Sources/Shared/CardsRunningProjection.swift \
     Sources/Shared/SharedModels.swift \
     Sources/Shared/SharedStore.swift \
     Sources/Shared/WidgetSurfaceKind.generated.swift \
     Sources/Shared/WidgetDataClient.swift \
     scripts/render_harness/harness.swift \
     scripts/render_harness/main.swift 2>"$TMP/compile.err"; then
  echo "FAIL: the render harness did not compile" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi
if [ -s "$TMP/compile.err" ]; then
  echo "FAIL: the render harness compiled with diagnostics:" >&2
  sed 's/^/    /' "$TMP/compile.err" >&2
  exit 1
fi

WIDGETS="$PWD/widgets"
mkdir -p "$OUT/ios" "$OUT/macos" || { echo "error: cannot create $OUT/{ios,macos}" >&2; exit 1; }
# Both platform arms, one process each (one clock pin per process, derived
# from the same fixtures — the two arms disagree about geometry, never
# about time). rc is collected, not short-circuited: a run must show BOTH
# verdicts, not stop at the first.
rc=0
for P in ios macos; do
  echo "== render harness: platform $P"
  "$TMP/render_harness" "$P" "$FIX" "$OUT" "$WIDGETS" || rc=1
done
exit $rc
