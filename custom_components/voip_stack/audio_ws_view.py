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
from .core.sip_stun import is_stun_message as is_stun_message
from .audio_ws import decode_audio_frame, encode_audio_frame
from .audio_ws_frames import BrowserAudioReceiver as BrowserAudioReceiver, BrowserPcmPlayout, DeferredAudioFrames as DeferredAudioFrames
from .browser_playback import BROWSER_MEDIA_START_TIMEOUT, BrowserPlayback
from .browser_media_descriptor import browser_media_descriptor, browser_media_playback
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
    RtpDtmfDecoder as RtpDtmfDecoder,
    build_telephone_event_payload as build_telephone_event_payload,
    send_rtp_dtmf_event as send_rtp_dtmf_event,
    telephone_event_code,
)
from .media_debug import merge_media_debug
from .media_paths import debug_capture_path
from .media_call_lifetime import (
    active_media_call,
    listen_for_media_call_end as _listen_for_call_end,
)
from .queue_utils import drain_queue, put_drop_oldest
from .runtime_data import registration_data, require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .core.rtp_payload import RtpPayloadEncoder as RtpPayloadEncoder
from .rtp_audio_receiver import RtpAudioReceiver as RtpAudioReceiver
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
    frame_audio: Any = None
    local_ssrc: int = 0
    rtp_source: rtp.AudioRtpSenderState | None = None
    media_generation: int = 0
    update_event: asyncio.Event = field(default_factory=asyncio.Event)
    audio_leg: Any = None
    defer_attachment: bool = False
    prepared_attachment: Any = None
    prepare_attachment: Callable | None = None
    commit_attachment: Callable | None = None
    activate_attachment: Callable | None = None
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
    if session is None:
        return _MAX_BROWSER_AUDIO_MESSAGE_BYTES
    if session.frame_audio is not None:
        frame_bytes = session.frame_audio.input_format.nominal_frame_bytes
        if not 0 < frame_bytes <= MAX_PCM_FRAME_BYTES:
            raise ValueError("browser PCM port frame exceeds the local size bound")
        return max(_MAX_BROWSER_AUDIO_MESSAGE_BYTES, frame_bytes + 1)
    if not session.local_rtp_port:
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
                    playback = browser_media_playback(prepared.registry, context.call_id, endpoint_id)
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
                            document_owner=owner,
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


def _active_softphone_media_session(hass, endpoint_id):
    active = active_media_call(hass, endpoint_id)
    if active is None:
        return None
    from .audio_media_leg import acquire_audio_leg, acquire_client_audio
    from .media_ports import attach_leg_media
    from .local_call_media import ApplicationCallSource

    registry, call_id = active.registry, active.call_id
    owner_session = registry.get_session(registry.resolve_session_id(call_id))
    if owner_session is None or not owner_session.live:
        return None
    item = browser_media_descriptor(registry, call_id, endpoint_id) or {}
    application_playback = item.get("application_playback")
    if application_playback is not None:
        from .browser_paging import BROWSER_PAGING_PCM, BrowserPagingMedia
        application = registry.resource_for(call_id, "browser_paging")
        if (not isinstance(application_playback, BrowserPagingMedia) or application is None
                or application.media is not application_playback or owner_session.control.application is not application
                or owner_session.metadata.get("endpoint_id") != endpoint_id):
            return None
        fmt = RtpPcmFormat(96, "L16", BROWSER_PAGING_PCM.sample_rate, 1, BROWSER_PAGING_PCM.frame_ms)
        return _SoftphoneMediaSession(call_id=call_id, call_token=owner_session.token,
            local_rtp_port=0, remote_rtp_host="", remote_rtp_port=0, send_format=fmt,
            recv_format=fmt, local_audio_direction="recvonly", application_playback=application_playback)
    if (frame_audio := item.get("frame_audio")) is not None:
        participant = owner_session.browser_participant(endpoint_id)
        if (participant is None or participant.frame_transport is not frame_audio
                or frame_audio.closed or frame_audio.quiesced):
            return None
        return _SoftphoneMediaSession(call_id=call_id, call_token=owner_session.token,
            local_rtp_port=0, remote_rtp_host="", remote_rtp_port=0,
            send_format=frame_audio.input_format, recv_format=frame_audio.output_format,
            frame_audio=frame_audio)
    media = item.get("audio_leg")
    source = item.get("invite")
    source_client = registry.source_sip_client_for(call_id) if isinstance(source, ApplicationCallSource) else None
    client = source_client or registry.sip_client_for(call_id)
    if media is None and source is not None and item.get("local_rtp_port"):
        source_leg = registry.client_leg_for(source_client, call_id=call_id) if source_client is not None else None
        if source_client is not None and source_leg is None:
            return None
        media = acquire_audio_leg(hass, source, int(item["local_rtp_port"]),
            reservation=item.get("rtp_reservation"), sender=item.get("audio_rtp_source"))
        leg_id = source_leg.leg_id if source_leg is not None else source.call_id
        attach_leg_media(hass, call_id, leg_id, "audio", media)
        if source_client is not None:
            source_client.audio_media = media
        item["audio_leg"] = media
    if media is None and client is not None:
        from .media_call_lifetime import selected_browser_dialog
        dialog = selected_browser_dialog(registry, call_id)
        if dialog is not None:
            media = acquire_client_audio(hass, client, call_id=call_id, contract=dialog)
    if media is None or media.closed:
        return None
    contract = media.contract
    fields = {name: getattr(contract, name) for name in (
        "remote_rtp_host", "remote_rtp_port", "send_format", "recv_format", "recv_formats",
        "send_formats", "match_received_codec", "local_audio_direction", "remote_audio_connection_held",
        "dtmf_payload_type", "dtmf_clock_rate", "dtmf_events", "recv_dtmf_formats", "send_dtmf_formats",
        "remote_audio_rtcp_host", "remote_audio_rtcp_port", "audio_rtcp_allowed", "audio_rtcp_min_interval")}
    outgoing = media.outgoing_dtmf_format()
    def dtmf(digit):
        from .dtmf_events import publish_dtmf_event
        publish_dtmf_event(hass, call_id=call_id, dest_call_id="", caller=owner_session.caller,
            callee=owner_session.callee, side="right" if client else "left", digit=digit, transport="rtp_event")
    async def inbound_info(digit, *, duration_ms):
        from .sip_leg_control import send_inbound_dtmf
        if not owner_session.owns(owner_session.token):
            return False
        return await send_inbound_dtmf(require_runtime_data(hass),
            str(getattr(source, "call_id", "") or call_id), digit, duration_ms=duration_ms)
    return _SoftphoneMediaSession(call_id=call_id, call_token=owner_session.token,
        local_rtp_port=media.local_port, audio_leg=media, rtp_source=media.sender,
        signaling_host=contract.source_host, on_dtmf=dtmf,
        send_dtmf_payload_type=outgoing.payload_type if outgoing else None,
        send_dtmf_clock_rate=outgoing.sample_rate if outgoing else 8000,
        send_dtmf_events=outgoing.events if outgoing else frozenset(),
        send_dtmf_info=client.send_dtmf_info if client is not None else inbound_info,
        defer_attachment=bool(item.get("defer_audio_commit")), **fields)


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
                    session = require_runtime_data(hass).sip.control_session(lease.call_id)
                    if (session is None or lease.endpoint_id not in session.endpoint_claims
                            or session.browser_participant(lease.endpoint_id) is None):
                        continue
                    from .dtmf_events import publish_dtmf_event

                    publish_dtmf_event(
                        hass,
                        call_id=lease.call_id,
                        dest_call_id=lease.call_id,
                        caller=session.caller,
                        callee=session.callee,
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
            store["last_media_event"] = "local_audio_detached"
            _publish_ha_softphone_state(hass, endpoint_id=lease.endpoint_id)


async def _run_audio_session(hass, ws, session, websocket_transport=None, *,
                             handoff_requested=None, endpoint_id, playback=None, document_owner=None):
    if session.application_playback is not None:
        await _run_application_audio_session(hass, ws, session,
            handoff_requested=handoff_requested, endpoint_id=endpoint_id, playback=playback)
        return
    if session.frame_audio is not None:
        await _run_frame_audio_session(hass, ws, session,
            endpoint_id=endpoint_id, document_owner=document_owner)
        return
    from .audio_media_leg import acquire_audio_leg
    from .local_call_media import LocalAudioContract
    from .media_ports import attach_leg_media

    registry = require_runtime_data(hass).sip
    owner = registry.get_session(registry.resolve_session_id(session.call_id))
    if owner is None or not owner.live or (session.call_token is not None and owner.token != session.call_token):
        return
    leg = session.audio_leg
    if leg is None:
        contract = LocalAudioContract(call_id=session.call_id,
            **{name: getattr(session, name) for name in LocalAudioContract.__dataclass_fields__
               if name not in {"call_id", "source_host", "remote_sdp", "dtmf_direction"}} ,
            source_host=session.signaling_host)
        leg = session.audio_leg = acquire_audio_leg(hass, contract, session.local_rtp_port,
            reservation=session.rtp_reservation, rtp_socket=session.rtp_socket,
            rtcp_socket=session.rtcp_socket, sender=session.rtp_source)
        attach_leg_media(hass, session.call_id, session.call_id, "audio", leg)
    loop = asyncio.get_running_loop()
    closed, connected = asyncio.Event(), asyncio.Event()
    queue = asyncio.Queue(maxsize=_rx_queue_frame_limit(leg.contract.recv_format.frame_ms))
    ws_send_lock = asyncio.Lock()
    browser_plan = plan_browser_audio(leg.contract.send_format, leg.contract.recv_format)
    counters = dict.fromkeys(("ws_rx", "ws_tx", "rtp_rx", "rtp_tx", "rtp_rx_bytes", "rtp_tx_bytes",
        "drop_addr", "drop_payload_type", "drop_payload_size", "drop_error", "drop_rx_queue",
        "drop_tx_queue", "tx_error", "tx_silence_keepalive", "tx_playout_depth", "tx_playout_peak",
        "tx_playout_late_discard", "tx_playout_plc", "tx_playout_rebuffer", "drop_direction",
        "drop_connection_hold", "dtmf_rx_events"), 0)
    playout = BrowserPcmPlayout(browser_plan.microphone, counters)
    attachment = None
    pending_resume = False
    applied_generation = leg.media_generation
    notified_control = None
    last_counter_event = 0.0
    audio_observers = {}
    dtmf_tasks = set()
    directory = debug_capture_path(hass) if media_capture_enabled(hass) else None
    capture = (_DebugAudioCapture(session.call_id, directory=directory,
        rx_format=browser_plan.speaker, tx_format=browser_plan.microphone) if directory is not None else None)

    def discontinuity():
        nonlocal pending_resume
        counters["drop_rx_queue"] += drain_queue(queue)
        pending_resume = leg.receiver.last_gap_ms > leg.contract.recv_format.frame_ms * 2

    def receive_pcm(pcm, fmt):
        nonlocal pending_resume
        if closed.is_set():
            return
        counters["rtp_rx"] = leg.counters["rtp_rx"]
        if put_drop_oldest(queue, (pcm, fmt, pending_resume)):
            counters["drop_rx_queue"] += 1
        pending_resume = False

    def receive_dtmf(report):
        if report.first:
            counters["dtmf_rx_events"] += 1
            if session.on_dtmf is not None:
                session.on_dtmf(report.digit)

    def prepare_attachment(audio_leg=None, *, media_update=None):
        if closed.is_set():
            raise RuntimeError("The browser connection ended")
        target = audio_leg or leg
        contract = media_update.contract if media_update is not None else target.contract
        plan = plan_browser_audio(contract.send_format, contract.recv_format)
        prepared = target.prepare_consumer(session, on_pcm=receive_pcm, pcm_format=plan.speaker,
            on_dtmf=receive_dtmf, on_discontinuity=discontinuity, variable_pcm=True,
            media_update=media_update)
        from .media_signaling import prepare_browser_audio_strategy
        prepare_browser_audio_strategy(hass, session.call_id, endpoint_id, prepared)
        session.prepared_attachment = prepared
        return prepared

    def activate_attachment(*, prepared=None):
        nonlocal attachment, leg, browser_plan, applied_generation, remove_revision
        # A rollback can restore the installed attachment while another
        # transaction already owns the next prepared slot. Publishing that
        # restored binding must not overwrite the successor's preparation.
        prepared = prepared if prepared is not None else session.prepared_attachment
        if closed.is_set() or prepared is None or not prepared.attachment.current:
            raise RuntimeError("The browser connection was not committed")
        previous = attachment
        attachment = prepared.attachment
        if previous is not None and previous is not attachment:
            previous.detach()
        if leg is not prepared.leg:
            remove_revision()
            leg = session.audio_leg = prepared.leg
            remove_revision = leg.observe_revision(session.update_event.set)
            for callback, (on_end, remove_pcm) in tuple(audio_observers.items()):
                remove_pcm()
                audio_observers[callback] = (on_end, observe_received(callback, on_end))
            browser_plan = plan_browser_audio(leg.contract.send_format, leg.contract.recv_format)
            playout.reconfigure(browser_plan.microphone)
            playout.restart_prefill()
            counters["drop_rx_queue"] += drain_queue(queue)
            session.local_rtp_port = leg.local_port
            applied_generation = -1
            session.update_event.set()
        connected.set()

    def commit_attachment():
        prepared = session.prepared_attachment or prepare_attachment()
        prepared.commit(flush=False)
        activate_attachment()
        prepared.finish()
        prepared.leg.flush_pending()
        return attachment

    session.prepare_attachment, session.commit_attachment = prepare_attachment, commit_attachment
    session.activate_attachment = activate_attachment
    prepare_attachment()
    remove_revision = leg.observe_revision(session.update_event.set)
    call_ended, remove_call_listener = _listen_for_call_end(
        hass, session.call_id, endpoint_id, token=session.call_token)
    active_sessions = require_runtime_data(hass).media.sessions_for("audio")
    active_key = session.call_id, endpoint_id
    active_sessions[active_key] = session

    def observe_received(callback, on_end):
        observed_leg = leg
        def receive(pcm, fmt):
            if leg is observed_leg and attachment is not None and attachment.current:
                callback("right", pcm, fmt)
        return leg.observe_pcm(receive, on_end)

    def observe_audio(callback, on_end=None):
        previous = audio_observers.pop(callback, None)
        if previous is not None:
            previous[1]()
        audio_observers[callback] = (on_end, observe_received(callback, on_end))
        def remove():
            current = audio_observers.pop(callback, None)
            if current is not None:
                current[1]()
        return remove
    session.observe_audio = observe_audio

    def participant_state():
        participant = owner.browser_participant(endpoint_id)
        return participant.state if participant is not None and owner.live else "idle"

    def negotiation_payload(message_type=""):
        contract = leg.contract
        value = dict(state=participant_state(),
            call_id=session.call_id, tx_format=browser_plan.microphone.wire_token(),
            rx_format=browser_plan.speaker.wire_token(), selected_tx_format=browser_plan.microphone.wire_token(),
            selected_rx_format=browser_plan.speaker.wire_token(), selected_tx_rtp_format=contract.send_format.wire_token(),
            selected_rx_rtp_format=contract.recv_format.wire_token(), audio_direction=contract.local_audio_direction,
            remote_connection_held=contract.remote_audio_connection_held)
        if message_type:
            value["type"] = message_type
        return value

    def control_state_ready():
        # A confirmed 200 may apply its media before the participant commits
        # in_call. Keep provisional audio available until that same authority
        # commits the answer; delayed HA rendering cannot decide this cutover.
        if applied_generation != leg.media_generation:
            return False
        state = participant_state()
        if state not in {"calling", "ringing", "remote_ringing", "connecting"}:
            return True
        client = registry.sip_client_for(session.call_id)
        return client is None or client.dialog is None

    async def notify_control():
        nonlocal notified_control
        if not control_state_ready():
            return
        control = (leg, applied_generation, negotiation_payload())
        if notified_control == control:
            return
        observed_leg, observed_attachment = leg, attachment
        async with ws_send_lock:
            if (leg is not observed_leg or attachment is not observed_attachment
                    or attachment is not None and not attachment.current
                    or not control_state_ready()):
                return
            payload = negotiation_payload()
            control = (leg, applied_generation, payload)
            if notified_control == control:
                return
            await ws.send_json(dict(payload, type="media_update"))
            notified_control = control

    def publish_counters(force=False):
        nonlocal last_counter_event
        if not force and loop.time() - last_counter_event < (.5 if debug_mode(hass) else 5):
            return
        last_counter_event = loop.time()
        store = _ha_softphone_store(hass, endpoint_id)
        if str(store.get("call_id") or store.get("last_terminal_call_id") or "") != session.call_id:
            return
        for key in ("rtp_rx", "rtp_tx", "rtp_rx_bytes", "rtp_tx_bytes"):
            counters[key] = leg.counters[key]
        for destination, source in (("drop_addr", "drop_addr"), ("drop_payload_type", "drop_payload"),
                ("drop_payload_size", "drop_payload_size"), ("drop_direction", "drop_direction")):
            counters[destination] = leg.counters[source]
        counters["drop_error"] = leg.counters["decode_error"] - leg.counters["drop_payload_size"]
        store.update(active_tx_rtp_format=leg.encoder.fmt.wire_token(),
            rtp_tx_packets=counters["rtp_tx"], rtp_rx_packets=counters["rtp_rx"],
            rtp_tx_bytes=counters["rtp_tx_bytes"], rtp_rx_bytes=counters["rtp_rx_bytes"])
        if store.get("call_id"):
            store["last_media_event"] = "rtp_media"
        if debug_mode(hass):
            merge_media_debug(store, call_id=session.call_id, channel="audio", values={
                "local_rtp_port": leg.local_port, "remote_rtp_host": leg.remote_host,
                "remote_rtp_port": leg.remote_port, "tx_format": browser_plan.microphone.wire_token(),
                "rx_format": browser_plan.speaker.wire_token(), **counters})
        _publish_ha_softphone_state(hass, endpoint_id=endpoint_id)

    async def refresh():
        nonlocal browser_plan, applied_generation, capture
        if attachment is not None and not attachment.current:
            return
        if applied_generation != leg.media_generation:
            next_plan = plan_browser_audio(leg.contract.send_format, leg.contract.recv_format)
            converter = PcmFrameConverter(leg.receiver.output_pcm, next_plan.speaker)
            if attachment is not None:
                attachment.pcm_format, attachment.converter = next_plan.speaker, converter
            browser_plan, applied_generation = next_plan, leg.media_generation
            playout.reconfigure(next_plan.microphone)
            playout.restart_prefill()
            counters["tx_playout_rebuffer"] += 1
            counters["drop_rx_queue"] += drain_queue(queue)
            if capture is not None:
                _schedule_debug_capture_write(hass, capture, counters)
                capture = _DebugAudioCapture(session.call_id, directory=directory,
                    rx_format=next_plan.speaker, tx_format=next_plan.microphone)
        await notify_control()

    async def rtp_to_ws():
        if playback is not None:
            await playback.wait_ready()
        await connected.wait()
        while not closed.is_set():
            pcm, fmt, resume = await queue.get()
            if attachment is None or not attachment.current:
                return
            if fmt != browser_plan.speaker:
                continue
            observed_attachment = attachment
            async with ws_send_lock:
                if attachment is not observed_attachment or not attachment.current:
                    return
                if resume:
                    await ws.send_json({"type": "remote_silence_resume"})
                    if attachment is not observed_attachment or not attachment.current:
                        continue
                if capture is not None:
                    capture.note_rtp_rx(loop.time(), pcm)
                await ws.send_bytes(encode_audio_frame(pcm))
                if capture is not None:
                    capture.note_ws_send(loop.time())
                counters["ws_tx"] += 1
            publish_counters()

    async def playout_loop():
        await connected.wait()
        deadline = loop.time()
        while not closed.is_set() and attachment.current:
            await refresh()
            if closed.is_set() or not attachment.current:
                return
            fmt = browser_plan.microphone
            while not leg.queued_pcm_frames:
                pcm = playout.next_frame(fmt.sample_rate)
                leg.queue_pcm(pcm, fmt)
            sent = leg.send_queued_pcm()
            sent_at = loop.time()
            if capture is not None and sent:
                capture.note_rtp_tx(sent_at)
            counters["tx_playout_depth"] = len(playout.frames)
            publish_counters()
            interval = leg.encoder.fmt.frame_ms / 1000
            # Keep the negotiated average cadence through normal scheduler
            # jitter, but never catch up by sending two quanta back to back.
            deadline = max(deadline + interval, sent_at + interval / 2)
            await asyncio.sleep(max(0.0, deadline - loop.time()))

    async def fallback(digit, *, duration_ms):
        client = next((item.dialog for item in owner.legs.values()
            if getattr(item.dialog, "audio_media", None) is leg), None)
        send_info = client.send_dtmf_info if client is not None else session.send_dtmf_info
        if send_info is None:
            return False
        return await send_info(digit, duration_ms=duration_ms)

    def schedule_dtmf(digit, *, duration_ms=160):
        if attachment is None or not attachment.current:
            return None
        task = leg.schedule_dtmf(digit, duration_ms=duration_ms, connection=attachment, fallback=fallback)
        if task is not None:
            dtmf_tasks.add(task)
            task.add_done_callback(dtmf_tasks.discard)
        return task
    session.schedule_dtmf = schedule_dtmf

    async def browser_to_rtp():
        async for message in ws:
            if closed.is_set() or attachment is not None and not attachment.current:
                continue
            if message.type == WSMsgType.TEXT:
                try:
                    control = json.loads(str(message.data))
                    if isinstance(control, dict) and control.get("type") == "audio_ready":
                        if playback is not None:
                            playback.ready(ws)
                        continue
                    parsed = _parse_browser_dtmf_control(str(message.data))
                    if parsed is not None:
                        schedule_dtmf(parsed[0], duration_ms=parsed[1])
                except (ValueError, TypeError):
                    counters["tx_error"] += 1
            elif message.type == WSMsgType.BINARY:
                try:
                    observed_attachment = attachment
                    await refresh()
                    if (closed.is_set() or attachment is not observed_attachment
                            or attachment is not None and not attachment.current):
                        continue
                    pcm = decode_audio_frame(bytes(message.data))
                    if len(pcm) != browser_plan.microphone.nominal_frame_bytes:
                        raise ValueError("Invalid negotiated browser PCM frame size")
                    counters["ws_rx"] += 1
                    if playback is not None:
                        playback.ready(ws)
                    if capture is not None:
                        capture.note_ws_rx(loop.time(), pcm)
                    if attachment is not None and attachment.current:
                        for callback in tuple(audio_observers):
                            callback("left", pcm, browser_plan.microphone)
                    playout.append(pcm)
                except (ValueError, TypeError):
                    counters["tx_error"] += 1
            elif message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                return

    async def updates():
        while not closed.is_set():
            await session.update_event.wait()
            session.update_event.clear()
            await refresh()

    tasks = set()
    try:
        if not session.defer_attachment:
            commit_attachment()
            connection = registry.resource_for(session.call_id, "relay")
            attach_browser = getattr(connection, "attach_browser", None)
            if attach_browser is not None and connection.audio_leg is leg:
                attach_browser(session)
        await leg.start()
        initial_control = negotiation_payload()
        await ws.send_json(initial_control)
        notified_control = (leg, applied_generation, initial_control)
        publish_media_route(hass, session.call_id, "direct" if all(
            fmt.encoding in {"L8", "L16", "L24", "L32"} for fmt in
            (leg.contract.send_format, leg.contract.recv_format)) else "ha_transcoding")
        from .call_recording import bind_browser_recording
        bind_browser_recording(require_runtime_data(hass), session, endpoint_id)
        tasks = {asyncio.create_task(coro) for coro in
            (rtp_to_ws(), browser_to_rtp(), playout_loop(), updates(), call_ended.wait())}
        if handoff_requested is not None:
            tasks.add(asyncio.create_task(handoff_requested.wait()))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                raise task.exception()
        ws.force_close()
    finally:
        closed.set()
        if attachment is not None:
            attachment.detach()
        remove_revision()
        remove_call_listener()
        session.prepare_attachment = session.commit_attachment = session.activate_attachment = None
        session.schedule_dtmf = session.observe_audio = None
        for on_end, remove_pcm in tuple(audio_observers.values()):
            remove_pcm()
            if on_end is not None:
                on_end("media_ended")
        audio_observers.clear()
        if active_sessions.get(active_key) is session:
            active_sessions.pop(active_key, None)
        for task in (*tasks, *tuple(dtmf_tasks)):
            task.cancel()
        await async_wait_for_cleanup(asyncio.gather(*tasks, *tuple(dtmf_tasks), return_exceptions=True))
        publish_counters(force=True)
        _LOGGER.info(
            "HA softphone audio websocket detached call_id=%s ws_rx=%d rtp_tx=%d rtp_rx=%d ws_tx=%d "
            "drop_addr=%d drop_pt=%d drop_size=%d drop_error=%d drop_rx_queue=%d "
            "drop_tx_queue=%d tx_error=%d playout_peak=%d late_discard=%d plc=%d rebuffer=%d",
            session.call_id, counters["ws_rx"], counters["rtp_tx"], counters["rtp_rx"], counters["ws_tx"],
            counters["drop_addr"], counters["drop_payload_type"], counters["drop_payload_size"],
            counters["drop_error"], counters["drop_rx_queue"], counters["drop_tx_queue"], counters["tx_error"],
            counters["tx_playout_peak"], counters["tx_playout_late_discard"], counters["tx_playout_plc"],
            counters["tx_playout_rebuffer"])
        if capture is not None:
            _schedule_debug_capture_write(hass, capture, counters)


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

    call_ended, remove_listener = _listen_for_call_end(
        hass, session.call_id, endpoint_id, token=session.call_token)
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


async def _run_frame_audio_session(
    hass: HomeAssistant,
    ws: web.WebSocketResponse,
    session: _SoftphoneMediaSession,
    *,
    endpoint_id: str,
    document_owner,
) -> None:
    """Attach an authorized browser token to its permanent PCM participant."""
    from .media_leg import StaleMediaConnection
    registry = require_runtime_data(hass).sip
    call = registry.get_session(registry.resolve_session_id(session.call_id))
    participant = call.browser_participant(endpoint_id) if call is not None else None
    frame_audio = session.frame_audio

    def is_current():
        return (call is not None and call.live
            and (session.call_token is None or call.owns(session.call_token))
            and registry.get_session(call.call_id) is call
            and participant is not None and call.browser_participant(endpoint_id) is participant
            and participant.frame_transport is frame_audio)

    if document_owner is None or frame_audio is None or not is_current():
        await ws.close(code=1011, message=b"Browser audio participation unavailable")
        return
    lease = frame_audio.acquire_document(document_owner, is_current=is_current)
    counters = {"ws_rx": 0, "ws_tx": 0, "tx_error": 0, "drop_direction": 0}
    tasks = []
    remove_call_listener = None

    async def frames_to_browser():
        while lease.current:
            try:
                pcm = await lease.receive()
            except StaleMediaConnection:
                return
            if not lease.current:
                return
            await ws.send_bytes(encode_audio_frame(pcm))
            counters["ws_tx"] += 1

    async def browser_to_frames():
        async for message in ws:
            if not lease.current:
                return
            if message.type == WSMsgType.BINARY:
                try:
                    pcm = decode_audio_frame(bytes(message.data))
                    if lease.send(pcm):
                        counters["ws_rx"] += 1
                    else:
                        counters["drop_direction"] += 1
                except (TypeError, ValueError):
                    counters["tx_error"] += 1
            elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                return

    try:
        await ws.send_json({
            "state": "in_call", "call_id": session.call_id,
            "tx_format": frame_audio.input_format.wire_token(),
            "rx_format": frame_audio.output_format.wire_token(),
            "selected_tx_format": frame_audio.input_format.wire_token(),
            "selected_rx_format": frame_audio.output_format.wire_token(),
            "selected_tx_rtp_format": "", "selected_rx_rtp_format": "",
            "media_transport": "websocket",
            "audio_direction": frame_audio.document_direction,
            "remote_connection_held": False,
        })
        call_ended, remove_call_listener = _listen_for_call_end(
            hass, session.call_id, endpoint_id, token=session.call_token)
        sending = asyncio.create_task(frames_to_browser())
        receiving = asyncio.create_task(browser_to_frames())
        lifetime = asyncio.create_task(call_ended.wait())
        revoked = asyncio.create_task(lease.released.wait())
        handoff = asyncio.create_task(document_owner.handoff_requested.wait())
        tasks = [sending, receiving, lifetime, revoked, handoff]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if done - {receiving}:
            ws.force_close()
        for task in done:
            if not task.cancelled():
                task.result()
    finally:
        was_current = lease.current
        lease.release()
        if remove_call_listener is not None:
            remove_call_listener()
        for task in tasks:
            task.cancel()
        caller_cancelled = False
        try:
            await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
        except asyncio.CancelledError:
            caller_cancelled = True
        # A document release only detaches its token. The participant, mixer
        # attachment and membership remain until explicit call termination.
        store = _ha_softphone_store(hass, endpoint_id)
        if was_current and str(store.get("call_id") or "") == session.call_id:
            store.update(counters)
            store["last_media_event"] = "browser_audio_detached"
            _publish_ha_softphone_state(hass, endpoint_id=endpoint_id)
        if caller_cancelled:
            raise asyncio.CancelledError
