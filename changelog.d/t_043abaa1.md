kind: Fixed
task: t_043abaa1

* memori_byodb_compact: a `before=` ISO-datetime curtain on compact_facts (count, rows and refusal payload alike) finally makes a large store compactible — the 2000-pairwise cap met a 47k-fact single entity and no `entity=` value fits, so the tool was permanently unrunnable; sweep by re-running with an earlier `before=` until a window fits the cap.
* memori_byodb_compact: the over-cap refusal now reports per-entity counts of the filtered window, so a caller can see whether `entity=` is a lever at all before wasting a round-trip.
