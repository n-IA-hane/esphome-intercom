"""Project legacy test vectors through the real media owner's typed contracts.

These helpers adapt test inputs and observations only. Codec selection,
refusals, payload histories and SDP rendering belong to the production owner.
No production module imports this file.
"""

from __future__ import annotations

from dataclasses import replace

from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.core.media.capability import MediaCompatibility
from custom_components.voip_stack.core.media.negotiator import (
    build_offer_directional as build_offer_directional,
    negotiate_dtmf,
)
from custom_components.voip_stack.core.sdp_document import SdpDocument
from custom_components.voip_stack.core.sdp_types import (
    RtpDtmfDirection,
    RtpDtmfFormat,
    RtpPcmDirection,
)


def build_offer(origin_ip, media_ip, media_port, formats):
    """Use the same explicit preferences in the two directions of a test offer."""
    return build_offer_directional(origin_ip, media_ip, media_port, formats, formats)


def negotiate_dtmf_answer_directional(
    remote_sdp: str | bytes,
    local_offer_sdp: str | bytes,
    *,
    send_clock_rate: int | None = None,
    receive_clock_rate: int | None = None,
    audio: RtpPcmDirection | None = None,
) -> RtpDtmfDirection | None:
    """Project the media engine's directional RFC 4733 decision."""

    return negotiate_dtmf(
        remote_sdp,
        local_offer_sdp,
        audio=audio,
        send_clock_rate=send_clock_rate,
        receive_clock_rate=receive_clock_rate,
    )


def negotiate_dtmf_answer(
    remote_sdp: str | bytes,
    local_offer_sdp: str | bytes,
) -> RtpDtmfFormat | None:
    """Return the receive-side RFC 4733 mapping for compatibility callers."""

    selected = negotiate_dtmf_answer_directional(remote_sdp, local_offer_sdp)
    return selected.recv if selected is not None else None


def dtmf_format_for_clock(remote_sdp, clock_rate):
    """Compatibility projection of the media engine's RFC 4733 decision."""

    selected = negotiate_dtmf(
        remote_sdp, send_clock_rate=clock_rate, receive_clock_rate=clock_rate
    )
    return selected.recv if selected is not None else None


def first_offered_dtmf_format(remote_sdp):
    """Retain the old projection while the engine owns its preference order."""

    selected = negotiate_dtmf(remote_sdp)
    return selected.recv if selected is not None else None


def negotiate_directional(
    remote_sdp: str | bytes,
    local_send_preferred: list[AudioFormat],
    local_recv_preferred: list[AudioFormat],
    *,
    compatibility: MediaCompatibility = MediaCompatibility(),
    codec_policy=None,
    local_recv_capabilities: tuple[AudioFormat, ...] | None = None,
    local_capabilities=None,
    established: RtpPcmDirection | None = None,
    previous_payloads=None,
) -> RtpPcmDirection | None:

    remote_sdp = SdpDocument.parse(remote_sdp)
    previous = (
        negotiator.LegContract(
            established.send,
            established.recv,
            None,
            receive_accept=established.recv_formats,
            send_accept=established.send_formats,
        )
        if established is not None
        else None
    )
    contract = negotiator.answer_offer(
        remote_sdp,
        local_send_preferred,
        local_recv_preferred,
        capabilities=local_capabilities,
        codec_policy=codec_policy,
        compatibility=compatibility,
        established=previous,
        receive_capabilities=local_recv_capabilities,
        previous_payloads=previous_payloads,
    )
    return negotiator.as_direction(contract, remote_sdp)


def negotiate_answer_directional(
    remote_sdp: str | bytes,
    local_send_preferred: list[AudioFormat],
    local_recv_preferred: list[AudioFormat],
    *,
    local_offer_direction: str = "sendrecv",
    local_offer_sdp: str | bytes | None = None,
    compatibility: MediaCompatibility = MediaCompatibility(),
    local_capabilities=None,
    codec_policy=None,
    established: RtpPcmDirection | None = None,
    previous_payloads=None,
) -> RtpPcmDirection | None:
    """Apply an exact answer, preserving the capability-only API when no offer is supplied."""

    remote_sdp = SdpDocument.parse(remote_sdp)
    if local_offer_sdp is not None:
        local_offer_sdp = SdpDocument.parse(local_offer_sdp)
    contract = negotiator.apply_answer(
        local_offer_sdp,
        remote_sdp,
        local_send_preferred,
        local_recv_preferred,
        capabilities=local_capabilities,
        codec_policy=codec_policy,
        compatibility=compatibility,
        local_offer_direction=local_offer_direction,
        established=negotiator.LegContract(
            established.send,
            established.recv,
            None,
            receive_accept=established.recv_formats,
            send_accept=established.send_formats,
        )
        if established is not None
        else None,
        previous_payloads=previous_payloads,
    )
    selected = negotiator.as_direction(contract, remote_sdp)
    # Compatibility callers have no exact offer authorizing transmit alternatives.
    return (
        replace(selected, send_formats=())
        if selected is not None and local_offer_sdp is None
        else selected
    )
