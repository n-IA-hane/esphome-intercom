# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA composition of configured RTP allocation and permanent media owners.

This boundary translates the active entry's configuration and registry into
typed core operations. Allocation, lease retirement and stream ownership live
in their respective core and driver modules; no getter constructs a runtime.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from homeassistant.core import HomeAssistant

from ..configuration.config import transport_config
from ...core.media.ports import RtpPortRange, RtpPortReservation
from ...drivers.sip.delayed_offer import (
    reserve_delayed_offer_ports as reserve_initial_offer,
)
from ..runtime.entry import require_runtime_data

if TYPE_CHECKING:
    from socket import socket as Socket

    from ...drivers.sip.media_stream import MediaStream
    from ...pbx.call.media import MediaLeg, MediaStreamOwner
    from ...drivers.sip.audio_media_leg import AudioMediaLeg, SipAudioContractInput
    from ...core.rtp import AudioRtpSenderState
    from ...pbx.runtime.registry import CallRegistry
    from ...drivers.sip.sip_client import SipCallClient
    from ...drivers.sip.sip_client_types import SipDialog

RTP_RELAY_POOL_WIDTH = 400


def _configured_port_range(hass: HomeAssistant) -> RtpPortRange:
    cfg = transport_config(hass)
    base = int(cfg["rtp_port"]) + 2
    if base % 2:
        base += 1
    width = min(RTP_RELAY_POOL_WIDTH, max(0, 65534 - base + 1))
    width -= width % 2
    if width < 4:
        raise RuntimeError("SIP RTP relay port pool is too small")
    return RtpPortRange(base, base + width)


def reserve_rtp_ports(
    hass: HomeAssistant,
    *,
    count: Literal[1, 2] = 2,
) -> RtpPortReservation:
    """Reserve configured bases from the exact current entry's allocator."""
    pool = require_runtime_data(hass).rtp_port_pool
    return pool.reserve(_configured_port_range(hass), count=count)


def reserve_delayed_offer_ports(
    hass: HomeAssistant,
    runtime: CallRegistry,
    call_id: str,
) -> RtpPortReservation:
    """Associate the advertised, prebound reservation with one initial offer."""
    pool = require_runtime_data(hass).rtp_port_pool
    return reserve_initial_offer(pool, _configured_port_range(hass), runtime, call_id)


def reserve_sip_video_media(
    hass: HomeAssistant,
    *,
    attempts: int = 64,
    video_only: bool = False,
) -> tuple[RtpPortReservation, Socket, Socket]:
    """Translate the SIP preparation's cardinality into one core allocation."""
    pool = require_runtime_data(hass).rtp_port_pool
    return pool.reserve_video(
        _configured_port_range(hass),
        count=1 if video_only else 2,
        attempts=attempts,
    )


def acquire_media_stream(
    hass: HomeAssistant,
    local_port: int,
    *,
    reservation: RtpPortReservation | None = None,
    rtp_socket: Socket | None = None,
    rtcp_socket: Socket | None = None,
) -> MediaStream:
    """Delegate to the entry's permanent stream owner without moving sockets."""
    streams = require_runtime_data(hass).media_streams
    return streams.acquire(
        local_port,
        reservation=reservation,
        rtp_socket=rtp_socket,
        rtcp_socket=rtcp_socket,
    )


def acquire_audio_leg(
    hass: HomeAssistant,
    contract: SipAudioContractInput,
    local_port: int,
    *,
    reservation: RtpPortReservation | None = None,
    rtp_socket: Socket | None = None,
    rtcp_socket: Socket | None = None,
    sender: AudioRtpSenderState | None = None,
    internal_peer: tuple[str, int] | None = None,
) -> AudioMediaLeg:
    """Supply the configured permanent stream owner to audio admission."""
    from ...drivers.sip.audio_acquisition import acquire_audio_leg as acquire_permanent_audio

    return acquire_permanent_audio(require_runtime_data(hass).media_streams,
        contract, local_port, reservation=reservation, rtp_socket=rtp_socket,
        rtcp_socket=rtcp_socket, sender=sender, internal_peer=internal_peer)


def acquire_client_audio(
    hass: HomeAssistant,
    client: SipCallClient,
    *,
    call_id: str | None = None,
    contract: SipDialog | None = None,
    local_port: int | None = None,
    reservation: RtpPortReservation | None = None,
) -> AudioMediaLeg:
    """Translate an HA ingress into the same declared SIP acquisition port."""
    from ...drivers.sip.audio_acquisition import SipAudioAcquisition
    from ...drivers.sip.dialog_signaling import ensure_leg_signaling

    runtime = require_runtime_data(hass)
    registry = runtime.sip
    if registry is None:
        raise RuntimeError("The SIP runtime is unavailable")
    acquisition = SipAudioAcquisition(runtime.media_streams, registry,
        lambda value: ensure_leg_signaling(registry, value))
    return acquisition.acquire_client(client, call_id=call_id, contract=contract,
        local_port=local_port, reservation=reservation)


def attach_leg_media(
    hass: HomeAssistant,
    call_id: str,
    leg_id: str,
    kind: Literal["audio", "video"],
    stream: MediaStreamOwner,
) -> MediaLeg:
    """Attach a stream through the current Call registry at the HA boundary."""
    registry = require_runtime_data(hass).sip
    if registry is None:
        raise RuntimeError("The SIP runtime is unavailable")
    return registry.attach_leg_media(call_id, leg_id, kind, stream)
