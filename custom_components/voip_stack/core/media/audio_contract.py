# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Complete immutable audio facts consumed by a permanent media port.

Signaling adapters supply these values. The physical contract neither selects
a Call participant nor looks up a host runtime or an application.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Self

from ..audio_format import AudioFormat
from ..sdp_types import RtpDtmfDirection, RtpDtmfFormat, RtpPcmFormat


@dataclass(frozen=True, slots=True)
class LocalAudioContract[Format: (AudioFormat, RtpPcmFormat) = RtpPcmFormat]:
    """One accepted audio revision, including timing, address, DTMF and RTCP."""

    call_id: str
    remote_rtp_host: str
    remote_rtp_port: int
    send_format: Format
    recv_format: Format
    recv_formats: tuple[Format, ...] = ()
    send_formats: tuple[Format, ...] = ()
    match_received_codec: bool = False
    local_audio_direction: str = "sendrecv"
    remote_audio_connection_held: bool = False
    remote_sdp: str | bytes = ""
    dtmf_payload_type: int | None = None
    dtmf_clock_rate: int = 8000
    dtmf_events: frozenset[int] = frozenset()
    recv_dtmf_formats: tuple[RtpDtmfFormat, ...] = ()
    send_dtmf_formats: tuple[RtpDtmfFormat, ...] = ()
    dtmf_direction: RtpDtmfDirection | None = None
    source_host: str = ""
    audio_source_hint: str = field(default="", kw_only=True)
    symmetric_rtcp: bool = field(default=False, kw_only=True)
    remote_audio_rtcp_host: str = ""
    remote_audio_rtcp_port: int = 0
    audio_rtcp_min_interval: float = 0
    audio_rtcp_allowed: bool = True

    def receive_events(self) -> tuple[RtpDtmfFormat, ...]:
        """Retain every negotiated event format with the primary one first."""
        if self.recv_dtmf_formats:
            return tuple(sorted(self.recv_dtmf_formats,
                key=lambda fmt: fmt.payload_type != self.dtmf_payload_type))
        if self.dtmf_payload_type is None:
            return ()
        return (RtpDtmfFormat(self.dtmf_payload_type, self.dtmf_clock_rate, self.dtmf_events),)

    def with_audio(self, audio: LocalAudioContract[Format], *, call_id: str | None = None) -> Self:
        """Copy the complete audio revision while retaining subclass metadata."""
        return replace(self,
            call_id=audio.call_id if call_id is None else call_id,
            remote_rtp_host=audio.remote_rtp_host,
            remote_rtp_port=audio.remote_rtp_port,
            send_format=audio.send_format,
            recv_format=audio.recv_format,
            recv_formats=audio.recv_formats,
            send_formats=audio.send_formats,
            match_received_codec=audio.match_received_codec,
            local_audio_direction=audio.local_audio_direction,
            remote_audio_connection_held=audio.remote_audio_connection_held,
            remote_sdp=audio.remote_sdp,
            dtmf_payload_type=audio.dtmf_payload_type,
            dtmf_clock_rate=audio.dtmf_clock_rate,
            dtmf_events=audio.dtmf_events,
            recv_dtmf_formats=audio.recv_dtmf_formats,
            send_dtmf_formats=audio.send_dtmf_formats,
            dtmf_direction=audio.dtmf_direction,
            source_host=audio.source_host, audio_source_hint=audio.audio_source_hint,
            symmetric_rtcp=audio.symmetric_rtcp,
            remote_audio_rtcp_host=audio.remote_audio_rtcp_host,
            remote_audio_rtcp_port=audio.remote_audio_rtcp_port,
            audio_rtcp_min_interval=audio.audio_rtcp_min_interval,
            audio_rtcp_allowed=audio.audio_rtcp_allowed,
        )
