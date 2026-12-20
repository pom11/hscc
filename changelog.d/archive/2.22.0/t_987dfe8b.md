kind: Added
task: t_987dfe8b

* `hscc-roles`: new `project-skill <project> --to A[,B]` verb — fans the canonical
  `<project>-project` skill from the `<project>-orch` profile's skills tree
  (`--from DIR` overrides) into named worker profiles. Collision-guarded via
  `skill_guard.resolution` + `guard_write` (a name already resolving from another
  path is never duplicated), no-churn (an existing resolving copy is left alone
  unless `--force`, which moves it to `<profile>/skills-backups/` — never
  deletes), honors `skills.disabled` and the `.no-bundled-skills` opt-out,
  refuses with exit 2 before any write when the canonical is absent. Supply
  hook for the `Unknown skill(s)` worker-death class. 21 new tests
  (`hscc-roles/tests/test_project_skill.py`), all offline on tmp_path trees.
