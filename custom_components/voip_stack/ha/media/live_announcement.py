# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A one-way, call-owned MP3 stream for Home Assistant media players."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
import secrets

from aiohttp import web
from homeassistant.components.http import HomeAssistantView, KEY_HASS
from homeassistant.components.media_player import (
    MediaPlayerEntityFeature, async_process_play_media_url,
)
from homeassistant.core import HomeAssistant

from ...core.audio_format import AudioFormat
from ...core.audio_pcm import PcmFrameConverter
from ...pbx.application import ApplicationCall
from ...pbx.call.causes import TerminalReason
from ...pbx.call.operations import OperationRevoked
from ...pbx.call.termination import TerminationIntent
from ..runtime.entry import registration_data, runtime_data

_LOGGER = logging.getLogger(__name__)
_PATH = "/api/voip_stack/live"
_OUTPUT = AudioFormat(sample_rate=24000, frame_ms=24)
_START_TIMEOUT = 12.0


def player_status(hass: HomeAssistant, entity_id: str) -> tuple[TerminalReason | None, bool]:
    """Never replace existing playback without a native announcement channel."""
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable"):
        return TerminalReason.UNAVAILABLE, False
    flags = state.attributes.get("supported_features", 0)
    if not flags & MediaPlayerEntityFeature.PLAY_MEDIA:
        return TerminalReason.MEDIA_INCOMPATIBLE, False
    announce = bool(flags & MediaPlayerEntityFeature.MEDIA_ANNOUNCE)
    if not announce and state.state not in ("idle", "off", "standby"):
        return TerminalReason.BUSY, False
    return None, announce


class _Encoder:
    """Keep the MP3 encoder off the event loop. Input follows the negotiated call format."""

    def __init__(self) -> None:
        import av
        self._av = av
        self._codec = av.CodecContext.create("libmp3lame", "w")
        self._codec.sample_rate = _OUTPUT.sample_rate
        self._codec.layout = "mono"
        self._codec.format = "s16p"
        self._codec.bit_rate = 64000
        self._codec.open()
        if self._codec.frame_size != _OUTPUT.nominal_frame_samples:
            raise RuntimeError("Unexpected MP3 encoder frame size")
        self._converter: PcmFrameConverter | None = None

    def encode(self, pcm: bytes, fmt: AudioFormat) -> bytes:
        if self._converter is None or self._converter.src != fmt:
            self._converter = PcmFrameConverter(fmt, _OUTPUT)
        output = bytearray()
        for samples in self._converter.convert(pcm, variable_input=True):
            frame = self._av.AudioFrame(format="s16p", layout="mono", samples=self._codec.frame_size)
            frame.sample_rate = _OUTPUT.sample_rate
            frame.planes[0].update(samples)
            for packet in self._codec.encode(frame):
                output.extend(bytes(packet))
        return bytes(output)


class LiveAnnouncementView(HomeAssistantView):
    """Home Assistant signs the player URL. Its stream also expires at hangup."""

    url = _PATH + "/{stream_id}.mp3"
    name = "api:voip_stack:live_announcement"
    requires_auth = True

    async def get(self, request: web.Request, stream_id: str) -> web.StreamResponse:
        runtime = runtime_data(request.app[KEY_HASS])
        if runtime is None:
            raise web.HTTPNotFound
        stream = next((p for p in runtime.media_pages.values() if p.identity == stream_id), None)
        if stream is None or stream.closed or not stream.call.current:
            raise web.HTTPNotFound
        headers = {"Content-Type": "audio/mpeg", "Cache-Control": "no-store", "Accept-Ranges": "none"}
        if request.method == "HEAD":
            return web.Response(headers=headers)
        if stream.reader is not None or stream.ended.is_set():
            raise web.HTTPConflict
        stream.reader = asyncio.current_task()
        response = web.StreamResponse(headers=headers)
        try:
            await response.prepare(request)
            await stream.send(response)
            await response.write_eof()
            return response
        except ConnectionError:
            # The speaker ended playback independently.
            return response
        finally:
            stream.reader = None
            stream.reader_finished.set()
            stream.ended.set()
            stream.ready.set()

    # HA registers each HTTP verb separately, including HEAD.
    head = get


def async_register_live_announcement_view(hass: HomeAssistant) -> None:
    registration = registration_data(hass)
    if not registration.live_announcement_view:
        hass.http.register_view(LiveAnnouncementView())
        registration.live_announcement_view = True


class LiveAnnouncement:
    """One reader per destination. A stopped stream can never follow another call."""

    def __init__(self, call: ApplicationCall, hass: HomeAssistant, entity_id: str, pages: dict, timeout: float | None):
        self.call = call
        self.hass = hass
        self.entity_id = entity_id
        self.pages = pages
        self.timeout = timeout
        self.identity = secrets.token_urlsafe(24)
        self.ready = asyncio.Event()
        self.ended = asyncio.Event()
        self.reader: asyncio.Task | None = None
        self.reader_finished = asyncio.Event()
        self.closed = False
        self._detach: Callable[[], None] | None = None
        self._frames: asyncio.Queue[tuple[bytes, AudioFormat] | None] = asyncio.Queue(maxsize=32)
        self._play_task: asyncio.Task | None = None
        self._url = ""
        self._announce = False

    def _offer(self, pcm: bytes, fmt: AudioFormat) -> None:
        if self.closed:
            return
        if self._frames.full():
            self._frames.get_nowait()
        self._frames.put_nowait((bytes(pcm), fmt))

    async def send(self, response: web.StreamResponse) -> None:
        encoder = await self.hass.async_add_executor_job(_Encoder)
        # Some players wait for MP3 headers before accepting play_media.
        packet = await self.hass.async_add_executor_job(encoder.encode, bytes(5 * _OUTPUT.nominal_frame_bytes), _OUTPUT)
        if self.closed or not self.call.current:
            return
        await response.write(packet)
        self.ready.set()
        while not self.closed and self.call.current:
            try:
                async with asyncio.timeout(0.25):
                    samples = await self._frames.get()
                    if samples is None or self.closed:
                        return
                    pcm, fmt = samples
            except TimeoutError:
                # A muted or temporarily silent caller must not stall the HTTP transport.
                pcm, fmt = bytes(10 * _OUTPUT.nominal_frame_bytes), _OUTPUT
            packet = await self.hass.async_add_executor_job(encoder.encode, pcm, fmt)
            if packet and not self.closed and self.call.current:
                async with asyncio.timeout(4):
                    await response.write(packet)

    async def _play(self) -> None:
        try:
            await self.hass.services.async_call("media_player", "play_media", {
                "entity_id": self.entity_id, "media_content_type": "music",
                "media_content_id": self._url, "announce": self._announce,
            }, blocking=True)
        except Exception:
            self.ended.set()
            self.ready.set()
            _LOGGER.warning("Media player %s could not start the announcement", self.entity_id)

    async def run(self) -> None:
        try:
            self.call.require_current()
            refusal, self._announce = player_status(self.hass, self.entity_id)
            if refusal:
                self.call.finish(TerminationIntent(refusal, detail="player_unavailable"))
                return
            self._url = async_process_play_media_url(self.hass, f"{_PATH}/{self.identity}.mp3")
            self._play_task = self.call.spawn(self._play(), name="media-announcement")
            async with asyncio.timeout(_START_TIMEOUT):
                await self.ready.wait()
            self.call.require_current()
            if self.ended.is_set():
                raise RuntimeError("The player failed to open the audio stream")
            await self.call.answer()
            if not self.call.can_receive:
                raise RuntimeError("No audio from caller")
            self._detach = self.call.capture(self._offer)
            async with asyncio.timeout(self.timeout):
                await self.ended.wait()
            self.call.finish(TerminationIntent(TerminalReason.MEDIA_ERROR, detail="player_disconnected"))
        except OperationRevoked:
            return
        except TimeoutError:
            self.call.finish(TerminationIntent(TerminalReason.TIMEOUT, detail="announcement_timeout"))
        except Exception:
            _LOGGER.warning("Could not deliver a live announcement to %s", self.entity_id)
            self.call.finish(TerminationIntent(TerminalReason.APPLICATION_FAILED, detail="media_announcement_failed"))
        finally:
            self.stopping("finished")

    def stopping(self, _reason: str) -> None:
        if self.closed:
            return
        self.closed = True
        self.ended.set()
        self.ready.set()
        if self._detach is not None:
            self._detach()
            self._detach = None
        # Wake a waiting reader so aiohttp can finish the last HTTP chunk.
        # Discard queued speech as soon as the caller hangs up.
        while not self._frames.empty():
            self._frames.get_nowait()
        self._frames.put_nowait(None)

    async def close(self) -> None:
        self.stopping("hangup")
        try:
            if (reader := self.reader) is not None and reader is not asyncio.current_task():
                try:
                    async with asyncio.timeout(1):
                        await self.reader_finished.wait()
                except TimeoutError:
                    if self.reader is reader:
                        reader.cancel()
            if self._play_task is not None:
                self._play_task.cancel()
                await asyncio.gather(self._play_task, return_exceptions=True)
            # Let the device resume its previous music after a native announcement.
            # Never stop content which another user put on the player.
            state = self.hass.states.get(self.entity_id)
            if (not self._announce and self._url and state is not None
                    and state.attributes.get("media_content_id") == self._url
                    and self.pages.get(self.entity_id) is self):
                async with asyncio.timeout(3):
                    await self.hass.services.async_call("media_player", "media_stop",
                        {"entity_id": self.entity_id}, blocking=True)
        finally:
            if self.pages.get(self.entity_id) is self:
                self.pages.pop(self.entity_id)
