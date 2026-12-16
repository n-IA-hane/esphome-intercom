# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Inject protocol drivers at the Home Assistant composition boundary."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from ...pbx.call.phases import LegKind
from ...drivers.sip.leg_ports import SipLegPorts
from ...drivers.sip.audio_acquisition import SipAudioAcquisition
from ...drivers.sip.dialog_signaling import ensure_leg_signaling
from ...drivers.sip.sip_participation_driver import SipLegDriver
from ...drivers.ws.participants import owns_document
from ...drivers.ws.web_participation_driver import WebLegDriver


if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...drivers.sip.audio_media_leg import AudioMediaLeg
    from ...core.media.application_source import ApplicationCallSource
    from ..media.media_connections import LocalMediaEndpoint
    from ...drivers.sip.sip_client_types import SipDialog
    from ...drivers.sip.sip_server_state import SipInvite


def compose_sip_leg_ports(hass: HomeAssistant) -> SipLegPorts:
    """Bind the host-dependent endpoint operations once for all permanent SIP legs."""
    from ..media.connection_negotiation import source_video_offer_direction
    from ..media.media_connections import LocalMediaEndpoint, acquire_incoming_endpoint
    from ..runtime.entry import sip_endpoint_manager
    from ..sip import signaling as sip_runtime

    def create_media_endpoint[Contract: (ApplicationCallSource, SipDialog)](
        call_id: str, leg_id: str, audio: AudioMediaLeg, contract: Contract,
    ) -> LocalMediaEndpoint[Contract]:
        return LocalMediaEndpoint(hass, call_id, leg_id, audio, contract)

    def send_response(
        wire_id: str, status: int, reason: str, /, *, answer_sdp: str, expected_generation: int,
        media_contract: SipInvite | None = None,
    ) -> bool:
        return sip_runtime.send_final_response(
            hass, wire_id, status, reason, answer_sdp=answer_sdp,
            expected_generation=expected_generation, media_contract=media_contract,
        )

    async def request_keyframe(wire_id: str) -> bool:
        manager = sip_endpoint_manager(hass)
        return bool(manager is not None and await manager.async_request_video_keyframe(wire_id))

    return SipLegPorts(
        servers=lambda: sip_runtime.sip_servers(hass),
        send_response=send_response,
        create_media_endpoint=create_media_endpoint,
        acquire_incoming=partial(acquire_incoming_endpoint, hass),
        video_direction=partial(source_video_offer_direction, hass),
        request_keyframe=request_keyframe,
    )


def compose_leg_drivers(hass, runtime):
    from ..media.document import HADocumentServices

    document_services = HADocumentServices(hass, runtime)
    registry = runtime.sip
    from .connection_composition import compose_connections
    compose_connections(hass, registry)
    sip_ports = compose_sip_leg_ports(hass)
    audio_acquisition = SipAudioAcquisition(runtime.media_streams, registry,
        lambda client: ensure_leg_signaling(registry, client))

    def advertise_address():
        dialer = runtime.services.get("endpoint_dialer")
        return str(getattr(dialer, "local_ip", "") or runtime.transport_config.get("advertise_host") or "")

    def incoming_invite(wire_id):
        manager = runtime.services.get("udp_listener")
        return manager.invite_for_call(wire_id) if manager is not None else None

    def factory(session, leg):
        if owns_document(leg):
            return WebLegDriver(document_services, registry, session, leg)
        if leg.kind in {LegKind.BROWSER, LegKind.SIP, LegKind.TRUNK, LegKind.ESPHOME}:
            return SipLegDriver(sip_ports, registry, session, leg,
                local_ip=advertise_address,
                incoming_invite=incoming_invite,
                audio_acquisition=audio_acquisition)
        return None

    registry.leg_driver_factory = factory
    # Existing calls created before the HA composition acquired its runtime are
    # bound once. Subsequent observations never replace the permanent driver.
    for session in tuple(registry.sessions.values()):
        for leg in tuple(session.legs.values()):
            if leg.driver is None and (driver := factory(session, leg)) is not None:
                leg.bind_driver(driver)
                if leg.media is not None and driver.current():
                    for kind in ("audio", "video"):
                        if (stream := getattr(leg.media, kind)) is not None:
                            driver.bind_media(kind, stream)
    return factory
