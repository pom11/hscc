kind: Fixed
task: t_ab19aec5

* `project new` commits the ROADMAP.md it seeds when the repo it just
  created has no commits yet, so a brand-new project's repo is clean and
  the `project remove --purge` repo-guard no longer refuses a file the
  product itself wrote; a repo with existing history is left alone and
  the report says the seed is uncommitted.
