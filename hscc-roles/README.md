# hscc-roles

The role framework. Each role is a spec file (`roles/<name>.yaml`); a generator
builds it into a Hermes profile with a **layered SOUL** (shared base character +
role disposition + thin operational facts) and the full Hermes toolset **minus
cluster control** — only the main orchestrator can change cluster shape.

## When you touch it

New role specs / SOUL layering / the orchestrator-provisioning layer. A role is
data: mint one with `create`, adjust it in `roles/<name>.yaml`, rebuild with
`generate`.

## CLI (`hscc.py`)
```
hscc.py generate [--hermes-home DIR]
                            # build all profiles from specs → ~/.hermes/profiles/
hscc.py create <name> "…"   # author a new role on demand, and print the exact
                            # git add/commit that keeps it (see Provenance below)
hscc.py list                # roles + whether a profile exists, then the spec
                            # coverage census (exit 1 if a live worker profile
                            # has no spec)
hscc.py validate            # validate every role spec (load + required fields)
hscc.py autonomy [on|off]   # the ~/.hscc/autonomy master flag
hscc.py orch <project|main-name> [--registry P] [--hermes-home DIR]
                            # ensure a project's orchestrator profile exists
hscc.py orch-all [--registry P] [--hermes-home DIR]
                            # ensure an orchestrator for EVERY registry
                            # project + the ONE main orchestrator (idempotent, bulk)
hscc.py orch-sync [--dry-run] [--only A,B] [--skills-source DIR] [--json]
                  [--hermes-home DIR]
                            # re-render every live <project>-orch SOUL + add the
                            # shared orchestrator skill pack (never config)
hscc.py reasoning-sync [--dry-run] [--json] [--hermes-home DIR]
                            # set agent/delegation reasoning_effort in every
                            # live profile from the applied template's policy
hscc.py provision-check [--registry P] [--profile NAME] [--json]
                            # per-profile effective memory provider / char
                            # limit / compaction cap / summarization endpoint
```

## Targeting another hermes home (`--hermes-home`)

The five profile-**writing** commands (`generate`, `orch`, `orch-all`,
`orch-sync`, `reasoning-sync`) take `--hermes-home DIR`: the profiles root
becomes `<DIR>/profiles`. It is an **assertion, not a hint** — the command
points the process at `DIR`, then asks hermes' own resolver where it will
actually write and refuses (exit **2**, stdout empty, nothing written) if the
answer is not `<DIR>/profiles`.

Do not substitute `HERMES_HOME` for the flag. Hermes resolves a `HERMES_HOME`
that lives *under* `~/.hermes` back to the **live** root
(`hermes_constants._hermes_root_of`), so a throwaway home in a Hermes scratch dir
silently writes the operator's tree — which is how t_10ccaf80's acceptance run
lost keys on 45 live profiles while reporting success. Worse, one run resolves
*two* roots: the native writer uses `get_profile_dir`, skill seeding uses
`rolelib.PROFILES_DIR`, and they can disagree.
`rolelib.assert_profile_root(expected)` checks **both**, and is what the flag
calls; call it yourself before any new profile-writing entry point.

A plain bootstrap passes no flag: nothing is applied, nothing is asserted, and
the target stays the ambient home.

**What the flag moves, and what it does not.** A sync also *reads*, and a read
that stays behind is the same incident wearing a different hat — a "sandboxed"
run that copies the operator's real skill tree into a throwaway profile is still
touching the operator's tree:

| root | default | moved by `--hermes-home DIR`? |
|---|---|---|
| profiles written | `<hermes-home>/profiles` | yes — that is the flag |
| `orch-sync` shared skill pack (`--skills-source`) | `<hermes-home>/skills` | **yes** → `DIR/skills`; an explicit `--skills-source` always wins |
| `reasoning-sync` policy (`$HSCC_REASONING_POLICY`) | `~/.hscc/state/reasoning_policy.json` | **no** — cluster-global config, deliberately outside the hermes home |

So a sandboxed `orch-sync` reads `DIR/skills` and needs the pack to be there; if
it is not, every skill is reported under `skills_missing_source` rather than
quietly borrowed from the operator. The policy file is the one input a sandboxed
`reasoning-sync` still shares with the operator: point
`HSCC_REASONING_POLICY` at a temp file to isolate it too.

## Per-project orchestrators (`orchestrators.py`)

**One project = one orchestrator profile + one long-lived session + one memory
+ one kanban board.** The boards already exist; `orchestrators.py` adds the
profile+session layer. The project list comes from the registry file —
`~/.flightdeck/registry.yaml`, the hscc-project home directory (never a
hardcoded list; override with `--registry PATH` or `HSCC_REGISTRY`).

Conventions (do not invent alternatives):
- orchestrator profile: `<project>-orch`   (e.g. `ecofire-app-orch`)
- long-lived session:   `<project>`         (`hermes -p <P>-orch chat --continue <P>`)
- board:                the project's existing board from the registry
- main orchestrator:    the name stored at bootstrap (default `general`),
                        used as its profile, session and board slug (repo=None)
                        — the DEFAULT when no project is specified. The
                        legacy catch-all (`general-orch` / `general` /
                        `default`) still resolves when named explicitly.

Importable entry points (the HSCC API imports these):
- `main_orch.main_name()` / `main_profile()` / `main_board()` → the ONE main
  orchestrator stored at bootstrap (default `general`); no hardcoded profile.
- `orchestrators.resolve_orchestrator(project=None, path=None)` →
  `{"project","profile","session","board","repo-or-None"}`; raises
  `UnknownProjectError` for an unknown project.
- `orchestrators.ensure_orchestrator(project=None, base_identity=..., path=None)`
  → idempotent; re-running is a no-op and never clobbers an existing profile's
  memory or sessions. Built on the same `generator.generate_profile` machinery
  as the shipped role profiles (fresh EMPTY memory store — a per-project
  orchestrator NEVER inherits a shared role's cross-project memory). The
  profile's SOUL states its project, repo path, and board from the registry,
  and carries the kanban + delegation toolsets an orchestrator needs.

Provision one with `hscc.py orch <project>`; provision the whole registry at
once with `hscc.py orch-all` (bootstrap calls it during install). Verify the
result with `hscc.py provision-check`.

### Migrating an existing install (`migrate_main.py`)

The main orchestrator replaces both legacy identities, and nothing is deleted:
`orch-all` creates the main profile when it is missing, copies the legacy
catch-all's `memories/` and `sessions/` into it (per file, only where the
destination has no such path — the main profile always wins and the source is
never moved or deleted), and marks both the legacy catch-all and the legacy
cluster-wide role retired in their SOULs ("retired — use `<main>`"). `generate`
stamps the legacy cluster-wide role retired on every run, so a regeneration can
never re-mint a competing authority. The step is idempotent: a second run is a
byte-identical no-op. Config files are never rewritten by the migration; the
generator's existing YAML merge keeps every operator key.

## Roster (`roles/`)

A full org (31 specs): orchestrator (retired legacy profile), architect, coder,
**reviewer**, qa;
backend/frontend/devops/security/data engineers; ml-engineer, ml-researcher,
data-scientist; **ios-engineer**, **ecofire-bc-engineer**,
**ecofire-pontaje-engineer**; product-manager, technical-writer, ux-designer;
financial-analyst, business-analyst, market-researcher, **marketing**;
content-writer, social-media-manager, project-manager; worker. The four
**alias lanes** — **api-contract-engineer**, **business-logic**, **devops**,
**qa-engineer** — are separate specs with their own identity text, named after
the live profile dirs they serve; they are NOT shorthand for the source role
they were first copied from. `ls roles/` is
the census. New roles are minted with `create` — the roster is data, not code.

`coder` blocks finished work for review; `reviewer` adversarially checks
diff + tests + spec and approves only when all three pass (powers the WS4
`auto_review` gate). Profiles are build artifacts (not tracked) — regenerate
with `generate`.

### Provenance: a spec that exists is not a spec that survives

`ls roles/` is the census, but `ROLES_DIR` is *whatever checkout the CLI
imported from* — and the fleet's own ops block tells an orchestrator to mint
from the deployed copy (`~/.hermes/plugins/hscc-roles/hscc.py create …`), which
is not a git working tree. A spec minted there is data with no home: the next
re-sync of the deployed plugin dir from the repo restores the tracked specs and
silently drops the untracked one, while `~/.hermes/profiles/<name>/` — outside
that tree — survives. That is how `marketing` was orphaned (t_f2630ca3): the spec
existed for ~6 hours and every filesystem-reading check said healthy, because the
loss was already scheduled.

So `create` never just says "spec written". It prints the two commands that make
it durable (`git -C <repo> add hscc-roles/roles/<name>.yaml`, then the commit),
or — when the tree it wrote into is not the tracked repo at all — says plainly
that the role is temporary until the file is copied into the checkout and
committed. `hscc.py list` then censuses both halves on any host: a
worker-signature profile with **no spec** (exit 1, the same condition the
`hscc-roles` leg asserts) and a spec **present but absent from `git ls-files`**
(a warning, because minting ahead of the commit card is the documented flow). The
orphan half reuses `role_soul_check`'s `has_spec` rows — one predicate for the
doctor, the leg and this census, never a second one.

## Role SOUL drift (`role_soul_check.py`)

`generate` loops over **specs**, so a profile dir that was copy-pasted from
another one keeps the SOURCE's identity and nothing notices: the live
`ecofire-pontaje-engineer` ran its whole life under `## Role:
ecofire-bc-engineer` while its spec existed and
`test_every_hscc_owned_worker_profile_has_role_spec` was green — an existence
test cannot see identity drift. `role_soul_check.py` reports what an existence
test cannot: a `## Role:` header that disagrees with its profile dir name or
with `roles/<name>.yaml`, a missing/invalid spec, and any `## ` heading
`compose_soul()` cannot emit (a hand-patched block the next `generate` drops —
fold it into the spec's `identity` first).

A heading sweep, though, is blind to the worse case: a hand-patched **paragraph
under an emittable heading** keeps every row clean while the next `generate`
deletes the sentence. So the check also runs a **content pass** — it composes
what `generate` WOULD write (`compose_soul` of the profile's own spec +
`base-identity.md`) and positionally diffs the live SOUL against it, reporting
the lines `generate` would delete. Surviving means sitting inside an `equal`
opcode of `difflib.SequenceMatcher`, never "this text appears somewhere in the
document", so a duplicated line cannot hide a patch. Each differing line is then
classified so the report stays triageable: the copied `## Role:` identity
(replacing it is the repair), the named shared/prod sandbox inventory
(t_8d22ec81 ruled it must not come back, so its removal is intended), and lines
that only rewrap/reorder/duplicate text `generate` already writes. Only a line
whose content appears nowhere in the composed text is a problem — and because
that classification is a judgement, the lines it excludes are still printed with
their line numbers. Sandbox-shaped identifiers are masked to `<sandbox>` in every
surface: the line worth quoting is the one naming the operator's sandboxes, and a
`doctor --json` paste must not become the leak. Full reasoning and the live
fleet's numbers: [docs/audits/content-loss-list-t_5b362400.md](../docs/audits/content-loss-list-t_5b362400.md).

It is a **reporter, not a pytest assertion**. Live profile state belongs where
a fault is surfaced to the operator: `doctor_role_soul.py` registers it as a
non-fatal WARNING in the bootstrap doctor (`hscc-bootstrap/doctor.py`, which
`bootstrap.sh` runs as its preflight gate). The repair — `hscc.py generate`
re-stamps every generated profile and rewrites live profile state — is an
operator action the check deliberately never takes.

Orchestrator-family SOULs are excluded by design: `orchestrators.py` stamps a
per-project orch with the name of the SHARED spec it passes (the legacy
catch-all legitimately carries `## Role: orchestrator`), so judging it by dir
name would red-flag a layout that is correct by construction.

## How to test / Links

`tests/` — from this dir: `python -m pytest tests/ -q`.
Links: [registry + boards → hscc-project](../hscc-project/README.md) ·
[daemon escalation](../hscc_daemon/README.md)
