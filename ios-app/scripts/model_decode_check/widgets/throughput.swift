import Foundation

/// The fleet-throughput surface ("Throughput", w05-S / w09-M) projection
/// checks.
///
/// `v1_cluster_history_6h.json` is the committed generic history fixture
/// (hosts 192.0.2.1x, org/model-a/b) — its 12 engine rows carry one readable
/// point per timestamp, which pins the fleet-sum, the integer and compact
/// rules, and the four drawn values exactly. The gap and all-nil halves are
/// SYNTHESISED responses (the committed fixtures all-report every ts, so
/// only here can "a ts NO engine answered is absent, never zero" be
/// executed).
func checkThroughputWidget(_ c: DecodeCheck) {
    // ---- The projection over the committed 6 h fixture ----
    c.assertions("v1_cluster_history_6h.json", "the fleet sum projects every drawn value") {
        let history = try JSONDecoder().decode(ClusterHistoryResponse.self,
                                               from: try c.load("v1_cluster_history_6h.json"))
        let reading = ThroughputReading.project(history: history)
        // One engine row per ts, gen_tps 40.0 on each — the fleet's decode
        // total is that row's value, twelve times, oldest first.
        c.expect("v1_cluster_history_6h.json", "fleet decode totals: 12 points, each the 40 tok/s served",
                 reading.spark.count == 12 && reading.spark.allSatisfy { $0 == 40.0 },
                 "spark=\(reading.spark)")
        c.expect("v1_cluster_history_6h.json", "headline is the LATEST total, integer",
                 reading.headline == "40",
                 "headline=\(reading.headline ?? "nil")")
        c.expect("v1_cluster_history_6h.json", "run 2.0 reads as the whole count 2",
                 reading.running == "2",
                 "running=\(reading.running ?? "nil")")
        c.expect("v1_cluster_history_6h.json", "wait 1.0 reads as the whole count 1",
                 reading.waiting == "1",
                 "waiting=\(reading.waiting ?? "nil")")
        c.expect("v1_cluster_history_6h.json", "prompt 200 tok/s is under a kilo — no k",
                 reading.prefill == "200",
                 "prefill=\(reading.prefill ?? "nil")")
    }

    // ---- The gap half — synthesised, because no committed fixture has one ----
    c.assertions("synthesised", "a ts NO engine answered is a gap, never a summed zero", {
        let gaps = ThroughputTests.history(engines: [
            ThroughputTests.engine(ts: 100, gen: 10),
            ThroughputTests.engine(ts: 200, gen: nil),   // reported, value null
            ThroughputTests.engine(ts: 300, gen: 20),
        ])
        let totals = ThroughputReading.fleetTotals(gaps, for: .genTps)
        c.expect("synthesised", "null at 200: ABSENT from the totals, not a 0 between 10 and 20",
                 totals == [10, 20],
                 "totals=\(totals)")
        c.expect("synthesised", "headline follows the last ANSWERING ts (300's 20), never the last row",
                 ThroughputReading.project(history: gaps).headline == "20",
                 "headline=\(ThroughputReading.project(history: gaps).headline ?? "nil")")

        // Two DISTINCT engines (node-a:8001 + node-b:8001) answering the same
        // minute SUM into one fleet point — the decode rate of the fleet is
        // the rates of its engines added. (One identity twice at one ts is
        // NOT a sum: sortedByTime keeps the recorder's last word, which is
        // the 15-vs-25 leg below.)
        let two = ThroughputTests.history(engines: [
            ThroughputTests.engine(ts: 100, gen: 10, run: 1, wait: 0, prompt: 1_000),
            ThroughputTests.engine(ts: 100, gen: 15, node: "node-b", run: 3,
                                   wait: 2, prompt: 1_143),
        ])
        let paired = ThroughputReading.project(history: two)
        c.expect("synthesised", "two engines at one ts sum: 10+15 = the 25 tok/s headline",
                 paired.headline == "25",
                 "headline=\(paired.headline ?? "nil")")
        c.expect("synthesised", "run and wait sum ACROSS engines at their ts: 4 running, 2 waiting",
                 paired.running == "4" && paired.waiting == "2",
                 "run=\(paired.running ?? "nil") wait=\(paired.waiting ?? "nil")")
        c.expect("synthesised", "prefill sums too and reaches the mockup's compact rung: 2.1k",
                 paired.prefill == "2.1k",
                 "prefill=\(paired.prefill ?? "nil")")

        // Non-vacuity of the identity rule: the SAME engine (node-a:8001)
        // twice at one ts is NOT a sum — sortedByTime keeps the recorder's
        // last word (15), so the 25 above is two engines, never one doubled.
        let doubled = ThroughputTests.history(engines: [
            ThroughputTests.engine(ts: 100, gen: 10),
            ThroughputTests.engine(ts: 100, gen: 15),
        ])
        c.expect("synthesised", "one identity twice at one ts: the last word (15), not a sum",
                 ThroughputReading.project(history: doubled).headline == "15",
                 "headline=\(ThroughputReading.project(history: doubled).headline ?? "nil")")

        // An answered read with nothing readable is all-nil — the view's
        // no-data line, not a dash-shaped guess.
        let none = ThroughputTests.history(engines: [])
        let empty = ThroughputReading.project(history: none)
        c.expect("synthesised", "an empty answer projects ALL-nil, every value silence",
                 empty.headline == nil && empty.spark.isEmpty && empty.running == nil
                    && empty.waiting == nil && empty.prefill == nil,
                 "reading=\(empty)")
        let errored = ThroughputTests.history(engines: [
            ThroughputTests.engine(ts: 100, gen: 10)], error: "boom")
        c.expect("synthesised", "an error'd answer is the same silence, not its rows",
                 ThroughputReading.project(history: errored).headline == nil,
                 "an errored read still projected a headline")
    })

    // ---- Formatting rungs, executed ----
    c.assertions("synthesised", "the two formatters answer the mockup's rungs", {
        c.expect("synthesised", "integer rounds, never truncates (118.6 tok/s is 119)",
                 ThroughputReading.integer(118.6) == "119" && ThroughputReading.integer(40.0) == "40",
                 "integer(118.6)=\(ThroughputReading.integer(118.6))")
        c.expect("synthesised", "compact: 2143 -> 2.1k, 1000 -> 1.0k, 999 -> 999",
                 ThroughputReading.compact(2_143) == "2.1k"
                    && ThroughputReading.compact(1_000) == "1.0k"
                    && ThroughputReading.compact(999) == "999",
                 "got \(ThroughputReading.compact(2_143)) / \(ThroughputReading.compact(1_000)) / \(ThroughputReading.compact(999))")
    })
}

/// Declarations-only builders, so the gap legs name one field per row instead
/// of fifteen nils each. (Same shape as NodeReadingTests; Swift forbids
/// nesting these inside the function.)
enum ThroughputTests {
    static func engine(ts: Int, gen: Double?,
                       node: String = "node-a", port: String = "8001",
                       run: Int? = nil, wait: Int? = nil,
                       prompt: Double? = nil) -> ClusterHistoryPoint {
        ClusterHistoryPoint(ts: ts, n: 30, host: nil, node: node, port: port,
                            model: "org/sample-alpha", error: nil,
                            cpu_usage_pct: nil, cpu_temp_c: nil,
                            gpu_util_pct: nil, gpu_temp_c: nil,
                            gpu_power_w: nil, gpu_power_w_max: nil,
                            gpu_temp_c_max: nil, cpu_temp_c_max: nil,
                            mem_used_pct: nil, gpu_mem_used_mb: nil,
                            run: run, wait: wait, kv: nil,
                            gen_tps: gen, prompt_tps: prompt)
    }

    static func history(engines: [ClusterHistoryPoint], error: String? = nil)
        -> ClusterHistoryResponse {
        ClusterHistoryResponse(window: "1h", window_s: 3_600, axis: "window",
                               source: "recorder_ring", tier: 1, resolution_s: 60,
                               resolution: "1m", tier_summary: nil,
                               max_fields: [], since: 0, until: 1, node: nil,
                               hosts_included: false, engines_included: true,
                               hosts: [], engines: engines, note: nil,
                               error: error, speak: "", store: nil)
    }
}
