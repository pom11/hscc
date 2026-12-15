kind: Added
task: t_cfd0d762

`hscc project remove --purge --apply` retires a project for real. Plain
`remove --apply` stays registry-entry-only (unchanged); the W2 e2e showed it
leaves the board, the `<name>-orch` profile tree, the waker `orch_map` entry
and the merge-queue entry behind — an orphan board that stays wakeable. The
purge runs five reported steps, each idempotent, in this order: archive the
board via hermes' own `kanban_db.remove_board` (never a hand-rolled rmtree),
delete the `<name>-orch` profile via `hermes profile delete --yes` (the same
verb `project new`'s rollback uses), drop the board's `orch_map` entry in
`~/.hscc/orch_waker.json`, drop the project's merge-queue entry (under the
queue's own file lock), and remove the registry entry LAST — a crash
mid-way leaves a still-registered project repairable by `project repair`,
never an orphan. Dry-run (no `--apply`) enumerates exactly what is present, and a lookup that
fails reports `unknown` rather than a guessed yes/no. Guards: a repo with
uncommitted changes is refused before anything is touched, and a project
whose board is `default` can never be purged. If any step fails, the
registry entry is deliberately NOT removed — a half-retired project stays
registered, and therefore repairable by `project repair` or a re-run. The
repo and the Telegram topic still survive by stated design. New daemon
primitives: `orch_waker.drop_orch_map_entry` and
`merge_queue.drop_project_state`.
