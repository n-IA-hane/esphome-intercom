# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authorize a WebRTC audio connection on an existing HA document lease."""

from __future__ import annotations

import asyncio
import logging
import time

from aiortc import RTCConfiguration, RTCIceServer
from aiortc.rtcicetransport import parse_stun_turn_uri
from homeassistant.components import web_rtc

from ...core.task_runtime import create_deferred_task
from ...core.trace import call_progress
from ...drivers.sip.audio_wire import pcm_fields
from ..runtime.entry import require_runtime_data

_LOGGER = logging.getLogger(__name__)


def ice_configuration(hass) -> RTCConfiguration:
    """Resolve the current HA providers once per call, including temporary TURN credentials."""
    try:
        servers = web_rtc.async_get_ice_servers(hass)
    except Exception as error:
        # A failed dynamic provider must not prevent a direct LAN call.
        _LOGGER.warning("Home Assistant ICE lookup failed (%s), trying direct audio", type(error).__name__)
        return RTCConfiguration(iceServers=[])

    result = []
    for server in servers:
        urls = [server.urls] if isinstance(server.urls, str) else server.urls
        supported = []
        for url in urls or ():
            try:
                # Match aiortc's URI parser. One incompatible URL must not break the rest.
                if not isinstance(url, str):
                    continue
                parsed = parse_stun_turn_uri(url)
                if parsed["scheme"] != "stuns" and 0 < parsed["port"] <= 65535:
                    supported.append(url)
            except ValueError:
                continue
        if supported:
            result.append(RTCIceServer(urls=supported, username=server.username, credential=server.credential))
    return RTCConfiguration(iceServers=result)


def servers_for(hass):
    result = []
    for server in ice_configuration(hass).iceServers:
        item = {"urls": server.urls}
        if server.username:
            item["username"] = server.username
        if server.credential:
            item["credential"] = server.credential
        result.append(item)
    return result


class AudioPeer:
    """One signaling lifetime for an authenticated native or web client."""

    def __init__(self, hass, receiver, disconnected, *, servers=None):
        self.engine = require_runtime_data(hass).media_streams.engine
        self.receiver = receiver
        self.lease = receiver.audio_lease
        self.disconnected = disconnected
        self.servers = servers if servers is not None else servers_for(hass)
        if self.lease is None or not self.lease.current:
            raise ConnectionError("WebRTC requires a current audio lease")
        self.process = self.engine.process
        self.key = self.engine.document_key(self.lease.port)
        self.ticket = next(self.engine.keys)
        self.answer = asyncio.get_running_loop().create_future()
        self.connected = asyncio.Event()
        self.connection_state = "connecting"
        self.active = self.closing = False
        self.reader = None
        self.candidates = 0

    def current(self):
        return (not self.closing and self.lease.current and self.process.running
                and self.engine.documents.get(self.ticket) is self)

    def event(self, op, *args, data):
        if not self.current():
            return
        if op == "answer" and not self.answer.done():
            self.answer.set_result(args[0])
        elif op == "connected":
            self.connection_state = "connected"
            self.codec = args[0]
            self.connected.set()
        elif op == "input" and self.active and time.monotonic() - args[0] < .12:
            self.lease.send(data)
        elif op == "failed":
            self.failed()

    def failed(self):
        if self.closing or self.connection_state == "failed":
            return
        self.connection_state = "failed"
        self.connected.set()
        if not self.answer.done():
            self.answer.set_result(None)
        self.disconnected()

    def begin(self, sdp):
        """Post before yielding so a candidate can never overtake the offer."""
        if not isinstance(sdp, str) or not 1 <= len(sdp) <= 65536 or not self.lease.current:
            raise ValueError("Invalid WebRTC offer")
        port = self.lease.port
        self.engine.documents[self.ticket] = self
        self.process.post("rtc", "open", self.key, self.ticket, self.servers,
                          pcm_fields(port.input_format), pcm_fields(port.output_format), sdp)

    async def negotiate(self, sdp):
        self.begin(sdp)
        return await self.wait_answer()

    async def wait_answer(self):
        async with asyncio.timeout(9):
            answer = await self.answer
        if not answer or not self.current():
            raise ConnectionError("WebRTC offer ended")
        return {"type": "answer", "sdp": answer}

    async def candidate(self, data):
        value = data.get("candidate")
        if not self.current() or not isinstance(value, str) or len(value) > 1024 or self.candidates >= 48:
            raise ValueError("Invalid ICE candidate")
        self.candidates += 1
        self.process.post("rtc", "candidate", self.key, self.ticket,
            {"candidate": value, "sdpMid": data.get("sdpMid"), "sdpMLineIndex": data.get("sdpMLineIndex", 0)})

    async def activate(self):
        if not self.current() or self.connection_state != "connected":
            raise ConnectionError("Audio connection unavailable")
        if not await self.process.request("rtc", "activate", self.key, self.ticket) or not self.current():
            raise ConnectionError("WebRTC participant has changed")
        self.active = True
        self.lease.direct = self
        call_progress(_LOGGER, self.receiver.audio_generation, "Audio: WebRTC | %s", self.codec)
        self.sync()
        if hasattr(self.receiver, "send_pcm"):
            self.reader = create_deferred_task(self._speaker(), name="voip-rtc-speaker")

    def sync(self):
        """Only mutual, current participants may exchange voice directly."""
        if not self.current() or not self.active:
            return
        from ...pbx.bridge.pcm_connection import PcmDuplexConnection
        port = self.lease.port
        token = port.attachment
        key = None
        if token and token.current and isinstance(token.owner, PcmDuplexConnection):
            route = token.owner
            other = route.opposite(port)
            if (hasattr(other, "audio_key") and other.attachment is not None
                    and other.attachment.owner is route and route.connected
                    and route.wait_output.target is None):
                key = self.engine.document_key(other)
        self.process.post("rtc", "route", self.key, self.ticket, key, port.direction)

    def revoke(self):
        # Do not let an old browser connection transmit after a handoff.
        if self.lease.direct is self:
            self.lease.direct = None
        if self.active and self.process.running:
            self.process.post("rtc", "revoke", self.key, self.ticket)
        self.active = False

    async def _speaker(self):
        try:
            while self.current():
                self.speaker(await self.receiver.send_pcm())
        except ConnectionError:
            self.failed()

    def speaker(self, data):
        if self.active and self.current():
            self.process.post("rtc", "speaker", self.key, self.ticket, time.monotonic(), data=data)

    async def close(self):
        if self.closing:
            return
        self.closing = True
        self.revoke()
        if self.reader is not None:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        self.connected.set()
        if not self.answer.done():
            self.answer.set_result(None)
        if self.engine.documents.pop(self.ticket, None) is self and self.process.running:
            try:
                await self.process.request("rtc", "close", self.key, self.ticket)
            except ConnectionError:
                pass


class BrowserUpgrade:
    """Keep the original authenticated socket for signaling and automatic fallback."""

    def __init__(self, hass, lease, ws, generation):
        self.hass = hass
        self.audio_lease = lease
        self.audio_generation = generation
        self.ws = ws
        self.servers = servers_for(hass)
        self.peer = self.setup = self.recovery = None
        self.attempted = False
        self.closed = False

    @property
    def active(self):
        return self.peer is not None and self.peer.active

    def disconnected(self):
        if not self.closed and self.recovery is None:
            self.recovery = create_deferred_task(self.fallback(), name="voip-rtc-fallback")

    async def fallback(self):
        peer, self.peer = self.peer, None
        if peer is not None:
            reason = "disconnected" if peer.active else "unavailable"
            await peer.close()
            if not self.closed and self.audio_lease.current and not self.ws.closed:
                call_progress(_LOGGER, self.audio_generation, "Audio: WebRTC %s -> WebSocket | PCM 48 kHz", reason)
                await self.ws.send_json({"type": "rtc_fallback"})

    async def _offer(self, peer):
        try:
            answer = await peer.wait_answer()
            if peer is self.peer and peer.current():
                await self.ws.send_json({"type": "rtc_answer", "sdp": answer["sdp"]})
        except (ValueError, OSError, RuntimeError, BufferError):
            self.disconnected()

    async def handle(self, control):
        kind = control.get("type")
        try:
            if kind == "rtc_offer" and not self.attempted:
                self.attempted = True
                self.peer = AudioPeer(self.hass, self, self.disconnected, servers=self.servers)
                self.peer.begin(control.get("sdp"))
                self.setup = create_deferred_task(self._offer(self.peer),
                    name="voip-rtc-offer")
            elif kind == "rtc_candidate" and self.peer:
                await self.peer.candidate(control)
            elif kind == "rtc_ready" and self.peer and not self.active:
                peer = self.peer
                async with asyncio.timeout(2):
                    await peer.connected.wait()
                    await peer.activate()
                if peer is self.peer and peer.current():
                    await self.ws.send_json({"type": "rtc_active"})
            elif kind == "rtc_fallback":
                await self.fallback()
            else:
                return False
        except (ValueError, OSError, RuntimeError, BufferError):
            self.disconnected()
        return True

    async def close(self):
        self.closed = True
        if self.setup is not None and not self.setup.done():
            self.setup.cancel()
        if self.peer:
            await self.peer.close()
        await asyncio.gather(*(task for task in (self.setup, self.recovery) if task), return_exceptions=True)
