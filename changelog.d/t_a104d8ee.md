kind: Fixed
task: t_a104d8ee

- **The merge-step draft guard threw away the SHA it needed to survive a
  lagging head read (AUDIT-merge-queue F1).** The fail-closed hold passed
  `pre_push_sha` read off the entry, but the direct post-push caller hands
  a FIFO entry, which never carries that field — so the held claim lost
  the one value `_pushed_head_read_state` needs to classify a lagging
  re-read as "stale", and the next tick false-released a validated claim
  as a foreign push. The hold now passes the `_settle_pushed_head`
  parameter, which carries the same value on both callers.
- **The 24 h wait-list expiry told a DRAFT it had red checks
  (AUDIT-merge-queue F2).** `_expiry_body` asserted "its checks never went
  green" and prescribed a re-add for every expired entry; `_pr_ready`
  refuses drafts, so a draft's checks are never scheduled and a re-added
  draft just re-enters the wait list to re-expire on the same budget. A
  draft now gets a body naming the draft as the reason and a reviewer as
  the way forward. The drop itself is unchanged — the entry leaves the
  queue either way.
