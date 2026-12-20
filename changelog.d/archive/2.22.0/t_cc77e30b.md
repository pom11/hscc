kind: Added
task: t_cc77e30b

* `hscc-roles`: role specs for the four un-specced worker lanes —
  `carrier-al-dev` (sandbox RC burn + 70659 CIP/battery arms, qa clone),
  `doc-writer` (docs-corrections B-lane, technical-writer clone),
  `ecofire-flows-worker` (F01-class code cards, worker clone),
  `release-engineer` (release cuts: bump/fold/tag/tap, devops-engineer clone).
  Each lane already exists as a live profile with a hand-written
  `profile.yaml`; the specs mirror those descriptions and the live
  `config.yaml` preloads, so the census
  (`test_every_hscc_owned_worker_profile_has_role_spec`) is green again and
  `hscc-roles generate` no longer skips the four.
