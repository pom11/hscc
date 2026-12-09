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
  lanes), green after. Two new pins hold the other half — each lane spec
  naming the LANE and never its source role, and `business-logic` carrying
  the 9c9b717b prohibition — so `test_generator.py` collects 97 -> 99 and
  the leg is 560 passed. Baseline at 61ac6a4b in the main checkout: 558
  collected, 2 failed — this census plus
  `test_rules_text_lives_only_in_the_generator_block`, which reddens only
  in that checkout because the probe walks its nested `.worktrees/`
  copies; both legs were run one pytest process per leg dir, and both new
  items are counted, not assumed (97 collected for the file alone).
* Mutation probes on a copy of `roles/`: hiding any one of the four specs
  re-adds exactly that lane to the census `missing` list, and three mutants
  (prohibition deleted from the review lane, `devops` identity reverted to
  its source role, a spec renamed back to the source) each redden their
  pin — 3/3, so neither pin is decoration.
* `hscc.py generate --hermes-home` run against a sandbox home OUTSIDE
  `~/.hermes`, seeded with the lanes' current live files: 31/31 generated,
  each lane's regenerated `## Role:` header and ops line name the lane,
  `business-logic` carries all 7 prohibition phrases (its live copy today
  carries 0), and `routing_description`, `skills.preload` and the `agent`
  block come out byte-equal to live — identity is the only change a deploy
  would make. The live profiles tree's `(mtime_ns, size)` fingerprint is
  unchanged across the run.