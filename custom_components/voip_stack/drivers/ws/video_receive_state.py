# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Detached receive-processing data, without sockets, tasks or call ownership."""

from __future__ import annotations

from functools import partial
import logging

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .video_port import VideoCodecPort
from ...core import rtp, sdp
from ...core.trace import call_progress
from ...core.video_rtp import (
    H264Depacketizer, JpegDepacketizer, Vp8Depacketizer,
    RtpExtendedSequenceTracker, RtpReorderBuffer,
)

if TYPE_CHECKING:
    from .video_codec_session import VideoCodecSession

VideoDepacketizer = H264Depacketizer | JpegDepacketizer | Vp8Depacketizer


@dataclass(slots=True)
class VideoReceiveRoute:
    remote_host: str
    remote_port: int
    remote_rtcp_host: str
    remote_rtcp_port: int
    remote_rtcp_host_explicit: bool
    remote_rtcp_offset: int
    latched_source: tuple[str, int] | None = None
    latched_ssrc: int | None = None
    latched_rtcp_source: tuple[str, int] | None = None

    @classmethod
    def from_session(cls, session: VideoCodecSession) -> VideoReceiveRoute:
        return cls(str(session.remote_rtp_host), int(session.remote_rtp_port),
            str(session.remote_rtcp_host or session.remote_rtp_host), int(session.remote_rtcp_port),
            bool(session.remote_rtcp_host and session.remote_rtcp_host != session.remote_rtp_host),
            0 if session.remote_rtcp_mux else int(session.remote_rtcp_port) - int(session.remote_rtp_port))

    def rtp_destination(self) -> tuple[str, int]:
        return self.remote_host, self.remote_port


@dataclass(slots=True)
class VideoReceiveState:
    route: VideoReceiveRoute
    browser_format: sdp.RtpVideoFormat
    depacketizer: VideoDepacketizer | None
    applied_media_generation: int
    active_pipeline_signature: tuple[object, ...]
    counters: dict[str, int]
    reorder: RtpReorderBuffer[rtp.RtpPacket] = field(default_factory=RtpReorderBuffer)
    input_reorder: RtpReorderBuffer[tuple[bytes, rtp.RtpPacket]] = field(default_factory=RtpReorderBuffer)
    extended_sequence: RtpExtendedSequenceTracker = field(default_factory=RtpExtendedSequenceTracker)
    needs_key_frame: bool = True
    highest_sequence: int = 0
    last_keyframe_feedback: float = 0.0
    last_browser_keyframe_feedback: float = 0.0
    restart_notified_generation: int = -1
    admission_duplicates: int = 0
    receive_switch_pending: bool = False


def log_missing_video_rtp(logger: logging.Logger, generation: int, session: VideoCodecSession,
                          counters: dict[str, int]) -> None:
    """Summarize only a negotiated receive path when its worker finishes."""
    if (session.removed or not session.remote_rtp_port or session.remote_connection_held or not session.can_receive
            or counters["video_rtp_rx_packets"]):
        return
    call_progress(logger, generation,
        "Video ended | No incoming RTP accepted from SIP peer | %s %s | Sent %s packets, rejected by address %s, payload %s",
        session.recv_video_format.encoding, session.local_direction, counters["video_rtp_tx_packets"],
        counters["video_drop_addr"], counters["video_drop_payload_type"])


def video_receive_counters(keepalives: int) -> dict[str, int]:
    return {
        "video_rtp_rx_packets": 0,
        "video_rtp_tx_packets": 0,
        "video_rtp_rx_bytes": 0,
        "video_rtp_tx_bytes": 0,
        "video_rtp_tx_payload_bytes": 0,
        "video_rtp_drop_queue": 0,
        "video_access_units_rx": 0,
        "video_access_units_tx": 0,
        "video_drop_addr": 0,
        "video_drop_payload_type": 0,
        "video_drop_error": 0,
        "video_drop_wait_keyframe": 0,
        "video_drop_direction": 0,
        "video_drop_connection_hold": 0,
        "video_reordered_packets": 0,
        "video_lost_packets": 0,
        "video_duplicate_packets": 0,
        "video_keyframe_requests": 0,
        "video_sip_keyframe_requests": 0,
        "video_sip_keyframe_accepted": 0,
        "video_symmetric_rtp_keepalives": keepalives,
        "video_symmetric_rtp_keepalive_payload_type": 0,
        "video_access_unit_queue_max": 0,
        "video_access_unit_queue_drops": 0,
        "video_rate_limited_access_units": 0,
        "video_browser_keyframe_requests": 0,
        "video_rtcp_rx_packets": 0,
        "video_rtcp_rx_bytes": 0,
        "video_rtcp_tx_packets": 0,
        "video_rtcp_tx_bytes": 0,
        "video_rtcp_drop_addr": 0,
        "video_rtcp_drop_error": 0,
        "video_rtcp_drop_queue": 0,
        "video_rtcp_send_errors": 0,
        "video_rtcp_task_errors": 0,
        "video_keepalive_task_errors": 0,
        "video_rtcp_pli_rx": 0,
        "video_rtcp_fir_rx": 0,
        "video_rtcp_keyframe_requests_to_browser": 0,
        "video_pipeline_restarts": 0,
        "video_jpeg_normalized": 0,
        "video_jpeg_normalizer_errors": 0,
    }


def video_loss_requires_key_frame(
    encoding: str, *, receive_transcoding: bool
) -> bool:
    """Return whether loss invalidates every following decoder input."""

    return encoding.upper() == "H264" or receive_transcoding


def sync_video_reorder_counters(
    counters: dict[str, int],
    session,
    reorder: RtpReorderBuffer,
    input_reorder: RtpReorderBuffer,
    *,
    admission_duplicates: int = 0,
) -> None:
    """Publish loss state even when a timeout is the final media event."""

    active_reorder = input_reorder if session.requires_receive_transcoding else reorder
    counters["video_reordered_packets"] = active_reorder.reordered
    counters["video_lost_packets"] = active_reorder.lost
    counters["video_duplicate_packets"] = active_reorder.duplicates + admission_duplicates



def bind_receive_state(stream, owner, state: VideoReceiveState) -> None:
    """Publish the document receiver and its observation on the borrowed video port."""
    stream.state.update(video_browser_receive=state, video_browser_consumer=owner)
    stream.video_leg().receive_observation = partial(_capture_receive, stream)


def _capture_receive(stream: VideoCodecPort, previous) -> None:
    owner = stream.state.get("video_browser_consumer")
    attachment = stream.attachment
    browser = stream.state.get("video_browser_receive")
    if (previous is None or browser is None or attachment is None
            or attachment.owner is not owner
            or browser.applied_media_generation != owner.media_generation):
        return
    route = browser.route
    if route.latched_source is not None:
        previous.host, previous.port = route.latched_source
    if route.latched_ssrc is not None:
        previous.rx_ssrc = route.latched_ssrc
    if route.latched_rtcp_source is not None:
        previous.rtcp_host, previous.rtcp_port = route.latched_rtcp_source
        previous.rtcp_source_port = route.latched_rtcp_source[1]
    receiver = stream.state.get("video_browser_receiver")
    if receiver is not None:
        previous.receive_state = receiver.receive_state
