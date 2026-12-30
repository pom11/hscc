kind: Fixed
task: t_ed79b832

* A mistyped daemon config value can no longer stop the daemon. All 68
  module-level guard settings now parse through one validated reader: a
  bad value (e.g. "60s" for a number) logs ONE WARN naming the setting
  and keeps its default, instead of raising at import and crash-looping
  the whole daemon. Non-finite values ("nan", "inf") count as bad — a
  nan threshold silently disables every guard that compares against it.
