kind: Fixed
task: t_b5f68a1f

* hscc-dep-watcher: the generated stub now resolves `hscc_daemon` itself (target
  tree first, installed plugins dir as fallback), so a cron shell without
  PYTHONPATH — the shape only the daemon's launchd plist escapes — can no
  longer crash `ensure_cards` on its `board_pin` import. The 08:00 job failed
  10 consecutive passes this way while the watcher-side fix sat merged but
  unpulled in the checkout the stub pointed at (merged-not-live).
* install_dep_watcher.sh: install-time TARGET resolution prefers the
  brew-installed tree (`<brew --prefix hscc>/libexec/hscc/scripts`, which the
  formula ships whole) over the invoking checkout, so `brew upgrade` — the
  same event that redeploys `~/.hermes/plugins` — moves the live job. Source
  installs without the formula keep the checkout target.
---
kind: Verified
task: t_b5f68a1f

* Hermetic end-to-end test: installer-generated stub, EMPTY PYTHONPATH,
  tmp HOME, fake gh/hermes_cli/notifier — full card-creating pass records
  board=hscc, idempotency key, stamp and desktop delivery all under tmp; a
  negative control runs the pre-fix stub on the same tree and demands the
  original ModuleNotFoundError. 38/38 green in
  scripts/tests/test_install_dep_watcher.py + test_dep_pr_watcher.py on the
  hermes venv interpreter under a sealed HOME.
