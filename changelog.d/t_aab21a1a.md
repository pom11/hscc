kind: Changed
task: t_aab21a1a

- **The live-orchestrator rows now mean what the pane says.** The
  `orchestrators (N running)` table's `Tokens` cell still summed
  `input_tokens` alone for the REPL rows, so on one rendered pane two
  `Tokens` columns carried two definitions and the legend line
  (`in = full prompt = engine prompt_tokens_total`) asserted a
  definition the live rows did not satisfy. A REPL row understated
  its own prompt roughly 8-fold on a warm fleet (measured: 230 M
  plain input of a 1915 M full prompt). `_LIVE_TURNS` now sums
  `input + cache reads + cache writes` — the same quantity
  t_c766d8b1 made every other token cell on this pane — and the
  table grows a per-row `Cached` share rendered by the existing
  `cached_share()`. `/v1/projects`' `orchestrator.tok_in` carries the
  new full-prompt value through the existing name-passthrough;
  nothing decoded it before and nothing decodes it now — the only
  Swift consumer (`ProjectOrchestrator`) reads
  `profile/session/state/turn_s` only.
