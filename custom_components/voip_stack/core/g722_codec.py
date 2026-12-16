# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional HA-side G.722 RTP codec backed by PyAV/FFmpeg."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING

import numpy as np
from numpy.typing import NDArray

from .audio_codec_context import audio_codec_context
from .audio_format import AudioFormat, PcmFormat

if TYPE_CHECKING:
    from av.stream import Stream
    from av import AudioCodecContext, AudioFrame, Packet

_LOGGER = logging.getLogger(__name__)
G722_PCM_SAMPLE_RATE = 16000
G722_CHANNELS = 1
G722_FRAME_MS = 20


def _frame_to_s16le(frame: AudioFrame) -> bytes:
    samples = frame.to_ndarray()
    if samples.dtype.kind == "f":
        interleaved = np.clip(samples.T.reshape(-1), -1.0, 1.0)
        converted: NDArray[np.int16] = np.minimum(np.multiply(interleaved, 32768.0), 32767.0).astype("<i2")
        return converted.tobytes()
    return samples.T.reshape(-1).astype("<i2", copy=False).tobytes()


@dataclass(slots=True)
class G722Decoder:
    """Decode one negotiated G.722 RTP stream to 16 kHz mono PCM."""

    frame_ms: float = G722_FRAME_MS
    _packet: type[Packet[Stream]] = field(init=False, repr=False)
    _ctx: AudioCodecContext = field(init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            import av
        except Exception as err:  # pragma: no cover - runtime dependency.
            raise RuntimeError("PyAV is required for G.722 RTP decoding") from err
        self._packet = av.Packet
        self._ctx = audio_codec_context("g722", "r")

    @property
    def audio_format(self) -> AudioFormat:
        return AudioFormat(
            G722_PCM_SAMPLE_RATE,
            PcmFormat.S16LE,
            G722_CHANNELS,
            self.frame_ms,
        )

    def decode(self, payload: bytes) -> bytes:
        frames = self._ctx.decode(self._packet(payload))
        return b"".join(_frame_to_s16le(frame) for frame in frames)


@dataclass(slots=True)
class G722Encoder:
    """Encode 16 kHz mono PCM as one stateful G.722 RTP payload."""

    bit_rate: int = 64000
    frame_ms: float = G722_FRAME_MS
    _frame: type[AudioFrame] = field(init=False, repr=False)
    _ctx: AudioCodecContext = field(init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            import av
        except Exception as err:  # pragma: no cover - runtime dependency.
            raise RuntimeError("PyAV is required for G.722 RTP encoding") from err
        self._frame = av.AudioFrame
        self._ctx = audio_codec_context("g722", "w")
        self._ctx.sample_rate = G722_PCM_SAMPLE_RATE
        self._ctx.layout = "mono"
        self._ctx.format = "s16"
        self._ctx.bit_rate = int(self.bit_rate)
        # FFmpeg's 320-sample default is 20ms, not a G.722 restriction.
        # Its frame_size option accepts the negotiated PCM sample quantum.
        self._ctx.options = {"frame_size": str(self.audio_format.nominal_frame_samples)}
        self._ctx.open()

    @property
    def audio_format(self) -> AudioFormat:
        return AudioFormat(
            G722_PCM_SAMPLE_RATE,
            PcmFormat.S16LE,
            G722_CHANNELS,
            self.frame_ms,
        )

    def encode(self, pcm: bytes) -> bytes:
        expected = self.audio_format.nominal_frame_bytes
        if len(pcm) != expected:
            raise ValueError(
                f"G.722 encoder expected {expected} bytes, got {len(pcm)}"
            )
        samples = np.frombuffer(pcm, dtype="<i2").reshape(1, -1)
        frame = self._frame.from_ndarray(
            samples,
            format="s16",
            layout="mono",
        )
        frame.sample_rate = G722_PCM_SAMPLE_RATE
        packets = self._ctx.encode(frame)
        if len(packets) > 1:
            _LOGGER.debug(
                "G.722 encoder produced %d packets for one RTP frame",
                len(packets),
            )
        return b"".join(bytes(packet) for packet in packets)
