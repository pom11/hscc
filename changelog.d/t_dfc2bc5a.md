kind: Fixed
task: t_dfc2bc5a

* `scripts/release_check.py` resolves its default `prior`/`prior2` tags from
  real git tag history (the 1st/2nd greatest full release tag strictly below
  current, version-sorted) instead of an arithmetic patch bump. The old
  `_bump_tag` fallback fabricated `v<major>.<minor-1>.99` for every
  minor-bump window — a tag that has never existed — so the documented
  default posture (`--current-tag v2.24.0`) 404'd at artifact download on
  every prior-consuming row. An untagged current (the runbook's
  "run before the tag is cut") resolves fine; too little history now raises
  a loud error naming `--prior-tag`/`--prior2-tag` rather than guessing.
  `_bump_tag` stays as the fixture-only helper its single remaining caller
  (`_fake_hermes_checkout`) needs, now documented as such.
