kind: Fixed
task: t_6bd1b1b1

* `project new`: a FAILED ROADMAP.md seed commit no longer reports the
  roadmap step as `ok` — it fails the run. The untracked seed such a
  failure leaves is exactly what `project remove --purge`'s repo guard
  refuses the only exit verb on, so reporting ok hid a deterministic
  trap (AUDIT-project-provisioning F1, the W2-1 law one step earlier).
* `project remove --purge` now drops the board from the waker's STATE
  document too (`orch_waker.drop_board_state`, the real
  state-directory file, not a config sibling production never writes):
  a retired board's failure counter used to survive and hand a
  re-created board of the same slug a dead backoff window on its very
  first wake (F2).
* `project new` rollback: a profile-delete that reports failure is
  checked against a fresh `hermes profile list` before claiming a
  leftover — hermes removes the home before its typed
  identity-settlement exit, so an rc-only verdict lied about profiles
  that were already gone (F3, PR #1022's purge-side look, now
  same-seam on the rollback).
