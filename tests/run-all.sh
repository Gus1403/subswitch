#!/usr/bin/env bash
# Run the complete offline Linux-port verification suite.

set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
export SUBSWITCH_NETWORK_GUARD=1
# Executor pinning must not bypass the shim admission fixtures.
unset SUBSWITCH_CODEX_HOME_PIN
# Isolate even tests that import daemon path globals before their own fixtures.
suite_config_root="$(mktemp -d)"
export SUBSWITCH_CONFIG_HOME="$suite_config_root"
export SUBSWITCH_COORD_LOG="$suite_config_root/coord.log"
export SUBSWITCH_TEST_DELIVERY_LOG="$suite_config_root/deliveries.log"
export SUBSWITCH_TEST_SUITE=1
if [[ -n "${SUBSWITCH_ADDON_PATH:-}" ]]; then
  /usr/bin/python3 - "$SUBSWITCH_ADDON_PATH" "$suite_config_root/config.json" "$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/config.example.json" <<'PYADDON'
import json, sys
from pathlib import Path
addon_path, target, example = sys.argv[1:]
config = json.loads(Path(example).read_text())
config['addons'] = {'path': addon_path}
Path(target).write_text(json.dumps(config))
PYADDON
fi
real_coord_log="$(/usr/bin/python3 "$(dirname "${BASH_SOURCE[0]}")/../daemon/addons.py" remote_host coord_log)"
real_coord_log="${real_coord_log:-/tmp/subswitch-alerts.log}"
real_coord_before="$(stat -c '%s %Y' "$real_coord_log" 2>/dev/null || printf 'missing')"
fixture_alerts_before="$(grep -c '^\[COORD subswitch\] stuck inc45-agent ' "$real_coord_log" 2>/dev/null || true)"
suite_exit_guard() {
  local result=$?
  local real_coord_after
  local fixture_alerts_after
  real_coord_after="$(stat -c '%s %Y' "$real_coord_log" 2>/dev/null || printf 'missing')"
  fixture_alerts_after="$(grep -c '^\[COORD subswitch\] stuck inc45-agent ' "$real_coord_log" 2>/dev/null || true)"
  rm -rf "$suite_config_root"
  if [[ "$fixture_alerts_before" != "$fixture_alerts_after" ]]; then
    printf 'FAIL: fixture alert reached real coordinator feed: before=%s after=%s\n' \
      "$fixture_alerts_before" "$fixture_alerts_after" >&2
    exit 1
  fi
  printf 'Coordinator feed guard: fixture alerts=%s; size/mtime before=%s after=%s\n' \
    "$fixture_alerts_after" "$real_coord_before" "$real_coord_after"
  exit "$result"
}
trap suite_exit_guard EXIT

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_dir"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
assert_fake_delivery_transports

shell_suites=(
  "$repo_dir/tests/run-all.sh"
  "$repo_dir/tests/replay/run.sh"
  "$repo_dir/tests/test_claude_shim.sh"
  "$repo_dir/tests/test_coord_alert.sh"
  "$repo_dir/tests/test_codex_keepalive.sh"
  "$repo_dir/tests/test_doctor_linux.sh"
  "$repo_dir/tests/test_forge_registry_update.sh"
  "$repo_dir/tests/test_forge_registry_realert.sh"
  "$repo_dir/tests/test_fleet_census_update.sh"
  "$repo_dir/tests/test_heartbeat.sh"
  "$repo_dir/tests/test_health_relogin_hint.sh"
  "$repo_dir/tests/test_install_linux.sh"
  "$repo_dir/tests/test_install_fresh_machine.sh"
  "$repo_dir/tests/test_linux_rejection.sh"
  "$repo_dir/tests/test_shim.sh"
  "$repo_dir/tests/test_systemd_packaging.sh"
)
for shell_suite in "${shell_suites[@]}"; do
  [[ -x "$shell_suite" ]] || {
    printf 'FAIL: declared shell suite is not executable: %s\n' "$shell_suite" >&2
    exit 1
  }
  if ! grep -Fq 'source "$repo_dir/tests/shell_delivery_guard.sh"' "$shell_suite"; then
    printf 'FAIL: executable shell suite does not source delivery guard: %s\n' \
      "$shell_suite" >&2
    exit 1
  fi
done

for forbidden_transport in \
  "/usr/bin/osa""script" \
  "/usr/bin/wa""cli" \
  "/usr/local/bin/wa""cli" \
  "/opt/home""brew/bin/wa""cli"; do
  if grep -RFn --include='*.py' --include='*.sh' \
      --exclude='run-all.sh' "$forbidden_transport" tests; then
    printf 'FAIL: test references real notification transport: %s\n' \
      "$forbidden_transport" >&2
    exit 1
  fi
done

python_suites=(
  tests/test_limit_menu_no_banner_1125.py \
  tests/test_native_wait_wrapup_1123.py \
  tests/test_narrow_limit_dialog_1122.py \
  tests/test_handoff_readers_1122.py \
  tests/test_cut_min_d_clear.py \
  tests/test_cut_min_d.py \
  tests/test_cut_min_a.py \
  tests/test_cut_min_b.py \
  tests/test_cut_min_c.py \
  tests/test_codex_reset_credits.py \
  tests/test_claude_update.py \
  tests/test_inc45_fold33.py \
  tests/test_inc45_fold34.py \
  tests/test_inc45_fold35.py \
  tests/test_inc45_fold36.py \
  tests/test_inc45_fold37.py \
  tests/test_inc45_fold38.py \
  tests/test_inc45_fold39.py \
  tests/test_inc45_fold40.py \
  tests/test_inc45_fold41.py \
  tests/test_inc45_fold42.py \
  tests/test_inc45_fold43.py \
  tests/test_inc45_fold44.py \
  tests/test_inc45_fold45.py \
  tests/test_inc45_fold46.py \
  tests/test_inc45_fold47.py \
  tests/test_inc45_fold48.py \
  tests/test_inc45_fold49.py \
  tests/test_inc45_fold50.py \
  tests/test_inc45_fold51.py \
  tests/test_inc45_fold52.py \
  tests/test_inc45_fold53.py \
  tests/test_inc45_fold54.py \
  tests/test_inc45_fold55.py \
  tests/test_inc45_fold56.py \
  tests/test_inc45_fold57.py \
  tests/test_inc45_fold58.py \
  tests/test_visibility_final_0910.py tests/test_claude_standalone_goal.py \
  tests/test_policy.py \
  tests/test_policy_invariants.py \
  tests/test_resume_safety.py \
  tests/test_rescue_exec_0925.py \
  tests/test_review_fold_0925.py \
  tests/test_rescue_daemon2_0925.py \
  tests/test_rescue_fold2_0925.py \
  tests/test_codex_recovery_0925.py \
  tests/test_account_unusable_1104.py \
  tests/test_usage_recovery_1105.py \
  tests/test_claude_due_reads_1105.py \
  tests/test_live_due_visibility_1105.py \
  tests/test_monthly_spend_wall_1108.py \
  tests/test_weekly_wall_moves_1110.py \
  tests/test_mass_move_r14.py \
  tests/test_account_state_decides_1110.py \
  tests/test_claude_moves_decide.py \
  tests/test_target_on_last_read_1119.py \
  tests/test_one_decision_shadow.py \
  tests/test_one_decision_enforce.py \
  tests/test_r24b_coverage.py \
  tests/test_r21_enforce_stale_background.py \
  tests/test_r22_walled_background.py \
  tests/test_r23_stuck_truth.py \
  tests/test_prewall_r17.py \
  tests/test_limits_seen_r17.py \
  tests/test_one_decision_cpu_1112.py \
  tests/test_scan_receipt_golden_1112.py \
  tests/test_claude_mover_golden_1112.py \
  tests/test_claude_review_lifecycle_0911.py tests/test_claude_tombstone_receipt_0911.py \
  tests/test_v2_ledger_rebalance_0930.py \
  tests/test_v2_ledger_rebalance_fold1_0930.py tests/test_v2_ledger_rebalance_fold2_0930.py \
  tests/test_recovery_identity_0916.py \
  tests/test_forge_launch_receipt_prune_1013.py \
  tests/test_cached_roster_identity_1013.py \
  tests/test_resume_onboarding_0919.py tests/test_durable_review_0911.py \
  tests/test_throttle_health_0928.py \
  tests/test_codex_authfail_0926.py tests/test_readmit_0927.py \
  tests/test_unknown_decay.py tests/test_unknown_decay_collector.py tests/test_unknown_decay_edges.py \
  tests/test_claude_session_evidence_0911.py \
  tests/test_claude_wall_events_r18.py \
  tests/test_shadow_identity_0914.py \
  tests/test_clockless_fable_latch_cache_reconciliation.py \
  tests/test_identity_authority.py \
  tests/test_automatic_claude_completion_0914.py tests/test_completion_review_two_0914.py \
  tests/test_drain_1111.py \
  tests/test_wall_automove_0927.py \
  tests/test_v2_wall_fallback.py \
  tests/test_v2_wall_fallback_fold1.py \
  tests/test_v2_wall_fallback_fold2.py \
  tests/test_v2_drill_defects_0930.py \
  tests/test_v2_drill_defects_fold1_0930.py \
  tests/test_v2_drill_defects_fold2_0930.py \
  tests/test_v2_drill_defects_fold3_0930.py \
  tests/test_v2_drill_defects_fold4_0930.py \
  tests/test_review_fold_1105.py \
  tests/test_roster_refresh_cadence.py \
  tests/test_subswitchd_unit.py \
  tests/test_live_state_shape_1111.py \
  tests/test_tick_completion_freshness.py \
  tests/test_mac_startup_health.py \
  tests/test_cswap_linux.py \
  tests/test_forced_95_drill.py \
  tests/test_network_guard_bootstrap.py \
  tests/test_claude_lanes.py \
  tests/test_claude_session_target_0911.py \
  tests/test_n_lanes_selector.py \
  tests/test_allocation.py \
  tests/test_forge_execution.py \
  tests/test_model_dispatch_0914.py \
  tests/test_claude_slot_latch_0929.py \
  tests/test_homes_edit_stale_slots_0929.py \
  tests/test_claude_lanes_daemon_fold2.py \
  tests/test_auth_dead_fallback_latch_1007.py \
  tests/test_capacity_fallback_0914.py \
  tests/test_census_exiting_process_0927.py \
  tests/test_claude_autoupdate_once.py \
  tests/test_claude_chrome_width_0922.py \
  tests/test_claude_handoff_lifecycle_r2_0911.py \
  tests/test_claude_launch_home_0927.py \
  tests/test_claude_no_git_footer.py \
  tests/test_claude_plan_wall_0911.py \
  tests/test_claude_pointer_resume_readiness_0921.py \
  tests/test_claude_relink_0927.py \
  tests/test_claude_replacement_progress_0911.py \
  tests/test_claude_signals_0929.py \
  tests/test_claude_wall_draft_monitor_0913.py \
  tests/test_claude_wall_v21270.py \
  tests/test_customer_registry_0918.py \
  tests/test_dialog_capacity_0914.py \
  tests/test_escalation_delivery.py \
  tests/test_geometry_release_0914.py \
  tests/test_handoff_abandonment_1013.py \
  tests/test_health_capacity_0927.py \
  tests/test_health_retirement_0927.py \
  tests/test_health_stale_records_1125.py \
  tests/test_health_stale_evidence_0927.py \
  tests/test_home_wall_identity_0914.py \
  tests/test_incident_agent.py \
  tests/test_incident_goal_wall_0915.py \
  tests/test_inplace_handoff_resubmit_1001.py \
  tests/test_latch_free_wall_1013.py \
  tests/test_live_wall_footer_0914.py \
  tests/test_mac_health.py \
  tests/test_operational_health.py \
  tests/test_probe_429_backoff_0927.py \
  tests/test_probe_deltas_0927.py \
  tests/test_rearm_fold3_0925.py \
  tests/test_recovery_flow_0916.py \
  tests/test_recovery_health_0916.py \
  tests/test_refresh_before_wall.py \
  tests/test_refresh_fail_access_proven_1007.py \
  tests/test_refresh_family_expiry_warn_1007.py \
  tests/test_login_keeper.py \
  tests/test_quota_forecast.py \
  tests/test_replacement_journal_rebase.py \
  tests/test_replacement_reconciliation_0922.py \
  tests/test_resume_history_0922.py \
  tests/test_rollout_monitoring.py \
  tests/test_runner_isolation_0922.py \
  tests/test_session_rename_0914.py \
  tests/test_tick_lock_owner.py \
  tests/test_updater_survey_boundary_0922.py \
  tests/test_v2_ledger_rebalance_fold3_0930.py \
  tests/test_v2_ledger_rebalance_fold4_0930.py \
  tests/test_v2_ledger_rebalance_fold5_0930.py \
  tests/test_v2_sonnet_footer_0930.py \
  tests/test_weekly_dialog_0914.py
)

available_cpus="$(getconf _NPROCESSORS_ONLN 2>/dev/null || printf '2')"
[[ "$available_cpus" =~ ^[1-9][0-9]*$ ]] || available_cpus=2
default_jobs=$((available_cpus < 16 ? available_cpus : 16))
test_jobs="${SUBSWITCH_TEST_JOBS:-$default_jobs}"
[[ "$test_jobs" =~ ^[1-9][0-9]*$ ]] || {
  printf 'FAIL: SUBSWITCH_TEST_JOBS must be a positive integer\n' >&2
  exit 1
}
printf 'Python test jobs: %s\n' "$test_jobs"
if [[ "$test_jobs" == 1 ]]; then
  /usr/bin/python3 tests/run_guarded_unittest.py "${python_suites[@]}"
else
  /usr/bin/python3 tests/run_parallel_unittest.py --jobs "$test_jobs" "${python_suites[@]}"
fi

if command -v tmux >/dev/null 2>&1; then
  /usr/bin/python3 tests/run_guarded_unittest.py tests/test_tmux_conformance.py
else
  printf 'SKIP: tmux conformance (tmux is not installed)\n'
fi
tests/replay/run.sh
tests/test_claude_shim.sh
tests/test_coord_alert.sh
tests/test_shim.sh
tests/test_codex_keepalive.sh
tests/test_heartbeat.sh
tests/test_health_relogin_hint.sh
tests/test_doctor_linux.sh
tests/test_systemd_packaging.sh
tests/test_forge_registry_update.sh
tests/test_forge_registry_realert.sh
tests/test_fleet_census_update.sh
tests/test_install_linux.sh
tests/test_install_fresh_machine.sh
tests/test_linux_rejection.sh

printf 'PASS: complete Linux-port verification suite\n'
