#!/bin/bash
# render_probe_check.sh — measure whether SwiftUI's ImageRenderer can write a
# themed PNG of one REAL widget view, from a swiftc-built CLI. No simulator, no
# install, no network, no Xcode project.
#
# WHY A PROBE AND NOT A GATE OF RECORD. Every other script in this tree proves a
# widget's DATA and stops at the compile (`build_check.sh`); none has ever drawn
# a pixel. The widgets+themes render pipeline (A3) cannot be designed until
# someone has measured whether an off-screen renderer answers at all — on a dev
# mac and on a CI runner — so this script renders one committed, shipped widget
# body (`SmallClusterWidget`) at two sizes and two themes, and reports what came
# out. Its output is a measurement: the PNG paths, their byte sizes and the
# pixel dimensions, printed every run.
#
# WHAT IT PROVES, by requirement:
#   * a flat control rectangle rasterises, and its centre pixel is the exact
#     colour asked for — so a later failure names the app view, not the host;
#   * the real `MonitorResponse` → `FleetProjection` → `ClusterEntry` chain
#     feeds a real widget body, from the committed scrubbed fixture;
#   * a `WidgetStyle` decoded from a committed theme fixture survives decoding
#     field by field (the decoder falls back silently, so the fields are
#     asserted, not assumed);
#   * the themed render's PNG is exactly the requested point size at the
#     requested scale, is not a blank frame, and paints the fixture's own
#     background at every sampled background point;
#   * the SAME pixel differs between the default-theme render and the themed
#     one, so "themed" is a measured delta and never an assumption;
#   * a second size at a second scale is its own pixel size, so "at a given
#     size" is not one lucky frame.
#
# WHAT IT DOES NOT PROVE: nothing about layout being CORRECT (no assertion
# compares glyph positions), nothing about a device or a real widget container,
# and nothing about a CI runner, which has not been measured here — but a host
# that cannot raster fails the flat control rectangle FIRST and prints
# `DEFERRED` with 0 PNGs and no `PASSED` banner, so such a host reports itself
# instead of reporting a render pass. A DEFERRED run is a host report, never a
# green render.
#
# PNGs go to a scratch dir and are never committed: by default a temp dir
# removed on exit; set RENDER_PROBE_OUT=<dir> outside the repo to keep them.
#
# Usage: ios-app/scripts/render_probe_check.sh
set -uo pipefail
# Resolved BEFORE the cd: `${BASH_SOURCE[0]}` is relative to the CALLER's cwd, so
# `ios-app/scripts/<name>.sh` — the CI invocation, from the repo root — stops
# existing the moment this script moves. Measured: the leg below printed `ok`
# over a grep "No such file or directory", which is a guard that quietly became
# prose.
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?)" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

HARNESS=scripts/render_probe_check/main.swift
THEME_FIXTURE=scripts/render_probe_check/fixtures/theme-sample.json
MONITOR_FIXTURE=scripts/model_decode_check/fixtures/v1_cluster_monitor.json
THEME=Sources/HSCC/Views/Theme.swift
VIEWS=Sources/HSCCWidgets/ClusterWidgetViews.swift
METRICS=Sources/HSCCWidgets/ClusterWidgetMetrics.swift
for f in "$HARNESS" "$THEME_FIXTURE" "$MONITOR_FIXTURE" "$THEME" "$VIEWS" "$METRICS"; do
  [ -f "$f" ] || { echo "error: $f missing" >&2; exit 1; }
done

# The PNG dir. A render harness that wrote into the tree it audits would be the
# same class of bug as a probe whose symlink lands inside the project, so a path
# under the repo is refused rather than trusted to the operator.
OUT=${RENDER_PROBE_OUT:-$TMP/renders}
case "$OUT" in /*) ;; *) OUT="$PWD/$OUT" ;; esac
case "$OUT" in
  "$PWD"/*)
    echo "error: RENDER_PROBE_OUT must be outside the repo (got $OUT)" >&2; exit 1 ;;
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

# The theme is the subject of this probe, so the theme SOURCE is compiled, not
# the stand-in the decode gates use. Self-anchored: the stub's own path may not
# appear anywhere in this file, comment included, which is why this comment
# cannot name it either.
report "no stub-path appears in this script" \
  "$( { [ -f "$SELF" ] || echo "the gate could not find its own source at $SELF"; \
        grep -n 'model_decode_check/[A-Za-z]*\.swift' "$SELF"; } 2>/dev/null || true)"
# The compiled theme must be the real one AND must define the environment bridge
# the widget body reads.
fail_absent() {  # fail_absent <label> <file> <fixed-string>
  if grep -qF -- "$3" "$2"; then
    echo "  ok: $1"
  else
    echo "FAIL: $1 (no match for the expected string in $2)"; rc=1
  fi
}
fail_absent "the compiled theme owns the widgetStyle environment bridge" "$THEME" \
  'var widgetStyle: WidgetStyle'
fail_absent "the compiled theme owns the chrome the harness applies" "$THEME" \
  'func widgetSurfaceChrome'
fail_absent "the subject is a shipped widget body" "$VIEWS" 'struct SmallClusterWidget: View'
# Anti-mirror: the harness declares none of the subject's types.
report "the harness re-declares no subject type" \
  "$(grep -nE '^(struct|enum|class|extension) +(WidgetStyle|WidgetColor|ClusterEntry|Cluster[A-Z]|FleetProjection|MonitorResponse|Small[A-Z]|Fleet[A-Z])' \
      "$HARNESS" || true)"
# The fixtures are scrubbed: no private address, home path or token path.
report "fixtures carry no private address/path/token" \
  "$(grep -nE '100\.(6[4-9]|[7-9][0-9]|1[0-2][0-9])\.|192\.168\.|10\.[0-9]+\.[0-9]+\.|/Users/|/home/[a-z]|\.hscc|Bearer ' \
      "$MONITOR_FIXTURE" "$THEME_FIXTURE" || true)"

echo ""
echo "compiling the real widget body + the real theme for a headless render..."

if ! xcrun --sdk "$SDK" swiftc -o "$TMP/render_probe_check" \
     "$THEME" \
     Sources/HSCC/Views/HSCCMark.swift \
     "$VIEWS" \
     "$METRICS" \
     Sources/HSCCWidgets/NativeStyleKit.swift \
     Sources/HSCCWidgets/ClusterWidget.swift \
     Sources/HSCCWidgets/ClusterSmallGrid.swift \
     Sources/HSCCWidgets/CLIMonitorTableReading.swift \
     Sources/Shared/ClusterMonitorViewModel.swift \
     Sources/Shared/ClusterMonitorTables.swift \
     Sources/Shared/ClusterNodeTally.swift \
     Sources/Shared/ClusterHistorySeries.swift \
     Sources/Shared/ClusterLockScreen.swift \
     Sources/Shared/NeedsMeReading.swift \
     Sources/Shared/MergeQueueReading.swift \
     Sources/Shared/SharedModels.swift \
     Sources/Shared/SharedStore.swift \
     Sources/Shared/WidgetSurfaceKind.generated.swift \
     Sources/Shared/WidgetDataClient.swift \
     "$HARNESS" 2>"$TMP/compile.err"; then
  echo "FAIL: the widget body + theme + harness did not compile" >&2
  cat "$TMP/compile.err" >&2
  exit 1
fi
if [ -s "$TMP/compile.err" ]; then
  echo "FAIL: the render harness compiled with diagnostics:" >&2
  sed 's/^/    /' "$TMP/compile.err" >&2
  exit 1
fi

mkdir -p "$OUT" || { echo "error: cannot create $OUT" >&2; exit 1; }
echo "renders -> $OUT"
echo ""

"$TMP/render_probe_check" "$PWD/$MONITOR_FIXTURE" "$PWD/$THEME_FIXTURE" "$OUT"
verdict=$?

# The structural legs above carry their own rc, and an executed PASS must not
# overwrite it: a gate whose grep leg FAILs and whose render leg PASSES used to
# exit 0 here, which is the runner-returns-green-on-failure shape this repo's
# own probe harness exists to catch.
if [ "$rc" -ne 0 ]; then
  echo "RENDER PROBE FAILED — a structural leg above reported a FAIL" >&2
  verdict=1
fi
if [ "$verdict" -ne 0 ]; then
  echo "RENDER PROBE FAILED — see the assertion list above" >&2
fi
exit "$verdict"
