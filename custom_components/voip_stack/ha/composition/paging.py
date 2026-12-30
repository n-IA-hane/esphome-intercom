# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Enter live paging from an admitted Plan request and a verified caller."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.exceptions import ServiceValidationError

from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.errors import PlanAdmissionError
from .local_application import attach_local_application
from ..media.local_application import LocalCallApplication
from ...pbx.call.causes import TerminalReason
from ...pbx.plan.durations import validate_duration
from ..runtime.entry import call_runtime_artifacts as call_registry, require_runtime_data
from ..configuration.paging_config import paging_group_configs
from .paging_runtime import PagingJob, paging_runtime


@dataclass(slots=True)
class PagingCall(LocalCallApplication):
    owner = "paging"
    job: PagingJob | None = None

    async def reenter_route(self, decision, invite, local_ip):
        from ...pbx.plan.routing import RouteAction
        if decision.action is RouteAction.PAGING:
            raise RuntimeError("A call cannot re-enter the same paging application")
        return None

    async def close(self, reason):
        if self.job is not None:
            await self.job.close_from_session(reason)


def verified_paging_source(hass, invite, *, session=None, local_source=None, source_driver=None):
    """Authorize a verified internal caller, never its untrusted display name."""
    if (getattr(invite, "received_via_trunk", False)
            or (session is not None and (session.routing_origin.inbound_trunk_id
                or session.routing_origin.ingress == "trunk"))):
        return None
    endpoints = require_runtime_data(hass).endpoints
    if source_driver is not None:
        source_driver.require_current()
        if session is None or source_driver.session is not session:
            return None
        return endpoints.get(source_driver.endpoint_id)
    identity = str(getattr(invite, "identified_source_endpoint_id", "") or "")
    if identity:
        return endpoints.get(identity)
    if session is not None and local_source is not None:
        registry = call_registry(hass)
        token = getattr(local_source, "token", None)
        if (token is not None and token.call_id == session.call_id and token.generation == session.generation
                and session.live and registry.resource_for(session.call_id, "browser_source") is local_source):
            return endpoints.get(local_source.call.caller_endpoint_id)
    return None


async def enter_paging_application(hass, request, local_ip):
    """Apply paging policy to one already admitted source participation."""
    from ...pbx.plan.plan import ApplicationResult

    session, decision, previous = request.session, request.decision, request.previous
    if decision.entry is None:
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    if verified_paging_source(hass, request.source, session=session,
            local_source=request.participant, source_driver=request.source_driver) is None:
        return ApplicationResult.refused(TerminalReason.FORBIDDEN)
    manager = paging_runtime(hass)
    identity = decision.entry.service_identity(DirectoryService.PAGING)
    config = paging_group_configs(manager.entry).get(identity)
    if config is None or not config.get("enabled", True):
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    if previous is not None:
        application = await previous.reenter_route(decision, request.source, local_ip)
        if application is not None:
            await previous.retire_for_route()
            return ApplicationResult.accepted(application)
    application = start_paging_application(hass, session, request.source, decision.entry,
        local_ip, already_answered=request.already_answered, previous=previous, local_source=request.participant,
        source_driver=request.source_driver, membership_change=request.membership_change)
    if request.already_answered:
        await application.answer()
    if previous is not None:
        await previous.retire_for_route()
    return (ApplicationResult.accepted(application) if application.answered
        else ApplicationResult.deferred(application))


def start_paging_application(hass, session, invite, contact, local_ip, *, already_answered=False,
                             previous=None, local_source=None, source_driver=None, membership_change=None):
    """Use the same live source for direct and forwarded paging calls."""
    registry = call_registry(hass)
    local_source = local_source or (previous.local_source if previous is not None else None)
    if verified_paging_source(hass, invite, session=session, local_source=local_source,
            source_driver=source_driver) is None:
        raise ServiceValidationError("Live paging requires a verified internal caller")
    manager = paging_runtime(hass)
    identity = contact.service_identity(DirectoryService.PAGING)
    config = paging_group_configs(manager.entry).get(identity)
    if config is None or not config.get("enabled", True):
        raise ServiceValidationError("The paging group is not available")
    if config.get("two_way") is True:
        if local_source is not None:
            if local_source.validate() is not session:
                raise PlanAdmissionError(TerminalReason.FORBIDDEN, "Two-way paging requires the current browser caller")
        elif not getattr(invite, "authenticated_username", ""):
            raise PlanAdmissionError(TerminalReason.FORBIDDEN, "Two-way paging requires an authenticated caller")
        if invite.local_audio_direction != "sendrecv":
            raise PlanAdmissionError(TerminalReason.MEDIA_INCOMPATIBLE, "Two-way paging requires full-duplex caller audio")
    try:
        timeout = validate_duration(config.get("timeout"), "announcement_timeout")
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
    session = registry.transition(session.call_id, owner="paging", state="in_call" if already_answered else "ringing",
                                  callee=contact.display_name, route_kind="paging")
    registry.set_pending_invite(session.call_id, invite)
    application = attach_local_application(PagingCall, hass, session, invite, contact, local_ip,
                                           previous=previous, local_source=local_source,
                                           source_driver=source_driver, membership_change=membership_change)
    data = {"targets": [f"paging:{identity}"], "answer_timeout": config.get("answer_timeout"),
            "timeout": timeout, "two_way": config.get("two_way") is True}
    manager.start(data, application=application)
    return application
