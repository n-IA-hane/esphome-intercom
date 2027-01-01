# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Assist tools bound to an existing call generation and trusted HA context."""
import asyncio
from dataclasses import replace

import probatio
from homeassistant.helpers.llm import Tool, ToolResult

from ...pbx.call.causes import TerminalReason
from ...pbx.call.route_selection import DestinationSelection
from ..configuration.assist_profiles import ACCOUNT_TOOLS, CALL_TOOLS, INTERNAL_TOOLS, RECEPTION_TOOLS
from ..configuration.destination_visibility import viewer_id
from ..configuration.entry import config_entry
from .contact_choices import (
    FIND_CONTACT_DESCRIPTION, MOBILE_PROMPT, NUMBER_TYPES, NumberQuestion, contact_choice, contact_fields,
)
from .account_commands import (
    MOBILE_DESCRIPTION, MOBILE_PARAMETERS, QUEUE_DESCRIPTION, QUEUE_TOOL_PARAMETERS,
    account_command, find_contact, internal_caller, phone_availability, receptionist_availability, receptionist_presence, shared_phone,
)


def call_for_context(hass, context):
    from .assist_application import AssistCall
    from ..runtime.entry import runtime_data
    from ..configuration.assist_profiles import profile_current

    runtime = runtime_data(hass)
    if runtime is None or runtime.sip is None or context is None:
        return None
    for session in runtime.sip.sessions.values():
        application = session.control.application
        if session.live and isinstance(application, AssistCall):
            conversation = application.conversation
            if (conversation is not None and not conversation.detached and conversation.context is context
                    and profile_current(hass, application.profile)):
                return session, application
    return None


def _pending_transfer(session):
    """The route that installed Assist may still be releasing its previous owner."""
    claim = session.artifacts.forward_claim
    if claim is None or not claim.current:
        return None
    task = session.state_runtime.task_for(session.call_id, "forward")
    return task if task is not None and not task.done() else None


class CurrentCallTool(Tool):
    """Never accept a model-provided Call-ID, user or privilege selection."""

    integration = "voip_stack"

    def __init__(self, session, application, action, *, contact_numbers=False):
        self.call_id, self.generation = session.call_id, session.generation
        self.application, self.action = application, action
        self.pending = _pending_transfer(session) if action == "resume" else None
        self.source_id = session.participants.source_endpoint_id
        self.contact_numbers = contact_numbers
        self.name = {"status": "VoipCurrentCallStatus", "transfer": "VoipTransferCurrentCall",
                     "presence": "VoipPersonPresence", "voicemail": "VoipLeaveMessage",
                     "self_dnd": "VoipSetCallerDnd", "availability": "VoipPhoneAvailability",
                     "self_queue": "VoipQueue", "self_mobile": "VoipMobileFallback",
                     "find_contact": "VoipFindContact",
                     "hangup": "VoipHangupCurrentCall", "resume": "VoipResumeCurrentCall"}[action]
        self.description = {
            "self_dnd": "Enable or disable Do Not Disturb only for the calling account, on explicit request.",
            "self_queue": QUEUE_DESCRIPTION,
            "self_mobile": MOBILE_DESCRIPTION,
            "find_contact": FIND_CONTACT_DESCRIPTION,
            "availability": "Check phone availability by name or extension. Phone status never proves physical presence.",
            "presence": "Check the assigned person's Home zone presence for one approved extension. Unknown means no reliable information. Being away does not mean the phone cannot ring.",
            "voicemail": "Connect the caller directly to a person's voicemail by name or extension without ringing. Only for leaving a message on request or after agreement. Never take the message yourself.",
            "status": "Read the state and latest transfer result of this telephone conversation.",
            "transfer": "Connect this caller to an internal phone, ring group or queue by name or extension. If unanswered, keep the caller with Assist.",
            "hangup": "End this telephone conversation when the caller asks to finish.",
            "resume": "Cancel this call's pending transfer and resume its Assist conversation.",
        }[action]
        if action == "transfer" and application.telephone_agent is None:
            self.description += (
                " An HA area rings its eligible phones together. If the result is contact_or_area, "
                "ask which one the caller wants before retrying with 'contact NAME' or 'area NAME'."
            )
        transfer = {probatio.Required("destination"): str}
        if action == "transfer" and contact_numbers:
            transfer.update(contact_fields())
            self.description += (
                " For a named contact, set number_type only if the caller specified it. "
                "On contact_number or contact_number_missing ask which of the returned choices to try. "
                "Never supply phone numbers. Ask for the full name on ambiguous_contact."
                + MOBILE_PROMPT
            )
        self.parameters = probatio.Schema({
            "transfer": transfer,
            **{name: {probatio.Required("target"): str} for name in (*ACCOUNT_TOOLS, "find_contact")},
            "self_dnd": {probatio.Required("enabled"): bool},
            "self_queue": QUEUE_TOOL_PARAMETERS,
            "self_mobile": MOBILE_PARAMETERS,
        }.get(action, {}))

    def _current(self, hass, context):
        current = call_for_context(hass, context)
        if current is None:
            return None
        session, application = current
        return session if session.call_id == self.call_id and session.generation == self.generation and application is self.application else None

    async def async_call(self, hass, tool_input, llm_context) -> ToolResult:
        return ToolResult(data=await self.invoke(hass, tool_input.tool_args, llm_context))

    async def invoke(self, hass, arguments, request):
        """Use the same call authority for HA sentences and LLM tools."""
        from ..runtime.entry import call_runtime_artifacts, require_runtime_data
        session = self._current(hass, request.context)
        if session is None:
            return {"error": "call_context_expired"}
        registry = call_runtime_artifacts(hass)
        application = self.application
        if application.profile is not None and self.action not in application.profile.tools:
            return {"error": "call_context_expired"}
        agent = application.telephone_agent
        if agent:
            if self.action in INTERNAL_TOOLS or not agent.accepts(request):
                return {"error": "call_context_expired"}
            try:
                agent.verify(hass)
            except ValueError:
                return {"error": "call_context_expired"}
            if self.action in ACCOUNT_TOOLS:
                from .transfer_policy import approved_account

                endpoint = approved_account(require_runtime_data(hass), arguments.get("target"),
                                            agent.profile.destinations, hass=hass)
                if endpoint is None:
                    return {"error": "destination_not_allowed"}
                if self.action == "presence":
                    return receptionist_presence(hass, endpoint)
                if self.action == "availability":
                    return receptionist_availability(hass, endpoint)
        elif self.action in INTERNAL_TOOLS or self.action in ACCOUNT_TOOLS:
            caller = internal_caller(hass, session, application)
            if caller is None or caller.endpoint_id != self.source_id or self.action in RECEPTION_TOOLS:
                return {"error": "call_context_expired"}
            if self.action == "find_contact":
                viewer = viewer_id(config_entry(hass), caller.endpoint_id)
                return await find_contact(hass, request, arguments.get("target"), viewer)
            if self.action in INTERNAL_TOOLS:
                return await account_command(hass, request.context, caller.ha_device_id, self.action, arguments)
            target = str(arguments.get("target") or "").strip()
            if self.action == "availability":
                return await phone_availability(hass, request, target)
            endpoint, name = await shared_phone(hass, request, target)
            if endpoint is None:
                return {"error": name}
            if self._current(hass, request.context) is None:
                return {"error": "call_context_expired"}
        if self.action == "status":
            return {"state": session.state, "transfer_result": session.metadata.get("assist_transfer_result", ""),
                    "destination": session.metadata.get("assist_transfer_destination", "")}
        if self.action == "hangup":
            from ...pbx.call.termination import TerminationIntent
            registry.request_termination(self.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP, detail='assist_hangup'), generation=self.generation)
            return {"status": "ending"}
        task = _pending_transfer(session)
        if self.action == "resume":
            if task is None or task is not self.pending:
                return {"error": "no_pending_transfer"}
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return {"status": "resumed" if session.live and application is not None
                    and session.control.application is application else "unavailable"}
        if task is not None:
            return {"error": "transfer_in_progress"}
        runtime = require_runtime_data(hass)
        area_decision = None
        selection = None
        external = None
        contact = None
        if self.action == "voicemail":
            from ..configuration.mailbox_config import resolve_mailbox_route
            from ...pbx.plan.routing import RouteAction

            destination = "voicemail+" + endpoint.username
            deposit = resolve_mailbox_route(hass, destination, runtime.directory.snapshot())
            if (not deposit or deposit.action is not RouteAction.VOICEMAIL
                    or deposit.entry.mailbox.endpoint_id != endpoint.endpoint_id):
                return {"error": "voicemail_unavailable"}
        else:
            destination = str(arguments.get("destination") or "").strip()
            if not destination or len(destination) > 128:
                return {"error": "invalid_destination"}
            from ...pbx.call.origin import CallPermissions
            from ...pbx.plan.router import resolve_ha_router
            from ...pbx.plan.routing import RouteAction, RouteReason
            from .area import resolve_area, spoken_choice
            from .spoken_target import spoken_alternative
            from .transfer_policy import approved_person, destination_key, transfer_allowed

            permissions = CallPermissions.for_session(session)
            internal = not (agent or (application.profile and application.profile.receptionist)
                            or permissions.external_participant or permissions.registration_only_caller)
            choice, destination = spoken_choice(destination) if internal else ("", destination)
            approved = agent.profile.destinations if agent else None
            entries = list(runtime.directory.snapshot()) if runtime.directory is not None else []
            route = resolve_ha_router(destination, entries, trunk_ready=False)
            if route.reason == RouteReason.ROUTE_NOT_FOUND and (name := spoken_alternative(destination)):
                destination = name
                route = resolve_ha_router(destination, entries, trunk_ready=False)
            area = None
            if internal and choice != "contact" and runtime.directory is not None and not runtime.directory.closed:
                area = resolve_area(hass, runtime, destination, entries, approved=permissions.allowed_routes)
            if choice == "area" and (not area or area.error):
                return {"error": "destination_not_allowed"}
            requested = arguments.get("number_type", "")
            position = arguments.get("mobile_position")
            if position is not None and requested != "mobile":
                return {"error": "invalid_destination"}
            if requested and requested not in NUMBER_TYPES:
                return {"error": "invalid_destination"}
            caller = internal_caller(hass, session, application) if self.contact_numbers and internal else None
            if (caller and caller.endpoint_id == self.source_id and choice != "area"
                    and permissions.allowed_routes is None):
                from ..sip.trunk_access import call_external_call_denied
                from ..sip.trunk_selection import select_call_trunk

                application.conversation.area_question = None
                trunk = select_call_trunk(hass, endpoint_id=caller.endpoint_id,
                    inherited=session.policy.outbound_trunk_id)
                contact = contact_choice(runtime.directory, entries, destination, requested,
                    mobile_position=position,
                    viewer=viewer_id(config_entry(hass), caller.endpoint_id),
                    literal=bool(area or route.entry),
                    allowed=lambda number: trunk.available and not call_external_call_denied(
                        runtime, self.call_id, caller.endpoint_id, number=number))
            if requested and contact is None:
                return {"error": "destination_not_allowed"}
            if (contact is None and choice != "area" and (internal or approved is not None) and route.reason == RouteReason.ROUTE_NOT_FOUND
                    and runtime.directory is not None):
                person_line = approved_person(hass, runtime, destination, approved)
                if person_line is not None:
                    destination = person_line.username
                    route = resolve_ha_router(destination, entries, trunk_ready=False)
                    if route.entry is None or route.entry.reference.endpoint_id != person_line.endpoint_id:
                        return {"error": "destination_not_allowed"}
            if area and area.members and not requested:
                if not choice and (route.entry is not None or contact is not None):
                    return {"error": "contact_or_area", "target": area.name}
                if not choice and route.reason != RouteReason.ROUTE_NOT_FOUND:
                    return {"error": "destination_not_allowed"}
                if len(area.members) == 1:
                    destination = area.members[0]
                    route = resolve_ha_router(destination, entries, trunk_ready=False)
                else:
                    area_decision = route = area.ring_decision(hass)
                    destination = area.name
            elif contact is not None:
                if contact.error:
                    language = (getattr(request, "language", "") or "").split("-")[0]
                    if (contact.choices or contact.mobile_count) and language in {"it", "en"}:
                        application.conversation.area_question = NumberQuestion(
                            contact.name, language, contact.choices, runtime.directory,
                            getattr(runtime.directory.contact_book, "revision", ""), contact.mobile_count)
                    return contact.feedback()
                destination = contact.destination
                if contact.kind == "extension":
                    route = resolve_ha_router(destination, entries, trunk_ready=False)
                else:
                    external = trunk
                    selection = DestinationSelection.configured(
                        destination, number_kind="mobile" if contact.kind == "mobile" else "", number_owner=contact.name)
            if approved is not None:
                # The profile controls direct account offers only. Reuse this
                # exact choice for the tool check and every PBX admission.
                if (not agent.profile.follow_account_forwarding
                        and destination_key(runtime, route.entry).startswith("phone:")):
                    selection = DestinationSelection(destination, follow_account_forwarding=False)
                    route = replace(route, selection=selection)
                if not transfer_allowed(runtime, route, approved):
                    return {"error": "destination_not_allowed"}
            target = runtime.endpoints.get(str((route.entry.metadata if route.entry else {}).get("endpoint_id") or ""))
            allowed = target is not None or route.action is RouteAction.QUEUE
            if route.action is RouteAction.GROUP and route.entry is not None and route.entry.group is not None:
                allowed = all(runtime.endpoints.resolve(member) is not None for member in route.entry.group.members)
            if external is None and (not allowed or route.action in {
                    RouteAction.REJECT, RouteAction.BUSY, RouteAction.TRUNK, RouteAction.DIRECT}):
                return {"error": "destination_not_allowed"}
        route = runtime.forwarding
        if route is None:
            return {"error": "routing_unavailable"}
        from ...pbx.call.snapshots import CallPrecondition
        from ...pbx.plan.errors import PlanAdmissionError
        if agent and (turn := application.conversation._turn) is not None:
            await application.conversation._stop_waiting(turn)
            if self._current(hass, request.context) is None:
                return {"error": "call_context_expired"}
        session.update_metadata(assist_transfer_destination=contact.name if contact else destination,
                                assist_transfer_result="pending")
        try:
            if area_decision is not None:
                from ...pbx.dial.forward_plan import ForwardRequest

                receipt = await route.admit(ForwardRequest(
                    call_id=self.call_id, selection=DestinationSelection(destination), on_failure="resume",
                    expected_state="", expected_sequence=0, initial_selection=False, trunk_id="",
                    precondition=CallPrecondition.capture(session), control_endpoint_id="",
                    resolved_decision=area_decision, ring_timeout=None, queue_offer=None,
                ))
                task = receipt.task
            elif external is not None:
                task = await route.forward(call_id=self.call_id, destination=destination, on_failure="resume",
                    precondition=CallPrecondition.capture(session), selection=selection,
                    trunk_id=external.identity, configured_number=True)
            else:
                task = await route.forward(call_id=self.call_id, destination=destination, on_failure="resume",
                                           precondition=CallPrecondition.capture(session), selection=selection)
        except PlanAdmissionError:
            if self._current(hass, request.context) is None:
                return {"error": "call_context_expired"}
            session.update_metadata(assist_transfer_result="destination_not_allowed")
            return {"error": "destination_not_allowed"}
        # A group can hand the same caller to a second offer. Only its final
        # outcome tells Assist whether to resume the conversation.
        from ...pbx.plan.outcomes import await_forward_result
        try:
            result = await await_forward_result(task)
            status = result.status if result is not None else "ended"
        except asyncio.CancelledError:
            if not (task.cancelled() and session.live and application is not None
                    and session.control.application is application
                    and not asyncio.current_task().cancelling()):
                raise
            status = "failed_resumed"
        # A late route result belongs only to the generation that invoked it.
        if (not session.live
                or registry.get_session(self.call_id, generation=self.generation) is not session):
            return {"status": "ended"}
        if status == "failed_resumed":
            session.update_metadata(assist_transfer_result="not_answered")
            return {"status": "not_answered", "resumed": True}
        session.update_metadata(assist_transfer_result=status)
        return {"status": status}


def current_call_tools(hass, context, *, telephone_only=False):
    current = call_for_context(hass, context)
    if current is None:
        return []
    profile = current[1].profile
    if bool(profile and profile.receptionist) != telephone_only:
        return []
    enabled = profile.tools if profile else CALL_TOOLS
    caller = None
    if telephone_only:
        excluded = INTERNAL_TOOLS
    else:
        # A transfer returns its own outcome to this same conversation.
        # Polling the call at greeting time can trigger a second spoken answer.
        excluded = (*RECEPTION_TOOLS, "status")
        caller = internal_caller(hass, *current)
        if not caller:
            excluded += (*INTERNAL_TOOLS, "availability", "voicemail")
    session = current[0]
    if _pending_transfer(session) is None:
        excluded += ("resume",)
    numbers = caller is not None and session.routing_permissions.allowed_routes is None
    return [CurrentCallTool(*current, action, contact_numbers=numbers) for action in CALL_TOOLS
            if action in enabled and action not in excluded]
