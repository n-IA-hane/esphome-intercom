"""Prepare and adopt outbound bridge media under one call generation."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

from .bridge_manager import async_watch_sip_bridge_destination
from .bridge_media_updates import prepare_source_video_update
from .bridge_video_state import BridgeVideoState, committed_bridge_video_state
from .config import debug_mode, media_capture_enabled
from .const import CONF_VIDEO_TRANSCODING
from .endpoint_session import CleanupStage as CleanupStage, SessionHandoff, TerminationIntent
from .fsm import CallState, TerminalReason
from .inbound_answer import async_commit_runtime_answer
from .media_ports import release_video_media_reservation
from .media_paths import debug_capture_path
from .outbound_attempts import OutboundLeg, async_apply_outbound_video_answer
from .runtime_data import require_runtime_data, sip_endpoint_manager
from .session_cleanup import async_wait_for_cleanup
from .core.sdp import build_answer_directional
from .sip_bridge import (
    async_request_sip_bridge_keyframe,
    async_start_sip_bridge_media,
    build_invite_client_relay,
    acquire_leg_audio,
    configure_answered_invite_video_relay,
)
from .sip_runtime import send_final_response
from .softphone_termination import async_terminate_sip_bridge_session
from .pending_sip_destination import RetainedSourceMedia

if TYPE_CHECKING:
    from .endpoint_session import EndpointCallSession


@dataclass(frozen=True, slots=True, kw_only=True)
class BridgeCommitPolicy:
    """Immutable differences between bridge commit call sites."""

    route_kind: str
    caller: str
    callee: str
    connected_party: str
    source_role: str = "caller"
    source_state: str = CallState.CONNECTING.value
    bridge_state: str = CallState.CONNECTING.value
    dest_state: str = CallState.IN_CALL.value
    ingress: str = ""
    origin: str = ""
    expected_generation: int | None = None
    local_source: bool = False
    response_already_sent: bool = False
    consume_pending_source: bool = True
    answer_owner: str = "bridge"
    endpoint_id: str = ""
    source_endpoint_id: str = ""
    dest_endpoint_id: str = ""
    media_client_id: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class BridgeCommitData:
    """Selected participants and their initial allocation capability.

    Routing never chooses RTP ports or reconstructs a media contract. The
    engine resolves the accepted endpoints and permanent owners at commit.
    """

    invite: Any
    winner: OutboundLeg
    local_ip: str
    source_allocation: Any | None = None
    local_endpoint_id: str = ""
    source_client: Any | None = None
    prepared_media: Any | None = None
    retained_media: RetainedSourceMedia | None = None


@dataclass(frozen=True, slots=True)
class BridgeCommitResult:
    """Established bridge values used by public projections."""

    relay: Any
    dest_call_id: str
    video_answer: Any | None
    video_state: BridgeVideoState
    source_contract: Any
    video_requested: bool

    @property
    def video_failure_reason(self) -> str:
        return self.video_state.failure_reason

    @property
    def media_projection(self):
        """Expose accepted media to projections without policy rebuilding it."""
        contract = self.source_contract
        return {
            "selected_tx_format": contract.send_format.audio_format.wire_token(),
            "selected_rx_format": contract.recv_format.audio_format.wire_token(),
            "selected_tx_rtp_format": contract.send_format.wire_token(),
            "selected_rx_rtp_format": contract.recv_format.wire_token(),
            "video_requested": self.video_requested,
            **self.video_state.projection,
        }

    @property
    def browser_media_projection(self):
        """Describe the retained source browser's opposite wire orientation."""
        contract = self.source_contract
        return {
            "selected_tx_format": contract.recv_format.audio_format.wire_token(),
            "selected_rx_format": contract.send_format.audio_format.wire_token(),
            "selected_tx_rtp_format": contract.recv_format.wire_token(),
            "selected_rx_rtp_format": contract.send_format.wire_token(),
            "video_requested": self.video_requested,
            **self.video_state.projection,
        }


def _initial_allocations(registry, data):
    pending = registry.resource_for(data.invite.call_id, "preanswered") or {}
    source = data.source_allocation or pending.get("rtp_reservation")
    return {id(item): item for item in (source, data.winner.ports) if item is not None}


async def _accepted_endpoint_ports(registry, data, allocations):
    """Resolve existing leg identities before considering initial inventory."""
    destination = data.winner.client.dialog
    if destination is None or destination.local_rtp_port <= 0:
        raise RuntimeError("The winning participant has no accepted local endpoint")
    if data.prepared_media is not None:
        source_port = data.prepared_media.relay.left_media.local_port
    elif data.retained_media is not None:
        source_port = data.retained_media.audio_leg.local_port
    elif data.source_client is not None:
        source = data.source_client.dialog
        if source is None or source.local_rtp_port <= 0:
            raise RuntimeError("The retained source participant ended")
        source_port = source.local_rtp_port
    else:
        owner = registry.get_leg_media(data.invite.call_id, data.invite.call_id)
        if owner is not None and owner.audio is not None:
            audio = owner.audio
            # A competing connection may have acquired this permanent leg
            # without starting it yet. The winning answer starts that same
            # owner independently of the competing consumer's preparation.
            audio.stream.validate_binding()
            await audio.start()
            if (registry.get_leg_media(data.invite.call_id, data.invite.call_id) is not owner
                    or owner.audio is not audio):
                raise RuntimeError("The source participant changed while starting media")
            audio.stream.validate_binding(require_bound=True)
            source_port = audio.local_port
        else:
            pending = registry.resource_for(data.invite.call_id, "preanswered") or {}
            source_port = pending.get("local_rtp_port")
            if not source_port:
                allocation = data.source_allocation or pending.get("rtp_reservation") or data.winner.ports
                if allocation is None or allocation.released:
                    raise RuntimeError("The source participant has no initial media allocation")
                source_port = allocation.ports[0]
    if data.winner.client.dialog is not destination:
        raise RuntimeError("The winning participant changed while starting media")
    source_allocation = next((item for item in allocations.values()
        if not item.released and source_port in item.ports), None)
    return int(source_port), int(destination.local_rtp_port), source_allocation


async def _commit_retained_browser_outbound(hass, registry, data, policy, source, session):
    """Publish an answered destination and the retained browser in one cutover."""
    from .inbound_answer import claim_runtime_answer
    from .media_connections import PreparedBrowserConnection, publish_browser_participant

    invite, winner = data.invite, data.winner
    client, call_id = winner.client, invite.call_id
    dest_id = client.dialog_ids.call_id
    session = session or registry.get_session(call_id)
    if (session is None or not session.live
            or policy.expected_generation is not None
            and session.generation != policy.expected_generation):
        return None
    token = session.token
    previous_descriptor = registry.resource_for(call_id, "softphone_media")
    ready = asyncio.Event()
    prepared = watcher = None

    def require_current():
        if registry.get_session(call_id) is not session or not session.owns(token):
            raise RuntimeError("The retained browser call changed before publication")

    async def watch():
        await ready.wait()
        await async_watch_sip_bridge_destination(hass, client=client,
            source_call_id=call_id, terminate_sip_bridge=async_terminate_sip_bridge_session)

    try:
        require_current()
        if policy.dest_state == CallState.RINGING.value:
            if await client.wait_for_final() != CallState.IN_CALL.value:
                raise RuntimeError("The selected browser destination did not answer")
            require_current()
        prepared = await PreparedBrowserConnection.prepare_outbound(source, winner)
        require_current()
        watcher = asyncio.create_task(watch(), name=f"voip-bridge-destination-{dest_id}")

        def publish(relay):
            require_current()
            if registry.resource_for(call_id, "relay") is not prepared.previous_connection:
                raise RuntimeError("The source connection changed before bridge publication")
            if registry.resource_for(call_id, "softphone_media") is not previous_descriptor:
                raise RuntimeError("The browser descriptor changed before bridge publication")
            source_leg = publish_browser_participant(source, session)
            registered = registry.register_bridge(source_call_id=call_id, dest_call_id=dest_id,
                client=client, lifecycle_task=watcher, state=policy.bridge_state,
                caller=policy.caller, callee=policy.callee, route_kind=policy.route_kind,
                ingress=policy.ingress, origin=policy.origin, source_role=source_leg.role,
                source_leg_id=source_leg.leg_id,
                source_state=policy.source_state, dest_state=CallState.IN_CALL.value,
                expected_generation=token.generation)
            if registered is not session:
                raise RuntimeError("The selected destination lost its call generation")
            if winner.trunk_id:
                session.legs[dest_id].trunk_id = winner.trunk_id
            if prepared.previous_connection is not None:
                registry.release_resource(call_id, f"relay:{call_id}",
                    value=prepared.previous_connection, generation=token.generation)
            if previous_descriptor is not None:
                registry.release_resource(call_id, f"softphone_media:{call_id}",
                    value=previous_descriptor, generation=token.generation)
            registry.attach_relay(call_id, relay)
            registry.attach_media(call_id, prepared.source_media_descriptor)

            def claim():
                return claim_runtime_answer(registry, session, owner=policy.answer_owner,
                    caller=policy.caller, callee=policy.callee, route_kind=policy.route_kind,
                    endpoint_id=policy.endpoint_id, source_endpoint_id=policy.source_endpoint_id,
                    dest_endpoint_id=policy.dest_endpoint_id, media_client_id=policy.media_client_id)

            if not (claim() if session.answer_committed else session.claim_answer(token, claim)):
                raise RuntimeError("The browser destination answer claim was rejected")
            registry.observe_leg(call_id, dest_id, role="callee", state=CallState.IN_CALL.value,
                endpoint_id=policy.dest_endpoint_id or winner.endpoint_id, generation=token.generation)
            registry.observe_leg(call_id, source_leg.leg_id, role=source_leg.role, state=CallState.IN_CALL.value,
                endpoint_id=policy.source_endpoint_id, generation=token.generation)

        relay = prepared.commit(commit_owner=publish)
    except BaseException:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        if prepared is not None:
            await prepared.rollback()
        raise

    # Publication, source retirement and the first-packet flush succeeded.
    # Only now can old consumers and unused initial allocation inventory retire.
    ready.set()
    for allocation in _initial_allocations(registry, data).values():
        allocation.release()
    await prepared.retire_previous()
    winner.video_relay = None
    if await async_start_sip_bridge_media(relay):
        session.create_task(async_request_sip_bridge_keyframe(client),
            name=f"voip-keyframe-{dest_id}")
    from .call_projection import publish_media_route
    publish_media_route(hass, call_id, relay.media_route)
    source_contract = source.invite
    video_state = committed_bridge_video_state(relay.video_relay,
        source_video=getattr(source_contract, "video_format", None),
        destination_video=getattr(client.dialog, "video_format", None),
        failure_reason=winner.video_failure_reason)
    if winner.pickup:
        from .call_projection import publish_bridge_projection
        publish_bridge_projection(hass, session, event_type="picked_up", route_kind="pickup")
    return BridgeCommitResult(relay, dest_id, prepared.source_video_answer, video_state,
        source_contract, bool(invite.video_format is not None))


async def async_commit_outbound_bridge(
    hass: HomeAssistant,
    registry: Any,
    data: BridgeCommitData,
    policy: BridgeCommitPolicy,
    *,
    session: EndpointCallSession | None = None,
) -> BridgeCommitResult | None:
    """Commit one winning leg into a new or already registered session."""

    if policy.local_source:
        retained_browser = registry.resource_for(data.invite.call_id, "browser_source")
        if retained_browser is not None:
            return await _commit_retained_browser_outbound(
                hass, registry, data, policy, retained_browser, session)

    invite = data.invite
    winner = data.winner
    client = winner.client
    dest_call_id = client.dialog_ids.call_id
    source_leg_id = ""
    if data.prepared_media is not None:
        source_leg_id = str(getattr(data.prepared_media.media, "owner_leg_id", "") or "")
    if not source_leg_id and data.retained_media is not None:
        source_leg_id = data.retained_media.owner_leg_id
    if not source_leg_id and data.source_client is not None:
        source_leg = registry.client_leg_for(data.source_client, call_id=invite.call_id)
        if source_leg is None:
            raise RuntimeError("The retained bridge source participant changed")
        source_leg_id = source_leg.leg_id
    current_source = registry.get_session(invite.call_id)
    if (source_leg_id == invite.call_id and current_source is not None
            and source_leg_id not in current_source.legs
            and source_leg_id not in current_source.retired_signaling_ids):
        # An answered incoming source can already own permanent media while
        # its CallLeg is first published by register_bridge. An explicit
        # retained-leg selector is only valid for an existing participant.
        source_leg_id = ""
    watcher_ready: asyncio.Event | None = None
    watcher: asyncio.Task[None] | None = None

    async def _watch_destination() -> None:
        assert watcher_ready is not None
        await watcher_ready.wait()
        await async_watch_sip_bridge_destination(
            hass,
            client=client,
            source_call_id=invite.call_id,
            terminate_sip_bridge=async_terminate_sip_bridge_session,
        )

    async def _cancel_watcher() -> None:
        if watcher is None:
            return
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)

    if session is None:
        watcher_ready = asyncio.Event()
        watcher = asyncio.create_task(
            _watch_destination(),
            name=f"voip-bridge-destination-{dest_call_id}",
        )
        try:
            session = registry.register_bridge(
                source_call_id=invite.call_id,
                dest_call_id=dest_call_id,
                client=client,
                lifecycle_task=watcher,
                state=policy.bridge_state,
                caller=policy.caller,
                callee=policy.callee,
                route_kind=policy.route_kind,
                ingress=policy.ingress,
                origin=policy.origin,
                source_role=policy.source_role,
                source_leg_id=source_leg_id,
                source_state=policy.source_state,
                dest_state=policy.dest_state,
                expected_generation=policy.expected_generation,
            )
        except BaseException:
            await _cancel_watcher()
            raise
        if session is None:
            await _cancel_watcher()
            return None
    elif not registry.is_generation_current(invite.call_id, session.generation):
        return None

    generation = session.generation
    previous_relay = registry.resource_for(invite.call_id, "relay")
    if winner.trunk_id and dest_call_id in session.legs:
        session.legs[dest_call_id].trunk_id = winner.trunk_id
    relay = None
    prepared_connection = data.prepared_media
    offered_video = None
    relay_adopted = False
    ports_transferred = False
    failure_reason = TerminalReason.MEDIA_INCOMPATIBLE.value
    allocations = _initial_allocations(registry, data)

    def _require_current() -> None:
        if not registry.is_generation_current(invite.call_id, generation):
            raise RuntimeError("bridge call generation is no longer current")

    async def _cleanup_failure(barrier: asyncio.Future | None) -> None:
        try:
            await _cancel_watcher()
        finally:
            try:
                if barrier is not None:
                    await async_wait_for_cleanup(barrier)
            finally:
                try:
                    # Once adopted, only the session closes the relay. Before
                    # adoption this function still owns the prepared resource.
                    if relay is not None and not relay_adopted:
                        await relay.stop()
                finally:
                    try:
                        if winner.video_relay is not None:
                            await winner.video_relay.stop()
                            winner.video_relay = None
                        if offered_video is not None:
                            await offered_video.stop()
                    finally:
                        if not ports_transferred:
                            for reservation in allocations.values():
                                reservation.release()

    try:
        _require_current()
        if policy.dest_state == CallState.RINGING.value and watcher is not None:
            final = await client.wait_for_final()
            _require_current()
            if final != CallState.IN_CALL.value or client.dialog is None:
                raise RuntimeError(final)

        if client.dialog is not None and session.state in {CallState.RINGING.value, CallState.REMOTE_RINGING.value}:
            registry.transition(invite.call_id, state=CallState.CONNECTING.value,
                                expected_generation=generation)
        source_port, destination_port, source_allocation = await _accepted_endpoint_ports(registry, data, allocations)
        _require_current()
        video_answer = (data.prepared_media.source_video_answer
            if data.prepared_media is not None else None)
        if prepared_connection is not None:
            # The engine already prepared the full accepted contract. The
            # prospective offer connector must not publish a second revision
            # on these same legs after their common tokens were validated.
            offered_video, winner.video_relay = winner.video_relay, None
        elif winner.video_relay is not None and client.dialog is not None:
            video_answer = configure_answered_invite_video_relay(
                invite, client.dialog, winner.video_relay,
                hass=hass, enable_transcoding=bool(require_runtime_data(hass).transport_config.get(
                    CONF_VIDEO_TRANSCODING, False)),
            )
            await async_apply_outbound_video_answer(winner, video_answer)
            _require_current()

        failure_reason = TerminalReason.TRANSPORT_UNREACHABLE.value
        if prepared_connection is not None:
            await prepared_connection.acquire_source()
            _require_current()
            relay = prepared_connection.commit()
        elif data.retained_media is not None:
            data.retained_media.validate(registry)
            if data.retained_media.relay.right_media is getattr(client, "audio_media", None):
                # Final SDP on the same early dialog updates its permanent leg.
                relay = data.retained_media.relay
                from .sip_bridge import dialog_rtp_peer
                async with relay.media_reconfiguration_guard():
                    _require_current()
                    relay.prepare_peer_reconfiguration("right", dialog_rtp_peer(client.dialog))()
            else:
                from .media_connections import PreparedMediaConnection
                prepared_connection = await PreparedMediaConnection.prepare(data.retained_media,
                    client.dialog, reservation=winner.ports,
                    right_port=destination_port, destination_leg_id=dest_call_id)
                _require_current()
                relay = prepared_connection.commit()
        elif data.source_client is not None:
            from .sip_rtp_bridge import SipRtpRelay
            if data.source_client.dialog is None:
                raise RuntimeError("The retained source dialog ended")
            relay = SipRtpRelay(
                left_media=acquire_leg_audio(hass, data.source_client.dialog, source_port,
                    call_id=invite.call_id, client=data.source_client, reservation=source_allocation),
                right_media=acquire_leg_audio(hass, client.dialog, destination_port,
                    call_id=invite.call_id, client=client, reservation=winner.ports),
                debug=debug_mode(hass), debug_capture=media_capture_enabled(hass),
                capture_directory=debug_capture_path(hass))
            relay.prepare_signaling(hass, invite.call_id,
                data.source_client.dialog_ids.call_id, dest_call_id)
        elif policy.local_source:
            from .media_connections import DirectBrowserConnection
            audio = acquire_leg_audio(hass, client.dialog, destination_port,
                call_id=invite.call_id, client=client, reservation=winner.ports)
            relay = DirectBrowserConnection(hass, audio, session_call_id=invite.call_id,
                endpoint_id=data.local_endpoint_id)
        else:
            relay = build_invite_client_relay(hass=hass, invite=invite, client=client,
                source_relay_port=source_port, dest_relay_port=destination_port,
                source_reservation=source_allocation, destination_reservation=winner.ports,
                debug=debug_mode(hass), debug_capture=media_capture_enabled(hass),
                capture_directory=debug_capture_path(hass))
        if winner.video_relay is not None:
            if policy.local_source:
                relay.video_relay = winner.video_relay
            else:
                relay.attach_video_relay(winner.video_relay)
            winner.video_relay = None
        if offered_video is not None:
            await offered_video.stop()
            offered_video = None
        if registry.resource_for(invite.call_id, "relay") is not relay:
            if registry.resource_for(invite.call_id, "relay") is not previous_relay:
                raise RuntimeError("The source connection changed before bridge publication")
            with SessionHandoff(registry, session):
                if previous_relay is not None:
                    registry.release_resource(invite.call_id, f"relay:{invite.call_id}",
                        value=previous_relay, generation=generation)
                registry.attach_relay(invite.call_id, relay)
        relay_adopted = True
        # All advertised streams now have independent per-leg leases. Release
        # only the initial allocation inventory; it owns no live stream fd.
        for item in allocations.values():
            item.release()
        ports_transferred = True
        if data.prepared_media is not None and data.prepared_media.owned_source is not None:
            data.prepared_media.owned_source.release_to_session(relay)
        if policy.local_source:
            local_source = registry.resource_for(invite.call_id, "browser_source")
            descriptor = (local_source.prepare_bridge_media(relay, video_answer,
                video_relay=relay.video_relay) if local_source is not None else {
                    "audio_leg": relay.audio_leg, "local_rtp_port": relay.audio_leg.local_port,
                    "endpoint_id": data.local_endpoint_id})
            active_video = require_runtime_data(hass).media.sessions_for("video").get(
                (invite.call_id, data.local_endpoint_id))
            if active_video is not None:
                from .video_browser_connection import VideoBrowserConnection
                relay.video_attachment = VideoBrowserConnection(active_video,
                    descriptor.get("video_stream"), descriptor.get("invite"),
                    direction=descriptor.get("video_direction", "inactive"),
                    camera_send=descriptor.get("camera_send_authorized", False))
            registry.attach_media(invite.call_id, descriptor)
        elif policy.consume_pending_source:
            registry.take_pending_invite(invite.call_id)
            pending_source = registry.take_media(invite.call_id, provisional=True)
            release_video_media_reservation(pending_source)

        request_video_keyframe = await async_start_sip_bridge_media(relay)
        _require_current()
        if (policy.response_already_sent and video_answer is not None and relay.video_relay is not None
                and data.prepared_media is None):
            video_formats = tuple(dict.fromkeys((
                relay.video_relay.left.recv_format, relay.video_relay.left.send_format,
            )))
            if data.source_client is not None:
                from .sip_local_media import apply_endpoint_local_offer

                async def prepare_activation():
                    _require_current()
                    prepared = await prepare_source_video_update(
                        hass, invite.call_id, source_client=data.source_client,
                        local_video_rtp_port=int(relay.video_relay.left_port),
                        video_formats=video_formats, video_direction=video_answer.direction,
                    )
                    _require_current()
                    return prepared.candidate if prepared is not None else None

                activated = await apply_endpoint_local_offer(data.source_client, prepare_activation)
            else:
                endpoint = sip_endpoint_manager(hass)
                activated = bool(endpoint is not None and await endpoint.async_activate_video_reinvite(
                    invite.call_id, local_video_rtp_port=int(relay.video_relay.left_port),
                    video_formats=video_formats, video_direction=video_answer.direction,
                ))
            if not activated:
                raise RuntimeError("preanswered source rejected video activation")
        _require_current()
        failure_reason = TerminalReason.PROTOCOL_ERROR.value
        answer = ""
        if not policy.response_already_sent and not policy.local_source:
            answer = build_answer_directional(
                data.local_ip,
                data.local_ip,
                relay.left_port,
                invite.send_format,
                invite.recv_format,
                recv_formats=invite.recv_formats, send_formats=invite.send_formats,
                audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp, dtmf_direction=getattr(invite, "dtmf_direction", None),
                video_port=(
                    relay.video_relay.left_port
                    if relay.video_relay is not None
                    else 0
                ),
                video_format=(
                    video_answer.video_format if video_answer is not None else None
                ),
                video_direction=(
                    video_answer.direction
                    if video_answer is not None
                    else "inactive"
                ),
            )
        committed = await async_commit_runtime_answer(
            registry,
            invite.call_id,
            answer,
            send_final_response=send_final_response,
            response_context=hass,
            owner=policy.answer_owner,
            caller=policy.caller,
            callee=policy.callee,
            route_kind=policy.route_kind,
            endpoint_id=policy.endpoint_id,
            source_endpoint_id=policy.source_endpoint_id,
            dest_endpoint_id=policy.dest_endpoint_id,
            media_client_id=policy.media_client_id,
            response_already_sent=policy.response_already_sent or policy.local_source,
            media_contract=invite,
        )
        if not bool(getattr(committed, "committed", committed)):
            raise RuntimeError(str(getattr(committed, "reason", "answer_not_committed")))

        _require_current()
        registry.observe_leg(invite.call_id, dest_call_id, role="callee",
                             state=CallState.IN_CALL.value,
                             endpoint_id=policy.dest_endpoint_id or winner.endpoint_id, generation=generation)
        registry.observe_leg(invite.call_id, source_leg_id or invite.call_id, role=policy.source_role,
                             state=CallState.IN_CALL.value,
                             endpoint_id=policy.source_endpoint_id, generation=generation)
        if request_video_keyframe:
            assert relay.video_relay is not None
            session.create_task(
                async_request_sip_bridge_keyframe(client),
                name=f"voip-keyframe-{dest_call_id}",
            )

        from .call_projection import publish_media_route

        publish_media_route(hass, invite.call_id, relay.media_route)
        source_contract = (prepared_connection.invite if prepared_connection is not None
            else data.source_client.dialog if data.source_client is not None else invite)
        source_video = (getattr(source_contract, "video_format", None)
            if policy.response_already_sent or prepared_connection is not None
            else getattr(video_answer, "video_format", None))
        video_state = committed_bridge_video_state(relay.video_relay,
            source_video=source_video, destination_video=getattr(client.dialog, "video_format", None),
            failure_reason=winner.video_failure_reason)
        result = BridgeCommitResult(
            relay,
            dest_call_id,
            video_answer,
            video_state,
            source_contract,
            bool(invite.video_format is not None),
        )
        if watcher_ready is not None:
            watcher_ready.set()
        if winner.pickup:
            from .call_projection import publish_bridge_projection
            publish_bridge_projection(hass, session, event_type="picked_up", route_kind="pickup")
        if prepared_connection is not None:
            await prepared_connection.retire_previous()
        return result
    except BaseException:
        # Claim in the original caller before shielding cleanup. The session
        # must not wait for an initiator which is itself awaiting this barrier.
        barrier = registry.request_termination(
            invite.call_id, TerminationIntent(failure_reason), generation=generation,
        )
        if session.cleanup_waits_for(asyncio.current_task()):
            # External termination is already draining this owned startup task.
            # Release only unadopted resources here; the parent closes its media.
            barrier = None
        cleanup = asyncio.create_task(
            _cleanup_failure(barrier), name=f"voip-bridge-rollback-{dest_call_id}",
        )
        await async_wait_for_cleanup(cleanup)
        raise
