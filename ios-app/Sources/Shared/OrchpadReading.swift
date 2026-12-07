import Foundation

// ---------------------------------------------------------------------------
// OrchpadReading.swift — the "Orchpad" surface's data half.
//
// `GET /v1/orchpad` projects the one configured orchpad pad into widget-safe
// item rows (`hscc_daemon/orchpad_pad.py`). This file is the ONE wire→surface
// projection: the iOS widget and the macOS widget (compiled by path) both
// read `OrchpadFeed`, so they cannot disagree about a row, its order or
// whether the pad answered at all.
//
// ORDER. The route keeps the pad's own order — the order the operator reads
// on the pad itself, where pinned items sit first (t_24bcd722). The surface
// draws that array verbatim: no sort, no fold. "Pinned first" is therefore a
// property of taking a PREFIX of the wire order, never of a client-side
// re-rank that would contradict the pad.
//
// NOTE TEXT. `notes` arrives already capped at 200 characters server-side
// (the route's hard rule). No surface re-wraps or re-trims that budget at
// projection time; a lineLimit is display clipping, never a second cap.
//
// NO RAW RESPONSE IS STORED. `OrchpadSnapshotStore` persists `OrchpadItemRow`
// values — id, title, note, boards, status and the two has_* booleans —
// never the decoded envelope and never the server's `speak` prose. There is
// no url field to store: the wire never ships one, only `has_url` says it
// exists, and a widget has no browser to open it with anyway.
// ---------------------------------------------------------------------------

/// One row the surface draws, flattened from `OrchpadItemLite` at projection
/// time. Codable (it is the STORED row type, §7), and it deliberately carries
/// no `url`, no `speak` and no raw envelope — encode cannot pick up a field
/// this struct never declares.
struct OrchpadItemRow: Codable, Equatable, Identifiable, Sendable {
    let id: Int
    /// The item's description, or "—" when the route sent none. An empty
    /// title row is a row that looks broken; a dash is honest.
    let title: String
    /// The item's note text as it arrived (already server-capped). "" when
    /// the item has no notes — a row without a note is common, not an error.
    let note: String
    let boards: [String]
    let status: String?
    let priority: Int?
    let due: String?
    let tags: [String]
    /// Only the derived booleans ride along: they say a notes field or a url
    /// EXISTS; the content itself is the detail view's job, which an
    /// extension does not have.
    let hasNotes: Bool
    let hasUrl: Bool

    init(lite: OrchpadItemLite) {
        id = lite.id
        title = OrchpadReading.nonEmpty(lite.description) ?? "—"
        note = lite.notes ?? ""
        boards = lite.boards ?? []
        status = lite.status
        priority = lite.priority
        due = lite.due
        tags = lite.tags ?? []
        hasNotes = lite.hasNotes == true
        hasUrl = lite.hasUrl == true
    }
}

/// The rows plus the envelope facts a caller may render. Empty items after a
/// successful fetch is a real answer ("the pad is clear"), never a failure;
/// `ok == false` is the opposite case and must never render as that answer.
struct OrchpadFeed: Codable, Equatable, Sendable {
    let items: [OrchpadItemRow]
    /// The pad's board names, verbatim from the envelope. A surface labels
    /// rows from here only when it looks a name up — it never invents one.
    let boards: [String]
    let count: Int
    /// The route's `ok`, defaulted to true when absent so an envelope that
    /// predates the flag keeps drawing (the MergeQueueFeed precedent).
    let ok: Bool

    static let empty = OrchpadFeed(items: [], boards: [], count: 0, ok: true)

    var isEmpty: Bool { items.isEmpty }

    /// True when the route answered `ok: false`. The widget draws this as
    /// offline/unavailable — a blind read must never look like a clear pad.
    var isUnavailable: Bool { ok == false }

    /// The ONE wire→surface projection: the route's order, verbatim, one row
    /// per item. The route already deduped multi-board items and built the
    /// subtasks index; re-ordering here would break the pad's own contract.
    static func from(_ payload: OrchpadLite) -> OrchpadFeed {
        let items = (payload.items ?? []).map(OrchpadItemRow.init(lite:))
        return OrchpadFeed(items: items,
                           boards: payload.boards ?? [],
                           count: items.count,
                           ok: payload.ok ?? true)
    }
}

/// Pure formatting and limit rules, executable outside WidgetKit — the
/// decode gate (`scripts/model_decode_check`) runs this file against the
/// committed scrubbed fixtures.
enum OrchpadReading {
    /// The card's cap: the large family shows AT MOST six rows (pinned
    /// first = the first six of the wire order). The smaller families show
    /// strictly less, never more.
    static let largeRowLimit = 6
    static let mediumRowLimit = 3
    static let smallRowLimit = 2

    static func nonEmpty(_ text: String?) -> String? {
        guard let text else { return nil }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    /// The Lock Screen inline line — `pinned first` never reaches this
    /// string; it is a count, nothing more.
    static func inlineLine(count: Int) -> String {
        count <= 0 ? "pad clear" : "\(count) on the pad"
    }

    /// The status band for a row: done is the only ok, an in-flight word is
    /// warn, and todo (or any future vocabulary) stays neutral. Unknown
    /// never fabricates a green.
    static func isDone(_ status: String?) -> Bool {
        status?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "done"
    }

    static func isInFlight(_ status: String?) -> Bool {
        let s = status?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return s == "doing" || s == "in_progress" || s == "review"
    }
}

/// Persists the last-known projection so an unreachable cluster keeps real
/// rows with their age instead of a blank tile. An empty feed is stored too:
/// a pad with no items is an answer, and pretending the last non-empty
/// snapshot is still current would invent work.
enum OrchpadSnapshotStore {
    static let storageKey = "hscc.orchpad.feed"

    struct Snapshot: Codable {
        let date: Date
        let feed: OrchpadFeed
    }

    static func save(_ feed: OrchpadFeed, at date: Date = Date()) {
        guard let data = try? JSONEncoder().encode(Snapshot(date: date, feed: feed)) else {
            return
        }
        SharedStore.suite?.set(data, forKey: storageKey)
    }

    static func load() -> Snapshot? {
        guard let data = SharedStore.suite?.data(forKey: storageKey),
              let snapshot = try? JSONDecoder().decode(Snapshot.self, from: data) else {
            return nil
        }
        return snapshot
    }

    static func lastKnown() -> (value: OrchpadFeed, at: Date)? {
        guard let snapshot = load() else { return nil }
        return (snapshot.feed, snapshot.date)
    }
}
