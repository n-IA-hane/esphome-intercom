"""Memory I/O for real parking admission and membership tests."""

from dataclasses import dataclass

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.plan.routing import (
    ParkingDestination,
    ParkingMode,
    RouteAction,
    RouteDecision,
)
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.plan.plan import ApplicationRequest
from tests.support.reference_applications import ApplicationDriver


@dataclass(frozen=True)
class FrameSource:
    """Presentation carried by memory media, with no protocol or PBX decision."""

    call_id: str
    caller: str
    target: str = "park"
    routing_caller: str = "caller"
    source_host: str = "memory"
    source_port: int = 0


class MemoryApplicationDriver(ApplicationDriver):
    """Extend only the memory transport's descriptor and completion gate."""

    def __init__(self, hass, *args):
        super().__init__(*args)
        self.hass = hass
        self.preparation_gate = None

    async def prepare_application(self, complete, *, validate_source, caller=None):
        prepared = await super().prepare_application(
            complete, validate_source=validate_source, caller=caller,
        )
        media = prepared.media
        media.hass = self.hass
        media.owner_leg_id = self.leg_id
        media.audio_leg = self.port
        media.local_rtp_port = 0
        media.rtp_source = None
        media.on_dtmf = None
        media.on_dtmf_fallback = None
        media.private_dtmf = False
        media.invite = FrameSource(self.session.call_id, self.session.caller if caller is None else caller)

        def update_source(source):
            media.invite = source

        media.update_source = update_source
        try:
            if self.preparation_gate is not None:
                await self.preparation_gate.wait()
            return prepared
        except BaseException:
            await prepared.rollback()
            raise


def parking_application_request(hass, registry, *, call_id="parking-source"):
    """Supply only a real Call and memory source to the ordinary Plan ingress."""
    session = registry.upsert(call_id, state="ringing", caller="Retained caller")
    leg = registry.add_leg(call_id, "source", kind=LegKind.SIP, role="caller", state="ringing")
    driver = leg.bind_driver(MemoryApplicationDriver(hass, registry, session, leg))
    registry.attach_leg_media(call_id, leg.leg_id, "audio", driver.port)
    source = FrameSource(call_id, session.caller)
    driver.port.invite = source
    selection = DestinationSelection("700")
    decision = RouteDecision(
        RouteAction.PARKING, target="700", source="builtin", selection=selection,
        parking=ParkingDestination(ParkingMode.DEPOSIT, ""),
    )
    return ApplicationRequest(
        session, source, decision, source_driver=driver, selection=selection,
    ), driver

