"""One audio-only WebRTC connection per answered invitation."""

from __future__ import annotations

import asyncio
from fractions import Fraction
import logging

from aiortc import AudioStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import candidate_from_sdp
from av import AudioFrame, AudioResampler

from ...core.task_runtime import create_deferred_task

_LOGGER = logging.getLogger(__name__)
RATE = 48000


class Playback(AudioStreamTrack):
    """The PBX is the playback clock. No microphone audio before adoption."""

    def __init__(self, receiver, ready):
        super().__init__()
        self.receiver = receiver
        self.ready = ready
        self.timestamp = 0

    async def recv(self):
        await self.ready.wait()
        if self.readyState != "live":
            raise MediaStreamError
        try:
            data = await self.receiver.send_pcm()
        except ConnectionError as error:
            raise MediaStreamError from error
        frame = AudioFrame(format="s16", layout="mono", samples=len(data) // 2)
        frame.planes[0].update(data)
        frame.sample_rate = RATE
        frame.time_base = Fraction(1, RATE)
        frame.pts = self.timestamp
        self.timestamp += frame.samples
        return frame


class AudioPeer:
    def __init__(self, receiver, disconnected):
        self.receiver = receiver
        self.disconnected = disconnected
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.connected = asyncio.Event()
        self.ready = asyncio.Event()
        self.closing = False
        self.reader = None
        self.candidates = 0
        self.playback = Playback(receiver, self.ready)
        self.pc.addTrack(self.playback)
        self.pc.on("connectionstatechange", self._changed)
        self.pc.on("track", self._track)

    def _changed(self):
        if self.pc.connectionState == "connected":
            self.connected.set()
        if self.pc.connectionState in ("failed", "closed") and not self.closing:
            self.disconnected()

    def _track(self, track):
        if track.kind == "audio" and self.reader is None:
            self.reader = create_deferred_task(self._capture(track), name="companion-rtc-input")

    async def _capture(self, track):
        converter = AudioResampler(format="s16", layout="mono", rate=RATE)
        try:
            while not self.closing:
                frame = await track.recv()
                if self.ready.is_set():
                    for mono in converter.resample(frame):
                        self.receiver.receive_pcm(bytes(mono.planes[0])[:mono.samples * 2])
        except (MediaStreamError, ConnectionError):
            pass
        except Exception as error:
            _LOGGER.warning("Companion capture stopped (%s)", type(error).__name__)
        finally:
            if not self.closing:
                self.disconnected()

    async def negotiate(self, sdp):
        media = [row for row in sdp.splitlines() if row.startswith("m=")]
        if len(media) != 1 or not media[0].startswith("m=audio ") or "a=sendrecv" not in sdp.splitlines():
            raise ValueError("Expected one bidirectional audio track")
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)
        if self.reader is None or self.closing or self.pc.getTransceivers()[0].currentDirection != "sendrecv":
            raise ValueError("Missing audio direction")
        return {"type": "answer", "sdp": self.pc.localDescription.sdp}

    async def candidate(self, data):
        value = data.get("candidate")
        if not isinstance(value, str) or len(value) > 1024 or self.candidates >= 48:
            raise ValueError("Invalid candidate")
        self.candidates += 1
        if not value:
            await self.pc.addIceCandidate(None)
            return
        candidate = candidate_from_sdp(value.removeprefix("candidate:"))
        candidate.sdpMid = data.get("sdpMid")
        candidate.sdpMLineIndex = data.get("sdpMLineIndex", 0)
        if candidate.sdpMLineIndex not in (0, None) or candidate.sdpMid not in (None, self.pc.getTransceivers()[0].mid):
            raise ValueError("Unknown media section")
        await self.pc.addIceCandidate(candidate)

    async def close(self):
        self.closing = True
        self.playback.stop()
        self.ready.set()
        self.connected.set()
        if self.reader:
            self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
        await self.pc.close()
