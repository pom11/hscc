import Foundation

/// The cluster-temperatures surface ("Temperatures", BRIEF 3 · L row 2)
/// projection checks.
///
/// `v1_cluster_history_1h_temps.json` is the committed generic 1 h fixture:
/// five hosts 192.0.2.21..25 at 1-minute tier 1, peaks served
/// (`max_fields` names both columns). It pins, from committed bytes: the
/// 4-row budget and the "+N more" count, the served-peak labels and their
/// exact integers, the all-null-GPU host staying a dash (never a 0°), and
/// the identity union (a CPU-only host still gets its row).
///
/// The no-peak answer and the error'd read are SYNTHESISED — no committed
/// fixture answers 1 h with `max_fields: []`, and only here can the
/// documented average-max FALLBACK be executed.
func checkTemperaturesWidget(_ c: DecodeCheck) {
    // ---- The projection over the committed 1 h fixture ----
    c.assertions("v1_cluster_history_1h_temps.json",
                 "five hosts answer, four rows render, the fifth counts") {
        let history = try JSONDecoder().decode(ClusterHistoryResponse.self,
                                               from: try c.load("v1_cluster_history_1h_temps.json"))
        let reading = TemperaturesReading.project(history: history)
        c.expect("v1_cluster_history_1h_temps.json",
                 "budget: 4 rows, labels are last octets, identity-sorted",
                 reading.nodes.map(\.label) == ["21", "22", "23", "24"]
                    && reading.moreCount == 1,
                 "labels=\(reading.nodes.map(\.label)) more=\(reading.moreCount)")

        let n21 = reading.nodes[0]
        c.expect("v1_cluster_history_1h_temps.json",
                 "peak 55.6 reads as the integer 56°, never a truncated 55°",
                 n21.gpuLabel == "56°" && n21.cpuLabel == "57°",
                 "gpu=\(n21.gpuLabel ?? "nil") cpu=\(n21.cpuLabel ?? "nil")")
        c.expect("v1_cluster_history_1h_temps.json",
                 "the line is the 12 readable gpu_temp_c averages, as served",
                 n21.gpuSpark.count == 12 && n21.gpuSpark.allSatisfy { $0 == 52.0 },
                 "spark=\(n21.gpuSpark)")
        c.expect("v1_cluster_history_1h_temps.json",
                 "56° is ok, 64.9° is ok, 65° tips to warn",
                 TemperaturesReading.status(celsius: 56) == .ok
                    && TemperaturesReading.status(celsius: 64.9) == .ok
                    && TemperaturesReading.status(celsius: 65) == .warn,
                 "boundary read wrong")

        let n22 = reading.nodes[1]
        c.expect("v1_cluster_history_1h_temps.json",
                 "the served peak 79.5 IS the label (80°, bad) — the mean 71 never wins",
                 n22.gpuLabel == "80°" && n22.gpuPeak == 79.5
                    && TemperaturesReading.status(celsius: n22.gpuPeak!) == .bad,
                 "gpu=\(n22.gpuLabel ?? "nil") peak=\(String(describing: n22.gpuPeak))")
        // 67.4 -> 67° warn: the mockup's `tcol` band, executed at the exact
        // 65 boundary just above it.
        c.expect("v1_cluster_history_1h_temps.json",
                 "peak 67.4 reads 67° and reads warn",
                 reading.nodes[2].gpuLabel == "67°"
                    && TemperaturesReading.status(celsius: reading.nodes[2].gpuPeak!) == .warn,
                 "gpu=\(reading.nodes[2].gpuLabel ?? "nil")")

        // §6: the host that never reported a GPU temperature is a dash,
        // NOT a 0° — and its line draws nothing.
        let n24 = reading.nodes[3]
        c.expect("v1_cluster_history_1h_temps.json",
                 "all-null gpu_temp_c column: nil label, nil peak, empty spark — never 0",
                 n24.gpuLabel == nil && n24.gpuPeak == nil && n24.gpuSpark.isEmpty,
                 "gpu=\(n24.gpuLabel ?? "nil") spark=\(n24.gpuSpark)")
        c.expect("v1_cluster_history_1h_temps.json",
                 "the same host still carries its CPU hour: 50°",
                 n24.cpuLabel == "50°",
                 "cpu=\(n24.cpuLabel ?? "nil")")
    }

    // ---- Synthesised halves ----
    c.assertions("synthesised", "the fallback, the union, and the silence", {
        // An answer that never named a peak (an older server, max_fields
        // empty) labels from the averages' max — a real number, though it
        // can sit under the true excursion.
        let noPeak = TemperaturesTests.history(hosts: [
            TemperaturesTests.host(ts: 100, host: "192.0.2.21", gpu: 52.0, cpu: 56.0),
            TemperaturesTests.host(ts: 160, host: "192.0.2.21", gpu: 55.4, cpu: 57.0),
        ], maxFields: [])
        let fallback = TemperaturesReading.project(history: noPeak)
        c.expect("synthesised", "max_fields empty: the label falls back to the averages' max (55.4 -> 55°)",
                 fallback.nodes.first?.gpuLabel == "55°",
                 "gpu=\(fallback.nodes.first?.gpuLabel ?? "nil")")

        // The identity UNION: a host whose gpu_temp_c is never present but
        // whose cpu_temp_c is, is still a row — from the CPU series.
        let cpuOnly = TemperaturesTests.history(hosts: [
            TemperaturesTests.host(ts: 100, host: "192.0.2.31", gpu: nil, cpu: 44.0),
        ])
        let union = TemperaturesReading.project(history: cpuOnly)
        c.expect("synthesised", "a CPU-only host joins the rows on its cpu identity",
                 union.nodes.count == 1 && union.nodes[0].label == "31"
                    && union.nodes[0].cpuLabel == "44°" && union.nodes[0].gpuLabel == nil,
                 "nodes=\(union.nodes)")

        // An error'd answer projects to no rows at all — the view's
        // no-data line, not a frame of dash-rows.
        let errored = TemperaturesTests.history(hosts: [
            TemperaturesTests.host(ts: 100, host: "192.0.2.21", gpu: 52.0, cpu: 56.0)],
                                          error: "boom")
        let silent = TemperaturesReading.project(history: errored)
        c.expect("synthesised", "an error'd answer projects to zero rows, not their dashes",
                 silent.nodes.isEmpty && silent.moreCount == 0,
                 "reading=\(silent)")
        let absent = TemperaturesReading.project(history: nil)
        c.expect("synthesised", "an absent read is the same silence",
                 absent.nodes.isEmpty, "nodes=\(absent.nodes)")
    })
}

/// Declarations-only builders (Swift forbids nesting these inside the
/// function). The same shape as `ThroughputTests`.
enum TemperaturesTests {
    static func host(ts: Int, host: String,
                     gpu: Double?, cpu: Double?,
                     gpuMax: Double? = nil, cpuMax: Double? = nil) -> ClusterHistoryPoint {
        ClusterHistoryPoint(ts: ts, n: 30, host: host, node: nil, port: nil,
                            model: nil, error: nil,
                            cpu_usage_pct: nil, cpu_temp_c: cpu,
                            gpu_util_pct: nil, gpu_temp_c: gpu,
                            gpu_power_w: nil, gpu_power_w_max: nil,
                            gpu_temp_c_max: gpuMax, cpu_temp_c_max: cpuMax,
                            mem_used_pct: nil, gpu_mem_used_mb: nil,
                            run: nil, wait: nil, kv: nil,
                            gen_tps: nil, prompt_tps: nil)
    }

    static func history(hosts: [ClusterHistoryPoint], maxFields: [String] = [],
                        error: String? = nil) -> ClusterHistoryResponse {
        ClusterHistoryResponse(window: "1h", window_s: 3_600, axis: "window",
                               source: "recorder_ring", tier: 1, resolution_s: 60,
                               resolution: "1m", tier_summary: nil,
                               max_fields: maxFields, since: 0, until: 1, node: nil,
                               hosts_included: true, engines_included: false,
                               hosts: hosts, engines: [], note: nil,
                               error: error, speak: "", store: nil)
    }
}
