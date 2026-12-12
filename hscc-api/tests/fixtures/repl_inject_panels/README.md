# repl_inject screen-scrape fixtures

Real `tmux capture-pane -p -J -t <pane> -S -40` outputs — exactly the
bytes the screen-scrape gate reads — captured 2026-12-12 and scrubbed.
Provenance per file:

* `clarify_dialog.txt` — a live 1.0.2 REPL of a throwaway tmux server,
  with the clarify ("… needs your input") panel rendered (answered, then
  closed).
* `slash_confirm_dialog.txt` — the same throwaway REPL showing the
  `/new` slash-confirm panel ("Type 1/2/3 …"), ESC-cancelled.
* `busy_midturn.txt` — the same throwaway REPL mid-turn (spinner +
  "type to redirect"), no dialog.
* `idle_clean.txt` — a clean idle operator REPL pane, captured
  READ-ONLY from the live server.

NOT here yet: an APPROVAL-panel capture. Five throwaway attempts on
2026-12-12 all auto-approved before a panel could render (1.0.2
smart-approval Guardian correctly judged every synthetic-scratch delete
request benign). The approval CLASS ships pinned by its render contract
in `../test_repl_inject_screen_scrape.py` (APPROVAL_PANEL) until a real
live-dialog pane can be captured — tracked on t_357a7cd6.

Scrub (public repo): user paths → `~`, profile names → `probe`/
`probe-orch`, model alias → `probe-model`, project names → `probe`,
session ids / long hex → zeros. **Dialog rows are kept VERBATIM — they
are the tested markers.**
Tests: `../test_repl_inject_screen_scrape.py`.
