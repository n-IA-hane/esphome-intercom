# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Accepted media facts shared by native document and SIP application sources."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..audio_format import AudioFormat
from ..sdp_types import RtpPcmFormat, RtpVideoFormat
from .audio_contract import LocalAudioContract


@dataclass(frozen=True, slots=True)
class ApplicationCallSource[Format: (AudioFormat, RtpPcmFormat) = RtpPcmFormat](
    LocalAudioContract[Format]
):
    """Media and routing of an admitted participant retained by an application."""

    caller: str = ""
    routing_caller: str = ""
    target: str = ""
    source_port: int = 0
    remote_audio_direction: str = "sendrecv"
    video_format: RtpVideoFormat | None = None
    send_video_format: RtpVideoFormat | None = None
    recv_video_format: RtpVideoFormat | None = None
    recv_video_formats: tuple[RtpVideoFormat, ...] = field(default=(), kw_only=True)
    send_video_formats: tuple[RtpVideoFormat, ...] = field(default=(), kw_only=True)
    answer_video_format: RtpVideoFormat | None = None
    remote_video_rtp_host: str = ""
    remote_video_rtp_port: int = 0
    remote_video_rtcp_host: str = ""
    remote_video_rtcp_port: int = 0
    remote_video_rtcp_mux: bool = False
    remote_video_payload_types: tuple[int, ...] = ()
    remote_video_connection_held: bool = False
    peer_profile: str = ""
    received_via_trunk: bool = False
    trunk_id: str = ""
    max_forwards: int | None = None
    outbound_trunk_id: str = ""
    send_dtmf_payload_type: int | None = None
    send_dtmf_clock_rate: int | None = None
    send_dtmf_events: frozenset[int] | None = None
