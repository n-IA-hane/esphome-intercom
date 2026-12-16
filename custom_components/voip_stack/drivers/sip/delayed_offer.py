# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Exact initial RTP inventory advertised by one SIP delayed offer."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...core.media.ports import RtpPortPool, RtpPortRange, RtpPortReservation

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry


def reserve_delayed_offer_ports(
    pool: RtpPortPool,
    port_range: RtpPortRange,
    registry: CallRegistry,
    call_id: str,
) -> RtpPortReservation:
    """Prebind and retain the exact initial offer inventory on its Call."""
    artifacts = registry.artifacts_for(call_id)
    if artifacts is None:
        raise RuntimeError("SIP call session is unavailable")
    if artifacts.delayed_offer_ports is not None:
        raise RuntimeError("SIP delayed offer already owns media ports")
    reservation = pool.reserve(port_range)
    reservation.bind_audio_sockets()
    artifacts.delayed_offer_ports = reservation
    return reservation


def take_delayed_offer_ports(
    registry: CallRegistry,
    call_id: str,
) -> RtpPortReservation | None:
    """Transfer the stored inventory once without finding a replacement owner."""
    artifacts = registry.artifacts_for(call_id)
    if artifacts is None:
        return None
    reservation = artifacts.delayed_offer_ports
    artifacts.delayed_offer_ports = None
    return reservation
