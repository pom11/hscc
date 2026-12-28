kind: Added
task: t_f3d6dbbc

* `hscc project status EFFORT` answers one effort in one command, text and
  `--json` from ONE source: one collector reads, the human surface only renders
  its dict, so the two renderings cannot disagree. It rolls up the effort's
  identity (parent, brief, the brief's first line as its goal, inherited
  resources), its **lanes** — one row per registry entry the effort `uses`, with
  that board's cards per state — the **holds** the dispatch gate has put on
  those boards (read through the one `gate_holds` reader, rendered in the one
  line shape, and only ever asked about the effort's own boards), and its
  **decisions**. Nothing reads as zero when it could not be read: an entry with
  no `board`, a board that cannot be opened, a hold reader that raises and the
  not-yet-existing decisions store each answer `UNKNOWN` / `not wired` and name
  the fault. A non-effort node and an unknown name are refused, naming what was
  asked for and what it actually is.
