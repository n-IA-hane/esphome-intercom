# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Directional RTP peer contracts and receive state retained across connections."""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets

from .. import rtp
from ..audio_format import AudioFormat
from ..sdp import RtpDtmfFormat, RtpPcmFormat, RtpVideoFormat, audio_format_to_rtp
from ..video_rtp import JpegDepacketizer


@dataclass(slots=True)
class RtpPeer:
    host: str
    port: int
    payload_type: int
    audio_format: AudioFormat
    rtp_format: RtpPcmFormat | None = None
    send_payload_type: int | None = None
    send_audio_format: AudioFormat | None = None
    send_rtp_format: RtpPcmFormat | None = None
    inbound_dtmf_formats: tuple[RtpDtmfFormat, ...] = ()
    outbound_dtmf_formats: tuple[RtpDtmfFormat, ...] = ()
    dtmf_payload_type: int | None = None
    dtmf_clock_rate: int = 8000
    dtmf_events: frozenset[int] = frozenset(range(16))
    send_dtmf_payload_type: int | None = None
    send_dtmf_clock_rate: int | None = None
    send_dtmf_events: frozenset[int] | None = None
    can_send: bool = True
    can_receive: bool = True
    connection_held: bool = False
    signaling_host: str = ""
    advertised_host: str = ""
    audio_source_hint: str = field(default="", kw_only=True)
    symmetric_rtcp: bool = field(default=False, kw_only=True)
    rx_ssrc: int | None = None
    sequence: int = field(default_factory=lambda: secrets.randbelow(0x10000))
    timestamp: int = field(default_factory=lambda: secrets.randbelow(0x100000000))
    ssrc: int = field(default_factory=lambda: secrets.randbelow(0x100000000))
    dtmf_sequence: int = field(default_factory=lambda: secrets.randbelow(0x10000))
    dtmf_timestamp: int = field(default_factory=lambda: secrets.randbelow(0x100000000))
    dtmf_ssrc: int = field(default_factory=lambda: secrets.randbelow(0x100000000))
    inbound_rtp_formats: tuple[RtpPcmFormat, ...] = ()
    outbound_rtp_formats: tuple[RtpPcmFormat, ...] = ()
    match_received_codec: bool = False
    clock_rate: int = 0
    rtcp_host: str = ""
    rtcp_port: int = 0
    rtcp_minimum_interval: float = 0
    audio_rtcp_allowed: bool = True

    def __post_init__(self) -> None:
        if not self.advertised_host:
            self.advertised_host = self.host

    @property
    def outbound_payload_type(self) -> int:
        return self.send_payload_type if self.send_payload_type is not None else self.payload_type

    @property
    def outbound_audio_format(self) -> AudioFormat:
        return self.send_audio_format if self.send_audio_format is not None else self.audio_format

    @property
    def inbound_rtp_format(self) -> RtpPcmFormat:
        return self.rtp_format if self.rtp_format is not None else audio_format_to_rtp(self.audio_format, self.payload_type)

    @property
    def outbound_rtp_format(self) -> RtpPcmFormat:
        if self.send_rtp_format is not None:
            return self.send_rtp_format
        return audio_format_to_rtp(self.outbound_audio_format, self.outbound_payload_type)

    @property
    def outbound_dtmf_payload_type(self) -> int | None:
        return (
            self.send_dtmf_payload_type
            if self.send_dtmf_payload_type is not None
            else self.dtmf_payload_type
        )

    @property
    def outbound_dtmf_clock_rate(self) -> int:
        return (
            int(self.send_dtmf_clock_rate)
            if self.send_dtmf_clock_rate is not None
            else int(self.dtmf_clock_rate)
        )

    @property
    def outbound_dtmf_events(self) -> frozenset[int]:
        return (
            self.send_dtmf_events
            if self.send_dtmf_events is not None
            else self.dtmf_events
        )

    def accepts_source_host(self, source_host: str) -> bool:
        """Allow the SDP media host or the authenticated SIP flow host."""

        return rtp.accepts_source_host(
            source_host, current_host=self.host,
            advertised_host=self.advertised_host, signaling_host=self.signaling_host,
        )


@dataclass(slots=True)
class VideoRtpPeer:
    """One negotiated remote video leg."""

    host: str
    port: int
    rtcp_port: int
    video_format: RtpVideoFormat
    # Backward compatibility keeps ``video_format`` as the contract for RTP
    # sent by the relay toward this peer.  RTP received from the peer may have
    # a distinct receiver contract after directional offer/answer.
    local_video_format: RtpVideoFormat | None = None
    # Active local receive mappings only. An empty set keeps the single
    # negotiated recv_format, never all payloads from the remote SDP.
    recv_formats: tuple[RtpVideoFormat, ...] = field(default=(), kw_only=True)
    send_formats: tuple[RtpVideoFormat, ...] = field(default=(), kw_only=True)
    rtcp_host: str = ""
    signaling_host: str = ""
    advertised_host: str = ""
    advertised_port: int = 0
    advertised_rtcp_host: str = ""
    advertised_rtcp_port: int = 0
    rx_ssrc: int | None = None
    rtcp_source_port: int | None = None
    connection_held: bool = False
    receive_state: rtp.RtpReceiveState = field(default_factory=rtp.RtpReceiveState, repr=False)
    jpeg_geometry: tuple[int, int] | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_timestamp: int | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_frame_contract: tuple[int, ...] | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_frame_blocked: bool = field(default=False, init=False, repr=False, compare=False)
    jpeg_resize_key: tuple[object, ...] | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_resize_required: bool | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_parser: JpegDepacketizer | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_ssrc: int | None = field(default=None, init=False, repr=False, compare=False)
    jpeg_raw_bootstrap: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.advertised_host:
            self.advertised_host = self.host
        if not self.rtcp_host:
            self.rtcp_host = self.host
        if not self.advertised_rtcp_host:
            self.advertised_rtcp_host = self.rtcp_host
        if not self.advertised_port:
            self.advertised_port = self.port
        if not self.advertised_rtcp_port:
            self.advertised_rtcp_port = self.rtcp_port

    @property
    def send_format(self) -> RtpVideoFormat:
        """RTP format sent locally toward the remote peer."""

        return self.video_format

    @property
    def recv_format(self) -> RtpVideoFormat:
        """RTP format received locally from the remote peer."""

        return self.local_video_format or self.video_format

    def accepts_rtp_source_host(self, source_host: str) -> bool:
        """Allow RTP only from its media or authenticated signaling host."""

        return str(source_host) in {
            self.host,
            self.advertised_host,
            self.signaling_host,
        }

    def accepts_rtcp_source_host(self, source_host: str) -> bool:
        """Allow RTCP from its explicit or symmetric media source host."""

        return str(source_host) in {
            self.rtcp_host,
            self.host,
            self.advertised_host,
            self.signaling_host,
        }
