#!/usr/bin/env python3
"""The hscc_daemon leg's CI split: which test files ride which matrix part (t_349f4333).

WHY. `leg hscc_daemon` passes at 11.8-13.5 min of JOB wall time, and the macos
pool reclaims runner leases at ~15 min: measured 2026-12-21, PR 1058 run
50816508215 and PR 1063 run 50832782474 both ended `cancelled` at 15m01s with
`steps=[]` and `runner_name=""` — the pool-reclaim signature (t_6a93c5ac), NOT
a timeout: the leg job's timeout-minutes is 30 (pinned >=20) and a real expiry
ends `failure`, not `cancelled`. Raising the ceiling cannot help a kill that
arrives before it. The fix is to stop living next to the reclaim window: the
matrix ships this leg as TWO parallel jobs (leg_select.legs_json expands one
row per part), each ~5-7 min, and `scripts/run_tests.sh` honors
HSCC_LEG_FILE_LIST (see its block) to run only one part's files.

CONTRACT (pinned by .github/scripts/tests/test_leg_split.py):
  * the PARTS union is EXACTLY the leg dir's pytest-discoverable files — a
    new `test_*.py` missing from the table, or a listed file gone from the
    tree, exits 2. `--check` runs in the select job, so a stale table reddens
    CI rather than silently un-collecting a test: the split may re-balance,
    it may never drop coverage;
  * a part never splits a file (the unit is the whole file — one pytest
    process still owns each file's order, exactly as today);
  * the parts share one leg name in the matrix with a `split` key, so the
    selection map, the `legs` aggregator and run_tests.sh leg validation
    all keep seeing the leg they saw before.

RE-BALANCING (maintenance, nobody's PR blocker): run the full leg once with
`--junitxml`, map each case's dotted classname to the longest prefix naming a
real file (junit's classname carries the CLASS; the per-case `file` attribute
is absent on this pytest), sort files by summed time descending, and
greedily place each file onto the lighter part. The table below is exactly
that, from a measured 2026-12-21 full-leg run (both parts 294.1 s of pytest
time; the full leg was 598 s across 212 files / 5943 cases + 9 deselected).

Stdlib only, like the rest of .github/scripts.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

#: leg -> parts, each part a tuple of repo-relative test-file paths.
PARTS: dict[str, tuple[tuple[str, ...], ...]] = {
    "hscc_daemon": (
        (
                "hscc_daemon/tests/test_agent_tree_locator_single_source.py",
                "hscc_daemon/tests/test_api_cli.py",
                "hscc_daemon/tests/test_api_cli_detach_stdio.py",
                "hscc_daemon/tests/test_api_cli_launchd_fence_reaches_children_t_251cd84f.py",
                "hscc_daemon/tests/test_api_cli_read_only.py",
                "hscc_daemon/tests/test_api_cli_stop_bootout_fence_t_e1c7c925.py",
                "hscc_daemon/tests/test_api_cli_stop_sidecar.py",
                "hscc_daemon/tests/test_api_launchd.py",
                "hscc_daemon/tests/test_api_multibind.py",
                "hscc_daemon/tests/test_api_route_sweep_standalone.py",
                "hscc_daemon/tests/test_audit_recover_streak_ticks_not_detections_t_c8abf13d.py",
                "hscc_daemon/tests/test_audit_waker_purge_residual_t_6bd1b1b1.py",
                "hscc_daemon/tests/test_autodown_no_ansi.py",
                "hscc_daemon/tests/test_autodown_paused_keepalive.py",
                "hscc_daemon/tests/test_autodown_paused_wake.py",
                "hscc_daemon/tests/test_autoscale.py",
                "hscc_daemon/tests/test_board_pin.py",
                "hscc_daemon/tests/test_board_pin_gate_cli.py",
                "hscc_daemon/tests/test_bootstrap_verb.py",
                "hscc_daemon/tests/test_cli.py",
                "hscc_daemon/tests/test_cli_arg_safety.py",
                "hscc_daemon/tests/test_cli_no_ansi.py",
                "hscc_daemon/tests/test_cli_orch_group.py",
                "hscc_daemon/tests/test_cli_orch_waker.py",
                "hscc_daemon/tests/test_cli_watchdog_dgx_seed_c8_3.py",
                "hscc_daemon/tests/test_cluster_cli_help.py",
                "hscc_daemon/tests/test_cluster_down_benign_render.py",
                "hscc_daemon/tests/test_commit_identity.py",
                "hscc_daemon/tests/test_daemon_config_docs_t_21c9f2a1.py",
                "hscc_daemon/tests/test_daemon_process_type_standard_t_ae87b783.py",
                "hscc_daemon/tests/test_daemon_singleton.py",
                "hscc_daemon/tests/test_daemon_verb_rc_t_90f3e980.py",
                "hscc_daemon/tests/test_dead_knobs_t_ed79b832.py",
                "hscc_daemon/tests/test_dep_bump_guard.py",
                "hscc_daemon/tests/test_desktop.py",
                "hscc_daemon/tests/test_dgx_single_caller_c8_3.py",
                "hscc_daemon/tests/test_dispatcher_wedge_benign_holds.py",
                "hscc_daemon/tests/test_doctor_verb.py",
                "hscc_daemon/tests/test_escalate_watcher_retired_skip_t_0c602cd1.py",
                "hscc_daemon/tests/test_event_driven_cli_no_ansi.py",
                "hscc_daemon/tests/test_event_driven_launchctl_fence_t_5fd62226.py",
                "hscc_daemon/tests/test_gate_holds.py",
                "hscc_daemon/tests/test_gate_holds_surfaces.py",
                "hscc_daemon/tests/test_gateway_probe.py",
                "hscc_daemon/tests/test_guard_env.py",
                "hscc_daemon/tests/test_guard_env_law_t_ed79b832.py",
                "hscc_daemon/tests/test_guard_knobs_finding9_t_17f62cd0.py",
                "hscc_daemon/tests/test_heal_breaker.py",
                "hscc_daemon/tests/test_hermetic_subprocess_spawn.py",
                "hscc_daemon/tests/test_hook_registration_sites_t_caf98114.py",
                "hscc_daemon/tests/test_hscc_cli_libexec_resolution.py",
                "hscc_daemon/tests/test_install.py",
                "hscc_daemon/tests/test_kanban_blocked_no_ansi.py",
                "hscc_daemon/tests/test_kanban_cli.py",
                "hscc_daemon/tests/test_kanban_monitor_deps.py",
                "hscc_daemon/tests/test_kanban_monitor_tableless_t_075ed406.py",
                "hscc_daemon/tests/test_kanban_pause_enforce_stream.py",
                "hscc_daemon/tests/test_kill_switch.py",
                "hscc_daemon/tests/test_launchd_setup_tmux_env.py",
                "hscc_daemon/tests/test_lifecycle.py",
                "hscc_daemon/tests/test_main_cli.py",
                "hscc_daemon/tests/test_main_cli_tmux_fence_t_251cd84f.py",
                "hscc_daemon/tests/test_markup_escape.py",
                "hscc_daemon/tests/test_memory_capture.py",
                "hscc_daemon/tests/test_merge_queue.py",
                "hscc_daemon/tests/test_merge_queue_ancestor_skip_t_075ed406.py",
                "hscc_daemon/tests/test_merge_queue_draft_guard_lag_sha_t_a104d8ee.py",
                "hscc_daemon/tests/test_merge_queue_landing_wake.py",
                "hscc_daemon/tests/test_metrics_history.py",
                "hscc_daemon/tests/test_model_onboard_pause_aware_t_ed77d757.py",
                "hscc_daemon/tests/test_mq_ci_pending_release_strip_t_59d771eb.py",
                "hscc_daemon/tests/test_nas_wedge_verdict_t_0d151a98.py",
                "hscc_daemon/tests/test_no_live_hscc_leak.py",
                "hscc_daemon/tests/test_no_private_email_in_tracked_files.py",
                "hscc_daemon/tests/test_no_real_addresses_committed.py",
                "hscc_daemon/tests/test_node_pause_exec.py",
                "hscc_daemon/tests/test_node_pause_expiry.py",
                "hscc_daemon/tests/test_node_pause_stop_intent_t_8ad06a53.py",
                "hscc_daemon/tests/test_node_pauses.py",
                "hscc_daemon/tests/test_notify_cli.py",
                "hscc_daemon/tests/test_orch_waker.py",
                "hscc_daemon/tests/test_orch_waker_dedupe.py",
                "hscc_daemon/tests/test_orch_waker_no_pane_park.py",
                "hscc_daemon/tests/test_orch_waker_paneless_skip.py",
                "hscc_daemon/tests/test_orch_waker_queue_landed.py",
                "hscc_daemon/tests/test_orch_waker_state_collision.py",
                "hscc_daemon/tests/test_orch_waker_w3.py",
                "hscc_daemon/tests/test_orchpad_monitor_cli_t_b702f04f.py",
                "hscc_daemon/tests/test_orchpad_pad.py",
                "hscc_daemon/tests/test_planted_hermes_cli_single_source.py",
                "hscc_daemon/tests/test_plugin_internals_register.py",
                "hscc_daemon/tests/test_plugin_manifest_drift.py",
                "hscc_daemon/tests/test_precommit_address_hook.py",
                "hscc_daemon/tests/test_precommit_identity_hook.py",
                "hscc_daemon/tests/test_proxy_log_archive_t_9713c765.py",
                "hscc_daemon/tests/test_proxy_repair_pid_identity_t_640be7a2.py",
                "hscc_daemon/tests/test_proxy_resync_on_pause_t_094756ba.py",
                "hscc_daemon/tests/test_proxy_stall.py",
                "hscc_daemon/tests/test_proxy_tcc_blackout_t_15be1560.py",
                "hscc_daemon/tests/test_proxy_timeout_not_tcc_t_f92fc770.py",
                "hscc_daemon/tests/test_proxy_verdict_logging_t_e26aaa56.py",
                "hscc_daemon/tests/test_purge_ledger_writes_t_cfd0d762.py",
                "hscc_daemon/tests/test_qr_code.py",
                "hscc_daemon/tests/test_recover.py",
                "hscc_daemon/tests/test_report_audit_t_b6345dfc.py",
                "hscc_daemon/tests/test_serving.py",
                "hscc_daemon/tests/test_sparkrun_resolution.py",
                "hscc_daemon/tests/test_state.py",
                "hscc_daemon/tests/test_stats.py",
                "hscc_daemon/tests/test_status_proxy_row_t_9c8528df.py",
                "hscc_daemon/tests/test_stay_down_health.py",
                "hscc_daemon/tests/test_stream_silence.py",
                "hscc_daemon/tests/test_stuck_gpu_clock.py",
                "hscc_daemon/tests/test_surface_coverage_gates_t_c13de3cc.py",
                "hscc_daemon/tests/test_sweep_roundtrip_no_ansi.py",
                "hscc_daemon/tests/test_throughput.py",
                "hscc_daemon/tests/test_toplevel_cli_help_f5.py",
                "hscc_daemon/tests/test_trigger.py",
                "hscc_daemon/tests/test_unified_cli.py",
                "hscc_daemon/tests/test_unit_alias_coverage.py",
                "hscc_daemon/tests/test_unit_emit.py",
                "hscc_daemon/tests/test_unknown_command_hint.py",
                "hscc_daemon/tests/test_update_check.py",
                "hscc_daemon/tests/test_util.py",
                "hscc_daemon/tests/test_verify.py",
                "hscc_daemon/tests/test_verify_w4_blind_spots.py",
                "hscc_daemon/tests/test_workspace_clean.py",
                "hscc_daemon/tests/test_workspace_clean_cli.py",
        ),
        (
                "hscc_daemon/tests/test_alerts.py",
                "hscc_daemon/tests/test_alerts_node_pause_t_81de1863.py",
                "hscc_daemon/tests/test_api_cli_help.py",
                "hscc_daemon/tests/test_api_cli_launchd.py",
                "hscc_daemon/tests/test_api_cli_no_ansi.py",
                "hscc_daemon/tests/test_api_cli_stale_pid_file_versus_supervisor_t_88b08940.py",
                "hscc_daemon/tests/test_api_cli_stop_unavailable_supervisor_row_t_cf8416dd.py",
                "hscc_daemon/tests/test_api_cli_unverifiable_supervisor_row_t_8bf34130.py",
                "hscc_daemon/tests/test_autodown.py",
                "hscc_daemon/tests/test_autodown_cli.py",
                "hscc_daemon/tests/test_autodown_cli_paused_wake.py",
                "hscc_daemon/tests/test_board_pin_pause.py",
                "hscc_daemon/tests/test_cards_live.py",
                "hscc_daemon/tests/test_chat_roundtrip_standalone.py",
                "hscc_daemon/tests/test_check_repo.py",
                "hscc_daemon/tests/test_cli_audit_t_95a306d6.py",
                "hscc_daemon/tests/test_cli_h_shortflag.py",
                "hscc_daemon/tests/test_cli_help_f4_surfaces.py",
                "hscc_daemon/tests/test_cli_rich_handlers.py",
                "hscc_daemon/tests/test_cli_theme.py",
                "hscc_daemon/tests/test_cluster_group_help.py",
                "hscc_daemon/tests/test_cluster_history_cli.py",
                "hscc_daemon/tests/test_cluster_live.py",
                "hscc_daemon/tests/test_cluster_live_gpu_wedge_t_b3264d8c.py",
                "hscc_daemon/tests/test_cluster_status_pause_render.py",
                "hscc_daemon/tests/test_cluster_template_no_ansi.py",
                "hscc_daemon/tests/test_cron_watchers.py",
                "hscc_daemon/tests/test_daemon_entry_signal_mask_t_81e00872.py",
                "hscc_daemon/tests/test_daemon_ops.py",
                "hscc_daemon/tests/test_declaration_agreement.py",
                "hscc_daemon/tests/test_declared_worst_case_t_125ea21a.py",
                "hscc_daemon/tests/test_disk_pressure.py",
                "hscc_daemon/tests/test_dispatcher_wedge.py",
                "hscc_daemon/tests/test_dispatcher_wedge_default_board_pin.py",
                "hscc_daemon/tests/test_dispatcher_wedge_error_masks_capacity_t_ceda8908.py",
                "hscc_daemon/tests/test_drift_repair_load_grace_t_46f124bb.py",
                "hscc_daemon/tests/test_engine_wedge.py",
                "hscc_daemon/tests/test_engine_wedge_double_probe.py",
                "hscc_daemon/tests/test_env_republish_stream.py",
                "hscc_daemon/tests/test_escalate.py",
                "hscc_daemon/tests/test_escalate_watcher.py",
                "hscc_daemon/tests/test_event_driven_kqueue_portability_t_35d9f6ea.py",
                "hscc_daemon/tests/test_event_driven_plist_seal_t_35d9f6ea.py",
                "hscc_daemon/tests/test_gateway_leak.py",
                "hscc_daemon/tests/test_gateway_leak_audit_fixes.py",
                "hscc_daemon/tests/test_gateway_leak_cli_t_3b31491c.py",
                "hscc_daemon/tests/test_gateway_leak_quiet_drain_t_f4e7fb4a.py",
                "hscc_daemon/tests/test_gateway_leak_refused_retry_t_3b31491c.py",
                "hscc_daemon/tests/test_gpu_low_power_wedge.py",
                "hscc_daemon/tests/test_heal_breaker_node_pause_t_e6ee7e60.py",
                "hscc_daemon/tests/test_heal_cli_help.py",
                "hscc_daemon/tests/test_heal_lease.py",
                "hscc_daemon/tests/test_health.py",
                "hscc_daemon/tests/test_health_repair_node_pause_t_8e5ab6cb.py",
                "hscc_daemon/tests/test_hermes_cli_import_isolation.py",
                "hscc_daemon/tests/test_hermes_import_window.py",
                "hscc_daemon/tests/test_hermes_python.py",
                "hscc_daemon/tests/test_hscc_cli.py",
                "hscc_daemon/tests/test_interlock_selfheal_f6_f7.py",
                "hscc_daemon/tests/test_kanban_blocked.py",
                "hscc_daemon/tests/test_kanban_cli_no_ansi.py",
                "hscc_daemon/tests/test_kanban_help_honesty.py",
                "hscc_daemon/tests/test_kanban_live.py",
                "hscc_daemon/tests/test_kanban_live_caps.py",
                "hscc_daemon/tests/test_kanban_pause.py",
                "hscc_daemon/tests/test_kanban_registry_hermetic.py",
                "hscc_daemon/tests/test_kanban_seal_refusal_t_07048a53.py",
                "hscc_daemon/tests/test_launch_guard.py",
                "hscc_daemon/tests/test_lifecycle_watchdog_node_pause_t_4ecbd9d0.py",
                "hscc_daemon/tests/test_lifecycle_watchdog_race_20261018.py",
                "hscc_daemon/tests/test_main_wakeups.py",
                "hscc_daemon/tests/test_memori_env_t_5c2b05c9.py",
                "hscc_daemon/tests/test_merge_queue_batch.py",
                "hscc_daemon/tests/test_merge_queue_overlap_ci.py",
                "hscc_daemon/tests/test_merge_queue_redaction.py",
                "hscc_daemon/tests/test_merge_queue_test_only_legs.py",
                "hscc_daemon/tests/test_merged_pr_resolve.py",
                "hscc_daemon/tests/test_model_onboard_hermes_root.py",
                "hscc_daemon/tests/test_node_cli.py",
                "hscc_daemon/tests/test_node_pause_expiry_doctor.py",
                "hscc_daemon/tests/test_node_pause_expiry_fence_reaches_children_t_fdbc24f9.py",
                "hscc_daemon/tests/test_orch_waker_dead_pane.py",
                "hscc_daemon/tests/test_orch_waker_fresh_grace.py",
                "hscc_daemon/tests/test_orch_waker_paneless_live_shape.py",
                "hscc_daemon/tests/test_orch_waker_stopgap_load_bearing.py",
                "hscc_daemon/tests/test_orch_waker_wake_claim.py",
                "hscc_daemon/tests/test_orchpad_overview.py",
                "hscc_daemon/tests/test_plist_seal_install_api_t_2f09d480.py",
                "hscc_daemon/tests/test_post_boot.py",
                "hscc_daemon/tests/test_profile_roster_multiplex_t1c545ebb.py",
                "hscc_daemon/tests/test_project_watch.py",
                "hscc_daemon/tests/test_proxy_pause_drift_t_90958eb8.py",
                "hscc_daemon/tests/test_proxy_paused_router_stale_t_892378c1.py",
                "hscc_daemon/tests/test_proxy_reap_descendant_guard_t_af7d5486.py",
                "hscc_daemon/tests/test_proxy_reattach_no_stop_t_f4ee3ce6.py",
                "hscc_daemon/tests/test_proxy_replay_bind_wait_stop_verify_t_352abf50.py",
                "hscc_daemon/tests/test_proxy_replay_identity_f1_t_c55dd0fd.py",
                "hscc_daemon/tests/test_proxy_replay_stale_state_t_9c8528df.py",
                "hscc_daemon/tests/test_proxy_scoped_streak_f3_t_c55dd0fd.py",
                "hscc_daemon/tests/test_proxy_slow_under_load_t_8a3f6823.py",
                "hscc_daemon/tests/test_report_audit_per_stamp_count_t_f6a159f8.py",
                "hscc_daemon/tests/test_rotating_release_surface_law.py",
                "hscc_daemon/tests/test_serving_extra.py",
                "hscc_daemon/tests/test_serving_fallback_no_live_cli.py",
                "hscc_daemon/tests/test_serving_lazy_topology.py",
                "hscc_daemon/tests/test_single_clock_rule.py",
                "hscc_daemon/tests/test_skill_tool_coverage_t_cb167686.py",
                "hscc_daemon/tests/test_sparkrun_contract_solo_id_t_4ceebcce.py",
                "hscc_daemon/tests/test_spawn_guard.py",
                "hscc_daemon/tests/test_stats_throughput_no_ansi.py",
                "hscc_daemon/tests/test_status_gpu_wedge_t_b3264d8c.py",
                "hscc_daemon/tests/test_stay_down_streams.py",
                "hscc_daemon/tests/test_suite_fence_agrees_across_packages_t_251cd84f.py",
                "hscc_daemon/tests/test_suite_fence_agrees_with_doctor_rows_t_fdbc24f9.py",
                "hscc_daemon/tests/test_template_help_surface.py",
                "hscc_daemon/tests/test_trigger_node_pause_t_81de1863.py",
                "hscc_daemon/tests/test_update_check_shadow.py",
                "hscc_daemon/tests/test_usage.py",
                "hscc_daemon/tests/test_verify_cluster_tools.py",
                "hscc_daemon/tests/test_verify_node_pause_t_075ed406.py",
                "hscc_daemon/tests/test_verify_pool_aux_pin.py",
                "hscc_daemon/tests/test_verify_self_audit_t_7c31ea22.py",
                "hscc_daemon/tests/test_verify_state_schema.py",
                "hscc_daemon/tests/test_verify_stay_down.py",
                "hscc_daemon/tests/test_video_f2v_extend_expected_but_skipped.py",
                "hscc_daemon/tests/test_watchdog_breaker_window_not_streak_49013b1b.py",
                "hscc_daemon/tests/test_watchdog_gateway_only_breaker_b0811ce0.py",
                "hscc_daemon/tests/test_workspace_clean_deep.py",
        ),
    ),
}


def discovered(leg: str) -> list[str]:
    """The leg dir's pytest-discoverable files, as repo-relative paths."""
    return sorted(
        str(p.relative_to(REPO))
        for p in (REPO / leg / "tests").glob("test_*.py")
    )


def check() -> list[str]:
    """Problems with the table; empty means collection parity is exact."""
    problems: list[str] = []
    for leg, parts in PARTS.items():
        seen: set[str] = set()
        for i, part in enumerate(parts):
            dupes = [f for f in part if f in seen]
            if dupes:
                problems.append(f"part {i + 1} of {leg} repeats a file: {dupes}")
            seen.update(part)
        tree = set(discovered(leg))
        missing = sorted(tree - seen)
        stale = sorted(seen - tree)
        if missing:
            problems.append(
                f"{leg}: {len(missing)} test file(s) on the tree are in NO part - "
                f"the split would silently un-collect them: {missing}"
            )
        if stale:
            problems.append(
                f"{leg}: {len(stale)} listed file(s) are not on the tree: {stale}"
            )
    return problems


def n_parts(leg: str) -> int:
    return len(PARTS.get(leg, ()))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Resolve/verify the hscc_daemon leg's CI split")
    ap.add_argument("--check", action="store_true",
                    help="verify every split leg's table covers the tree exactly")
    ap.add_argument("--leg", help="the leg a --split is resolved for")
    ap.add_argument("--split", help="which part, e.g. 1/2")
    ap.add_argument("--out", help="write the part's file list here (one path per line)")
    args = ap.parse_args(argv)

    if args.check:
        problems = check()
        if problems:
            for p in problems:
                print(f"leg_split: {p}", file=sys.stderr)
            return 2
        legs = ", ".join(
            f"{leg} ({len(parts)} parts, {len(discovered(leg))} files)"
            for leg, parts in PARTS.items()
        )
        print(f"leg_split: tables exact - {legs}")
        return 0

    if not args.leg or not args.split or not args.out:
        print("leg_split: --leg, --split and --out travel together "
              "(or use --check)", file=sys.stderr)
        return 2
    want = args.leg
    if want not in PARTS:
        print(f"leg_split: {want} has no split table", file=sys.stderr)
        return 2
    head, sep, total = args.split.partition("/")
    if not sep:
        print(f"leg_split: --split must read like 1/2, got {args.split!r}", file=sys.stderr)
        return 2
    try:
        idx = int(head)
        n = int(total)
    except ValueError:
        print(f"leg_split: --split must read like 1/2, got {args.split!r}", file=sys.stderr)
        return 2
    if n != len(PARTS[want]) or not 1 <= idx <= n:
        print(f"leg_split: --split {args.split!r} does not name one of the "
              f"{len(PARTS[want])} parts of {want}", file=sys.stderr)
        return 2
    with open(args.out, "w", encoding="utf-8") as fh:
        for f in PARTS[want][idx - 1]:
            fh.write(f + "\n")
    print(f"leg_split: wrote {len(PARTS[want][idx - 1])} files "
          f"(part {args.split} of {want}) to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
