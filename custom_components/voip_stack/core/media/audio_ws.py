# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Binary browser-audio framing for VoIP Stack."""

from __future__ import annotations

AUDIO_FRAME_TYPE = 1


def encode_audio_frame(payload: bytes) -> bytes:
    if not payload:
        raise ValueError("empty audio payload")
    return bytes((AUDIO_FRAME_TYPE,)) + payload


def decode_audio_frame(frame: bytes) -> bytes:
    if len(frame) < 2 or frame[0] != AUDIO_FRAME_TYPE:
        raise ValueError("invalid audio frame")
    return frame[1:]
