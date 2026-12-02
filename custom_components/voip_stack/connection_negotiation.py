"""Negotiate changed contracts on permanent retained SIP legs.

Routing alone never emits an offer. A source that adds/removes video or cannot
use the retained video contract prepares an ordinary in-dialog offer. Its full
accepted audio revision is always applied: staged with an unpublished connection,
or to the current permanent owner after an audio handoff already committed.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace

from .core import sdp
from .core.media.local_offer import LocalOfferStatus
from .endpoint_session import LegPhase
from .local_call_media import ApplicationCallSource, LocalAudioContract
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .sip_bridge import acquire_leg_video, dialog_video_rtp_peer, invite_video_rtp_peer, video_bridge_offer_formats
from .sip_endpoint import PreparedEndpointVideoReinvite
from .video_media_leg import VideoHoldConnection as VideoHoldConnection, video_leg


def _source_target_direction(source):
    send = sdp.remote_can_send(source.video_format) and not source.remote_video_connection_held
    receive = sdp.remote_can_receive(source.video_format,
        connection_held=source.remote_video_connection_held)
    return "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"


def _video_compatible(source, target):
    return (sdp.video_formats_passthrough_compatible(source.recv_video_format, target.send_video_format)
        and sdp.video_formats_passthrough_compatible(target.recv_video_format, source.send_video_format))


def _destination_invite(dialog, session_call_id):
    return ApplicationCallSource.from_peer_dialog(dialog, call_id=dialog.call_id,
        caller=dialog.remote_uri, target=session_call_id, allow_video=True)


def retained_signaling_guard(hass, wire_id, *, client=None, provisional_candidate=None):
    """Capture a live SIP revision independently of optional negotiation.

    A pending BYE can retain the dialog object and sockets until its response.
    Neither identity alone authorizes a new media connection during that gap.
    Early media instead requires an explicit, still-current candidate owned by
    the exact pending UAC leg and live session; a missing final dialog alone
    never authorizes it.
    Pending incoming offers and local WS participants have no retained SIP
    dialog; their existing answer/session guards remain responsible for them.
    """
    from .runtime_data import sip_endpoint_manager

    calls = require_runtime_data(hass).sip
    client = client or calls.sip_client_for(wire_id)
    if client is not None:
        previous = client.dialog
        early_leg = (calls.client_leg_for(client)
            if provisional_candidate is not None else None)
        early_session = (calls.get_session(calls.resolve_session_id(early_leg.leg_id))
            if early_leg is not None else None)
        early_token = early_session.token if early_session is not None else None

        def validate():
            current = previous is not None and client.dialog is previous
            if provisional_candidate is not None:
                current = (previous is None and client.dialog is None
                    and provisional_candidate.call_id == client.dialog_ids.call_id
                    and wire_id in {provisional_candidate.call_id,
                        early_leg.leg_id if early_leg is not None else ""}
                    and client.early_dialogs.get(provisional_candidate.remote_tag) is provisional_candidate
                    and early_session is not None and early_session.owns(early_token)
                    and calls.get_session(early_session.call_id) is early_session
                    and early_session.legs.get(early_leg.leg_id) is early_leg
                    and calls.client_leg_for(client) is early_leg
                    and early_leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})
            if (not current or getattr(client, "_closing", False) or getattr(client, "_closed", False)
                    or getattr(client, "_dialog_termination_task", None) is not None):
                raise RuntimeError("The retained SIP participant is closing or changed")
        validate()
        return validate
    if provisional_candidate is not None:
        raise RuntimeError("The provisional SIP participant has no current client")
    manager = sip_endpoint_manager(hass)
    endpoint = next((item for item in manager._dialog_endpoints()
        if wire_id in item.active_dialogs), None) if manager is not None else None
    if endpoint is None:
        return None
    active = endpoint.active_dialogs[wire_id]
    previous = active.invite

    def validate():
        if (endpoint.active_dialogs.get(wire_id) is not active or active.invite is not previous
                or active.termination_task is not None):
            raise RuntimeError("The retained SIP participant is closing or changed")
    validate()
    return validate


def source_video_offer_direction(hass, invite, *, call_id):
    """Plan an outbound offer from the retained peer's current intent.

    An application's inactive answer describes its current consumer. It must
    not erase the peer's last offered direction when a new recipient is dialed.
    This is only an offer plan: the accepted source contract is changed later
    by ``prepare_retained_source`` in the common media transaction.
    """
    from .runtime_data import sip_endpoint_manager
    from .sip_bridge import _source_video_leg_id

    direction = invite.video_format.direction
    calls = require_runtime_data(hass).sip
    wire_id = _source_video_leg_id(hass, call_id, invite)
    if wire_id.startswith(("local:", "browser:")):
        return direction
    owner = calls.get_leg_media(call_id, wire_id)
    if owner is None or owner.closed or owner.video is None:
        return direction
    client = calls.sip_client_for(wire_id)
    if client is not None:
        peer_offer = client.dialog.peer_offer_sdp if client.dialog is not None else None
    else:
        manager = sip_endpoint_manager(hass)
        peer_offer = manager.peer_offer_for_call(wire_id) if manager is not None else None
    if not peer_offer:
        return direction
    offered = sdp.parse_video_sdp(peer_offer)
    if offered is None or offered["connection_held"]:
        return "inactive"
    return str(offered["direction"])


@dataclass(slots=True)
class PreparedLegNegotiation:
    hass: object
    client: object
    owner: object
    session_call_id: str
    previous_dialog: object
    candidate_dialog: object
    candidate_invite: object
    endpoint: object = None
    wire_id: str = ""
    source: object = None
    prepared_sip: object = None
    audio_update: object = None
    refused_audio: tuple | None = None
    committed: bool = False
    finalized: bool = False
    rolled_back: bool = False

    @property
    def changed(self):
        return self.prepared_sip is not None

    @property
    def video_refused(self):
        return self.refused_audio is not None

    def current_dialog(self):
        if self.client is not None:
            return self.client.dialog
        active = self.endpoint.active_dialogs.get(self.wire_id)
        return active.invite if active is not None else None

    def owns(self):
        calls = require_runtime_data(self.hass).sip
        if self.client is not None:
            leg = calls.client_leg_for(self.client)
            if leg is None or leg.closed or leg.media is not self.owner or self.client.dialog is None:
                return False
            leg_id = leg.leg_id
            signaling_current = not (getattr(self.client, "_closing", False)
                or getattr(self.client, "_closed", False)
                or getattr(self.client, "_dialog_termination_task", None) is not None)
        else:
            leg_id = self.wire_id
            active = self.endpoint.active_dialogs.get(self.wire_id)
            signaling_current = active is not None and active.termination_task is None
            parent = calls.get_session(calls.resolve_session_id(self.wire_id))
            leg = parent.legs.get(self.wire_id) if parent is not None else None
        return (not self.owner.closed and self.owner.audio is not None and not self.owner.audio.closed
            and calls.get_leg_media(self.session_call_id, leg_id) is self.owner
            and signaling_current and leg is not None
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})

    def validate(self):
        expected = self.candidate_dialog if self.committed else self.previous_dialog
        if self.rolled_back or self.finalized or self.current_dialog() is not expected or not self.owns():
            raise RuntimeError("The retained SIP leg changed during negotiation")
        if self.refused_audio is not None:
            audio, contract = self.refused_audio
            if self.owner.audio is not audio or audio.contract is not contract:
                raise RuntimeError("The retained audio changed after video refusal")
        if self.audio_update is not None and not self.audio_update.applied:
            self.audio_update.validate()

    async def prepare_video_offer(self, **kwargs):
        """Keep a refused optional offer distinct from a lost SIP dialog.

        A 488/491 leaves the complete previous contract authoritative. The
        connection may attach its audio and hold its video in the same commit;
        it must not publish the rejected video proposal or retry it in a loop.
        Other outcomes still fail the handoff, including a terminal timeout.
        """
        from .bridge_media_updates import _source_video_offer_kwargs

        def local_description():
            if self.client is not None:
                return self.client.dialog.local_sdp_body if self.client.dialog is not None else ""
            active = self.endpoint.active_dialogs.get(self.wire_id)
            return (active.local_sdp_body or active.answer_sdp) if active is not None else ""

        self.validate()
        previous_audio = self.owner.audio
        previous_contract = previous_audio.contract
        previous_sdp = local_description()
        if self.source is not None:
            video = sdp.parse_video_sdp(previous_sdp) if previous_sdp else None
            port = int(kwargs.get("local_video_rtp_port") or 0)
            if video is not None and int(video["media_port"]) > 0 and port > 0 and int(video["media_port"]) != port:
                raise ValueError("An existing video leg cannot change its local RTP port")
            kwargs = _source_video_offer_kwargs(kwargs, previous_sdp)
        if self.client is not None:
            outcome = await self.client.async_prepare_local_offer(
                expected_dialog=self.previous_dialog, **kwargs)
        else:
            outcome = await self.endpoint.async_prepare_local_offer(self.wire_id,
                expected_invite=self.previous_dialog, **kwargs)
        if outcome.previous is not self.previous_dialog:
            raise RuntimeError("The retained SIP offer used another dialog generation")
        if outcome.status in {LocalOfferStatus.REFUSED, LocalOfferStatus.RETRYABLE}:
            if previous_contract != LocalAudioContract.from_negotiated(self.previous_dialog):
                raise RuntimeError("The retained audio does not match the unchanged SIP contract")
            self.refused_audio = (previous_audio, previous_contract)
            self.validate()
            return
        if outcome.status is not LocalOfferStatus.ACCEPTED or outcome.candidate is None:
            detail = outcome.blocked_by or outcome.status
            raise RuntimeError(f"The retained SIP leg could not negotiate its video contract: {detail}")
        previous_video = sdp.parse_video_sdp(previous_sdp) if previous_sdp else None
        self.prepared_sip = PreparedEndpointVideoReinvite(
            self.client if self.client is not None else self.endpoint,
            None if self.client is not None else self.wire_id,
            self.previous_dialog, outcome.candidate,
            previous_local_sdp=previous_sdp,
            previous_video_direction=str(previous_video["direction"]) if previous_video else None,
            video_offer_formats_for_restore=(lambda formats: _source_video_offer_kwargs(
                {"video_formats": formats}, local_description())["video_formats"])
                if self.source is not None else None)
        self.candidate_dialog = outcome.candidate
        self.candidate_invite = (_project_source(outcome.candidate, self.source.invite,
            uac=self.client is not None) if self.source is not None
            else _destination_invite(outcome.candidate, self.session_call_id))
        self.audio_update = self.owner.audio.prepare_media_update(
            LocalAudioContract.from_negotiated(outcome.candidate))

    def commit_contract(self):
        """Publish signaling after the common transaction consumed audio_update."""
        self.validate()
        if self.prepared_sip is not None and not self.prepared_sip.commit():
            raise RuntimeError("The accepted SIP leg offer became stale")
        self.committed = True

    def publish_source(self):
        if self.source is None:
            return
        accepted = self.current_dialog()
        if accepted is None:
            raise RuntimeError("The retained source dialog has ended")
        source = self.source
        invite = _project_source(accepted, source.invite, uac=self.client is not None)
        if hasattr(source, "update_source"):
            source.update_source(invite)
        elif hasattr(source, "_refresh_dialog"):
            source._refresh_dialog()
        else:
            source.invite = invite
        calls = require_runtime_data(self.hass).sip
        pending = calls.artifact_for(self.session_call_id, "pending_invite")
        if pending is not None and pending.call_id == invite.call_id:
            calls.set_pending_invite(self.session_call_id, invite)

    def video_peer(self):
        return (dialog_video_rtp_peer(self.candidate_dialog) if self.client is not None
                else invite_video_rtp_peer(self.candidate_dialog))

    def finalize(self):
        if not self.committed:
            raise RuntimeError("The destination contract has not committed")
        self.finalized = True
        if self.audio_update is not None:
            self.audio_update.discard()

    def inactive_video_peer(self):
        stream = self.owner.video
        peer = video_leg(stream).peer if stream is not None else None
        if peer is None:
            return None
        return replace(peer, port=0, rtcp_port=0, advertised_port=0,
            advertised_rtcp_port=0, connection_held=True,
            video_format=replace(peer.send_format, direction="inactive"),
            local_video_format=replace(peer.recv_format, direction="inactive"))

    async def rollback(self):
        if self.rolled_back or self.finalized:
            return
        self.rolled_back = True
        if self.audio_update is not None:
            self.audio_update.discard()
        if self.prepared_sip is None:
            return

        async def restore():
            from .bridge_media_updates import compensate_source_media
            # A failed ownership handoff returns the retained leg to its
            # original session before the accepted offer is compensated.
            # Resolve that leg's current parent instead of the abandoned
            # destination session, which no longer owns its video relay.
            if self.client is not None:
                calls = require_runtime_data(self.hass).sip
                leg = calls.client_leg_for(self.client)
                if leg is None:
                    return
                leg_id = leg.leg_id
            else:
                leg_id = self.wire_id
            restored = await compensate_source_media(self.hass, leg_id,
                self.prepared_sip, owner_guard=self.owns)
            if restored is not None:
                self.publish_source()
            if (restored is None and self.owns()
                    and (self.prepared_sip.is_current(self.previous_dialog)
                         or self.prepared_sip.is_current(self.candidate_dialog))):
                raise RuntimeError("The retained destination could not restore its previous offer")

        await async_wait_for_cleanup(asyncio.create_task(restore(),
            name="voip-restore-retained-destination"))

    async def accept_on_current_owner(self):
        """Apply a complete answer after the audio connection already committed.

        The peer has accepted this revision. A later optional video failure is
        not a reason to compensate it or restore a preceding route. Resolve the
        permanent leg's current consumer: a route that changed while the offer
        was on the wire must receive the accepted audio too, without regaining
        any of this operation's old attachment tokens.
        """
        if self.prepared_sip is None:
            self.validate()
            return
        from .media_leg_updates import prepare_accepted_leg_update

        calls = require_runtime_data(self.hass).sip
        leg = calls.client_leg_for(self.client) if self.client is not None else None
        leg_id = leg.leg_id if leg is not None else self.wire_id
        session_id = calls.resolve_session_id(leg_id)
        accepted = self.prepared_sip
        applied = None
        if self.audio_update is not None:
            self.audio_update.discard()
            self.audio_update = None

        def validate():
            accepted.validate()
            if (calls.get_leg_media(session_id, leg_id) is not self.owner
                    or self.owner.closed or self.owner.audio is None):
                raise RuntimeError("The accepted retained media leg changed")

        try:
            validate()
            applied = await prepare_accepted_leg_update(self.hass, session_id,
                self.previous_dialog, self.candidate_dialog,
                validate_owner=validate, before_commit=accepted.commit)
            await applied.commit()
            self.committed = self.finalized = True
            self.session_call_id = session_id
            self.publish_source()
            if applied.on_committed is not None:
                applied.on_committed(self.candidate_dialog)
        except BaseException:
            if applied is not None:
                await applied.rollback()
            # abort() is fenced by this exact staged SIP answer. It cannot
            # terminate a newer dialog or undo a successor's attachment.
            accepted.abort()
            raise


async def _finish_retained_offer(result, *, apply_to_current, **offer):
    """Settle a sent offer under its owner, including waiter cancellation.

    Before the audio handoff, the staged answer belongs to that transaction.
    Once audio is committed, the complete accepted revision belongs to the
    permanent leg's current consumer, even if the initiating route changed.
    """
    async def negotiate():
        try:
            await result.prepare_video_offer(**offer)
            if apply_to_current:
                await result.accept_on_current_owner()
        except BaseException:
            if apply_to_current and result.prepared_sip is not None and not result.finalized:
                if result.audio_update is not None:
                    result.audio_update.discard()
                result.prepared_sip.abort()
            raise

    try:
        # A terminal dialog can cancel the caller while this owned exchange
        # is settling. Drain an outcome, rather than an exceptional shielded
        # future: Python's shield reports the latter as an abandoned exception
        # even when a subsequent cleanup wait retrieves it.
        settled = await async_wait_for_cleanup(asyncio.gather(
            asyncio.create_task(negotiate(), name="voip-negotiate-retained-leg"),
            return_exceptions=True))
        if isinstance(settled[0], BaseException):
            raise settled[0]
        if not apply_to_current:
            result.validate()
        return result
    except BaseException:
        if not apply_to_current:
            await result.rollback()
        raise


async def prepare_retained_destination(hass, source_invite, target_client, *, session_call_id,
                                      apply_to_current=False):
    """Return a fully staged contract while keeping the existing dialog live."""
    from .config import transport_config
    from .const import CONF_VIDEO_TRANSCODING

    calls = require_runtime_data(hass).sip
    leg = calls.client_leg_for(target_client)
    leg_id = leg.leg_id if leg is not None else ""
    previous = target_client.dialog
    owner = calls.get_leg_media(session_call_id, leg_id)
    if leg is None or previous is None or owner is None or owner.audio is None or owner.closed:
        raise RuntimeError("The retained destination has no established media owner")
    if previous.video_format is not None and owner.video is None:
        raise RuntimeError("The retained destination video has no permanent owner")
    result = PreparedLegNegotiation(hass, target_client, owner, session_call_id,
        previous, previous, _destination_invite(previous, session_call_id))
    result.validate()
    source_video = source_invite.video_format is not None
    target_video = previous.video_format is not None
    if source_video and not target_video and not target_client.video_offer_formats:
        # A different consumer cannot grant video which this destination leg
        # never admitted (for example, its account has video disabled). A peer
        # that merely answered with port zero keeps its admission formats and
        # may still receive the ordinary optional recovery offer below.
        return result
    transcoding = bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False))
    direction = _source_target_direction(source_invite) if source_video else "inactive"
    wants_send = direction in {"sendonly", "sendrecv"}
    wants_receive = direction in {"recvonly", "sendrecv"}
    current_direction = previous.local_video_direction
    needs_direction = (source_video and target_video and (
        wants_send and current_direction not in {"sendonly", "sendrecv"}
        or wants_receive and current_direction not in {"recvonly", "sendrecv"}))
    needs_codec = source_video and target_video and not transcoding and not _video_compatible(source_invite, previous)
    if source_video == target_video and not needs_direction and not needs_codec:
        return result
    stream = None
    if source_video:
        stream = acquire_leg_video(hass, session_call_id, leg_id)
        formats = video_bridge_offer_formats(source_invite.send_video_format,
            source_receive=source_invite.recv_video_format, enable_transcoding=transcoding)
        port = stream.local_port
    else:
        formats = tuple(sdp.offered_video_formats(previous.local_sdp_body)) or tuple(
            value for value in (previous.send_video_format, previous.recv_video_format) if value is not None)
        port = 0
    if not formats:
        raise ValueError("The retained destination has no admissible video offer")

    return await _finish_retained_offer(result, apply_to_current=apply_to_current,
        local_video_rtp_port=port, video_formats=tuple(formats), video_direction=direction,
        media_sockets={"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}
            if stream is not None and "video" not in target_client.media_endpoints else None)


def _project_source(accepted, template, *, uac):
    if not uac:
        return accepted
    return ApplicationCallSource.from_peer_dialog(accepted, call_id=template.call_id,
        caller=template.caller, target=template.target, allow_video=True,
        trunk_id=getattr(template, "trunk_id", ""),
        max_forwards=getattr(template, "max_forwards", None),
        outbound_trunk_id=getattr(template, "outbound_trunk_id", ""))


async def prepare_retained_source(hass, media, destination, *, apply_to_current=False):
    """Recover a peer's admitted capability when a new consumer needs it.

    A browser's camera OFF can have limited the previous local answer. An
    accepted peer-authored sendonly/inactive offer remains authoritative;
    moving to a different recipient cannot expand that peer's intent.
    """
    from .config import transport_config
    from .const import CONF_VIDEO_TRANSCODING
    from .runtime_data import sip_endpoint_manager

    source = media.invite
    if (getattr(media, "initial_offer", False) or media.owner_leg_id.startswith(("local:", "browser:"))
            or source.video_format is None or destination.video_format is None):
        return None
    calls = require_runtime_data(hass).sip
    wire_id, session_id = media.owner_leg_id, media.session_call_id
    owner = calls.get_leg_media(session_id, wire_id)
    client = calls.sip_client_for(wire_id)
    manager = sip_endpoint_manager(hass) if client is None else None
    previous = client.dialog if client is not None else manager.invite_for_call(wire_id) if manager else None
    if previous is None:
        return None
    peer_offer = previous.peer_offer_sdp if client is not None else manager.peer_offer_for_call(wire_id)
    explicit = sdp.parse_video_sdp(peer_offer) if peer_offer else None
    if peer_offer and (explicit is None or not explicit["media_port"]):
        return None
    peer_direction = ("inactive" if explicit is not None and explicit["connection_held"]
        else str(explicit["direction"]) if explicit is not None else "sendrecv")
    send = (peer_direction in {"recvonly", "sendrecv"}
        and sdp.remote_can_send(destination.video_format) and not destination.remote_video_connection_held)
    receive = (peer_direction in {"sendonly", "sendrecv"}
        and sdp.remote_can_receive(destination.video_format,
            connection_held=destination.remote_video_connection_held))
    local_sdp = previous.local_sdp_body if client is not None else manager.local_sdp_for_call(wire_id)
    local_video = sdp.parse_video_sdp(local_sdp)
    current_direction = str(local_video["direction"]) if local_video is not None else "inactive"
    needs_direction = (send and current_direction not in {"sendonly", "sendrecv"}
        or receive and current_direction not in {"recvonly", "sendrecv"})
    transcoding = bool(transport_config(hass).get(CONF_VIDEO_TRANSCODING, False))
    if not needs_direction and (transcoding or _video_compatible(source, destination)):
        return None
    if owner is None or owner.audio is not media.audio_leg or owner.video is None:
        raise RuntimeError("The retained source has no complete permanent media owner")
    result = PreparedLegNegotiation(hass, client, owner, session_id, previous, previous, source,
        wire_id=wire_id, source=media)
    if client is None:
        result.endpoint = next((endpoint for endpoint in manager._dialog_endpoints()
            if endpoint.invite_for_call(wire_id) is previous), None)
        if result.endpoint is None:
            raise RuntimeError("The retained source signaling owner changed")
    result.validate()
    direction = "sendrecv" if send and receive else "sendonly" if send else "recvonly" if receive else "inactive"
    formats = video_bridge_offer_formats(destination.send_video_format,
        source_receive=destination.recv_video_format, enable_transcoding=transcoding)

    return await _finish_retained_offer(result, apply_to_current=apply_to_current,
        local_video_rtp_port=owner.video.local_port, video_formats=tuple(formats), video_direction=direction)
