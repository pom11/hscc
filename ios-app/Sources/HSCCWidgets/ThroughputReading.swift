import Foundation

// ---------------------------------------------------------------------------
// ThroughputReading.swift — the "Throughput" widget's projection (mockups
// w05-S / w09-M, Wave-B/C).
//
// WHAT the fleet decodes per second right now, its 1 h line, and the serving
// queue beside it: `run`, `wait` and `prompt_tps` from the SAME history read.
//
// Foundation-only on purpose (the NodeReading / ClusterSmallGrid shape): every
// rule below is executed by `model_decode_check` against the committed generic
// fixtures, so the projection the view draws is the projection the gate runs
// — no SwiftUI, no mirror.
//
// Where each drawn value comes from (every one is a field of
// GET /v1/cluster/history `engines[]`, none invented):
//   * headline / spark — `gen_tps`, the decode rate, SUMMED ACROSS ENGINE
//                    SERIES per timestamp. A rate summed across engines IS
//                    the fleet's decode rate; the same per-timestamp sum the
//                    cluster-L 2 h chart already draws (`ClusterThroughput`),
//                    rebuilt here only as a plain [Double] the small tile can
//                    stroke without the cluster widget's 2 h window filter.
//   * running / waiting — `run` / `wait`, summed at each metric's OWN latest
//                    timestamp (the queue the engine reported last).
//   * prefill       — `prompt_tps`, same rule, compact-formatted ("2.1k").
//
// What the mockup shows and the WIRE NEVER SERVES, so it is NOT drawn (the
// card's ruling — say it, don't draw it): the "/ 20" capacity on Running
// (no route publishes a queue capacity), the decimal ".244" on Waiting (the
// wire's `wait` is a whole-request count), and the "back off at 3" retry line
// (no backoff field exists in any served shape). See the PR body.
//
// nil stays a dash, never a formatted zero (WIDGET_DATA_CONTRACT §6): an
// engine that never reported `run` is silence, not an idle engine.
// ---------------------------------------------------------------------------

struct ThroughputReading: Equatable {
    /// The dash a missing value renders as (the NodeReading spelling).
    static let dash = "—"
    /// The unit the mockup prints beside both rates.
    static let unit = "tok/s"

    // The surface's ONE request. `window=1h` is tier 1 (1-minute averages),
    // which is what "last 1h" says, and what the mockup's right-hand slot
    // prints verbatim via `windowLabel` — a label of the REQUEST, so it can
    // never disagree with what was served.
    static let requestWindow = "1h"
    static let windowLabel = "last 1h"
    static let requestMetrics = [ClusterHistoryMetric.genTps.rawValue,
                                 ClusterHistoryMetric.promptTps.rawValue,
                                 ClusterHistoryMetric.runRequests.rawValue,
                                 ClusterHistoryMetric.waitRequests.rawValue]

    /// The big decode number, integer ("119"). nil = nothing readable.
    let headline: String?
    /// Fleet decode totals, oldest first, one per timestamp that had a
    /// readable engine value. Fewer than two values draws no line.
    let spark: [Double]
    /// "4" — sum of `run` at its latest reported timestamp. nil = dash.
    let running: String?
    /// "2" — same rule for `wait`.
    let waiting: String?
    /// "2.1k" — same rule for `prompt_tps`, compact. The unit is drawn next
    /// to it, so the value alone is what this projection owns.
    let prefill: String?

    // MARK: - Projection

    /// One history read projects the whole surface. A failed read never
    /// reaches this — the provider carries it as the entry's `failure` —
    /// but an ANSWERED read with nothing readable (`engines_included: false`,
    /// an empty ring, all-null rows) projects to all-nil, and the view then
    /// prints its no-data line instead of a dash-shaped guess.
    static func project(history: ClusterHistoryResponse?) -> ThroughputReading {
        guard let history, history.error == nil else {
            return ThroughputReading(headline: nil, spark: [],
                                     running: nil, waiting: nil, prefill: nil)
        }
        let decode = fleetTotals(history, for: .genTps)
        return ThroughputReading(
            headline: decode.last.map { integer($0) },
            spark: decode,
            running: fleetTotals(history, for: .runRequests).last.map { integer($0) },
            waiting: fleetTotals(history, for: .waitRequests).last.map { integer($0) },
            prefill: fleetTotals(history, for: .promptTps).last.map { compact($0) }
        )
    }

    /// The fleet SUM of one engine metric, one value per timestamp that had
    /// at least one readable engine row, oldest first.
    ///
    /// Built through the SHARED engine-series mechanism
    /// (`ClusterHistorySeriesSet.make`, which groups the `engines[]` rows by
    /// the recorder's own `node:port` identity), so this surface cannot
    /// disagree with the cluster chart about what one engine's line is.
    /// A timestamp NO engine answered is ABSENT from the result — a gap,
    /// never a summed zero (§6).
    static func fleetTotals(_ history: ClusterHistoryResponse,
                            for metric: ClusterHistoryMetric) -> [Double] {
        let set = ClusterHistorySeriesSet.make(history, for: metric)
        var sums: [TimeInterval: Double] = [:]
        for line in set.series {
            for sample in line.samples {
                guard let value = sample.value else { continue }
                sums[sample.t, default: 0] += value
            }
        }
        return sums.keys.sorted().map { sums[$0] ?? 0 }
    }

    // MARK: - Formatting

    /// Route REALs to the integer copy the mockup prints (rounding, not
    /// truncation — 118.6 tok/s is 119, matching NodeReading.integer).
    static func integer(_ value: Double) -> String {
        String(Int(value.rounded()))
    }

    /// The mockup's compact rung: <1000 reads as an integer, >=1000 as one
    /// decimal of kilo with the `k` (2143 → "2.1k"). Only the value; the
    /// "tok/s" unit is drawn beside it by the view.
    static func compact(_ value: Double) -> String {
        guard value >= 1_000 else { return integer(value) }
        return String(format: "%.1fk", (value / 100).rounded() / 10)
    }
}
