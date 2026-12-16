# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed access to the audio context selected by the optional PyAV backend."""

from __future__ import annotations

from typing import Literal, TYPE_CHECKING

if TYPE_CHECKING:
    from av import AudioCodecContext


def audio_codec_context(name: str, mode: Literal["r", "w"]) -> AudioCodecContext:
    import av

    context = av.CodecContext.create(name, mode)
    if not isinstance(context, av.AudioCodecContext):
        raise ValueError(f"{name} did not provide an audio codec context")
    return context
