import Foundation

/// Orchpad widget decode + projection checks (card t_8a89a2c4).
///
/// Fixtures are SCRUBBED GENERIC ('Sample item N', board-1/board-2, pad-a in
/// the speak line only) — the same vocabulary the route's own Python tests
/// commit (t_24bcd722). `v1_orchpad.json` is the route's healthy envelope
/// with all 15 keys per item, key set unconditional; `v1_orchpad_not_ok.json`
/// is the degraded answer — the SAME six keys with empty collections.
func checkOrchpadWidget(_ c: DecodeCheck) {
    c.check(OrchpadLite.self, "v1_orchpad.json", "OrchpadLite (GET /v1/orchpad)")
    c.check(OrchpadLite.self, "v1_orchpad_not_ok.json", "OrchpadLite degraded (ok: false, six keys)")

    c.assertions("v1_orchpad.json", "the projection keeps the wire order verbatim") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad.json"))
        let feed = OrchpadFeed.from(payload)

        c.expect("v1_orchpad.json", "4 items, count and boards preserved",
                 feed.items.count == 4 && feed.count == 4
                    && feed.boards == ["board-1", "board-2"] && feed.ok,
                 "items=\(feed.items.count) count=\(feed.count) boards=\(feed.boards)")
        c.expect("v1_orchpad.json",
                 "order is the wire's own (11, 5, 8, 2) — no client-side sort",
                 feed.items.map(\.id) == [11, 5, 8, 2],
                 "ids=\(feed.items.map { $0.id })")

        let first = feed.items[0]
        c.expect("v1_orchpad.json",
                 "has_notes/has_url arrive as booleans and stay booleans",
                 first.hasNotes && first.hasUrl
                    && feed.items[1].hasNotes == false && feed.items[1].hasUrl == false,
                 "id11 hasNotes=\(first.hasNotes) hasUrl=\(first.hasUrl)")
        c.expect("v1_orchpad.json", "a null notes row projects to an empty note, never a guess",
                 feed.items[1].note == "" && first.note == "Sample note for item eleven.",
                 "id5 note=\(feed.items[1].note.prefix(20))")
        c.expect("v1_orchpad.json",
                 "done is the only ok band; doing/review are in-flight; blocked is neither",
                 OrchpadReading.isDone("done") && !OrchpadReading.isDone("todo")
                    && OrchpadReading.isInFlight("doing") && OrchpadReading.isInFlight("review")
                    && !OrchpadReading.isInFlight("blocked") && !OrchpadReading.isDone("blocked"),
                 "status vocabulary drifted")
        c.expect("v1_orchpad.json", "the row cap is 6/3/2 across the families",
                 OrchpadReading.largeRowLimit == 6 && OrchpadReading.mediumRowLimit == 3
                    && OrchpadReading.smallRowLimit == 2,
                 "caps drifted")
    }

    c.assertions("v1_orchpad_not_ok.json", "an ok:false answer is data that says 'unavailable'") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad_not_ok.json"))
        let feed = OrchpadFeed.from(payload)
        c.expect("v1_orchpad_not_ok.json",
                 "degraded envelope: ok false, empty items — isUnavailable, never 'clear'",
                 feed.isUnavailable && feed.isEmpty && feed.count == 0,
                 "ok=\(feed.ok) count=\(feed.count)")
    }

    c.assertions("v1_orchpad.json", "the STORED shape is the row type, never the raw envelope") {
        let payload = try JSONDecoder().decode(OrchpadLite.self,
                                               from: try c.load("v1_orchpad.json"))
        let feed = OrchpadFeed.from(payload)
        let roundTrip = try JSONDecoder().decode(OrchpadFeed.self,
                                                 from: try JSONEncoder().encode(feed))
        c.expect("v1_orchpad.json", "feed encodes and decodes back equal (snapshot round-trip)",
                 roundTrip == feed, "stored rows drifted")

        // §7: a raw JSON blob with a `url` key must not be able to grow the
        // stored row type — re-encode bytes off the decoded value never
        // mention a url, only hasUrl says one exists.
        let bytes = try JSONEncoder().encode(feed)
        let text = String(decoding: bytes, as: UTF8.self)
        c.expect("v1_orchpad.json", "stored bytes carry hasUrl, never a url value",
                 text.contains("hasUrl") && !text.contains("\"url\":"),
                 "stored shape gained a url field")
        c.expect("v1_orchpad.json", "stored bytes never carry the speak prose",
                 !text.contains("speak"), "stored shape leaked server prose")
    }
}
