#!/bin/bash
# render_probe_check.sh — the macOS half of the render measurement.
#
# The desktop extension has no views of its own: `project.yml` gives
# `HSCCMacWidgets` the source path `../ios-app/Sources/HSCCWidgets`, so the
# only macOS-specific render question is whether that source set assembles and
# rasterises FROM THIS ROOT with THIS target's file list. The second is how far
# the renderer reaches into the desktop APP's own views — which draw asset
# catalog images (`MenuBarLabel`'s `Image("MenuBarIcon")`) and hang off a
# `DashboardView` that owns a live monitor. Both are measured, not asserted, and
# printed either way.
#
# WHAT IT PROVES: a control rectangle rasterises byte-exactly; the shared
# widget body compiles and renders from the mac root and paints the committed
# theme fixture's own background at every sampled point; a system symbol
# rasterises without a catalog; and no asset-catalog image resolves for a
# swiftc-built CLI — which is the located reason the desktop app's own
# dropdown/menu-bar views are OUT of this pipeline's reach, not merely
# "untested".
#
# WHAT IT DOES NOT PROVE: anything about a bundled, running desktop app — the
# asset that is nil here resolves fine inside the app bundle, where it is
# drawn by a real window server into a real status item.
#
# PNGs go to a scratch dir, never the repo. Set RENDER_PROBE_OUT=<dir> outside
# the repo to keep them.
#
# Usage: macos-app/scripts/render_probe_check.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?)" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

HARNESS=scripts/render_probe_check/main.swift
IOS=../ios-app
MONITOR_FIXTURE=$IOS/scripts/model_decode_check/fixtures/v1_cluster_monitor.json
THEME_FIXTURE=$IOS/scripts/render_probe_check/fixtures/theme-sample.json
for f in "$HARNESS" "$MONITOR_FIXTURE" "$THEME_FIXTURE" \
         $IOS/Sources/HSCC/Views/Theme.swift \
         $IOS/Sources/HSCC/Views/HSCCMark.swift \
         $IOS/Sources/HSCCWidgets/ClusterWidgetViews.swift; do
  [ -f "$f" ] || { echo "error: $f missing" >&2; exit 1; }
done

OUT=${RENDER_PROBE_OUT:-$TMP/renders}
case "$OUT" in /*) ;; *) OUT="$PWD/$OUT" ;; esac
case "$OUT" in
  "$PWD"/*|*"/../ios-app"*|*"/../macos-app"*)
    echo "error: RENDER_PROBE_OUT must be a scratch path outside both apps (got $OUT)" >&2
    exit 1 ;;
esac

rc=0
report() {  # report <label> <grep-output> — non-empty output is a failure
  if [ -n "${2:-}" ]; then
    echo "FAIL: $1"; echo "$2" | sed 's/^/    /'; rc=1
  else
    echo "  ok: $1"
  fi
}

echo "structural proofs"

# The whole macOS leg means something only because the desktop extension IS the
# iOS widget sources. If that path ever moves, this leg reddens before the
# render leg can report a desktop render that no desktop build contains.
report "the desktop widget target builds the iOS widget sources" \
  "$(grep -n 'path: ../ios-app/Sources/HSCCWidgets' project.yml >/dev/null 2>&1 || echo \
      'no HSCCMacWidgets source path to ../ios-app/Sources/HSCCWidgets in project.yml')"
# Anti-mirror: the harness declares none of the subject's types.
report "the harness re-declares no subject type" \
  "$(grep -nE '^(struct|enum|class|extension) +(WidgetStyle|WidgetColor|ClusterEntry|Cluster[A-Z]|FleetProjection|MonitorResponse|Small[A-Z]|Fleet[A-Z]|MenuBar[A-Z]|Dashboard[A-Z])' \
      "$HARNESS" || true)"
# The dropdown's alert chips age against the snapshot's own data clock
# (t_c7100c8d): a zero-arg `ageLabel()` reads the machine's clock from
# inside a shipped view, which no fixture-fed render can reach, and prints
# a chip that drifts with the render day. The default argument is for
# callers with genuinely no data clock — this pane is not one of them.
report "the dropdown draws no wall-clock age chip" \
  "$(grep -nE 'ageLabel\(\)' Sources/HSCCMac/DashboardView.swift \
      Sources/HSCCMac/DashboardDetailSections.swift || true)"

echo ""
echo "compiling the shared widget body + theme from the macOS app root..."

if ! xcrun --sdk "$SDK" swiftc -o "$TMP/render_probe_check" \
     "$IOS/Sources/HSCC/Views/Theme.swift" \
     "$IOS/Sources/HSCC/Views/HSCCMark.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterWidgetViews.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterWidgetMetrics.swift" \
     "$IOS/Sources/HSCCWidgets/NativeStyleKit.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterWidget.swift" \
     "$IOS/Sources/HSCCWidgets/ClusterSmallGrid.swift" \
     "$IOS/Sources/HSCCWidgets/CLIMonitorTableReading.swift" \
     "$IOS/Sources/Shared/ClusterMonitorViewModel.swift" \
     "$IOS/Sources/Shared/ClusterMonitorTables.swift" \
     "$IOS/Sources/Shared/ClusterNodeTally.swift" \
     "$IOS/Sources/Shared/ClusterHistorySeries.swift" \
     "$IOS/Sources/Shared/ClusterLockScreen.swift" \
     "$IOS/Sources/Shared/NeedsMeReading.swift" \
     "$IOS/Sources/Shared/MergeQueueReading.swift" \
     "$IOS/Sources/Shared/SharedModels.swift" \
     "$IOS/Sources/Shared/SharedStore.swift" \
     "$IOS/Sources/Shared/WidgetSurfaceKind.generated.swift" \
     "$IOS/Sources/Shared/WidgetDataClient.swift" \
     "$HARNESS" 2>"$TMP/compile.err"; then
  echo "FAIL: the desktop assembly of the widget body + theme did not compile" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi
if [ -s "$TMP/compile.err" ]; then
  echo "FAIL: the desktop render harness compiled with diagnostics:" >&2
  sed 's/^/    /' "$TMP/compile.err" >&2
  exit 1
fi

mkdir -p "$OUT" || { echo "error: cannot create $OUT" >&2; exit 1; }
echo "renders -> $OUT"
echo ""

"$TMP/render_probe_check" "$PWD/$MONITOR_FIXTURE" "$PWD/$THEME_FIXTURE" "$OUT"
verdict=$?

# An executed PASS does not overwrite a structural FAIL's rc (the same
# false-green shape the iOS gate documents).
if [ "$rc" -ne 0 ]; then
  echo "MAC RENDER PROBE FAILED — a structural leg above reported a FAIL" >&2
  verdict=1
fi
if [ "$verdict" -ne 0 ]; then
  echo "MAC RENDER PROBE FAILED — see the assertion list above" >&2
fi
exit "$verdict"
