# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant composition of the PBX's registered applications.

Only this composition module imports concrete application implementations.
Neither the Plan nor a transport dispatcher selects a factory by feature name.
"""

from __future__ import annotations


from functools import partial
from dataclasses import replace


from .assist_application import enter_assist_application, prepare_assist_application
from ..assist.transfer_policy import require_allowed_route
from .media_application import enter_media_application
from .conference import enter_conference_application
from .automation_application import enter_automation_application
from .parking import enter_parking_application
from .paging import enter_paging_application
from .queue.queue_application import enter_queue_application
from .queue.queue_agent import enter_queue_agent_application
from .direct_number import enter_direct_number_application
from .voicemail import enter_voicemail_application, prepare_voicemail_application
from ...pbx.plan.plan import ApplicationDisposition, ApplicationRegistry, Plan
from ...pbx.plan.routing import RouteAction, admit_selection
from ..runtime.entry import require_runtime_data
from ..sip.trunk_access import external_number, is_any_trunk_uri
from ...pbx.plan.trunk_policy import external_call_denied
from .queue.queue_services import prepare_queue_admission


def compose_plan(hass, resolver, local_ip, *, applications=None, dial=None, ring_members=None):
    """Inject runtime services once; application startup remains transport-free."""
    runtime = require_runtime_data(hass)
    is_external_uri = partial(is_any_trunk_uri, runtime)

    async def start_conference(request):
        result = await enter_conference_application(hass, request, local_ip)
        if result.disposition is ApplicationDisposition.ACCEPTED and ring_members is not None:
            request.session.create_task(ring_members(request.decision.entry,
                owner_call_id=request.session.call_id), name="conference_ringing")
        return result

    entries = {
        "assist": partial(enter_assist_application, hass, local_ip=local_ip),
        "media": partial(enter_media_application, hass, local_ip=local_ip),
        "conference": start_conference,
        "automation": partial(enter_automation_application, hass, local_ip=local_ip),
        "parking": partial(enter_parking_application, hass, local_ip=local_ip),
        "paging": partial(enter_paging_application, hass, local_ip=local_ip),
        "queue": partial(enter_queue_application, hass, local_ip=local_ip),
        "queue_agent": partial(enter_queue_agent_application, hass, local_ip=local_ip),
        "direct_number": partial(enter_direct_number_application, hass, local_ip=local_ip),
        "voicemail": partial(enter_voicemail_application, hass, local_ip=local_ip),
        **(applications or {}),
    }

    def admit(decision, origin, permissions, selection):
        # A transport address is decoded at composition, before any Dial or
        # application receives the admitted step. The PBX never treats a
        # malformed destination as an executable opaque command.
        if decision.sip_uri:
            from ...core.sip import parse_sip_uri, SipError
            from ...pbx.plan.errors import PlanAdmissionError
            from ...pbx.call.causes import TerminalReason
            try:
                parse_sip_uri(decision.sip_uri)
            except (SipError, ValueError, TypeError) as error:
                raise PlanAdmissionError(TerminalReason.INVALID_INPUT,
                    "The SIP destination is malformed", code="destination_uri_invalid") from error
        decision = admit_selection(selection, decision, is_external_uri=is_external_uri)
        require_allowed_route(runtime, decision, permissions)
        if external_call_denied(runtime.transport_config, permissions=permissions, number=external_number(decision)) and (
                decision.action is RouteAction.TRUNK or is_external_uri(decision.sip_uri)):
            from ...pbx.plan.errors import PlanAdmissionError
            from ...pbx.call.causes import TerminalReason
            raise PlanAdmissionError(TerminalReason.FORBIDDEN,
                "External calls are disabled for this phone", code="external_calls_disabled")
        return decision

    def bind_participant(request):
        if request.source_driver is None:
            from ..runtime.participants import application_driver
            driver = application_driver(hass, request.session, request.source,
                local_source=request.participant,
                source_client=getattr(request.previous, "source_client", None))
            request = replace(request, source_driver=driver)
        request.source_driver.require_current()
        return request

    return Plan(resolve=resolver.route, admit=admit, dial=dial,
        applications=ApplicationRegistry(entries, bind_source=bind_participant,
            admissions={"queue": partial(prepare_queue_admission, hass)},
            preflights={"voicemail": partial(prepare_voicemail_application, hass),
                        "assist": partial(prepare_assist_application, hass)}))
