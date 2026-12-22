# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""G.723.1 RTP frames, identified as G723 by RFC 3551."""

from __future__ import annotations

from functools import lru_cache

import numpy as np

from .audio_codec_context import audio_codec_context
from .audio_format import AudioFormat, PcmFormat
from .rtp_codecs import CODECS


@lru_cache(maxsize=64)
def g723_permitted_sizes(fmtp: str) -> frozenset[int]:
    """Apply RFC 4856 restrictions to the frame tags defined by RFC 3551."""
    high, low, sid = CODECS["G723"].frame_octets_by_tag
    allowed = {high, low, sid}
    for parameter in fmtp.split(";"):
        name, _, value = parameter.partition("=")
        name, value = name.strip().casefold(), value.strip().casefold()
        if name == "bitrate" and value in {"5.3", "6.3"}:
            allowed.discard(high if value == "5.3" else low)
        elif name == "annexa" and value == "no":
            allowed.discard(sid)
    return frozenset(allowed)


def g723_encoder_supports_fmtp(fmtp: str) -> bool:
    """The local encoder produces high-rate speech frames only."""
    return CODECS["G723"].frame_octets_by_tag[0] in g723_permitted_sizes(fmtp)


def g723_frames(payload: bytes) -> tuple[bytes, ...]:
    """Validate and split 6.3/5.3 kbit/s speech and SID frames before decoding."""
    offset = 0
    frames = []
    while offset < len(payload):
        tag = payload[offset] & 3
        lengths = CODECS["G723"].frame_octets_by_tag
        if tag >= len(lengths):
            raise ValueError("Reserved G.723.1 frame tag")
        size = lengths[tag]
        if offset + size > len(payload):
            raise ValueError("Truncated G.723.1 frame")
        frames.append(payload[offset:offset + size])
        offset += size
    if not frames:
        raise ValueError("Empty G.723.1 payload")
    return tuple(frames)


class G723Encoder:
    """Encode supported 6.3 kbit/s speech, in complete 30 ms codec frames."""

    def __init__(self, frame_ms: float = 30, *, fmtp: str = ""):
        import av

        spec = CODECS["G723"]
        if spec.decoded_rate is None or spec.decoded_channels is None or spec.frame_duration_ms is None:
            raise ValueError("G.723.1 requires its fixed PCM and codec frame geometry")
        self._frame_samples = spec.frame_duration_ms * spec.decoded_rate // 1000
        if frame_ms <= 0 or frame_ms % spec.frame_duration_ms:
            raise ValueError("G.723.1 packet duration must be a multiple of 30 ms")
        if not g723_encoder_supports_fmtp(fmtp):
            raise ValueError("The installed G.723.1 encoder supports bitrate=6.3")
        self.audio_format = AudioFormat(spec.decoded_rate, PcmFormat.S16LE, spec.decoded_channels, frame_ms)
        self._frame = av.AudioFrame
        if spec.pyav_encoder is None:
            raise ValueError("G.723.1 has no configured encoder")
        self._ctx = audio_codec_context(spec.pyav_encoder, "w")
        self._ctx.sample_rate = spec.decoded_rate
        self._ctx.layout = "mono"
        self._ctx.format = "s16"
        self._ctx.bit_rate = spec.bit_rate
        self._ctx.open()

    def encode(self, pcm: bytes) -> bytes:
        if len(pcm) != self.audio_format.nominal_frame_bytes:
            raise ValueError("G.723.1 PCM packet does not match the negotiated duration")
        frame_samples = self._frame_samples
        samples = np.frombuffer(pcm, dtype="<i2")
        encoded = []
        for offset in range(0, len(samples), frame_samples):
            frame = self._frame.from_ndarray(samples[offset:offset + frame_samples].reshape(1, -1),
                                                    format="s16", layout="mono")
            frame.sample_rate = self.audio_format.sample_rate
            packets = self._ctx.encode(frame)
            data = b"".join(bytes(packet) for packet in packets)
            if len(g723_frames(data)) != 1:
                raise RuntimeError("G.723.1 encoder did not produce one codec frame")
            encoded.append(data)
        return b"".join(encoded)


class G723Decoder:
    """Decode every RFC-tagged rate and SID frame using the call's state."""

    def __init__(self, frame_ms: float = 30):
        import av

        spec = CODECS["G723"]
        if spec.decoded_rate is None or spec.decoded_channels is None or spec.frame_duration_ms is None:
            raise ValueError("G.723.1 requires its fixed PCM and codec frame geometry")
        self._frame_samples = spec.frame_duration_ms * spec.decoded_rate // 1000
        self.audio_format = AudioFormat(spec.decoded_rate, PcmFormat.S16LE, spec.decoded_channels, frame_ms)
        self._packet = av.Packet
        if spec.pyav_decoder is None:
            raise ValueError("G.723.1 has no configured decoder")
        self._ctx = audio_codec_context(spec.pyav_decoder, "r")
        self._ctx.sample_rate = spec.decoded_rate
        self._ctx.layout = "mono"
        self._ctx.open()

    def decode(self, payload: bytes) -> bytes:
        chunks = []
        for packet in g723_frames(payload):
            frames = self._ctx.decode(self._packet(packet))
            pcm = b"".join(frame.to_ndarray().reshape(-1).astype("<i2").tobytes() for frame in frames)
            if len(pcm) != self._frame_samples * 2:
                raise ValueError("G.723.1 decoder returned an incomplete codec frame")
            chunks.append(pcm)
        return b"".join(chunks)
