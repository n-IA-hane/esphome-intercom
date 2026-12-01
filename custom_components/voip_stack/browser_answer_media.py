"""Prepare the first browser consumer on the caller's permanent media leg.

Direct answers and browser fork winners share this allocation boundary. The
answer describes the caller's existing RTP/RTCP endpoints; selecting a browser
does not allocate another signaling leg or replace a fork's video transport.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import logging

from .core.sdp import (
    browser_video_send_supported,
    build_answer_directional,
    constrained_video_direction,
)
from .core.media.bridge import plan_browser_audio
from .core.video_rtp import RtpSenderState
from .endpoint_session import SessionHandoff
from .local_call_media import LocalAudioContract
from .media_connections import (
    DirectBrowserConnection,
    _discard_unused_local_streams,
    acquire_incoming_endpoint,
)
from .media_leg import StaleMediaConnection
from .media_reservation import release_media_reservation
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .sip_bridge import acquire_leg_video, invite_video_rtp_peer
from .sip_server_state import answered_media_contract
from .video_media_leg import VideoHoldConnection, video_leg

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class PreparedBrowserAnswerMedia:
    """One prepared initial connection and the descriptor it will publish."""

    registry: object
    session: object
    token: object
    source: object
    owner: object
    connection: DirectBrowserConnection
    media: dict
    answer_sdp: str
    response_already_sent: bool
    desired_video_direction: str
    preanswered: object
    previous_media: object
    previous_relay: object
    created: list
    protected_owners: tuple
    committed: bool = False
    discarded: bool = False

    @property
    def media_projection(self):
        """Describe the accepted browser contract without exposing RTP ownership."""
        contract = self.media["invite"]
        audio = plan_browser_audio(contract.send_format, contract.recv_format)
        video_port = int(self.media.get("local_video_rtp_port") or 0)
        direction = str(self.media.get("video_direction") or "inactive")
        failure = str(self.media.get("video_failure_reason") or "")
        requested = self.source.invite.video_format is not None
        negotiated = bool(contract.video_format and video_port)
        active = negotiated and direction != "inactive"
        return {
            "selected_tx_format": audio.microphone.wire_token(),
            "selected_rx_format": audio.speaker.wire_token(),
            "selected_tx_rtp_format": contract.send_format.wire_token(),
            "selected_rx_rtp_format": contract.recv_format.wire_token(),
            "audio_mode": "full_duplex",
            "audio_direction": contract.local_audio_direction,
            "audio_connection_held": contract.remote_audio_connection_held,
            "video_active": active,
            "video_requested": requested,
            "video_negotiated": negotiated,
            "video_status": "degraded" if failure else "active" if active
                else "rejected" if requested else "inactive",
            "video_failure_reason": failure,
            "video_format": contract.video_format.wire_token() if contract.video_format else "",
            "video_send_format": contract.send_video_format.wire_token() if contract.send_video_format else "",
            "video_receive_format": contract.recv_video_format.wire_token() if contract.recv_video_format else "",
            "video_direction": direction if negotiated else "inactive",
        }

    def validate(self):
        if (self.committed or self.discarded
                or self.registry.get_session(self.session.call_id) is not self.session
                or not self.session.owns(self.token)
                or self.registry.get_leg_media(self.session.call_id,
                    self.source.owner_leg_id) is not self.owner
                or self.owner.audio is not self.source.audio_leg
                or self.registry.resource_for(self.session.call_id, "preanswered") is not self.preanswered
                or self.registry.resource_for(self.session.call_id, "softphone_media") is not self.previous_media
                or self.registry.resource_for(self.session.call_id, "relay") is not self.previous_relay):
            raise StaleMediaConnection("The caller changed while preparing its browser answer")
        stream = self.media.get("video_stream")
        if stream is not None and (self.owner.video is not stream or stream.closed):
            raise StaleMediaConnection("The caller's video leg changed before answering")
        self.connection.validate()

    def commit(self, *, publish):
        """Publish routing and the common media token in the answer claim."""
        self.validate()
        try:
            with SessionHandoff(self.registry, self.session):
                if publish() is False:
                    raise StaleMediaConnection("The browser answer no longer owns its call")
                if self.preanswered is not None:
                    self.registry.take_media(self.session.call_id, provisional=True)
                if self.previous_media is not None:
                    self.registry.take_media(self.session.call_id)
                self.registry.attach_media(self.session.call_id, self.media)
                if self.previous_relay is not None:
                    self.registry.release_resource(self.session.call_id,
                        f"relay:{self.session.call_id}", value=self.previous_relay)
                self.registry.attach_relay(self.session.call_id, self.connection)
                self.connection.commit()
        except BaseException:
            self.connection._rollback_activation()
            raise
        self.committed = True
        return True

    async def retire_previous(self):
        if not self.committed:
            raise RuntimeError("The browser answer has not been committed")
        self.source.audio_leg.enable_reports()
        for descriptor in (self.preanswered, self.previous_media):
            if descriptor is not None and descriptor is not self.media:
                release_media_reservation(descriptor)
        if self.previous_relay is not None and self.previous_relay is not self.connection:
            await self.previous_relay.stop()

    async def rollback(self):
        if self.discarded:
            return
        self.discarded = True

        async def discard():
            try:
                await self.connection.rollback()
            finally:
                await _discard_unused_local_streams(self.registry, self.session.call_id,
                    self.created, protected_owners=self.protected_owners)

        await async_wait_for_cleanup(asyncio.create_task(discard(),
            name="voip-browser-answer-rollback"))


async def prepare_browser_answer_media(hass, session, invite, *, local_ip,
                                      endpoint_id, media_client_id="",
                                      accept_video=True, camera_send=False):
    """Stage an initial answer using the exact source's permanent endpoints."""
    registry = require_runtime_data(hass).sip
    token = session.token
    preanswered = registry.resource_for(session.call_id, "preanswered")
    previous_media = registry.resource_for(session.call_id, "softphone_media")
    previous_relay = registry.resource_for(session.call_id, "relay")
    response_already_sent = bool(preanswered is not None
        and preanswered.get("final_response_sent", True))
    source_client = registry.source_sip_client_for(session.call_id)
    wire_id = source_client.dialog_ids.call_id if source_client is not None else invite.call_id
    previous_owner = registry.get_leg_media(session.call_id, wire_id)
    previous_audio = previous_owner.audio if previous_owner is not None else None
    previous_video = previous_owner.video if previous_owner is not None else None
    protected = (previous_owner,) if previous_owner is not None else ()
    created = []
    connection = None
    audio_update = None
    try:
        source = await acquire_incoming_endpoint(hass, session.call_id, invite,
            already_answered=response_already_sent)
        owner = registry.get_leg_media(session.call_id, source.owner_leg_id)
        audio = source.audio_leg
        if previous_audio is None:
            created.append((source.owner_leg_id, owner, "audio", audio))
        desired = (constrained_video_direction(invite.video_format.direction,
            allow_send=bool(camera_send and browser_video_send_supported(invite.video_format)
                and not invite.remote_video_connection_held))
            if accept_video and invite.video_format is not None else "inactive")
        direction = str(preanswered.get("video_direction") or "inactive") if response_already_sent else desired
        stream = previous_video
        video_failure = str((preanswered or {}).get("video_failure_reason") or "")
        negotiated_video = bool(invite.video_format is not None and (accept_video or response_already_sent))
        if negotiated_video and stream is None:
            try:
                stream = acquire_leg_video(hass, session.call_id, source.owner_leg_id)
                created.append((source.owner_leg_id, owner, "video", stream))
            except (OSError, RuntimeError) as error:
                if response_already_sent:
                    raise
                _LOGGER.warning("SIP browser video unavailable, answering audio-only: %s", error)
                negotiated_video = False
                direction = "inactive"
                video_failure = "local_video_resources_unavailable"
        video_port = stream.local_port if negotiated_video and stream is not None else 0
        answer = "" if response_already_sent else build_answer_directional(
            local_ip, local_ip, audio.local_port, invite.send_format, invite.recv_format,
            recv_formats=invite.recv_formats, send_formats=invite.send_formats,
            audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp,
            dtmf_direction=getattr(invite, "dtmf_direction", None),
            video_port=video_port, video_format=invite.answer_video_format if video_port else None,
            video_direction=direction)
        accepted = invite if response_already_sent else answered_media_contract(invite, answer)
        peer = invite_video_rtp_peer(accepted) if video_port else None
        hold = None
        if stream is not None:
            if peer is None:
                previous_peer = video_leg(stream).peer
                if previous_peer is None and invite.video_format is not None:
                    previous_peer = invite_video_rtp_peer(invite)
                if previous_peer is not None:
                    peer = replace(previous_peer, port=0, rtcp_port=0,
                        advertised_port=0, advertised_rtcp_port=0, connection_held=True,
                        video_format=replace(previous_peer.send_format, direction="inactive"),
                        local_video_format=replace(previous_peer.recv_format, direction="inactive"))
            if peer is not None:
                hold = VideoHoldConnection(stream, peer)
        sender = (stream.state.get("video_sender") if stream is not None else None)
        sender = sender or (preanswered or {}).get("video_rtp_source")
        if sender is None and accepted.video_format is not None:
            sender = RtpSenderState.create(clock_rate=int(accepted.video_format.clock_rate),
                now=asyncio.get_running_loop().time())
        media = {"invite": accepted, "local_rtp_port": audio.local_port,
            "audio_leg": audio, "audio_rtp_source": audio.sender,
            "local_video_rtp_port": video_port, "video_direction": direction,
            "camera_send_authorized": bool(camera_send),
            "video_rtp_socket": stream.rtp_socket if stream is not None else None,
            "video_rtcp_socket": stream.rtcp_socket if stream is not None else None,
            "video_rtp_source": sender,
            "endpoint_id": endpoint_id, "media_client_id": media_client_id,
            "video_failure_reason": video_failure}
        if stream is not None:
            media.update(video_stream=stream, video_leg_id=source.owner_leg_id)
        await audio.start(reporting=False)
        contract = LocalAudioContract.from_negotiated(accepted)
        if audio.contract != contract:
            audio_update = audio.prepare_media_update(contract)
        connection = DirectBrowserConnection(hass, audio, session_call_id=session.call_id,
            endpoint_id=endpoint_id, video_attachment=hold)
        await connection.prepare(allow_detached=True, audio_update=audio_update)
        prepared = PreparedBrowserAnswerMedia(registry, session, token, source, owner,
            connection, media, answer, response_already_sent, desired, preanswered,
            previous_media, previous_relay, created, protected)
        prepared.validate()
        return prepared
    except BaseException:
        async def discard():
            try:
                if connection is not None:
                    await connection.rollback()
                elif audio_update is not None:
                    audio_update.discard()
            finally:
                await _discard_unused_local_streams(registry, session.call_id,
                    created, protected_owners=protected)
        await async_wait_for_cleanup(asyncio.create_task(discard(),
            name="voip-browser-answer-prepare-cleanup"))
        raise
