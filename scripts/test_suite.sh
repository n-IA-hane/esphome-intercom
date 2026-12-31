#!/usr/bin/env bash
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PYTHON=${PYTHON:-}
HA_PYTHON=${HA_PYTHON:-}
MODE=fast
KEEP_GOING=0
SEED=
SHARD=
SHARD_MANIFEST=
PARALLEL_SHARDS=
SHARD_RESULTS=
SHARD_WORK=
MUTANTS=()

usage() {
  printf '%s\n' \
    "Usage: scripts/test_suite.sh [fast|pbx-fast|pbx-types|software-full|editorial|calls|peer|coverage|ha|js-runtime|browser|browser-ha|fault|mutation] [options]" \
    "" \
    "Options:" \
    "  --keep-going  run independent tests after a failure" \
    "  --seed N      set PYTHONHASHSEED and the Hypothesis seed" \
    "  --mutant NAME mutation only: test an exact mutant, repeat for a sample" \
    "  --shard I/N   software-full or ha: run deterministic shard I of N" \
    "  --shard-manifest PATH" \
    "                write the full selection and the shard's node IDs" \
    "  --parallel-shards N" \
    "                software-full only: run all N shards at once, each in" \
    "                its own network namespace and temporary directory" \
    "  --shard-results DIR" \
    "                reports of --parallel-shards (default: test-results)" \
    "  --shard-work DIR" \
    "                scratch of --parallel-shards, on persistent disk" \
    "                (default: \${TMPDIR:-/var/tmp}/software-shards)" \
    "  -h, --help    show this help"
}

if [[ $# -gt 0 && ${1:0:1} != "-" ]]; then
  MODE=$1
  shift
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --keep-going)
      KEEP_GOING=1
      shift
      ;;
    --mutant)
      [[ $MODE == mutation && $# -ge 2 && $2 =~ ^[[:alnum:]_.ǁ]+__mutmut_[0-9]+$ ]] || {
        printf '%s\n' "Use mutation --mutant with an exact mutmut name" >&2
        exit 2
      }
      MUTANTS+=("$2")
      shift 2
      ;;
    --seed)
      [[ $# -ge 2 ]] || { printf '%s\n' "Missing value for --seed" >&2; exit 2; }
      SEED=$2
      shift 2
      ;;
    --shard|--shard-manifest|--parallel-shards|--shard-results|--shard-work)
      [[ $# -ge 2 ]] || { printf 'Missing value for %s\n' "$1" >&2; exit 2; }
      case "$1" in
        --shard) SHARD=$2 ;;
        --shard-manifest) SHARD_MANIFEST=$2 ;;
        --parallel-shards) PARALLEL_SHARDS=$2 ;;
        --shard-results) SHARD_RESULTS=$2 ;;
        --shard-work) SHARD_WORK=$2 ;;
      esac
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -n $SHARD$SHARD_MANIFEST$PARALLEL_SHARDS$SHARD_RESULTS$SHARD_WORK ]]; then
  [[ $MODE == software-full || ( $MODE == ha && -z $PARALLEL_SHARDS ) ]] || {
    printf '%s\n' "Shard options apply only to software-full or a single ha shard" >&2; exit 2;
  }
  [[ -z $PARALLEL_SHARDS || -z $SHARD$SHARD_MANIFEST ]] || {
    printf '%s\n' "--parallel-shards cannot be combined with --shard" >&2; exit 2;
  }
  [[ -n $PARALLEL_SHARDS || -z $SHARD_RESULTS$SHARD_WORK ]] || {
    printf '%s\n' "--shard-results and --shard-work need --parallel-shards" >&2; exit 2;
  }
  [[ -z $SHARD || $SHARD =~ ^[1-9][0-9]*/[1-9][0-9]*$ ]] || {
    printf '%s\n' "Shard must be INDEX/COUNT" >&2; exit 2;
  }
  [[ -z $PARALLEL_SHARDS || $PARALLEL_SHARDS =~ ^[1-9][0-9]*$ ]] || {
    printf '%s\n' "Parallel shard count must be numeric" >&2; exit 2;
  }
fi

if [[ -z $PYTHON ]]; then
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PYTHON="$ROOT/.venv/bin/python"
  else
    PYTHON=python
  fi
fi
if [[ $PYTHON != */* ]]; then
  PYTHON=$(command -v "$PYTHON" || true)
fi
[[ -x "$PYTHON" ]] || { printf 'Python not found: %s\n' "$PYTHON" >&2; exit 2; }

resolve_ha_python() {
  if [[ -z $HA_PYTHON ]]; then
    if [[ -x "$ROOT/../ha-voip-lab/.venv/bin/python" ]]; then
      HA_PYTHON="$ROOT/../ha-voip-lab/.venv/bin/python"
    elif "$PYTHON" -c 'import homeassistant' >/dev/null 2>&1; then
      HA_PYTHON=$PYTHON
    fi
  elif [[ $HA_PYTHON != */* ]]; then
    HA_PYTHON=$(command -v "$HA_PYTHON" || true)
  fi
  [[ -n $HA_PYTHON && -x $HA_PYTHON ]] || {
    printf '%s\n' \
      "Home Assistant test Python not found; set HA_PYTHON or install requirements-ha-test.txt" >&2
    exit 2
  }
}

cd "$ROOT"
if [[ $MODE == pbx-types ]]; then
  resolve_ha_python
  # An inherited source overlay can classify repository modules as installed
  # third-party dependencies. Follow imports from the checkout and inspect HA
  # through its actual interpreter, even if mypy runs in a separate tools venv.
  exec env -u PYTHONPATH -u MYPYPATH "${MYPY_PYTHON:-$HA_PYTHON}" -m mypy \
    --strict --python-version 3.14 --python-executable "$HA_PYTHON" \
    --explicit-package-bases --no-incremental --cache-dir /dev/null \
    --show-error-codes --show-column-numbers --no-color-output --no-pretty \
    custom_components/voip_stack/pbx custom_components/voip_stack/apps
fi
if [[ $MODE == pbx-fast ]]; then
  path_mode=not-applicable
else
path_mode=$(
  ./scripts/yaml_paths.sh status |
    awk '$NF == "local" || $NF == "remote" { if (!mode) mode = $NF } END { print mode }'
)
[[ $path_mode == "local" || $path_mode == "remote" ]] || {
  printf '%s\n' "YAML paths are mixed or unknown" >&2
  exit 2
}
fi

pytest_args=(tests -q --tb=short)
ha_tests=(
  tests/test_ring_group.py
  tests/test_hold_media_adapters.py
  tests/test_preanswered_media_receipt.py
  tests/test_sip_audio_acquisition.py
  tests/test_outbound_lifecycle_runtime.py
  tests/test_forward_operation_ownership_ha.py
  tests/test_inbound_softphone_routing.py
  tests/test_routing_selection_admission_ha.py
  tests/test_participant_context_ha.py
  tests/test_direct_uas_attended_browser_ha.py
  tests/test_direct_uas_attended_transfer_ha.py
  tests/test_camera_h264_direction_contract_ha.py
  tests/test_inbound_camera_contract_ha.py
  tests/test_voicemail_forward_preflight_ha.py
  tests/test_browser_parking_call_chromium_ha.py
  tests/test_collected_forward_policy_ha.py
  tests/test_collected_local_policy_ha.py
  tests/test_external_ivr_dtmf_contract_ha.py
  tests/test_ivr_pause_routing_contract_ha.py
  tests/test_retained_video_refusal_ha.py
  tests/test_optional_video_connection_ha.py
  tests/test_native_browser_authorization_chromium_ha.py
  tests/test_registered_call_photo_chromium_ha.py
  tests/test_browser_audio_main_stall_ha.py
  tests/test_unprivileged_sipp_ha.py
  tests/test_native_route_precedence_ha.py
  tests/test_terminal_causes_ha.py
  tests/test_browser_controller_handoff_ha.py
  tests/test_replaces_identity_ha.py
  tests/test_replaces_browser_identity_chromium_ha.py
  tests/test_ha_group_participant_identity_ha.py
  tests/test_local_call_media_shutdown_ha.py
  tests/test_browser_parking_atomic_ha.py
  tests/test_local_browser_retirement_ha.py
  tests/test_local_route_retirement_ha.py
  tests/test_retained_source_video_intent_ha.py
  tests/test_bridge_source_video_contract_wire_ha.py
  tests/test_browser_video_generation_admission_ha.py
  tests/test_conference_media_transition_ha.py
  tests/test_parked_codec_change_ha.py
  tests/test_sip_media_finalization_ha.py
  tests/test_video_hold_activation_ha.py
  tests/test_direct_camera_witness_ha.py
  tests/test_preanswered_media_owner_ha.py
  tests/test_browser_application_rollback_ha.py
  tests/test_browser_attachment_rollback_ha.py
  tests/test_browser_application_admission_ha.py
  tests/test_forward_group_settlement_ha.py
  tests/test_browser_fork_selection_ha.py
  tests/test_prepared_video_transcoder_ha.py
  tests/test_video_answer_contract_ha.py
  tests/test_browser_media_descriptors_ha.py
  tests/test_queue_join_waiting_caller_ha.py
  tests/test_prepared_endpoint_compensation_ha.py
  tests/test_uas_local_refresh_media_ha.py
  tests/test_uas_gateway_refresh_ha.py
  tests/test_local_transfer_atomic_ha.py
  tests/test_parking_atomic_owner_ha.py
  tests/test_permanent_audio_leg_ha.py
  tests/test_video_leg_connections_ha.py
  tests/test_uas_video_rejected_audio_ha.py
  tests/test_debug_capture_media_ha.py
  tests/test_forward_default_local_call_ha.py
  tests/test_pbx_device_ha.py
  tests/test_pickup_preliminary_session_ha.py
  tests/test_incoming_pickup_cleanup_ha.py
  tests/test_incoming_pickup_finalize_ha.py
  tests/test_absorbed_dtmf_commands_ha.py
  tests/test_pbx_media_diagnostics.py
  tests/test_sip_client_remote_video_nat_ha.py
  tests/test_video_transcoder_concurrency_ha.py
  tests/test_identity_admin_audit_ha.py
  tests/test_canonical_hardware_directory_ha.py
  tests/test_answer_contract_direction_ha.py
  tests/test_media_transfer_audit_ha.py
  tests/test_media_rtp_audit_ha.py
  tests/test_refer_deadline_audit_ha.py
  tests/test_blind_transfer_voicemail_audio_ha.py
  tests/test_identity_audit_regressions_ha.py
  tests/test_authorization_boundary_ha.py
  tests/test_media_continuity_contract_ha.py
  tests/test_browser_pcm_edge_ha.py
  tests/test_browser_replacement_media_chromium_ha.py
  tests/test_call_account_filters_ha.py
  tests/test_group_configuration_native_ha.py
  tests/test_local_video_intent_ha.py
  tests/test_media_adapter_plan_ha.py
  tests/test_media_consolidation_ha.py
  tests/test_media_consumers_consolidation_ha.py
  tests/test_native_blind_transfer_handoff_ha.py
  tests/test_registrar_storage_ha.py
  tests/test_session_refresh_consolidation_ha.py
  tests/test_sip_account_username_identity_ha.py
  tests/test_sip_transaction_loss_ha.py
  tests/test_video_relay_role_handoff_ha.py
  tests/test_media_contract_expectations_ha.py
  tests/test_media_duplex_receive_budget_ha.py
  tests/test_local_call_media_packet_time_ha.py
  tests/test_media_nat_source_ha.py
  tests/test_owned_sip_source_ha.py
  tests/test_forward_continuation_ha.py
  tests/test_replacement_grant_owner_ha.py
  tests/test_dahua_offer_payload_seed_ha.py
  tests/test_community_independent_peer_ha.py
  tests/test_hikvision_independent_peer_ha.py
  tests/test_community_video_baresip_ha.py
  tests/test_complete_offer_contracts_ha.py
  tests/test_fanvil_blf_pickup_wire_ha.py
  tests/test_trunk_voicemail_ha.py
  tests/test_trunk_direct_pending_ha.py
  tests/test_assist_core_boundary_ha.py
  tests/test_media_account_authorization_ha.py
  tests/test_queue_select_ha.py
  tests/test_sip_account_control_ha.py
  tests/test_physical_phone_flow_ha.py
  tests/test_physical_phone_contacts_ha.py
  tests/test_physical_phone_runtime_ha.py
  tests/test_physical_phone_entity_ha.py
  tests/test_physical_phone_pnp_ha.py
  tests/test_physical_phone_dhcp_ha.py
  tests/test_physical_phone_enrollment_ha.py
  tests/test_physical_phone_delivery_url_ha.py
  tests/test_paging_authorization_ha.py
  tests/test_owned_cleanup_ha.py
  tests/test_queue_activity_ha.py
  tests/test_native_route_window_ha.py
  tests/test_group_devices_ha.py
  tests/test_group_lifecycle_review_ha.py
  tests/test_queue_agent_blf_ha.py
  tests/test_queue_agent_wire_ha.py
  tests/test_assist_call_tools_ha.py
  tests/test_assist_call_forward_ha.py
  tests/test_inbound_did_ha.py
  tests/test_inbound_did_bridge_ha.py
  tests/test_inbound_did_direct_ha.py
  tests/test_esphome_provisioning_batch_ha.py
  tests/test_legacy_esphome_settings_migration_ha.py
  tests/test_paging_ha.py
  tests/test_paging_autoanswer_interop_ha.py
  tests/test_browser_paging_ha.py
  tests/test_browser_paging_source_ha.py
  tests/test_queue_call_ha.py
  tests/test_queue_baresip_ha.py
  tests/test_baresip_call_pictures_ha.py
  tests/test_phone_routing_ha.py
  tests/test_phone_settings_ha.py
  tests/test_phone_policy_runtime_ha.py
  tests/test_phone_state_ha.py
  tests/test_phone_monitor_ha.py
  tests/test_popup_frontend_ha.py
  tests/test_camera_preference_directory_ha.py
  tests/test_esphome_state_discovery_ha.py
  tests/test_esphome_account_state_authority_ha.py
  tests/test_local_browser_pickup_video_ha.py
  tests/test_esp_screenshot_homeassistant.py
  tests/test_ldap_directory_ha.py
  tests/test_ldap_provisioning_ha.py
  tests/test_ldap_standard_extensions_ha.py
  tests/test_phone_services_ha.py
  tests/test_phone_services_lifecycle_ha.py
  tests/test_trunk_config_flow.py
  tests/test_trunk_media_config_ha.py
  tests/test_media_nat_demux_ha.py
  tests/test_trunk_catalog_ha.py
  tests/test_trunk_calls_ha.py
  tests/test_trunk_codec_policy_ha.py
  tests/test_contact_profile_ha.py
  tests/test_trunk_access_ha.py
  tests/test_trunk_transfer_access.py
  tests/test_automation_call.py
  tests/test_voicemail_ha.py
  tests/test_voicemail_readiness_ha.py
  tests/test_rtp_ownership_stress_ha.py
  tests/test_group_mailbox_ownership_ha.py
  tests/test_voicemail_transfer_ha.py
  tests/test_mwi_unregister_ha.py
  tests/test_call_ivr_ha.py
  tests/test_voicemail_baresip_ha.py
  tests/test_sip_phone_transfers_ha.py
  tests/test_refer_account_identity_ha.py
  tests/test_registered_trunk_remote_bye_ha.py
  tests/test_trunk_receive_budget_ha.py
  tests/test_audio_splice_ha.py
  tests/test_media_call_lifetime_ha.py
  tests/test_retired_participant_authority_ha.py
  tests/test_pbx_defaults_ha.py
  tests/test_parking_lot_ha.py
  tests/test_source_video_updates_ha.py
  tests/test_media_signaling_contract_ha.py
  tests/test_parking_audio_pickup_ha.py
  tests/test_parking_startup_owner_ha.py
  tests/test_parking_ready_projection_ha.py
  tests/test_parking_card_video_pickup_ha.py
  tests/test_local_audio_backend_return_ha.py
  tests/test_obsolete_hold_settlement_ha.py
  tests/test_parking_video_recovery_ha.py
  tests/test_parking_audio_rtcp_adoption_ha.py
  tests/test_sip_video_pickup_intent_ha.py
  tests/test_owned_video_hold_sequence_ha.py
  tests/test_retained_jpeg_offer_contract_ha.py
  tests/test_parked_browser_video_retarget_ha.py
  tests/test_parked_camera_resume_ha.py
  tests/test_retained_remote_video_readmission_ha.py
  tests/test_retained_browser_video_handoff_ha.py
  tests/test_parking_prepare_rtcp_failure_ha.py
  tests/test_parking_browser_rollback_ha.py
  tests/test_parking_cutover_race_ha.py
  tests/test_sip_hold_monitor_ha.py
  tests/test_transfer_dialog_projection_ha.py
  tests/test_transfer_cancel_response_ha.py
  tests/test_local_video_parking_ha.py
  tests/test_atomic_bridge_media_ha.py
  tests/test_parking_video_lifecycle_ha.py
  tests/test_parking_video_transcode_ha.py
  tests/test_video_originate_unknown_ha.py
  tests/test_logical_transfer_wire_ha.py
  tests/test_call_recording_ha.py
  tests/test_esphome_origination_ha.py
  tests/test_sip_phone_policy_ha.py
  tests/test_call_pickup_ha.py
  tests/test_group_pickup_regressions_ha.py
  tests/test_dialog_info_ha.py
  tests/test_presence_endpoints_ha.py
  tests/test_notify_transport_ha.py
  tests/test_automation_originate_ha.py
  tests/test_announcement_media_ha.py
  tests/test_call_trigger.py
  tests/test_call_received_notification_recipe_ha.py
  tests/test_call_deadlines_runtime.py
  tests/test_automation_route_result.py
  tests/test_entity_rename_ha.py
  tests/test_ha_integration_runtime.py
  tests/test_ha_call_transfer.py
  tests/test_card_transfer_ha.py
  tests/test_ha_assist_speech.py
  tests/test_assist_intent_responses_ha.py
  tests/test_local_source_runtime.py
  tests/test_browser_phone_policy_ha.py
  tests/test_browser_phone_owner_ha.py
  tests/test_browser_automation_contact_ha.py
  tests/test_conference_service_ha.py
  tests/test_conference_browser_chromium_ha.py
  tests/test_outbound_dial_paths_ha.py
  tests/test_browser_answer_noanswer_race_ha.py
  tests/test_browser_logical_availability_ha.py
  tests/test_popup_closed_app_receiver_ha.py
  tests/test_account_consolidation_ha.py
  tests/test_account_settings_transactions_ha.py
  tests/test_account_identity_ha.py
  tests/test_account_migration_diagnostics_ha.py
  tests/test_legacy_call_state_retirement_ha.py
  tests/test_account_login_migration_ha.py
  tests/test_account_client_snapshot_ha.py
  tests/test_authorization_registry_ha.py
  tests/test_native_phone_primitives_ha.py
  tests/test_physical_phone_user_journey_ha.py
  tests/test_physical_phone_apply_ha.py
  tests/test_account_physical_bindings_ha.py
  tests/test_account_dialing_ha.py
  tests/test_canonical_account_calls_ha.py
  tests/test_ha_bindings_ha.py
  tests/test_sip_feature_sync_ha.py
  tests/test_account_logbook_ha.py
  tests/test_shared_account_fork_ha.py
  tests/test_shared_account_browser_handoff_ha.py
  tests/test_browser_retained_refer_ha.py
  tests/test_browser_source_parking_ha.py
  tests/test_known_sip_uri_routing_ha.py
  tests/test_shared_account_policy_ha.py
  tests/test_shared_account_projection_ha.py
  tests/test_shared_account_codec_media_ha.py
  tests/test_shared_codec_peer_ports_ha.py
  tests/test_shared_account_fork_invalid_media_ha.py
  tests/test_shared_account_mixed_defaults_ha.py
  tests/test_shared_account_fidelity_ha.py
  tests/test_explicit_linear_codec_offers_ha.py
  tests/test_g726_named_rtp_oracle_ha.py
  tests/test_g72640_itu_reference_ha.py
  tests/test_canonical_account_parking_ha.py
  tests/test_bridge_audio_common_wire_ha.py
  tests/test_bridge_independent_ptime_ha.py
  tests/test_bridge_repacketize_ha.py
  tests/test_bridge_local_tx_capabilities_ha.py
  tests/test_audio_negotiation_matrix_ha.py
  tests/test_media_corpus_ha.py
  tests/test_media_codec_registry_ha.py
  tests/test_media_static_payloads_ha.py
  tests/test_media_negotiator_api_ha.py
  tests/test_media_active_entrypoints_ha.py
  tests/test_media_reduced_binding_offer_ha.py
  tests/test_media_complete_offers_ha.py
  tests/test_codec_policy_rows_ha.py
  tests/test_media_packet_time_ha.py
  tests/test_media_payload_map_ha.py
  tests/test_media_leg_corpus_ha.py
  tests/test_media_single_engine_ha.py
  tests/test_reliable_initial_offer_ha.py
  tests/test_media_unanchored_answer_ha.py
  tests/test_media_offer_plan_ha.py
  tests/test_media_renegotiation_rules_ha.py
  tests/test_media_offer_mirror_ha.py
  tests/test_inbound_factory_flow_audio_ha.py
  tests/test_sip_capabilities_ha.py
  tests/test_sip_negotiation_capabilities_runtime.py
  tests/test_ha_generic_negotiation_ha.py
  tests/test_browser_contact_audio_ha.py
  tests/test_udp_outbound_flow_ha.py
  tests/test_contact_audio_routing_ha.py
  tests/test_rtp_offer_reservation_ha.py
  tests/test_delayed_rtp_reservation_ha.py
  tests/test_prebound_media_consumers_ha.py
  tests/test_managed_phones_ha.py
  tests/test_phone_directory_ha.py
  tests/test_phone_service_selectors_ha.py
  tests/test_esphome_provisioning_optional_ha.py
  tests/test_ha_sip_application.py
  tests/test_phone_control_ha.py
  tests/test_call_forwarder_behavior.py
  tests/test_endpoint_dialing.py
  tests/test_outbound_bridge_commit.py
  tests/test_call_projection.py
  tests/test_committed_projection_ha.py
  tests/test_lifecycle_event_contract_ha.py
  tests/test_retained_browser_video_ha.py
  tests/test_route_abort.py
  tests/test_invite_router_behavior.py
  tests/test_ring_group_orchestrator_behavior.py
  tests/test_trunk_inbound_router_behavior.py
  tests/test_browser_video_intent.py
  tests/test_browser_video_intent_concurrency_ha.py
  tests/test_video_keepalive_runtime.py
  tests/test_video_socket_gap.py
  tests/test_video_io_lifecycle_ha.py
  tests/test_video_receive_workers_ha.py
  tests/test_media_sip_audit_regressions_ha.py
  tests/test_account_projection_privacy_ha.py
  tests/test_held_account_projection_ha.py
  tests/test_replaces_route_projection_ha.py
  tests/test_video_transcoder.py
  tests/test_sip_video_relay.py
  tests/test_accept_video_service_ha.py
  tests/test_bridge_video_framerate_wire_ha.py
  tests/test_camera_intent_wire_ha.py
  tests/test_camera_standard_intent_wire_ha.py
  tests/test_imageattr_ws.py
  tests/test_video_transcoder_cadence.py
  tests/test_video_direction_generation_ha.py
  tests/test_cn_negotiation_edges.py
  tests/test_cn_negotiation_ha.py
  tests/test_codec_policy_forms_ha.py
  tests/test_codec_bootstrap_ha.py
  tests/test_codec_settings_ha.py
  tests/test_counterpart_display_ha.py
  tests/test_bridge_connected_identity_wire_ha.py
  tests/test_dialog_payload_lifetime_ha.py
  tests/test_dialog_subscription_lease_ha.py
  tests/test_directory_consumers_ha.py
  tests/test_dtmf_media_commit_ha.py
  tests/test_release_trunk_contact_ha.py
  tests/test_media_generic_compatibility_ha.py
  tests/test_send_dtmf_action_ha.py
  tests/test_prepared_audio_cleanup_ha.py
  tests/test_large_outbound_invite_ha.py
  tests/test_media_bridge_plan_ha.py
  tests/test_notify_tcp_recovery_ha.py
  tests/test_one_way_answer_ha.py
  tests/test_pbx_route_gate_ha.py
  tests/test_sdp_attribute_isolation_ha.py
  tests/test_trunk_retirement_ha.py
  tests/test_trunk_migration_recovery_ha.py
  tests/test_legacy_trunk_preservation_ha.py
  tests/test_legacy_trunk_placeholder_ha.py
  tests/test_trunk_notice_storage_ha.py
  tests/test_trunk_notice_completion_ha.py
  tests/test_trunk_legacy_policy_ha.py
  tests/test_browser_early_media_pcm_ha.py
  tests/test_shared_account_direct_video_ha.py
  tests/test_call_recording_participant_ha.py
  tests/test_account_paging_ha.py
  tests/test_account_paging_broadcast_ha.py
  tests/test_application_preparation_ha.py
  tests/test_audit_paging_admission_ha.py
  tests/test_audit_queue_transfer_budget_ha.py
  tests/test_audit_trunk_destination_ha.py
  tests/test_browser_early_media_ha.py
  tests/test_browser_paging_admission_ha.py
  tests/test_peer_trunk_ingress_ha.py
  tests/test_trunk_automation_ingress_ha.py
  tests/test_bridge_failure_status_ha.py
  tests/test_pickup_paging_ringing_ha.py
  tests/test_projection_work_ha.py
  tests/test_ringing_budget_wire_ha.py
  tests/test_ringing_policy_configuration_ha.py
  tests/test_sip_auth_terminal_ha.py
  tests/test_sip_dtmf_selected_contract_ha.py
  tests/test_sip_event_capacity_ha.py
  tests/test_trunk_caller_policy_ha.py
  tests/test_trunk_connected_identity_policy_ha.py
  tests/test_trunk_domain_paths_ha.py
  tests/test_trunk_group_outcome_ha.py
  tests/test_trunk_identity_form_ha.py
  tests/test_trunk_route_outcomes_ha.py
  tests/test_trunk_route_resolution_ha.py
  tests/test_two_ha_peer_calls_ha.py
  tests/test_audio_rtcp_lifetime_ha.py
  tests/test_automation_contact_device_ha.py
  tests/test_automation_contact_trigger_ha.py
  tests/test_contact_paging_parking_durations_ha.py
  tests/test_duration_migration_ha.py
  tests/test_duration_migration_repair_ha.py
  tests/test_duration_public_configuration_ha.py
  tests/test_duration_semantic_bridge_ha.py
  tests/test_advanced_policy_repair_ha.py
  tests/test_repair_policy_messages_ha.py
  tests/test_repair_canonical_limits_ha.py
  tests/test_migration_preflight_recovery_ha.py
  tests/test_duration_runtime_requirements_ha.py
  tests/test_unlimited_duration_policy_ha.py
  tests/test_parking_policy_cutover_ha.py
  tests/test_sip_admission_hardening_ha.py
  tests/test_trunk_destination_projection_ha.py
  tests/test_local_redirect_ha.py
  tests/test_forwarded_local_redirect_ha.py
  tests/test_audio_rtcp_duplicate_wire_ha.py
  tests/test_audio_rtcp_negotiated_disabled_ha.py
  tests/test_queue_membership_autocreate_ha.py
)
ha_ignores=()
# New HA contracts must join their lane before pytest imports them. Markers
# alone filter after collection, when a non-HA interpreter is already too late.
for test_path in tests/*_ha.py; do
  [[ -f $test_path ]] || continue
  found=0
  for listed in "${ha_tests[@]}"; do
    [[ $listed != "$test_path" ]] || { found=1; break; }
  done
  [[ $found == 1 ]] || ha_tests+=("$test_path")
done
for test_path in "${ha_tests[@]}"; do
  ha_ignores+=("--ignore=$test_path")
done
common_pytest_args=()
if [[ $MODE == ha ]]; then
  KEEP_GOING=1
fi
if [[ $KEEP_GOING -eq 1 ]]; then
  common_pytest_args+=(--maxfail=0)
fi
if [[ -n $SEED ]]; then
  [[ $SEED =~ ^[0-9]+$ ]] || { printf '%s\n' "Seed must be numeric" >&2; exit 2; }
  export PYTHONHASHSEED=$SEED
  common_pytest_args+=(--hypothesis-seed "$SEED")
fi

export YAML_PATH_MODE=$path_mode

case "$MODE" in
  pbx-fast)
    mapfile -t pbx_tests < <("$PYTHON" scripts/pbx_test_scope.py)
    [[ ${#pbx_tests[@]} -gt 0 ]] || { printf '%s\n' "PBX test selection is empty" >&2; exit 2; }
    # Pytest deliberately collects an explicitly named file even if --ignore
    # also names it. Filter HA files before passing this explicit scope list.
    declare -A pbx_excluded=()
    for test_path in "${ha_tests[@]}" tests/test_documentation_contract.py tests/test_text_style.py; do
      pbx_excluded["$test_path"]=1
    done
    pbx_fast_tests=()
    for test_path in "${pbx_tests[@]}"; do
      [[ -v pbx_excluded["$test_path"] ]] || pbx_fast_tests+=("$test_path")
    done
    [[ ${#pbx_fast_tests[@]} -gt 0 ]] || { printf '%s\n' "PBX fast test selection is empty" >&2; exit 2; }
    pytest_args=("${pbx_fast_tests[@]}" -q --tb=short)
    pytest_args+=(-m "not ha and not js_runtime and not browser_real and not live and not mutation and not slow and not diagnostic_reference")
    ;;
  fast)
    pytest_args+=("${ha_ignores[@]}")
    pytest_args+=(--ignore=tests/test_documentation_contract.py --ignore=tests/test_text_style.py)
    pytest_args+=(-m "not ha and not js_runtime and not browser_real and not live and not mutation and not slow and not diagnostic_reference")
    ;;
  software-full)
    "$PYTHON" -m ruff check custom_components/voip_stack scripts tests tools/esp_profile.py
    "$PYTHON" - <<'PY'
import importlib.metadata
import json
from pathlib import Path
import re

expected = re.search(r"@([0-9a-f]{40})", Path('requirements-firmware-test.txt').read_text()).group(1)
try:
    distribution = importlib.metadata.distribution('esphome')
    receipt = json.loads(distribution.read_text('direct_url.json') or '{}')
except importlib.metadata.PackageNotFoundError:
    receipt = {}
if receipt.get('vcs_info', {}).get('commit_id') != expected:
    raise SystemExit('Install requirements-firmware-test.txt in the selected test Python before software-full')
PY
    pytest_args+=("${ha_ignores[@]}")
    pytest_args+=(--ignore=tests/test_documentation_contract.py --ignore=tests/test_text_style.py)
    pytest_args+=(-o tmp_path_retention_policy=failed)
    pytest_args+=(-m "not live and not mutation and not browser_real and not diagnostic_reference")
    ;;
  editorial)
    pytest_args=(tests/test_documentation_contract.py tests/test_text_style.py -q --tb=short)
    ;;
  browser)
    "$PYTHON" - <<'PY'
import importlib.util
import shutil
import sys

missing = [name for name in ('chromium', 'ffmpeg') if shutil.which(name) is None]
missing += [name for name in ('playwright', 'aiohttp') if importlib.util.find_spec(name) is None]
if missing:
    sys.exit('Browser suite requires: ' + ', '.join(missing) +
             '. Install requirements-browser-test.txt, Chromium and FFmpeg.')
PY
    pytest_args=(
      tests/test_dashboard_transfer_surface_browser.py
      tests/test_dashboard_incoming_layout_browser.py
      tests/test_dashboard_intent_browser.py
      tests/test_dashboard_contact_projection_browser.py
      tests/test_dashboard_identity_browser.py
      tests/test_dashboard_late_video_browser.py
      tests/test_dashboard_rebind_browser.py
      tests/test_phonebook_card_browser.py
      tests/test_frontend_card_browser_layout.py
      tests/test_frontend_card_ux_browser.py
      tests/test_frontend_call_hold_browser.py
      tests/test_frontend_call_photo_browser.py
      tests/test_frontend_answer_coalescing.py
      tests/test_esp_mirror_editor_browser.py
      tests/test_remote_screen_browser.py
      tests/test_esp_mirror_native_controls_browser.py
      tests/test_frontend_video_browser.py
      tests/test_frontend_video_geometry_browser.py
      tests/test_frontend_video_runtime.py
      tests/test_frontend_popup_browser.py
      tests/test_frontend_document_presence_browser.py
      tests/test_provisioning_panel_browser.py
      tests/test_contacts_panel_browser.py
      tests/test_contact_voicemail_browser.py
      tests/test_quick_dial_admin_browser.py
      tests/test_bulk_contact_visibility_browser.py
      tests/test_contact_files_guidance_browser.py
      tests/test_contact_sources_guidance_browser.py
      tests/test_phonebook_picker_browser.py
      tests/test_frontend_cold_start.py
      tests/test_video_decoder_recovery_browser.py
      tests/test_browser_audio_startup.py
      tests/test_browser_call_lifecycle.py
      tests/test_browser_video_lifecycle.py
      tests/test_frontend_media_devices_runtime.py
      tests/test_dashboard_card_runtime.py
      tests/test_camera_answer_intent_runtime.py
      tests/test_dashboard_camera_originate_runtime.py
      tests/test_transfer_cancel_browser.py
      tests/test_imageattr_browser.py
      -q --tb=short -m browser_real
    )
    ;;
  browser-ha)
    resolve_ha_python
    [[ -n ${VOIP_BROWSER_PYTHON:-} ]] || {
      printf '%s\n' "Set VOIP_BROWSER_PYTHON to the browser lane's Playwright interpreter" >&2
      exit 2
    }
    if [[ $VOIP_BROWSER_PYTHON != */* ]]; then
      VOIP_BROWSER_PYTHON=$(command -v "$VOIP_BROWSER_PYTHON" || true)
    fi
    [[ -x $VOIP_BROWSER_PYTHON ]] || {
      printf 'Browser test Python not found: %s\n' "$VOIP_BROWSER_PYTHON" >&2
      exit 2
    }
    export VOIP_BROWSER_PYTHON
    "$VOIP_BROWSER_PYTHON" - <<'PY'
import importlib.util
import shutil
import sys

missing = [name for name in ('chromium', 'ffmpeg') if shutil.which(name) is None]
missing += [name for name in ('playwright',) if importlib.util.find_spec(name) is None]
if missing:
    sys.exit('Coupled browser suite requires: ' + ', '.join(missing) +
             '. Install requirements-browser-test.txt, Chromium and FFmpeg in the browser lane.')
PY
    "$HA_PYTHON" - <<'PY'
import importlib.util
import sys

missing = [name for name in ('homeassistant', 'pytest_homeassistant')
           if importlib.util.find_spec(name) is None]
if missing:
    sys.exit('Coupled browser suite requires native HA dependencies: ' + ', '.join(missing) +
             '. Install requirements-ha-test.txt in HA_PYTHON.')
PY
    PYTHON=$HA_PYTHON
    pytest_args=(
      "${ha_tests[@]}"
      -m "ha and browser_real and not live and not diagnostic_reference"
      -q --tb=short
    )
    ;;
  peer)
    peer_tests=(
      tests/test_sip_protocol.py
      tests/test_sip_video_activation_replay.py
      tests/test_sip_registrar.py
      tests/test_sip_rtp_dtmf.py
      tests/test_sip_uri.py
      tests/test_assist_runtime.py
    )
    printf 'suite=peer yaml_paths=%s process_isolation=1\n' "$path_mode"
    status=0
    for peer_test in "${peer_tests[@]}"; do
      printf 'suite=peer test=%s\n' "$peer_test"
      command=("$PYTHON" -m pytest "$peer_test" -q --tb=short "${common_pytest_args[@]}")
      "${command[@]}" || {
        status=$?
        [[ $KEEP_GOING -eq 1 ]] || exit "$status"
      }
    done
    exit "$status"
    ;;
  coverage)
    resolve_ha_python

    coverage_file="$ROOT/.coverage"
    rm -f "$coverage_file" "$ROOT"/.coverage.*

    coverage_args=(
      --cov=custom_components/voip_stack
      --cov-branch
      --cov-context=test
      --cov-fail-under=0
      --cov-report=
    )
    regular_args=(
      tests
      -q
      --tb=short
      "${ha_ignores[@]}"
      -m "not architecture and not ha and not live and not mutation and not browser_real and not diagnostic_reference"
      "${coverage_args[@]}"
    )
    ha_args=(
      "${ha_tests[@]}"
      -m "not live and not browser_real and not diagnostic_reference"
      -q
      --tb=short
      "${coverage_args[@]}"
      --cov-append
    )
    regular_args+=("${common_pytest_args[@]}")
    ha_args+=("${common_pytest_args[@]}")

    printf 'suite=coverage phase=regular yaml_paths=%s\n' "$path_mode"
    COVERAGE_FILE=$coverage_file "$PYTHON" -m pytest "${regular_args[@]}"
    printf 'suite=coverage phase=ha yaml_paths=%s\n' "$path_mode"
    COVERAGE_FILE=$coverage_file "$HA_PYTHON" -m pytest "${ha_args[@]}"
    "$PYTHON" -m coverage report --show-missing --skip-covered
    exec "$PYTHON" -m coverage xml
    ;;
  calls)
    resolve_ha_python
    PYTHON=$HA_PYTHON
    pytest_args=(
      tests/test_sip_account_control_ha.py::test_registered_call_to_literal_name_keeps_the_registered_sip_identity
      tests/test_sip_phone_transfers_ha.py::test_attended_transfer_reuses_destination_and_delivers_duplex_audio
      tests/test_shared_account_fork_ha.py::test_source_cancel_stops_both_shared_contacts_and_releases_all_owners
      tests/test_shared_account_fork_ha.py::test_ha_winner_acknowledges_and_retires_late_sip_200_without_losing_claim
      tests/test_call_wait_audio_ha.py::test_unstaffed_trunk_to_empty_automation_hears_only_the_greeting
      'tests/test_call_wait_audio_ha.py::test_music_repeats_sample_exactly_until_answer[partial-frame-True]'
      tests/test_answered_ringing_ha.py
      tests/test_answered_progress_ha.py::test_one_offer_at_a_time_can_play_and_the_next_can_take_over
      tests/test_assist_repeat_calls_ha.py::test_empty_transcripts_silently_reopen_the_same_call
      -q --tb=short
    )
    ;;
  ha)
    resolve_ha_python
    PYTHON=$HA_PYTHON
    pytest_args=(
      "${ha_tests[@]}"
      -m "not live and not browser_real and not diagnostic_reference"
      -q
      --tb=short
    )
    ;;
  js-runtime)
    pytest_args+=("${ha_ignores[@]}")
    pytest_args+=(-m "js_runtime and not browser_real")
    ;;
  fault)
    pytest_args+=("${ha_ignores[@]}")
    pytest_args+=(-m fault)
    ;;
  mutation)
    # Crashing mutants are already recorded as detected. Core files add no
    # evidence and can exhaust a runner before the mutation score is emitted.
    ulimit -c 0
    git_dir=$(git rev-parse --path-format=absolute --git-dir)
    common_dir=$(git rev-parse --path-format=absolute --git-common-dir)
    [[ $git_dir != "$common_dir" ]] || {
      printf '%s\n' "Mutation tests require a disposable git worktree" >&2
      exit 2
    }
    "$PYTHON" scripts/check_mutation_score.py --config pyproject.toml --preflight
    if [[ -n $HA_PYTHON ]]; then
      if [[ $HA_PYTHON != */* ]]; then
        HA_PYTHON=$(command -v "$HA_PYTHON" || true)
      fi
      [[ -x $HA_PYTHON ]] || {
        printf 'HA test Python not found: %s\n' "$HA_PYTHON" >&2
        exit 2
      }
      ha_site_packages=$(
        "$HA_PYTHON" -c \
          'import site; print(site.getsitepackages()[0])'
      )
      export PYTHONPATH="$ha_site_packages${PYTHONPATH:+:$PYTHONPATH}"
    fi
    # Load only the plugins required by pytest.ini and the selected tests,
    # plus the mutmut 3.7 adapter. Keep unrelated HA fixtures out of this lane.
    export PYTHONPATH="$ROOT/scripts${PYTHONPATH:+:$PYTHONPATH}"
    export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
    export PYTEST_PLUGINS=pytest_asyncio.plugin,pytest_timeout,pytest_socket,_hypothesis_pytestplugin,check_mutation_score
    if [[ ${#MUTANTS[@]} -gt 0 ]]; then
      "$PYTHON" -m mutmut run --max-children 2 "${MUTANTS[@]}"
      exec "$PYTHON" scripts/check_mutation_score.py --config pyproject.toml --sample "${MUTANTS[@]}"
    fi
    "$PYTHON" -m mutmut run
    "$PYTHON" -m mutmut export-cicd-stats
    exec "$PYTHON" scripts/check_mutation_score.py --config pyproject.toml \
      mutants/mutmut-cicd-stats.json
    ;;
  *)
    printf 'Unknown suite: %s\n' "$MODE" >&2
    usage >&2
    exit 2
    ;;
esac

pytest_args+=("${common_pytest_args[@]}")
if [[ -n $SHARD$SHARD_MANIFEST ]]; then
  pytest_args+=(-p scripts.software_shards_plugin)
  [[ -z $SHARD ]] || pytest_args+=(--shard "$SHARD")
  [[ -z $SHARD_MANIFEST ]] || pytest_args+=(--shard-manifest "$SHARD_MANIFEST")
fi
printf 'suite=%s yaml_paths=%s fail_fast=%s seed=%s\n' \
  "$MODE" "$path_mode" "$((1 - KEEP_GOING))" "${SEED:-automatic}"
if [[ -n $PARALLEL_SHARDS ]]; then
  # Fixed SIP and RTP ports forbid sharing one network stack between shards.
  exec "$PYTHON" scripts/software_shards.py run --count "$PARALLEL_SHARDS" \
    --results-dir "${SHARD_RESULTS:-test-results}" \
    --work-dir "${SHARD_WORK:-${TMPDIR:-/var/tmp}/software-shards}" \
    -- "$PYTHON" -m pytest "${pytest_args[@]}"
fi
exec "$PYTHON" -m pytest "${pytest_args[@]}"
