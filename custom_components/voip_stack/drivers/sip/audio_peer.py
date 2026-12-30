# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One ICE/DTLS lifetime per authorized document, for voice tracks and PCM data."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from fractions import Fraction
import struct
import time

from aiortc import AudioStreamTrack, RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import candidate_from_sdp
from av import AudioFrame, AudioResampler

from ...core.task_runtime import create_deferred_task
from ...core.opus_codec import OpusEncoder
from ...core.media.bridge import payload_relay_compatible
from .audio_rtc_codec import RtcAudioCodec, opus_packet

_LOGGER = logging.getLogger(__name__)
_RATE = 48000
_BYTES = 960  # Ten milliseconds of mono s16le at 48 kHz.
_SEQUENCE = struct.Struct("!I")


class Playback(AudioStreamTrack):
    """The native audio-track transport consumes the same clocked PCM as SCTP."""

    def __init__(self):
        super().__init__()
        self.frames = asyncio.Queue(maxsize=3)
        self.timestamp = 0
        self.target = self.encoder = None
        self.partial = b""

    async def recv(self):
        data = await self.frames.get()
        if data is None or self.readyState != "live":
            raise MediaStreamError
        if self.target is not None:
            # One PTS origin for both copied and converted Opus. Switching
            # aiortc from Packet to Frame would rebase its first PCM timestamp.
            if isinstance(data, tuple):
                payload = data[0]
                self.partial = b""
            else:
                period = 10 if 0 < self.target.max_frame_ms < 20 else 20
                if period == 20:
                    if not self.partial:
                        self.partial = data
                        return await self.recv()
                    data, self.partial = self.partial + data, b""
                if self.encoder is None:
                    self.encoder = OpusEncoder(_RATE, 1, period, fmtp=self.target.fmtp)
                payload = self.encoder.encode(data)
            packet = opus_packet(payload, self.timestamp)
            self.timestamp += packet.duration
            return packet
        frame = AudioFrame(format="s16", layout="mono", samples=len(data) // 2)
        frame.planes[0].update(data)
        frame.sample_rate = _RATE
        frame.time_base = Fraction(1, _RATE)
        frame.pts = self.timestamp
        self.timestamp += frame.samples
        return frame

    def write(self, data):
        if self.frames.full():
            self.frames.get_nowait()
        self.frames.put_nowait(data)


class Peer:
    """Never cross the HA control channel for an attached SIP audio route."""

    def __init__(self, documents, key, ticket, ice, source, target):
        self.documents, self.key, self.ticket = documents, key, ticket
        self.source, self.target = source, target
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[RTCIceServer(**row) for row in ice]))
        self.pc.on("connectionstatechange", self._changed)
        self.pc.on("track", self._track)
        self.pc.on("datachannel", self._channel)
        self.active = self.connected = self.closed = self.failed = False
        self.playback = self.channel = self.timer = self.reader = self.offer = None
        self.adapter = None
        self.other = None
        self.direction = "sendrecv"
        self.sequence = 0
        self.expected = None
        self.pending = deque(maxlen=6)
        self.capture = bytearray()
        self.deadline = self.earliest = 0.0
        self.candidates = 0
        self.remote_set = asyncio.Event()
        self.tasks = set()

    def event(self, op, *args, data=b""):
        if not self.closed:
            self.documents.emit("rtc", self.ticket, op, *args, data=data)

    def fail(self):
        if not self.failed and not self.closed:
            self.failed = True
            self.active = False
            self.event("failed")

    def start(self, method, *args):
        async def run():
            try:
                await method(*args)
            except Exception as error:
                _LOGGER.warning("WebRTC %s failed (%s)", method.__name__, type(error).__name__)
                self.fail()
        task = create_deferred_task(run(), name="voip-rtc")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _changed(self):
        if self.pc.connectionState in ("failed", "closed"):
            self.fail()
        elif (self.pc.connectionState == "connected" and not self.connected
              and (self.playback or self.channel and self.channel.readyState == "open")):
            self.connected = True
            codec = "PCM 48 kHz" if self.channel else (
                "Opus 48 kHz" if self.adapter and self.adapter.target else "audio track")
            self.event("connected", codec)

    def _track(self, track):
        if track.kind == "audio" and self.reader is None and self.playback:
            self.reader = self.start(self._capture, track)

    async def _capture(self, track):
        converter = AudioResampler(format="s16", layout="mono", rate=_RATE)
        try:
            while not self.closed:
                frame = await track.recv()
                if self.active:
                    for mono in converter.resample(frame):
                        self.ingest(bytes(mono.planes[0])[:mono.samples * 2])
        except MediaStreamError:
            # aiortc ends recv() this way when the remote audio track closes.
            if track.readyState != "ended":
                raise
        finally:
            self.fail()

    def _channel(self, channel):
        if (self.channel or self.playback or channel.label != "voip-pcm-v1" or channel.ordered
                or channel.maxRetransmits != 0):
            channel.close()
            self.fail()
            return
        self.channel = channel
        channel.on("message", self.receive)
        channel.on("open", self._changed)
        channel.on("close", self.fail)
        self._changed()

    async def negotiate(self, sdp):
        sections = [row for row in sdp.splitlines() if row.startswith("m=")]
        if len(sections) != 1:
            raise ValueError("Expected one media section")
        if sections[0].startswith("m=audio ") and "a=sendrecv" in sdp.splitlines():
            self.playback = Playback()
            self.pc.addTrack(self.playback)
            self.adapter = RtcAudioCodec(self.pc.getTransceivers()[0], self.forward)
        elif not sections[0].startswith("m=application "):
            raise ValueError("Expected audio or a data channel")
        async with asyncio.timeout(8):
            await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
            self.remote_set.set()
            await self.pc.setLocalDescription(await self.pc.createAnswer())
        if self.playback and (self.reader is None or self.pc.getTransceivers()[0].currentDirection != "sendrecv"):
            raise ValueError("Missing audio direction")
        if self.adapter:
            self.adapter.negotiated(self.pc.localDescription.sdp, sdp)
            self.playback.target = self.adapter.target
        self.event("answer", self.pc.localDescription.sdp)

    async def candidate(self, data):
        await self.remote_set.wait()
        value = data.get("candidate")
        if not isinstance(value, str) or len(value) > 1024:
            raise ValueError("Invalid candidate")
        if not value:
            await self.pc.addIceCandidate(None)
            return
        candidate = candidate_from_sdp(value.removeprefix("candidate:"))
        candidate.sdpMid = data.get("sdpMid")
        candidate.sdpMLineIndex = data.get("sdpMLineIndex", 0)
        section = self.pc.getTransceivers()[0] if self.playback else self.pc.sctp
        if candidate.sdpMLineIndex not in (0, None) or candidate.sdpMid not in (None, section.mid):
            raise ValueError("Unknown media section")
        await self.pc.addIceCandidate(candidate)

    def receive(self, message):
        if not self.active:
            return
        if not isinstance(message, bytes) or len(message) != _SEQUENCE.size + _BYTES:
            self.fail()
            return
        number = _SEQUENCE.unpack_from(message)[0]
        if self.expected is not None:
            missed = (number - self.expected) & 0xFFFFFFFF
            if missed >= 0x80000000:
                return
            for _ in range(min(missed, 3)):
                self.ingest(bytes(_BYTES))
        self.expected = (number + 1) & 0xFFFFFFFF
        self.ingest(message[_SEQUENCE.size:])

    def forward(self, payload, fmt, timestamp):
        """Keep compatible encoded microphone packets out of the PCM path."""
        if not self.active or self.direction not in ("recvonly", "sendrecv"):
            return False
        if link := self.documents.links.get(self.key):
            return link.encoded_input(payload, fmt, timestamp)
        if target := self.documents.opposite(self):
            return target.encoded_output(payload, fmt)
        return False

    def encoded_output(self, payload, fmt):
        if not self.active or not self.adapter or self.direction not in ("sendonly", "sendrecv"):
            return False
        target = self.adapter.target
        if target is None or not payload_relay_compatible(fmt, target, payload_size=len(payload)):
            return False
        self.playback.write((payload,))
        return True

    def ingest(self, data):
        if self.direction not in ("recvonly", "sendrecv"):
            return
        self.capture.extend(data)
        size = self.source.nominal_frame_bytes
        link = self.documents.links.get(self.key)
        while len(self.capture) >= size:
            frame = bytes(self.capture[:size])
            del self.capture[:size]
            if link:
                link.microphone(frame, direct=True)
            elif target := self.documents.opposite(self):
                target.speaker(frame, self.source)
            else:
                self.event("input", time.monotonic(), data=frame)

    def speaker(self, frame, fmt):
        if self.active and self.direction in ("sendonly", "sendrecv") and len(frame) == fmt.nominal_frame_bytes:
            self.pending.extend(frame[i:i+_BYTES] for i in range(0, len(frame), _BYTES))
            if self.timer is None:
                self.tick()

    def tick(self):
        self.timer = None
        if not self.active or not self.pending:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if now >= max(self.deadline, self.earliest):
            data = self.pending.popleft()
            if self.channel:
                if self.channel.readyState != "open" or self.channel.bufferedAmount > 6 * _BYTES:
                    self.fail()
                    return
                try:
                    self.channel.send(_SEQUENCE.pack(self.sequence) + data)
                except (ConnectionError, RuntimeError):
                    self.fail()
                    return
                self.sequence = (self.sequence + 1) & 0xFFFFFFFF
            else:
                self.playback.write(data)
            # A late wakeup limits the next send only. Moving the media
            # clock with it would eventually overflow the six-packet queue.
            if not self.deadline or now - self.deadline > self.pending.maxlen * .01:
                self.deadline = now
            self.deadline += .01
            self.earliest = now + .005
        if self.pending:
            self.timer = loop.call_at(max(self.deadline, self.earliest), self.tick)

    def reset(self):
        self.deadline = self.earliest = 0.0
        self.capture.clear()
        self.pending.clear()
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.playback:
            self.playback.partial = b""
            while not self.playback.frames.empty():
                self.playback.frames.get_nowait()

    async def close(self):
        self.closed = True
        self.active = False
        if self.adapter:
            self.adapter.close()
        self.reset()
        if self.playback:
            self.playback.stop()
            self.playback.write(None)
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.pc.close()
