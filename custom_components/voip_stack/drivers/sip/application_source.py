# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Project an admitted SIP description into an application's retained source."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...core.media.application_source import ApplicationCallSource
from ...core.sdp_types import RtpPcmFormat
from ...core.sip import parse_sip_uri
from .audio_contract import audio_contract_from_negotiated

if TYPE_CHECKING:
    from .sip_client import SipCallClient
    from .sip_client_types import SipDialog


def application_source_from_client(
    client: SipCallClient,
    *,
    call_id: str,
    caller: str,
    target: str = "",
    trunk_id: str = "",
    allow_video: bool = False,
    outbound_trunk_id: str = "",
) -> ApplicationCallSource[RtpPcmFormat]:
    """Capture routing and media from the real existing outbound dialog."""
    return application_source_from_dialog(client.dialog, call_id=call_id, caller=caller, target=target,
                                trunk_id=trunk_id, allow_video=allow_video,
                                max_forwards=client.max_forwards, outbound_trunk_id=outbound_trunk_id)

def application_source_from_dialog(
    dialog: SipDialog | None,
    *,
    call_id: str,
    caller: str,
    target: str = "",
    trunk_id: str = "",
    allow_video: bool = False,
    max_forwards: int | None = None,
    outbound_trunk_id: str = "",
) -> ApplicationCallSource[RtpPcmFormat]:
    """Retain the complete accepted description without fabricating an INVITE."""
    if dialog is None or (dialog.video_format is not None and not allow_video):
        raise ValueError("Retaining an application caller requires an established audio dialog")
    base = audio_contract_from_negotiated(dialog)
    source = ApplicationCallSource(call_id, base.remote_rtp_host, base.remote_rtp_port,
        base.send_format, base.recv_format,
        caller=caller, routing_caller=parse_sip_uri(dialog.remote_uri).user,
        target=target, source_port=dialog.remote_sip_port,
        received_via_trunk=bool(trunk_id), trunk_id=trunk_id,
        max_forwards=max_forwards, outbound_trunk_id=outbound_trunk_id,
        remote_audio_direction=dialog.remote_audio_direction,
        video_format=dialog.video_format, send_video_format=dialog.send_video_format,
        recv_video_format=dialog.recv_video_format, recv_video_formats=dialog.recv_video_formats,
        send_video_formats=dialog.send_video_formats,
        answer_video_format=dialog.answer_video_format,
        remote_video_rtp_host=dialog.remote_video_rtp_host, remote_video_rtp_port=dialog.remote_video_rtp_port,
        remote_video_rtcp_host=dialog.remote_video_rtcp_host, remote_video_rtcp_port=dialog.remote_video_rtcp_port,
        remote_video_rtcp_mux=dialog.remote_video_rtcp_mux, remote_video_payload_types=dialog.remote_video_payload_types,
        remote_video_connection_held=dialog.remote_video_connection_held,
        send_dtmf_payload_type=dialog.send_dtmf_payload_type,
        send_dtmf_clock_rate=dialog.send_dtmf_clock_rate,
        send_dtmf_events=dialog.send_dtmf_events)
    return source.with_audio(base, call_id=call_id)
