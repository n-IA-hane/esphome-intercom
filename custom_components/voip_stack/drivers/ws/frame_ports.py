# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Access the document driver's exact native ports on their permanent participation."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .frame_audio_port import FrameAudioPort
    from .frame_video_port import FrameVideoPort
    from ...pbx.call.session import CallLeg


def document_audio_port(leg: CallLeg) -> FrameAudioPort | None:
    from .frame_audio_port import FrameAudioPort
    return leg.media_port(FrameAudioPort)


def bind_document_audio(leg: CallLeg, port: FrameAudioPort) -> FrameAudioPort:
    leg.replace_media_port(document_audio_port(leg), port)
    return port


def document_video_port(leg: CallLeg) -> FrameVideoPort | None:
    from .frame_video_port import FrameVideoPort
    return leg.media_port(FrameVideoPort)


def bind_document_video(leg: CallLeg, port: FrameVideoPort) -> FrameVideoPort:
    leg.replace_media_port(document_video_port(leg), port)
    return port
