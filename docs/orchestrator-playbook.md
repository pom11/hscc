# The orchestrator PLAYBOOK.md

Every project orchestrator profile owns a `PLAYBOOK.md` in **its own profile
home** (`<hermes-home>/profiles/<project>-orch/PLAYBOOK.md`). It is the
orchestrator's standing brief: mission, state, proof rules, release
recipe, hard bans, operator rules, traps, what is easy to miss, card clauses, cluster notes,
Hermes features, and a changelog of its own edits.

## Lifecycle

- **Created once** by `flightdeck project new` (Step 6a profile
  provisioning) from the shipped template
  [`hscc-roles/playbook-template.md`](../hscc-roles/playbook-template.md),
  on both the create and exists paths. The profile-step detail reports one
  token per run: `created`, `kept`, or `failed:<why>`.
- **Upgrade path: `hscc-roles orch-sync`.** Homes provisioned before the
  playbook existed get their missing `PLAYBOOK.md` on the next
  `orch-sync` — through the same create-once writer, never a second one.
  An existing playbook (however edited) is answered `kept` byte-for-byte,
  and `--dry-run` only reports (`missing` / `kept`). The sync table and
  `--json` carry a `playbook` column/token. A sync whose target dir does
  not resolve to the home hermes would write is refused
  (`failed:home-mismatch`) — a stray caller can never seed a stranger's
  home.
- **Never rewritten.** The writer only creates — an existing playbook is
  `kept` byte-for-byte, whatever it contains. There is no refresh or merge
  mode, by design: the file belongs to the orchestrator, and a
  template-refreshing lifecycle run would silently delete the operator's
  instructions to their own orchestrator.
- **Never fatal.** An unwritable home yields a `failed:<why>` detail
  token; the project is still created. A re-run finishes what it can
  (the standard R5 repair posture).
- **Never in the repo.** The playbook lives only in the profile home — a
  second copy in the project repo would have a second owner, and they
  would drift.

## Seeded fields

The template fills `Repo` and `Board` from the project's registry row
(`hscc-project` registry). The registry carries no branch field, so the
`Branch` line ships as `fill in` — the writer never guesses a branch.
Everything else starts as `fill in`; it is the orchestrator's job to fill
its own playbook, and the `## Changes to this file` section records every
edit so the next orchestrator learns why a rule exists.

## Visibility

- **`hscc project playbook <name>`** prints the path and the text.
  `--check` prints the four facts — missing, over 8 KB, `fill in` left,
  days since last change — read-only, exit 0 for every readable outcome.
- **The `project playbooks` doctor row** sweeps the main orchestrator and
  every registry project with the same facts, from the ONE reader
  `hscc-roles/playbook_status.py`. WARN only, never FAIL.
- A card comment on a project card names that project's playbook path
  (`NESTED 10` wording: `Playbook: <path>` — the brief-comment builder must
  print the path `playbook_status.playbook_path(profile)` resolves, never a
  second derivation).

