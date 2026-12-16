# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Report what the committed document pair does to frames in each direction."""

from __future__ import annotations

from ...core.audio_format import AudioFormat
from ...pbx.bridge.pcm_connection import PcmDuplexConnection
from ...pbx.call.session import CallLeg
from .frame_audio_port import FrameAudioPort
from .frame_ports import document_audio_port, document_video_port
from .frame_video_port import FrameVideoConnection


def _pcm_operation(source: AudioFormat, target: AudioFormat) -> str:
    if (source.sample_rate, source.channels, source.pcm_format) != (
        target.sample_rate, target.channels, target.pcm_format
    ):
        return "resampled"
    if source.frame_ms != target.frame_ms:
        return "repacketized"
    return "forwarded"


def document_pair_processing(relay: object, leg: CallLeg) -> dict[str, str] | None:
    if not isinstance(relay, PcmDuplexConnection) or not relay.connected:
        return None
    own = document_audio_port(leg)
    if own is None:
        return None
    if own is relay.left_media:
        peer = relay.right_media
    elif own is relay.right_media:
        peer = relay.left_media
    else:
        return None
    if not isinstance(peer, FrameAudioPort):
        return None
    video_tx = video_rx = "inactive"
    video = relay.video_attachment
    if video is not None:
        port = document_video_port(leg)
        if not isinstance(video, FrameVideoConnection) or not video.connected:
            return None
        if port is None or (port is not video.left and port is not video.right):
            return None
        peer_video = video.right if port is video.left else video.left
        if port.document_can_send and peer_video.document_can_receive:
            video_tx = "forwarded"
        if peer_video.document_can_send and port.document_can_receive:
            video_rx = "forwarded"
    return {
        "audio_tx": _pcm_operation(own.input_format, peer.output_format),
        "audio_rx": _pcm_operation(peer.input_format, own.output_format),
        "video_tx": video_tx,
        "video_rx": video_rx,
    }
