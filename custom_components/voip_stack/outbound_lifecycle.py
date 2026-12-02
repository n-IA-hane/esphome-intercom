"""Lifecycle ownership for outbound Home Assistant SIP calls."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .const import HA_PEER_FALLBACK_NAME
from .endpoint_lifecycle import call_registry
from .counterpart_display import connected_display_name
from .endpoint_termination import EndpointTerminationHandler
from .endpoint_session import (
    LegPhase,
    SipTerminationDisposition,
    TerminationInitiator,
    TerminationIntent,
)
from .fsm import (
    CallState,
    TerminalReason,
    sip_public_state,
    sip_failure_response,
)
from .runtime_data import call_runtime_artifacts, endpoint_directory
from .phone_policy_runtime import dispatch_phone_failure, phone_failure_destination

if TYPE_CHECKING:
    from .outbound_dial import OutboundDial

_LOGGER = logging.getLogger(__name__)

HA_SOFTPHONE_ACTIVE_STATES = {
    CallState.CALLING.value,
    CallState.REMOTE_RINGING.value,
    CallState.RINGING.value,
    CallState.CONNECTING.value,
    CallState.IN_CALL.value,
    CallState.TERMINATING.value,
}


def attach_outbound_connected_identity_state(
    hass: HomeAssistant,
    client,
    *,
    endpoint_id: str,
) -> None:
    """Project RFC 4916 identity updates onto the owning HA softphone."""

    call_id = str(client.dialog_ids.call_id)

    def _update(connected_party: str, connected_uri: str) -> None:
        registry = call_registry(hass)
        if registry.sip_client_for(call_id) is not client:
            return
        session = registry.control_session(call_id)
        participant = session.browser_participant(endpoint_id) if session is not None else None
        endpoint = endpoint_directory(hass).get(endpoint_id)
        if (session is None or not session.live or endpoint_id not in session.endpoint_claims
                or participant is None or participant.state != CallState.IN_CALL.value
                or endpoint is None or registry.control_session(endpoint.active_call_id) is not session):
            return
        from .browser_media_descriptor import record_browser_media_observation

        previous = participant.media_observation
        with registry.state_operation():
            session.update_metadata(connected_party=connected_party, connected_uri=connected_uri,
                connected_display_name=connected_display_name(client))
            # RFC 4916 accepts an UPDATE without necessarily changing SDP. The
            # accepted identity and its signaling observation are one commit;
            # it neither renegotiates media nor clears its existing diagnosis.
            record_browser_media_observation(registry, session, endpoint_id, method="UPDATE",
                video_requested=previous.video_requested if previous is not None else None,
                failure_detail=previous.failure_detail if previous is not None else "")

    from .media_signaling import ensure_leg_signaling
    ensure_leg_signaling(hass, client).identity_observer = _update


def _ha_peer_name(hass: HomeAssistant) -> str:
    """Return the configured Home Assistant peer name."""
    return (hass.config.location_name or "").strip() or HA_PEER_FALLBACK_NAME


def observe_outbound_call_result(registry, call_id: str, *, state: str, control, **metadata):
    """Observe the caller leg without reclaiming a local application's call."""
    session = registry.get_session(call_id)
    if session is not control.session or not session.live:
        return None
    if session.control is not control:
        client = registry.sip_client_for(call_id)
        leg = registry.client_leg_for(client) if client is not None else None
        if leg is not None:
            registry.observe_leg(call_id, leg.leg_id, role=leg.role, state=state,
                generation=session.generation)
        return session
    if state == CallState.IN_CALL.value:
        client = registry.sip_client_for(call_id)
        if client is not None and client.connected_party:
            metadata["connected_party"] = client.connected_party
            metadata["connected_display_name"] = connected_display_name(client)
    return registry.upsert(call_id, state=state, owner="ha_softphone", **metadata)


async def async_track_outbound_sip_client(
    hass: HomeAssistant,
    *,
    dial: OutboundDial,
    target: str,
    sip_uri: str = "",
    endpoint_id: str,
    local_name: str = "",
    session_device_id: str = "",
    target_device_id: str = "",
    video_requested: bool = False,
    video_failure_reason: str = "",
    control,
) -> None:
    """Observe the shared attempt, then own its established call lifecycle."""
    client, result = dial.client, dial.initial_result
    registry = call_registry(hass)
    terminator = EndpointTerminationHandler(hass)
    session = registry.get_session(client.dialog_ids.call_id)
    if session is not control.session or not session.live:
        return
    client_leg = registry.client_leg_for(client, call_id=session.call_id)
    if client_leg is None:
        return

    def current_dialog_owner():
        if (registry.client_leg_for(client) is not client_leg
                or client_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
            return None
        current = registry.get_session(registry.resolve_session_id(client_leg.leg_id))
        return current if current is not None and current.live else None

    attach_outbound_connected_identity_state(
        hass,
        client,
        endpoint_id=endpoint_id,
    )
    local_name = local_name or _ha_peer_name(hass)
    target_endpoint = endpoint_directory(hass).get(str(session.metadata.get("target_endpoint_id") or "")) if session else None
    def dispatch_failure(final):
        status = client.last_sip_status_code if client.last_sip_status_code >= 300 else sip_failure_response(final)[0]
        return dispatch_phone_failure(hass, registry.get_session(client.dialog_ids.call_id), target_endpoint,
                                      phone_failure_destination(target_endpoint, status))
    if result not in {"ringing", "in_call"}:
        outcome = await dial.wait()
        if current_dialog_owner() is not session:
            return
        if dispatch_failure(result):
            return
        await terminator.terminate(
            client.dialog_ids.call_id,
            TerminationIntent(outcome.terminal_reason, detail=outcome.detail,
                              response_status=outcome.status,
                              response_reason=outcome.response_reason),
        )
        return

    # A final SDP is not an admitted media attachment yet. In particular an
    # immediate 200 must not expose in_call to camera/WS consumers before the
    # permanent audio owner exists. Provisional progress remains synchronous;
    # its eventual final answer is still observed by the detached watcher.
    if session.control is control:
        session.update_metadata(caller=local_name, callee=target, route_kind="direct",
            endpoint_id=endpoint_id, session_device_id=session_device_id,
            target_device_id=target_device_id, sip_uri=sip_uri)
    if result == "ringing":
        with registry.state_operation():
            observe_outbound_call_result(registry, client.dialog_ids.call_id,
                control=control, state=CallState.REMOTE_RINGING.value)
            registry.observe_leg(session.call_id, client_leg.leg_id,
                role=client_leg.role, state=CallState.REMOTE_RINGING.value,
                generation=session.generation)

    async def _complete_attempt() -> bool:
        outcome = await dial.wait()
        final = outcome.reason
        public_final = sip_public_state(final)
        current_session = current_dialog_owner()
        if current_session is None:
            # Hangup/replacement already revoked this watcher. A queued final
            # response must never resurrect a detached call in the HA store.
            return False
        if public_final == CallState.IN_CALL.value and client.dialog is not None:
            from .media_leg_updates import prepare_initial_client_media
            prepared_media = None
            applied = False
            accepted = client.dialog
            try:
                try:
                    prepared_media = await prepare_initial_client_media(hass, current_session, client,
                        accepted, endpoint_id=endpoint_id)
                    await prepared_media.commit()
                    applied = True
                    if prepared_media.on_committed is not None:
                        prepared_media.on_committed(accepted)
                finally:
                    if prepared_media is not None and not applied:
                        from .session_cleanup import async_wait_for_cleanup
                        await async_wait_for_cleanup(asyncio.create_task(prepared_media.rollback(),
                            name="voip-discard-initial-client-media"))
            except (OSError, RuntimeError, ValueError):
                _LOGGER.debug("Initial accepted media could not be applied call_id=%s",
                    current_session.call_id, exc_info=True)
                if (registry.get_session(current_session.call_id) is current_session
                        and current_session.live and endpoint_id in current_session.endpoint_claims
                        and registry.client_leg_for(client) is client_leg
                        and registry.sip_client_for(client.dialog_ids.call_id) is client
                        and client.dialog is accepted):
                    await terminator.terminate(client.dialog_ids.call_id,
                        TerminationIntent.bye(TerminalReason.MEDIA_ERROR, detail='media_update_failed'))
                return False
            if current_dialog_owner() is not current_session:
                return False
            with registry.state_operation():
                observe_outbound_call_result(registry, client.dialog_ids.call_id,
                    control=control, state=CallState.IN_CALL.value,
                    caller=local_name, callee=target, route_kind="direct", endpoint_id=endpoint_id)
                registry.observe_leg(current_session.call_id, client_leg.leg_id,
                    role=client_leg.role, state=CallState.IN_CALL.value,
                    generation=current_session.generation)
        elif public_final not in {
            CallState.RINGING.value,
            CallState.IN_CALL.value,
        }:
            if dispatch_failure(final):
                return False
            await terminator.terminate(
                client.dialog_ids.call_id,
                TerminationIntent(
                    outcome.terminal_reason,
                    detail=outcome.detail,
                    response_status=outcome.status,
                    response_reason=outcome.response_reason,
                ),
            )
            return False
        return final == "in_call"

    async def _watch_sip_lifecycle(*, answer_committed=False) -> None:
        if answer_committed or await _complete_attempt():
            try:
                terminal = await client.wait_for_dialog_termination()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep detached watcher failures contained.
                _LOGGER.warning(
                    "SIP dialog watcher failed for call_id=%s target=%s: %s",
                    client.dialog_ids.call_id,
                    target,
                    err,
                )
                terminal = "error"
            # A dialog can be retired or reparented while its transport waits
            # for BYE. Follow the exact surviving participant, never a reused
            # wire Call-ID or a replacement client attached to that identifier.
            current_session = current_dialog_owner()
            if current_session is None:
                return
            await terminator.terminate(
                current_session.call_id,
                TerminationIntent.from_external(
                    terminal,
                    initiator=(
                        TerminationInitiator.REMOTE_PEER
                        if terminal == "remote_hangup"
                        else TerminationInitiator.INTERNAL
                    ),
                    sip_disposition=(
                        SipTerminationDisposition.NONE
                        if terminal == "remote_hangup"
                        else SipTerminationDisposition.AUTO
                    ),
                    response_status=client.last_sip_status_code,
                    response_reason=getattr(client, "last_sip_reason", ""),
                ),
            )

    # This branch already has a final response. Complete only its local media
    # admission before returning the originate action; never wait here for a
    # ringing peer to answer or for browser READY.
    answer_committed = result == "in_call"
    if answer_committed and not await _complete_attempt():
        return
    task = hass.async_create_task(_watch_sip_lifecycle(answer_committed=answer_committed))
    registry.attach_client_watcher(client.dialog_ids.call_id, task)


async def async_prepare_ha_outbound_call(
    hass: HomeAssistant,
    endpoint_id: str,
) -> None:
    """Close stale HA softphone SIP clients before creating a new dialog."""
    artifacts = call_runtime_artifacts(hass)
    start_lock = artifacts.softphone_start_locks.setdefault(
        endpoint_id, asyncio.Lock()
    )
    async with start_lock:
        registry = call_registry(hass)
        endpoint = endpoint_directory(hass).get(endpoint_id)
        active = registry.control_session(endpoint.active_call_id) if endpoint is not None else None
        if (active is not None and active.live and endpoint_id in active.endpoint_claims
                and active.state in HA_SOFTPHONE_ACTIVE_STATES):
            raise ServiceValidationError("HA softphone already has an active SIP call")

        for call_id, _client in list(registry.sip_client_items()):
            session = registry.sessions.get(registry.resolve_session_id(call_id))
            session_endpoint_id = str(
                (session.metadata if session is not None else {}).get("endpoint_id")
                or ""
            )
            if session_endpoint_id != endpoint_id:
                continue
            # A transferred conversation may retain this browser's original
            # identity while its peers continue. Only abandoned, inactive
            # sessions with no live endpoint claims are stale transports.
            if session.live and (session.endpoint_claims or session.state in HA_SOFTPHONE_ACTIVE_STATES):
                continue
            try:
                await EndpointTerminationHandler(hass).terminate_reason(
                    call_id,
                    TerminalReason.LOCAL_HANGUP,
                    TerminationInitiator.RUNTIME,
                )
            except Exception:
                _LOGGER.debug(
                    "Ignoring stale HA SIP client cleanup error",
                    exc_info=True,
                )
