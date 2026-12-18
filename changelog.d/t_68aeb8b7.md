kind: Fixed
task: t_68aeb8b7

- **`address_guard` now scans banned private names on the TREE too.**
  The gate gap PR #1027 measured: a private project-lane name reached public
  `main` inside a tracked file, invisible to every gate, because
  `--names-file` was a message-mode flag only. `--tracked`/`--staged` now
  accept a caller-named names file (never a discovered default); hits report
  as `<file>:<line>: private name` with the VALUE withheld — no redactor
  can mask a name it would have to know. CI gains an advisory
  `Scan committed tree for private names` step (both triggers, its own
  `NAMES_GUARD_ENFORCE`, rc=2 fails even advisory) over a single shared
  `GUARD_BANNED_NAMES` materialisation; `.githooks/pre-commit` passes the
  operator's own names file when it exists.
