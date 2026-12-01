"""SIP in-dialog media renegotiation for active PBX calls.

Every accepted offer follows the same two-phase rule: validate and reserve
without touching live media, send the SIP answer, then commit only while the
original call generation and media owner are still current.  Rollback owns
every staged resource until commit.  This keeps a concurrent BYE or hangup
authoritative and preserves the previously negotiated media contract when a
re-INVITE fails.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import logging

from homeassistant.core import HomeAssistant

from .local_call_media import LocalCallMedia
from .endpoint_lifecycle import call_registry as _call_registry
from .media_offer_answer import (
    validate_bridged_video_reoffer,
    validate_direct_video_reoffer,
)
from .media_ports import (
    release_video_media_reservation as _release_video_media_reservation,
)
from .media_session_updates import (
    commit_audio_session_update,
    committed_video_format_state,
)
from .runtime_data import endpoint_directory, require_runtime_data
from .core.sdp import (
    RtpVideoFormat,
    build_answer_directional,
    constrained_media_direction,
    constrained_video_direction,
    first_offered_dtmf_format,
    offered_video_formats as sdp_video_formats,
    video_fmtp_parameters,
    remote_can_receive,
    remote_can_send,
)
from .sip_bridge import (
    invite_rtp_peer,
    invite_video_rtp_peer,
    negotiated_audio_rtp_peer,
    negotiated_video_rtp_peer,
)
from .sip_listener import SipInvite, SipInviteResult
from .sip_client import SipDialog
from .sip_rtp_bridge import discard_peer_reconfiguration
from .session_cleanup import async_wait_for_cleanup
from .call_events import fire_call_event as _fire_call_event
from .browser_phone_data import _ha_softphone_store


_LOGGER = logging.getLogger(__name__)


def _project_passthrough_receiver_framerate(
    invite: SipInvite, receiver: RtpVideoFormat
) -> SipInvite:
    """Advertise the downstream decoder budget only on this receive path."""

    answer = invite.answer_video_format
    receive = invite.recv_video_format
    if answer is None or receive is None:
        return invite
    # The downstream decoder alone limits this sender. A prior answer and
    # the offering camera's independent receive budget must not retain an
    # obsolete bound when that decoder raises or removes its current limit.
    limit = receiver.max_framerate
    if answer.max_framerate == receive.max_framerate == limit:
        return invite
    return replace(
        invite,
        video_answer_format=replace(answer, max_framerate=limit),
        local_video_format=replace(receive, max_framerate=limit),
    )



def _remote_offer_sdp(contract):
    return (contract.peer_offer_sdp or b"") if isinstance(contract, SipDialog) else contract.remote_sdp



def _bridge_answer_contract(candidate, *, audio_direction, video_direction, video_port,
                            video_answer=None):
    """Publish the same directional contract that the SIP answer advertises."""
    from .core.sdp import local_direction_for_remote
    values = {"local_audio_direction": audio_direction}
    if candidate.video_format is not None:
        peer_direction = local_direction_for_remote(video_direction)
        values.update(video_format=replace(candidate.video_format, direction=peer_direction),
            local_video_format=replace(candidate.recv_video_format, direction=peer_direction))
        if video_answer is not None:
            values["video_answer_format"] = video_answer
    if isinstance(candidate, SipDialog):
        values.update(local_video_rtp_port=video_port, local_video_direction=video_direction)
    return replace(candidate, **values)


def _relay_side(registry, call_id, wire_id, relay):
    """Resolve orientation from permanent ownership after any reparenting."""
    owner = registry.get_leg_media(call_id, wire_id)
    if owner is None or owner.audio is None:
        return None
    if owner.audio is getattr(relay, "left_media", None):
        return "left"
    if owner.audio is getattr(relay, "right_media", None):
        return "right"
    return None


async def _prepare_bridge_video_contract_change(
    hass: HomeAssistant,
    local_ip: str,
    previous: SipInvite | SipDialog,
    updated: SipInvite | SipDialog,
    relay,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> SipInviteResult:
    """Stage one video add, remove or direction change on both dialogs."""

    from .config import transport_config
    from .const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING
    from .sip_bridge import (
        prepare_pending_video_connection,
        configure_answered_invite_video_relay,
        dialog_rtp_peer as dialog_rtp_peer,
        dialog_video_rtp_peer as dialog_video_rtp_peer,
        invite_rtp_peer as invite_rtp_peer,
        video_bridge_offer_formats,
    )

    from .bridge_media_updates import prepare_source_video_update
    from .runtime_data import sip_endpoint_manager

    registry = _call_registry(hass)
    source_call_id = registry.resolve_session_id(updated.call_id)
    session = registry.get_session(source_call_id)
    source_side = _relay_side(registry, source_call_id, updated.call_id, relay)
    if session is None or source_side is None:
        return SipInviteResult(488, "Not Acceptable Here")
    destination_side = "right" if source_side == "left" else "left"
    source_audio = getattr(relay, f"{source_side}_media")
    destination_audio = getattr(relay, f"{destination_side}_media")
    destination_legs = [leg for leg in session.legs.values()
        if (owner := registry.get_leg_media(source_call_id, leg.leg_id)) is not None
        and owner.audio is destination_audio]
    if len(destination_legs) != 1:
        return SipInviteResult(488, "Not Acceptable Here")
    destination_leg = destination_legs[0]
    dest_call_id = destination_leg.leg_id
    client = registry.sip_client_for(dest_call_id)
    manager = sip_endpoint_manager(hass) if client is None else None
    def destination_current():
        return client.dialog if client is not None else manager.invite_for_call(dest_call_id) if manager else None
    destination_dialog = destination_current()
    cfg = transport_config(hass)
    current_video_relay = getattr(relay, "video_relay", None)
    adding_video = current_video_relay is None and updated.video_format is not None
    removing_video = current_video_relay is not None and updated.video_format is None
    retaining_video = current_video_relay is not None and updated.video_format is not None
    if (
        destination_dialog is None
        or registry.resource_for(source_call_id, "relay") is not relay
        or (
            adding_video
            and not bool(cfg.get(CONF_SIP_VIDEO, False))
        )
    ):
        return SipInviteResult(488, "Not Acceptable Here")
    call_generation = session.generation
    enable_transcoding = bool(cfg.get(CONF_VIDEO_TRANSCODING, False))
    staged_video_relay = None
    if adding_video:
        if current_video_relay is not None:
            return SipInviteResult(488, "Not Acceptable Here")
        try:
            staged_video_relay = prepare_pending_video_connection(
                hass,
                updated,
                remote_host=(destination_dialog.remote_host if isinstance(destination_dialog, SipDialog) else destination_dialog.source_host),
                destination_leg_id=dest_call_id, source_leg_id=updated.call_id,
                call_id=source_call_id, source_side=source_side,
            )
        except (OSError, RuntimeError, ValueError) as err:
            _LOGGER.warning(
                "SIP bridge video re-INVITE could not reserve media call_id=%s: %s",
                updated.call_id,
                err,
            )
            return SipInviteResult(488, "Not Acceptable Here")
        offered_video_formats = video_bridge_offer_formats(
            opposite_video_send_format or updated.video_format,
            source_receive=opposite_video_receive_format,
            enable_transcoding=enable_transcoding,
        )
        destination_video_port = int(getattr(staged_video_relay, f"{destination_side}_port"))
        destination_video_direction = updated.video_format.direction
    elif removing_video or retaining_video:
        if current_video_relay is None:
            return SipInviteResult(488, "Not Acceptable Here")
        # Direction changes retain the active leg's codec, including a codec
        # introduced by a remote re-INVITE after the initial offer.
        offered_video_formats = tuple(dict.fromkeys(
            item for item in (
                getattr(destination_dialog, "recv_video_format", None),
                getattr(destination_dialog, "video_format", None),
            ) if item is not None
        ))
        # Re-offer our own SDP parameters, not the remote encoder's SPS/PPS
        # carried by the receive-stream contract.
        local_sdp = getattr(destination_dialog, "local_sdp_body", "")
        if local_sdp and offered_video_formats:
            receive_format = offered_video_formats[0]
            local_formats = tuple(
                item for item in sdp_video_formats(local_sdp)
                if item.payload_type == receive_format.payload_type
                and item.encoding == receive_format.encoding
            )
            if local_formats and receive_format.encoding == "H264":
                offered_video_formats = (replace(
                    receive_format,
                    sprop_parameter_sets=local_formats[0].sprop_parameter_sets,
                    fmtp=";".join(
                        f"{key}={value}" if value else key
                        for key, value in video_fmtp_parameters(receive_format).items()
                        if key != "sprop-parameter-sets"
                    ),
                ),)
        if not offered_video_formats:
            offered_video_formats = tuple(getattr(client, "video_formats", ()))
        if not offered_video_formats:
            return SipInviteResult(488, "Not Acceptable Here")
        destination_video_port = (
            int(getattr(current_video_relay, f"{destination_side}_port")) if retaining_video else 0
        )
        destination_video_direction = (
            (
                "inactive"
                if updated.remote_video_connection_held
                else updated.video_format.direction
            )
            if retaining_video
            else "inactive"
        )
    else:
        return SipInviteResult(488, "Not Acceptable Here")

    candidate = None
    destination_update = None
    answer_media_endpoints = None
    result_transferred = False
    commit_left = commit_right = None
    commit_video_generation = rollback_video_generation = None
    video_connection = None
    previous_source_contract = source_audio.contract
    previous_holds = relay.video_holds

    async def apply_restored_contract(compensation):
        """Publish the actual compensation answer on both permanent legs."""
        restored = compensation.candidate
        from .bridge_media_updates import prepare_owned_video_generation
        from .video_media_leg import video_leg

        async with relay.media_reconfiguration_guard():
            if (not registry.is_generation_current(source_call_id, call_generation)
                    or registry.resource_for(source_call_id, "relay") is not relay
                    or not compensation.is_current(compensation.previous)):
                return
            if validate_owner is not None and validate_owner() is False:
                return
            left_update = (source_audio.prepare_media_update(previous_source_contract)
                if commit_left is not None and commit_left.applied
                and source_audio.contract is commit_left.contract else None)
            right_update = destination_audio.prepare_media_update(restored)
            def publish():
                compensation.validate()
                if left_update is not None:
                    left_update.validate()
                right_update.validate()
                if not compensation.commit():
                    raise RuntimeError("The compensating SIP dialog changed")
                if left_update is not None:
                    left_update.commit(notify=False)
                right_update.commit(notify=False)
                relay.video_relay = current_video_relay
                relay.video_holds = previous_holds
            def finish_audio():
                if left_update is not None:
                    left_update.finish()
                right_update.finish()
            undo_generation = None
            try:
                if current_video_relay is not None:
                    if previous.video_format is None or restored.video_format is None:
                        raise RuntimeError("The restored peer did not accept the previous video route")
                    source_peer, destination_peer = negotiated_video_rtp_peer(previous), negotiated_video_rtp_peer(restored)
                    left_peer, right_peer = ((source_peer, destination_peer) if source_side == "left" else (destination_peer, source_peer))
                    undos = []
                    try:
                        for side, peer in (("left", left_peer), ("right", right_peer)):
                            _, undo = current_video_relay.stage_peer_reconfiguration(side, peer)
                            undos.append(undo)
                        publish_generation, undo_generation = await prepare_owned_video_generation(
                            registry, session, current_video_relay, left=left_peer, right=right_peer,
                            before_commit=publish, after_commit=finish_audio)
                        await publish_generation()
                    except BaseException:
                        for undo in reversed(undos):
                            undo()
                        raise
                else:
                    publish()
                    if staged_video_relay is not None:
                        video_leg(getattr(staged_video_relay, f"{source_side}_stream")).accept(
                            negotiated_video_rtp_peer(previous) if previous.video_format is not None else None)
                        video_leg(getattr(staged_video_relay, f"{destination_side}_stream")).accept(
                            negotiated_video_rtp_peer(restored) if restored.video_format is not None else None)
                    finish_audio()
            except BaseException:
                if undo_generation is not None:
                    await undo_generation()
                raise
            finally:
                if left_update is not None:
                    left_update.discard()
                right_update.discard()
    try:
        destination_update = await prepare_source_video_update(hass, dest_call_id,
            source_client=client,
            local_video_rtp_port=destination_video_port,
            video_formats=offered_video_formats,
            video_direction=destination_video_direction,
            **({"media_sockets": staged_video_relay.pending_media_sockets(destination_side)}
               if staged_video_relay is not None and client is not None and getattr(client, "media_endpoints", None) else {}),
        )
        if destination_update is None:
            return SipInviteResult(488, "Not Acceptable Here")
        destination_update.validate()
        candidate = destination_update.candidate
        destination_dialog = destination_update.previous
        answer_video_format = None
        answer_video_direction = "inactive"
        if adding_video:
            video_answer = configure_answered_invite_video_relay(
                updated,
                candidate,
                staged_video_relay,
                hass=hass,
                enable_transcoding=enable_transcoding, source_side=source_side,
            )
            if video_answer is None:
                return SipInviteResult(488, "Not Acceptable Here")
            answer_video_format = video_answer.video_format
            answer_video_direction = video_answer.direction
        elif retaining_video:
            if candidate.video_format is None:
                return SipInviteResult(488, "Not Acceptable Here")
            candidate_video_peer = negotiated_video_rtp_peer(candidate)
            video_offer = validate_bridged_video_reoffer(
                previous.video_format,
                updated.video_format,
                updated.recv_video_format,
                peer_send=candidate_video_peer.send_format,
                peer_recv=candidate_video_peer.recv_format,
                peer_direction=candidate_video_peer.video_format,
                peer_held=candidate_video_peer.connection_held,
                updated_held=updated.remote_video_connection_held,
                caller_to_peer_transcoding=current_video_relay.transcodes_from(source_side),
                peer_to_caller_transcoding=current_video_relay.transcodes_from(destination_side),
            )
            if not video_offer.accepted:
                return SipInviteResult(488, "Not Acceptable Here")
            if not current_video_relay.transcodes_from(source_side):
                updated = _project_passthrough_receiver_framerate(
                    updated, candidate_video_peer.send_format
                )
            answer_video_format = updated.answer_video_format
            answer_video_direction = constrained_video_direction(
                updated.video_format.direction,
                allow_send=(
                    remote_can_send(candidate.video_format)
                    and not updated.remote_video_connection_held
                ),
                allow_receive=remote_can_receive(
                    candidate.video_format,
                    connection_held=candidate.remote_video_connection_held,
                ),
            )
        next_right = negotiated_audio_rtp_peer(candidate)
        audio_direction = constrained_media_direction(updated.remote_audio_direction,
            allow_send=next_right.can_send and not updated.remote_audio_connection_held,
            allow_receive=next_right.can_receive)
        source_video_port = (int(getattr(staged_video_relay, f"{source_side}_port")) if adding_video
            else int(getattr(current_video_relay, f"{source_side}_port")) if retaining_video else 0)
        updated = _bridge_answer_contract(updated, audio_direction=audio_direction,
            video_direction=answer_video_direction, video_port=source_video_port,
            video_answer=answer_video_format)
        if adding_video:
            from .video_media_leg import video_leg
            source_stream = getattr(staged_video_relay, f"{source_side}_stream")
            setattr(staged_video_relay, source_side,
                video_leg(source_stream).retained_peer(negotiated_video_rtp_peer(updated)))
            source_client = registry.sip_client_for(updated.call_id)
            if source_client is not None and source_client.media_endpoints:
                if source_client.discover_media_sockets is None:
                    raise ValueError("New video stream has no media discovery owner")
                pending = staged_video_relay.pending_media_sockets(source_side)
                async with asyncio.timeout(3):
                    discovered = await source_client.discover_media_sockets(pending)
                if (discovered.keys() != pending.keys() or any(
                        discovered[kind].local_port != sock.getsockname()[1]
                        for kind, sock in pending.items())):
                    raise ValueError("Video discovery did not bind the permanent sockets")
                answer_media_endpoints = {**source_client.media_endpoints, **discovered}
            await staged_video_relay.prepare()
        next_left = negotiated_audio_rtp_peer(updated)
        previous_left = getattr(relay, source_side)
        previous_right = getattr(relay, destination_side)
        commit_left = source_audio.prepare_media_update(updated)
        commit_right = destination_audio.prepare_media_update(candidate)
        answer = build_answer_directional(
            local_ip,
            local_ip,
            source_audio.local_port,
            next_left.outbound_rtp_format,
            next_left.inbound_rtp_format,
            recv_formats=next_left.inbound_rtp_formats, send_formats=next_left.outbound_rtp_formats,
            audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=_remote_offer_sdp(updated), dtmf_direction=getattr(updated, "dtmf_direction", None),
            audio_direction=constrained_media_direction(
                updated.remote_audio_direction,
                allow_send=(
                    next_right.can_send
                    and not updated.remote_audio_connection_held
                ),
                allow_receive=next_right.can_receive,
            ),
            video_port=(
                int(getattr(staged_video_relay, f"{source_side}_port"))
                if adding_video
                else int(getattr(current_video_relay, f"{source_side}_port"))
                if retaining_video
                else 0
            ),
            video_format=answer_video_format,
            video_direction=answer_video_direction,
        )
        committed = False
        rolled_back = False
        finalized = False
        previous_video_left = (
            current_video_relay.left if retaining_video else None
        )
        previous_video_right = (
            current_video_relay.right if retaining_video else None
        )
        def require_current():
            if validate_owner is not None and validate_owner() is False:
                raise RuntimeError("The source media ownership changed")
            current = {
                "session generation": registry.is_generation_current(source_call_id, call_generation),
                "relay": registry.resource_for(source_call_id, "relay") is relay,
                "destination leg": session.legs.get(dest_call_id) is destination_leg,
                "destination dialog": destination_current() is destination_dialog,
                "source audio": getattr(relay, source_side) is previous_left,
                "destination audio": getattr(relay, destination_side) is previous_right,
                "video connection": relay.video_relay is current_video_relay,
                "video peers": not retaining_video or (current_video_relay.left is previous_video_left
                    and current_video_relay.right is previous_video_right),
            }
            if not all(current.values()):
                raise RuntimeError("SIP bridge media owner changed before commit: "
                    + ", ".join(name for name, valid in current.items() if not valid))

        def validate():
            require_current()
            commit_left.validate()
            commit_right.validate()
            if video_connection is not None:
                video_connection.validate()
            if commit_video_generation is not None:
                commit_video_generation.validate()
            destination_update.validate()

        def commit_contracts():
            nonlocal committed
            validate()
            if not destination_update.commit():
                raise RuntimeError("SIP destination re-INVITE owner changed")
            commit_left.commit(notify=False)
            commit_right.commit(notify=False)
            if video_connection is not None:
                video_connection.commit(flush=False)
            if adding_video:
                staged_video_relay.activate()
                relay.attach_video_relay(staged_video_relay)
                relay.video_holds = ()
            elif removing_video:
                from .video_media_leg import video_leg
                for stream in (current_video_relay.left_stream, current_video_relay.right_stream):
                    video_leg(stream).accept(None)
                relay.video_relay = None
            committed = True

        def finish_contracts():
            commit_left.finish()
            commit_right.finish()
            if video_connection is not None:
                video_connection.flush()

        if adding_video:
            from .media_leg import MediaConnection
            video_connection = MediaConnection(*staged_video_relay.prepared_attachments)
        elif removing_video:
            from .media_leg import MediaConnection
            video_connection = MediaConnection(*(stream.prepare_disconnect(relay)
                for stream in (current_video_relay.left_stream, current_video_relay.right_stream)))
        elif retaining_video:
            from .bridge_media_updates import prepare_owned_video_generation
            source_video, destination_video = negotiated_video_rtp_peer(updated), negotiated_video_rtp_peer(candidate)
            left_video, right_video = ((source_video, destination_video) if source_side == "left" else (destination_video, source_video))
            undos = []
            try:
                for side, peer in (("left", left_video), ("right", right_video)):
                    _, undo = current_video_relay.stage_peer_reconfiguration(side, peer)
                    undos.append(undo)
                commit_video_generation, rollback_video_generation = await prepare_owned_video_generation(
                    registry, session, current_video_relay, left=left_video, right=right_video,
                    compensate_committed=True, before_commit=commit_contracts,
                    after_commit=finish_contracts)
            except BaseException:
                for undo in reversed(undos):
                    undo()
                raise

        async def commit() -> None:
            async with relay.media_reconfiguration_guard():
                require_current()
                if commit_video_generation is not None:
                    await commit_video_generation()
                else:
                    commit_contracts()
                    finish_contracts()

        async def finalize() -> None:
            nonlocal finalized
            if finalized or rolled_back:
                return
            finalized = True
            if removing_video and current_video_relay is not None:
                await current_video_relay.stop()
            if adding_video:
                await asyncio.gather(*(hold.stop() for hold in previous_holds))

        async def rollback() -> None:
            nonlocal rolled_back
            discard_peer_reconfiguration(commit_left)
            discard_peer_reconfiguration(commit_right)
            if rolled_back or finalized:
                return
            rolled_back = True
            try:
                if committed and (destination_current() is not candidate
                        or source_audio.contract is not commit_left.contract
                        or destination_audio.contract is not commit_right.contract):
                    # A later accepted dialog owns the live connection. The
                    # old transaction may not restore even its exact tokens.
                    return
                if video_connection is not None:
                    video_connection.rollback()
                if rollback_video_generation is not None:
                    await rollback_video_generation()
                if (registry.is_generation_current(source_call_id, call_generation)
                        and registry.resource_for(source_call_id, "relay") is relay):
                    restored = await destination_update.compensate(destination_current())
                    if restored is None:
                        if destination_current() is not candidate and destination_current() is not destination_dialog:
                            return
                        from .endpoint_session import TerminationIntent
                        registry.request_termination(source_call_id,
                            TerminationIntent("media_contract_restore_failed"), generation=call_generation)
                        raise RuntimeError("SIP destination could not compensate its accepted media contract")
                    await apply_restored_contract(restored)
                else:
                    destination_update.abort()
            finally:
                # A superseding update may retain published video. Its relay
                # owner remains responsible for releasing that resource.
                if staged_video_relay is not None and relay.video_relay is not staged_video_relay:
                    await staged_video_relay.stop()

        result = SipInviteResult(
            200,
            "OK",
            answer_sdp=answer, media_contract=updated,
            answer_media_endpoints=answer_media_endpoints,
            commit=commit,
            rollback=rollback,
            finalize=finalize,
            validate=validate,
        )
        result_transferred = True
        return result
    except (OSError, RuntimeError, TypeError, ValueError):
        return SipInviteResult(488, "Not Acceptable Here")
    finally:
        if not result_transferred:
            discard_peer_reconfiguration(commit_left)
            discard_peer_reconfiguration(commit_right)
            try:
                if rollback_video_generation is not None:
                    await rollback_video_generation()
                if candidate is not None:
                    if registry.is_generation_current(source_call_id, call_generation):
                        restored = await destination_update.compensate(destination_current())
                        if restored is not None:
                            await apply_restored_contract(restored)
                    else:
                        destination_update.abort()
            finally:
                if staged_video_relay is not None:
                    cleanup = asyncio.create_task(staged_video_relay.stop(), name=f"voip-video-reinvite-rollback-{updated.call_id}")
                    await async_wait_for_cleanup(cleanup)


async def async_prepare_media_update(
    hass: HomeAssistant,
    local_ip: str,
    previous: SipInvite,
    updated: SipInvite,
    method: str,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> SipInviteResult:
    from .media_signaling import prepare_incoming_media_update
    return await prepare_incoming_media_update(hass, local_ip, previous, updated, method)


async def _prepare_route_media_update(
    hass: HomeAssistant,
    local_ip: str,
    previous: SipInvite,
    updated: SipInvite,
    method: str,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> SipInviteResult:
    """Validate and stage one in-dialog offer without mutating live media."""

    registry = _call_registry(hass)
    descriptor = registry.resource_for(registry.resolve_session_id(updated.call_id), "softphone_media")
    gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
    if gateway is None:
        # An answer to our own offer is already authoritative. Apply that leg
        # directly; connected-offer policy must not send another peer offer.
        from .sip_rtp_bridge import SipRtpRelay
        if method == "LOCAL_OFFER" and isinstance(registry.resource_for(updated.call_id, "relay"), SipRtpRelay):
            from .media_leg_updates import prepare_accepted_leg_update
            prepared = await prepare_accepted_leg_update(hass, updated.call_id, previous, updated)
            return SipInviteResult(200, "OK", media_contract=updated,
                commit=prepared.commit, rollback=prepared.rollback,
                on_committed=prepared.on_committed, validate=prepared.validate)
        result = await _async_prepare_media_update(hass, local_ip, previous, updated, method,
            validate_owner=validate_owner, opposite_video_send_format=opposite_video_send_format,
            opposite_video_receive_format=opposite_video_receive_format)
        relay = registry.resource_for(registry.resolve_session_id(updated.call_id), "relay")
        if (result.status == 488 and method != "LOCAL_OFFER" and isinstance(relay, SipRtpRelay)
                and (previous.video_format is not None or updated.video_format is not None)):
            from .media_leg_updates import prepare_connected_audio_only_offer
            prepared = await prepare_connected_audio_only_offer(hass, updated.call_id,
                relay, previous, updated, validate_owner=validate_owner)
            accepted = prepared.media_contract
            owner = registry.get_leg_media(registry.resolve_session_id(updated.call_id), updated.call_id)
            try:
                answer = build_answer_directional(local_ip, local_ip, owner.audio.local_port,
                    accepted.send_format, accepted.recv_format,
                    recv_formats=accepted.recv_formats, send_formats=accepted.send_formats,
                    audio_rtcp=accepted.audio_rtcp_min_interval > 0,
                    remote_sdp=_remote_offer_sdp(accepted), dtmf_direction=accepted.dtmf_direction,
                    audio_direction=accepted.local_audio_direction, video_port=0,
                    video_format=updated.answer_video_format, video_direction="inactive")
            except BaseException:
                await async_wait_for_cleanup(asyncio.create_task(prepared.rollback(),
                    name="voip-declined-video-answer-discard"))
                raise
            return SipInviteResult(200, "OK", answer_sdp=answer, media_contract=accepted,
                commit=prepared.commit, rollback=prepared.rollback,
                on_committed=prepared.on_committed, validate=prepared.validate)
        return result
    from .sip_client import SipMediaUpdatePending
    async def prepare_gateway():
        prepared = await gateway.prepare_remote_source_update(previous, updated)
        if prepared is None:
            return SipInviteResult(488, "Not Acceptable Here")
        admitted = prepared.media_contract
        peer = invite_rtp_peer(admitted)
        audio_direction = constrained_media_direction(admitted.remote_audio_direction,
            allow_send=not admitted.remote_audio_connection_held, allow_receive=True)
        video_direction = (constrained_video_direction(admitted.video_format.direction,
            allow_send=bool(descriptor["camera_send_authorized"]),
            allow_receive=bool(descriptor["video_receive_allowed"]))
            if admitted.video_format is not None else "inactive")
        try:
            answer = build_answer_directional(local_ip, local_ip, gateway.relay.audio_leg.local_port,
                peer.outbound_rtp_format, peer.inbound_rtp_format,
                recv_formats=peer.inbound_rtp_formats, send_formats=peer.outbound_rtp_formats,
                audio_rtcp=admitted.audio_rtcp_min_interval > 0, remote_sdp=admitted.remote_sdp,
                dtmf_direction=admitted.dtmf_direction, audio_direction=audio_direction,
                video_port=prepared.answer_video_rtp_port or 0,
                video_format=admitted.answer_video_format if prepared.answer_video_rtp_port else None,
                video_direction=video_direction)
        except BaseException:
            if prepared.rollback is not None:
                await async_wait_for_cleanup(asyncio.create_task(prepared.rollback(), name="voip-gateway-answer-rollback"))
            raise
        return SipInviteResult(200, "OK", answer_sdp=answer, media_contract=admitted,
            commit=prepared.commit, rollback=prepared.rollback, on_committed=prepared.on_committed,
            validate=prepared.validate)
    try:
        return (await gateway.prepare_remote_update(prepare_gateway)) or SipInviteResult(488, "Not Acceptable Here")
    except SipMediaUpdatePending:
        return SipInviteResult(491, "Request Pending")


async def _async_prepare_media_update(
    hass: HomeAssistant,
    local_ip: str,
    previous: SipInvite,
    updated: SipInvite,
    method: str,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> SipInviteResult:
    """Validate and stage one in-dialog offer without mutating live media."""

    registry = _call_registry(hass)
    wire_call_id = updated.call_id
    if wire_call_id != previous.call_id:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    call_id = registry.resolve_session_id(wire_call_id)
    side = _relay_side(registry, call_id, wire_call_id, registry.resource_for(call_id, "relay"))
    opposite = "left" if side == "right" else "right"

    preanswered = registry.resource_for(call_id, "preanswered")
    current_media = registry.resource_for(call_id, "relay")
    descriptor = registry.resource_for(call_id, "softphone_media")
    if isinstance(preanswered, dict) and current_media is None and descriptor is None:
        # The trunk dialog is already established while DTMF and the
        # bounded automation decision select its destination.  It still
        # owns real RTP/video reservations even though no browser or relay
        # has won yet, so in-dialog offers must update this pending media
        # contract instead of being rejected as ownerless.
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        if session is None:
            return SipInviteResult(481, "Call/Transaction Does Not Exist")
        call_generation = session.generation
        preparation_owner = session.owner
        previous_video = previous.video_format
        updated_video = updated.video_format
        video_offer = validate_direct_video_reoffer(
            previous_video,
            previous.recv_video_format,
            updated_video,
            updated.recv_video_format,
        )
        if not video_offer.accepted:
            return SipInviteResult(488, "Not Acceptable Here")
        local_rtp_port = int(preanswered.get("local_rtp_port") or 0)
        if not local_rtp_port:
            return SipInviteResult(488, "Not Acceptable Here")
        from .sip_bridge import acquire_leg_audio
        try:
            audio_leg = acquire_leg_audio(hass, previous, local_rtp_port,
                call_id=call_id, leg_id=wire_call_id,
                reservation=preanswered.get("rtp_reservation"),
                sender=preanswered.get("audio_rtp_source"))
        except (RuntimeError, ValueError):
            return SipInviteResult(488, "Not Acceptable Here")
        local_rtp_port = audio_leg.local_port
        local_video_rtp_port = int(
            preanswered.get("local_video_rtp_port") or 0
        )
        from .sip_bridge import acquire_leg_video
        staged_video_stream = None
        existing_video_stream = None
        if local_video_rtp_port:
            existing_video_stream = acquire_leg_video(hass, call_id, wire_call_id)
        if updated_video is not None and not local_video_rtp_port:
            try:
                staged_video_stream = acquire_leg_video(hass, call_id, wire_call_id)
                local_video_rtp_port = staged_video_stream.local_port
            except (OSError, RuntimeError) as err:
                _LOGGER.warning(
                    "SIP pre-answer video re-INVITE could not allocate RTP "
                    "call_id=%s: %s",
                    call_id,
                    err,
                )
                return SipInviteResult(488, "Not Acceptable Here")
        video_direction = (
            constrained_video_direction(
                updated_video.direction,
                allow_send=not updated.remote_video_connection_held,
            )
            if updated_video is not None and local_video_rtp_port
            else "inactive"
        )
        answer = build_answer_directional(
            local_ip,
            local_ip,
            local_rtp_port,
            updated.send_format,
            updated.recv_format,
            recv_formats=updated.recv_formats, send_formats=updated.send_formats,
            audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=updated.remote_sdp, dtmf_direction=getattr(updated, "dtmf_direction", None),
            video_port=local_video_rtp_port,
            video_format=updated.answer_video_format,
            video_direction=video_direction,
        )

        prepared_owner = registry.get_leg_media(call_id, wire_call_id)
        prepared_video_stream = (staged_video_stream or existing_video_stream
            or (prepared_owner.video if prepared_owner is not None else None))
        accepted_update = None
        committed = False

        def _validate_preanswered_owner():
            if not registry.is_generation_current(call_id, call_generation):
                raise RuntimeError(
                    "SIP pre-answer media update belongs to a terminated call"
                )
            current = registry.resource_for(call_id, "preanswered")
            if (current is not preanswered or session.owner != preparation_owner
                    or registry.resource_for(call_id, "relay") is not None
                    or registry.resource_for(call_id, "softphone_media") is not None):
                raise RuntimeError("SIP pre-answer media owner changed")
            if (registry.get_leg_media(call_id, wire_call_id) is not prepared_owner
                    or prepared_owner is None or prepared_owner.audio is not audio_leg
                    or prepared_owner.video is not prepared_video_stream):
                raise RuntimeError("SIP pre-answer media leg changed")
            audio_leg.stream.validate_binding(require_bound=True)
            if prepared_video_stream is not None:
                prepared_video_stream.validate_binding(require_bound=True)

        async def _rollback_preanswered_update() -> None:
            if accepted_update is not None:
                await accepted_update.rollback()
            if staged_video_stream is not None and not committed:
                from .media_connections import _discard_unused_local_streams
                await _discard_unused_local_streams(registry, call_id,
                    ((wire_call_id, prepared_owner, "video", staged_video_stream),))

        from .media_leg_updates import prepare_accepted_leg_update
        try:
            accepted_update = await prepare_accepted_leg_update(hass, call_id,
                previous, updated, validate_owner=_validate_preanswered_owner)
        except (RuntimeError, ValueError, OSError):
            await _rollback_preanswered_update()
            return SipInviteResult(488, "Not Acceptable Here")
        except BaseException:
            await _rollback_preanswered_update()
            raise

        async def _commit_preanswered_update() -> None:
            nonlocal committed
            await accepted_update.commit()
            # The common preparation publishes audio/video together. No await
            # separates that commit from this descriptor's accepted revision.
            committed = True
            preanswered["audio_leg"] = audio_leg
            preanswered["local_rtp_port"] = audio_leg.local_port
            if prepared_video_stream is not None:
                preanswered["video_stream"] = prepared_video_stream
                preanswered["video_rtp_socket"] = prepared_video_stream.rtp_socket
                preanswered["video_rtcp_socket"] = prepared_video_stream.rtcp_socket
                preanswered["local_video_rtp_port"] = prepared_video_stream.local_port
            preanswered["video_direction"] = video_direction
            preanswered["invite"] = updated
            registry.set_pending_invite(call_id, updated)

        return SipInviteResult(
            200,
            "OK",
            answer_sdp=answer, media_contract=updated,
            commit=_commit_preanswered_update,
            rollback=_rollback_preanswered_update,
            validate=accepted_update.validate,
        )

    if registry.resource_for(call_id, "conference_membership") is not None:
        from .media_leg_updates import prepare_application_leg_update
        session = registry.get_session(call_id)
        owner = registry.get_leg_media(call_id, wire_call_id)
        membership = registry.resource_for(call_id, "conference_membership")
        if session is None or owner is None or owner.audio is None:
            return SipInviteResult(481, "Call/Transaction Does Not Exist")
        token = session.token

        def validate():
            if (registry.get_session(token.call_id, generation=token.generation) is not session
                    or not session.live or registry.get_leg_media(call_id, wire_call_id) is not owner
                    or registry.resource_for(call_id, "conference_membership") is not membership):
                raise RuntimeError("The conference signaling leg ended during offer preparation")

        prepared = None
        try:
            prepared = await prepare_application_leg_update(hass, call_id, previous, updated,
                local_offer=method == "LOCAL_OFFER", validate_owner=validate)
            accepted = prepared.media_contract
            answer = build_answer_directional(local_ip, local_ip, owner.audio.local_port,
                accepted.send_format, accepted.recv_format,
                recv_formats=accepted.recv_formats, send_formats=accepted.send_formats,
                audio_rtcp=accepted.audio_rtcp_min_interval > 0,
                remote_sdp=accepted.remote_sdp, dtmf_direction=accepted.dtmf_direction,
                audio_direction=accepted.local_audio_direction,
                video_port=prepared.answer_video_rtp_port or 0,
                video_format=accepted.answer_video_format or updated.answer_video_format,
                video_direction="inactive")
        except BaseException as error:
            if prepared is not None:
                await async_wait_for_cleanup(asyncio.create_task(prepared.rollback(), name="voip-conference-offer-discard"))
            if isinstance(error, (RuntimeError, TypeError, ValueError)):
                return SipInviteResult(488, "Not Acceptable Here")
            raise
        return SipInviteResult(200, "OK", answer_sdp=answer, media_contract=accepted,
            commit=prepared.commit, rollback=prepared.rollback, on_committed=prepared.on_committed,
            validate=prepared.validate)

    media = registry.resource_for(call_id, "softphone_media")
    if isinstance(media, dict) and media.get("invite") is not None:
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        if session is None:
            return SipInviteResult(481, "Call/Transaction Does Not Exist")
        call_generation = session.generation
        media_endpoint_id = str(
            media.get("endpoint_id")
            or (
                (session.metadata if session is not None else {}).get(
                    "endpoint_id"
                )
            )
        ).strip()
        if not media_endpoint_id:
            return SipInviteResult(481, "Call/Transaction Does Not Exist")
        media_endpoint = endpoint_directory(hass).get(media_endpoint_id)
        media_device_id = str(getattr(media_endpoint, "device_id", ""))
        local_rtp_port = int(media.get("local_rtp_port") or 0)
        if not local_rtp_port:
            return SipInviteResult(488, "Not Acceptable Here")
        browser_media = require_runtime_data(hass).media
        audio_session = browser_media.sessions_for("audio").get((call_id, media_endpoint_id))
        previous_video = previous.video_format
        updated_video = updated.video_format
        video_session = browser_media.sessions_for("video").get((call_id, media_endpoint_id))
        from .sip_bridge import acquire_leg_video
        new_video_stream = None
        if media.get("local_video_rtp_port"):
            media["video_stream"] = acquire_leg_video(hass, call_id, call_id)
        video_offer = validate_direct_video_reoffer(
            previous_video,
            previous.recv_video_format,
            updated_video,
            updated.recv_video_format,
        )
        if not video_offer.accepted:
            # A direction change can activate a media path which had no
            # live codec contract in the previous offer.  A common SIP
            # camera flow starts with ``recvonly`` and later sends a
            # sendrecv re-INVITE when the user enables their camera.  Do
            # not compare the previously *inactive* receive candidate
            # with the newly active receive format: RFC 3264 permits that
            # path to be negotiated by the new offer.
            previous_remote_direction = (
                str(previous_video.direction) if previous_video else "none"
            )
            updated_remote_direction = (
                str(updated_video.direction) if updated_video else "none"
            )
            _LOGGER.info(
                "SIP video re-INVITE rejected call_id=%s reason=%s "
                "old_direction=%s new_direction=%s old_tx=%s new_tx=%s "
                "old_rx=%s new_rx=%s",
                call_id,
                video_offer.reason,
                previous_remote_direction,
                updated_remote_direction,
                previous_video.wire_token() if previous_video else "none",
                updated_video.wire_token() if updated_video else "none",
                previous.recv_video_format.wire_token()
                if previous.recv_video_format is not None
                else "none",
                updated.recv_video_format.wire_token()
                if updated.recv_video_format is not None
                else "none",
            )
            return SipInviteResult(488, "Not Acceptable Here")
        local_video_rtp_port = int(media.get("local_video_rtp_port") or 0)
        if (
            previous_video is None
            and updated_video is not None
            and not local_video_rtp_port
        ):
            try:
                new_video_stream = acquire_leg_video(hass, call_id, call_id)
                local_video_rtp_port = new_video_stream.local_port
            except (OSError, RuntimeError) as err:
                _LOGGER.warning(
                    "SIP video re-INVITE could not allocate RTP call_id=%s: %s",
                    call_id,
                    err,
                )
                return SipInviteResult(488, "Not Acceptable Here")
        # Per-call camera consent is immutable across hold/resume.  The
        # current negotiated direction may temporarily be recvonly and
        # must not erase the user's original authorization to send when
        # the peer resumes with sendrecv/recvonly.
        allow_video_send = bool(media.get("camera_send_authorized", False))
        video_direction = (
            constrained_video_direction(
                updated_video.direction,
                allow_send=(
                    allow_video_send and not updated.remote_video_connection_held
                ),
            )
            if updated_video is not None and local_video_rtp_port
            else "inactive"
        )

        def _release_staged_video() -> None:
            # Only the leg's terminal cleanup releases this stable allocation.
            pass

        try:
            answer = build_answer_directional(
                local_ip,
                local_ip,
                local_rtp_port,
                updated.send_format,
                updated.recv_format,
                recv_formats=updated.recv_formats, send_formats=updated.send_formats,
                audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=updated.remote_sdp, dtmf_direction=getattr(updated, "dtmf_direction", None),
                video_port=local_video_rtp_port,
                video_format=updated.answer_video_format,
                video_direction=video_direction,
            )
        except Exception:
            _release_staged_video()
            raise

        from .sip_bridge import acquire_leg_audio
        audio_leg = media.get("audio_leg") or acquire_leg_audio(hass, previous, local_rtp_port,
            call_id=call_id, reservation=media.get("rtp_reservation"))
        media["audio_leg"] = audio_leg
        try:
            audio_update = audio_leg.prepare_media_update(updated)
        except (ValueError, RuntimeError):
            _release_staged_video()
            return SipInviteResult(488, "Not Acceptable Here")
        video_update = None
        try:
            if video_session is not None and not video_session.removed:
                from .video_receive_generation import prepare_video_session_update
                video_update = await prepare_video_session_update(video_session, updated,
                    local_direction=video_direction)
        except BaseException:
            audio_update.discard()
            _release_staged_video()
            raise

        def _validate_softphone_update():
            if not registry.is_generation_current(call_id, call_generation):
                raise RuntimeError(
                    "SIP softphone media update belongs to a terminated call"
                )
            if registry.resource_for(call_id, "softphone_media") is not media:
                raise RuntimeError("The browser media connection changed during offer preparation")
            audio_update.validate()
            if video_update is not None:
                video_update.validate()

        async def _commit_softphone_update() -> None:
            _validate_softphone_update()
            audio_update.commit(notify=False)
            if new_video_stream is not None:
                media["local_video_rtp_port"] = local_video_rtp_port
                media["video_stream"] = new_video_stream
                media["video_rtp_socket"] = new_video_stream.rtp_socket
                media["video_rtcp_socket"] = new_video_stream.rtcp_socket
            media["invite"] = updated
            media["video_direction"] = video_direction
            if audio_session is not None:
                dtmf_format = first_offered_dtmf_format(updated.remote_sdp)
                commit_audio_session_update(
                    audio_session,
                    updated,
                    dtmf_payload_type=(
                        dtmf_format.payload_type if dtmf_format is not None else None
                    ),
                    dtmf_events=(
                        dtmf_format.events if dtmf_format is not None else frozenset()
                    ),
                )
            if video_update is not None:
                registry.clear_video_parameter_sets(call_id)
                video_update.commit()
            else:
                media_owner = registry.get_leg_media(call_id, previous.call_id)
                if media_owner is not None and media_owner.video is not None:
                    from .video_media_leg import video_leg
                    video_leg(media_owner.video).accept(invite_video_rtp_peer(updated)
                        if updated_video is not None else None)
            audio_update.finish()
            if updated_video is None:
                _release_video_media_reservation(media)
                media["local_video_rtp_port"] = 0
            media["video_failure_reason"] = ""
            store = _ha_softphone_store(hass, media_endpoint_id)
            if str(store.get("call_id") or "") == call_id:
                store.update(
                    {
                        "audio_direction": updated.local_audio_direction,
                        "audio_connection_held": updated.remote_audio_connection_held,
                        "video_active": bool(
                            updated_video is not None
                            and video_direction != "inactive"
                        ),
                        "video_requested": bool(updated_video is not None),
                        "video_negotiated": bool(updated_video is not None),
                        "video_status": (
                            "active"
                            if updated_video is not None
                            and video_direction != "inactive"
                            else "inactive"
                        ),
                        "video_failure_reason": "",
                        **committed_video_format_state(updated),
                        "video_direction": video_direction,
                        "video_connection_held": updated.remote_video_connection_held,
                        "last_sip_event": method,
                        "media_renegotiations": int(
                            store.get("media_renegotiations") or 0
                        )
                        + 1,
                    }
                )
                _fire_call_event(
                    hass,
                    dict(
                        store,
                        endpoint_id=media_endpoint_id,
                        device_id=media_device_id,
                    ),
                    "session",
                )
            if video_update is not None:
                await video_update.finalize()

        async def _rollback_softphone_update() -> None:
            if video_update is not None:
                await video_update.rollback()
            audio_update.discard()
            _release_staged_video()

        return SipInviteResult(
            200,
            "OK",
            answer_sdp=answer, media_contract=updated,
            commit=audio_update.guarded(_commit_softphone_update),
            rollback=_rollback_softphone_update,
            validate=_validate_softphone_update,
        )

    relay = registry.resource_for(call_id, "relay")
    if relay is None:
        _LOGGER.warning(
            "SIP media update rejected without media owner call_id=%s "
            "softphone=%s relay=%s",
            call_id,
            registry.resource_for(call_id, "softphone_media") is not None,
            relay is not None,
        )
        return SipInviteResult(488, "Not Acceptable Here")
    session = registry.sessions.get(registry.resolve_session_id(call_id))
    if session is None:
        return SipInviteResult(481, "Call/Transaction Does Not Exist")
    call_generation = session.generation
    if isinstance(relay, LocalCallMedia):
        from .media_leg_updates import prepare_application_leg_update
        from .video_media_leg import VideoHoldConnection
        previous_source = relay.invite
        application = registry.resource_for(call_id, "parking")

        def validate():
            if (not registry.is_generation_current(call_id, call_generation)
                    or registry.resource_for(call_id, "relay") is not relay
                    or relay.invite is not previous_source
                    or application is not None and registry.resource_for(call_id, "parking") is not application):
                raise RuntimeError("The local application media owner changed")

        prepared = None
        try:
            prepared = await prepare_application_leg_update(hass, call_id, previous, updated,
                local_offer=method == "LOCAL_OFFER", validate_owner=validate)
            accepted = prepared.media_contract
            answer = build_answer_directional(local_ip, local_ip, relay.local_rtp_port,
                accepted.send_format, accepted.recv_format,
                recv_formats=accepted.recv_formats, send_formats=accepted.send_formats,
                audio_rtcp=accepted.audio_rtcp_min_interval > 0, remote_sdp=accepted.remote_sdp,
                dtmf_direction=accepted.dtmf_direction, audio_direction=accepted.local_audio_direction,
                video_port=prepared.answer_video_rtp_port or 0,
                video_format=accepted.answer_video_format or updated.answer_video_format,
                video_direction="inactive")
        except (RuntimeError, TypeError, ValueError):
            if prepared is not None:
                await async_wait_for_cleanup(asyncio.create_task(prepared.rollback(), name="voip-application-offer-discard"))
            return SipInviteResult(488, "Not Acceptable Here")
        except BaseException:
            if prepared is not None:
                await async_wait_for_cleanup(asyncio.create_task(prepared.rollback(), name="voip-application-offer-discard"))
            raise

        async def commit():
            await prepared.commit()
            relay.update_source(accepted)
            owner = registry.get_leg_media(call_id, previous.call_id)
            stream = owner.video if owner is not None else None
            consumer = stream.attachment.owner if stream is not None and stream.attachment is not None else None
            relay.video_hold = consumer if isinstance(consumer, VideoHoldConnection) else None
            if application is not None:
                application.invite = accepted
            if registry.artifact_for(call_id, "pending_invite") is not None:
                registry.set_pending_invite(call_id, accepted)

        return SipInviteResult(200, "OK", answer_sdp=answer, media_contract=accepted,
            commit=commit, rollback=prepared.rollback, on_committed=prepared.on_committed,
            validate=prepared.validate)

    if side is None:
        return SipInviteResult(488, "Not Acceptable Here")
    right_peer = getattr(relay, opposite)
    audio_direction = constrained_media_direction(
        updated.remote_audio_direction,
        allow_send=(
            bool(right_peer.can_send) and not updated.remote_audio_connection_held
        ),
        allow_receive=bool(right_peer.can_receive),
    )
    video_relay = getattr(relay, "video_relay", None)
    video_direction = "inactive"
    local_video_port = 0
    video_presence_changed = (previous.video_format is None) != (
        updated.video_format is None
    )
    video_direction_changed = bool(
        previous.video_format is not None
        and updated.video_format is not None
        and (
            previous.video_format.direction != updated.video_format.direction
            or previous.remote_video_connection_held
            != updated.remote_video_connection_held
        )
    )
    video_relay_missing = updated.video_format is not None and video_relay is None
    stage_direction = video_direction_changed and not video_presence_changed and not video_relay_missing
    needs_peer_direction = False
    if updated.video_format is not None and video_relay is not None:
        peer = getattr(video_relay, opposite)
        needs_peer_direction = (
            remote_can_send(updated.video_format) and not updated.remote_video_connection_held
            and not remote_can_receive(peer.video_format, connection_held=peer.connection_held)
            or remote_can_receive(updated.video_format, connection_held=updated.remote_video_connection_held)
            and not remote_can_send(peer.video_format)
            or video_direction_changed and video_relay.transcoding
                and (updated.video_format.direction == "inactive" or updated.remote_video_connection_held)
        )
    if video_presence_changed or video_relay_missing or needs_peer_direction:
        return await _prepare_bridge_video_contract_change(
            hass,
            local_ip,
            previous,
            updated,
            relay, validate_owner=validate_owner,
            opposite_video_send_format=opposite_video_send_format,
            opposite_video_receive_format=opposite_video_receive_format,
        )
    if updated.video_format is not None:
        if video_relay is None:
            _LOGGER.warning(
                "SIP video update has no active relay call_id=%s",
                call_id,
            )
            return SipInviteResult(488, "Not Acceptable Here")
        planned_directions = None
        if stage_direction:
            try:
                proposed = negotiated_video_rtp_peer(updated)
                planned_directions = video_relay.transcode_directions_for(
                    proposed if side == "left" else video_relay.left,
                    proposed if side == "right" else video_relay.right)
            except (TypeError, ValueError):
                return SipInviteResult(488, "Not Acceptable Here")
            if planned_directions and video_relay._transcode_hass is None:
                return SipInviteResult(488, "Not Acceptable Here")
        video_offer = validate_bridged_video_reoffer(
            previous.video_format,
            updated.video_format,
            updated.recv_video_format,
            peer_send=getattr(video_relay, opposite).send_format,
            peer_recv=getattr(video_relay, opposite).recv_format,
            peer_direction=getattr(video_relay, opposite).video_format,
            peer_held=getattr(video_relay, opposite).connection_held,
            updated_held=updated.remote_video_connection_held,
            caller_to_peer_transcoding=(side in planned_directions if planned_directions is not None
                                       else video_relay.transcodes_from(side)),
            peer_to_caller_transcoding=(opposite in planned_directions if planned_directions is not None
                                       else video_relay.transcodes_from(opposite)),
        )
        if not video_offer.accepted:
            _LOGGER.warning(
                "SIP video relay update rejected call_id=%s old_direction=%s "
                "new_direction=%s reason=%s",
                call_id,
                previous.video_format.direction
                if previous.video_format is not None
                else "none",
                updated.video_format.direction,
                video_offer.reason,
            )
            return SipInviteResult(488, "Not Acceptable Here")
        if not video_relay.transcodes_from(side):
            updated = _project_passthrough_receiver_framerate(
                updated, getattr(video_relay, opposite).send_format
            )
        video_direction = constrained_video_direction(
            updated.video_format.direction,
            allow_send=(
                remote_can_send(getattr(video_relay, opposite).video_format)
                and not updated.remote_video_connection_held
            ),
            allow_receive=remote_can_receive(
                getattr(video_relay, opposite).video_format,
                connection_held=getattr(video_relay, opposite).connection_held,
            ),
        )
        local_video_port = int(getattr(video_relay, f"{side}_port"))
    # Retention and changed receiver bounds were resolved by the leg engine.
    _previous_audio_peer = getattr(relay, side)
    updated = _bridge_answer_contract(updated, audio_direction=audio_direction,
        video_direction=video_direction, video_port=local_video_port,
        video_answer=updated.answer_video_format)
    next_audio_peer = negotiated_audio_rtp_peer(updated)
    answer = build_answer_directional(
        local_ip,
        local_ip,
        int(getattr(relay, f"{side}_port")),
        next_audio_peer.outbound_rtp_format,
        next_audio_peer.inbound_rtp_format,
        recv_formats=next_audio_peer.inbound_rtp_formats, send_formats=next_audio_peer.outbound_rtp_formats,
        audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=_remote_offer_sdp(updated), dtmf_direction=getattr(updated, "dtmf_direction", None),
        audio_direction=audio_direction,
        video_port=local_video_port,
        video_format=updated.answer_video_format,
        video_direction=video_direction,
    )
    audio_leg = getattr(relay, f"{side}_media")
    previous_audio_contract = audio_leg.contract
    previous_video_left = video_relay.left if video_relay is not None else None
    previous_video_right = video_relay.right if video_relay is not None else None
    next_video_peer = (negotiated_video_rtp_peer(updated)
        if video_relay is not None and updated.video_format is not None else None)
    next_video_left = next_video_peer if side == "left" else previous_video_left
    next_video_right = next_video_peer if side == "right" else previous_video_right
    commit_audio = None
    commit_video_generation = rollback_video_generation = None

    def _require_relay_current():
        if validate_owner is not None and validate_owner() is False:
            raise RuntimeError("The source media ownership changed")
        if (not registry.is_generation_current(call_id, call_generation)
                or registry.resource_for(call_id, "relay") is not relay
                or getattr(relay, f"{side}_media") is not audio_leg
                or audio_leg.contract is not previous_audio_contract
                or relay.video_relay is not video_relay
                or video_relay is not None and (
                    video_relay.left is not previous_video_left
                    or video_relay.right is not previous_video_right)):
            raise RuntimeError("SIP relay media owner changed before commit")

    def validate():
        _require_relay_current()
        commit_audio.validate()
        if commit_video_generation is not None:
            commit_video_generation.validate()

    def publish_audio():
        validate()
        commit_audio.commit(notify=False)

    try:
        commit_audio = audio_leg.prepare_media_update(updated)
        if next_video_peer is not None:
            from .bridge_media_updates import prepare_owned_video_generation
            undos = []
            try:
                for peer_side, peer in (("left", next_video_left), ("right", next_video_right)):
                    _, undo = video_relay.stage_peer_reconfiguration(peer_side, peer)
                    undos.append(undo)
                commit_video_generation, rollback_video_generation = await prepare_owned_video_generation(
                    registry, session, video_relay, left=next_video_left, right=next_video_right,
                    before_commit=publish_audio, after_commit=commit_audio.finish)
            except BaseException:
                for undo in reversed(undos):
                    undo()
                raise
    except BaseException as error:
        discard_peer_reconfiguration(commit_audio)
        if isinstance(error, (TypeError, ValueError, RuntimeError)):
            return SipInviteResult(488, "Not Acceptable Here")
        raise

    async def _commit_relay_update() -> None:
        async with relay.media_reconfiguration_guard():
            validate()
            if commit_video_generation is not None:
                await commit_video_generation()
            else:
                publish_audio()
                commit_audio.finish()

    async def _rollback_relay_update() -> None:
        commit_audio.discard()
        if rollback_video_generation is not None:
            await rollback_video_generation()
        if not commit_audio.applied:
            return
        async with relay.media_reconfiguration_guard():
            if (not registry.is_generation_current(call_id, call_generation)
                    or registry.resource_for(call_id, "relay") is not relay
                    or audio_leg.contract is not commit_audio.contract
                    or relay.video_relay is not video_relay):
                return
            restore_audio = audio_leg.prepare_media_update(previous_audio_contract)
            restore_video = None
            undos = []
            try:
                video_changed = (video_relay is not None
                    and video_relay.left is next_video_left and video_relay.right is next_video_right)
                if video_changed:
                    from .bridge_media_updates import prepare_owned_video_generation
                    for peer_side, peer in (("left", previous_video_left), ("right", previous_video_right)):
                        _, undo = video_relay.stage_peer_reconfiguration(peer_side, peer)
                        undos.append(undo)
                    def publish_restore():
                        if (audio_leg.contract is not commit_audio.contract
                                or registry.resource_for(call_id, "relay") is not relay):
                            raise RuntimeError("The accepted media revision was superseded during rollback")
                        restore_audio.commit(notify=False)
                    publish_video, restore_video = await prepare_owned_video_generation(
                        registry, session, video_relay, left=previous_video_left, right=previous_video_right,
                        before_commit=publish_restore, after_commit=restore_audio.finish)
                    await publish_video()
                elif (video_relay is None or video_relay.left is previous_video_left
                        and video_relay.right is previous_video_right):
                    restore_audio.commit()
            except BaseException:
                if restore_video is not None:
                    await restore_video()
                raise
            finally:
                for undo in reversed(undos):
                    undo()
                restore_audio.discard()

    return SipInviteResult(200, "OK", answer_sdp=answer, media_contract=updated,
        commit=_commit_relay_update, rollback=_rollback_relay_update, validate=validate)
