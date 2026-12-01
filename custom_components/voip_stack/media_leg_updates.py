"""Apply an already accepted contract to its permanent SIP media leg.

This boundary never sends another offer or rewrites an accepted answer.  A
connection consumer may prepare its codec worker, but the SIP leg, endpoints,
receive history and sender stay owned by the same CallLeg.  Compensation uses
this same preparation with the peer's actual new answer.
"""

from __future__ import annotations

from dataclasses import replace

from .core import sdp
from .endpoint_lifecycle import call_registry
from .local_call_media import LocalAudioContract
from .media_leg import MediaConnection, StaleMediaConnection
from .sip_client import PreparedDialogMediaUpdate, SipDialog
from .sip_bridge import dialog_video_rtp_peer, invite_video_rtp_peer
from .sip_video_relay import SipVideoRtpRelay
from .video_media_leg import VideoHoldConnection, video_leg


def _inactive_peer(previous):
    return replace(previous, port=0, rtcp_port=0, advertised_port=0,
        advertised_rtcp_port=0, connection_held=True,
        video_format=replace(previous.send_format, direction="inactive"),
        local_video_format=replace(previous.recv_format, direction="inactive"))


def decline_video_contract(candidate):
    """Answer an optional remote stream with port zero, retaining all audio."""
    values = dict(video_format=None, local_video_format=None,
        remote_video_rtp_port=0, remote_video_rtcp_port=0)
    if isinstance(candidate, SipDialog):
        values.update(local_video_rtp_port=0, local_video_direction="inactive",
            video_answer_format=None)
    else:
        values["video_answer_format"] = None
    return replace(candidate, **values)


def application_media_contract(candidate, owner):
    """Admit an incoming offer to an audio application and its retained hold."""
    if candidate.video_format is None:
        return candidate
    stream = owner.video if owner is not None else None
    current = video_leg(stream).peer if stream is not None else None
    if current is None:
        return decline_video_contract(candidate)
    # The SIP parser already selected this codec from the endpoint's offered
    # capabilities. An inactive hold has no decoder or opposite codec: the
    # previous selection is not its capability list. Keep the same stream and
    # accept the new contract, suppressing delivery until an application connects.
    values = {name: replace(getattr(candidate, name), direction="inactive")
        for name in ("video_format", "local_video_format", "video_answer_format")
        if getattr(candidate, name, None) is not None}
    if isinstance(candidate, SipDialog):
        values.update(local_video_direction="inactive", local_video_rtp_port=stream.local_port)
    return replace(candidate, **values)


async def prepare_application_leg_update(hass, call_id, previous, candidate, *,
                                          local_offer=False, validate_owner=None):
    """Apply local answers unchanged; admit optional streams only on remote offers."""
    from .sip_local_media import admit_local_offer
    registry = call_registry(hass)
    session_id = registry.resolve_session_id(call_id)
    admission = None if local_offer else await admit_local_offer(hass, session_id)
    result = None

    def release():
        if admission is not None:
            admission.release()

    def validate():
        if admission is not None:
            admission.validate()
        if validate_owner is not None and validate_owner() is False:
            raise StaleMediaConnection("The application media owner changed")

    try:
        validate()
        client = registry.sip_client_for(previous.call_id) if isinstance(previous, SipDialog) else None
        leg = registry.client_leg_for(client)
        owner = registry.get_leg_media(session_id, leg.leg_id if leg is not None else previous.call_id)
        accepted = candidate if local_offer else application_media_contract(candidate, owner)
        result = await prepare_accepted_leg_update(hass, session_id, previous, accepted,
            validate_owner=validate)
    except BaseException:
        release()
        raise

    async def rollback():
        try:
            await result.rollback()
        finally:
            release()

    def published(actual):
        try:
            if result.on_committed is not None:
                result.on_committed(actual)
        finally:
            release()

    return replace(result, rollback=rollback, on_committed=published,
        answer_video_format=accepted.recv_video_format,
        answer_video_rtp_port=owner.video.local_port if owner is not None
            and owner.video is not None and accepted.video_format is not None else 0)


async def prepare_connected_audio_only_offer(hass, call_id, relay, previous, candidate, *,
                                             validate_owner=None):
    """Decline unavailable optional video while admitting the offered audio.

    The other SIP leg keeps its actual contract. Any video still owned there
    is inactive toward this endpoint; no transport is released or transferred.
    This admission is only for a remote offer, never an already accepted local
    answer. Callers retire a failed video preparation before entering here.
    """
    registry = call_registry(hass)
    session_id = registry.resolve_session_id(call_id)
    session = registry.get_session(session_id)
    if session is None or not session.live:
        raise StaleMediaConnection("The connected call has ended")
    client = registry.sip_client_for(previous.call_id) if isinstance(previous, SipDialog) else None
    leg = registry.client_leg_for(client)
    owner = registry.get_leg_media(session_id, leg.leg_id if leg is not None else previous.call_id)
    if owner is None or owner.audio not in (relay.left_media, relay.right_media):
        raise StaleMediaConnection("The remote offer has no connected SIP leg")
    other = relay.right_media if owner.audio is relay.left_media else relay.left_media
    token = session.token

    def validate():
        if (registry.get_session(session_id) is not session or not session.owns(token)
                or registry.resource_for(session_id, "relay") is not relay
                or other.closed or other.stream.quiesced):
            raise StaleMediaConnection("The connected media owner changed")
        if validate_owner is not None and validate_owner() is False:
            raise StaleMediaConnection("The remote offer no longer owns its SIP dialog")

    validate()
    accepted = replace(decline_video_contract(candidate),
        local_audio_direction=sdp.constrained_media_direction(candidate.remote_audio_direction,
            allow_send=other.can_receive and not candidate.remote_audio_connection_held,
            allow_receive=other.can_send))
    result = await prepare_accepted_leg_update(hass, session_id, previous, accepted,
        validate_owner=validate)
    return replace(result, answer_video_format=None, answer_video_rtp_port=0)


async def prepare_initial_client_media(hass, session, client, candidate, *,
                                       endpoint_id, provisional=False):
    """Settle a selected early branch or the final answer on its existing leg."""
    from .audio_media_leg import acquire_client_audio
    from .media_session_updates import commit_audio_session_update
    from .runtime_data import require_runtime_data
    from .sip_local_media import admit_local_offer

    registry = call_registry(hass)
    token = session.token
    leg = registry.client_leg_for(client, call_id=session.call_id)
    admission = await admit_local_offer(hass, session.call_id)

    def validate():
        admission.validate()
        if (registry.get_session(session.call_id) is not session or not session.owns(token)
                or leg is None or leg.closed or registry.client_leg_for(client) is not leg
                or endpoint_id not in session.endpoint_claims
                or registry.sip_client_for(client.dialog_ids.call_id) is not client):
            raise StaleMediaConnection("The initial browser media owner changed")
        if provisional:
            selected = session.metadata.get("browser_early_media_tag")
            if (client.dialog is not None
                    or client.early_dialogs.get(candidate.remote_tag) is not candidate
                    or selected and selected != candidate.remote_tag):
                raise StaleMediaConnection("The provisional SIP branch is no longer selected")
        elif client.dialog is not candidate:
            raise StaleMediaConnection("The final SIP answer is no longer current")

    try:
        validate()
        audio = acquire_client_audio(hass, client, call_id=session.call_id, contract=candidate)
        # The initial ACK permits the browser to attach immediately. Binding a
        # permanent socket may yield, so finish that allocation boundary before
        # capturing the current consumer for the accepted AV transaction.
        # Subsequent validation still rejects any changed dialog/session/owner.
        await audio.start(reporting=False)
        owner = registry.get_leg_media(session.call_id, leg.leg_id)
        if owner is not None and owner.video is not None:
            await owner.video.start()
        validate()
        prepared = await prepare_accepted_leg_update(hass, session.call_id, candidate, candidate,
            validate_owner=validate, reporting=False)
    except BaseException:
        admission.release()
        raise

    async def commit():
        try:
            await prepared.commit()
            audio.enable_reports()
            if provisional:
                session.update_metadata(browser_early_media_tag=candidate.remote_tag)
            active = require_runtime_data(hass).media.sessions_for("audio").get((session.call_id, endpoint_id))
            if active is not None and active.audio_leg is audio:
                commit_audio_session_update(active, candidate,
                    dtmf_payload_type=candidate.dtmf_payload_type, dtmf_events=candidate.dtmf_events)
        finally:
            admission.release()

    async def rollback():
        try:
            await prepared.rollback()
        finally:
            admission.release()

    return replace(prepared, commit=commit, rollback=rollback)


async def prepare_accepted_leg_update(hass, call_id, previous, candidate, *,
                                      validate_owner=None, before_commit=None,
                                      reporting=True):
    """Stage full audio/video on the exact leg, without initiating signaling.

    ``before_commit`` is an optional synchronous publication supplied by an
    accepted compensation. All owned preparations validate before it runs.
    Other callers let their existing SIP endpoint publish the dialog after
    this update completes. Unattached video is consumed by a prepared hold on
    the existing stream; inactive video retains its reservation and sockets.
    """
    registry = call_registry(hass)
    session_id = registry.resolve_session_id(call_id)
    session = registry.get_session(session_id)
    wire_id = previous.call_id
    client = registry.sip_client_for(wire_id) if isinstance(previous, SipDialog) else None
    client_leg = registry.client_leg_for(client) if client is not None else None
    leg_id = client_leg.leg_id if client_leg is not None else wire_id
    owner = registry.get_leg_media(session_id, leg_id)
    if (session is None or not session.live or candidate.call_id != wire_id
            or owner is None or owner.audio is None):
        raise StaleMediaConnection("The accepted answer has no permanent media leg")
    token = session.token
    stream = owner.video
    attachment = stream.attachment if stream is not None else None
    consumer = attachment.owner if attachment is not None else None
    if isinstance(consumer, SipVideoRtpRelay):
        from .browser_media_descriptor import browser_media_descriptor
        for endpoint_id in session.endpoint_claims:
            descriptor = browser_media_descriptor(registry, session_id, endpoint_id)
            gateway = descriptor.get("gateway_video") if isinstance(descriptor, dict) else None
            if (gateway is not None and gateway.session is session
                    and gateway.video is consumer and gateway.source_stream is stream):
                if validate_owner is not None and validate_owner() is False:
                    raise StaleMediaConnection("The accepted gateway owner changed")
                update = await gateway.prepare_source_update(previous, candidate,
                    before_commit=before_commit, validate_owner=validate_owner)
                if update is None:
                    raise StaleMediaConnection("The accepted gateway could not prepare its video worker")
                return update
    audio = owner.audio.prepare_media_update(LocalAudioContract.from_negotiated(candidate))
    audio_attachment = owner.audio.attachment
    stream_generation = stream.media_generation if stream is not None else None
    peer = ((dialog_video_rtp_peer(candidate) if isinstance(candidate, SipDialog)
        else invite_video_rtp_peer(candidate)) if candidate.video_format is not None else None)
    direction = (getattr(candidate, "local_video_direction", None)
        or (sdp.local_direction_for_remote(candidate.video_format.direction)
            if candidate.video_format is not None else "inactive"))
    video_update = held_update = video_commit = video_rollback = None
    new_hold = hold_connection = None
    undos = []
    applied = False
    discarded = False

    def validate_identity():
        if validate_owner is not None and validate_owner() is False:
            raise StaleMediaConnection("The accepted media owner changed")
        if (registry.get_session(session_id) is not session or not session.owns(token)
                or registry.get_leg_media(session_id, leg_id) is not owner
                or client is not None and registry.client_leg_for(client) is not client_leg
                or owner.closed or owner.audio is not audio.leg or owner.video is not stream
                or owner.audio.attachment is not audio_attachment):
            raise StaleMediaConnection("The accepted SIP leg changed during preparation")
        if stream is not None:
            stream.validate_binding()
            if stream.attachment is not attachment or stream.media_generation != stream_generation:
                raise StaleMediaConnection("The accepted video consumer or generation changed")
        return True

    def validate():
        if applied or discarded:
            raise StaleMediaConnection("The accepted media preparation has settled")
        validate_identity()
        audio.validate()
        if video_update is not None:
            video_update.validate()
        if held_update is not None:
            held_update.validate()
        if video_commit is not None:
            video_commit.validate()
        if hold_connection is not None:
            hold_connection.validate()

    def publish_audio():
        validate()
        if before_commit is not None and before_commit() is False:
            raise StaleMediaConnection("The accepted signaling revision became stale")
        audio.commit(notify=False)

    def finish():
        nonlocal applied
        if stream is not None and peer is None:
            video_leg(stream).accept(None)
        applied = True
        audio.finish()

    async def rollback():
        nonlocal discarded
        if discarded:
            return
        discarded = True
        audio.discard()
        try:
            if not applied and video_rollback is not None:
                await video_rollback()
            if video_update is not None:
                await video_update.rollback()
            if new_hold is not None and not applied:
                if hold_connection is not None:
                    hold_connection.rollback()
                await new_hold.stop()
        finally:
            for undo in reversed(undos):
                undo()
            if video_update is not None:
                video_update.discard()

    try:
        validate_identity()
        await audio.leg.start(reporting=reporting)
        validate_identity()
        if peer is not None and stream is None:
            raise RuntimeError("The accepted video answer has no permanent stream")
        if isinstance(consumer, SipVideoRtpRelay):
            side = "left" if consumer.left_stream is stream else "right"
            proposed = peer or _inactive_peer(getattr(consumer, side))
            left = proposed if side == "left" else consumer.left
            right = proposed if side == "right" else consumer.right
            for name, value in (("left", left), ("right", right)):
                _, undo = consumer.stage_peer_reconfiguration(name, value)
                undos.append(undo)
            from .bridge_media_updates import prepare_owned_video_generation
            video_commit, video_rollback = await prepare_owned_video_generation(
                registry, session, consumer, left=left, right=right,
                owner_guard=validate_identity, before_commit=publish_audio, after_commit=finish)
        elif isinstance(consumer, VideoHoldConnection):
            held_update = consumer.prepare_media_update(peer or _inactive_peer(consumer.peer))
        elif consumer is not None and getattr(consumer, "media_stream", None) is stream:
            from .video_receive_generation import prepare_video_session_update
            video_update = await prepare_video_session_update(consumer, candidate,
                local_direction=direction)
        elif consumer is not None:
            raise RuntimeError("The accepted video stream has an unknown consumer")
        elif peer is not None:
            new_hold = VideoHoldConnection(stream, peer)
            await new_hold.prepare()
            hold_connection = MediaConnection(*new_hold.prepared_attachments)
        validate()
    except BaseException:
        import asyncio
        from .session_cleanup import async_wait_for_cleanup
        await async_wait_for_cleanup(asyncio.create_task(rollback(),
            name="voip-accepted-leg-prepare-rollback"))
        raise

    async def commit():
        if video_commit is not None:
            await audio.guarded(video_commit)()
        else:
            async def publish():
                publish_audio()
                if hold_connection is not None:
                    hold_connection.commit(flush=False)
                    new_hold.activate()
                elif held_update is not None:
                    held_update.commit()
                elif video_update is not None:
                    video_update.commit()
                elif stream is not None:
                    video_leg(stream).accept(peer)
                finish()
                if hold_connection is not None:
                    hold_connection.flush()
            await audio.guarded(publish)()
        if video_update is not None:
            try:
                finalize = getattr(video_update, "finalize", None)
                if finalize is not None:
                    await finalize()
            finally:
                video_update.discard()
        for undo in reversed(undos):
            undo()

    def published(actual):
        if (actual.call_id != wire_id or registry.get_session(session_id) is not session
                or not session.owns(token) or registry.get_leg_media(session_id, leg_id) is not owner):
            return
        session.state_changed()
        if session.owner == "sip_bridge":
            from .call_projection import publish_bridge_projection
            publish_bridge_projection(hass, session, event_type="state_changed")

    return PreparedDialogMediaUpdate(commit, rollback=rollback,
        on_committed=published, validate=validate, media_contract=candidate)
