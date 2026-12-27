# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Browser video WebSocket for the browser phone."""

from __future__ import annotations

from ...drivers.ws.video_receive_state import bind_receive_state

from ...drivers.ws.frame_ports import document_video_port


from ...drivers.ws.participants import find_document_participant


from ...drivers.sip import calls as sip_calls


import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import json
import logging
import struct as struct
import time as time

from aiohttp import WSMsgType, web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from ...core import rtp, sdp
from ..configuration.config import debug_mode, transport_config
from ..configuration.const import CONF_VIDEO_TRANSCODING
from ..diagnostics.media_debug import merge_media_debug
from .media_call_lifetime import active_media_call, listen_for_media_call_end
from ...pbx.call.session import CallToken
from ..media.media_ports import acquire_media_stream, attach_leg_media
from ...core.worker_tasks import WorkerTasks
from .media_ws_session import (
    async_claimed_media_websocket,
    async_wait_for_media_workers,
    async_prepare_media_websocket_request,
)
from ...drivers.ws.video_ws_io import (
    _ByteBudgetQueue as _ByteBudgetQueue,
    _RtpVideoProtocol as _RtpVideoProtocol,
    async_open_video_receiver, async_open_receive_transcoder, detach_video_consumer,
)
from ...drivers.ws.video_rtp_keepalive import run_symmetric_video_keepalive
from ...drivers.ws.video_receive_state import VideoReceiveRoute, VideoReceiveState, video_receive_counters, log_missing_video_rtp
from ...drivers.ws.video_receive import VideoReceiveHooks, VideoReceiveWorkers
from ...drivers.ws.video_receive_generation import VideoGenerationHooks, VideoGenerationUpdates
from ..diagnostics.video_receive_diagnostics import VideoDiagnosticHooks, VideoReceiveDiagnostics
from ...drivers.ws.video_rtcp_worker import VideoRtcpHooks, VideoRtcpWorkers
from ...core.utilities.queue_utils import drain_queue as drain_queue
from ..runtime.entry import (
    call_projection,
    registration_data,
    require_runtime_data,
    sip_endpoint_manager,
)
from ...core.video_rtcp import (
    RtcpError as RtcpError,
    build_fir,
    build_pli,
    build_receiver_compound,
    build_sender_compound,
    parse_compound,
)
from ..media.relay_codecs import RelayCodecs
from ...drivers.ws.video_transcoder import FfmpegVideoTranscoder
from ...core.video_rtp import (
    RtpExtendedSequenceTracker as RtpExtendedSequenceTracker,
    RtpSenderState,
    VideoAccessUnit as VideoAccessUnit,
    split_annex_b as split_annex_b,
)
from ...core.imageattr import constraints_payload
from .phone_views import phone_views
from ...drivers.ws.video_ws_frames import (
    BrowserVideoSender, _MAX_BROWSER_ACCESS_UNIT_BYTES, _MAX_BROWSER_RECEIVE_ACCESS_UNIT_BYTES, _VIDEO_HEADER,
    _VIDEO_RTP_RECEIVE_BURST_PACKETS, _make_video_depacketizer, _video_access_units_to_ws, decode_browser_video_packet,
)
from .websocket_owner import (
    WebSocketOwnerBusyError,
)
from ...drivers.ws.video_receive_state import video_loss_requires_key_frame as _video_loss_requires_key_frame
from ...drivers.ws.video_codec_session import VideoCodecSession as _VideoMediaSession
from ...drivers.ws.video_receive_state import sync_video_reorder_counters as _sync_video_reorder_counters
from ...drivers.ws.video_jpeg_normalizer import BrowserJpegNormalizer as _BrowserJpegNormalizer


_LOGGER = logging.getLogger(__name__)
_VIDEO_OWNER_HANDOFF_TIMEOUT = 5.0
_VIDEO_ACCESS_UNIT_QUEUE = 3
_VIDEO_ACCESS_UNIT_QUEUE_BYTES = 4 * 1024 * 1024
_VIDEO_RTP_PACKET_QUEUE = 256
_VIDEO_RTP_QUEUE_BYTES = 2 * 1024 * 1024
_VIDEO_RTCP_PACKET_QUEUE = 64
_VIDEO_RTCP_QUEUE_BYTES = 256 * 1024
# Do not introduce a private RTP MTU contract. The queue byte budget below is
# the memory backstop; this ceiling only rejects datagrams that cannot be valid
# UDP payloads.
_MAX_VIDEO_DATAGRAM_BYTES = 65_507
_RTCP_REPORT_INTERVAL = 5.0
_KEYFRAME_FEEDBACK_INTERVAL = 1.0
_SYMMETRIC_RTP_KEEPALIVE_INTERVAL = 0.25
_SYMMETRIC_RTP_KEEPALIVE_ATTEMPTS = 8
_SYMMETRIC_RTP_REFRESH_INTERVAL = 15.0


def _transcoder_format_signature(
    video_format: sdp.RtpVideoFormat,
) -> tuple[object, ...]:
    """Return the immutable RTP/codec contract frozen into FFmpeg's SDP."""

    return (
        int(video_format.payload_type),
        str(video_format.encoding).upper(),
        int(video_format.clock_rate),
        str(video_format.transport_profile).upper(),
        str(video_format.profile_level_id).lower(),
        int(video_format.packetization_mode),
        bool(video_format.level_asymmetry_allowed),
        str(video_format.sprop_parameter_sets),
        str(video_format.fmtp),
    )


def _video_pipeline_signature(session: _VideoMediaSession) -> tuple[object, ...]:
    """Describe resources that cannot be replaced inside a live WebSocket.

    Direct browser codecs share the same RTP/access-unit pipeline and can be
    rebuilt in place.  FFmpeg, its loopback transport, and the selected input
    SDP are fixed at process startup, so entering/leaving transcoding or
    changing its input contract requires an ownership-safe WebSocket restart.
    """

    if not session.requires_receive_transcoding:
        return (
            "direct",
            int(session.send_video_format.clock_rate),
            int(session.recv_video_format.clock_rate),
        )
    return (
        "transcode",
        _transcoder_format_signature(session.recv_video_format),
        _transcoder_format_signature(session.browser_receive_format),
    )


@dataclass(slots=True)
class _FrameVideoSession:
    call_id: str
    endpoint_id: str
    document_id: str
    participant_id: str
    call_token: CallToken
    port: object
    descriptor: dict
    relation: object


class VoipVideoWebSocketView(HomeAssistantView):
    """Expose the negotiated SIP video media to one authenticated HA card."""

    url = "/api/voip_stack/video_ws"
    name = "api:voip_stack:video_ws"
    requires_auth = True

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        prepared = await async_prepare_media_websocket_request(
            request,
            active_session_resolver=lambda hass, endpoint_id: _active_video_session(
                hass, endpoint_id, document_id=str(request.query.get("client_id") or ""),
                call_id=str(request.query.get("call_id") or "")),
            missing_dialog_text="Browser phone has no matching video dialog",
        )
        context = prepared.context
        hass: HomeAssistant = context.hass
        endpoint_id = context.endpoint_id

        try:
            async with async_claimed_media_websocket(
                request,
                context,
                prepared.registry,
                channel="video",
                max_msg_size=(_MAX_BROWSER_ACCESS_UNIT_BYTES + _VIDEO_HEADER.size),
                timeout=_VIDEO_OWNER_HANDOFF_TIMEOUT,
                publish_state=lambda: phone_views(hass).publish(endpoint_id=endpoint_id),
            ) as claimed:
                ws = claimed.websocket
                media_owner = claimed.media_session
                session = prepared.resolve_current()
                assert session is not None
                call = prepared.registry.get_session(session.call_id)
                generation = call.generation if call is not None else None
                if not await claimed.prepare(request):
                    return ws
                if (call is None or not call.live
                        or call_projection(hass) is not prepared.registry
                        or prepared.registry.get_session(session.call_id) is not call
                        or call.generation != generation
                        or media_owner.owners.get(media_owner.owner_key) is not claimed.owner
                        or claimed.owner.handoff_requested.is_set()
                        or media_owner.media.shutdown.is_set()):
                    await ws.close(code=1008, message=b"video call changed before attachment")
                    return ws
                try:
                    session = prepared.resolve_current()
                except web.HTTPException:
                    await ws.close(code=1008, message=b"video media changed before attachment")
                    return ws
                assert session is not None
                if isinstance(session, _FrameVideoSession):
                    await _run_frame_video_session(hass, ws, session,
                        document_owner=claimed.owner, on_ready=media_owner.media_ready)
                    return ws
                _bind_video_stream(hass, session)
                await _run_video_session(
                    hass,
                    ws,
                    session,
                    request.transport,
                    endpoint_id=endpoint_id,
                    on_ready=media_owner.media_ready,
                )
        except WebSocketOwnerBusyError as err:
            raise web.HTTPConflict(
                text="Browser phone video is already attached"
            ) from err
        return claimed.websocket


def async_register_video_ws_view(hass: HomeAssistant) -> None:
    registration = registration_data(hass)
    if registration.video_view:
        return
    hass.http.register_view(VoipVideoWebSocketView)
    registration.video_view = True
    _LOGGER.info("SIP video websocket ready on %s", VoipVideoWebSocketView.url)


def _active_video_session(
    hass: HomeAssistant,
    endpoint_id: str,
    *, document_id: str = "", call_id: str = "",
) -> _VideoMediaSession | _FrameVideoSession | None:
    active = active_media_call(hass, endpoint_id, document_id=document_id, call_id=call_id)
    if active is None:
        return None
    call_id = active.call_id
    registry = active.registry
    config = transport_config(hass)
    transcode = bool(config.get(CONF_VIDEO_TRANSCODING, False))
    debug = debug_mode(hass)
    endpoint = sip_endpoint_manager(hass)

    from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
    from ...drivers.ws.camera import camera_send_authorized
    call = registry.get_session(registry.resolve_session_id(call_id))
    if call is None or not call.live:
        return None
    item = browser_media_descriptor(registry, call_id, endpoint_id, document_id=document_id)
    if item is not None:
        if (port := item.get("frame_video")) is not None:
            relation = item.get("native_video")
            if (relation is None or not relation.current or port.closed or port.quiesced
                    or port.direction == "inactive"
                    or document_video_port(active.participant) is not port
                    or active.participant.media_client_id != document_id):
                return None
            return _FrameVideoSession(call_id, endpoint_id, document_id,
                active.participant.leg_id, call.token, port, item, relation)
        invite = item.get("invite")
        video_format = getattr(invite, "video_format", None)
        local_port = int(item.get("local_video_rtp_port") or 0)
        if invite is not None and video_format is not None and local_port:
            source_client = sip_calls.source_sip_client_for(registry, call_id)
            rtp_source = item.get("video_rtp_source")
            if not isinstance(rtp_source, RtpSenderState):
                rtp_source = RtpSenderState.create(
                    clock_rate=int(video_format.clock_rate),
                    now=asyncio.get_running_loop().time(),
                )
                item["video_rtp_source"] = rtp_source
            return _VideoMediaSession(
                call_id=call_id,
                call_token=call.token,
                endpoint_id=endpoint_id, document_id=document_id,
                participant_id=active.participant.leg_id,
                local_rtp_port=local_port,
                remote_rtp_host=str(invite.remote_video_rtp_host),
                remote_rtp_port=int(invite.remote_video_rtp_port),
                remote_rtcp_host=str(
                    invite.remote_video_rtcp_host or invite.remote_video_rtp_host
                ),
                remote_rtcp_port=int(
                    invite.remote_video_rtcp_port
                    or int(invite.remote_video_rtp_port) + 1
                ),
                remote_rtcp_mux=bool(invite.remote_video_rtcp_mux),
                video_format=video_format,
                local_video_format=getattr(invite, "recv_video_format", video_format),
                recv_video_formats=tuple(getattr(invite, "recv_video_formats", ())),
                send_video_formats=tuple(getattr(invite, "send_video_formats", ())),
                local_direction=str(
                    item.get("video_direction")
                    or getattr(invite, "local_video_direction", "")
                    or "inactive"
                ),
                signaling_host=str(invite.source_host),
                remote_video_payload_types=tuple(invite.remote_video_payload_types),
                remote_connection_held=bool(invite.remote_video_connection_held),
                camera_send_enabled=camera_send_authorized(call, endpoint_id,
                    item.get("camera_send_authorized"), owner=item),
                transcoding_enabled=transcode,
                debug_mode=debug,
                rtp_source=rtp_source,
                rtp_socket=item.get("video_rtp_socket"),
                rtcp_socket=item.get("video_rtcp_socket"),
                request_remote_keyframe=(
                    source_client.request_video_keyframe if source_client is not None
                    else (lambda: endpoint.async_request_video_keyframe(call_id))
                    if endpoint is not None
                    else None
                ),
            )
    if item is None and (call is None or endpoint_id not in {
            call.participants.endpoint_id, call.participants.source_endpoint_id}):
        return None
    client = sip_calls.sip_client_for(registry, call_id)
    dialog = client.dialog if client is not None else None
    if dialog is None or dialog.video_format is None or not dialog.local_video_rtp_port:
        return None
    rtp_source = getattr(client, "video_rtp_source", None)
    if not isinstance(rtp_source, RtpSenderState):
        rtp_source = RtpSenderState.create(
            clock_rate=int(dialog.video_format.clock_rate),
            now=asyncio.get_running_loop().time(),
        )
        client.video_rtp_source = rtp_source
    return _VideoMediaSession(
        call_id=call_id,
        call_token=call.token,
        endpoint_id=endpoint_id, document_id=document_id,
        participant_id=active.participant.leg_id,
        local_rtp_port=int(dialog.local_video_rtp_port),
        remote_rtp_host=str(dialog.remote_video_rtp_host),
        remote_rtp_port=int(dialog.remote_video_rtp_port),
        remote_rtcp_host=str(
            dialog.remote_video_rtcp_host or dialog.remote_video_rtp_host
        ),
        remote_rtcp_port=int(
            dialog.remote_video_rtcp_port or int(dialog.remote_video_rtp_port) + 1
        ),
        remote_rtcp_mux=bool(dialog.remote_video_rtcp_mux),
        video_format=dialog.video_format,
        local_video_format=dialog.recv_video_format,
        recv_video_formats=tuple(getattr(dialog, "recv_video_formats", ())),
        send_video_formats=tuple(getattr(dialog, "send_video_formats", ())),
        local_direction=str(dialog.local_video_direction or "inactive"),
        signaling_host=str(dialog.signaling_host or dialog.remote_host),
        remote_video_payload_types=tuple(dialog.remote_video_payload_types),
        remote_connection_held=bool(dialog.remote_video_connection_held),
        camera_send_enabled=camera_send_authorized(call, endpoint_id,
            False, owner=client),
        transcoding_enabled=transcode,
        debug_mode=debug,
        rtp_source=rtp_source,
        rtp_socket=client.video_rtp_socket,
        rtcp_socket=client.video_rtcp_socket,
        request_remote_keyframe=client.request_video_keyframe,
    )


def _bind_video_stream(hass: HomeAssistant, session: _VideoMediaSession) -> None:
    """Resolve the permanent signaling-leg owner before attaching any reader."""

    registry = call_projection(hass)
    if registry is None:
        raise RuntimeError("The video signaling leg is unavailable")
    call = registry.get_session(registry.resolve_session_id(session.call_id))
    if (call is None or not call.live
            or session.call_token is not None and not call.owns(session.call_token)):
        raise RuntimeError("The video call generation changed before attachment")
    from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
    item = browser_media_descriptor(registry, session.call_id, session.endpoint_id,
        document_id=session.document_id)
    # A preanswered resource may exist without owning this video's contract;
    # _active_video_session then resolves the outbound client's descriptors.
    media_owns_video = isinstance(item, dict) and (
        (getattr(item.get("invite"), "video_format", None) is not None
         and item.get("local_video_rtp_port"))
        or any(descriptor is not None and item.get(name) is descriptor for name, descriptor in (
            ("video_rtp_socket", session.rtp_socket), ("video_rtcp_socket", session.rtcp_socket)))
    )
    if media_owns_video:
        owned = (item.get("video_rtp_socket"), item.get("video_rtcp_socket"))
        reservation = item.get("video_rtp_reservation") or item.get("rtp_reservation")
        stream = item.get("video_stream")
        source_client = sip_calls.source_sip_client_for(registry, session.call_id)
        source_leg = sip_calls.client_leg_for(registry, source_client, call_id=session.call_id)
        if source_client is not None and source_leg is None:
            raise RuntimeError("The source video signaling leg has ended")
        leg_id = source_leg.leg_id if source_leg is not None else session.call_id
        if item.get("video_leg_id"):
            leg_id = item["video_leg_id"]
    else:
        client = sip_calls.sip_client_for(registry, session.call_id)
        client_leg = sip_calls.client_leg_for(registry, client, call_id=session.call_id)
        if client_leg is None:
            raise RuntimeError("The video signaling leg has ended")
        owned = (client.video_rtp_socket, client.video_rtcp_socket)
        reservation = client.media_reservation
        stream = getattr(client, "video_stream", None)
        leg_id = client_leg.leg_id
    if any(expected is not current for expected, current in zip(
            (session.rtp_socket, session.rtcp_socket), owned, strict=True)):
        raise RuntimeError("video socket owner changed before attachment")
    if stream is None:
        stream = acquire_media_stream(hass, session.local_rtp_port,
            reservation=reservation, rtp_socket=owned[0], rtcp_socket=owned[1])
    if stream.closed or stream.local_port != int(session.local_rtp_port):
        raise RuntimeError("The video signaling leg changed before attachment")
    attach_leg_media(hass, session.call_id, leg_id, "video", stream)
    if media_owns_video:
        item["video_stream"] = stream
    else:
        client.video_stream = stream
    session.media_stream = stream
    from ...core.media.rtp_peer import VideoRtpPeer
    from ...drivers.sip.video_media_leg import video_leg
    leg = video_leg(stream)
    peer = VideoRtpPeer(host=session.remote_rtp_host, port=session.remote_rtp_port,
        rtcp_host=session.remote_rtcp_host, rtcp_port=session.remote_rtcp_port,
        signaling_host=session.signaling_host, video_format=session.send_video_format,
        local_video_format=session.recv_video_format, recv_formats=session.recv_video_formats,
        send_formats=session.send_video_formats,
        connection_held=session.remote_connection_held)
    leg.accept(leg.retained_peer(peer))
    if "video_sender" in stream.state:
        session.rtp_source = stream.state["video_sender"]
    elif session.rtp_source is not None:
        stream.state["video_sender"] = session.rtp_source


async def _run_frame_video_session(hass, ws, session, *, document_owner, on_ready=None):
    """Use the existing encoded browser envelope on one authorized frame port."""
    from ...pbx.bridge.media_leg import StaleMediaConnection
    from ...drivers.ws.browser_media_descriptor import browser_media_owner_key
    runtime = require_runtime_data(hass)
    registry = runtime.sip
    call = registry.get_session(session.call_id)
    participant = (find_document_participant(call, session.endpoint_id,
        media_client_id=session.document_id, leg_id=session.participant_id) if call is not None else None)
    port = session.port
    grant = (call.controllers.document_grant_for(participant.leg_id)
        if call is not None and participant is not None else None)
    owners = runtime.media.owners_for("video")
    owner_key = browser_media_owner_key(registry, session.call_id,
        session.endpoint_id, session.document_id)

    def current():
        return (call is not None and registry.get_session(session.call_id) is call
            and call.owns(session.call_token)
            and participant is not None and call.legs.get(participant.leg_id) is participant
            and document_video_port(participant) is port
            and participant.media_client_id == document_owner.client_id == session.document_id
            and grant is not None and call.controllers.document_grant_for(participant.leg_id) is grant
            and grant.leg is participant and grant.document_id == session.document_id
            and grant.user_id == document_owner.user_id
            and owners.get(owner_key) is document_owner)

    if not current():
        await ws.close(code=1008, message=b"Document video participation changed")
        return
    lease = port.acquire_document(document_owner, is_current=current)
    send_lock = asyncio.Lock()

    def negotiation(**extra):
        format_payload = port.input_format.payload()
        return {"state": "in_call", "call_id": session.call_id, **format_payload,
            "send": port.input_format.payload(), "receive": port.output_format.payload(),
            "source_format": port.output_format.wire_token(), "direction": port.direction,
            "can_send": port.document_can_send, "can_receive": port.document_can_receive,
            "camera_send_enabled": port.document_can_send, "remote_connection_held": False,
            "transcoding_enabled": False, "media_transport": "websocket",
            "media_generation": port.media_generation, "debug": debug_mode(hass), **extra}

    published_generation = port.media_generation

    async def publish_contract():
        nonlocal published_generation
        if published_generation != port.media_generation:
            published_generation = port.media_generation
            await ws.send_json(negotiation(type="media_update",
                receive_switch=published_generation == port.receive_switch_generation))

    async def send_frames():
        while lease.current:
            frame = await lease.receive()
            if lease.current and port.document_can_receive:
                generation = port.media_generation
                async with send_lock:
                    # Frame and control queues have separate consumers. Always
                    # serialize the new contract before its first coded picture.
                    await publish_contract()
                    if lease.current and generation == port.media_generation:
                        await ws.send_bytes(frame)

    async def send_controls():
        while lease.current:
            message = await lease.receive_control()
            async with send_lock:
                if message.get("type") == "media_update":
                    await publish_contract()
                else:
                    await ws.send_json(message)

    async def read_frames():
        burst = 0
        async for message in ws:
            burst += 1
            if burst >= _VIDEO_RTP_RECEIVE_BURST_PACKETS:
                burst = 0
                await asyncio.sleep(0)
            if not lease.current:
                return
            if message.type == WSMsgType.BINARY:
                try:
                    lease.send(bytes(message.data))
                except ValueError:
                    port.dropped_frames += 1
            elif message.type == WSMsgType.TEXT:
                try:
                    control = json.loads(message.data) if len(str(message.data)) <= 256 else {}
                    if isinstance(control, dict) and control.get("type") in {"request_key_frame", "tx_epoch"}:
                        lease.send_control(control["type"])
                except (TypeError, ValueError):
                    port.dropped_frames += 1
            elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                return

    ended, remove_listener = listen_for_media_call_end(hass, session.call_id,
        session.endpoint_id, token=session.call_token, document_id=session.document_id,
        leg_id=session.participant_id)
    workers = WorkerTasks()
    try:
        await ws.send_json(negotiation())
        if on_ready is not None:
            on_ready()
        workers.start(send_frames(), name="voip-document-video-output")
        workers.start(send_controls(), name="voip-document-video-control")
        workers.start(read_frames(), name="voip-document-video-input")
        workers.start(ended.wait(), name="voip-document-video-call-end")
        workers.start(lease.released.wait(), name="voip-document-video-release")
        workers.start(document_owner.handoff_requested.wait(), name="voip-document-video-handoff")
        done = await workers.first()
        for task in done:
            if not task.cancelled():
                try:
                    task.result()
                except StaleMediaConnection:
                    pass
    finally:
        lease.release()
        remove_listener()
        try:
            await workers.close()
        finally:
            ws.force_close()




def _video_format_payload(
    video_format: sdp.RtpVideoFormat,
) -> dict[str, object]:
    payload = {
        "codec": video_format.browser_codec,
        "encoding": video_format.encoding,
        "clock_rate": video_format.clock_rate,
        "payload_type": video_format.payload_type,
        "fmtp": video_format.fmtp,
        "profile_level_id": video_format.profile_level_id,
        "packetization_mode": video_format.packetization_mode,
        "max_framerate": video_format.max_framerate,
        "format": video_format.wire_token(),
    }
    if video_format.encoding == "JPEG" and video_format.image_attributes is not None:
        payload["image_attributes"] = constraints_payload(video_format.image_attributes)
    return payload


def _video_negotiation_payload(
    session: _VideoMediaSession,
    *,
    message_type: str = "",
) -> dict[str, object]:
    current_browser_receive = session.browser_receive_format
    current_browser_send = session.browser_send_format
    source = session.active_receive_format or session.recv_video_format
    payload: dict[str, object] = {
        "state": "in_call",
        "call_id": session.call_id,
        "send": _video_format_payload(current_browser_send),
        "receive": _video_format_payload(current_browser_receive),
        "source_format": source.wire_token(),
        "sip_send_format": session.send_video_format.wire_token(),
        "sip_receive_format": source.wire_token(),
        "direction": session.local_direction,
        "can_send": session.can_send,
        "can_receive": session.can_receive,
        "remote_connection_held": session.remote_connection_held,
        "camera_send_enabled": session.camera_send_enabled,
        "transcoding_enabled": session.transcoding_enabled,
        "debug": session.debug_mode,
        "media_generation": session.media_generation,
    }
    if message_type:
        payload["type"] = message_type
    return payload


def _sync_video_protocol_drop_counters(
    counters: dict[str, int],
    protocol: _RtpVideoProtocol,
    rtcp_protocol: _RtpVideoProtocol,
    transcode_protocol: _RtpVideoProtocol | None,
) -> None:
    """Project pre-queue filtering without double-counting snapshots."""

    rtp_protocols = [protocol]
    if transcode_protocol is not None:
        rtp_protocols.append(transcode_protocol)
    for candidate in rtp_protocols:
        queue_drops, source_drops, size_drops = candidate.take_drop_counts()
        counters["video_rtp_drop_queue"] += queue_drops
        counters["video_drop_addr"] += source_drops
        counters["video_drop_error"] += size_drops
    queue_drops, source_drops, size_drops = rtcp_protocol.take_drop_counts()
    counters["video_rtcp_drop_queue"] += queue_drops
    counters["video_rtcp_drop_addr"] += source_drops
    counters["video_rtcp_drop_error"] += size_drops


def _observe_nonfatal_video_task(
    task: asyncio.Task,
    *,
    counter: str,
    counters: dict[str, int],
    session: _VideoMediaSession,
    store_counters: Callable[[], None],
) -> None:
    if task.cancelled():
        return
    error = task.exception()
    if error is None:
        return
    counters[counter] += 1
    _LOGGER.warning(
        "Browser phone non-fatal video task stopped call_id=%s task=%s error=%s",
        session.call_id,
        task.get_name(),
        error,
    )
    store_counters()


async def _run_video_session(
    hass: HomeAssistant,
    ws: web.WebSocketResponse,
    session: _VideoMediaSession,
    websocket_transport: asyncio.BaseTransport | None = None,
    *,
    endpoint_id: str,
    on_ready=None,
) -> None:
    route = VideoReceiveRoute.from_session(session)

    def rtp_source_allowed(host: str) -> bool:
        return host in {
            str(session.remote_rtp_host),
            str(session.signaling_host),
            route.remote_host,
        }

    queue = _ByteBudgetQueue(
        maxsize=_VIDEO_RTP_PACKET_QUEUE,
        max_bytes=_VIDEO_RTP_QUEUE_BYTES,
        item_size=lambda item: len(item[0]),
    )
    protocol = _RtpVideoProtocol(
        queue,
        source_allowed=rtp_source_allowed,
        min_datagram_bytes=rtp.RTP_HEADER_SIZE,
    )
    rtcp_queue = _ByteBudgetQueue(
        maxsize=_VIDEO_RTCP_PACKET_QUEUE,
        max_bytes=_VIDEO_RTCP_QUEUE_BYTES,
        item_size=lambda item: len(item[0]),
    )
    rtcp_protocol = _RtpVideoProtocol(
        rtcp_queue,
        source_allowed=lambda host: host in {
            str(session.remote_rtp_host), str(session.remote_rtcp_host),
            str(session.signaling_host), route.remote_host, route.remote_rtcp_host,
        },
        min_datagram_bytes=4,
    )
    loop = asyncio.get_running_loop()
    transport: asyncio.DatagramTransport | None = None

    try:
        transport = await async_open_video_receiver(session, protocol, rtcp_protocol)
    except asyncio.CancelledError:
        detach_video_consumer(session)
        raise
    except (OSError, RuntimeError, ValueError) as err:
        detach_video_consumer(session)
        _LOGGER.warning(
            "Browser phone video websocket rejected call_id=%s local_rtp=%s: %s",
            session.call_id,
            session.local_rtp_port,
            err,
        )
        await ws.close(code=1013, message=b"video RTP port already in use")
        return
    except BaseException:
        detach_video_consumer(session)
        raise

    assert transport is not None

    browser_format = session.browser_receive_format
    media_queue = queue
    transcode_transport: asyncio.DatagramTransport | None = None
    transcode_protocol: _RtpVideoProtocol | None = None
    transcoder: FfmpegVideoTranscoder | None = None
    jpeg_normalizer: _BrowserJpegNormalizer | None = None

    def close_setup_io() -> None:
        """Release I/O before awaiting potentially slow codec shutdown."""
        detach_video_consumer(session)
        if transcode_transport is not None:
            transcode_transport.close()

    async def close_setup_resources() -> None:
        """Release media acquired before the long-lived task guard exists."""
        close_setup_io()
        if transcoder is not None:
            await transcoder.async_close()
        if jpeg_normalizer is not None:
            await jpeg_normalizer.async_close()

    pending = session.media_stream.state.pop("browser_video_pipeline", None)
    if pending is not None:
        session.media_stream.resources.pop("browser_video_pipeline", None)
    if pending is not None and (not session.requires_receive_transcoding
            or pending[0] != _video_pipeline_signature(session)):
        from ...drivers.ws.video_receive_generation import close_receive_pipeline
        try:
            await close_receive_pipeline(pending[1])
        except BaseException:
            await close_setup_resources()
            raise
        pending = None
    if session.requires_receive_transcoding:
        try:
            if pending is not None:
                pipeline = pending[1]
            else:
                pipeline = await async_open_receive_transcoder(
                    RelayCodecs(hass), session, transcoder_factory=FfmpegVideoTranscoder,
                    max_packets=_VIDEO_RTP_PACKET_QUEUE, max_bytes=_VIDEO_RTP_QUEUE_BYTES,
                    close_parent_io=close_setup_io,
                )
            transcode_transport = pipeline.transport
            transcode_protocol = pipeline.protocol
            transcoder = pipeline.transcoder
            transcode_queue = pipeline.queue
        except asyncio.CancelledError:
            await close_setup_resources()
            raise
        except Exception as err:  # noqa: BLE001 - video failure must leave audio/call control alive.
            await close_setup_resources()
            with contextlib.suppress(ConnectionError, RuntimeError):
                await ws.send_json({"error": str(err)})
            await ws.close(code=1013, message=b"video transcode unavailable")
            return
        media_queue = transcode_queue

    closed = asyncio.Event()
    keepalive_updated = asyncio.Event()
    ws_send_lock = asyncio.Lock()
    # Browser AUs and RFC 6263 keepalives share one RTP source.  Serialize the
    # sequence/timestamp mutation while leaving JPEG normalization outside this
    # lock so call control and teardown never wait on FFmpeg.
    rtp_send_lock = asyncio.Lock()
    rtp_source = session.rtp_source or RtpSenderState.create(
        clock_rate=int(session.send_video_format.clock_rate),
        now=loop.time(),
    )
    session.rtp_source = rtp_source
    session.media_stream.state["video_sender"] = rtp_source
    from ...drivers.sip.video_media_leg import video_leg
    video_leg(session.media_stream).receiver_ssrc = rtp_source.ssrc
    accepted_peer = video_leg(session.media_stream).peer
    if accepted_peer is not None:
        route.remote_host, route.remote_port = accepted_peer.host, accepted_peer.port
        route.remote_rtcp_host, route.remote_rtcp_port = accepted_peer.rtcp_host, accepted_peer.rtcp_port
        route.latched_ssrc = accepted_peer.rx_ssrc
        if accepted_peer.rx_ssrc is not None:
            route.latched_source = (accepted_peer.host, accepted_peer.port)
        if accepted_peer.rtcp_source_port is not None:
            route.latched_rtcp_source = (accepted_peer.rtcp_host, accepted_peer.rtcp_source_port)
    sender = BrowserVideoSender(rtp_source, transport, rtp_send_lock, route.rtp_destination, loop)
    ssrc = sender.ssrc
    outbound_clock = rtp_source.clock
    outbound_clock.reset_browser()
    registry = call_projection(hass)
    cached_parameter_sets: tuple[bytes, ...] = ()
    if registry is not None:
        cached_parameter_sets = (
            registry.artifact_for(session.call_id, "video_parameter_sets") or ()
        )
    depacketizer = _make_video_depacketizer(
        session.call_id,
        browser_format,
        registry,
        cached_parameter_sets,
    )
    access_units = _ByteBudgetQueue(
        maxsize=_VIDEO_ACCESS_UNIT_QUEUE,
        max_bytes=_VIDEO_ACCESS_UNIT_QUEUE_BYTES,
        item_size=lambda item: len(item.data),
    )
    rtcp_transport = session.media_stream.rtcp_transport
    counters = video_receive_counters(int(rtp_source.keepalives))
    state = VideoReceiveState(route, browser_format, depacketizer,
        int(session.media_generation), _video_pipeline_signature(session), counters)
    bind_receive_state(session.media_stream, session, state)
    diagnostics = VideoReceiveDiagnostics(hass, endpoint_id, session, state,
        protocol, rtcp_protocol, transcode_protocol, loop,
        VideoDiagnosticHooks(phone_views(hass).diagnostics, debug_mode, merge_media_debug,
            phone_views(hass).publish, _sync_video_protocol_drop_counters))
    store_counters = diagnostics.store_counters

    async def prepare_pipeline(candidate):
        return await async_open_receive_transcoder(RelayCodecs(hass), candidate,
            transcoder_factory=FfmpegVideoTranscoder,
            max_packets=_VIDEO_RTP_PACKET_QUEUE, max_bytes=_VIDEO_RTP_QUEUE_BYTES)

    updates = VideoGenerationUpdates(session, state, registry, cached_parameter_sets,
        queue, media_queue, access_units, ws, ws_send_lock, rtp_send_lock,
        outbound_clock, closed, keepalive_updated, store_counters,
        VideoGenerationHooks(_video_pipeline_signature, _video_negotiation_payload, _make_video_depacketizer,
            prepare_pipeline))
    session.generation_updates = updates
    feedback = VideoRtcpWorkers(session, state, ssrc, outbound_clock, ws, ws_send_lock,
        closed, rtcp_queue, store_counters,
        VideoRtcpHooks(build_pli, build_fir, build_receiver_compound, build_sender_compound, parse_compound),
        loop, _RTCP_REPORT_INTERVAL, _KEYFRAME_FEEDBACK_INTERVAL, _VIDEO_RTP_RECEIVE_BURST_PACKETS)
    receiver = VideoReceiveWorkers(session, state, queue, media_queue, access_units,
        closed, registry, transcoder, updates.refresh, feedback.request_key_frame, store_counters,
        VideoReceiveHooks(decode_browser_video_packet, _video_loss_requires_key_frame, _sync_video_reorder_counters),
        _MAX_BROWSER_RECEIVE_ACCESS_UNIT_BYTES, _VIDEO_RTP_RECEIVE_BURST_PACKETS)
    if accepted_peer is not None:
        receiver.receive_state = accepted_peer.receive_state
        receiver.receive_generation = state.applied_media_generation
    session.media_stream.state["video_browser_receiver"] = receiver

    def stream_changed():
        # Called synchronously after a common connection swap. In-flight
        # packetizers recheck generation before writing their next datagram.
        sender.transport = session.media_stream.rtp_transport
        feedback.transport = session.media_stream.rtcp_transport
        sender.source = session.rtp_source
        sender.sequence, sender.ssrc = session.rtp_source.sequence, session.rtp_source.ssrc
        feedback.ssrc = sender.ssrc
        feedback.outbound_clock = session.rtp_source.clock
        updates.outbound_clock = session.rtp_source.clock
        bind_receive_state(session.media_stream, session, state)
        session.media_stream.state["video_browser_receiver"] = receiver
        keepalive_updated.set()
    session.on_media_stream_changed = stream_changed
    jpeg_normalizer = _BrowserJpegNormalizer(RelayCodecs(hass), session, counters)

    try:
        await ws.send_json(_video_negotiation_payload(session))
    except asyncio.CancelledError:
        await close_setup_resources()
        raise
    except (ConnectionError, RuntimeError):
        await close_setup_resources()
        return
    except BaseException:
        await close_setup_resources()
        raise
    active_sessions = require_runtime_data(hass).media.sessions_for("video")
    active_key = (session.call_id, endpoint_id)
    active_sessions[active_key] = session
    _LOGGER.debug(
        "Browser phone video websocket attached call_id=%s local_rtp=%s remote=%s:%s format=%s direction=%s",
        session.call_id,
        session.local_rtp_port,
        session.remote_rtp_host,
        session.remote_rtp_port,
        (
            f"tx={session.send_video_format.wire_token()} "
            f"rx={session.recv_video_format.wire_token()}"
        ),
        session.local_direction,
    )
    feedback.transport = rtcp_transport

    call_ended, remove_call_listener = listen_for_media_call_end(
        hass, session.call_id, endpoint_id, token=session.call_token
    )


    workers = WorkerTasks()
    try:
        rx_task = workers.start(receiver.rtp_to_access_units(), name="voip-video-access-input")
        ws_task = workers.start(
            _video_access_units_to_ws(ws, closed, access_units, ws_send_lock,
                media_current=lambda: session.media_current, state=state,
                negotiation=lambda: _video_negotiation_payload(session, message_type="media_update")),
            name="voip-video-access-output"
        )
        rtcp_task = workers.start(
            feedback.rtcp_reports(), name=f"voip-video-rtcp-{session.call_id}"
        )
        rtcp_input_task = workers.start(feedback.rtcp_to_browser_feedback(), name="voip-video-rtcp-input")
        lifetime_task = workers.start(call_ended.wait(), name="voip-video-call-end")
        update_task = workers.start(updates.run(), name="voip-video-updates")
        browser_task = workers.start(sender.run(
            ws, session, closed=closed, call_ended=call_ended, counters=counters,
            refresh_media_state=updates.refresh, request_key_frame=feedback.request_key_frame,
            store_counters=store_counters, jpeg_normalizer=jpeg_normalizer,
        ), name="voip-video-browser-input")
        keepalive_task = workers.start(
            run_symmetric_video_keepalive(
                session, closed=closed, keepalive_updated=keepalive_updated,
                counters=counters, sender=sender, rtp_send_lock=rtp_send_lock,
                rtp_source=rtp_source, transport=transport,
                destination=route.rtp_destination, store_counters=store_counters,
                probe_interval=_SYMMETRIC_RTP_KEEPALIVE_INTERVAL,
                probe_attempts=_SYMMETRIC_RTP_KEEPALIVE_ATTEMPTS,
                refresh_interval=_SYMMETRIC_RTP_REFRESH_INTERVAL,
            ), name=f"voip-video-keepalive-{session.call_id}"
        )

        rtcp_task.add_done_callback(
            lambda task: _observe_nonfatal_video_task(
                task,
                counter="video_rtcp_task_errors",
                counters=counters,
                session=session,
                store_counters=store_counters,
            )
        )
        keepalive_task.add_done_callback(
            lambda task: _observe_nonfatal_video_task(
                task,
                counter="video_keepalive_task_errors",
                counters=counters,
                session=session,
                store_counters=store_counters,
            )
        )
        transcode_input_task = (
            workers.start(receiver.rtp_to_transcoder(), name="voip-video-decoder-input") if transcoder is not None else None
        )
        if on_ready is not None:
            on_ready()
        critical_tasks = {
            browser_task,
            lifetime_task,
            rx_task,
            ws_task,
            update_task,
            rtcp_input_task,
        }
        if transcode_input_task is not None:
            critical_tasks.add(transcode_input_task)
        await async_wait_for_media_workers(
            critical_tasks=critical_tasks, browser_task=browser_task,
            lifetime_task=lifetime_task, websocket=ws,
            websocket_transport=websocket_transport,
            call_id=session.call_id, channel="video",
        )
    finally:
        closed.set()
        if session.generation_updates is updates:
            session.generation_updates = None
        detach_video_consumer(session)
        if active_sessions.get(active_key) is session:
            active_sessions.pop(active_key, None)
        remove_call_listener()
        workers.cancel()
        if transcode_transport is not None:
            transcode_transport.close()
        caller_cancelled = False
        try:
            await workers.close()
        except asyncio.CancelledError:
            caller_cancelled = True
        try:
            await feedback.stop_keyframe_requests()
        except asyncio.CancelledError:
            caller_cancelled = True
        try:
            for converter in (transcoder, jpeg_normalizer):
                if converter is None:
                    continue
                try:
                    await converter.async_close()
                except asyncio.CancelledError:
                    # Each converter finishes its own cleanup before raising.
                    caller_cancelled = True
                except Exception:
                    _LOGGER.exception("Browser phone video transcoder cleanup failed call_id=%s",
                        session.call_id)
        finally:
            counters["video_rtp_dropped_packets"] = protocol.dropped_packets + int(
                transcode_protocol.dropped_packets
                if transcode_protocol is not None
                else 0
            )
            _sync_video_reorder_counters(
                counters, session, state.reorder, state.input_reorder,
                admission_duplicates=state.admission_duplicates,
            )
            store_counters(force=True)
            if session.call_token is not None:
                log_missing_video_rtp(_LOGGER, session.call_token.generation, session, counters)
            _LOGGER.debug(
                "Browser phone video websocket detached call_id=%s counters=%s",
                session.call_id,
                counters,
            )
        if caller_cancelled:
            raise asyncio.CancelledError
