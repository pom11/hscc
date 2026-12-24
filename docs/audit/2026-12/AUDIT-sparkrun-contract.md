# AUDIT — sparkrun contract: host-resolution + fleet-transport surface as hscc consumes it

Card: t_4ceebcce (HSCC-AUDIT-2026-12 sibling set, lineage parent t_b87673cb)
Mode: READ-ONLY. No fixes; findings only, each with file:line + business-logic
statement + repro + severity + CONFIRMED/UNVERIFIED.

## Method

1. **Runtime contract identification (read-only).** The sparkrun hscc actually
   talks to is resolved exactly the way `hscc_daemon.sparkrun_bin` resolves it:
   `~/.local/bin/sparkrun` (symlink) →
   `/Users/<operator>/sparkrun/.venv-sparkrun-041/bin/sparkrun`, whose shebang names
   the venv python; the venv's dist-info reads
   `sparkrun-0.4.2.dist-info`, an **editable install** whose `.pth` points at
   `/Users/<operator>/dev/sparkrun-041-verify/src`. So the authoritative runtime
   source is that checkout @ `d863e59e`, version **0.4.2** — not the
   `sparkrun-next` checkout (0.4.0) and not the venv's stale name
   (`-041`). No sparkrun code was executed and no fleet call was made during
   this audit; all of the below is static comparison plus offline repros.
2. **Surface enumeration.** Every hscc-side consumption of sparkrun was
   inventoried into two planes:
   * the **structured plane** — one inline script
     (`hscc_daemon/health.py:254` `_SPARKRUN_STATUS_SCRIPT`) that runs under
     sparkrun's own venv python and prints
     `ClusterStatusResult.to_dict()` JSON, consumed by four readers
     (`_sparkrun_workloads` health.py:347, `_sparkrun_created_map` health.py:5405,
     `_sparkrun_cluster_status`/launch_guard health.py:5492,
     `node_pause_exec` — its own copy);
   * the **CLI plane** — argv shell-outs: `run`/`stop` (serving.py builders),
     `status [--cluster] --json` and `cluster default --json`
     (hscc-bootstrap/doctor.py), `cluster list --json` / `cluster monitor
     --json` (hscc-cluster/clusterlib.py, hscc_daemon/cluster_live.py),
     `proxy start|stop` (hscc-cluster/cluster_template.py).
3. **Symbol-by-signature diff.** Each imported symbol / argv shape was checked
   against the 0.4.2 runtime definitions.
4. **Repros** live under this repo's `tests/` tree only (AUDIT LAW 13:1x), run
   with `subprocess.Popen`/`run` stubs asserted-called; nothing in
   `~/.cache/sparkrun`, `:4000`, or `~/.hscc` is touched.

## Contract surface — verified intact

All five symbols `_SPARKRUN_STATUS_SCRIPT` imports exist in 0.4.2 with
compatible signatures:

| hscc call (health.py:254-271) | 0.4.2 definition |
|---|---|
| `SparkrunConfig()` (no args), `.cache_dir`, `.default_hosts` | core/config.py:149, 192, 219 |
| `get_config_root()` | core/config.py:77 (v optional) |
| `ClusterManager(get_config_root())` | core/cluster_manager.py:622 `(config_root: Path)` |
| `resolve_hosts(None,None,None,mgr,config.default_hosts)` | core/hosts.py:154 — 5 positional params, same priority chain |
| `build_ssh_kwargs(config)` | orchestration/primitives.py:55 |
| `api.status(hosts, ssh_kwargs=...)` | api/_status.py:22 (`hosts` positional; `ssh_kwargs` kw) |
| `classify_cluster_status(snapshot, cache_dir=…, host_list=…)` | core/cluster_manager.py:1172 — kw-only, matches |

Job-metadata keys hscc reads from `meta` (`recipe`, `port`, `started_at`) are
still written by 0.4.2 (orchestration/job_metadata.py:664/717/679). CLI flags
hscc emits (`stop` recipe+`--hosts/--port/--served-model-name/--tp`,
`stop --all --cluster`, `run … --cluster --hosts --port --no-follow --ensure`,
`status --cluster --json`, `cluster default --json`,
`proxy start --port --cluster`, `proxy stop`) all exist on the 0.4.2
click surface (`cli/_common.py:1483 host_options`, `cli/_stop_logs.py:50`,
`cli/_run.py:157-158`, `cli/_cluster.py:804/972`, `cli/_proxy.py:58`).

## Findings

### F1 — solo-entry id key drift: consumer reads `cluster_id`, 0.4.2 emits `workload_id` — CONFIRMED

* **file:line** — consumer: `hscc_daemon/health.py:629`
  (`cid = entry.get("cluster_id", "?")`); producer:
  `/Users/<operator>/dev/sparkrun-041-verify/src/sparkrun/core/cluster_manager.py:601`
  (`{"workload_id": entry.cluster_id, ...}` in
  `ClusterStatusResult.to_dict`).
* **Business-logic statement** — Every standalone (solo) workload in the
  daemon's fleet view loses its identity: `_sparkrun_workloads()` maps it to
  `container="?"` and, when the job metadata carries no recipe label, to
  `name="? (host)"`. The function's own contract
  (health.py:610-617 — "`container` carries the job/cluster id") is violated
  for 100% of solo entries on the runtime 0.4.2.
* **Root cause** — the fork's public-API rename commit `bba61557`
  ("Rename the workload identifier to workload_id on the public API and wire")
  changed the emitted key. The port was **half-applied in hscc**:
  `node_pause_exec.py:184` was migrated and reads both spellings
  (`entry.get("workload_id") or entry.get("cluster_id")`), and its docstring
  (:149-152) documents the rename explicitly — but `health.py:629` was missed.
* **Repro** — `tests/test_sparkrun_contract_solo_id_t_4ceebcce.py`: feeds the
  exact 0.4.2 to_dict() shape (solo entry keyed `workload_id`) into
  `health._workloads_from_cluster_status`; asserts the workload carries the
  id. Red on main: `container == "?"`.
* **Severity** — MEDIUM. Display/reporting plane only: the `workloads` list
  feeds `cluster_render.py:260`, `recover.py:252`, `hscc.py:1294` — all
  name-substring or count consumers, no id matching; recovery matching keys on
  the recipe/model name from `meta`, which is unaffected. No crash, no
  fail-open. But an operator reading `hscc status` during an incident sees
  `? (192.0.2.x)` for every standalone container.

### F2 — launch_guard reads the same stale `cluster_id` key — CONFIRMED

* **file:line** — consumer: `hscc_daemon/launch_guard.py:160`
  (`"cluster_id": entry.get("cluster_id")`); producer: as F1.
* **Business-logic statement** — The A2 one-vLLM-per-host guard reports
  `cluster_id: None` for solo foreign workloads in its refusal detail
  (health.py:5510 `_guard_launch_or_refuse` → notification payload). The
  block decision itself keys on `port` (launch_guard.py:224-227), which is
  unaffected — so the guard still protects the GPU, but the refusal that tells
  an operator WHICH workload is holding the host names nobody.
* **Severity** — LOW. Diagnostic payload only.
* **Repro** — same test file, second case (red on main: `cluster_id` None
  where the payload carried `workload_id`).

### F3 — sparkrun_bridge resolves the CLI by bare `shutil.which` — the t_b543e530 failure class left un-ported — CONFIRMED (static), live impact UNVERIFIED

* **file:line** — `hscc-cluster/sparkrun_bridge.py:47-67`
  (`_sparkrun_venv_python`: `shutil.which("sparkrun")` + shebang read).
* **Business-logic statement** — Every remote command hscc-cluster runs on the
  fleet (`clusterlib.ssh_cmd` → `sparkrun_bridge.remote_cmd`,
  clusterlib.py:52-58) silently degrades to "unreachable" whenever the calling
  process' PATH omits `~/.local/bin`, because the bridge's venv-python
  resolution is PATH-dependent. This is exactly the failure class fixed
  centrally by `hscc_daemon/sparkrun_bin.py` (t_b543e530: "the whole fleet
  layer degraded at once" under a launchd-supervised PATH) — the daemon got
  the PATH-independent resolver, but this second, independent resolver in
  hscc-cluster kept the old bug. The two modules now implement the same
  shebang-read twice, and only one of them was repaired.
* **Why not Critical** — the bridge lives in a CLI plugin normally invoked
  from an interactive shell whose PATH includes `~/.local/bin`, and the
  failure mode is a loud-ish `DiscoveryError`/unreachable result, never a
  fabricated fleet view (its docstring: "never fabricates output"). No
  daemon-side caller was verified to reach it under the reduced service
  PATH; asserting live impact without one is exactly the June-audit false
  critical class.
* **Repro recipe (static)** — with `PATH` stripped of `~/.local/bin`,
  `sparkrun_bridge._sparkrun_venv_python()` returns None while
  `hscc_daemon.sparkrun_bin.sparkrun_venv_python()` returns the interpreter
  (candidate-list path). Not shipped as a test: it mutates process PATH and
  the correct fix is a *dedup* (port the bridge onto sparkrun_bin), which is
  fix-lane work this card must not preempt.
* **Severity** — LOW-MEDIUM.

### F4 — the green launch-guard suite encodes the PRE-rename fixture shape — CONFIRMED

* **file:line** — `hscc_daemon/tests/test_launch_guard.py:32`
  (solo-entry fake built with `"cluster_id"`; whole suite green).
* **Business-logic statement** — The test that guards the A2 refusal payload
  builds its `solo_entries` fakes with the pre-0.4.2 key, so it stays green
  while every live 0.4.2 solo payload produces `cluster_id=None` in the
  operator-facing refusal. The fleet-visible contract has a second line of
  defence (tests) that has silently stopped mirroring the producer.
  Contrast `test_health.py:1249/1370/1534`, which already use the 0.4.2
  `workload_id` spelling — the port touched these fixtures but not the
  assertions that read the id back, and not test_launch_guard's builder.
* **Repro** — the drift is only visible when the fake is shaped like the
  producer: that is exactly `test_sparkrun_contract_solo_id_t_4ceebcce.py`
  (three strict-xfail cases, run:
  `cd hscc_daemon && env -u PYTHONPATH HSCC_STATE_DIR=<scratch> uv run --with
  pytest --with rich --with httpx --with pyyaml python -m pytest
  tests/test_sparkrun_contract_solo_id_t_4ceebcce.py` →
  `3 xfailed` on main; each flips to FAILED→(fix)→XPASS-error when the
  consumers are ported).
* **Severity** — LOW (test-plane only, but it is why F1/F2 survive CI).

## Summary

| # | Surface | Defect | Severity | Status |
|---|---|---|---|---|
| F1 | structured status → fleet view | solo id lost (`cluster_id` vs 0.4.2 `workload_id`), health.py:629 | MEDIUM | CONFIRMED (3 strict-xfail repros) |
| F2 | structured status → A2 guard | refusal names nobody for solo foreigns, launch_guard.py:160 | LOW | CONFIRMED (same repro) |
| F3 | CLI/transport resolution | bridge keeps pre-t_b543e530 PATH-dependent venv resolution, sparkrun_bridge.py:47 | LOW-MED | CONFIRMED static; live impact UNVERIFIED |
| F4 | test surface | guard-suite fixtures encode pre-rename shape, test_launch_guard.py:32 | LOW | CONFIRMED |

No criticals: nothing found mis-decides, fail-opens, or acts on a wrong
host. The host-resolution chain (`resolve_hosts` priority chain,
`SparkrunConfig.default_hosts`, `build_ssh_kwargs`, `run_remote_script`) and
every CLI verb/flag hscc emits verified intact against the 0.4.2 runtime —
the table above §"Contract surface" is the negative result, stated.

