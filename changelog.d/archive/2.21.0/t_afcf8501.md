kind: Fixed
task: t_afcf8501

- **A merge-queue landing now wakes the orchestrator** (t_afcf8501). The
  queue's own squash-merge wrote only its JSON ledger, so no
  `task_events` row existed, the orch-waker scan stayed silent, and every
  landing needed a human message before gate re-checks ran (measured
  2026-12-12/13). A landing now appends a `queue_landed` event to the
  project board's card through the sanctioned board write door, and the
  waker's scan/describe surface learned the new kind — delivery rides the
  SAME single hermes-inject driver onto the board's live orch pane as a
  card completion, never a second driver (the gateway wake-claim dedupe
  deliberately does not cover this kind: no Hermes notifier emits it, and
  a gateway notify+wake subscription may not second-drive a pane-backed
  orchestrator, 2026-11-23 posture).
