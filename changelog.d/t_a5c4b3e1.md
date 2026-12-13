kind: Fixed
task: t_a5c4b3e1

- **A marked orchestrator SOUL with a missing `config.yaml` was still
  re-templated** (reviewer follow-up nit on #988, measured). The Step 6a
  exists-path bare test was a disjunction — no `## Role:` marker OR no
  `config.yaml` — so a home whose SOUL carried the marker but whose
  config went missing counted as "bare", and the template writer
  regenerated its hand-written role body. The gate is MARKER-FIRST now:
  only a SOUL without the marker (or unreadable) is bare; a marked home
  is never re-templated, config present or not, and a marked home whose
  config is missing records its own keep-token instead. Config
  provisioning for a marked home stays a separate, additive question,
  never answered by the SOUL writer. The gate is also evaluated even
  when a caller passes no `template_report` — protecting a marked home
  is not a reporting feature.
