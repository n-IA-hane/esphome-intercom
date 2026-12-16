# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose parking media, application policy and committed HA projections."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, TYPE_CHECKING

from homeassistant.core import HomeAssistant

from ...apps.parking import Parking, ParkingSettings
from .local_application import attach_local_application
from ..media.local_application import LocalCallApplication
from ...pbx.plan.parking_address import DEFAULT_SLOTS
from ..configuration.parking_config import parking_address, parking_settings
from .participant_control import (
    ApplicationBinding, ApplicationHandoff, ParticipantUnavailable,
    prepare_application_handoff,
)
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.dial.pickup_recovery import RetainedPickupApplication
from ...pbx.call.journal import CallCommitRecord
from ...pbx.call.phases import SessionPhase
from ...pbx.call.session import CallSession, CallToken
from ...pbx.call.snapshots import CallStateSnapshot
from ...pbx.park import (
    ParkConfiguration, ParkedCall, ParkingError, ParkingLot, PickupClaim,
    ParkReturnRequest, ParkReturnRouteReceipt, ParkingReturn,
    commit_parking, park_call as park_participant,
)
from ...pbx.plan.routing import ParkingDestination, ParkingMode, RouteAction, RouteDecision
from ...pbx.call.route_selection import DestinationSelection
from ...pbx.runtime.registry import CallRegistry
from ...pbx.plan.plan import ApplicationRequest, ApplicationResult
from ...pbx.plan.roster import RosterEntry
from ..runtime.entry import require_runtime_data
from ..services.parking import ParkingConfigurationError, get_parking_lot
from .application_host import bind_application_policy

if TYPE_CHECKING:
    from collections.abc import Callable
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ...pbx.dial.forward_plan import ForwardAdmission
    from ..runtime.entry import VoipStackRuntime

from ..configuration.const import PARKING_CHANGED


class ParkingProjection:
    """Render only the ordered parking facts delivered by the Call journal."""

    def __init__(self, hass: HomeAssistant, registry: CallRegistry) -> None:
        self.hass = hass
        self._snapshots: dict[CallToken, CallStateSnapshot] = {}
        self._sequence = 0
        for session in registry.sessions.values():
            snapshot = session.committed_state
            if snapshot is not None and snapshot.parking is not None:
                self._snapshots[session.token] = snapshot
        self._unsubscribe = registry.subscribe_committed(self._changed)

    @property
    def snapshots(self) -> tuple[CallStateSnapshot, ...]:
        """Expose a read-only replica for BLF and the authorized activity view."""
        return tuple(self._snapshots.values())

    def _changed(self, record: CallCommitRecord) -> None:
        if record.sequence <= self._sequence:
            return
        self._sequence = record.sequence
        snapshot = record.snapshot
        token = CallToken(snapshot.call_id, snapshot.generation)
        previous = self._snapshots.get(token)
        if snapshot.parking is None or snapshot.phase is SessionPhase.TERMINATED:
            self._snapshots.pop(token, None)
        else:
            self._snapshots[token] = snapshot
        old_fact = previous.parking if previous is not None else None
        new_fact = (snapshot.parking if snapshot.phase is not SessionPhase.TERMINATED
                    else None)
        if old_fact != new_fact:
            self.hass.bus.async_fire(PARKING_CHANGED, {
                "occupied": sorted(
                    item.parking.slot for item in self._snapshots.values()
                    if item.parking is not None
                ),
            })

    def close(self) -> None:
        """Detach this projection without changing any Call or reservation."""
        self._unsubscribe()
        self._snapshots.clear()


def compose_parking(hass: HomeAssistant, runtime: VoipStackRuntime) -> None:
    """Construct parking only during explicit runtime/configuration composition."""
    calls = runtime.sip
    if calls is None:
        return
    services = runtime.services
    if services.get("parking_projection") is None:
        projection = ParkingProjection(hass, calls)
        services.adopt("parking_projection", projection, closer=projection.close)
    settings = parking_settings(hass)
    if not settings.get("enabled"):
        return
    slots = tuple(settings.get("slots") or DEFAULT_SLOTS)
    lot = services.get("parking")
    if lot is None:
        lot = ParkingLot(slots, clock=calls.clock)
        services.adopt("parking", lot, closer=lot.close)
    else:
        lot.configure_slots(slots)


def _parking_contact(slot: str) -> RosterEntry:
    return RosterEntry("park." + slot, name=f"Parking {slot}".strip())


def resolve_parking_route(hass: HomeAssistant, target: str) -> RouteDecision | None:
    """Supply a typed parking Step input and independent presentation contact."""
    address = parking_address(hass, target)
    if address is None:
        return None
    mode, slot = address
    return RouteDecision(
        RouteAction.PARKING, target=str(target), source="builtin",
        entry=RosterEntry(str(target), name=_parking_contact(slot).display_name),
        parking=ParkingDestination(ParkingMode(mode), slot),
    )


def _settings(hass: HomeAssistant) -> ParkingSettings:
    settings = parking_settings(hass)
    return ParkingSettings(
        timeout=float(settings["timeout"]),
        hold_media=str(settings.get("hold_media") or ""),
        return_destination=str(settings.get("return_destination") or ""),
        return_timeout=settings.get("return_timeout"),
    )


@dataclass(slots=True)
class ParkingCall(LocalCallApplication):
    """Technical application host; PBX park owns slots, adoption and retirement."""

    owner: ClassVar[str] = "parking"
    lot: ParkingLot = field(kw_only=True)
    parked: ParkedCall = field(kw_only=True)
    settings: ParkingSettings = field(kw_only=True)
    policy: Parking | None = None

    @property
    def display_name(self) -> str:
        """Render the connected-party label supplied to physical retirement."""
        return self.contact.display_name

    @property
    def media_ready(self) -> bool:
        """Report the actual application answer and acquired media attachment."""
        return self.answered and self.media is not None

    def capture_pickup_recovery(self) -> RetainedPickupApplication:
        """Bind rollback to the media and playback from this parking admission."""
        receipt, media = self.commit_receipt, self.media
        if receipt is None or media is None:
            raise ParkingError("The parked application has no committed media")
        return RetainedPickupApplication(
            receipt, self.display_name, lambda: not media.closed.is_set(), self.resume
        )

    def authorizes_browser_answer(
        self, session: CallSession | None, endpoint_id: str
    ) -> bool:
        """Delegate answer authority to the exact provisional slot claim."""
        claim = self.parked.claim
        return claim is not None and claim.authorizes_browser_answer(session, endpoint_id)

    async def retire_for_route(self, *, pending_browser: bool = False) -> None:
        """Retire the attachment only after its reservation permits departure."""
        if not self.parked.retained_for_pickup(pending_browser):
            await LocalCallApplication.retire_for_route(self, pending_browser=pending_browser)

    def cancel_deadline(self) -> None:
        """Withdraw the exact reservation through its owner."""
        self.lot.release(self.parked)

    async def close(self, reason: str) -> None:
        """Drain policy resources, including incomplete host composition."""
        if self.policy is None:
            self.cancel_deadline()
        else:
            await self.policy.close()

    async def stop_music(self) -> None:
        """Drain this policy's playback without replacing its physical source."""
        if self.policy is not None:
            await self.policy.call.stop_hold_music()

    def start_music(self) -> None:
        """Delegate optional content to the composed parking policy."""
        if self.policy is not None:
            self.policy.start_music()

    async def run(self) -> None:
        """Run the policy accepted with this exact application attachment."""
        if self.policy is None:
            raise RuntimeError("The parking policy was not composed")
        await self.policy.run()

    async def resume(self) -> None:
        """Resume content only through this retained application capability."""
        if self.policy is None:
            raise RuntimeError("The parking policy was not composed")
        await self.policy.resume()

    async def return_call(self, claim: PickupClaim) -> None:
        """Pass the timer's restricted return capability to application policy."""
        if self.policy is None:
            raise RuntimeError("The parking policy was not composed")
        route = require_runtime_data(self.hass).parking_route
        if route is None or self.commit_receipt is None:
            raise ParkingError("Call forwarding is unavailable")
        await self.policy.return_call(ParkingReturn(claim, self.commit_receipt, route))


def _attach(
    hass: HomeAssistant,
    session: CallSession,
    parked: ParkedCall,
    settings: ParkingSettings,
    lot: ParkingLot,
    binding: ApplicationBinding | None,
    request: ApplicationRequest | None,
    local_ip: str,
) -> ParkingCall:
    if binding is not None:
        application = binding.attach(
            ParkingCall, _parking_contact(parked.slot),
            lot=lot, parked=parked, settings=settings,
        )
    else:
        if request is None:
            raise RuntimeError("Parking requires its prepared media attachment")
        application = attach_local_application(
            ParkingCall, hass, session, request.source,
            _parking_contact(parked.slot), local_ip,
            previous=request.previous, local_source=request.participant,
            lot=lot, parked=parked, settings=settings,
            source_driver=request.source_driver,
            membership_change=request.membership_change,
        )
    from ..services.parking_services import ParkingServices

    bind_application_policy(
        application,
        lambda call: Parking(call, ParkingServices(application.hass, application.lot,
            application.parked, application.settings, application.return_call), settings),
        events=(CallActivityKind.PARKED,),
    )
    return application


async def park_call(
    hass: HomeAssistant, session: CallSession, parker: str, slot: str = ""
) -> ParkingCall:
    """Resolve the HA participant and supply its existing membership preparer."""
    registry = require_runtime_data(hass).sip
    if registry is None or registry.get_session(
        session.call_id, generation=session.generation
    ) is not session:
        raise ParkingError("Select an established conversation to park")
    control = session.control

    def configuration() -> ParkConfiguration[ParkingCall, ApplicationBinding]:
        lot = get_parking_lot(hass)
        settings = _settings(hass)

        def attach(
            parked: ParkedCall, _selection: DestinationSelection | None,
            binding: ApplicationBinding | None,
        ) -> ParkingCall:
            return _attach(hass, session, parked, settings, lot, binding, None, "")

        return ParkConfiguration(lot, attach, settings.return_destination)

    async def prepare() -> ApplicationHandoff:
        try:
            return await prepare_application_handoff(
                hass, control, parker, wire_id=session.call_id
            )
        except ParticipantUnavailable as error:
            raise ParkingError(str(error)) from error

    return await park_participant(session, configuration, prepare, slot=slot)


async def enter_parking_application(
    hass: HomeAssistant, request: ApplicationRequest[object, object, LocalCallApplication], local_ip: str
) -> ApplicationResult:
    """Compose the Plan's admitted deposit with the common parking commit."""
    session = request.session
    if session is None:
        return ApplicationResult.refused(TerminalReason.UNAVAILABLE, "parking_unavailable")
    destination = request.decision.parking
    if destination is None or destination.mode is not ParkingMode.DEPOSIT:
        return ApplicationResult.refused(
            TerminalReason.INVALID_INPUT, "parking_deposit_required"
        )
    try:
        lot = get_parking_lot(hass)
        settings = _settings(hass)

        def attach(
            parked: ParkedCall, _selection: DestinationSelection | None,
            binding: ApplicationBinding | None,
        ) -> ParkingCall:
            return _attach(
                hass, session, parked, settings, lot, binding, request, local_ip
            )

        application = commit_parking(
            session,
            ParkConfiguration(
                lot, attach, settings.return_destination, previous=request.previous
            ),
            slot=destination.slot, parker=request.receiver_endpoint_id,
            selection=request.selection,
        )
    except ParkingConfigurationError:
        return ApplicationResult.refused(TerminalReason.APPLICATION_FAILED, "parking_failed")
    except ParkingError:
        return ApplicationResult.refused(TerminalReason.BUSY, "parking_unavailable")
    if request.already_answered:
        await application.answer()
    return (
        ApplicationResult.accepted(application) if application.answered
        else ApplicationResult.deferred(application)
    )


@dataclass(frozen=True, slots=True)
class ParkingReturnRoute:
    """Translate the common return request to the existing Plan admission."""

    admission: ForwardAdmission
    resolve_account: Callable[[str], PhoneEndpoint | None]

    async def __call__(self, request: ParkReturnRequest) -> ParkReturnRouteReceipt | None:
        """Return only the exact task and route still owned by this acceptance."""
        from ...pbx.dial.forward_plan import ForwardRequest

        session = request.session
        if (
            not self.admission.owns(session)
        ):
            raise ParkingError("The parking routing runtime changed")
        target = self.resolve_account(
            request.selection.destination
        )
        admitted = await self.admission.admit(ForwardRequest(
            call_id=session.call_id,
            selection=request.selection,
            on_failure="terminate",
            expected_state="",
            expected_sequence=0,
            initial_selection=False,
            trunk_id="",
            precondition=None,
            source_authority=request,
            control_endpoint_id="",
            resolved_decision=None,
            ring_timeout=request.timeout if request.timeout is not None else 0,
            queue_offer=None,
        ))
        # Admission captured these identities before yielding to the caller.
        # A completed worker can disappear from its task label without losing
        # the accepted receipt, and a successor can never supply that identity.
        operation = admitted.operation
        if operation is None or operation.control is not request.application.control:
            return None
        return ParkReturnRouteReceipt(
            admitted.session, operation, admitted.task,
            target.endpoint_id if target is not None else "",
        )
