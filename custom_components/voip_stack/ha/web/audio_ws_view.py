# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Browser audio WebSocket for the browser phone media leg."""

from __future__ import annotations

from ...drivers.ws.frame_ports import document_audio_port
from ...drivers.ws.web_participation_driver import WebLegDriver


from ...drivers.ws.participants import find_document_participant




import asyncio
import contextlib
from dataclasses import dataclass
import json
import logging
from math import ceil
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any
import wave

from aiohttp import WSMsgType, web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from ...core.sip_stun import is_stun_message as is_stun_message
from ...core.media.audio_ws import decode_audio_frame, encode_audio_frame
from ...drivers.ws.audio_ws_frames import BrowserAudioReceiver as BrowserAudioReceiver, DeferredAudioFrames as DeferredAudioFrames
from ...drivers.ws.browser_playback import BROWSER_MEDIA_START_TIMEOUT
from ...drivers.ws.browser_media_descriptor import browser_media_descriptor, browser_media_owner_key, browser_media_playback
from ...pbx.call.session import CallToken
from ..configuration.config import media_capture_enabled
from ...core.audio_format import MAX_PCM_FRAME_BYTES
from ...core.utilities.debug_capture import (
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
from ...core.dtmf import (
    RtpDtmfDecoder as RtpDtmfDecoder,
    build_telephone_event_payload as build_telephone_event_payload,
    send_rtp_dtmf_event as send_rtp_dtmf_event,
    telephone_event_code,
)
from ..runtime.storage_paths import debug_capture_path
from .media_call_lifetime import (
    active_media_call,
    listen_for_media_call_end as _listen_for_call_end,
)
from ..runtime.entry import registration_data, require_runtime_data
from ...core.rtp_payload import RtpPayloadEncoder as RtpPayloadEncoder
from ...core.media.rtp_audio_receiver import RtpAudioReceiver as RtpAudioReceiver
from ...core.worker_tasks import WorkerTasks
from .media_ws_session import (
    async_claimed_media_websocket,
    async_prepare_media_websocket_request,
)
from .phone_views import phone_views
from .websocket_owner import (
    WebSocketOwnerBusyError,
)

if TYPE_CHECKING:
    from ...drivers.ws.paging import BrowserPagingMedia
    from ...drivers.ws.frame_audio_port import FrameAudioPort

_LOGGER = logging.getLogger(__name__)
_DEBUG_CAPTURE_SECONDS = 15
_DEBUG_TIMING_MAX_SAMPLES = 4096
# Keep control/conference small. SIP reserves the bounded PCM encoder envelope
# before prepare, so a claim handoff or re-INVITE cannot outgrow its reader.
_MAX_BROWSER_AUDIO_MESSAGE_BYTES = 4096


@dataclass(frozen=True, slots=True)
class DocumentAudioSession:
    """The permanent document participation selected by its exact media grant."""

    call_id: str
    call_token: CallToken
    document_id: str
    participant_id: str
    frame_audio: FrameAudioPort | None = None
    application_playback: BrowserPagingMedia | None = None


def _browser_audio_message_limit(session: DocumentAudioSession | None) -> int:
    """Bound the 48 kHz browser PCM edge across supported in-dialog packet quanta."""
    if session is None:
        return _MAX_BROWSER_AUDIO_MESSAGE_BYTES
    if session.frame_audio is not None:
        frame_bytes = session.frame_audio.input_format.nominal_frame_bytes
        if not 0 < frame_bytes <= MAX_PCM_FRAME_BYTES:
            raise ValueError("browser PCM port frame exceeds the local size bound")
        return max(_MAX_BROWSER_AUDIO_MESSAGE_BYTES, frame_bytes + 1)
    return _MAX_BROWSER_AUDIO_MESSAGE_BYTES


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

    def note_ws_send(self, now: float, pcm: bytes | None = None) -> None:
        self._append_delta(self.ws_send_deltas_ms, "_last_ws_send", now)
        if pcm is not None:
            self._append_pcm(self.rtp_to_ws, pcm, self.rx_format)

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
        _LOGGER.debug(
            "Browser phone audio debug capture wrote call_id=%s rtp_to_browser=%s bytes=%d "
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
            "Browser phone debug capture queue full; dropping capture call_id=%s pending=%d",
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
                "Browser phone audio debug capture write failed call_id=%s: %s",
                capture.call_id,
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(done)


class VoipAudioWebSocketView(HomeAssistantView):
    """Attach the authenticated document to its granted PCM port."""

    url = "/api/voip_stack/ws"
    name = "api:voip_stack:ws"
    requires_auth = True

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        prepared = await async_prepare_media_websocket_request(
            request,
            active_session_resolver=lambda hass, endpoint_id: _active_softphone_media_session(
                hass, endpoint_id, document_id=str(request.query.get("client_id") or ""),
                call_id=str(request.query.get("call_id") or "")),
            missing_dialog_text="Browser phone has no matching media participation",
        )
        context = prepared.context
        hass: HomeAssistant = context.hass
        endpoint_id = context.endpoint_id
        current_session = prepared.resolve_current()
        max_msg_size = _browser_audio_message_limit(current_session)

        try:
            async with async_claimed_media_websocket(
                request,
                context,
                prepared.registry,
                channel="audio",
                max_msg_size=max_msg_size,
                timeout=BROWSER_MEDIA_START_TIMEOUT,
                publish_state=lambda: phone_views(hass).publish(endpoint_id=endpoint_id),
            ) as claimed:
                ws = claimed.websocket
                owner = claimed.owner
                session = prepared.resolve_current()
                assert session is not None
                if not await claimed.prepare(request):
                    return ws
                playback = browser_media_playback(prepared.registry, context.call_id, endpoint_id,
                    document_id=context.client_id)
                if playback is None:
                    raise web.HTTPConflict(text="Document audio preparation is unavailable")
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
            raise web.HTTPConflict(text="Browser phone media is already attached") from err
        return claimed.websocket


def async_register_audio_ws_view(hass: HomeAssistant) -> None:
    registration = registration_data(hass)
    if registration.audio_view:
        return
    hass.http.register_view(VoipAudioWebSocketView)
    registration.audio_view = True
    _LOGGER.info("Browser phone browser audio websocket ready on %s", VoipAudioWebSocketView.url)


def _active_softphone_media_session(hass, endpoint_id, *, document_id="", call_id=""):
    if not document_id:
        return None
    active = active_media_call(hass, endpoint_id, document_id=document_id, call_id=call_id)
    if active is None:
        return None

    registry, call_id = active.registry, active.call_id
    owner_session = registry.get_session(registry.resolve_session_id(call_id))
    if owner_session is None or not owner_session.live:
        return None
    item = browser_media_descriptor(registry, call_id, endpoint_id, document_id=document_id) or {}
    if item.get("in_process_receiver"):
        return None
    grant = owner_session.controllers.document_grant_for(active.participant.leg_id)
    if (grant is None or grant.leg is not active.participant or grant.document_id != document_id
            or item.get("leg_id") != active.participant.leg_id or item.get("media_client_id") != document_id):
        return None
    application_playback = item.get("application_playback")
    if application_playback is not None:
        from ...drivers.ws.paging import BrowserPagingMedia
        application = registry.resource_for(call_id, "browser_paging")
        output = application.output_for(document_id) if application is not None else None
        if (not isinstance(application_playback, BrowserPagingMedia) or application is None
                or output is None or output.media is not application_playback
                or output.descriptor is not item or output.participant is not active.participant
                or owner_session.control.application is not application
                or application.endpoint_id != endpoint_id):
            return None
        return DocumentAudioSession(call_id=call_id, call_token=owner_session.token,
            application_playback=application_playback,
            document_id=document_id, participant_id=active.participant.leg_id)
    if (frame_audio := item.get("frame_audio")) is not None:
        participant = active.participant
        if (participant is None or document_audio_port(participant) is not frame_audio
                or participant.media_client_id != document_id
                or frame_audio.closed or frame_audio.quiesced):
            return None
        return DocumentAudioSession(call_id=call_id, call_token=owner_session.token,
            frame_audio=frame_audio, document_id=document_id, participant_id=participant.leg_id)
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
    try:
        duration = int(control.get("duration_ms") or 160)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("invalid DTMF duration") from error
    return digit, max(40, min(5000, duration))




async def _run_audio_session(hass, ws, session, websocket_transport=None, *,
                             handoff_requested=None, endpoint_id, playback=None, document_owner=None):
    if session.application_playback is not None:
        await _run_application_audio_session(hass, ws, session,
            handoff_requested=handoff_requested, endpoint_id=endpoint_id, playback=playback)
        return
    if session.frame_audio is not None:
        await _run_frame_audio_session(hass, ws, session,
            endpoint_id=endpoint_id, document_owner=document_owner, playback=playback)
        return
    await ws.close(code=1011, message=b"Browser audio participation unavailable")


async def _run_application_audio_session(hass, ws, session, *, endpoint_id, playback,
                                          handoff_requested=None):
    """Route admitted browser replies only to their call-owned paging mixer."""
    from ...drivers.ws.paging import BROWSER_PAGING_PCM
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
                media.last_output_deadline = loop.time() + BROWSER_PAGING_PCM.frame_ms / 1000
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
                if (not media.can_receive or owner_session is None or not owner_session.live
                        or not owner_session.owns(owner_token)
                        or (handoff_requested is not None and handoff_requested.is_set())):
                    media.counters["drop_direction"] += 1
                    continue
                try:
                    pcm = decode_audio_frame(bytes(msg.data))
                except (TypeError, ValueError):
                    media.counters["drop_direction"] += 1
                    continue
                if not media.receive(ws, pcm):
                    media.counters["drop_direction"] += 1
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                return

    call_ended, remove_listener = _listen_for_call_end(
        hass, session.call_id, endpoint_id, token=session.call_token,
        document_id=session.document_id, leg_id=session.participant_id)
    workers = WorkerTasks()
    try:
        await ws.send_json({"state": "in_call", "call_id": session.call_id,
            "tx_format": BROWSER_PAGING_PCM.wire_token(),
            "rx_format": BROWSER_PAGING_PCM.wire_token(),
            "selected_tx_format": BROWSER_PAGING_PCM.wire_token(),
            "selected_rx_format": BROWSER_PAGING_PCM.wire_token(),
            "audio_direction": media.direction, "video_active": False})
        workers.start(output(), name="voip-paging-document-output")
        workers.start(controls(), name="voip-paging-document-control")
        workers.start(call_ended.wait(), name="voip-paging-call-end")
        workers.start(media.closed.wait(), name="voip-paging-media-close")
        if handoff_requested is not None:
            workers.start(handoff_requested.wait(), name="voip-paging-handoff")
        done = await workers.first()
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
        try:
            await workers.close()
        finally:
            ws.force_close()
            if handoff_requested is None or not handoff_requested.is_set():
                await media.stop("browser_disconnected")


def _rtc_factory():
    from ..companion.rtc import BrowserUpgrade
    return BrowserUpgrade


async def _run_frame_audio_session(
    hass: HomeAssistant,
    ws: web.WebSocketResponse,
    session: DocumentAudioSession,
    *,
    endpoint_id: str,
    document_owner,
    playback=None,
) -> None:
    """Attach an authorized browser token to its permanent PCM participant."""
    from ...pbx.bridge.media_leg import StaleMediaConnection
    runtime = require_runtime_data(hass)
    registry = runtime.sip
    call = registry.get_session(registry.resolve_session_id(session.call_id))
    participant = (find_document_participant(call, endpoint_id, media_client_id=session.document_id,
        leg_id=session.participant_id) if call is not None else None)
    frame_audio = session.frame_audio

    def is_current():
        return (call is not None and call.owns(session.call_token)
            and registry.get_session(call.call_id) is call
            and participant is not None and find_document_participant(call, endpoint_id,
                media_client_id=session.document_id, leg_id=session.participant_id) is participant
            and document_audio_port(participant) is frame_audio
            and document_owner is not None and document_owner.client_id == participant.media_client_id)

    if document_owner is None or frame_audio is None or not is_current():
        await ws.close(code=1011, message=b"Browser audio participation unavailable")
        return
    lease = frame_audio.acquire_document(document_owner, is_current=is_current)
    driver = participant.driver
    if isinstance(driver, WebLegDriver):
        driver.audio_attached()
    owner_key = browser_media_owner_key(registry, session.call_id, endpoint_id, session.document_id)
    counters = {"ws_rx": 0, "ws_tx": 0, "tx_error": 0, "drop_direction": 0}
    directory = debug_capture_path(hass) if media_capture_enabled(hass) else None
    capture = (_DebugAudioCapture(session.call_id, directory=directory,
        rx_format=frame_audio.output_format, tx_format=frame_audio.input_format)
        if directory is not None else None)
    loop = asyncio.get_running_loop()
    workers = WorkerTasks()
    remove_call_listener = None

    upgrade = None

    async def frames_to_browser():
        while True:
            try:
                # The lease checks ownership before and after its queue wait.
                # No suspension separates that check from sending the frame.
                pcm = await lease.receive()
            except StaleMediaConnection:
                return
            if upgrade is not None and upgrade.active:
                upgrade.peer.speaker(pcm)
                continue
            await ws.send_bytes(encode_audio_frame(pcm))
            counters["ws_tx"] += 1
            if capture is not None:
                capture.note_ws_send(loop.time(), pcm)

    async def browser_to_frames():
        async for message in ws:
            if not lease.current:
                return
            if message.type == WSMsgType.TEXT:
                try:
                    control = json.loads(str(message.data))
                    if isinstance(control, dict) and control.get("type") == "audio_ready":
                        if playback is not None:
                            playback.ready(ws)
                        continue
                    if upgrade is not None and isinstance(control, dict) and await upgrade.handle(control):
                        continue
                    parsed = _parse_browser_dtmf_control(str(message.data))
                    if parsed is not None:
                        lease.send_dtmf(parsed[0], duration_ms=parsed[1])
                except (TypeError, ValueError):
                    counters["tx_error"] += 1
            elif message.type == WSMsgType.BINARY:
                if upgrade is not None and upgrade.active:
                    continue
                try:
                    pcm = decode_audio_frame(bytes(message.data))
                    if lease.send(pcm):
                        counters["ws_rx"] += 1
                        if capture is not None:
                            capture.note_ws_rx(loop.time(), pcm)
                        if playback is not None:
                            playback.ready(ws)
                    else:
                        counters["drop_direction"] += 1
                except (TypeError, ValueError):
                    counters["tx_error"] += 1
            elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                return

    try:
        engine = runtime.media_streams.engine
        if (engine is not None and engine.process is not None and engine.process.running
                and frame_audio.document_direction == "sendrecv"
                and all(fmt.sample_rate == 48000 and fmt.channels == 1 and fmt.pcm_format == "s16le"
                        and fmt.frame_ms in (10, 20) for fmt in (frame_audio.input_format, frame_audio.output_format))):
            factory = await hass.async_add_executor_job(_rtc_factory)
            if not lease.current:
                return
            upgrade = factory(hass, lease, ws, session.call_token.generation)
        await ws.send_json({
            **({"rtc": {"iceServers": upgrade.servers}} if upgrade else {}),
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
            hass, session.call_id, endpoint_id, token=session.call_token,
            document_id=session.document_id, leg_id=session.participant_id)
        workers.start(frames_to_browser(), name="voip-document-audio-output")
        receiving = workers.start(browser_to_frames(), name="voip-document-audio-input")
        workers.start(call_ended.wait(), name="voip-document-audio-call-end")
        workers.start(lease.released.wait(), name="voip-document-audio-release")
        workers.start(document_owner.handoff_requested.wait(), name="voip-document-audio-handoff")
        # SIP can answer before the document attaches. Its controls depend on
        # socket ownership, which changes without another call state transition.
        if (lease.current and not document_owner.handoff_requested.is_set()
                and runtime.media.owners_for("audio").get(owner_key) is document_owner):
            phone_views(hass).publish(endpoint_id=endpoint_id)
        done = await workers.first()
        if done - {receiving}:
            ws.force_close()
        for task in done:
            if not task.cancelled():
                task.result()
    finally:
        was_current = lease.current
        if upgrade is not None:
            await upgrade.close()
        if lease.release() and is_current() and isinstance(driver, WebLegDriver):
            driver.audio_detached(frame_audio)
        if remove_call_listener is not None:
            remove_call_listener()
        caller_cancelled = False
        try:
            await workers.close()
        except asyncio.CancelledError:
            caller_cancelled = True
        _LOGGER.debug("Document audio detached call_id=%s participant=%s ws_rx=%d ws_tx=%d "
            "drop_direction=%d tx_error=%d", session.call_id, session.participant_id,
            counters["ws_rx"], counters["ws_tx"], counters["drop_direction"], counters["tx_error"])
        # Keep the participant, mixer and membership available during reload.
        store = phone_views(hass).diagnostics(endpoint_id)
        still_selected = (was_current and is_current() and frame_audio.document is None
            and store.get("call_id") == session.call_id)
        terminal = (not store.get("call_id") and store.get("last_terminal_call_id") == session.call_id
            and registry.get_session(session.call_id) is None
            and registry.is_terminated(session.call_id, generation=session.call_token.generation)
            and runtime.media.owners_for("audio").get(owner_key) is document_owner
            and not document_owner.handoff_requested.is_set())
        if still_selected or terminal:
            store.update(counters)
            if still_selected:
                store["last_media_event"] = "browser_audio_detached"
            phone_views(hass).publish(endpoint_id=endpoint_id)
        if capture is not None:
            _schedule_debug_capture_write(hass, capture, counters)
        if caller_cancelled:
            raise asyncio.CancelledError
