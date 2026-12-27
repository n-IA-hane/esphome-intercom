# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded, timestamped conversation taps on the active worker connection."""

from __future__ import annotations

import asyncio
import time

from ...core.task_cleanup import run_cleanup
from .audio_wire import pcm_fields, pcm_format

# Batch adjacent native samples per direction before crossing the socket.
_BLOCK_SECONDS = .1
_BLOCK_BYTES = 32768


async def observe_recording(connection, capture, end, maximum):
    """Choose one observation point for both directions of this exact call."""
    ports = [(side, port) for side in ("left", "right")
             if (port := getattr(getattr(connection, side + "_media", None), "control", None)) is not None]
    if not ports:
        return connection.observe_audio(capture, end)
    engine = ports[0][1].engine
    if not connection.connected or any(
        not port.live or port.engine is not engine or port.attachment is not port.leg.attachment
        or port.attachment is None or port.attachment.owner is not connection for _, port in ports
    ):
        raise RuntimeError("The conversation changed before recording started")
    binding = _Binding(engine, capture, end)
    engine.recordings[binding.number] = binding
    try:
        await binding.process.request("recording", "start", binding.number,
            [(side, port.key, port.epoch) for side, port in ports], maximum)
        if not connection.connected or binding.number not in engine.recordings:
            raise RuntimeError("The conversation ended during recording preparation")
        return binding.stop
    except BaseException:
        # A cancelled waiter may already have installed the tap. Its ordered
        # stop must precede reuse of the connection or release of the writer.
        await run_cleanup(binding.stop, name="voip-recording-rollback")
        raise


class _Binding:
    """The host owns storage. A new tap never receives a retired tap's tail."""

    def __init__(self, engine, capture, end):
        self.engine, self.process = engine, engine.process
        self.number = next(engine.keys)
        self.capture, self.finished = capture, end

    def event(self, kind, *args, data):
        if kind == "end":
            self.end(args[0])
            return
        side, stamp, fields = args
        self.capture(side, data, pcm_format(fields), captured_at=stamp)

    def end(self, reason):
        if self.engine.recordings.pop(self.number, None) is self:
            self.finished(reason)

    async def stop(self):
        if self.number not in self.engine.recordings:
            return
        try:
            # The worker flushes both channels before replying on this same
            # ordered socket. Keep the sink reachable until that barrier.
            async with asyncio.timeout(2):
                result = await self.process.request("recording", "stop", self.number)
                if result:
                    self.end(result)
        except (RuntimeError, OSError, BufferError):
            self.end("capture_error")
        finally:
            self.end("media_ended")


class _Capture:
    def __init__(self, owner, number, ports):
        self.owner, self.number, self.ports = owner, number, ports
        self.pending = {}
        self.opus = None
        self.timer = self.remove = None
        self.ended = False

    def start(self, maximum):
        if len(self.ports) == 2:
            route = self.ports["left"].route
            if (self.ports["right"].route is not route or not route.connected
                    or route.left_media is not self.ports["left"].leg
                    or route.right_media is not self.ports["right"].leg):
                raise RuntimeError("The recording participants are no longer connected")
            self.remove = route.observe_audio(self.capture, self.end)
        else:
            from .audio_documents import DocumentLink

            (side, port), = self.ports.items()
            if not isinstance(port.route, DocumentLink):
                raise RuntimeError("The document connection has changed")
            self.document_side = "right" if side == "left" else "left"
            self.remove = port.leg.observe_pcm(lambda frame, fmt: self.capture(side, frame, fmt), self.end)
        for port in self.ports.values():
            port.recording = self
        if maximum:
            self.timer = asyncio.get_running_loop().call_later(maximum, self.end, "timeout")

    def document(self, frame, fmt):
        self.opus = None
        self.capture(self.document_side, frame, fmt)

    def document_opus(self, payload):
        """Decode a copy only while this recording needs microphone PCM."""
        from ...core.opus_codec import OpusDecoder
        try:
            if self.opus is None:
                self.opus = OpusDecoder(48000, 1)
            if frame := self.opus.decode(payload):
                self.capture(self.document_side, frame, self.opus.audio_format)
        except Exception:
            self.end("decode_error")

    def _flush(self, side):
        stamp, fmt, block = self.pending.pop(side)
        self.owner.emit("recording", self.number, "pcm", side, stamp, pcm_fields(fmt), data=bytes(block))

    def capture(self, side, frame, fmt):
        if self.ended:
            return
        now = time.monotonic()
        try:
            stride = fmt.channels * fmt.container_bytes_per_sample
            if side in self.pending:
                start, previous, block = self.pending[side]
                if previous != fmt or len(block) + len(frame) > _BLOCK_BYTES or now - start > _BLOCK_SECONDS:
                    self._flush(side)
            # A wide packet may itself exceed a storage block. Preserve sample
            # alignment and the capture offset of each native fragment.
            if len(frame) > _BLOCK_BYTES:
                size = _BLOCK_BYTES // stride * stride
                for offset in range(0, len(frame), size):
                    stamp = now + offset / (fmt.sample_rate * stride)
                    self.pending[side] = stamp, fmt, frame[offset:offset + size]
                    self._flush(side)
                return
            if side not in self.pending:
                self.pending[side] = now, fmt, bytearray()
            block = self.pending[side][2]
            block.extend(frame)
            if len(block) >= _BLOCK_SECONDS * fmt.sample_rate * stride:
                self._flush(side)
        except BufferError:
            self.end("writer_overrun")
        except Exception:
            self.end("capture_error")

    def end(self, reason):
        if self.ended:
            return
        self.ended = True
        if self.timer is not None:
            self.timer.cancel()
        self.remove()
        for port in self.ports.values():
            if port.recording is self:
                port.recording = None
        try:
            for side in tuple(self.pending):
                self._flush(side)
        except BufferError:
            reason = "writer_overrun"
        except Exception:
            reason = "capture_error"
        self.pending.clear()
        self._notify(reason)

    def _notify(self, reason):
        try:
            self.owner.emit("recording", self.number, "end", reason)
        except BufferError:
            # Retry only this terminal notification, never block an RTP tick
            # or queue additional audio for a full channel.
            self.timer = asyncio.get_running_loop().call_later(.1, self._notify, "writer_overrun")
            return
        except OSError:
            pass
        self.owner.active.pop(self.number, None)


class AudioRecordings:
    """Attach the existing decoder observers without taking over a route."""

    def __init__(self, emit):
        self.emit = emit
        self.active = {}

    def command(self, ports, args):
        action, number, *values = args
        tap = self.active.get(number)
        if action == "start":
            bindings, maximum = values
            selected = {}
            for side, key, epoch in bindings:
                port = ports.get(key)
                if (port is None or port.epoch != epoch or port.recording is not None
                        or port.route is None or tap is not None):
                    raise RuntimeError("The audio recording attachment is unavailable")
                selected[side] = port
            tap = _Capture(self, number, selected)
            tap.start(maximum)
            self.active[number] = tap
        elif action == "stop" and tap is not None:
            tap.end("stopped")
            if self.active.pop(number, None) is tap:
                # The terminal event could not enter a full channel. Convey
                # the failure in the stop reply and cancel its scheduled retry.
                tap.timer.cancel()
                return "writer_overrun"

    def release(self, port):
        if port.recording is not None:
            port.recording.end("media_ended")
