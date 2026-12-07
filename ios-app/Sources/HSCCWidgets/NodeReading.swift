import Foundation

// ---------------------------------------------------------------------------
// NodeReading.swift — the "Node" widget's projection (mockup w04, Wave-B/C).
//
// ONE node of the fleet, projected to the five things w04 draws: the name row
// (last-octet label + role), the heat headline, the GPU util/watts pair, a
// 1 h GPU-temperature spark, and the serving footer `N run · N wait · KV P%`.
//
// Foundation-only on purpose (the ClusterSmallGrid / NeedsMeReading shape):
// every rule below is executed by `model_decode_check` against the committed
// generic fixtures, so the projection the view draws is the projection the
// gate runs — no SwiftUI, no mirror.
//
// Where each w04 value comes from (every one is a route field, none invented):
//   * label        — `MonitorNode.displayLabel` (the ONE node-name rule).
//   * role         — the CLI serving table the monitor route carries: a row
//                    whose model contains "orchestrator" marks `orch`, any
//                    other serving row marks `worker`, and NO row means no
//                    mark, never an invented role (the w01 popover rule, #872).
//   * heat / util / watts — the node's own `sample` (`gpu_temp_c`,
//                    `gpu_util_pct`, `gpu_power_w`), integers.
//   * spark        — `GET /v1/cluster/history` gpu_temp_c for this host, the
//                    readable points as served (no reduction, so no
//                    extremes-preservation claim to gate).
//   * run/wait/KV  — the SAME serving row's `running`, `waiting`, `kv`.
//
// nil is always a dash, never a formatted zero (WIDGET_DATA_CONTRACT §6).
// ---------------------------------------------------------------------------

struct NodeReading: Equatable {
    /// The dash a missing value renders as. Declared here because this file is
    /// the only place the Node surface decides how a missing sample reads.
    static let dash = "—"

    /// `MonitorNode.displayLabel` — the last-octet name the whole fleet uses.
    let label: String
    /// The wire host string. Identity for the history join only, never drawn
    /// (§7: an address never reaches a view).
    let host: String
    /// "orch" / "worker", or nil when the node serves nothing (no row, no mark).
    let role: String?
    /// The heat headline as served, e.g. "68°"; nil draws nothing at hero size.
    let heat: String?
    /// "GPU 62%" / "—".
    let gpuLine: String?
    /// "41 W" / "—".
    let wattsLine: String?
    /// "2 run · 0 wait · KV 28%" — nil when the node has no serving row at all
    /// (a node that serves nothing has nothing to count).
    let servingFooter: String?
    /// The spark's readable values, oldest first, exactly as the route served
    /// them. Fewer than two values draws no line (one point is not a trend).
    let spark: [Double]

    // MARK: - Projection

    /// The Node surface's pick, then its projection.
    ///
    /// Selection: an operator-chosen scope node (`WidgetScope.node`, which the
    /// settings picker populates with `displayLabel` values) wins; with no
    /// choice — or a choice that is no longer up — the FIRST up node in frame
    /// order renders, so a fresh install shows a live node rather than an
    /// empty box. nil only when NO up node has a row at all.
    static func project(monitor: MonitorResponse,
                        history: ClusterHistoryResponse?,
                        scopeNode: String?) -> NodeReading? {
        guard !monitor.isDegraded else { return nil }
        let up = monitor.nodes.filter { $0.isUp }
        guard let node = (scopeNode.flatMap { picked in
                               up.first { $0.displayLabel == picked }
                           }) ?? up.first
        else { return nil }

        let sample = node.sample
        let rows = (monitor.serving ?? []).filter { $0.node == node.host }
        return NodeReading(
            label: node.displayLabel,
            host: node.host,
            role: role(from: rows),
            heat: sample?.gpuTempC.map { integer($0, "°") },
            gpuLine: sample?.gpuUtilPct.map { "GPU \(integer($0, ""))%" },
            wattsLine: sample?.gpuPowerW.map { "\(integer($0, "")) W" },
            servingFooter: footer(from: rows),
            spark: spark(for: node.host, in: history)
        )
    }

    /// "orch" when any row's model names the orchestrator model, "worker" when
    /// the node serves something else, nil when it serves nothing (#872 rule).
    static func role(from rows: [ServingRow]) -> String? {
        guard !rows.isEmpty else { return nil }
        return rows.contains { $0.model?.lowercased().contains("orchestrator") == true }
            ? "orch" : "worker"
    }

    /// The w04 footer over every row this backend-node carries: the running
    /// and waiting counts SUM across rows (one row per backend, model), and KV
    /// is the highest utilisation any row reports — the row that matters is
    /// the fullest. A field NO row carries is a DASH, never a summed zero
    /// (§6: an absent number is silence, 0 is a claim).
    static func footer(from rows: [ServingRow]) -> String? {
        guard !rows.isEmpty else { return nil }
        let running = summed(rows.map { $0.running })
        let waiting = summed(rows.map { $0.waiting })
        let kv = rows.compactMap { $0.kv }.max().map { integer($0 * 100, "%") }
        return "\(running ?? dash) run · \(waiting ?? dash) wait · KV \(kv ?? dash)"
    }

    /// The sum of the values that ARE present, or nil when none is — so a
    /// fully-absent column stays a dash instead of summing to a false zero.
    private static func summed(_ values: [Int?]) -> String? {
        let present = values.compactMap { $0 }
        return present.isEmpty ? nil : String(present.reduce(0, +))
    }

    /// The host's readable gpu_temp_c points, as served, oldest first. The
    /// history join is by the route's own `host` identity. A failed or absent
    /// history read is nil, and the view then draws its no-spark state — the
    /// heat headline does not depend on the chart.
    static func spark(for host: String, in history: ClusterHistoryResponse?) -> [Double] {
        guard let history, history.error == nil else { return [] }
        let set = ClusterHistorySeriesSet.make(history, for: .gpuTempC)
        return set.series.first { $0.identity == host }?.readable.compactMap { $0.value } ?? []
    }

    // MARK: - Formatting

    /// Route numbers to the integer copy w04 prints, with the unit suffix the
    /// mockup uses (`67°`, `41 W`). Rounding, not truncation — 41.2 W is 41 W.
    static func integer(_ value: Double, _ suffix: String) -> String {
        "\(Int(value.rounded()))\(suffix)"
    }
}
