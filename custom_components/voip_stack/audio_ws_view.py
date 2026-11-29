"""Browser audio WebSocket for the HA SIP softphone media leg."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import json
import logging
from math import ceil
import socket
from pathlib import Path
import threading
from typing import Any, Callable
import wave

from aiohttp import WSMsgType, web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .core import rtp
from .core.sip_stun import is_stun_message
from .audio_ws import decode_audio_frame, encode_audio_frame
from .audio_ws_frames import BrowserAudioReceiver, BrowserPcmPlayout, DeferredAudioFrames
from .browser_playback import BROWSER_MEDIA_START_TIMEOUT, BrowserPlayback
from .call_projection import publish_media_route
from .endpoint_session import CallToken
from .config import debug_mode, media_capture_enabled
from .core.audio_format import HA_SIP_PCM_FORMATS, MAX_PCM_FRAME_BYTES
from .core.audio_pcm import PcmFrameConverter
from .core.media.bridge import plan_browser_audio
from .core.sdp import RtpDtmfFormat, RtpPcmFormat
from .debug_capture import (
    DEBUG_CAPTURE_MAX_PENDING_WRITES,
    capture_temp_path,
    capture_session_name,
    commit_capture_file,
    debug_capture_transaction,
    prune_debug_captures,
    release_debug_capture_write,
    try_reserve_debug_capture_write,
    wav_pcm_payload,
)
from .dtmf import (
    RtpDtmfDecoder,
    build_telephone_event_payload,
    send_rtp_dtmf_event,
    telephone_event_code,
)
from .media_debug import merge_media_debug
from .media_paths import debug_capture_path
from .media_call_lifetime import (
    active_media_call,
    listen_for_media_call_end as _listen_for_call_end,
)
from .queue_utils import drain_queue, put_drop_oldest
from .runtime_data import conference_component, registration_data, require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .core.rtp_payload import RtpPayloadEncoder
from .rtp_audio_receiver import RtpAudioReceiver
from .media_ws_session import (
    async_claimed_media_websocket,
    async_prepare_media_websocket_request,
)
from .browser_phone_data import _ha_softphone_store
from .browser_phone_runtime import _publish_ha_softphone_state
from .websocket_owner import (
    WebSocketOwnerBusyError,
)

_LOGGER = logging.getLogger(__name__)
_DEBUG_CAPTURE_SECONDS = 15
_DEBUG_TIMING_MAX_SAMPLES = 4096
# Keep control/conference small. SIP reserves the bounded PCM encoder envelope
# before prepare, so a claim handoff or re-INVITE cannot outgrow its reader.
_MAX_BROWSER_AUDIO_MESSAGE_BYTES = 4096


@dataclass(slots=True)
class _SoftphoneMediaSession:
    call_id: str
    local_rtp_port: int
    remote_rtp_host: str
    remote_rtp_port: int
    send_format: Any
    recv_format: Any
    rtp_socket: socket.socket | None = None
    rtcp_socket: socket.socket | None = None
    rtp_reservation: Any = None
    recv_formats: tuple[Any, ...] = ()
    send_formats: tuple[Any, ...] = ()
    match_received_codec: bool = False
    signaling_host: str = ""
    local_audio_direction: str = "sendrecv"
    remote_audio_connection_held: bool = False
    dtmf_payload_type: int | None = None
    dtmf_clock_rate: int = 8000
    dtmf_events: frozenset[int] = frozenset()
    recv_dtmf_formats: tuple[RtpDtmfFormat, ...] = ()
    send_dtmf_formats: tuple[RtpDtmfFormat, ...] = ()
    send_dtmf_payload_type: int | None = None
    send_dtmf_clock_rate: int = 8000
    send_dtmf_events: frozenset[int] = frozenset()
    send_dtmf_info: Callable[..., Any] | None = None
    schedule_dtmf: Callable[..., asyncio.Task | None] | None = None
    on_dtmf: Callable[[str], None] | None = None
    conference_room: str = ""
    conference_queue: asyncio.Queue[bytes] | None = None
    local_ssrc: int = 0
    rtp_source: rtp.AudioRtpSenderState | None = None
    media_generation: int = 0
    update_event: asyncio.Event = field(default_factory=asyncio.Event)
    handoff_transport: Callable[[Callable], Any] | None = None
    audio_state: Any = None
    validate_handoff: Callable | None = None
    observe_audio: Callable | None = None
    call_token: CallToken | None = None
    application_playback: Any = None
    remote_audio_rtcp_host: str = ""
    remote_audio_rtcp_port: int = 0
    audio_rtcp_allowed: bool = True
    audio_rtcp_min_interval: float = 0
    audio_rtcp: Any = None


def _browser_audio_message_limit(session: _SoftphoneMediaSession | None) -> int:
    """Bound the 48 kHz browser PCM edge across supported in-dialog packet quanta."""
    if session is None or session.conference_room or not session.local_rtp_port:
        return _MAX_BROWSER_AUDIO_MESSAGE_BYTES
    plan = plan_browser_audio(session.send_format, session.recv_format)
    frame_bytes = int(plan.microphone.nominal_frame_bytes)
    if not 0 < frame_bytes <= MAX_PCM_FRAME_BYTES:
        raise ValueError("negotiated browser PCM frame exceeds the local size bound")
    return max(_MAX_BROWSER_AUDIO_MESSAGE_BYTES, plan.max_message_bytes, frame_bytes + 1)


def _rx_queue_frame_limit(frame_ms: int | float) -> int:
    """Keep roughly 160 ms of receive jitter across negotiated ptimes."""

    value = max(1.0, float(frame_ms))
    return max(4, min(16, ceil(160 / value)))


class _RtpAudioProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        queue: asyncio.Queue[tuple[bytes, tuple[str, int]]],
        *,
        frame_ms: int | float,
    ) -> None:
        self.queue = queue
        self.frame_limit = _rx_queue_frame_limit(frame_ms)
        self.dropped_packets = 0

    def datagram_received(self, data: bytes, addr) -> None:
        if is_stun_message(data):
            return
        while self.queue.qsize() >= self.frame_limit:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.dropped_packets += 1
        if put_drop_oldest(self.queue, (data, addr)):
            self.dropped_packets += 1

    def reconfigure_frame_ms(self, frame_ms: int | float) -> None:
        """Apply a new duration bound without swapping a queue waiter."""

        self.frame_limit = _rx_queue_frame_limit(frame_ms)
        while self.queue.qsize() > self.frame_limit:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.dropped_packets += 1


class _DebugAudioCapture:
    def __init__(self, call_id: str, *, directory: Path, rx_format: Any, tx_format: Any) -> None:
        self.call_id = str(call_id or "call")
        self.directory = directory
        self.capture_name = capture_session_name(self.call_id)
        self.rx_format = getattr(rx_format, "audio_format", rx_format)
        self.tx_format = getattr(tx_format, "audio_format", tx_format)
        self.rtp_to_ws = bytearray()
        self.ws_to_rtp = bytearray()
        self.rtp_to_ws_deltas_ms: list[float] = []
        self.ws_rx_deltas_ms: list[float] = []
        self.ws_send_deltas_ms: list[float] = []
        self.rtp_tx_deltas_ms: list[float] = []
        self._last_rtp_rx: float | None = None
        self._last_ws_rx: float | None = None
        self._last_ws_send: float | None = None
        self._last_rtp_tx: float | None = None

    def note_rtp_rx(self, now: float, pcm: bytes) -> None:
        self._append_delta(self.rtp_to_ws_deltas_ms, "_last_rtp_rx", now)
        self._append_pcm(self.rtp_to_ws, pcm, self.rx_format)

    def note_ws_rx(self, now: float, pcm: bytes) -> None:
        self._append_delta(self.ws_rx_deltas_ms, "_last_ws_rx", now)
        self._append_pcm(self.ws_to_rtp, pcm, self.tx_format)

    def note_ws_send(self, now: float) -> None:
        self._append_delta(self.ws_send_deltas_ms, "_last_ws_send", now)

    def note_rtp_tx(self, now: float) -> None:
        self._append_delta(self.rtp_tx_deltas_ms, "_last_rtp_tx", now)

    def _append_delta(self, target: list[float], attr: str, now: float) -> None:
        previous = getattr(self, attr)
        if previous is not None and len(target) < _DEBUG_TIMING_MAX_SAMPLES:
            target.append((now - previous) * 1000.0)
        setattr(self, attr, now)

    @staticmethod
    def _append_pcm(target: bytearray, pcm: bytes, fmt: Any) -> None:
        max_bytes = (
            int(fmt.sample_rate)
            * int(fmt.channels)
            * int(fmt.container_bytes_per_sample)
            * _DEBUG_CAPTURE_SECONDS
        )
        remaining = max(0, max_bytes - len(target))
        if remaining:
            target.extend(pcm[:remaining])

    def write(self, counters: dict[str, int]) -> None:
        safe_name = self.capture_name
        rx_path = self.directory / f"{safe_name}_ha_ws_rtp_to_browser.wav"
        tx_path = self.directory / f"{safe_name}_ha_ws_browser_to_rtp.wav"
        meta_path = self.directory / f"{safe_name}_ha_ws_timing.json"
        rx_payload = bytes(self.rtp_to_ws)
        tx_payload = bytes(self.ws_to_rtp)
        meta = {
            "call_id": self.call_id,
            "rx_format": self.rx_format.wire_token(),
            "tx_format": self.tx_format.wire_token(),
            "rtp_to_browser_wav": str(rx_path),
            "browser_to_rtp_wav": str(tx_path),
            "counters": dict(counters),
            "rtp_to_ws_deltas_ms": self.rtp_to_ws_deltas_ms,
            "ws_rx_deltas_ms": self.ws_rx_deltas_ms,
            "ws_send_deltas_ms": self.ws_send_deltas_ms,
            "rtp_tx_deltas_ms": self.rtp_tx_deltas_ms,
        }
        with debug_capture_transaction(self.directory):
            rx_temp = capture_temp_path(rx_path)
            tx_temp = capture_temp_path(tx_path)
            meta_temp = capture_temp_path(meta_path)
            published: list[Path] = []
            try:
                self._write_wav(rx_temp, self.rx_format, rx_payload)
                self._write_wav(tx_temp, self.tx_format, tx_payload)
                meta_temp.write_text(
                    json.dumps(meta, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
                commit_capture_file(rx_temp, rx_path)
                published.append(rx_path)
                commit_capture_file(tx_temp, tx_path)
                published.append(tx_path)
                commit_capture_file(meta_temp, meta_path)
                published.append(meta_path)
                prune_debug_captures(self.directory)
            except BaseException:
                # Session names are unique, so these paths cannot refer to a
                # previous capture. Roll back a partially published group: a
                # timing manifest without both WAV legs (or vice versa) is a
                # misleading diagnostic artifact.
                for destination in published:
                    with contextlib.suppress(OSError):
                        destination.unlink()
                raise
            finally:
                for temporary in (rx_temp, tx_temp, meta_temp):
                    with contextlib.suppress(OSError):
                        temporary.unlink()
        _LOGGER.info(
            "HA softphone audio debug capture wrote call_id=%s rtp_to_browser=%s bytes=%d "
            "browser_to_rtp=%s bytes=%d timing=%s",
            self.call_id,
            rx_path,
            len(rx_payload),
            tx_path,
            len(tx_payload),
            meta_path,
        )

    def _write_wav(self, path: Path, fmt: Any, payload: bytes | bytearray) -> None:
        sample_width, wav_payload = wav_pcm_payload(fmt, payload)
        with wave.open(str(path), "wb") as wav_file:
            wav_file.setnchannels(int(fmt.channels))
            wav_file.setsampwidth(int(sample_width))
            wav_file.setframerate(int(fmt.sample_rate))
            wav_file.writeframes(wav_payload)


def _schedule_debug_capture_write(
    hass: HomeAssistant,
    capture: _DebugAudioCapture,
    counters: dict[str, int],
) -> None:
    """Persist diagnostics without delaying WebSocket ownership handoff."""

    media = require_runtime_data(hass).media
    tasks = media.debug_capture_tasks
    tasks.difference_update(task for task in tasks if task.done())
    if len(tasks) >= DEBUG_CAPTURE_MAX_PENDING_WRITES:
        media.debug_capture_dropped_writes += 1
        _LOGGER.warning(
            "HA softphone debug capture queue full; dropping capture call_id=%s pending=%d",
            capture.call_id,
            len(tasks),
        )
        return
    if not try_reserve_debug_capture_write():
        media.debug_capture_dropped_writes += 1
        _LOGGER.warning(
            "VoIP debug capture writer pool full; dropping audio capture call_id=%s",
            capture.call_id,
        )
        return
    frozen_counters = dict(counters)
    state_lock = threading.Lock()
    state = {"phase": "pending"}

    def write_reserved_capture() -> None:
        with state_lock:
            if state["phase"] != "pending":
                return
            state["phase"] = "running"
        try:
            capture.write(frozen_counters)
        finally:
            with state_lock:
                state["phase"] = "released"
            release_debug_capture_write()

    # Home Assistant returns an asyncio Future for executor work, not a
    # coroutine. ``ensure_future`` accepts either shape and preserves the
    # Future as the unload barrier instead of raising TypeError after the
    # worker has already been scheduled.
    try:
        task = asyncio.ensure_future(
            hass.async_add_executor_job(write_reserved_capture)
        )
    except BaseException:
        with state_lock:
            state["phase"] = "released"
        release_debug_capture_write()
        raise
    tasks.add(task)

    def done(completed: asyncio.Future[Any]) -> None:
        tasks.discard(completed)
        release_pending = False
        with state_lock:
            if state["phase"] == "pending":
                state["phase"] = "released"
                release_pending = True
        if release_pending:
            release_debug_capture_write()
        if completed.cancelled():
            return
        try:
            error = completed.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            _LOGGER.error(
                "HA softphone audio debug capture write failed call_id=%s: %s",
                capture.call_id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(done)


class VoipAudioWebSocketView(HomeAssistantView):
    """Expose browser audio to the current HA softphone SIP/RTP dialog."""

    url = "/api/voip_stack/ws"
    name = "api:voip_stack:ws"
    requires_auth = True

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        prepared = await async_prepare_media_websocket_request(
            request,
            active_session_resolver=_active_softphone_media_session,
            missing_dialog_text="HA softphone has no matching SIP/RTP dialog",
        )
        context = prepared.context
        hass: HomeAssistant = context.hass
        endpoint_id = context.endpoint_id
        local_bridge = context.local_bridge
        _local_call, current_session = prepared.resolve_current()
        max_msg_size = _browser_audio_message_limit(current_session)

        try:
            async with async_claimed_media_websocket(
                request,
                context,
                prepared.registry,
                channel="audio",
                max_msg_size=max_msg_size,
                timeout=BROWSER_MEDIA_START_TIMEOUT,
                local_call=prepared.local_call,
                publish_state=lambda: _publish_ha_softphone_state(
                    hass, endpoint_id=endpoint_id
                ),
            ) as claimed:
                ws = claimed.websocket
                owner = claimed.owner
                media_owner = claimed.media_session
                local_call, session = prepared.resolve_current()
                if local_call is not None:
                    lease = prepared.acquire_local_lease(media_owner)
                    if not await claimed.prepare(request):
                        return ws
                    await _run_local_audio_session(
                        hass,
                        ws,
                        local_bridge,
                        lease,
                    )
                else:
                    assert session is not None
                    if not await claimed.prepare(request):
                        return ws
                    if session.rtp_socket is not None:
                        client = prepared.registry.sip_client_for(session.call_id)
                        if client is not None and getattr(client, "audio_rtp_socket", None) is session.rtp_socket:
                            client.audio_rtp_socket = None
                    if session.rtcp_socket is not None:
                        client = prepared.registry.sip_client_for(session.call_id)
                        if client is not None and getattr(client, "audio_rtcp_socket", None) is session.rtcp_socket:
                            client.audio_rtcp_socket = None
                    playback = prepared.registry.resource_for(context.call_id, "browser_playback")
                    if playback is None:
                        playback = BrowserPlayback()
                    playback.attach(ws)
                    try:
                        await _run_audio_session(
                            hass,
                            ws,
                            session,
                            request.transport,
                            handoff_requested=owner.handoff_requested,
                            endpoint_id=endpoint_id,
                            playback=playback,
                        )
                    finally:
                        if playback is not None:
                            playback.detach(ws)
        except WebSocketOwnerBusyError as err:
            raise web.HTTPConflict(text="HA softphone media is already attached") from err
        return claimed.websocket


def async_register_audio_ws_view(hass: HomeAssistant) -> None:
    registration = registration_data(hass)
    if registration.audio_view:
        return
    hass.http.register_view(VoipAudioWebSocketView)
    registration.audio_view = True
    _LOGGER.info("HA softphone browser audio websocket ready on %s", VoipAudioWebSocketView.url)


def _active_softphone_media_session(
    hass: HomeAssistant,
    endpoint_id: str,
) -> _SoftphoneMediaSession | None:
    active = active_media_call(hass, endpoint_id)
    if active is None:
        return None
    call_id = active.call_id
    registry = active.registry
    owner_session = registry.get_session(registry.resolve_session_id(call_id))
    call_token = owner_session.token if owner_session is not None else None
    item = (registry.resource_for(call_id, f"softphone_media_endpoint:{endpoint_id}")
            or registry.resource_for(call_id, "softphone_media")) if call_id else None
    if item is not None and item.get("endpoint_id") not in (None, "", endpoint_id):
        item = None

    def _dtmf_callback(side: str) -> Callable[[str], None]:
        def _emit(digit: str) -> None:
            active = registry.sessions.get(registry.resolve_session_id(call_id))
            if active is None:
                return
            from .dtmf_events import publish_dtmf_event

            publish_dtmf_event(
                hass,
                call_id=call_id,
                dest_call_id="",
                caller=active.caller,
                callee=active.callee,
                side=side,
                digit=digit,
                transport="rtp_event",
            )

        return _emit

    if item is not None:
        application_playback = item.get("application_playback")
        if application_playback is not None:
            from .browser_paging import BROWSER_PAGING_PCM, BrowserPagingMedia

            application = registry.resource_for(call_id, "browser_paging")
            current = registry.get_session(call_id)
            if (not isinstance(application_playback, BrowserPagingMedia)
                    or application is None or application.media is not application_playback
                    or current is None or not current.live or current.owner != "paging"
                    or current.metadata.get("application") != "browser_paging"
                    or current.metadata.get("endpoint_id") != endpoint_id):
                return None
            fmt = RtpPcmFormat(96, "L16", BROWSER_PAGING_PCM.sample_rate, 1, BROWSER_PAGING_PCM.frame_ms)
            return _SoftphoneMediaSession(call_id=call_id, local_rtp_port=0,
                call_token=call_token,
                remote_rtp_host="", remote_rtp_port=0, send_format=fmt, recv_format=fmt,
                local_audio_direction="recvonly", application_playback=application_playback)
        if item.get("rtp_loopback"):
            rtp_source = item.get("audio_rtp_source")
            if not isinstance(rtp_source, rtp.AudioRtpSenderState):
                rtp_source = rtp.AudioRtpSenderState.create(
                    ssrc=int(item.get("local_ssrc") or 0)
                )
                item["audio_rtp_source"] = rtp_source
            return _SoftphoneMediaSession(
                call_id=call_id,
                call_token=call_token,
                local_rtp_port=0,
                remote_rtp_host=str(item["remote_rtp_host"]),
                remote_rtp_port=int(item["remote_rtp_port"]),
                send_format=item["send_format"],
                recv_format=item["recv_format"],
                local_ssrc=int(item.get("local_ssrc") or 0),
                rtp_source=rtp_source,
            )
        conference_room = str(item.get("conference_room") or "")
        conference_queue = item.get("conference_queue")
        if conference_room and conference_queue is not None:
            from .conference import CONFERENCE_RTP_FORMAT

            return _SoftphoneMediaSession(
                call_id=call_id,
                call_token=call_token,
                local_rtp_port=0,
                remote_rtp_host="",
                remote_rtp_port=0,
                send_format=CONFERENCE_RTP_FORMAT,
                recv_format=CONFERENCE_RTP_FORMAT,
                conference_room=conference_room,
                conference_queue=conference_queue,
            )
        invite = item.get("invite")
        local_rtp_port = int(item.get("local_rtp_port") or 0)
        if invite is not None and local_rtp_port:
            rtp_source = item.get("audio_rtp_source")
            if not isinstance(rtp_source, rtp.AudioRtpSenderState):
                rtp_source = rtp.AudioRtpSenderState.create()
                item["audio_rtp_source"] = rtp_source
            from .local_call_media import ApplicationCallSource, source_dtmf_formats

            dtmf_formats = source_dtmf_formats(invite)
            dtmf_format = dtmf_formats[0] if dtmf_formats else None
            send_dtmf_format = getattr(invite, "send_dtmf_format", None)
            retained_source = isinstance(invite, ApplicationCallSource)
            source_client = registry.source_sip_client_for(call_id) if retained_source else None
            return _SoftphoneMediaSession(
                call_id=invite.call_id,
                call_token=call_token,
                local_rtp_port=local_rtp_port,
                rtp_reservation=item.get("rtp_reservation"),
                remote_audio_rtcp_host=getattr(invite, "remote_audio_rtcp_host", ""),
                remote_audio_rtcp_port=getattr(invite, "remote_audio_rtcp_port", 0),
                audio_rtcp_allowed=invite.audio_rtcp_allowed,
                audio_rtcp_min_interval=getattr(invite, "audio_rtcp_min_interval", 0),
                remote_rtp_host=invite.remote_rtp_host,
                remote_rtp_port=int(invite.remote_rtp_port),
                send_format=invite.send_format,
                recv_format=invite.recv_format,
                recv_formats=getattr(invite, "recv_formats", ()),
                send_formats=getattr(invite, "send_formats", ()),
                match_received_codec=getattr(invite, "match_received_codec", False),
                signaling_host=invite.source_host,
                local_audio_direction=str(invite.local_audio_direction),
                remote_audio_connection_held=bool(
                    invite.remote_audio_connection_held
                ),
                dtmf_payload_type=(
                    dtmf_format.payload_type if dtmf_format is not None else None
                ),
                dtmf_clock_rate=dtmf_format.sample_rate if dtmf_format is not None else 8000,
                recv_dtmf_formats=dtmf_formats,
                send_dtmf_formats=getattr(invite, "send_dtmf_formats", ()),
                dtmf_events=(
                    dtmf_format.events if dtmf_format is not None else frozenset()
                ),
                send_dtmf_payload_type=(
                    invite.send_dtmf_payload_type if retained_source else send_dtmf_format.payload_type if send_dtmf_format is not None else None
                ),
                send_dtmf_clock_rate=(
                    int(invite.send_dtmf_clock_rate or 8000) if retained_source else send_dtmf_format.sample_rate if send_dtmf_format is not None else 8000
                ),
                send_dtmf_events=(
                    invite.send_dtmf_events or frozenset() if retained_source else send_dtmf_format.events if send_dtmf_format is not None else frozenset()
                ),
                send_dtmf_info=source_client.send_dtmf_info if source_client is not None else None,
                on_dtmf=_dtmf_callback("left"),
                rtp_source=rtp_source,
            )

    client = registry.sip_client_for(call_id) if call_id else None
    if client is not None:
        from .media_call_lifetime import selected_browser_dialog
        dialog = selected_browser_dialog(registry, call_id)
        if dialog is not None:
            rtp_source = getattr(client, "audio_rtp_source", None)
            if not isinstance(rtp_source, rtp.AudioRtpSenderState):
                rtp_source = rtp.AudioRtpSenderState.create()
                client.audio_rtp_source = rtp_source
            return _SoftphoneMediaSession(
                call_id=dialog.call_id,
                call_token=call_token,
                local_rtp_port=int(dialog.local_rtp_port),
                rtp_socket=getattr(client, "audio_rtp_socket", None),
                rtcp_socket=getattr(client, "audio_rtcp_socket", None) if dialog.audio_rtcp_allowed else None,
                rtp_reservation=getattr(client, "media_reservation", None),
                remote_audio_rtcp_host=getattr(dialog, "remote_audio_rtcp_host", ""),
                remote_audio_rtcp_port=getattr(dialog, "remote_audio_rtcp_port", 0),
                audio_rtcp_allowed=dialog.audio_rtcp_allowed,
                audio_rtcp_min_interval=getattr(dialog, "audio_rtcp_min_interval", 0),
                remote_rtp_host=dialog.remote_rtp_host,
                remote_rtp_port=int(dialog.remote_rtp_port),
                send_format=dialog.send_format,
                recv_format=dialog.recv_format,
                recv_formats=getattr(dialog, "recv_formats", ()),
                send_formats=getattr(dialog, "send_formats", ()),
                match_received_codec=getattr(dialog, "match_received_codec", False),
                signaling_host=dialog.signaling_host or dialog.remote_host,
                local_audio_direction=str(dialog.local_audio_direction),
                remote_audio_connection_held=bool(
                    dialog.remote_audio_connection_held
                ),
                dtmf_payload_type=dialog.dtmf_payload_type,
                dtmf_clock_rate=dialog.dtmf_clock_rate,
                dtmf_events=dialog.dtmf_events,
                recv_dtmf_formats=dialog.recv_dtmf_formats,
                send_dtmf_formats=dialog.send_dtmf_formats,
                send_dtmf_payload_type=dialog.send_dtmf_payload_type,
                send_dtmf_clock_rate=int(dialog.send_dtmf_clock_rate or 8000),
                send_dtmf_events=dialog.send_dtmf_events or frozenset(),
                send_dtmf_info=client.send_dtmf_info,
                on_dtmf=_dtmf_callback("right"),
                rtp_source=rtp_source,
            )
    return None


def _parse_browser_dtmf_control(payload: str) -> tuple[str, int] | None:
    """Decode the shared browser control envelope for local and SIP calls."""
    if len(payload) > 256:
        raise ValueError("oversized browser control")
    control = json.loads(payload)
    if not isinstance(control, dict):
        raise ValueError("browser control must be an object")
    if control.get("type") != "dtmf":
        return None
    digit = str(control.get("digit") or "").strip().upper()
    if telephone_event_code(digit) is None:
        raise ValueError("unsupported DTMF digit")
    return digit, int(control.get("duration_ms") or 160)


async def _run_local_audio_session(
    hass: HomeAssistant,
    ws: web.WebSocketResponse,
    bridge,
    lease,
) -> None:
    """Relay browser PCM between two logical phones without an RTP hop."""
    audio_format = HA_SIP_PCM_FORMATS[0]
    expected_bytes = int(audio_format.nominal_frame_bytes)
    counters = {
        "ws_rx": 0,
        "ws_tx": 0,
        "drop_payload_size": 0,
        "drop_tx_queue": 0,
        "tx_error": 0,
        "dtmf_rx_events": 0,
    }
    await ws.send_json(
        {
            "state": "in_call",
            "call_id": lease.call_id,
            "tx_format": audio_format.wire_token(),
            "rx_format": audio_format.wire_token(),
            "selected_tx_format": audio_format.wire_token(),
            "selected_rx_format": audio_format.wire_token(),
            "selected_tx_rtp_format": "local/websocket",
            "selected_rx_rtp_format": "local/websocket",
            "audio_direction": "sendrecv",
            "remote_connection_held": False,
            "media_transport": "local_websocket",
        }
    )

    async def peer_to_browser() -> None:
        while True:
            pcm = await bridge.receive_audio(
                lease.call_id,
                lease.endpoint_id,
                lease.token,
            )
            await ws.send_bytes(encode_audio_frame(pcm))
            counters["ws_tx"] += 1

    async def browser_to_peer() -> None:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                try:
                    pcm = decode_audio_frame(bytes(msg.data))
                    if len(pcm) != expected_bytes:
                        counters["drop_payload_size"] += 1
                        continue
                    if bridge.send_audio(
                        lease.call_id,
                        lease.endpoint_id,
                        lease.token,
                        pcm,
                    ):
                        counters["drop_tx_queue"] += 1
                    counters["ws_rx"] += 1
                except Exception:  # noqa: BLE001 - isolate malformed media.
                    counters["tx_error"] += 1
                    _LOGGER.debug(
                        "Local softphone browser audio frame rejected call_id=%s endpoint=%s",
                        lease.call_id,
                        lease.endpoint_id,
                        exc_info=True,
                    )
            elif msg.type == WSMsgType.TEXT:
                try:
                    parsed = _parse_browser_dtmf_control(str(msg.data))
                    if parsed is None or not bridge.validate_media_lease(
                        lease.call_id, lease.endpoint_id, lease.token
                    ):
                        continue
                    snapshot = bridge.require_call(lease.call_id)
                    store = _ha_softphone_store(hass, lease.endpoint_id)
                    from .dtmf_events import publish_dtmf_event

                    publish_dtmf_event(
                        hass,
                        call_id=lease.call_id,
                        dest_call_id=lease.call_id,
                        caller=str(store.get("caller") or ""),
                        callee=str(store.get("callee") or ""),
                        side=("left" if lease.endpoint_id.casefold() == snapshot.caller_endpoint_id.casefold() else "right"),
                        digit=parsed[0],
                        transport="websocket",
                    )
                    counters["dtmf_rx_events"] += 1
                except (TypeError, ValueError) as err:
                    _LOGGER.debug("Local softphone DTMF control rejected: %s", err)
            elif msg.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                return

    peer_task = asyncio.create_task(peer_to_browser())
    browser_task = asyncio.create_task(browser_to_peer())
    lifetime_task = asyncio.create_task(bridge.wait_closed(lease.call_id))
    tasks = (peer_task, browser_task, lifetime_task)
    try:
        done, _pending = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if lifetime_task in done:
            ws.force_close()
        for task in done:
            if task is lifetime_task or task.cancelled():
                continue
            error = task.exception()
            if error is not None:
                _LOGGER.debug(
                    "Local softphone audio session ended call_id=%s endpoint=%s: %s",
                    lease.call_id,
                    lease.endpoint_id,
                    error,
                )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        store = _ha_softphone_store(hass, lease.endpoint_id)
        if str(store.get("call_id") or store.get("last_terminal_call_id") or "") == lease.call_id:
            store.update(counters)
            store["last_sip_event"] = "local_audio_detached"
            _publish_ha_softphone_state(hass, endpoint_id=lease.endpoint_id)


async def _run_audio_session(
    hass: HomeAssistant,
    ws: web.WebSocketResponse,
    session: _SoftphoneMediaSession,
    websocket_transport: asyncio.BaseTransport | None = None,
    *,
    handoff_requested: asyncio.Event | None = None,
    endpoint_id: str,
    playback=None,
) -> None:
    if session.application_playback is not None:
        await _run_application_audio_session(hass, ws, session,
            handoff_requested=handoff_requested, endpoint_id=endpoint_id, playback=playback)
        return
    if session.conference_queue is not None:
        await _run_conference_audio_session(
            hass,
            ws,
            session,
            handoff_requested=handoff_requested,
            endpoint_id=endpoint_id,
        )
        return
    owner_registry = require_runtime_data(hass).sip
    owner_session = (owner_registry.get_session(owner_registry.resolve_session_id(session.call_id))
                     if owner_registry is not None else None)
    if session.call_token is not None and (
        owner_session is None or not owner_session.live or owner_session.token != session.call_token
    ):
        return
    browser_plan = plan_browser_audio(session.send_format, session.recv_format)
    frame_ms = max(1.0, float(session.recv_format.audio_format.frame_ms))
    queue: asyncio.Queue = asyncio.Queue(maxsize=16)
    protocol = _RtpAudioProtocol(queue, frame_ms=frame_ms)
    loop = asyncio.get_running_loop()
    bound_socket = session.rtp_socket
    session.rtp_socket = None
    if bound_socket is None and session.rtp_reservation is not None:
        bound_socket = session.rtp_reservation.take_audio_socket(session.local_rtp_port)
    try:
        if bound_socket is not None:
            transport, _ = await loop.create_datagram_endpoint(lambda: protocol, sock=bound_socket)
        else:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: protocol, local_addr=("0.0.0.0", int(session.local_rtp_port)),
            )
    except OSError as err:
        if bound_socket is not None:
            bound_socket.close()
        if session.rtcp_socket is not None:
            session.rtcp_socket.close()
            session.rtcp_socket = None
        _LOGGER.warning(
            "HA softphone audio websocket rejected call_id=%s local_rtp=%s: %s",
            session.call_id,
            session.local_rtp_port,
            err,
        )
        await ws.close(code=1013, message=b"RTP port already in use")
        return
    except BaseException:
        if bound_socket is not None:
            bound_socket.close()
        if session.rtcp_socket is not None:
            session.rtcp_socket.close()
            session.rtcp_socket = None
        raise
    rtp_source = session.rtp_source
    if rtp_source is None:
        rtp_source = rtp.AudioRtpSenderState.create(ssrc=session.local_ssrc)
        session.rtp_source = rtp_source
    sequence = int(rtp_source.sequence)
    timestamp = int(rtp_source.timestamp)
    ssrc = int(rtp_source.ssrc)
    rtcp = None
    if owner_session is not None and session.audio_rtcp_min_interval > 0:
        from .audio_rtcp import async_get_or_create

        bound_rtcp_socket = session.rtcp_socket
        if session.audio_rtcp_allowed:
            session.rtcp_socket = None
        try:
            rtcp = await async_get_or_create(hass, owner_session,
                session.rtp_reservation, session.local_rtp_port,
                remote_host=session.remote_audio_rtcp_host or session.remote_rtp_host,
                remote_port=session.remote_audio_rtcp_port or session.remote_rtp_port + 1,
                local_ssrc=ssrc, clock_rate=session.send_format.rtp_clock_rate,
                minimum_interval=session.audio_rtcp_min_interval,
                rtcp_socket=bound_rtcp_socket, audio_rtcp_allowed=session.audio_rtcp_allowed)
        except BaseException:
            if bound_rtcp_socket is not None:
                bound_rtcp_socket.close()
            transport.close()
            raise
        session.audio_rtcp = rtcp
    closed = asyncio.Event()
    counters = {
        "ws_rx": 0,
        "ws_tx": 0,
        "rtp_rx": 0,
        "rtp_tx": 0,
        "rtp_rx_bytes": 0,
        "rtp_tx_bytes": 0,
        "drop_addr": 0,
        "drop_payload_type": 0,
        "drop_payload_size": 0,
        "drop_error": 0,
        "drop_rx_queue": 0,
        "drop_tx_queue": 0,
        "tx_error": 0,
        "tx_silence_keepalive": 0,
        "tx_playout_depth": 0,
        "tx_playout_peak": 0,
        "tx_playout_late_discard": 0,
        "tx_playout_plc": 0,
        "tx_playout_rebuffer": 0,
        "drop_direction": 0,
        "drop_connection_hold": 0,
        "dtmf_rx_events": 0,
    }
    incoming = BrowserAudioReceiver(session.remote_rtp_host, session.remote_rtp_port)
    applied_media_generation = int(session.media_generation)

    def sender_dtmf_contract():
        return (RtpDtmfFormat(session.send_dtmf_payload_type, int(session.send_dtmf_clock_rate),
                             frozenset(session.send_dtmf_events))
                if session.send_dtmf_payload_type is not None else None)

    applied_dtmf_contract = sender_dtmf_contract()
    last_counter_event = 0.0
    ws_send_lock = asyncio.Lock()
    media_state_lock = asyncio.Lock()
    rtp_send_lock = asyncio.Lock()
    dtmf_send_lock = asyncio.Lock()
    dtmf_source = None
    dtmf_tasks: set[asyncio.Task[None]] = set()
    capture_enabled = media_capture_enabled(hass)
    capture_directory = debug_capture_path(hass) if capture_enabled else None
    if capture_enabled and capture_directory is None:
        _LOGGER.warning("HA softphone debug capture unavailable: no Home Assistant media directory configured")
    debug_capture = (
        _DebugAudioCapture(session.call_id, directory=capture_directory,
                           rx_format=browser_plan.speaker, tx_format=browser_plan.microphone)
        if capture_directory is not None
        else None
    )
    rtp_decoder: RtpAudioReceiver
    rtp_encoder: RtpPayloadEncoder
    tx_converter: PcmFrameConverter
    dtmf_decoder = None

    def publish_counters(*, force: bool = False) -> None:
        nonlocal last_counter_event
        now = loop.time()
        debug_enabled = debug_mode(hass)
        publish_interval = 0.5 if debug_enabled else 5.0
        if not force and now - last_counter_event < publish_interval:
            return
        last_counter_event = now
        store = _ha_softphone_store(hass, endpoint_id)
        current_call_id = str(store.get("call_id") or "")
        if current_call_id:
            if current_call_id != session.call_id:
                return
        elif str(store.get("last_terminal_call_id") or "") != session.call_id:
            return
        counters["drop_rx_queue"] = protocol.dropped_packets
        update = {
            "active_tx_rtp_format": rtp_encoder.fmt.wire_token(),
            "rtp_tx_packets": counters["rtp_tx"],
            "rtp_rx_packets": counters["rtp_rx"],
            "rtp_tx_bytes": counters["rtp_tx_bytes"],
            "rtp_rx_bytes": counters["rtp_rx_bytes"],
        }
        # Final media counters may arrive after BYE/hangup published the
        # terminal snapshot. Preserve that authoritative signaling event.
        if current_call_id:
            update["last_sip_event"] = "rtp_media"
        if debug_enabled:
            merge_media_debug(
                store,
                call_id=session.call_id,
                channel="audio",
                values={
                    "local_rtp_port": session.local_rtp_port,
                    "remote_rtp_host": incoming.remote_host,
                    "remote_rtp_port": incoming.remote_port,
                    "tx_format": browser_plan.microphone.wire_token(),
                    "rx_format": browser_plan.speaker.wire_token(),
                    "tx_rtp_format": session.send_format.wire_token(),
                    "rx_rtp_format": (incoming.received_format or session.recv_format).wire_token(),
                    "audio_direction": session.local_audio_direction,
                    "remote_connection_held": session.remote_audio_connection_held,
                    "expected_browser_tx_frame_bytes": browser_plan.microphone.nominal_frame_bytes,
                    "expected_browser_rx_frame_bytes": browser_plan.speaker.nominal_frame_bytes,
                    **counters,
                },
            )
        store.update(update)
        # Media telemetry belongs to the high-frequency softphone snapshot.
        # Re-emitting the SIP lifecycle event here would turn every counter
        # tick into another synthetic ``answered`` automation occurrence.
        _publish_ha_softphone_state(hass, endpoint_id=endpoint_id)

    def negotiation_payload(*, message_type: str = "") -> dict[str, Any]:
        current = _ha_softphone_store(hass, endpoint_id)
        payload: dict[str, Any] = {
            "state": str(current.get("state") or "connecting"),
            "call_id": session.call_id,
            "tx_format": browser_plan.microphone.wire_token(),
            "rx_format": browser_plan.speaker.wire_token(),
            "selected_tx_format": browser_plan.microphone.wire_token(),
            "selected_rx_format": browser_plan.speaker.wire_token(),
            "selected_tx_rtp_format": session.send_format.wire_token(),
            "selected_rx_rtp_format": session.recv_format.wire_token(),
            "audio_direction": session.local_audio_direction,
            "remote_connection_held": session.remote_audio_connection_held,
        }
        if message_type:
            payload["type"] = message_type
        return payload

    def deferred_audio(receiver, frames):
        if closed.is_set() or receiver is not rtp_decoder:
            return
        batch = DeferredAudioFrames(receiver, tuple(frames), receiver.last_gap_ms)
        ready, datagrams = [], []
        while not queue.empty():
            item = queue.get_nowait()
            (ready if isinstance(item[0], DeferredAudioFrames) else datagrams).append(item)
        # Already decoded PCM precedes datagrams the same WS owner has not
        # processed yet. Keep its original media order across backpressure.
        while queue.maxsize and len(ready) + 1 + len(datagrams) > queue.maxsize:
            (datagrams if datagrams else ready).pop(0)
            protocol.dropped_packets += 1
        for item in (*ready, (batch, None), *datagrams):
            queue.put_nowait(item)

    def deferred_audio_error(receiver, error):
        if not closed.is_set() and receiver is rtp_decoder:
            counters["drop_error"] += 1
            _LOGGER.debug("Deferred browser RTP audio drop call_id=%s: %s", session.call_id, error)

    def observe_received_packet(packet, fmt):
        if rtcp is not None:
            rtcp.observe_receive(packet, clock_rate=fmt.rtp_clock_rate)

    def bind_reorder_callback(receiver):
        receiver.set_packet_observer(observe_received_packet)
        receiver.set_reorder_callback(lambda frames: deferred_audio(receiver, frames),
            lambda error: deferred_audio_error(receiver, error))

    def publish_audio_state():
        from .rtp_audio_handoff import RtpAudioHandoff

        session.audio_state = RtpAudioHandoff(rtp_decoder, rtp_encoder, dtmf_decoder, rtp_source,
            tx_converter, incoming.remote_host, incoming.remote_port, queue, rtcp=rtcp)

    async def refresh_media_state(generation: int) -> None:
        nonlocal applied_media_generation, applied_dtmf_contract
        nonlocal rtp_decoder, rtp_encoder, browser_plan, tx_converter
        nonlocal dtmf_decoder, rtcp
        nonlocal debug_capture
        if generation == applied_media_generation:
            return
        async with media_state_lock, dtmf_send_lock:
            if closed.is_set():
                return
            generation = int(session.media_generation)
            if generation == applied_media_generation:
                return
            # Build the complete codec/timing generation before publishing any
            # part of it.  A re-INVITE may change PT, codec, rate or ptime; using
            # the previous encoder with the new RTP metadata would put invalid
            # media on the wire.
            next_plan = plan_browser_audio(session.send_format, session.recv_format)
            next_decoder = RtpAudioReceiver(
                session.recv_format, session.recv_formats, previous=rtp_decoder,
                output_pcm=next_plan.speaker,
            )
            next_encoder = RtpPayloadEncoder(session.send_format, send_formats=session.send_formats,
                match_received_codec=session.match_received_codec, input_format=next_plan.encoder_input)
            next_dtmf_decoder = (
                RtpDtmfDecoder(session.recv_dtmf_formats or (RtpDtmfFormat(
                    session.dtmf_payload_type, session.dtmf_clock_rate, session.dtmf_events),),
                    audio_receiver=next_decoder)
                if session.recv_dtmf_formats or session.dtmf_payload_type is not None
                else None
            )
            protocol.reconfigure_frame_ms(
                session.recv_format.audio_format.frame_ms
            )
            incoming.reset(session.remote_rtp_host, session.remote_rtp_port)
            if (rtcp is None and session.audio_rtcp_allowed
                    and session.audio_rtcp_min_interval > 0 and owner_session is not None):
                from .audio_rtcp import async_get_or_create
                client = (owner_registry.sip_client_for(session.call_id)
                    or owner_registry.source_sip_client_for(session.call_id))
                pending_socket = getattr(client, "audio_rtcp_socket", None)
                rtcp = await async_get_or_create(hass, owner_session, session.rtp_reservation,
                    session.local_rtp_port,
                    remote_host=session.remote_audio_rtcp_host or session.remote_rtp_host,
                    remote_port=session.remote_audio_rtcp_port or session.remote_rtp_port + 1,
                    local_ssrc=rtp_source.ssrc, clock_rate=session.send_format.rtp_clock_rate,
                    minimum_interval=session.audio_rtcp_min_interval, rtcp_socket=pending_socket)
                if client is not None and client.audio_rtcp_socket is pending_socket:
                    client.audio_rtcp_socket = None
                session.audio_rtcp = rtcp
            if rtcp is not None:
                rtcp.set_reporting_allowed(session.audio_rtcp_allowed)
                rtcp.remote_host = session.remote_audio_rtcp_host or session.remote_rtp_host
                rtcp.remote_port = session.remote_audio_rtcp_port or session.remote_rtp_port + 1
            protocol.dropped_packets += drain_queue(queue)
            rtp_decoder.close()
            rtp_encoder.close()
            rtp_decoder = next_decoder
            rtp_encoder = next_encoder
            dtmf_decoder = next_dtmf_decoder
            browser_plan = next_plan
            tx_converter = PcmFrameConverter(browser_plan.microphone, next_encoder.input_format)
            bind_reorder_callback(rtp_decoder)
            publish_audio_state()
            if debug_capture is not None:
                _schedule_debug_capture_write(hass, debug_capture, counters)
                debug_capture = _DebugAudioCapture(
                    session.call_id,
                    directory=debug_capture.directory,
                    rx_format=browser_plan.speaker,
                    tx_format=browser_plan.microphone,
                )
            applied_dtmf_contract = sender_dtmf_contract()
            applied_media_generation = generation
            publish_media_route(hass, session.call_id, browser_media_route())

    def browser_media_route() -> str:
        return "direct" if all(
            fmt.encoding.upper() in {"L8", "L16", "L24", "L32"}
            for fmt in (session.send_format, session.recv_format)
        ) else "ha_transcoding"

    try:
        await ws.send_json(negotiation_payload())
        rtp_decoder = RtpAudioReceiver(session.recv_format, session.recv_formats, output_pcm=browser_plan.speaker)
        dtmf_decoder = (RtpDtmfDecoder(session.recv_dtmf_formats or (RtpDtmfFormat(
            session.dtmf_payload_type, session.dtmf_clock_rate, session.dtmf_events),),
            audio_receiver=rtp_decoder)
            if session.recv_dtmf_formats or session.dtmf_payload_type is not None else None)
        rtp_encoder = RtpPayloadEncoder(session.send_format, send_formats=session.send_formats,
            match_received_codec=session.match_received_codec, input_format=browser_plan.encoder_input)
        tx_converter = PcmFrameConverter(browser_plan.microphone, rtp_encoder.input_format)
        bind_reorder_callback(rtp_decoder)
        publish_audio_state()
    except asyncio.CancelledError:
        transport.close()
        raise
    except (ConnectionError, RuntimeError):
        transport.close()
        return
    except BaseException:
        transport.close()
        raise
    _LOGGER.info(
        "HA softphone audio websocket attached call_id=%s local_rtp=%s remote=%s:%s tx=%s (%s) rx=%s (%s)",
        session.call_id,
        session.local_rtp_port,
        session.remote_rtp_host,
        session.remote_rtp_port,
        session.send_format.audio_format.wire_token(),
        session.send_format.wire_token(),
        session.recv_format.audio_format.wire_token(),
        session.recv_format.wire_token(),
    )
    publish_media_route(hass, session.call_id, browser_media_route())
    async def rtp_to_ws() -> None:
        if playback is not None:
            await playback.wait_ready()
        observed_generation = int(session.media_generation)
        while not closed.is_set():
            if observed_generation != session.media_generation:
                observed_generation = int(session.media_generation)
                await refresh_media_state(observed_generation)
            data, addr = await queue.get()
            if observed_generation != session.media_generation:
                observed_generation = int(session.media_generation)
                await refresh_media_state(observed_generation)
            if not isinstance(data, DeferredAudioFrames) and str(addr[0]) not in {session.remote_rtp_host, session.signaling_host}:
                counters["drop_addr"] += 1
                continue
            try:
                if isinstance(data, DeferredAudioFrames):
                    if data.receiver is not rtp_decoder:
                        continue
                    batch = data.frames, data.gap_ms > session.recv_format.frame_ms * 2
                else:
                    batch = incoming.decode(
                        data, addr, session, decoder=rtp_decoder, encoder=rtp_encoder,
                        dtmf_decoder=dtmf_decoder, dtmf_send_lock=dtmf_send_lock, counters=counters,
                    )
                if batch is None:
                    continue
                frames, remote_silence_resume = batch
                async with ws_send_lock:
                    if remote_silence_resume:
                        await ws.send_json({"type": "remote_silence_resume"})
                    for pcm in frames:
                        if debug_capture is not None:
                            debug_capture.note_rtp_rx(loop.time(), pcm)
                        await ws.send_bytes(encode_audio_frame(pcm))
                        if debug_capture is not None:
                            debug_capture.note_ws_send(loop.time())
                        counters["ws_tx"] += 1
                publish_counters()
            except (ConnectionError, RuntimeError):
                # A dead browser transport ends this media owner. Treating it
                # as malformed RTP would leave a zombie UDP session spinning.
                raise
            except Exception as err:  # noqa: BLE001 - media path must stay alive on bad packets.
                counters["drop_error"] += 1
                _LOGGER.debug("HA softphone RTP RX drop: %s", err)

    rx_task = asyncio.create_task(rtp_to_ws())
    call_ended, remove_call_listener = _listen_for_call_end(
        hass, session.call_id, endpoint_id
    )
    active_sessions = require_runtime_data(hass).media.sessions_for("audio")
    active_key = (session.call_id, endpoint_id)
    active_sessions[active_key] = session
    transport_detached = False

    def validate_handoff():
        if closed.is_set() or transport_detached or active_sessions.get(active_key) is not session:
            raise RuntimeError("The browser media owner changed before handoff")
        if (media_state_lock.locked() or rtp_send_lock.locked() or dtmf_send_lock.locked()
                or any(not task.done() for task in dtmf_tasks)
                or applied_media_generation != session.media_generation):
            raise RuntimeError("Browser media has a pending negotiated update or telephone event")

    def handoff_transport(adopt):
        nonlocal transport_detached
        validate_handoff()
        state = session.audio_state
        state.remote_host, state.remote_port = incoming.remote_host, incoming.remote_port
        previous_protocol = transport.get_protocol()
        try:
            result = adopt(transport, state)
        except BaseException:
            if not state.transferred:
                if transport.get_protocol() is not previous_protocol:
                    transport.set_protocol(previous_protocol)
                raise
            # The successor committed before a later delivery failed. It owns
            # cleanup; the old WS must not close these same codecs or UDP fd.
            finish_handoff(state)
            raise
        finish_handoff(state)
        return result

    def finish_handoff(state):
        nonlocal transport_detached
        transport_detached = True
        closed.set()
        if handoff_requested is not None:
            handoff_requested.set()
        call_ended.set()
        session.audio_state = state
        state.transferred = True
        state.transport = transport

    session.handoff_transport = handoff_transport
    session.validate_handoff = validate_handoff
    audio_observers = {}
    def observe_audio(callback, on_end=None):
        detach_rx = rtp_decoder.add_pcm_observer(lambda pcm, fmt: callback("right", pcm, fmt))
        audio_observers[callback] = on_end
        def remove():
            detach_rx()
            audio_observers.pop(callback, None)
        return remove
    session.observe_audio = observe_audio
    from .call_recording import bind_browser_recording
    try:
        bind_browser_recording(require_runtime_data(hass), session, endpoint_id)
    except Exception:
        recording = owner_registry.resource_for(session.call_id, "recording") if owner_registry is not None else None
        if recording is not None:
            recording.end("capture_error")

    async def session_updates_to_ws() -> None:
        """Apply a committed re-INVITE and notify the attached browser."""

        observed_generation = int(session.media_generation)
        while not closed.is_set():
            await session.update_event.wait()
            session.update_event.clear()
            generation = int(session.media_generation)
            if generation == observed_generation:
                continue
            await refresh_media_state(generation)
            observed_generation = generation
            async with ws_send_lock:
                await ws.send_json(negotiation_payload(message_type="media_update"))

    async def send_dtmf(digit: str, duration_ms: int) -> bool:
        """Send one browser digit using RFC 4733, then SIP INFO fallback."""

        nonlocal sequence, timestamp, ssrc, dtmf_source
        event = telephone_event_code(digit)
        await refresh_media_state(int(session.media_generation))
        async with dtmf_send_lock:
            async with rtp_send_lock:
                # Capture one negotiated contract together with its media
                # generation. A later digit can use a later mapping.
                # Requested state may change before its browser owner can
                # apply it. Only the applied generation can retire a digit.
                contract = (sender_dtmf_contract() if session.media_generation == applied_media_generation
                            else applied_dtmf_contract)
                event_payload_type = contract.payload_type if contract is not None else None
                event_set = contract.events if contract is not None else frozenset()
                event_generation = applied_media_generation
                rtp_event = event is not None and event_payload_type is not None and event in event_set
                if rtp_event:
                    event_rate = max(1, int(contract.sample_rate))
                    audio_rate = rtp_encoder.fmt.rtp_clock_rate
                    if rtp_source.use_clock_rate(audio_rate):
                        sequence, timestamp, ssrc = rtp_source.sequence, rtp_source.timestamp, rtp_source.ssrc
                    shared_clock = event_rate == audio_rate
                    if not shared_clock and dtmf_source is None:
                        dtmf_source = rtp.AudioRtpSenderState.create()
                        if dtmf_source.ssrc == ssrc:
                            dtmf_source.ssrc = (ssrc ^ 0x80000000) or 1
                    event_timestamp = timestamp if shared_clock else dtmf_source.timestamp
                    event_ssrc = ssrc if shared_clock else dtmf_source.ssrc
            if closed.is_set() or transport_detached:
                return False
            if not rtp_event:
                fallback = session.send_dtmf_info
                if fallback is None:
                    return False
                result = fallback(digit, duration_ms=duration_ms)
                return bool(await result if asyncio.iscoroutine(result) else result)

            async def emit(duration: int, marker: bool, end: bool, timestamp_offset: int) -> bool:
                nonlocal sequence
                async with rtp_send_lock:
                    if closed.is_set() or applied_media_generation != event_generation:
                        return False
                    packet = rtp.build_packet(
                        rtp.RtpPacket(
                            payload_type=int(event_payload_type),
                            sequence=sequence if shared_clock else dtmf_source.sequence,
                            timestamp=rtp.next_timestamp(event_timestamp, timestamp_offset),
                            ssrc=event_ssrc,
                            payload=build_telephone_event_payload(
                                digit,
                                duration=duration,
                                end=end,
                            ),
                            marker=marker,
                        )
                    )
                    transport.sendto(packet, (incoming.remote_host, incoming.remote_port))
                    if rtcp is not None:
                        if shared_clock:
                            rtcp.observe_send(packet, clock_rate=event_rate)
                        else:
                            rtcp.observe_auxiliary_send(packet, clock_rate=event_rate)
                    if shared_clock:
                        sequence = rtp.next_sequence(sequence)
                        rtp_source.sequence = sequence
                    else:
                        dtmf_source.sequence = rtp.next_sequence(dtmf_source.sequence)
                return True

            sent = await send_rtp_dtmf_event(
                digit,
                clock_rate=event_rate,
                duration_ms=duration_ms,
                emit=emit,
            )
            if sent and not shared_clock:
                dtmf_source.timestamp = rtp.next_timestamp(
                    event_timestamp, round(max(40, min(5000, duration_ms)) * event_rate / 1000)
                )
            return sent

    def schedule_dtmf(digit: str, *, duration_ms: int = 160):
        if (closed.is_set() or transport_detached or call_ended.is_set()
                or active_sessions.get(active_key) is not session
                or telephone_event_code(digit) is None
                or session.remote_audio_connection_held
                or session.local_audio_direction not in {"sendonly", "sendrecv"}):
            return None
        task = asyncio.create_task(send_dtmf(digit, duration_ms),
            name=f"voip-browser-dtmf-{session.call_id}-{digit}")
        dtmf_tasks.add(task)
        task.add_done_callback(dtmf_tasks.discard)
        return task

    session.schedule_dtmf = schedule_dtmf

    async def browser_to_rtp() -> None:
        nonlocal sequence, timestamp
        observed_generation = int(session.media_generation)
        playout_buffer = BrowserPcmPlayout(rtp_encoder.input_format, counters)

        async def sync_tx_generation() -> bool:
            nonlocal observed_generation
            if observed_generation == session.media_generation:
                return False
            observed_generation = int(session.media_generation)
            await refresh_media_state(observed_generation)
            playout_buffer.reconfigure(rtp_encoder.input_format)
            counters["tx_playout_rebuffer"] += 1
            return True

        async def playout() -> None:
            nonlocal sequence, timestamp, ssrc
            next_deadline = loop.time()
            while not closed.is_set():
                if await sync_tx_generation():
                    playout_buffer.restart_prefill()
                pcm = playout_buffer.next_frame(rtp_encoder.input_format.sample_rate)

                if not (
                    session.remote_audio_connection_held
                    or session.local_audio_direction not in {"sendonly", "sendrecv"}
                ):
                    async with rtp_send_lock:
                        # No await separates codec selection, encoding and its
                        # RTP header. The browser PCM contract stays unchanged.
                        encoder = rtp_encoder
                        payload = encoder.encode(pcm)
                        wire_format = encoder.fmt
                        if rtp_source.use_clock_rate(wire_format.rtp_clock_rate):
                            sequence, timestamp, ssrc = rtp_source.sequence, rtp_source.timestamp, rtp_source.ssrc
                        if payload:
                            packet = rtp.build_packet(
                                rtp.RtpPacket(
                                    payload_type=wire_format.payload_type,
                                    sequence=sequence,
                                    timestamp=timestamp,
                                    ssrc=ssrc,
                                    payload=payload,
                                )
                            )
                            transport.sendto(packet, (incoming.remote_host, incoming.remote_port))
                            if rtcp is not None:
                                rtcp.update_sender(ssrc, wire_format.rtp_clock_rate)
                                rtcp.observe_send(packet, clock_rate=wire_format.rtp_clock_rate)
                            sequence = rtp.next_sequence(sequence)
                            rtp_source.sequence = sequence
                            if debug_capture is not None:
                                debug_capture.note_rtp_tx(loop.time())
                            counters["rtp_tx"] += 1
                            counters["rtp_tx_bytes"] += len(packet)
                else:
                    counter = (
                        "drop_connection_hold"
                        if session.remote_audio_connection_held
                        else "drop_direction"
                    )
                    counters[counter] += 1
                timestamp = rtp.next_timestamp(
                    timestamp, rtp_encoder.fmt.rtp_timestamp_step
                )
                rtp_source.timestamp = timestamp
                counters["tx_playout_depth"] = len(playout_buffer.frames)
                publish_counters()
                frame_delay = playout_buffer.frame_ms / 1000
                next_deadline += frame_delay
                now = loop.time()
                if next_deadline <= now:
                    next_deadline = now + frame_delay
                await asyncio.sleep(next_deadline - now)

        playout_task = asyncio.create_task(playout())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        control = json.loads(str(msg.data))
                        if isinstance(control, dict) and control.get("type") == "audio_ready":
                            if playback is not None:
                                playback.ready(ws)
                            continue
                        parsed = _parse_browser_dtmf_control(str(msg.data))
                        if parsed is None:
                            continue
                        digit, duration_ms = parsed
                        schedule_dtmf(digit, duration_ms=duration_ms)
                    except (TypeError, ValueError, json.JSONDecodeError) as err:
                        _LOGGER.debug("HA softphone DTMF control rejected: %s", err)
                    continue
                if msg.type != WSMsgType.BINARY:
                    if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                        break
                    continue
                try:
                    await sync_tx_generation()
                    counters["ws_rx"] += 1
                    pcm = decode_audio_frame(bytes(msg.data))
                    expected = int(browser_plan.microphone.nominal_frame_bytes)
                    if len(pcm) != expected:
                        raise ValueError(f"browser PCM frame has {len(pcm)} bytes, expected {expected}")
                    if playback is not None:
                        # Older duplex cards start capture after committing both worklets.
                        playback.ready(ws)
                    if debug_capture is not None:
                        debug_capture.note_ws_rx(loop.time(), pcm)
                    if (session.remote_audio_connection_held
                            or session.local_audio_direction not in {"sendonly", "sendrecv"}):
                        continue
                    for observer in tuple(audio_observers):
                        try:
                            observer("left", pcm, browser_plan.microphone)
                        except Exception:
                            audio_observers.pop(observer, None)
                    for converted in tx_converter.convert(pcm):
                        playout_buffer.append(converted)
                except Exception as err:  # noqa: BLE001 - malformed frames cannot stop call control.
                    counters["tx_error"] += 1
                    _LOGGER.debug("HA softphone browser audio TX drop: %s", err)
        finally:
            playout_task.cancel()
            await asyncio.gather(playout_task, return_exceptions=True)

    browser_task = asyncio.create_task(browser_to_rtp())
    lifetime_task = asyncio.create_task(call_ended.wait())
    update_task = asyncio.create_task(session_updates_to_ws())
    try:
        critical_tasks = {browser_task, lifetime_task, rx_task, update_task}
        done, _pending = await asyncio.wait(
            critical_tasks,
            return_when=asyncio.FIRST_COMPLETED,
        )
        media_task_ended = bool(done - {browser_task, lifetime_task})
        if media_task_ended:
            for task in done - {browser_task, lifetime_task}:
                if task.cancelled():
                    continue
                error = task.exception()
                if error is not None:
                    _LOGGER.warning(
                        "HA softphone audio media task failed call_id=%s task=%s error=%s",
                        session.call_id,
                        task.get_name(),
                        error,
                    )
        if lifetime_task in done or media_task_ended:
            ws.force_close()
            if websocket_transport is not None:
                websocket_transport.close()
            browser_task.cancel()
            await asyncio.gather(browser_task, return_exceptions=True)
        if browser_task in done and not browser_task.cancelled():
            browser_task.result()
    finally:
        closed.set()
        if not transport_detached:
            rtp_decoder.close()
            rtp_encoder.close()
        remove_call_listener()
        session.schedule_dtmf = None
        session.handoff_transport = None
        session.validate_handoff = None
        session.audio_state = None
        session.observe_audio = None
        for on_end in tuple(audio_observers.values()):
            if on_end is not None:
                on_end("media_ended")
        audio_observers.clear()
        if active_sessions.get(active_key) is session:
            active_sessions.pop(active_key, None)
        for task in (rx_task, browser_task, lifetime_task, update_task):
            task.cancel()
        for task in tuple(dtmf_tasks):
            task.cancel()
        if not transport_detached:
            transport.close()
        caller_cancelled = False
        try:
            await async_wait_for_cleanup(
                asyncio.gather(
                    rx_task,
                    browser_task,
                    lifetime_task,
                    update_task,
                    *tuple(dtmf_tasks),
                    return_exceptions=True,
                )
            )
        except asyncio.CancelledError:
            caller_cancelled = True
        publish_counters(force=True)
        _LOGGER.info(
            "HA softphone audio websocket detached call_id=%s ws_rx=%d rtp_tx=%d rtp_rx=%d ws_tx=%d "
            "drop_addr=%d drop_pt=%d drop_size=%d drop_error=%d drop_rx_queue=%d "
            "drop_tx_queue=%d tx_error=%d playout_peak=%d late_discard=%d plc=%d rebuffer=%d",
            session.call_id,
            counters["ws_rx"],
            counters["rtp_tx"],
            counters["rtp_rx"],
            counters["ws_tx"],
            counters["drop_addr"],
            counters["drop_payload_type"],
            counters["drop_payload_size"],
            counters["drop_error"],
            protocol.dropped_packets,
            counters["drop_tx_queue"],
            counters["tx_error"],
            counters["tx_playout_peak"],
            counters["tx_playout_late_discard"],
            counters["tx_playout_plc"],
            counters["tx_playout_rebuffer"],
        )
        if debug_capture is not None:
            _schedule_debug_capture_write(hass, debug_capture, counters)
        if caller_cancelled:
            raise asyncio.CancelledError


async def _run_application_audio_session(hass, ws, session, *, endpoint_id, playback,
                                          handoff_requested=None):
    """Deliver call-owned paging PCM, with no browser capture or RTP loopback."""
    media = session.application_playback
    registry = require_runtime_data(hass).sip
    owner_session = (registry.get_session(registry.resolve_session_id(session.call_id))
                     if registry is not None else None)
    owner_token = session.call_token

    async def output():
        loop = asyncio.get_running_loop()
        while not media.closed.is_set():
            await playback.wait_ready()
            pcm = await media.tx_queue.get()
            try:
                await ws.send_bytes(encode_audio_frame(pcm))
                media.counters["ws_tx"] += 1
                media.last_output_deadline = loop.time() + session.recv_format.audio_format.frame_ms / 1000
                await asyncio.sleep(max(0, media.last_output_deadline - loop.time()))
            finally:
                media.tx_queue.task_done()

    async def controls():
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    payload = json.loads(str(msg.data))
                except (TypeError, ValueError):
                    continue
                if isinstance(payload, dict) and payload.get("type") == "audio_ready":
                    playback.ready(ws)
            elif msg.type == WSMsgType.BINARY:
                # A recipient cannot inject microphone PCM into the announcement.
                media.counters["drop_direction"] += 1
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                return

    call_ended, remove_listener = _listen_for_call_end(hass, session.call_id, endpoint_id)
    tasks = set()
    try:
        await ws.send_json({"state": "in_call", "call_id": session.call_id,
            "tx_format": session.send_format.audio_format.wire_token(),
            "rx_format": session.recv_format.audio_format.wire_token(),
            "selected_tx_format": session.send_format.audio_format.wire_token(),
            "selected_rx_format": session.recv_format.audio_format.wire_token(),
            "audio_direction": "recvonly", "video_active": False})
        tasks = {asyncio.create_task(output()), asyncio.create_task(controls()),
                 asyncio.create_task(call_ended.wait()), asyncio.create_task(media.closed.wait())}
        if handoff_requested is not None:
            tasks.add(asyncio.create_task(handoff_requested.wait()))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled() and task.exception() is not None and not media.closed.is_set():
                error = task.exception()
                # Playback closes before the media resource during teardown.
                # Only this captured call generation can make that close normal.
                if (isinstance(error, ConnectionError) and owner_session is not None
                        and owner_token is not None and owner_session.token == owner_token
                        and owner_session.termination_started.is_set()):
                    continue
                media.counters["tx_error"] += 1
                task.result()
    finally:
        remove_listener()
        for task in tasks:
            task.cancel()
        await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
        ws.force_close()
        if handoff_requested is None or not handoff_requested.is_set():
            await media.stop("browser_disconnected")


async def _run_conference_audio_session(
    hass: HomeAssistant,
    ws: web.WebSocketResponse,
    session: _SoftphoneMediaSession,
    *,
    handoff_requested: asyncio.Event | None = None,
    endpoint_id: str,
) -> None:
    conference_queue = session.conference_queue
    if conference_queue is None:
        _LOGGER.error("HA softphone conference session has no media queue call_id=%s", session.call_id)
        await ws.close(code=1011, message=b"Conference media queue unavailable")
        return
    closed = asyncio.Event()
    counters = {
        "ws_rx": 0,
        "ws_tx": 0,
        "rtp_rx": 0,
        "rtp_tx": 0,
        "rtp_rx_bytes": 0,
        "rtp_tx_bytes": 0,
        "drop_addr": 0,
        "drop_payload_type": 0,
        "drop_error": 0,
        "drop_tx_queue": 0,
        "tx_error": 0,
        "tx_silence_keepalive": 0,
    }
    await ws.send_json(
        {
            "state": "in_call",
            "call_id": session.call_id,
            "tx_format": session.send_format.audio_format.wire_token(),
            "rx_format": session.recv_format.audio_format.wire_token(),
            "selected_tx_format": session.send_format.audio_format.wire_token(),
            "selected_rx_format": session.recv_format.audio_format.wire_token(),
            "selected_tx_rtp_format": session.send_format.wire_token(),
            "selected_rx_rtp_format": session.recv_format.wire_token(),
        }
    )
    _LOGGER.info("HA softphone conference websocket attached call_id=%s room=%s", session.call_id, session.conference_room)

    async def room_to_ws() -> None:
        while not closed.is_set():
            pcm = await conference_queue.get()
            await ws.send_bytes(encode_audio_frame(pcm))
            counters["ws_tx"] += 1

    async def browser_to_room() -> None:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                try:
                    pcm = decode_audio_frame(bytes(msg.data))
                    expected = int(
                        session.send_format.audio_format.nominal_frame_bytes
                    )
                    if len(pcm) != expected:
                        raise ValueError(
                            f"browser PCM frame has {len(pcm)} bytes, expected {expected}"
                        )
                    manager = conference_component(hass)
                    if manager is not None:
                        manager.push_ha_audio(session.call_id, pcm)
                    counters["ws_rx"] += 1
                except Exception as err:  # noqa: BLE001 - keep media path alive.
                    counters["tx_error"] += 1
                    _LOGGER.debug("HA softphone conference audio TX drop: %s", err)
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                break

    rx_task = asyncio.create_task(room_to_ws())
    browser_task = asyncio.create_task(browser_to_room())
    call_ended, remove_call_listener = _listen_for_call_end(
        hass, session.call_id, endpoint_id
    )
    lifetime_task = asyncio.create_task(call_ended.wait())
    try:
        done, _pending = await asyncio.wait(
            {rx_task, browser_task, lifetime_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if rx_task in done and not rx_task.cancelled():
            error = rx_task.exception()
            if error is not None:
                _LOGGER.warning(
                    "HA softphone conference media sender failed call_id=%s error=%s",
                    session.call_id,
                    error,
                )
            ws.force_close()
        if lifetime_task in done:
            ws.force_close()
            browser_task.cancel()
            await asyncio.gather(browser_task, return_exceptions=True)
        if browser_task in done and not browser_task.cancelled():
            browser_task.result()
    finally:
        closed.set()
        remove_call_listener()
        rx_task.cancel()
        browser_task.cancel()
        lifetime_task.cancel()
        caller_cancelled = False
        try:
            await async_wait_for_cleanup(
                asyncio.gather(
                    rx_task,
                    browser_task,
                    lifetime_task,
                    return_exceptions=True,
                )
            )
        except asyncio.CancelledError:
            caller_cancelled = True
        # A browser media WebSocket is not the conference call controller.
        # Reloading a dashboard (or handing ownership to a new card instance)
        # must only detach this consumer; explicit hangup owns room teardown.
        store = _ha_softphone_store(hass, endpoint_id)
        if str(store.get("call_id") or "") == session.call_id:
            store.update(
                {
                    "last_sip_event": (
                        "conference_media_handoff"
                        if handoff_requested is not None and handoff_requested.is_set()
                        else "conference_media_detached"
                    ),
                    **counters,
                }
            )
            _publish_ha_softphone_state(hass, endpoint_id=endpoint_id)
        if caller_cancelled:
            raise asyncio.CancelledError
