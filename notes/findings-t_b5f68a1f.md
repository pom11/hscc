# t_b5f68a1f — dep-watcher ModuleNotFoundError: findings
- Live job id is 1787cffc117a (card title id 9479b906d073 is hscc-escalate-watcher, healthy).
- 10 consecutive 'script failed' runs 2026-12-13..22 in ~/.hermes/cron/output/1787cffc117a/.
- Traceback: live ~/dev/hscc/scripts/dep_pr_watcher.py line 213 'from hscc_daemon import board_pin' -> ModuleNotFoundError.
- Root cause: live checkout is a pure stale pull; self-locate fix 4ba2764c4d (#1016) is merged on origin/main but not pulled on this host.
- Trigger: dep-bump PR #991 (label needs-cluster-check) made passes non-idle -> ensure_cards reached.
- brew formula hscc 2.22.1 IS installed and DOES ship scripts/ + hscc_daemon/ under /opt/homebrew/opt/hscc/libexec/hscc.
- Decision: TARGET prefers brew tree (libexec/hscc/scripts), fallback checkout; stub resolves hscc_daemon itself (target root, then baked plugins dir) so a stale target can never crash on the import again.

