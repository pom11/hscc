kind: Fixed
task: t_7f3acbcb

* memori_byodb prefetch: every recalled entry now renders its stored date (`[YYYY-MM-DD HH:MM]` prefix), a mild recency re-rank (score x (1 + 0.25e^-age/3d) over a 3x candidate window, `HSCC_MEMORI_PREFETCH_RECENCY=0` restores engine order) keeps stale near-duplicates from topping fresh state, and an INFO log records each turn's query excerpt (len + sha8 + head/tail) — the 06:5x/07:1x identical-block incident was un-diagnosable after the fact because nothing logged what reached `prefetch()`
---
kind: Verified
task: t_7f3acbcb

* replay of the two measured orch turns' FULL persisted queries through the plugin path on a `.backup` copy of the live store yields DISTINCT, topically-correct blocks — the suspected query-path collapse (prefix/template/truncation) is refuted for those inputs; measured laws instead: engine ignores query content past ~2000 chars (byte-identical top-5 incl. scores for pairs differing only beyond the cut), long template prefixes pull top-3 together, and the undated content-only block renders byte-identical text whenever two turns touch one fact cluster. Read-only probes: live DB never written (docs/audits/memori-recall-identity-t_7f3acbcb.md)
