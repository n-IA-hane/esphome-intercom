"""Endpoint adapter for inbound calls routed to Home Assistant Assist."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

from .call_projection import publish_bridge_projection
from .assist_runtime import AssistConversation, AssistMediaSession, build_call_connected_intent
from .local_call_media import LocalCallMedia
from .automation_routing import canonical_call_origin
from .config import assist_config
from .const import (
    CONF_ASSIST_ADVANCED_CALL_CONTEXT,
    CONF_ASSIST_PIPELINE,
)
from .endpoint_lifecycle import call_registry
from .endpoint_session import CallToken
from .fsm import CallState, TerminalReason
from .pbx_routing import roster_entry_for_target
from .router import RouteAction

if TYPE_CHECKING:
    from .media_ports import RtpPortReservation
    from .roster import RosterEntry
    from .sip_listener import SipInvite


@dataclass(slots=True)
class AssistEndpoint:
    """Start and project one inbound Assist media leg."""

    hass: HomeAssistant
    terminate_sip_bridge: Callable[..., Awaitable[Any]]

    async def start(
        self,
        invite: SipInvite,
        *,
        reservation: RtpPortReservation | None,
        local_rtp_port: int | None = None,
        roster_entries: list[RosterEntry],
        source: str,
        called_extension: str,
        release_reservation_on_failure: bool = True,
        existing_media: LocalCallMedia | None = None,
        prepared_connection=None,
    ) -> LocalCallMedia:
        """Attach an accepted SIP dialog to the configured Assist pipeline."""

        assist_cfg = assist_config(self.hass)
        caller_entry = roster_entry_for_target(
            invite.routing_caller,
            roster_entries,
        )
        if caller_entry is None:
            caller_token = str(invite.caller or "").strip()
            caller_entry = next(
                (
                    entry
                    for entry in roster_entries
                    if caller_token and str(entry.number or "").strip() == caller_token
                ),
                None,
            )
        caller_id = str(
            invite.routing_caller
            or invite.source_host
            or "Unknown"
        ).strip()
        caller_name = (
            str(caller_entry.name or caller_entry.id).strip()
            if caller_entry is not None
            else str(invite.caller or caller_id or "Unknown").strip()
        )
        caller_uri = str(invite.caller_uri) if invite.caller_uri is not None else ""
        destination_name = str(assist_cfg.get("name") or "Assist").strip() or "Assist"
        assist_leg_id = f"assist:{invite.call_id}"
        registry = call_registry(self.hass)
        existing_session = registry.sessions.get(
            registry.resolve_session_id(invite.call_id)
        )
        existing_metadata = (
            existing_session.metadata if existing_session is not None else {}
        )
        call_ingress = canonical_call_origin(
            existing_metadata.get("ingress")
            or existing_metadata.get("origin")
            or ("trunk" if invite.received_via_trunk or source == "trunk" else source),
            existing_session.route_kind if existing_session is not None else "",
        )
        completion_ready = asyncio.Event()
        completion_token: CallToken | None = (
            existing_session.token if existing_session is not None else None
        )

        async def complete(reason: str) -> None:
            await completion_ready.wait()
            if completion_token is None:
                return
            await self.terminate_sip_bridge(
                self.hass,
                invite.call_id,
                terminal_reason=reason or TerminalReason.PROTOCOL_ERROR.value,
                expected_generation=completion_token.generation,
            )

        prompt = build_call_connected_intent(
                caller=caller_name,
                caller_id=caller_id,
                caller_in_phonebook=caller_entry is not None,
                source=source,
                called_extension=called_extension,
                include_advanced_context=bool(
                    assist_cfg.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)
                ),
            )
        if existing_media is None:
            if local_rtp_port is None:
                if reservation is None:
                    raise RuntimeError("The initial Assist participant has no allocation")
                local_rtp_port = reservation.ports[0]
            media = AssistMediaSession(
                self.hass, invite=invite, local_rtp_port=local_rtp_port,
                reservation=reservation,
                pipeline_id=str(assist_cfg.get(CONF_ASSIST_PIPELINE) or "preferred"),
                call_connected_intent=prompt, on_complete=complete,
            )
        else:
            media = existing_media
            media.on_complete = complete
            conversation = AssistConversation(
                media, str(assist_cfg.get(CONF_ASSIST_PIPELINE) or "preferred"), prompt
            )
            media.conversation = conversation
            media.start_consumer(conversation._pipeline_loop)
        previous_connection = registry.resource_for(invite.call_id, "relay")
        session = None

        def publish(accepted):
            nonlocal session, completion_token
            if accepted is not media:
                raise RuntimeError("The prepared Assist application changed before publication")
            session = registry.upsert(
                invite.call_id,
                state=CallState.IN_CALL.value,
                owner="assist",
                caller=caller_name,
                callee=destination_name,
                route_kind=RouteAction.ASSIST.value,
                ingress=call_ingress,
                origin=call_ingress,
            )
            completion_token = session.token
            registry.set_bridge_link(invite.call_id, assist_leg_id)
            if prepared_connection is not None:
                from .media_connections import publish_application_connection
                publish_application_connection(self.hass, session, media,
                    previous_connection=previous_connection)
            else:
                registry.attach_relay(invite.call_id, media)
            registry.add_leg(
                invite.call_id,
                invite.call_id,
                role="trunk" if call_ingress == "trunk" else "caller",
                state=CallState.IN_CALL.value,
            )
            registry.add_leg(
                invite.call_id,
                assist_leg_id,
                role="assist",
                state=CallState.IN_CALL.value,
            )
            from .assist_call import attach_assist_application
            from .runtime_data import require_runtime_data
            local_ip = str(require_runtime_data(self.hass).transport_config.get("advertise_host") or invite.request_uri.host)
            attach_assist_application(self.hass, session, invite, media, destination_name, local_ip)
            if prepared_connection is not None:
                from .inbound_answer import claim_runtime_answer
                local_source = prepared_connection.source
                def claim():
                    return claim_runtime_answer(registry, session, owner="assist",
                        caller=caller_name, callee=destination_name, route_kind=RouteAction.ASSIST.value,
                        endpoint_id=local_source.call.caller_endpoint_id,
                        source_endpoint_id=local_source.call.caller_endpoint_id,
                        media_client_id=local_source.call.caller_media_owner_id)
                if not (claim() if session.answer_committed else session.claim_answer(session.token, claim)):
                    raise RuntimeError("The retained Assist participant lost its answer claim")

        try:
            if prepared_connection is not None:
                if prepared_connection.media is not media:
                    raise RuntimeError("The prepared Assist media belongs to another application")
                prepared_connection.commit(publish=publish)
            else:
                await media.start()
                publish(media)
        except BaseException:
            completion_token = None
            completion_ready.set()
            if prepared_connection is not None:
                await prepared_connection.rollback()
            else:
                await media.stop()
            if release_reservation_on_failure and reservation is not None:
                reservation.release()
            raise
        completion_ready.set()
        publish_bridge_projection(
            self.hass,
            session,
            peer_name=destination_name,
            direction="outgoing" if source == "browser" else "incoming",
            route_kind=RouteAction.ASSIST.value,
            ingress=call_ingress,
            origin=call_ingress,
            selected_tx_format=invite.send_format.audio_format.wire_token(),
            selected_rx_format=invite.recv_format.audio_format.wire_token(),
            selected_tx_rtp_format=invite.send_format.wire_token(),
            selected_rx_rtp_format=invite.recv_format.wire_token(),
            audio_direction=invite.local_audio_direction,
            audio_connection_held=invite.remote_audio_connection_held,
            sip_status_code=200,
            last_sip_event="ASSIST_PIPELINE",
            caller_uri=caller_uri,
            source=source,
        )
        return media
