# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""An automation controls one call while the PBX retains signaling and media."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from ...pbx.call.causes import TerminalReason



from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.activity import CallActivityKind
from ..automation.automation_context import current_execution
from ..configuration.duration_policy import resolve_service_timeout
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.observations import CallState

from .local_application import attach_local_application
from ..automation.automation_call import (AutomationCall, bind_automation_policy, queue_automation_request)


def attach_automation_application(hass, session, invite, contact, local_ip, *, controller="", local_source=None, previous=None, source_driver=None, membership_change=None) -> AutomationCall:
    """Attach Automation control to the shared local application media owner."""
    try:
        idle_timeout = contact.require_application_timeout()
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
    application = attach_local_application(AutomationCall, hass, session, invite, contact, local_ip,
        controller=controller, local_source=local_source, previous=previous,
        source_driver=source_driver, membership_change=membership_change)
    bind_automation_policy(application, idle_timeout)
    return application


async def take_over_ringing_phone(call: ServiceCall, call_id: str) -> AutomationCall:
    """Let a native call execution explicitly claim its unanswered SIP caller.

    An arbitrary call_id is insufficient. The execution must still refer to
    this generation and the phone must not have answered in the meantime.
    """
    from ..configuration.config import async_advertise_host
    from ...pbx.plan.roster import RosterEntry
    from ...drivers.ws.participants import DocumentRelease
    from ...pbx.bridge.participation import select_participant

    execution = current_execution.get()
    registry = call_registry(call.hass)
    if (execution is None or not execution.active
            or execution.token.call_id != registry.resolve_session_id(call_id)
            or execution.snapshot.get("automation_control") == "observed"):
        raise ServiceValidationError("The selected phone has no call handled by an automation")
    session = registry.get_session(call_id, generation=execution.token.generation)
    control = session.control if session is not None else None
    endpoint_id = session.participants.endpoint_id if session is not None else ""
    claim = registry.endpoint_claim_receipt(call_id, endpoint_id) if endpoint_id else None
    document_release = DocumentRelease.capture(claim)
    local_ip = await async_advertise_host(call.hass)
    current = registry.get_session(call_id, generation=execution.token.generation)
    if (not local_ip or session is None or current is not session or not session.live
            or session.control is not control
            or session.control.application is not None
            or session.state not in {CallState.RINGING.value, CallState.REMOTE_RINGING.value}):
        raise ServiceValidationError("The triggering call is no longer an unanswered Home Assistant phone call")
    try:
        source_driver = select_participant(session).driver
        source = await source_driver.acquire_source()
        source_driver.require_current()
    except RuntimeError as error:
        raise ServiceValidationError("The triggering caller has no media source available") from error
    if (
        registry.get_session(call_id, generation=execution.token.generation) is not session
        or not session.live
        or session.control is not control
        or session.answer_committed
        or session.state not in {CallState.RINGING.value, CallState.REMOTE_RINGING.value}
    ):
        raise ServiceValidationError("The triggering call changed while its source was prepared")
    invite = source.invite
    dial = session.artifacts.dial_attempt
    released = False
    if dial is not None and dial.accepting:
        from ..automation.route_decisions import async_release_pending_fork

        context = registry.event_context(call_id)
        plan = dial.routing_request
        released = await async_release_pending_fork(call.hass, registry, call_id, {
            "destination": session.callee,
            "expected_state": session.state,
            "expected_sequence": context.sequence if context is not None else 0,
        }, selection=plan.selection if plan is not None else None)
        if (not released or registry.get_session(call_id, generation=execution.token.generation) is not session
                or not session.live or session.control is not control or session.answer_committed):
            raise ServiceValidationError("The triggering call changed while its ringing offers were withdrawn")
        source_driver.require_current()
    revision = session.revision
    contact = RosterEntry(session.callee or invite.target, metadata={"virtual_endpoint": "automation",
        "automation_timeout": resolve_service_timeout(call.hass, "automation_timeout")})
    claimed = registry.transition(
        call_id, owner="automation", state=CallState.RINGING.value, route_kind="automation",
        expected_control=session.control, expected_revision=revision,
        expected_generation=execution.token.generation,
    )
    if claimed is None:
        raise ServiceValidationError("The call changed while automation control was being acquired")
    registry.set_pending_invite(call_id, invite)
    try:
        application = attach_automation_application(
            call.hass, session, invite, contact, local_ip, controller=execution.controller,
            source_driver=source_driver,
        )
    except BaseException:
        if registry.get_session(call_id, generation=execution.token.generation) is session:
            await registry.terminate_call_wait(call_id, intent=TerminationIntent(TerminalReason.APPLICATION_FAILED, detail='application_takeover_failed'))
        raise
    if claim is not None and application.local_source is None:
        if document_release is not None:
            document_release.release(TerminalReason.FORWARDED)
        else:
            claim.release_if_current()
    # Application control remains valid after the call leaves ringing.
    execution.ringing_guard = None
    if not released:
        session.record_activity(CallActivityKind.FORWARDING, destination=session.callee, source='automation')
    return application


async def enter_automation_application(hass, request, local_ip):
    """Install the same automation application for every admitted source."""
    from ...pbx.plan.plan import ApplicationResult

    registry = call_registry(hass)
    session, decision = request.session, request.decision
    if decision.entry is None:
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    previous = request.previous
    application = (await previous.reenter_route(decision, request.source, local_ip)
        if previous is not None else None)
    if application is None:
        application = attach_automation_application(hass, session, request.source,
            decision.entry, local_ip, local_source=request.participant, previous=previous,
            source_driver=request.source_driver, membership_change=request.membership_change)
        if previous is not None:
            await previous.retire_for_route()
    if request.already_answered:
        await application.answer()
    application.commit_receipt.require_current()
    claimed = registry.transition(session.call_id, owner="automation",
        state=CallState.IN_CALL.value if request.already_answered else CallState.RINGING.value,
        callee=decision.entry.display_name, route_kind="automation",
        expected_control=application.commit_receipt.control, expected_revision=session.revision)
    if claimed is None:
        return ApplicationResult.refused(TerminalReason.CANCELLED, "application_owner_changed")
    queue_automation_request(application, selection=request.selection)
    return (ApplicationResult.accepted(application) if application.answered
        else ApplicationResult.deferred(application))


if TYPE_CHECKING:
    from ..runtime.entry import VoipStackRuntime
    from .routing.endpoint_routing import EndpointRouteResolver
    from .routing.endpoint_dialing import EndpointDialer


@dataclass(frozen=True, slots=True)
class AutomationRouting:
    """Bind service actions to the configured endpoint's Plan and SIP dialer."""

    runtime: VoipStackRuntime
    resolver: EndpointRouteResolver
    dialer: EndpointDialer

    def require_current(self, hass) -> VoipStackRuntime:
        from ..runtime.entry import require_runtime_data

        if require_runtime_data(hass) is not self.runtime or self.runtime.automation_commands is not self:
            raise ServiceValidationError("Automation call routing changed before admission")
        return self.runtime

    async def take_over(self, call: ServiceCall, call_id: str) -> AutomationCall:
        self.require_current(call.hass)
        return await take_over_ringing_phone(call, call_id)

    async def originate(self, call: ServiceCall) -> dict:
        from .automation_dial import async_originate_application_call

        self.require_current(call.hass)
        return await async_originate_application_call(call, routes=self)

    def decide(self, call_id, destination, entries, *, trunk_id):
        self.require_current(self.resolver.hass)
        return self.resolver.for_call(call_id, trunk_id=trunk_id).route(destination, entries)
