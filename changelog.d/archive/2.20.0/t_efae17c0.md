kind: Fixed
task: t_efae17c0

- **`tests_gateway` probes and `smoke_cli` seed through the 1.0.2 public
  write verb again — they had been silently dead.** All three
  `append_messages_batch` call sites (`probe_04_e2e_continuum.py` x2,
  `smoke_cli.py`) hit the verb 1.0.2 retired from the `hermes_state.SessionDB`
  compat shim, so the probes that exist to prove session continuity
  end-to-end raised `AttributeError` on their first seed. CI never saw it:
  the `hscc-api` leg is one pytest process over `hscc-api/tests`, and
  pytest's default pattern never collects `probe_*.py` / `smoke_cli.py`.
  Same port PR #949 applied to the leg's seeders —
  `open_persistence(profile_scope(home=…))` +
  `store.messages.append_batch(...NewMessage.from_live(m)...)`.
  `smoke_cli.py` additionally no longer hardcodes a `sys.path` into a
  long-deleted worktree (it failed at import, before ever reaching the
  retired verb) and takes its scratch home from `SMOKE_HOME`.
