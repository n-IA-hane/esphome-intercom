"""VoIP Stack integration for Home Assistant.

HA is a SIP softphone and SIP B2BUA/router for ESPHome SIP phones. Public call
control is expressed in SIP/SDP/RTP terms only; logical targets are resolved by
the central phonebook and routed through HA as SIP dialogs when needed.
"""

import asyncio
import logging
from builtins import ExceptionGroup

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, CoreState, Event, ServiceCall
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .config import (
    entry_assist_config as _entry_assist_config,
    entry_transport_config as _entry_transport_config,
    entry_trunk_config as _entry_trunk_config,
    transport_config as _get_transport_config,
)
from .config_entry_runtime import (
    async_config_entry_updated as _async_config_entry_updated,
    async_initialize_directory as _initialize_directory,
    async_refresh_directory as _refresh_directory,
    entry_phone_signature as _entry_phone_signature,
    entry_runtime_signature as _entry_runtime_signature,
)
from .const import (
    CONF_ASSIST_ENDPOINT_ENABLED,
    CONF_ASSIST_PIPELINE,
    CONF_ASSIST_INTENTS,
    CONF_DEBUG_MODE,
    CONF_INITIAL_PHONE_CREATED,
    CONF_MEDIA_CAPTURE,
    CONF_PREFERRED_PHONE_DEVICE_ID,
    CONF_SIP_VIDEO,
    CONF_AUTOMATION_ROUTING_ENABLED,
    CONF_TRUNK_DTMF_ENABLED,
    CONF_TRUNK_DTMF_TIMEOUT_MS,
    CONF_TRUNK_INBOUND_MODE,
    DOMAIN,
    TRUNK_INBOUND_MODE_DIRECT,
    TRUNK_INBOUND_MODE_DTMF,
)
from .endpoint_lifecycle import call_registry as _call_registry
from .esphome_state_bridge import (
    register_state_event_bridge as _register_esp_state_event_bridge,
)
from .peer_snapshot import (
    async_advertise_host as _ha_advertise_host,
)
from .service_endpoints import (
    async_require_phone_service_control as _require_phone_service_control,
    service_browser_endpoint as _service_browser_endpoint,
    service_configured_endpoint as _service_configured_endpoint,
)
from .phone_control import (
    CallControlRequest,
    OriginateRequest,
    PhoneAdapterRegistry,
    PhoneOperation,
)
from .softphone_forward import async_forward_browser_call as _forward_browser_call
from .phone_config import (
    async_ensure_phone_subentries,
    async_bootstrap_browser_phone,
    async_load_legacy_default_phone_overrides,
    async_setup_endpoint_registry,
    phone_subentries,
)
from .endpoint_device import async_ensure_endpoint_device
from .route_decisions import set_pending_route_decision as _set_pending_route_decision
from .runtime_data import (
    VoipStackConfigEntry,
    VoipStackRuntime,
    registration_data,
    runtime_data as _runtime_data,
)
from .contact_config import contact_dicts
from .websocket_api import async_register_websocket_api
from .browser_phone_runtime import (
    _async_load_ha_softphone_store,
    async_set_ha_softphone_settings,
)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_migrate_entry(
    hass: HomeAssistant, config_entry: VoipStackConfigEntry
) -> bool:
    """Migrate inbound routing options without changing existing behavior."""
    from .phone_config import PhoneRouteConflict
    from .repairs import async_sync_account_route_issue

    if config_entry.version < 2:
        data = dict(config_entry.data)
        raw_timeout = data.get(CONF_TRUNK_DTMF_TIMEOUT_MS, 3000)
        timeout_ms = int(raw_timeout or 0)
        if 0 <= timeout_ms <= 10:
            timeout_ms *= 1000
        legacy_dtmf = bool(data.get(CONF_TRUNK_DTMF_ENABLED, False)) and timeout_ms > 0
        mode = TRUNK_INBOUND_MODE_DTMF if legacy_dtmf else TRUNK_INBOUND_MODE_DIRECT
        data[CONF_TRUNK_INBOUND_MODE] = mode
        data[CONF_AUTOMATION_ROUTING_ENABLED] = False
        data[CONF_TRUNK_DTMF_ENABLED] = legacy_dtmf
        data[CONF_TRUNK_DTMF_TIMEOUT_MS] = timeout_ms
        hass.config_entries.async_update_entry(config_entry, data=data, version=2)
        _LOGGER.info("Migrated VoIP Stack inbound routing mode to %s", mode)
    if config_entry.version < 3:
        legacy_phone_data = await async_load_legacy_default_phone_overrides(
            hass,
            config_entry,
        )
        try:
            async_ensure_phone_subentries(hass, config_entry, default_overrides=legacy_phone_data)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP accounts: %s", error)
            return False
        hass.config_entries.async_update_entry(config_entry, version=3)
        _LOGGER.info("Migrated VoIP Stack phones to config subentries")
    if config_entry.version < 4:
        hass.config_entries.async_update_entry(config_entry, version=4)
        _LOGGER.info("Prepared VoIP Stack phones for Device-based selection")
    if config_entry.version < 5:
        data = dict(config_entry.data)
        data.setdefault(CONF_INITIAL_PHONE_CREATED, True)
        hass.config_entries.async_update_entry(config_entry, data=data, version=5)
        _LOGGER.info("Migrated VoIP Stack preferred-phone bootstrap state")
    if config_entry.version < 6:
        from .contact_config import contact_dicts, replace_contacts

        from .duration_config import INITIAL_SERVICE_TIMEOUTS
        replace_contacts(hass, config_entry, contact_dicts(config_entry),
                         automation_timeout=INITIAL_SERVICE_TIMEOUTS["automation_timeout"])
        hass.config_entries.async_update_entry(config_entry, version=6)
    if config_entry.version == 6 and config_entry.minor_version < 2:
        # Retire only the experimental native-app phones. mobile_app itself,
        # browser phones, SIP accounts and ESPHome devices remain untouched.
        for subentry in tuple(config_entry.subentries.values()):
            if subentry.subentry_type == "phone" and subentry.data.get("kind") == "companion":
                hass.config_entries.async_remove_subentry(config_entry, subentry.subentry_id)
        data = dict(config_entry.data)
        data.pop("companion_enabled", None)
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=2)
    if config_entry.version == 6 and config_entry.minor_version < 3:
        from .trunk_config import migrate_legacy_trunk
        migrate_legacy_trunk(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=3)
    if config_entry.version == 6 and config_entry.minor_version < 4:
        data = dict(config_entry.data)
        for feature in ("parking", "voicemail"):
            if feature in data:
                settings = dict(data[feature])
                settings.pop("enabled", None)
                data[feature] = settings
        data.pop("parking_enabled", None)
        data.pop("voicemail_enabled", None)
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=4)
    if config_entry.version < 7:
        from .phone_config import missing_sip_account_login_updates, migrate_browser_accounts
        try:
            missing_sip_account_login_updates(config_entry)
            migrate_browser_accounts(hass, config_entry)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP accounts: %s", error)
            return False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "phone_identity_conflict":
                from .repairs import async_sync_phone_identity_issue
                async_sync_phone_identity_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP accounts: account configuration or route namespace is invalid")
            return False
        async_sync_account_route_issue(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, version=7, minor_version=0)
    if config_entry.version == 7 and config_entry.minor_version < 1:
        from .phone_config import missing_sip_account_login_updates, migrate_phone_identity_storage
        try:
            missing_sip_account_login_updates(config_entry)
            migrate_phone_identity_storage(hass, config_entry)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP phone identities: %s", error)
            return False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "phone_identity_conflict":
                from .repairs import async_sync_phone_identity_issue
                async_sync_phone_identity_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP phone identities; resolve the reported identity or route conflict")
            return False
        hass.config_entries.async_update_entry(config_entry, minor_version=1)
    if config_entry.version == 7 and config_entry.minor_version < 3:
        from .phone_config import migrate_missing_sip_account_logins
        # Supersede the 7.2 provenance guess for earlier entrants as well. A saved
        # login cannot reveal whether it was generated or explicitly chosen.
        try:
            migrate_missing_sip_account_logins(hass, config_entry)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP account logins: %s", error)
            return False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "phone_identity_conflict":
                from .repairs import async_sync_phone_identity_issue
                async_sync_phone_identity_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP account logins: account configuration or route namespace is invalid")
            return False
        async_sync_account_route_issue(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=3)
    if config_entry.version == 7 and config_entry.minor_version < 4:
        from .sip_account_identity import async_migrate_account_identities
        try:
            await async_migrate_account_identities(hass, config_entry)
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, ExceptionGroup) as error:
            from .repairs import async_report_account_migration_failure
            async_report_account_migration_failure(hass, config_entry, error)
            return False
        from .repairs import async_sync_account_migration_issue, async_sync_phone_identity_issue
        async_sync_account_route_issue(hass, config_entry)
        async_sync_phone_identity_issue(hass, config_entry)
        async_sync_account_migration_issue(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=4)
    if config_entry.version == 7 and config_entry.minor_version < 5:
        # Only reached after 7.4 succeeded. This is stored user configuration,
        # sourced from the initial form, never a hidden runtime fallback.
        from .config_flow import INITIAL_RINGING_TIMEOUT
        from .ringing_policy import CONF_DEFAULT_RINGING_TIMEOUT
        data = dict(config_entry.data)
        data.setdefault(CONF_DEFAULT_RINGING_TIMEOUT, INITIAL_RINGING_TIMEOUT)
        from .const import CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES
        data.setdefault(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES)
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=5)
    if config_entry.version == 7 and config_entry.minor_version <= 7:
        if not async_ensure_duration_policies(hass, config_entry):
            return False
        from .trunk_config import async_complete_trunk_menu_notices
        await async_complete_trunk_menu_notices(hass, config_entry)
    return True


def async_ensure_duration_policies(hass, entry) -> bool:
    """Verify 7.7 content even when a saved numeric version already matches."""
    from homeassistant.helpers import issue_registry as ir
    from .duration_config import duration_migration_plan, migrate_duration_policies
    from .trunk_config import replay_trunk_menu_notices
    issue_id = "duration_configuration_invalid_" + entry.entry_id
    try:
        data, updates = duration_migration_plan(entry)
        if (entry.minor_version < 7 or data != entry.data or updates
                or "trunk_enabled" in entry.data):
            migrate_duration_policies(hass, entry)
        replay_trunk_menu_notices(hass, entry)
        final_data, final_updates = duration_migration_plan(entry)
        if final_data != entry.data or final_updates:
            raise ValueError("Duration migration did not establish its stored postconditions")
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, OverflowError) as error:
        ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id,
            is_fixable=True, is_persistent=True, data={"entry_id": entry.entry_id},
            severity=ir.IssueSeverity.ERROR, translation_key="duration_configuration_invalid",
            translation_placeholders={"entry": entry.title})
        _LOGGER.error("Cannot initialize PBX duration policies: %s", type(error).__name__)
        return False
    ir.async_delete_issue(hass, DOMAIN, issue_id)
    return True


_LOGGER = logging.getLogger(__name__)
SIP_ROUTE_DECISION_TIMEOUT = 1.5


def _preferred_phone_device_id(endpoint_registry, configured_device_id: str, *, ha_bound_endpoint_ids=()) -> str:
    """Keep the setup-facing device DTO of the shared preference policy."""
    from .runtime_data import select_preferred_phone
    selected = select_preferred_phone(endpoint_registry, configured_device_id,
                                       ha_bound_endpoint_ids=ha_bound_endpoint_ids)
    return selected.device_id if selected is not None else ""


async def _handle_sip_answer_service(call: ServiceCall) -> None:
    await _control_phone(call, PhoneOperation.ANSWER)


async def _handle_sip_decline_service(call: ServiceCall) -> None:
    await _control_phone(call, PhoneOperation.DECLINE)


async def _handle_sip_hangup_service(call: ServiceCall) -> None:
    from .automation_call import automation_call
    from .automation_context import current_execution
    from .endpoint_lifecycle import call_registry
    from .endpoint_session import TerminationIntent
    from .session_cleanup import async_wait_for_cleanup

    call_id = str(call.data.get("call_id") or "")
    application = automation_call(call.hass, call_id) if call_id else None
    if application is not None and (
        application.outgoing or current_execution.get() is not None or not call.data.get("device_id")
    ):
        application.claim(call)
        barrier = call_registry(call.hass).request_termination(
            call_id, TerminationIntent(str(call.data.get("reason") or "local_hangup")),
            generation=application.session.generation,
        )
        if barrier is not None:
            await async_wait_for_cleanup(barrier)
        return
    if "expected_generation" in call.data:
        registry = call_registry(call.hass)
        expected = int(call.data["expected_generation"])
        if (not registry.is_generation_current(call_id, expected)
                and not registry.is_terminated(call_id, generation=expected)):
            raise ServiceValidationError("The selected call has ended or changed generation")
    await _control_phone(call, PhoneOperation.HANGUP)


async def _control_phone(call: ServiceCall, operation: PhoneOperation) -> None:
    runtime = _runtime_data(call.hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": "VoIP Stack"},
        )
    reason = str(
        call.data.get("reason")
        or call.data.get("decline_reason")
        or ("local_hangup" if operation is PhoneOperation.HANGUP else "")
    ).strip()
    await runtime.phones.control(
        call,
        operation,
        CallControlRequest(
            call_id=str(call.data.get("call_id") or "").strip(),
            reason=reason,
            context=call.context,
        ),
    )


async def _handle_set_dnd_service(call: ServiceCall) -> None:
    hass: HomeAssistant = call.hass
    endpoint_id, _endpoint = _service_configured_endpoint(hass, call)
    dnd_entities = tuple(
        entity_id
        for entity_id in getattr(_endpoint, "entity_ids", ())
        if str(entity_id).startswith("switch.")
    )
    await _require_phone_service_control(
        hass,
        call,
        endpoint=_endpoint,
        action_entity_ids=dnd_entities,
    )
    enabled = bool(call.data.get("dnd"))
    from .switch import async_set_endpoint_dnd

    await async_set_endpoint_dnd(hass, endpoint_id, enabled)
    _LOGGER.info(
        "HA softphone endpoint=%s DND set to %s via service",
        endpoint_id,
        enabled,
    )


async def _handle_browser_preference_service(
    call: ServiceCall,
    *,
    preference: str,
) -> None:
    hass = call.hass
    endpoint_id, endpoint = _service_browser_endpoint(hass, call, strict=True)
    switch_entities = tuple(
        entity_id
        for entity_id in getattr(endpoint, "entity_ids", ())
        if str(entity_id).startswith("switch.")
    )
    await _require_phone_service_control(
        hass,
        call,
        endpoint=endpoint,
        action_entity_ids=switch_entities,
    )
    enabled = bool(call.data.get(preference))
    await async_set_ha_softphone_settings(
        hass,
        endpoint_id=endpoint_id,
        **{preference: enabled},
    )
    _LOGGER.info(
        "HA softphone endpoint=%s %s set to %s via service",
        endpoint_id,
        preference,
        enabled,
    )


async def _handle_set_auto_answer_service(call: ServiceCall) -> None:
    await _handle_browser_preference_service(call, preference="auto_answer")


async def _handle_set_send_video_service(call: ServiceCall) -> None:
    await _handle_browser_preference_service(call, preference="send_video")
    endpoint_id, _endpoint = _service_browser_endpoint(call.hass, call, strict=True)
    from .softphone_video_intent import async_apply_send_video_intent

    await async_apply_send_video_intent(
        call.hass,
        endpoint_id,
        bool(call.data.get("send_video")),
    )


async def _handle_set_ha_softphone_settings_service(call: ServiceCall) -> None:
    hass = call.hass
    endpoint_id, _endpoint = _service_browser_endpoint(hass, call, strict=True)
    await async_set_ha_softphone_settings(
        hass,
        endpoint_id=endpoint_id,
        extension=call.data.get("extension"),
        ring_group=call.data.get("ring_group"),
        queues=call.data.get("queues"),
        conference_group=call.data.get("conference_group"),
        conference_ring=call.data.get("conference_ring"),
        auto_answer=call.data.get("auto_answer"),
        send_video=call.data.get("send_video"),
    )
    await _refresh_directory(hass)


async def _handle_set_phone_settings_service(call: ServiceCall) -> None:
    from .phone_settings import async_set_phone_settings

    await async_set_phone_settings(call)


async def _handle_sip_call_target_service(
    call: ServiceCall,
    *,
    force_ha_bridge: bool = False,
) -> dict[str, object] | None:
    if "source_automation" in call.data:
        from .automation_originate import async_originate_automation_call

        return await async_originate_automation_call(call)
    result = await _originate_phone_action(
        call,
        force_ha_bridge=force_ha_bridge,
    )
    if not call.return_response:
        return None
    response = result.as_service_response()
    return response


async def _originate_phone_action(
    call: ServiceCall,
    *,
    force_ha_bridge: bool = False,
):
    """Dispatch one originate action through the entry-owned phone registry."""

    runtime = _runtime_data(call.hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": "VoIP Stack"},
        )
    result = await runtime.phones.originate(
        call,
        OriginateRequest(
            destination=str(call.data.get("destination") or "").strip(),
            send_video=bool(call.data.get("send_video", False)),
            force_ha_bridge=bool(force_ha_bridge or call.data.get("ha_bridge", False)),
            context=call.context,
        ),
    )
    return result


async def _handle_sip_route_service(call: ServiceCall) -> None:
    _set_pending_route_decision(call.hass, dict(call.data))


async def _handle_select_inbound_destination_service(call: ServiceCall) -> None:
    """Select the initial destination of one pending inbound route request."""
    from homeassistant.exceptions import ServiceValidationError

    from .automation_routing import resolve_pending_route_call_id

    data = dict(call.data)
    registry = _call_registry(call.hass)
    try:
        call_id = resolve_pending_route_call_id(
            str(data.get("call_id") or ""),
            dict(registry.artifact_items("pending_route")),
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    data["call_id"] = call_id
    data["action"] = "forward"
    _set_pending_route_decision(call.hass, data)


async def _handle_sip_forward_service(call: ServiceCall) -> None:
    from .automation_context import current_execution
    from .automation_call import async_forward_automation_call
    execution = current_execution.get()
    if execution is not None and (execution.route_window is not None
            or _call_registry(call.hass).artifact_for(
                str(call.data.get("call_id") or ""), "pending_route") is not None):
        await _handle_select_inbound_destination_service(call)
        return
    if not await async_forward_automation_call(call):
        from .call_scope import call_belongs_to_endpoint
        runtime = _runtime_data(call.hass)
        phone = await runtime.phones.resolve_source(call) if call.data.get("device_id") else None
        if phone is not None and not phone.kind.is_softphone:
            endpoint = runtime.endpoints.get(phone.endpoint_id)
            call_id = str(call.data.get("call_id") or (endpoint.active_call_id if endpoint else "") or "")
            registry = _call_registry(call.hass)
            if not call_belongs_to_endpoint(registry, call_id, phone.endpoint_id):
                raise ServiceValidationError("The selected phone does not own this call")
        elif phone is None and current_execution.get() is not None:
            from .authorization import async_require_service_admin
            await async_require_service_admin(call.hass, call)
            call_id = str(call.data.get("call_id") or "")
            registry = _call_registry(call.hass)
        else:
            await _forward_browser_call(call)
            return
        expected = call.data.get("expected_generation")
        if expected is not None and not registry.is_generation_current(call_id, expected):
            raise ServiceValidationError("The selected call generation is no longer current")
        if registry.forward_call is None:
            raise ServiceValidationError("Call forwarding is unavailable")
        await registry.forward_call(call_id=call_id, destination=call.data["destination"],
            on_failure=call.data.get("on_failure", "resume"),
            ringing_timeout=call.data.get("ringing_timeout"),
            trunk_id=str(call.data.get("trunk_id") or ""),
            expected_state=call.data.get("expected_state", ""),
            expected_sequence=int(call.data.get("expected_sequence") or 0),
            **({"_collected_local_only": True} if call.data.get("_collected_local_only") else {}),
            control_endpoint_id=phone.endpoint_id if phone is not None and call.data.get("expected_state") else "")


async def _handle_sip_transfer_service(call: ServiceCall) -> dict[str, object]:
    """Transfer one established call through its owned SIP dialog."""

    from .call_transfer import CallTransferRequest, async_transfer_call
    from .pbx_trace import trace_call

    runtime = _runtime_data(call.hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": "VoIP Stack"},
        )
    phone = await runtime.phones.resolve_source(call)
    registry = _call_registry(call.hass)
    request = CallTransferRequest(
        call_id=str(call.data.get("call_id") or "").strip(),
        destination=str(call.data.get("destination") or "").strip(),
        replaces_call_id=str(call.data.get("replaces_call_id") or "").strip(),
        endpoint_id=phone.endpoint_id,
    )
    if not request.destination and not request.replaces_call_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="transfer_destination_required",
        )
    if registry.absorbed_into_call_id(request.call_id):
        raise ServiceValidationError("The consultation was absorbed into another call")
    source_session = registry.control_session(request.call_id)
    if call.data.get("device_id"):
        from .call_scope import call_belongs_to_endpoint

        if not call_belongs_to_endpoint(registry, request.call_id, phone.endpoint_id):
            raise ServiceValidationError("The selected phone does not own this call")
        if source_session is None or not source_session.live or source_session.state != "in_call":
            raise ServiceValidationError("Transfer requires an established call")
    destination = request.destination or request.replaces_call_id
    trace_call(_LOGGER, request.call_id, "%s requested a %s transfer to %s", phone.name,
               "consultation" if request.replaces_call_id else "blind", destination)
    try:
        result = await async_transfer_call(runtime, request, hass=call.hass)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        # The call owner cancelled a shielded route, not this HA command.
        # Complete the public request instead of cancelling its WS responder.
        from .core.sip_transfer import SipTransferResult

        result = SipTransferResult(False, 487, "cancelled")
    except (ValueError, RuntimeError) as err:
        trace_call(_LOGGER, request.call_id, "Transfer to %s rejected: invalid target", destination)
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="transfer_target_invalid",
        ) from err
    trace_call(_LOGGER, request.call_id, "Transfer to %s: %s (status %s)",
               destination, result.state, result.status)
    if (
        result.accepted
        and not result.retained_call
        and source_session is not None
        and registry.is_generation_current(request.call_id, source_session.generation)
    ):
        from .endpoint_termination import EndpointTerminationHandler
        from .endpoint_session import TerminationInitiator

        await EndpointTerminationHandler(call.hass).terminate_reason(
            request.call_id, "forwarded", TerminationInitiator.ROUTING,
        )
    return {
        "schema_version": 1,
        "success": result.accepted,
        "call_id": request.call_id,
        "destination": request.destination,
        "replaces_call_id": request.replaces_call_id,
        "status": result.status,
        "state": result.state,
    }


async def _handle_sip_set_deadline_service(call: ServiceCall) -> None:
    from .call_deadlines import async_set_call_deadline

    await async_set_call_deadline(call.hass, dict(call.data))


async def _handle_sip_cancel_deadline_service(call: ServiceCall) -> None:
    from .call_deadlines import cancel_call_deadline

    cancel_call_deadline(call.hass, str(call.data.get("call_id") or ""))


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register HA services for SIP phone control."""
    from .account_services import build_account_service_handlers
    from .phonebook_services import build_phonebook_service_handlers
    from .services import async_register_services

    account_handlers = build_account_service_handlers(_refresh_directory)
    phonebook_handlers = build_phonebook_service_handlers(_refresh_directory)
    from .automation_call import async_play_media, async_tts_say, async_wait_for_dtmf, async_wait_unanswered
    from .dtmf_action import async_send_dtmf
    from .external_call_access import async_set_external_call_access
    from .mailbox import async_set_voicemail_settings
    from .voicemail import async_send_to_voicemail
    from .mailbox_actions import async_transcribe_voicemail, async_get_voicemail
    from .parking import async_park_call
    from .phone_state import async_get_phone_state
    from .call_pickup import async_pickup_call
    from .call_recording import async_start_recording, async_stop_recording, async_get_recording, async_delete_recording
    from .phone_queue_membership import async_set_phone_queues, async_set_phone_memberships_service
    from .call_queues import async_set_queue_agent_state, async_get_queue_state, async_configure_queue
    from .queue_activity import async_get_queue_activity_service, async_get_queue_metrics_service
    from .paging import async_announce, async_stop_announcement

    await async_register_services(
        hass,
        {
            "answer": _handle_sip_answer_service,
            "decline": _handle_sip_decline_service,
            "hangup": _handle_sip_hangup_service,
            **phonebook_handlers,
            "set_dnd": _handle_set_dnd_service,
            "set_external_call_access": async_set_external_call_access,
            "set_auto_answer": _handle_set_auto_answer_service,
            "set_send_video": _handle_set_send_video_service,
            "set_ha_softphone_settings": _handle_set_ha_softphone_settings_service,
            "set_phone_settings": _handle_set_phone_settings_service,
            "set_voicemail_settings": async_set_voicemail_settings,
            "send_to_voicemail": async_send_to_voicemail,
            "transcribe_voicemail": async_transcribe_voicemail,
            "get_voicemail": async_get_voicemail,
            "call": _handle_sip_call_target_service,
            "forward": _handle_sip_forward_service,
            "tts_say": async_tts_say,
            "play_media": async_play_media,
            "wait_for_dtmf": async_wait_for_dtmf,
            "send_dtmf": async_send_dtmf,
            "wait_unanswered": async_wait_unanswered,
            "transfer": _handle_sip_transfer_service,
            "park": async_park_call,
            "get_phone_state": async_get_phone_state,
            "set_phone_queues": async_set_phone_queues,
            "set_phone_memberships": async_set_phone_memberships_service,
            "set_queue_agent_state": async_set_queue_agent_state,
            "get_queue_state": async_get_queue_state,
            "get_queue_activity": async_get_queue_activity_service,
            "get_queue_metrics": async_get_queue_metrics_service,
            "configure_queue": async_configure_queue,
            "announce": async_announce,
            "stop_announcement": async_stop_announcement,
            "pickup": async_pickup_call,
            "start_recording": async_start_recording,
            "stop_recording": async_stop_recording,
            "get_recording": async_get_recording,
            "delete_recording": async_delete_recording,
            "route": _handle_sip_route_service,
            "select_inbound_destination": _handle_select_inbound_destination_service,
            "set_deadline": _handle_sip_set_deadline_service,
            "cancel_deadline": _handle_sip_cancel_deadline_service,
            **account_handlers,
        },
    )


async def _async_apply_assist_intents(hass: HomeAssistant, enabled: bool) -> None:
    """Register optional Assist intent handlers only when explicitly enabled."""
    if enabled:
        from .assist_intents import async_register_assist_intents

        async_register_assist_intents(hass)
        return

    if registration_data(hass).assist_intents:
        from .assist_intents import async_unregister_assist_intents

        async_unregister_assist_intents(hass)


async def _async_setup_shared(hass: HomeAssistant, config: dict | None = None) -> None:
    """Shared setup logic for both YAML and config entry."""
    registration = registration_data(hass)
    if registration.initialized:
        # Services, websocket commands and HTTP views stay registered across a
        # config-entry reload. The event listeners are explicitly removed by
        # unload, so restore just those idempotent subscriptions here.
        _register_esp_state_event_bridge(hass)
        if _get_transport_config(hass).get(CONF_SIP_VIDEO, False):
            from .video_ws_view import async_register_video_ws_view

            async_register_video_ws_view(hass)
        if hass.state == CoreState.running:
            # Assets can change while process-wide services remain registered.
            # The existing registrar replaces stale URLs/panel and updates the
            # same Lovelace resource instead of creating a second frontend owner.
            from .frontend import JSModuleRegistration

            await JSModuleRegistration(hass).async_register()
        return

    registration.initialized = True

    async_register_websocket_api(hass)
    from .mailbox_api import async_register_mailbox_api

    async_register_mailbox_api(hass)
    from .audio_ws_view import async_register_audio_ws_view

    async_register_audio_ws_view(hass)
    if _get_transport_config(hass).get(CONF_SIP_VIDEO, False):
        from .video_ws_view import async_register_video_ws_view

        async_register_video_ws_view(hass)
    await _async_register_services(hass)
    from .sip_capture_service import async_register_sip_capture

    await async_register_sip_capture(hass)
    _register_esp_state_event_bridge(hass)

    # Sensor platform is forwarded per config entry; YAML setup gets only
    # services + websocket API.

    async def _register_frontend(_event: Event | None = None) -> None:
        from .frontend import JSModuleRegistration

        registration = JSModuleRegistration(hass)
        await registration.async_register()

    if hass.state == CoreState.running:
        await _register_frontend(None)
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _register_frontend)

    _LOGGER.info("VoIP Stack loaded (SIP softphone + SIP B2BUA/router)")


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up VoIP Stack defaults from configuration.yaml."""
    from .core.codec_capabilities import preload_codec_capabilities

    await hass.async_add_executor_job(preload_codec_capabilities)
    await _async_setup_shared(hass, config)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VoipStackConfigEntry) -> bool:
    """Set up VoIP Stack from a config entry (UI setup)."""
    from .core.codec_capabilities import preload_codec_capabilities

    if not async_ensure_duration_policies(hass, entry):
        raise ConfigEntryError("Correct the saved duration policy through Repairs")
    from .pbx_device import async_ensure_pbx_device
    async_ensure_pbx_device(hass, entry)
    from .trunk_config import async_complete_trunk_menu_notices
    await async_complete_trunk_menu_notices(hass, entry)
    previous_runtime = _runtime_data(hass)
    previous_entry_runtime = getattr(entry, "runtime_data", None)
    if isinstance(previous_entry_runtime, VoipStackRuntime):
        await _async_stop_runtime(hass, previous_entry_runtime)
    await hass.async_add_executor_job(preload_codec_capabilities)
    if CONF_INITIAL_PHONE_CREATED not in entry.data:
        async_bootstrap_browser_phone(hass, entry)
        data = dict(entry.data)
        data[CONF_INITIAL_PHONE_CREATED] = True
        hass.config_entries.async_update_entry(entry, data=data)
    from .phone_config import migrate_browser_accounts, phone_endpoint_id, phone_subentry_data
    migrate_browser_accounts(hass, entry)
    endpoint_registry = async_setup_endpoint_registry(hass, entry)
    for configured_endpoint in tuple(endpoint_registry.endpoints):
        async_ensure_endpoint_device(
            hass,
            entry,
            configured_endpoint,
            endpoint_registry,
        )
    preferred_phone_device_id = _preferred_phone_device_id(
        endpoint_registry,
        str(entry.data.get(CONF_PREFERRED_PHONE_DEVICE_ID) or "").strip(),
    )
    if (
        preferred_phone_device_id
        != str(entry.data.get(CONF_PREFERRED_PHONE_DEVICE_ID) or "").strip()
    ):
        data = dict(entry.data)
        if preferred_phone_device_id:
            data[CONF_PREFERRED_PHONE_DEVICE_ID] = preferred_phone_device_id
        else:
            data.pop(CONF_PREFERRED_PHONE_DEVICE_ID, None)
        hass.config_entries.async_update_entry(entry, data=data)
    from .trunk_config import migrate_legacy_trunk
    migrate_legacy_trunk(hass, entry)
    cfg = _entry_transport_config(entry)
    assist_cfg = _entry_assist_config(entry)
    trunk_cfg = _entry_trunk_config(entry)
    from .trunk_config import entry_trunk_configs, entry_default_trunk

    trunk_configs = entry_trunk_configs(entry)
    default_trunk_id = entry_default_trunk(entry, trunk_configs)
    if default_trunk_id in trunk_configs:
        trunk_cfg = trunk_configs[default_trunk_id]
    entry.runtime_data = VoipStackRuntime(
        transport_config=cfg,
        assist_config=assist_cfg,
        trunk_config=trunk_cfg,
        trunk_configs=trunk_configs,
        default_trunk_id=default_trunk_id,
        endpoints=endpoint_registry,
        phones=PhoneAdapterRegistry(
            hass,
            endpoint_registry,
            preferred_phone_device_id=preferred_phone_device_id,
        ),
        preferred_phone_device_id=preferred_phone_device_id,
        debug_mode=bool(entry.data.get(CONF_DEBUG_MODE, False)),
        media_capture=bool(entry.data.get(CONF_MEDIA_CAPTURE, False)),
        entry_runtime_signature=_entry_runtime_signature(entry),
        entry_phone_signature=_entry_phone_signature(entry),
        entry_phone_records={
            phone_endpoint_id(subentry): phone_subentry_data(subentry)
            for subentry in phone_subentries(entry)
        },
        entry_contacts_signature=tuple(contact_dicts(entry)),
        softphones=(
            previous_runtime.softphones if previous_runtime is not None else {}
        ),
        softphone_presence=(
            previous_runtime.softphone_presence if previous_runtime is not None else {}
        ),
    )
    # HA invokes these callbacks when setup fails too. Capture this instance
    # before any listener, task or socket can be acquired by later setup.
    _register_runtime_shutdown(hass, entry)
    from .automation_contact_device import async_sync_automation_contact_devices
    async_sync_automation_contact_devices(hass, entry)
    from .phonebook_coordinator import entry_phonebook
    coordinator = entry_phonebook(hass, entry.runtime_data)
    entry.async_on_unload(coordinator.close)
    from .local_softphone_runtime import async_setup_local_softphone_bridge

    async_setup_local_softphone_bridge(hass)
    from .call_queues import async_setup_queues

    await async_setup_queues(hass, entry)
    from .group_config import group_records, membership_signature
    from .paging_config import paging_group_configs
    entry.runtime_data.entry_group_records = group_records(entry)
    entry.runtime_data.entry_paging_records = paging_group_configs(entry)
    entry.runtime_data.entry_membership_signature = membership_signature(hass, entry)
    from .repairs import async_sync_runtime_issues

    async_sync_runtime_issues(hass)
    await _async_setup_shared(hass)
    for subentry in phone_subentries(entry):
        endpoint = endpoint_registry.get(phone_endpoint_id(subentry))
        if endpoint is None or not endpoint.supports_ha_client:
            continue
        await _async_load_ha_softphone_store(
            hass,
            entry,
            endpoint_id=endpoint.endpoint_id,
            endpoint_data=phone_subentry_data(subentry),
        )
    await _async_apply_assist_intents(
        hass,
        bool(entry.data.get(CONF_ASSIST_INTENTS, False)),
    )
    if assist_cfg[CONF_ASSIST_ENDPOINT_ENABLED]:
        from homeassistant.components.assist_pipeline.pipeline import async_get_pipeline

        pipeline_id = assist_cfg[CONF_ASSIST_PIPELINE]
        pipeline = async_get_pipeline(
            hass,
            pipeline_id=None if pipeline_id in {"", "preferred"} else pipeline_id,
        )
        assist_cfg["name"] = pipeline.name
    if not await _async_start_sip_endpoint(hass):
        raise ConfigEntryError(
            f"Failed to bind SIP port {cfg['sip_port']}. Another SIP "
            "endpoint may already be listening on that port."
        )
    from .account_runtime import recompute_account_availability
    from .ha_bindings import HaCardBindings

    def bindings_changed(identities):
        runtime = entry.runtime_data
        recompute_account_availability(hass, identities)
        selected = _preferred_phone_device_id(runtime.endpoints,
            str(entry.data.get(CONF_PREFERRED_PHONE_DEVICE_ID) or ""),
            ha_bound_endpoint_ids={endpoint.endpoint_id for endpoint in runtime.endpoints.endpoints
                if runtime.ha_bindings is not None and runtime.ha_bindings.has_binding(endpoint.endpoint_id)})
        runtime.preferred_phone_device_id = selected
        runtime.phones.set_preferred_phone_device_id(selected)

    entry.runtime_data.ha_bindings = HaCardBindings(hass, entry, entry.runtime_data, bindings_changed)
    await entry.runtime_data.ha_bindings.async_start()
    recompute_account_availability(hass)
    bindings_changed(frozenset())
    await _async_start_sip_trunk(hass)
    from .paging import async_setup_paging

    paging = await async_setup_paging(hass, entry)
    from .paging_config import sync_paging_devices
    sync_paging_devices(hass, entry)
    from .browser_paging import async_originate_browser_paging
    paging.browser_originate = async_originate_browser_paging
    from .mailbox import async_setup_mailboxes
    await async_setup_mailboxes(hass, entry)
    from .esphome_provisioning import setup_provisioning
    setup_provisioning(hass, entry)
    from .phone_services import async_setup_phone_services
    await async_setup_phone_services(hass, entry)
    from .physical_phone_runtime import async_reconcile_physical_phone_runtime
    await async_reconcile_physical_phone_runtime(hass, entry)
    from .trunk_config import sync_trunk_devices
    sync_trunk_devices(hass, entry)
    await coordinator.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    from .logbook import async_setup_account_activity
    async_setup_account_activity(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_config_entry_updated))
    entry.async_create_background_task(hass, _initialize_directory(coordinator), "voip-directory-initialize")
    # Platforms can now serve fresh snapshots after an entry reload.
    hass.bus.async_fire(f"{DOMAIN}.runtime_ready")
    return True


def _register_runtime_shutdown(hass: HomeAssistant, entry: VoipStackConfigEntry) -> None:
    """Close the entry's sessions and transports when Home Assistant stops."""
    runtime = entry.runtime_data

    def schedule_cleanup() -> None:
        if runtime.cleanup_task is None:
            runtime.cleanup_task = hass.async_create_task(
                _async_close_runtime(hass, runtime), "voip-entry-cleanup"
            )

    async def stop(_event: Event) -> None:
        await _async_stop_runtime(hass, runtime)

    entry.async_on_unload(schedule_cleanup)
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop))


async def _async_stop_runtime(hass: HomeAssistant, runtime=None) -> None:
    """Join the same instance-owned cleanup on stop, unload or failed setup."""
    runtime = runtime or _runtime_data(hass)
    if runtime is None:
        return
    if runtime.cleanup_task is None:
        runtime.cleanup_task = hass.async_create_task(
            _async_close_runtime(hass, runtime), "voip-entry-cleanup"
        )
    from .session_cleanup import async_wait_for_cleanup
    await async_wait_for_cleanup(runtime.cleanup_task)


async def _async_close_runtime(hass: HomeAssistant, runtime) -> None:
    """Release media owners before closing the PBX runtime."""
    from .browser_phone_runtime import _async_shutdown_all

    async def close(owner):
        if owner is None:
            return
        try:
            await owner.async_close()
        except Exception:
            _LOGGER.exception("VoIP entry resource cleanup failed: %s", type(owner).__name__)

    if runtime is not None and runtime.phonebook is not None:
        await close(runtime.phonebook)
    if runtime is not None and runtime.phone_discovery is not None:
        discovery, runtime.phone_discovery = runtime.phone_discovery, None
        await close(discovery)
    if runtime is not None:
        stores = tuple(store for owner in (runtime.ha_bindings, runtime.physical_phones, runtime.queues)
                       if owner is not None
                       if (store := getattr(owner, "store", None) or getattr(owner, "_store", None)) is not None)
        if stores:
            runtime.entry_stores = stores
    if runtime is not None and runtime.ha_bindings is not None:
        bindings, runtime.ha_bindings = runtime.ha_bindings, None
        await close(bindings)
    queues = runtime.queues if runtime is not None else None
    if queues is not None:
        queues.closed = True
        queues._changed()
    await close(runtime.phone_services)
    runtime.phone_services = None
    await close(runtime.ldap_server)
    runtime.ldap_server = None
    if runtime is not None and runtime.phone_provisioning is not None:
        await close(runtime.phone_provisioning)
    if runtime is not None and runtime.physical_phones is not None:
        await close(runtime.physical_phones)
        runtime.physical_phones = None
    if runtime is not None and runtime.directory is not None:
        runtime.directory.close()
    # Helpers below consume the active entry. A delayed old callback must not
    # resolve and shut down a replacement runtime.
    if _runtime_data(hass) is runtime:
        try:
            await _async_shutdown_all(hass)
        except Exception:
            _LOGGER.exception("VoIP browser runtime cleanup failed")
        try:
            await _async_stop_sip_endpoint(hass)
        except Exception:
            _LOGGER.exception("VoIP SIP runtime cleanup failed")
    elif runtime.sip is not None:
        try:
            await runtime.sip.shutdown()
        except Exception:
            _LOGGER.exception("Previous VoIP SIP runtime cleanup failed")
    if queues is not None:
        try:
            await queues.close()
        except Exception:
            _LOGGER.exception("VoIP queue runtime cleanup failed")
        runtime.queues = None
    unsub, runtime.esp_state_event_bridge_unsub = runtime.esp_state_event_bridge_unsub, None
    if unsub is not None:
        unsub()
    runtime.endpoints.close()


async def async_unload_entry(hass: HomeAssistant, entry: VoipStackConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False
    await _async_apply_assist_intents(hass, False)

    await _async_stop_runtime(hass)
    unsub = entry.runtime_data.esp_state_event_bridge_unsub
    entry.runtime_data.esp_state_event_bridge_unsub = None
    if unsub is not None:
        unsub()
    entry.runtime_data.endpoints.close()
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: VoipStackConfigEntry) -> None:
    """Forget all runtime state owned by a permanently removed entry.

    Services, websocket commands and HTTP views are process-wide Home
    Assistant registrations and intentionally survive. ``initialized`` and
    the view-registration sentinels therefore remain in the domain bucket so
    adding the integration again cannot attempt duplicate registrations.
    """
    from .mailbox import async_remove_entry_mailboxes

    await async_remove_entry_mailboxes(hass, entry)
    from homeassistant.helpers.storage import Store

    runtime = getattr(entry, "runtime_data", None)
    stores = {store.key: store for store in getattr(runtime, "entry_stores", ())}
    for name in ("ha_bindings", "physical_phones", "queues"):
        key = f"voip_stack.{name}.{entry.entry_id}"
        store = stores.get(key)
        if store is None:
            # A disabled/never-loaded entry has no live owner or delayed writer.
            store = Store(hass, 1, key)
        await store.async_remove()
    if runtime is not None:
        runtime.entry_stores = ()
    bucket = hass.data.get(DOMAIN)
    if not isinstance(bucket, dict):
        return

    bucket.pop("manual_roster_entries", None)
    bucket.pop(entry.entry_id, None)


async def async_remove_config_entry_device(hass, config_entry, device_entry) -> bool:
    """Remove the owned native account, retaining its hardware integration."""
    if device_entry.config_entry_id != config_entry.entry_id:
        return False
    subentry_id = device_entry.config_subentry_id
    row = config_entry.subentries.get(subentry_id) if subentry_id else None
    if row is None:
        return True
    if row.subentry_type == "phone":
        from .phone_config import phone_endpoint_id
        runtime = getattr(config_entry, "runtime_data", None)
        endpoint = runtime.endpoints.get(phone_endpoint_id(row)) if runtime is not None else None
        if endpoint is not None and endpoint.active_call_id:
            return False
    hass.config_entries.async_remove_subentry(config_entry, row.subentry_id)
    return True


async def _async_start_sip_trunk(hass: HomeAssistant) -> bool:
    from .trunk_runtime import async_start_sip_trunk

    return await async_start_sip_trunk(hass, local_ip=await _ha_advertise_host(hass))


async def _async_stop_sip_trunk(hass: HomeAssistant) -> None:
    from .trunk_runtime import async_stop_sip_trunk

    await async_stop_sip_trunk(hass)


async def _async_start_sip_endpoint(hass: HomeAssistant) -> bool:
    from .endpoint_runtime import async_start_sip_endpoint

    return await async_start_sip_endpoint(hass)


async def _async_stop_sip_endpoint(hass: HomeAssistant) -> None:
    from .endpoint_lifecycle import async_stop_sip_endpoint

    await async_stop_sip_endpoint(hass)
