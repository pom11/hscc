#!/bin/bash
# cluster_widget_check.sh — prove what the Cluster C1 widget shows, by
# EXECUTING the committed projection + text model.
#
# The 2026-11-20 operator pick is C1 Health line:
#   small  — one state word ("All up" / "3/4 up" / "Down"), tok/s, hottest temp;
#   medium — the tally column + one util-meter row per node;
#   large  — now tok/s, the 2 h total-throughput area chart, the node table
#            (util, temp, power, tok/s) and the models/daemon footer.
#
# The large tile pays for GET /v1/cluster/history (gen_tps engine rows) and
# GET /v1/daemon/host; every other family pays for the monitor read alone.
# No network, simulator or device: the macOS harness compiles the real sources
# against the committed fixture.
#
# Usage: ios-app/scripts/cluster_widget_check.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export DEVELOPER_DIR="${DEVELOPER_DIR:-/Applications/Xcode.app/Contents/Developer}"
SDK=$(xcrun --sdk macosx --show-sdk-path 2>/dev/null) || {
  echo "error: no macOS SDK (is Xcode installed?) " >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

SUBJECT=Sources/HSCCWidgets/ClusterWidget.swift
VIEWS=Sources/HSCCWidgets/ClusterWidgetViews.swift
KIT=Sources/HSCCWidgets/NativeStyleKit.swift
METRICS=Sources/HSCCWidgets/ClusterWidgetMetrics.swift
MODEL=Sources/Shared/ClusterMonitorViewModel.swift
TALLY=Sources/Shared/ClusterNodeTally.swift
GRID=Sources/HSCCWidgets/ClusterSmallGrid.swift
HIST=Sources/Shared/ClusterHistorySeries.swift
STORE=Sources/Shared/SharedStore.swift
LOCK=Sources/Shared/ClusterLockScreen.swift
NEEDS=Sources/Shared/NeedsMeReading.swift
MERGE=Sources/Shared/MergeQueueReading.swift
READING=Sources/HSCCWidgets/CLIMonitorTableReading.swift
for f in "$SUBJECT" "$VIEWS" "$KIT" "$METRICS" "$MODEL" "$TALLY" "$GRID" "$HIST" \
         "$STORE" "$LOCK" "$NEEDS" "$MERGE" "$READING" \
         Sources/Shared/ClusterMonitorTables.swift \
         scripts/cluster_widget_check/StyleBridge.swift \
         scripts/cluster_widget_check/main.swift; do
  [ -f "$f" ] || { echo "error: $f missing" >&2; exit 1; }
done

rc=0
report() {  # report <label> <grep-output> — non-empty output is a failure
  if [ -n "${2:-}" ]; then
    echo "FAIL: $1"; echo "$2" | sed 's/^/    /'; rc=1
  else
    echo "  ok: $1"
  fi
}
fail_when_absent() {  # fail_when_absent <label> <file> <pattern>
  if grep -qF -- "$3" "$2" 2>/dev/null; then
    echo "  ok: $1"
  else
    echo "FAIL: $1  (no '$3' in $2)"; rc=1
  fi
}

echo "structural proofs on the Cluster C1 file set"

report "no /v1/ route literal in the widget file set (reads go through the client)" \
  "$(grep -n '"/v1/' "$SUBJECT" "$VIEWS" "$METRICS")"

reads=$(grep -c 'WidgetData.read(' "$SUBJECT")
report "3 WidgetData.read sites (monitor + gated history + gated daemon), got $reads" \
  "$([ "$reads" -eq 3 ] || echo x)"
fail_when_absent "the row read is cluster/monitor" "$SUBJECT" '$0.clusterMonitor()'
fail_when_absent "the large tile's chart read is cluster/history" "$SUBJECT" '$0.clusterHistory(window: "6h"'
fail_when_absent "the large tile's footer read is daemon/host" "$SUBJECT" '$0.daemonHost()'
fail_when_absent "the history read is family-gated" "$SUBJECT" \
  'Self.optionalHistory(client: client, enabled: wantsHistory)'
fail_when_absent "the daemon read is family-gated" "$SUBJECT" \
  'Self.optionalDaemonHost(client: client, enabled: wantsHistory)'
skips=$(grep -c 'guard enabled else { return nil }' "$SUBJECT")
report "both optional reads skip the request entirely when disabled, got $skips (want 2)" \
  "$([ "$skips" -eq 2 ] || echo x)"
fail_when_absent "the chart series sums the engine gen_tps rows" "$METRICS" \
  'for: .genTps'
fail_when_absent "the chart projection sums by timestamp" "$METRICS" \
  'sums[sample.t, default: 0] += value'
fail_when_absent "the chart keeps the last 2 h of the 6 h answer" "$METRICS" \
  'last - 2 * 60 * 60'

for fam in systemSmall systemMedium systemLarge systemExtraLarge \
           accessoryInline accessoryCircular accessoryRectangular; do
  fail_when_absent "supportedFamilies offers .$fam" "$VIEWS" ".$fam"
done
for fam in systemSmall systemMedium systemLarge systemExtraLarge \
           accessoryInline accessoryCircular accessoryRectangular; do
  fail_when_absent "the view dispatches .$fam" "$VIEWS" "case .$fam:"
done
fail_when_absent "small is the C1 state line" "$VIEWS" 'Text(c1.headline)'
fail_when_absent "medium draws a util meter per node" "$VIEWS" 'MeterBar(value: node.gpuPct'
fail_when_absent "large draws the 2 h chart" "$VIEWS" 'ClusterThroughputChart(points: entry.throughput)'
fail_when_absent "large draws the node table" "$VIEWS" 'Grid(alignment: .leading'
fail_when_absent "large footer names the models" "$VIEWS" 'Text(c1.modelLine)'
fail_when_absent "large footer names the daemon state" "$VIEWS" 'Text(c1.daemonText)'
fail_when_absent "accessoryCircular is the L2 hottest-node gauge" "$VIEWS" \
  'L2Gauge(value: fill, range: 0...90'
fail_when_absent "accessoryRectangular is the L2 CLUSTER · TOK/S row" "$VIEWS" \
  'Text(c1.rectangularHeadline)'
fail_when_absent "accessoryInline is the L2 tally + tok/s line" "$VIEWS" \
  'Text(c1.inlineL2)'
fail_when_absent "Lock Screen values are accentable in vibrant rendering" "$VIEWS" \
  '.widgetAccentable()'
fail_when_absent "every Home Screen family takes the unconfigured/paused gate" "$VIEWS" \
  'if !entry.configured || entry.paused'
fail_when_absent "the shared kit owns AsOfStamp" "$KIT" 'struct AsOfStamp'
fail_when_absent "the shared kit owns MeterBar" "$KIT" 'struct MeterBar'
fail_when_absent "the shared kit owns Tile" "$KIT" 'struct Tile'
fail_when_absent "the shared kit owns the stale/offline rule" "$KIT" 'struct StaleModifier'
fail_when_absent "temperature bands are 70/75" "$KIT" 'celsius >= 75'
fail_when_absent "the load band turns at 85" "$KIT" 'percent > 85'
fail_when_absent "a busy machine paints the brand accent, not the Native blue" "$KIT" \
  'percent > 85 ? Theme.Semantic.accent : ok'

# ---------------------------------------------------------------------------
# w02/w07 — the four cluster corrections (t_e143a67c), each pinned to the
# string a body must contain. These are the shapes a render proves in pixels
# and a compile cannot: a header that lost its mark, a tile that fell back to
# a bar, a headline that reprinted the ring's own pair.
# ---------------------------------------------------------------------------

echo ""
echo "w02/w07 cluster corrections"

fail_when_absent "every Home Screen header is the H chip + the CLUSTER caption" "$VIEWS" \
  'ClusterHeader()'
fail_when_absent "the header is the FILLED accent chip with the white mark (w02/w07)" "$VIEWS" \
  'HSCCMarkChip(size: 14)'
fail_when_absent "the chip keeps the shipped mark geometry" "$KIT" \
  'HSCCMark(size: size, color: .white)'
report "no body prints a lowercase 'Cluster' label — every header is the caption" \
  "$(grep -n 'ClusterC1Label(text: "Cluster")' "$VIEWS")"

# The tally has exactly ONE drawing site left: the ring's own label. The old
# small tile drew it a second time as the big number (w02, item 4).
tallySites=$(grep -c 'Text(c1.tally)' "$VIEWS")
report "the tally is drawn exactly once (in the ring), got $tallySites" \
  "$([ "$tallySites" -eq 1 ] || echo x)"

fail_when_absent "a node tile draws the recorder's area spark" "$VIEWS" \
  'ClusterNodeSparkline(segments: trend.segments'
fail_when_absent "the spark fills, it is not a bare stroke" "$VIEWS" \
  'ClusterSparkAreaPath(points: run)'
fail_when_absent "the tile takes its trend off the entry, keyed by node label" "$VIEWS" \
  'trend: entry.nodeTrends[node.label]'
fail_when_absent "a node with no trend keeps the single-sample bar" "$VIEWS" \
  'MeterBar(value: node.gpuPct.map { $0 / 100 },'

fail_when_absent "the big GPU % paints the load colour" "$VIEWS" \
  '.foregroundStyle(NativeStyle.load(node.gpuPct))'

fail_when_absent "the small big number is the slots pair, unit in the caption (w02)" "$VIEWS" \
  'Text(c1.slotsBusyText)'

# The ring is SILENT since t_90125915: the old inner `4/4` printed in a dark
# default ink and was unreadable on ember. The w02 residual pass made it a FULL
# track (t_69e2084d): a complete `.quaternary` circle under a trimmed progress
# arc — the old currentValueLabel block is gone, so the guard now proves the
# ring is custom, full-track and ink-free inside. The Large family's tally
# ring LEFT the system gauge too (w17 render pass, t_77c710c6): the gauge drew
# its own label near-black on the dark themes and ignored the surface track
# colours — its ring keeps a value label by design, but the ink is a kit
# role now, never a system default.
slotsRing=$(awk '/struct ClusterSlotsRing/,/^}/' "$VIEWS")
report "the small ring keeps a complete track — no system-gauge gap" \
  "$(printf '%s\n' "$slotsRing" | grep -n 'gaugeStyle')"
report "the small ring draws no ink inside itself (no dark 4/4 on ember)" \
  "$(printf '%s\n' "$slotsRing" | grep -nE '\bText\(')"

tallyRing=$(awk '/struct ClusterFleetTallyRing/,/^}/' "$VIEWS")
report "the large tally ring is custom too — no system gauge left to draw black ink" \
  "$(printf '%s\n' "$tallyRing" | grep -n 'gaugeStyle')"
fail_when_absent "the large tally ring prints its value in the kit text role" "$VIEWS" \
  'NativeStyle.text(style)'
fail_when_absent "the large tally ring tracks on the kit track role" "$VIEWS" \
  'NativeStyle.track(style)'
fail_when_absent "the kit owns the text role from the surface style" "$KIT" \
  'static func text(_ style: WidgetStyle)'
fail_when_absent "the kit owns the track role from the surface style" "$KIT" \
  'static func track(_ style: WidgetStyle)'

# The w17 L budget (t_77c710c6): the 330pt content of the 338x354 frame
# overflowed and the clipped header escaped only past the render, so the
# budget's numbers are anchored here and the render harness asserts the
# chip sits inside the frame every theme.
fail_when_absent "the large chart draws at the L budget height" "$VIEWS" \
  'height: 36,'
fail_when_absent "the large chart drops the axis the 354pt frame cannot pay for" "$VIEWS" \
  'showsAxis: false'
fail_when_absent "the chart height and axis are parameters, XL keeps 58 + axis" "$VIEWS" \
  'var height: CGFloat = 58'

fail_when_absent "the number half of tok/s stays owned by the text model" "$METRICS" \
  'var tokValueText: String'

# t_90125915 — the w02/w07 render pass, verbatim from the render review pass.
fail_when_absent "the small ring encodes slots busy/total, not the node pair" "$VIEWS" \
  'ClusterSlotsRing(busy: c1.slotsBusy, total: c1.slotsTotal,'
fail_when_absent "both status lines are the ONE tally + waiting string" "$VIEWS" \
  'Text(c1.statusLine)'
fail_when_absent "the status sentence is owned by the text model" "$METRICS" \
  'var statusLine: String'
fail_when_absent "a node label is the dotted octet (.244), owner in the text model" "$METRICS" \
  'var dottedLabel: String'
fail_when_absent "every node label a cluster body prints is the dotted one" "$VIEWS" \
  'Text(node.dottedLabel)'
fail_when_absent "a tile bottom is the ONE run/slots · W line (w07)" "$VIEWS" \
  'Text(node.tileFootLine)'
fail_when_absent "the run/slots/watts join is owned by the text model" "$METRICS" \
  'var tileFootLine: String'
report "no ◆ role glyph survives a cluster tile (the mockup prints none)" \
  "$(grep -n '◆' "$VIEWS")"
fail_when_absent "the slots pair sums only over rows that all answered" "$METRICS" \
  'reported.count == nodes.count'

# The spark's data is a real read, not an invented curve: the per-host series
# has to be asked for, and the sizes that draw a tile are the sizes that pay.
fail_when_absent "the history read asks for the per-host GPU series" "$SUBJECT" \
  'ClusterHistoryMetric.gpuUtilPct.rawValue'
fail_when_absent "the medium size pays for the read its tiles draw" "$SUBJECT" \
  '[.systemMedium, .systemLarge, .systemExtraLarge].contains(family)'
fail_when_absent "the trend reuses the small grid's reduction" "$METRICS" \
  'ClusterSmallGrid.trends(from: history)'

report "the C1 bodies draw no removed table view" \
  "$(grep -n 'MonitorTablesBlock\|CLIMonitorHostTableView' "$VIEWS")"
report "the invented .244/.246/.247/.248 topology is gone" \
  "$(grep -n '\.244\|\.246\|\.247\|\.248\|canonicalPairs\|TopologyPair' "$SUBJECT" "$VIEWS" "$METRICS")"
report "the cluster tile reads no autodown or kanban data" \
  "$(grep -n 'autodownStatus\|kanbanRunning\|kanbanBlocked\|kanbanStale' "$SUBJECT")"

# §7: the workload projection may name ids only — no recipe path, image or
# container name may even be decoded.
wl=$(sed -n '/^struct MonitorWorkload/,/^}/p' Sources/Shared/SharedModels.swift)
report "MonitorWorkload decodes only ids (no recipe/containers/image)" \
  "$(printf '%s\n' "$wl" | grep -n 'recipe\|containers\|image')"
for key in workload_id cluster_id; do
  report "$key is declared without a default (a default would skip decoding)" \
    "$(printf '%s\n' "$wl" | grep -n "let $key:.*= nil")"
done

echo ""
echo "executed proofs (macOS compile of the real widget + shared sources)"

xcrun swiftc -sdk "$SDK" -o "$TMP/cluster_widget_check" \
  "$KIT" \
  "$METRICS" \
  "$TALLY" \
  "$MODEL" \
  "$READING" \
  "$GRID" \
  Sources/Shared/ClusterMonitorTables.swift \
  "$HIST" \
  "$LOCK" \
  "$NEEDS" \
  "$MERGE" \
  Sources/Shared/SharedModels.swift Sources/Shared/SharedStore.swift \
  Sources/Shared/WidgetSurfaceKind.generated.swift \
  Sources/Shared/WidgetDataClient.swift \
  scripts/model_decode_check/ThemeStub.swift \
  scripts/cluster_widget_check/StyleBridge.swift \
  Sources/HSCC/Views/HSCCMark.swift \
  scripts/cluster_widget_check/main.swift \
  2> "$TMP/compile.err"
if [ -s "$TMP/compile.err" ]; then
  echo "FAIL: harness compile produced diagnostics:"
  sed 's/^/    /' "$TMP/compile.err"
  exit 1
fi
"$TMP/cluster_widget_check" || rc=1

# ---------------------------------------------------------------------------
# The pause overlay seam (t_983f177e): the copy has ONE owner and the three
# contract keys are really decoded.
#
# The executed half above proves what the phrase says. These two prove it cannot
# be bypassed: a view that composed its own 'paused (...)' would satisfy every
# executed assertion (they run on the projection, not on the body), and a wire
# key declared with a property default compiles, is silently never decoded, and
# leaves every tile drawing a bare up/down forever.
# ---------------------------------------------------------------------------

echo ""
echo "pause-overlay structure"

stray=$(grep -rn 'paused (' Sources/ | grep -v 'Sources/Shared/ClusterNodeTally.swift')
report "the paused (reason, since) phrase is composed in ONE file" "$stray"

strayWord=$(grep -rn '? "up" : "down"' Sources/ | grep -v 'Sources/Shared/ClusterNodeTally.swift')
report "no surface composes its own up/down pair" "$strayWord"

defaults=$(grep -nE 'let (status|paused_reason|paused_since): String\? = nil' \
            Sources/Shared/SharedModels.swift)
report "no pause key is declared with a property default (the decode trap)" "$defaults"

fail_when_absent "the row word is delegated to FleetFormat.status" "$TALLY" \
  'FleetFormat.status(node, now: now)'
fail_when_absent "the tally subtracts parked rows from the down count" "$TALLY" \
  '!$0.isUp && !$0.isPaused'
fail_when_absent "the parked row is asked before the up predicate" "$TALLY" \
  'guard node.isPaused else'

# The gate must not be able to pass without the fixture it names.
[ -f scripts/model_decode_check/fixtures/v1_cluster_monitor_paused.json ] \
  && echo "  ok: the paused fixture is committed" \
  || { echo "FAIL: scripts/model_decode_check/fixtures/v1_cluster_monitor_paused.json missing"; rc=1; }

echo ""
if [ "$rc" -eq 0 ]; then
  echo "CLUSTER WIDGET CHECK PASSED — C1 lines, native kit, nil-is-not-zero, redaction"
  exit 0
fi
echo "CLUSTER WIDGET CHECK FAILED — a structural or executed check above is red"
exit 1
