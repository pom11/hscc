kind: Fixed
task: t_5655fdfd

- **A red merge-queue gate is no longer an evidence-free verdict.** The queue ran its gate, got a real failure report back, and then wrote down only `gate failed: <command>` — so a leg that went red inside the daemon and green from an interactive shell on the same head was undiagnosable after the fact. A red gate now keeps the last 200 lines of its output twice over: inline in the WARN log line (its first line unchanged, so every existing grep still lands), and in a per-attempt file under `~/.hscc/merge-queue/.gate-tails/<project>/`, pruned to the 10 newest per project and never written inside a worktree. An evidence write that fails is a WARN, never a changed verdict.
