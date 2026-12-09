import Foundation

// ---------------------------------------------------------------------------
// TemperaturesReading.swift — the "Temperatures" widget's projection
// (BRIEF section 3, L row 2 — one 1 h GPU/CPU history row per node).
//
// WHAT each node ran hot at for the last hour: one line and two numbers per
// host, all from ONE history read — `gpu_temp_c` is the line, and the two
// labels are the hour's PEAK of `gpu_temp_c` and of `cpu_temp_c`.
//
// Foundation-only on purpose (the NodeReading / ThroughputReading shape):
// every rule below is executed by `model_decode_check` against a committed
// generic fixture, so the projection the view draws is the projection the
// gate runs — no SwiftUI, no mirror.
//
// Where each drawn value comes from (every one is a field of
// GET /v1/cluster/history `hosts[]`, none invented):
//   * line         — `gpu_temp_c` (a host-series average), the readable
//                    points as served, oldest first — the EXACT extraction
//                    `NodeReading.spark(for:in:)` runs for one host, applied
//                    to every host through the same
//                    `ClusterHistorySeriesSet.make` grouping.
//   * GPU label    — the hour's GPU peak: the max of the `gpu_temp_c_max`
//                    series WHEN the answer served it (`max_fields` is the
//                    payload's own word, `servedPeakFields` is the shared
//                    read of it — a mean drawn without its peak is the
//                    excursion a widget must not hide,
//                    ClusterHistorySeries.swift rule 3). `window=1h` is
//                    tier 1, where the peak columns exist
//                    (`requestable(atTier:)`), so a live answer serves one.
//   * CPU label    — the same rule for `cpu_temp_c_max`.
//   * fallback     — when the answer never named a peak field (an older
//                    server answering `max_fields: []`), the label falls
//                    back to the max of the AVERAGE series — a real number
//                    the answer carried, never a re-derived guess, though a
//                    bucket mean can sit under the true excursion. The
//                    fallback is only reachable from a tier that was never
//                    asked, so it exists as silence-proofing, and the
//                    decode gate pins it.
//
// One LINE per node, by measurement, not by taste: the mockup draws one
// 1 h line (GPU) with both temps as NUMBERS, and every shipped sparkline
// primitive (NodeSpark / ThroughputSpark) normalizes to its OWN min/max —
// a second line drawn by it at a different scale would make two nodes'
// quiet hours and excursions visually identical. The honest two-line
// version needs a fixed shared domain, i.e. a second primitive, which the
// card forbids while one serves. So the CPU hour stays a NUMBER here (the
// card's "max-temp labels", plural), and no invented pixels claim more.
//
// nil stays a dash, never a formatted zero (WIDGET_DATA_CONTRACT §6): a
// host that never reported `gpu_temp_c` has no peak, not a 0 °C one.
// Host identity is the route's `host` row key; the DRAWN name is
// `MonitorNode.nodeLabel` — the one node-name rule, last octet.
// ---------------------------------------------------------------------------

/// How hot an hour reads, on the thresholds the mockup prints with
/// (`tcol`): 75 and above is bad, 65 and above is warm, anything below is ok.
enum TempStatus: Equatable {
    case ok, warn, bad
}

/// One node's row. Four of these at most (`TemperaturesReading.maxRows`),
/// one host each, sorted by the route's own host identity.
struct TemperaturesNode: Equatable {
    /// `MonitorNode.nodeLabel` for the host — the last octet, drawn as
    /// `.21`. The wire host string itself never reaches a view (§7).
    let label: String
    /// The readable `gpu_temp_c` averages, oldest first, exactly as served.
    /// Fewer than two values draws no line (one point is not a trend).
    let gpuSpark: [Double]
    /// "78°" — the hour's GPU peak; nil only when the host reported no GPU
    /// temperature at all (then the row is a dash, never a 0°).
    let gpuLabel: String?
    /// "76°" — the hour's CPU peak; nil when the host never reported CPU.
    let cpuLabel: String?
    /// The peak number the GPU label was formatted from — the view colors
    /// the label from this via `TemperaturesReading.status`, so the number
    /// and its color can never disagree about which hour they describe.
    let gpuPeak: Double?
}

struct TemperaturesReading: Equatable {
    /// The dash a missing value renders as (the NodeReading spelling).
    static let dash = "—"
    /// The header's right slot: a label of the REQUEST, so it can never
    /// disagree with what was served (the ThroughputReading rule). The
    /// mockup prints it verbatim, GPU-before-CPU, matching the row order.
    static let headerRight = "1h · GPU / CPU"
    /// The surface's ONE request. The two averages are the line and the
    /// fallback; the two peaks are what the labels prefer to read.
    static let requestWindow = "1h"
    static let requestMetrics = [ClusterHistoryMetric.cpuTempC.rawValue,
                                 ClusterHistoryMetric.gpuTempC.rawValue,
                                 ClusterHistoryMetric.cpuTempCMax.rawValue,
                                 ClusterHistoryMetric.gpuTempCMax.rawValue]

    /// The L budget: four node rows fit the 338x354 frame (the LargeCluster
    /// 4-tile precedent); a fifth row is the overflow the clip checks guard.
    static let maxRows = 4

    /// The first `maxRows` hosts, identity-sorted.
    let nodes: [TemperaturesNode]
    /// Hosts BEYOND the budget — the view prints "+N more nodes" when > 0.
    let moreCount: Int

    // MARK: - Projection

    /// One history read projects the whole surface. A failed read never
    /// reaches this — the provider carries it as the entry's `failure` —
    /// but an ANSWERED read with nothing readable projects to no rows, and
    /// the view then prints its no-data line instead of dash-shaped rows.
    static func project(history: ClusterHistoryResponse?) -> TemperaturesReading {
        guard let history, history.error == nil else {
            return TemperaturesReading(nodes: [], moreCount: 0)
        }
        let gpu = ClusterHistorySeriesSet.make(history, for: .gpuTempC)
        let cpu = ClusterHistorySeriesSet.make(history, for: .cpuTempC)
        // Rule 3's shared read: a peak series exists ONLY if the answer
        // itself named it. Absent, the labels take the documented fallback.
        let served = history.servedPeakFields
        let gpuPeaks = served.contains(.gpuTempCMax)
            ? ClusterHistorySeriesSet.make(history, for: .gpuTempCMax) : nil
        let cpuPeaks = served.contains(.cpuTempCMax)
            ? ClusterHistorySeriesSet.make(history, for: .cpuTempCMax) : nil

        // A host row exists when EITHER average series carried it: a node
        // that reports CPU but never GPU is still a node, with a GPU dash.
        // Identity order is the route's own (sorted octets sort as the
        // recorder wrote them); `?` (identity-less malformed rows) sorts
        // first, exactly as the shared grouping leaves it.
        let identities = Set(gpu.identities).union(cpu.identities).sorted()

        let rows = identities.map { identity in
            TemperaturesNode(
                label: MonitorNode.nodeLabel(host: identity, reportedHostname: nil),
                gpuSpark: readableValues(gpu, identity),
                gpuLabel: hourLabel(series: gpu, peaks: gpuPeaks, identity),
                cpuLabel: hourLabel(series: cpu, peaks: cpuPeaks, identity),
                gpuPeak: hourPeak(series: gpu, peaks: gpuPeaks, identity)
            )
        }
        return TemperaturesReading(nodes: Array(rows.prefix(maxRows)),
                                   moreCount: max(0, rows.count - maxRows))
    }

    /// The readable values of one identity of one set, oldest first, as
    /// served — a null stays absent, never a 0 between its neighbours.
    static func readableValues(_ set: ClusterHistorySeriesSet,
                               _ identity: String) -> [Double] {
        set.series.first { $0.identity == identity }?
            .readable.compactMap { $0.value } ?? []
    }

    /// The hour's peak as a number: the served peak column's max for this
    /// host when the answer carried one, else the max of the averages
    /// (documented fallback), else nil when the host reported nothing.
    static func hourPeak(series: ClusterHistorySeriesSet,
                         peaks: ClusterHistorySeriesSet?,
                         _ identity: String) -> Double? {
        if let peaks {
            // A host whose peak COLUMN exists but reads all-null still
            // falls to its averages — the fallback rule, at host level.
            if let served = readableValues(peaks, identity).max() {
                return served
            }
        }
        return readableValues(series, identity).max()
    }

    /// The label beside the line: the peak, rounded to the integer copy the
    /// mockup prints (rounding, not truncation — 64.6 °C is 65 °C).
    static func hourLabel(series: ClusterHistorySeriesSet,
                          peaks: ClusterHistorySeriesSet?,
                          _ identity: String) -> String? {
        hourPeak(series: series, peaks: peaks, identity).map { integer($0, "°") }
    }

    // MARK: - Formatting and status

    /// Route numbers to the integer copy the surface prints, with the unit
    /// suffix (`78°`). Rounding, not truncation (the NodeReading rule).
    static func integer(_ value: Double, _ suffix: String) -> String {
        "\(Int(value.rounded()))\(suffix)"
    }

    /// The mockup's heat scale, as a decision the decode gate can execute.
    static func status(celsius: Double) -> TempStatus {
        if celsius >= 75 { return .bad }
        if celsius >= 65 { return .warn }
        return .ok
    }
}
