# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate complete UAC/UAS descriptions into physical audio facts."""

from __future__ import annotations

from dataclasses import replace
from typing import overload

from ...core.audio_format import AudioFormat
from ...core.media.audio_contract import LocalAudioContract
from ...core.sdp_types import RtpDtmfFormat
from .media_address import paired_phone_rtcp
from .sip_client_types import SipDialog
from .sip_server_state import SipInvite


@overload
def audio_contract_from_negotiated(source: LocalAudioContract) -> LocalAudioContract: ...


@overload
def audio_contract_from_negotiated(
    source: LocalAudioContract[AudioFormat],
) -> LocalAudioContract[AudioFormat]: ...


@overload
def audio_contract_from_negotiated(source: SipDialog | SipInvite) -> LocalAudioContract: ...


def audio_contract_from_negotiated(
    source: LocalAudioContract | LocalAudioContract[AudioFormat] | SipDialog | SipInvite,
) -> LocalAudioContract | LocalAudioContract[AudioFormat]:
    """Copy every accepted field; no reflective optional-field projection."""
    if isinstance(source, LocalAudioContract):
        return source
    if isinstance(source, SipDialog):
        return LocalAudioContract(
            call_id=source.call_id,
            remote_rtp_host=source.remote_rtp_host,
            remote_rtp_port=source.remote_rtp_port,
            send_format=source.send_format,
            recv_format=source.recv_format,
            recv_formats=source.recv_formats,
            send_formats=source.send_formats,
            match_received_codec=source.match_received_codec,
            local_audio_direction=source.local_audio_direction,
            remote_audio_connection_held=source.remote_audio_connection_held,
            dtmf_payload_type=source.dtmf_payload_type,
            dtmf_clock_rate=source.dtmf_clock_rate,
            dtmf_events=source.dtmf_events,
            recv_dtmf_formats=source.recv_dtmf_formats,
            send_dtmf_formats=source.send_dtmf_formats,
            dtmf_direction=source.dtmf_direction,
            source_host=source.signaling_host or source.remote_host,
            remote_audio_rtcp_host=source.remote_audio_rtcp_host,
            remote_audio_rtcp_port=source.remote_audio_rtcp_port,
            audio_rtcp_min_interval=source.audio_rtcp_min_interval,
            audio_rtcp_allowed=source.audio_rtcp_allowed,
        )
    if not isinstance(source, SipInvite):
        raise TypeError("Audio admission requires an accepted SIP or physical contract")
    incoming = source.recv_dtmf_format
    return LocalAudioContract(
        call_id=source.call_id,
        remote_rtp_host=source.remote_rtp_host,
        remote_rtp_port=source.remote_rtp_port,
        send_format=source.send_format,
        recv_format=source.recv_format,
        recv_formats=source.recv_formats,
        send_formats=source.send_formats,
        match_received_codec=source.match_received_codec,
        local_audio_direction=source.local_audio_direction,
        remote_audio_connection_held=source.remote_audio_connection_held,
        remote_sdp=source.remote_sdp,
        dtmf_payload_type=incoming.payload_type if incoming is not None else None,
        dtmf_clock_rate=incoming.sample_rate if incoming is not None else 8000,
        dtmf_events=incoming.events if incoming is not None else frozenset(),
        recv_dtmf_formats=source.recv_dtmf_formats,
        send_dtmf_formats=source.send_dtmf_formats,
        dtmf_direction=source.dtmf_direction,
        source_host=source.source_host, audio_source_hint=source.audio_source_hint,
        symmetric_rtcp=paired_phone_rtcp(source),
        remote_audio_rtcp_host=source.remote_audio_rtcp_host,
        remote_audio_rtcp_port=source.remote_audio_rtcp_port,
        audio_rtcp_min_interval=source.audio_rtcp_min_interval,
        audio_rtcp_allowed=source.audio_rtcp_allowed,
    )


def source_dtmf_formats(
    source: LocalAudioContract | LocalAudioContract[AudioFormat] | SipDialog | SipInvite,
) -> tuple[RtpDtmfFormat, ...]:
    """Read the accepted event set without reinterpreting a received SDP offer."""
    return audio_contract_from_negotiated(source).receive_events()


def invite_with_audio(source: SipInvite, audio: LocalAudioContract) -> SipInvite:
    """Retain UAS routing/video facts while projecting its actual audio owner."""
    remote_sdp = audio.remote_sdp.encode() if isinstance(audio.remote_sdp, str) else audio.remote_sdp
    return replace(source,
        remote_rtp_host=audio.remote_rtp_host,
        remote_rtp_port=audio.remote_rtp_port,
        send_format=audio.send_format,
        recv_format=audio.recv_format,
        recv_formats=audio.recv_formats,
        send_formats=audio.send_formats,
        local_audio_direction=audio.local_audio_direction,
        remote_audio_connection_held=audio.remote_audio_connection_held,
        remote_sdp=remote_sdp,
        dtmf_direction=audio.dtmf_direction,
        source_host=audio.source_host, audio_source_hint=audio.audio_source_hint,
        remote_audio_rtcp_host=audio.remote_audio_rtcp_host,
        remote_audio_rtcp_port=audio.remote_audio_rtcp_port,
        audio_rtcp_min_interval=audio.audio_rtcp_min_interval,
        audio_rtcp_allowed=audio.audio_rtcp_allowed,
    )
