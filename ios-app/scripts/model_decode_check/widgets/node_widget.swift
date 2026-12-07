import Foundation

/// The single-node surface ("Node", w04) projection checks.
///
/// `v1_cluster_monitor.json` + `v1_cluster_history_6h.json` are the committed
/// generic fixtures (hosts 192.0.2.1x, org/model-a/b). The assertions are the
/// surface's contract: the first up node renders with no operator choice, a
/// scope node wins when it matches, no serving row means no role mark (the
/// #872 rule), route strings become integers, and the wire's 0..1 KV fraction
/// reads as the percent the CLI prints.
func checkNodeWidget(_ c: DecodeCheck) {
    // ---- The projection (monitor fixture) ----
    c.assertions("v1_cluster_monitor.json", "the Node projection renders the fleet's first up node") {
        let monitor = try JSONDecoder().decode(MonitorResponse.self,
                                               from: try c.load("v1_cluster_monitor.json"))

        let noScope = NodeReading.project(monitor: monitor, history: nil, scopeNode: nil)
        c.expect("v1_cluster_monitor.json", "no choice: the first up node renders, named by its octet",
                 noScope?.label == "11" && noScope?.host == "192.0.2.11",
                 "label=\(noScope?.label ?? "nil")")
        c.expect("v1_cluster_monitor.json", "serving org/model-a is a worker, not an invented role",
                 noScope?.role == "worker",
                 "role=\(noScope?.role ?? "nil")")
        c.expect("v1_cluster_monitor.json", "sample strings read as integers (63°, GPU 0%, 26 W)",
                 noScope?.heat == "63°" && noScope?.gpuLine == "GPU 0%"
                    && noScope?.wattsLine == "26 W",
                 "heat=\(noScope?.heat ?? "nil") gpu=\(noScope?.gpuLine ?? "nil") w=\(noScope?.wattsLine ?? "nil")")
        c.expect("v1_cluster_monitor.json", "the serving footer sums rows and scales the 0..1 KV",
                 noScope?.servingFooter == "0 run · 0 wait · KV 21%",
                 "footer=\(noScope?.servingFooter ?? "nil")")

        let scoped = NodeReading.project(monitor: monitor, history: nil, scopeNode: "13")
        c.expect("v1_cluster_monitor.json", "a chosen scope node wins over frame order",
                 scoped?.label == "13" && scoped?.heat == "78°"
                    && scoped?.servingFooter == "3 run · 0 wait · KV 37%",
                 "label=\(scoped?.label ?? "nil") footer=\(scoped?.servingFooter ?? "nil")")
        let missing = NodeReading.project(monitor: monitor, history: nil, scopeNode: "99")
        c.expect("v1_cluster_monitor.json", "a stale choice falls back, never a blank surface",
                 missing?.label == "11",
                 "label=\(missing?.label ?? "nil")")
    }
    // ---- The spark join (history fixture) — the two hosts this fixture
    // differs on are exactly the two truths worth pinning: a host whose rows
    // carry numbers keeps them; a host whose rows carry only nulls gets an
    // EMPTY spark, never a borrowed or zero-filled line. ----
    c.assertions("v1_cluster_history_6h.json", "the spark joins on the route's own host identity") {
        let history = try JSONDecoder().decode(ClusterHistoryResponse.self,
                                               from: try c.load("v1_cluster_history_6h.json"))
        let withNumbers = NodeReading.spark(for: "192.0.2.10", in: history)
        c.expect("v1_cluster_history_6h.json", "the host with readable rows keeps them, oldest first",
                 !withNumbers.isEmpty && withNumbers.first == 71.0
                    && withNumbers.allSatisfy { $0 >= 40 && $0 <= 95 },
                 "count=\(withNumbers.count) first=\(withNumbers.first.map { "\($0)" } ?? "nil")")
        let onlyNulls = NodeReading.spark(for: "192.0.2.11", in: history)
        c.expect("v1_cluster_history_6h.json", "a host whose rows are all nulls reads EMPTY, not zero",
                 onlyNulls.isEmpty,
                 "nulls reached the spark: \(onlyNulls)")
        c.expect("v1_cluster_history_6h.json", "an absent host reads empty too (no borrowed line)",
                 NodeReading.spark(for: "192.0.2.99", in: history).isEmpty,
                 "a foreign host produced a line")
    }
    // ---- Degradation ----
    c.assertions("v1_cluster_monitor_degraded.json", "a degraded monitor frame projects nothing") {
        let degraded = try JSONDecoder().decode(MonitorResponse.self,
                                                from: try c.load("v1_cluster_monitor_degraded.json"))
        c.expect("v1_cluster_monitor_degraded.json", "degraded is not an empty node — no reading at all",
                 NodeReading.project(monitor: degraded, history: nil, scopeNode: nil) == nil,
                 "a degraded frame produced a drawing")
    }
    c.expect("v1_cluster_monitor.json", "no serving row means no role, never a default worker",
             NodeReading.role(from: []) == nil,
             "an empty row set answered with a role")

    // Footer fields are independently dash-safe: a field NO row carries is
    // silence (a dash), never a summed zero (§6). Synthesised rows, one per
    // field combination — the committed fixtures all-carry, so only here can
    // the absent-column half be executed.
    let present = NodeReadingTests.row(running: 2, waiting: 1, kv: 0.28)
    c.expect("v1_cluster_monitor.json", "a full row reads its own numbers",
             NodeReading.footer(from: [present]) == "2 run · 1 wait · KV 28%",
             "footer=\(NodeReading.footer(from: [present]) ?? "nil")")
    let blank = NodeReadingTests.row(running: nil, waiting: nil, kv: nil)
    c.expect("v1_cluster_monitor.json", "an all-absent row set dashes all three, sums to nothing",
             NodeReading.footer(from: [blank]) == "— run · — wait · KV —",
             "footer=\(NodeReading.footer(from: [blank]) ?? "nil")")
    let mixed = [NodeReadingTests.row(running: 2, waiting: nil, kv: 0.50),
                 NodeReadingTests.row(running: 1, waiting: 3, kv: nil)]
    c.expect("v1_cluster_monitor.json", "two rows sum what exists, dash what does not, max the KV",
             NodeReading.footer(from: mixed) == "3 run · 3 wait · KV 50%",
             "footer=\(NodeReading.footer(from: mixed) ?? "nil")")
}

/// Declarations only — a memberwise builder for a ServingRow, so the footer
/// legs above can name each field without twelve nils per call. (Swift
/// forbids nested types here AND top-level helpers belong with this file.)
enum NodeReadingTests {
    static func row(running: Int?, waiting: Int?, kv: Double?) -> ServingRow {
        ServingRow(node: "192.0.2.11", port: "8001", model: "org/x", routes: nil,
                   running: running, waiting: waiting, kv: kv,
                   gen_tps: nil, prompt_tps: nil, prompt_total: nil,
                   gen_total: nil, error: nil)
    }
}
