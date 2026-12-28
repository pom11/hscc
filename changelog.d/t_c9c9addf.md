kind: Added
task: t_c9c9addf

* `hscc project playbook <name>` prints an orchestrator's PLAYBOOK.md path
  and text; `--check` reports the four facts — missing file, over 8 KB,
  count of `fill in` left, days since last change. Read-only, always exit 0.
* New doctor row `project playbooks` sweeps the main orchestrator and every
  registry project with the same four facts from the one reader
  (`hscc-roles/playbook_status.py`) — WARN only, never FAIL: a playbook is
  the operator's calendar, never an install blocker.
* 20 new cases: each of the four findings and a clean file (hscc-roles),
  the CLI surface incl. never-writes (hscc-project), and the doctor wiring
  incl. the no-root declaration and the seam-fence (hscc-bootstrap).
