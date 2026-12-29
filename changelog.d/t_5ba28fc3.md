kind: Added
task: t_5ba28fc3

* holds (NESTED 07, design "Where it hooks in"): a card the dispatch gate
  holds stays READY and now surfaces a NAMED reason in all three places:
  `hscc status` (a "gate holds (ready, refused)" panel), `hscc kanban
  blocked` (a "gate-held cards" section, plus a `holds` key in `--json`),
  and the alert plane (one keyed alert per card held past 6 hours, posted
  through the same deduped feed as `hscc notify`). One reader,
  `hscc_daemon.gate_holds`, reads the carrier-0021 `dispatch_gated` event
  plane, so there is no second store; a board that cannot be read reports
  UNKNOWN, never zero. The alert body names the start of the hold, never a
  live age, so the feed's per-key dedupe keeps "one alert" to one.
  Laws: 16, red-first.
