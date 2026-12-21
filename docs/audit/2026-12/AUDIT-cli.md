# AUDIT — CLI + argparse (t_95a306d6)

**Status: DRAFT — work in progress.**

Read-only audit of the `hscc` CLI surface: command truth (dispatch tables vs
`COMMAND_HELP` vs reality), argument handling (hand-rolled dispatch + the
`flightdeck.cli` argparse lane), and exit codes vs reality. Card:
`HSCC-AUDIT-2026-12` child (parent `t_b87673cb`). NO fixes inside this card —
findings only.

Known and NOT re-reported as new: the missing `doctor` verb on a help surface
(RT-2, card `t_5fb4db31`, branch `rt-2-doctor-cli-t_5fb4db31`).

## Method

- Read: `hscc-cli/hscc_cli/__init__.py` (wrapper), `hscc_daemon/hscc.py`
  (dispatch + help tables), `scripts/hscc_cli_help_audit.py` (the repo's own
  help-surface auditor), and the `flightdeck.cli` argparse seam.
- Repros: pytest-only, live under this repo's `tests/` tree in this card's
  worktree, per the 12:5x safety directive — `subprocess.Popen`/`run`
  monkeypatched and asserted, `HSCC_STATE_DIR` sealed to a tmp dir, no
  `:4000`, no `~/.cache/sparkrun`, no real `~/.hscc`.

## Findings

(to be appended as confirmed)

## Findings NOT taken / rejected during verification

(to be appended)
