kind: Added
task: t_d5da9abd

* `hscc-roles`: role specs for the four unspecced copy-paste lanes —
  `api-contract-engineer`, `business-logic`, `devops`, `qa-engineer`. Each is
  a live profile dir with no tracked spec, so `generate` skipped it and the
  census guard named all four; each spec is named after its profile DIR and
  carries the LANE's own identity, not the source role's it was copied from.
  Minted with `author.create_role`, never a hand-copied profile dir; the
  roster goes 27 -> 31 specs, and nothing is deleted or retired.
---
kind: Fixed
task: t_d5da9abd

* `hscc-roles`: the `business-logic` lane now has a spec that carries the
  reviewer PR-state prohibition (9c9b717b). Its live SOUL is a copy that
  predates that commit, so the read-only review lane was running without the
  "never ready, queue or merge a PR" rule the #907 incident added to
  `reviewer` — a regeneration from the new spec restores it.
---
kind: Verified
task: t_d5da9abd

* census red reproduced at 61ac6a4b before the fix
  (`test_every_hscc_owned_worker_profile_has_role_spec` naming the four
  lanes), green after: the 97-item `hscc-roles/tests/test_generator.py`
  collection passes, and a mutation probe (hide one new spec) reddens it
  naming that lane.
* `hscc.py generate --hermes-home` run against a sandbox home OUTSIDE
  `~/.hermes`, seeded with the lanes' current live files: 31/31 generated,
  each lane's regenerated `## Role:` header and ops line name the lane,
  `business-logic` carries all 7 prohibition phrases (its live copy today
  carries 0), and `routing_description`, `skills.preload` and the `agent`
  block come out byte-equal to live — identity is the only change a deploy
  would make. The live profiles tree's `(mtime_ns, size)` fingerprint is
  unchanged across the run.