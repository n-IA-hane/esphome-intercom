"""Committed media updates for outbound SIP bridge dialogs."""

from __future__ import annotations

from .media_signaling import MediaStrategy, media_strategy_is_current

import asyncio
from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, Any as Any, Callable

from homeassistant.core import HomeAssistant

from .endpoint_lifecycle import call_registry
from .endpoint_session import TerminationIntent
from .runtime_data import require_runtime_data, sip_endpoint_manager
from .session_cleanup import async_wait_for_cleanup
from .core import sdp, sip
from .sip_bridge import (
    dialog_video_rtp_peer,
    invite_video_rtp_peer,
)
from .sip_client import PreparedDialogMediaUpdate

if TYPE_CHECKING:
    from .sip_client import SipCallClient


_LOGGER = logging.getLogger(__name__)


def _source_video_offer_kwargs(kwargs, local_sdp):
    """Build JPEG offers from current local SDP, not directional stream contracts."""
    if "video_formats" not in kwargs or not local_sdp:
        return kwargs
    offered = {(fmt.payload_type, fmt.encoding, fmt.clock_rate): fmt
               for fmt in sdp.offered_video_formats(local_sdp)}
    # A missing attribute in an accepted local format is authoritative after
    # optional imageattr fallback, including when a stale snapshot has limits.
    formats = tuple(replace(fmt, image_attributes=local.image_attributes)
        if fmt.encoding == "JPEG" and (local := offered.get(
            (fmt.payload_type, fmt.encoding, fmt.clock_rate))) is not None else fmt
        for fmt in kwargs["video_formats"])
    return {**kwargs, "video_formats": formats}


async def _prepare_source_video_update(hass, call_id, *, source_client=None, **kwargs):
    """Prepare one offer through the retained SIP dialog's existing owner."""
    if source_client is None:
        from .sip_leg_control import inbound_sip_dialog
        endpoint, wire_id, _uri = inbound_sip_dialog(require_runtime_data(hass), call_id)
        if endpoint is None:
            return None
        prepared = await endpoint.async_prepare_video_reinvite(wire_id,
            **_source_video_offer_kwargs(kwargs, endpoint.local_sdp_for_call(wire_id)))
        if prepared is not None:
            prepared.video_offer_formats_for_restore = lambda formats: _source_video_offer_kwargs(
                {"video_formats": formats}, endpoint.local_sdp_for_call(wire_id))["video_formats"]
        return prepared
    from .sip_endpoint import PreparedEndpointVideoReinvite

    previous = source_client.dialog
    if previous is None or previous.call_id != source_client.dialog_ids.call_id:
        return None
    candidate = await source_client.async_prepare_video_reinvite(expected_dialog=previous,
        **_source_video_offer_kwargs(kwargs, previous.local_sdp_body))
    if candidate is None:
        return None
    return PreparedEndpointVideoReinvite(source_client, None, previous, candidate,
        video_offer_formats_for_restore=lambda formats: _source_video_offer_kwargs(
            {"video_formats": formats}, source_client.dialog.local_sdp_body
            if source_client.dialog is not None else "")["video_formats"])


async def prepare_source_video_update(hass, call_id, *, source_client=None, local_source=None, **kwargs):
    """Negotiate a changed contract on the signaling leg's existing port."""
    if local_source is not None:
        return await local_source.prepare_video_update(**kwargs)
    manager, wire_id = None, call_id
    if source_client is None:
        from .sip_leg_control import inbound_sip_dialog
        manager, wire_id, _uri = inbound_sip_dialog(require_runtime_data(hass), call_id)
    previous = source_client.dialog if source_client is not None else None
    local_sdp = (previous.local_sdp_body if source_client is not None and previous is not None
                 else manager.local_sdp_for_call(wire_id) if manager else "")
    video = sdp.parse_video_sdp(local_sdp) if local_sdp else None
    target_port = int(kwargs.get("local_video_rtp_port") or 0)
    if video is not None and int(video["media_port"]) > 0 and target_port > 0 and int(video["media_port"]) != target_port:
        raise ValueError("An existing video leg cannot change its local RTP port")
    return await _prepare_source_video_update(hass, call_id, source_client=source_client, **kwargs)


async def compensate_source_media(hass, call_id, prepared, *, owner_guard):
    """Apply the actual full compensating answer through the shared leg update."""
    from .media_leg_updates import prepare_accepted_leg_update

    registry = call_registry(hass)
    session_id = registry.resolve_session_id(call_id)
    session = registry.get_session(session_id)
    client = prepared.endpoint if prepared.call_id is None else None
    leg = registry.client_leg_for(client, call_id=session_id)
    if client is not None and leg is None:
        return None
    leg_id = leg.leg_id if leg is not None else prepared.previous.call_id
    owner = registry.get_leg_media(session_id, leg_id)

    def current():
        if prepared.call_id is None:
            return prepared.endpoint.dialog
        active = prepared.endpoint.active_dialogs.get(prepared.call_id)
        return active.invite if active is not None else None

    baseline = current()
    if (not owner_guard() or owner is None or owner.audio is None
            or baseline is not prepared.previous and baseline is not prepared.candidate):
        return None
    compensation = await prepared.compensate(baseline)
    if compensation is None:
        return None
    accepted = compensation.candidate
    stream = owner.video
    consumer = stream.attachment.owner if stream is not None and stream.attachment is not None else None
    update = None

    def validate():
        if (not owner_guard() or current() is not compensation.previous
                or client is not None and registry.client_leg_for(client, call_id=session_id) is not leg
                or registry.get_leg_media(session_id, leg_id) is not owner):
            raise RuntimeError("The compensating media owner changed before publication")

    try:
        update = await prepare_accepted_leg_update(hass, session_id,
            compensation.previous, accepted, validate_owner=validate,
            before_commit=compensation.commit)
        await update.commit()
        # Worker preparation has already applied the complete video generation.
        # Refresh only its public descriptor and audio control projection here.
        if consumer is not None and getattr(consumer, "media_stream", None) is stream:
            from .browser_media_descriptor import browser_media_descriptor
            from .local_call_media import ApplicationCallSource
            from .media_session_updates import commit_audio_session_update
            endpoint_id = consumer.endpoint_id
            runtime = require_runtime_data(hass)
            descriptor = browser_media_descriptor(registry, session_id, endpoint_id)
            source = descriptor.get("invite") if isinstance(descriptor, dict) else None
            direction = (getattr(accepted, "local_video_direction", None)
                or (sdp.local_direction_for_remote(accepted.video_format.direction)
                    if accepted.video_format is not None else "inactive"))
            if isinstance(descriptor, dict) and descriptor.get("video_stream") is stream:
                descriptor["invite"] = (ApplicationCallSource.from_peer_dialog(accepted,
                    call_id=source.call_id, caller=source.caller, target=source.target,
                    trunk_id=source.trunk_id, max_forwards=source.max_forwards,
                    outbound_trunk_id=source.outbound_trunk_id, allow_video=True)
                    if isinstance(source, ApplicationCallSource) and prepared.call_id is None else accepted)
                descriptor["video_direction"] = direction
                descriptor["local_video_rtp_port"] = stream.local_port if accepted.video_format is not None else 0
            audio_session = runtime.media.sessions_for("audio").get((session_id, endpoint_id))
            if audio_session is not None and audio_session.audio_leg is owner.audio:
                event = getattr(accepted, "recv_dtmf_format", None)
                commit_audio_session_update(audio_session, accepted,
                    dtmf_payload_type=event.payload_type if event is not None else None,
                    dtmf_events=event.events if event is not None else frozenset())
        return accepted
    except BaseException:
        try:
            if update is not None:
                await update.rollback()
        finally:
            if (session is not None and owner_guard()
                    and (current() is compensation.previous or current() is compensation.candidate)):
                registry.request_termination(session_id,
                    TerminationIntent("video_handoff_restore_failed"), generation=session.generation)
        raise


async def prepare_owned_video_generation(registry, session, video, *, left, right, compensate_committed=False,
                                         source_capability=None, owner_guard=None, before_commit=None, after_commit=None):
    """A lost converter rollback is fatal only to its still-current SIP owner."""
    from .endpoint_session import TerminationIntent
    from .sip_video_relay import VideoTranscodeRestoreError

    owner = registry.resource_for(session.call_id, "relay")
    generation = session.generation
    prepared_left, prepared_right = video.left, video.right
    prepared_stages = dict(video._staged_peers)
    prepared_streams = tuple((stream, stream.attachment, stream.connection_generation, stream.media_generation)
        for stream in (video.left_stream, video.right_stream))
    previous_left, previous_right = (video.left, video.right) if compensate_committed else (None, None)

    def owns_video():
        if owner_guard is not None and not owner_guard():
            return False
        if source_capability is not None:
            return source_capability.owns_video_handoff(video)
        return (registry.is_generation_current(session.call_id, generation)
            and registry.resource_for(session.call_id, "relay") is owner
            and getattr(owner, "video_relay", None) is video)

    def owns_candidate():
        return owns_video() and video.left is left and video.right is right

    def terminate_restore_failure():
        if owns_video():
            registry.request_termination(session.call_id,
                TerminationIntent("video_converter_restore_failed"), generation=generation)

    async def apply(operation):
        try:
            return await operation
        except VideoTranscodeRestoreError:
            terminate_restore_failure()
            raise

    commit, rollback = await apply(video.async_prepare_peer_generation(
        left=left, right=right, before_commit=before_commit, after_commit=after_commit))

    committed = False

    def validate_owned():
        for stream, _attachment, _connection_generation, _media_generation in prepared_streams:
            stream.validate_binding()
        if (not owns_video() or video._stop_requested
                or video.left is not prepared_left or video.right is not prepared_right
                or any(video._staged_peers.get(side) is not stage
                    for side, stage in prepared_stages.items())
                or any(stream.closed or stream.quiesced or stream.attachment is not attachment
                    or stream.connection_generation != connection_generation
                    or stream.media_generation != media_generation
                    for stream, attachment, connection_generation, media_generation in prepared_streams)):
            raise RuntimeError("The prepared video media owner changed before publication")

    async def commit_owned():
        nonlocal committed
        try:
            validate_owned()
            await apply(commit())
        finally:
            committed = bool(compensate_committed and video.left is left and video.right is right)

    async def rollback_owned():
        nonlocal committed
        await apply(rollback())
        if not committed or not owns_candidate() or video._staged_peers:
            return
        committed = False
        undos, stages = [], {}
        restore_rollback = None
        try:
            for side, peer in (("left", previous_left), ("right", previous_right)):
                _, undo = video.stage_peer_reconfiguration(side, peer)
                undos.append(undo)
                stages[side] = video._staged_peers[side]
            restore_commit, restore_rollback = await video.async_prepare_peer_generation(
                left=previous_left, right=previous_right)
            if not owns_candidate() or any(video._staged_peers.get(side) is not stage
                    for side, stage in stages.items()):
                await restore_rollback()
                return
            await restore_commit()
        except BaseException as error:
            if restore_rollback is not None:
                await restore_rollback()
            if (not isinstance(error, asyncio.CancelledError) and owns_candidate()
                    and all(stages.get(side) is stage for side, stage in video._staged_peers.items())):
                terminate_restore_failure()
                raise VideoTranscodeRestoreError("Previous video generation could not be restored") from error
            raise
        finally:
            for undo in reversed(undos):
                undo()

    commit_owned.validate = validate_owned
    return commit_owned, rollback_owned


async def prepare_retained_video_handoff(hass, session, video, source, destination, *, source_client=None, local_source=None, wire_id=None,
                                 source_side="left", error_type=RuntimeError, source_capability=None, owner_guard=None,
                                 camera_authorization=None, before_commit=None, after_commit=None):
    """Stage a retained peer change with the existing dialog and relay generations."""

    registry = call_registry(hass)
    source_owner = registry.resource_for(session.call_id, "relay")
    source_generation = session.generation

    def owns_source():
        if owner_guard is not None and not owner_guard():
            return False
        if source_capability is not None:
            return source_capability.owns_video_handoff(video)
        return (session.live and registry.is_generation_current(session.call_id, source_generation)
            and registry.resource_for(session.call_id, "relay") is source_owner
            and getattr(source_owner, "video_relay", None) is video)

    def terminate_failed_restore():
        if owns_source():
            registry.request_termination(session.call_id,
                TerminationIntent("video_handoff_restore_failed"), generation=source_generation)

    if (source_capability is not None or owner_guard is not None) and not owns_source():
        raise error_type("The retained video owner changed before preparation")

    previous_source, previous_destination = video._peers(source_side)
    source_port = getattr(video, f"{source_side}_port")
    destination_side = "right" if source_side == "left" else "left"
    previous_formats = tuple(dict.fromkeys((previous_source.recv_format, previous_source.send_format)))
    _, undo_left = video.stage_peer_reconfiguration(source_side, source)
    try:
        _, undo_right = video.stage_peer_reconfiguration(destination_side, destination)
    except BaseException:
        undo_left()
        raise
    prepared = None
    audio_update = None
    commit_video = rollback_video = None
    settled = ""

    def owns_prepared_dialog():
        if prepared is None:
            return True
        current = local_source.invite if local_source is not None else source_dialog()
        return current is prepared.previous or current is prepared.candidate

    async def rollback():
        nonlocal settled
        if settled == "rolled_back":
            return
        committed = settled == "committed"
        settled = "rolled_back"
        if committed:
            if owns_source() and owns_prepared_dialog():
                try:
                    restoring = await prepare_retained_video_handoff(hass, session, video, previous_source, previous_destination,
                        source_client=source_client, local_source=local_source, wire_id=wire_id, source_side=source_side,
                        error_type=error_type, source_capability=source_capability, owner_guard=owner_guard)
                    await restoring.commit()
                except BaseException:
                    terminate_failed_restore()
                    raise
            return
        if audio_update is not None:
            audio_update.discard()
        if rollback_video is not None:
            await rollback_video()
        else:
            undo_left()
            undo_right()
        if prepared is not None and owns_source() and owns_prepared_dialog():
            if local_source is not None:
                restored = await prepared.restore(local_video_rtp_port=source_port, video_formats=previous_formats)
            else:
                restored = await compensate_source_media(hass, session.call_id, prepared, owner_guard=owns_source)
            if not restored:
                if owns_source() and owns_prepared_dialog():
                    terminate_failed_restore()
                    raise error_type("The retained video dialog could not be restored")
                return
            if source_capability is not None:
                source_capability._refresh_dialog()
            descriptor = registry.resource_for(session.call_id, "softphone_media")
            gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
            from .sip_local_media import same_media_contract
            if (gateway is not None and gateway.video is video and local_source is None
                    and not same_media_contract(prepared.previous, restored)):
                gateway.publish(source_updated=True)

    def source_dialog():
        if source_client is not None:
            return source_client.dialog
        endpoint = sip_endpoint_manager(hass)
        return endpoint.invite_for_call(wire_id or session.call_id) if endpoint is not None else None

    def audio_leg():
        client_leg = registry.client_leg_for(source_client, call_id=session.call_id)
        if source_client is not None and client_leg is None:
            raise error_type("The negotiated source signaling leg has ended")
        leg_id = client_leg.leg_id if client_leg is not None else wire_id or session.call_id
        owner = registry.get_leg_media(session.call_id, leg_id)
        if owner is None or owner.audio is None:
            raise error_type("The negotiated source has no permanent audio owner")
        return owner.audio

    def audio_contract(accepted):
        if source_client is None:
            return accepted
        from .local_call_media import LocalAudioContract
        return LocalAudioContract.from_dialog(accepted)

    def commit_contracts():
        if not owns_source():
            raise error_type("The retained media owner changed before contract commit")
        if audio_update is not None:
            audio_update.validate()
        if before_commit is not None:
            before_commit()
        if prepared is not None and not prepared.commit():
            raise error_type("The retained SIP dialog changed before media commit")
        if audio_update is not None:
            audio_update.commit(notify=False)
        if source_capability is not None and prepared is not None:
            source_capability._refresh_dialog()

    def finish_contracts():
        if local_source is not None and prepared is not None:
            prepared.finish()
        if after_commit is not None:
            after_commit()
        if audio_update is not None:
            audio_update.finish()

    try:
        # Validate conversion admission before changing the retained SIP leg.
        directions = video.transcode_directions_for(
            **{source_side: source, destination_side: destination})
        if directions and video._transcode_hass is None:
            from .config import transport_config
            from .const import CONF_VIDEO_TRANSCODING
            if not transport_config(hass).get(CONF_VIDEO_TRANSCODING, False):
                raise error_type("The retained video formats require unavailable conversion")
            video.configure_transcoding(hass, session.call_id)
        async def prepare_offer():
            nonlocal prepared
            prepared = await prepare_source_video_update(hass, wire_id or session.call_id,
                source_client=source_client, local_source=local_source, local_video_rtp_port=source_port,
                video_formats=tuple(dict.fromkeys((source.recv_format, source.send_format))),
                video_direction=sdp.local_direction_for_remote(source.video_format.direction),
                **({"camera_authorization": camera_authorization} if local_source is not None else {}))

        # Routing and camera-consumer changes do not renegotiate a stable leg.
        # Only a different accepted directional/codec contract needs an offer.
        same_contract = (source.send_format == previous_source.send_format
            and source.recv_format == previous_source.recv_format
            and source.connection_held == previous_source.connection_held)
        if same_contract:
            actual_source = source
        else:
            if source_capability is not None or owner_guard is not None:
                await async_wait_for_cleanup(asyncio.create_task(prepare_offer(), name="voip-gateway-video-offer"))
            else:
                await prepare_offer()
            if prepared is None:
                raise error_type("The retained caller rejected the video update")
            if prepared.candidate.video_format is None:
                raise error_type("The retained caller rejected the video stream")
            actual_source = (dialog_video_rtp_peer(prepared.candidate) if source_client is not None
                             else invite_video_rtp_peer(prepared.candidate))
        if not owns_source():
            raise error_type("The retained video owner changed before preparation")
        video.update_staged_peer(source_side, source, actual_source)
        if local_source is None:
            # A SIP answer limits this negotiation. The local adapter's camera
            # switch only gates its sender and does not revoke peer reception.
            direction = sdp.local_direction_for_remote(sdp.constrained_video_direction(destination.video_format.direction,
                allow_send=sdp.remote_can_send(actual_source.video_format) and not destination.connection_held,
                allow_receive=sdp.remote_can_receive(actual_source.video_format, connection_held=actual_source.connection_held)))
            actual_destination = replace(destination, video_format=replace(destination.video_format, direction=direction),
                local_video_format=replace(destination.recv_format, direction=direction))
            video.update_staged_peer(destination_side, destination, actual_destination)
            destination = actual_destination
        if prepared is not None and local_source is None:
            audio_update = audio_leg().prepare_media_update(audio_contract(prepared.candidate))
        commit_video, rollback_video = await prepare_owned_video_generation(call_registry(hass), session, video,
            **{source_side: actual_source, destination_side: destination}, source_capability=source_capability,
            owner_guard=owner_guard, before_commit=commit_contracts, after_commit=finish_contracts)
        if not owns_source() or video._stop_requested:
            raise error_type("The retained video call changed before commit")
    except BaseException:
        await async_wait_for_cleanup(asyncio.create_task(rollback(), name="voip-retained-video-rollback"))
        raise

    async def commit():
        if settled:
            raise error_type("The video handoff has already settled")
        if (not session.live or video._stop_requested
                or ((source_capability is not None or owner_guard is not None) and not owns_source())):
            raise error_type("The retained caller ended before video handoff")
        async def apply():
            nonlocal settled
            if audio_update is not None:
                await audio_update.guarded(commit_video)()
            else:
                await commit_video()
            settled = "committed"
            if local_source is not None and prepared is not None:
                await prepared.finalize()
        await async_wait_for_cleanup(asyncio.create_task(apply(), name="voip-retained-video-settlement"))

    def validate():
        if settled or not owns_source():
            raise error_type("The retained video owner changed before publication")
        commit_video.validate()
        if audio_update is not None:
            audio_update.validate()
        if local_source is not None and prepared is not None:
            prepared.validate()

    return PreparedDialogMediaUpdate(commit, rollback,
        answer_video_format=destination.send_format, answer_video_rtp_port=getattr(video, f"{destination_side}_port"),
        validate=validate)


@dataclass(slots=True)
class BridgeMediaUpdateBinder:
    """Bind outbound dialog re-offers to the current relay generation."""

    hass: HomeAssistant

    def prepare_side(self, client, relay, *, source_call_id: str, side: str,
                     opposite_video_send_format=None, opposite_video_receive_format=None):
        """Use the common UAC/UAS bridge preparation for this exact leg."""
        if side not in {"left", "right"}:
            raise ValueError("invalid relay side")

        async def prepare_media(previous, updated, method):
            from .media_renegotiation import _prepare_route_media_update

            registry = call_registry(self.hass)
            session = registry.get_session(source_call_id)
            if session is None or not session.live or client.dialog is not previous:
                return None
            token = session.token
            audio = getattr(relay, f"{side}_media")
            owner = registry.get_leg_media(source_call_id, previous.call_id)

            def validate_source():
                if (not session.owns(token) or registry.get_session(source_call_id) is not session
                        or registry.resource_for(source_call_id, "relay") is not relay
                        or registry.get_leg_media(source_call_id, previous.call_id) is not owner
                        or owner is None or owner.audio is not audio
                        or not media_strategy_is_current(client, prepare)
                        or client.dialog is not previous):
                    raise RuntimeError("The source media ownership changed")
                return True

            validate_source()
            descriptor = registry.resource_for(source_call_id, "softphone_media")
            gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
            if gateway is not None:
                if side != "left" or gateway.relay is not relay or gateway.source_client is not client:
                    return None
                return await gateway.prepare_remote_source_update(previous, updated)
            local_ip = getattr(client, "local_ip", audio.stream.rtp_socket.getsockname()[0])
            result = await _prepare_route_media_update(self.hass, local_ip, previous, updated,
                method, validate_owner=validate_source,
                opposite_video_send_format=opposite_video_send_format,
                opposite_video_receive_format=opposite_video_receive_format)
            if result.status != 200:
                return None

            def published(actual):
                if (session.owns(token) and media_strategy_is_current(client, prepare)
                        and client.dialog is actual
                        and registry.resource_for(source_call_id, "relay") is relay):
                    session.state_changed()
                    from .call_projection import publish_bridge_projection
                    publish_bridge_projection(self.hass, session, event_type="state_changed")

            return PreparedDialogMediaUpdate(result.commit, result.rollback,
                on_committed=published, validate=result.validate,
                media_contract=result.media_contract, finalize=result.finalize,
                answer_media_endpoints=result.answer_media_endpoints,
                answer_video_rtp_port=result.media_contract.local_video_rtp_port)

        async def prepare(previous, updated, method):
            registry = call_registry(self.hass)
            descriptor = registry.resource_for(source_call_id, "softphone_media")
            gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
            if gateway is None or not getattr(client, "remote_offer_pending", False):
                return await prepare_media(previous, updated, method)
            return await gateway.prepare_remote_update(lambda: prepare_media(previous, updated, method))
        return MediaStrategy(prepare=prepare, kind="bridge")

    def _prepare_connected_identity(
        self, client, relay, *, source_call_id, source_client, media_callback,
    ) -> Callable[[], None] | None:
        """Relay accepted peer identity through the same call and dialog owners."""
        from .call_projection import publish_bridge_projection
        from .counterpart_display import connected_display_name

        registry = call_registry(self.hass)
        session = registry.get_session(source_call_id)
        if session is None:
            raise RuntimeError("The prepared bridge has no live signaling owner")
        generation = session.generation
        destination_call_id = client.dialog_ids.call_id
        source_dialog = source_client.dialog if source_client is not None else None
        endpoint = sip_endpoint_manager(self.hass) if source_client is None else None
        source_key = (endpoint.dialog_key(source_call_id)
                      if source_client is None and endpoint is not None else None)
        source_was_established = source_dialog is not None or source_key is not None
        pending: tuple[str, str] | None = None
        task: asyncio.Task | None = None
        initial_published = False

        def owned() -> bool:
            return (session.live and registry.is_generation_current(source_call_id, generation)
                    and registry.resource_for(source_call_id, "relay") is relay
                    and registry.sip_client_for(destination_call_id) is client
                    and client.dialog is not None
                    and media_strategy_is_current(client, media_callback))

        async def forward() -> None:
            nonlocal pending
            while pending is not None and owned():
                name, uri = pending
                pending = None
                try:
                    if source_client is not None and source_dialog is not None:
                        current = source_client.dialog
                        if current is None:
                            return
                        def source_current():
                            return (owned() and source_client.dialog is current
                                and registry.sip_client_for(current.call_id) is source_client
                                and registry.resolve_session_id(current.call_id) == session.call_id)
                        await source_client.async_update_connected_identity(
                            name, uri, expected_dialog=current, is_current=source_current,
                        )
                    elif source_key is not None and endpoint is not None:
                        await endpoint.async_update_connected_identity(
                            source_call_id, name, uri, expected_key=source_key, is_current=owned,
                        )
                except (ConnectionError, OSError, ValueError) as error:
                    _LOGGER.debug("SIP bridge connected identity update failed: %s", error)

        def update(connected_party: str, connected_uri: str) -> None:
            nonlocal pending, task, source_key
            if not owned():
                return
            try:
                uri = str(sip.parse_sip_uri(connected_uri))
            except (TypeError, ValueError, sip.SipError):
                return
            name = connected_display_name(client)
            session.update_metadata(connected_party=connected_party, connected_uri=uri,
                                    connected_display_name=name)
            publish_bridge_projection(self.hass, session, event_type="state_changed",
                                      connected_party=connected_party, remote_uri=uri,
                                      last_sip_event="UPDATE")
            if source_client is None and source_key is None and endpoint is not None:
                source_key = endpoint.dialog_key(source_call_id)
            if source_dialog is None and source_key is None:
                return
            pending = name, uri
            if task is None or task.done():
                task = session.create_task(forward(), name=f"voip-bridge-identity-{destination_call_id}")

        def publish_initial() -> None:
            nonlocal initial_published
            if not initial_published and source_was_established and owned():
                initial_published = True
                uri = client.dialog.remote_uri
                update(connected_display_name(client) or sip.name_addr_identity(uri), uri)

        return update, publish_initial

    def prepare_pair(
        self, client, relay, *, source_call_id: str,
        source_client: SipCallClient | None = None,
        source_video_send_format: sdp.RtpVideoFormat | None = None,
        source_video_receive_format: sdp.RtpVideoFormat | None = None,
    ) -> MediaStrategy:
        """Use the same leg preparation, adding connected identity policy."""
        strategy = self.prepare_side(client, relay, source_call_id=source_call_id,
            side="right", opposite_video_send_format=source_video_send_format,
            opposite_video_receive_format=source_video_receive_format)
        identity, publish = self._prepare_connected_identity(
            client, relay, source_call_id=source_call_id,
            source_client=source_client, media_callback=strategy.prepare)
        return replace(strategy, on_identity=identity, publish_identity=publish)
