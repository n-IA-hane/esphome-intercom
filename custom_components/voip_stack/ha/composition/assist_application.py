# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Attach the native Assist pipeline on the active PBX application host."""

from __future__ import annotations

from dataclasses import replace

from ...apps.assist import Assist
from ...pbx.application import bind_application_policy
from ...pbx.call.causes import TerminalReason
from ...pbx.call.operations import OperationRevoked
from ...pbx.call.origin import CallPermissions
from ...pbx.call.session import SessionHandoff
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.plan.roster import RosterEntry
from ...pbx.plan.plan import ApplicationResult
from ..assist.assist_application import AssistCall
from ..configuration.assist_profiles import ASSIST_LIMIT, DEFAULT_ASSIST_LIMIT, call_limit, profile_for_entry
from ..configuration.entry import config_entry
from ..media.local_application import rollback_application_preparation
from ..runtime.entry import call_runtime_artifacts as call_registry, require_runtime_data
from .local_application import attach_local_application


def _admit_assist(hass, request):
    """Keep local Assist internal and reserve capacity only for receptionists."""
    from ..assist.receptionist import telephone_agent

    session = request.session
    try:
        profile = profile_for_entry(hass, request.decision.entry)
        if profile.receptionist:
            entry = config_entry(hass)
            limit = call_limit(entry.data.get(ASSIST_LIMIT, DEFAULT_ASSIST_LIMIT) if entry else DEFAULT_ASSIST_LIMIT)
    except ValueError as error:
        raise PlanAdmissionError(TerminalReason.UNAVAILABLE, "Assistant unavailable", code="assist_unavailable") from error
    if session is None:
        raise PlanAdmissionError(TerminalReason.UNAVAILABLE, "Assist needs an active call")
    origin = session.routing_origin
    external = (CallPermissions.for_session(session).external_participant
                or origin.ingress != "extension" or origin.inbound_trunk_id
                or getattr(request.source, "received_via_trunk", False) or getattr(request.source, "trunk_id", ""))
    if external and not (profile.receptionist and profile.external):
        raise PlanAdmissionError(TerminalReason.FORBIDDEN, "This assistant is internal only", code="assist_internal_only")
    if not profile.receptionist:
        return profile, None
    total = same = 0
    for other in call_registry(hass).sessions.values():
        if other is session or not other.live:
            continue
        app = other.control.application
        if not isinstance(app, AssistCall) or not app.profile or not app.profile.receptionist:
            continue
        total += 1
        same += app.profile.identity == profile.identity
        if total >= limit or same >= profile.limit:
            raise PlanAdmissionError(TerminalReason.BUSY, "Assistant is busy", code="assist_in_use")
    try:
        return profile, telephone_agent(hass, profile)
    except ValueError as error:
        raise PlanAdmissionError(TerminalReason.FORBIDDEN, "Telephone-only agent unavailable",
                                 code="assist_receptionist_pipeline") from error


async def prepare_assist_application(hass, request):
    """Reject before an admitted forward can take over a previous application."""
    _admit_assist(hass, request)


def _call_path(hass, request, profile):
    """Project committed events, never SIP URIs, PINs, dialled mobiles or internal IDs."""
    from ...pbx.call.activity import CallActivityKind

    session = request.session
    runtime = require_runtime_data(hass)
    path, groups = [], {}

    def add(kind, label="", reason=""):
        row = {"via": kind}
        if label and not any(ch in label for ch in "@:*/#") and not any(ch.isdigit() for ch in label):
            row["name"] = " ".join(label.split())[:80]
        if reason:
            row["result"] = reason
        if not path or path[-1] != row:
            path.append(row)
        return path[-1]

    def queue_exit(event):
        if event is not None and event.queue_exit_reason:
            queue = runtime.queues.resolve(event.queue_id) if runtime.queues is not None else None
            add("queue", queue.name if queue else "", event.queue_exit_reason)

    def phone_label(label):
        if profile.receptionist:
            # Keep the telephone-only agent inside the configured list.
            from ..assist.transfer_policy import approved_account
            if approved_account(runtime, label, profile.destinations, hass=hass) is None:
                return ""
        return label

    # One journal tells the steps in the order the caller went through them.
    for event in session.call_activities:
        queue_exit(event)
        if event.kind == CallActivityKind.AUTOMATION_REQUESTED:
            add("automation", event.destination if not profile.receptionist else "")
        elif event.kind == CallActivityKind.TRANSFERRED:
            add("transfer")
        elif event.kind == CallActivityKind.ACCOUNT_OFFERED and event.destination:
            if event.destination not in groups:
                groups[event.destination] = add("ring_group", event.destination)
        elif event.kind == CallActivityKind.ATTEMPT_FAILED and event.source == "ring_group":
            row = groups.pop(event.destination, None) or add("ring_group", event.destination)
            row["result"] = event.cause.value
        elif event.kind == CallActivityKind.ATTEMPT_FAILED:
            add("phone", phone_label(event.destination), event.cause.value)
    if request.membership_change is not None:
        add("transfer")
    if request.selection is not None and request.selection.from_keypad:
        add("keypad")
    queue_exit(request.selection)
    if not path and (request.previous is not None or session.event_context.route_hops):
        add("forward")
    return path[-8:]


def _internal_opening(hass, session, profile):
    """Describe the admitted account, never a caller's self-reported SIP display name."""
    from ..assist.assist_pipeline import build_call_connected_intent

    runtime = require_runtime_data(hass)
    origin = session.routing_origin
    account = runtime.endpoints.get(session.participants.source_endpoint_id)
    principal = origin.original_caller_account_username
    name = number = ""
    listed = False
    if (account is not None and not session.routing_permissions.registration_only_caller
            and (origin.origin == "ha" or (origin.origin == "extension" and principal
                 and principal.casefold() == account.username.casefold()))):
        name = account.name
        number = account.extension or (account.username if account.username.isdigit() else "")
        row = runtime.directory.get(account.endpoint_id) if runtime.directory is not None else None
        listed = bool(row and row.enabled)
    return build_call_connected_intent(caller=name, caller_id=number, caller_in_phonebook=listed,
        source=origin.origin or origin.ingress, called_extension=profile.extension, include_advanced_context=True)


async def enter_assist_application(hass, request, local_ip):
    """Install Assist policy through the same PCM application boundary."""
    from ..assist.assist_pipeline import AssistConversation, AssistServices, build_call_connected_intent
    from ...pbx.plan.pbx_routing import roster_entry_for_target
    from ..directory.entries import registered_roster_entries
    from ..configuration.store import manual_roster_entries

    try:
        profile, agent = _admit_assist(hass, request)
    except PlanAdmissionError as error:
        return ApplicationResult.refused(error.cause, error.code)
    session, source = request.session, request.source
    prompt = ""
    if profile.advanced and not profile.receptionist:
        prompt = _internal_opening(hass, session, profile)
    elif profile.advanced:
        entries = [*registered_roster_entries(hass), *manual_roster_entries(hass)]
        caller_entry = roster_entry_for_target(source.routing_caller, entries)
        if caller_entry is None:
            caller_entry = next((entry for entry in entries
                if source.caller and str(entry.number or "").strip() == source.caller), None)
        caller_id = source.routing_caller or source.source_host or "Unknown"
        caller = (caller_entry.name or caller_entry.id) if caller_entry else source.caller or caller_id
        prompt = build_call_connected_intent(caller=caller, caller_id=caller_id,
            caller_in_phonebook=caller_entry is not None, source=session.routing_origin.ingress or "sip",
            called_extension=request.decision.target or source.target, include_advanced_context=True)
    if prompt and (path := _call_path(hass, request, profile)):
        import json
        prompt += f"call_path: {json.dumps(path, ensure_ascii=False)}\n"
    contact = request.decision.entry or RosterEntry("Assist", name=profile.name)
    application = attach_local_application(AssistCall, hass, session,
        source, contact, local_ip, previous=request.previous, local_source=request.participant,
        source_driver=request.source_driver, membership_change=request.membership_change,
        profile=profile, telephone_agent=agent)
    try:
        await application.answer()
        application.require_current()
        if agent is not None:
            agent.verify(hass)

        def policy(call):
            conversation = AssistConversation(application.media, profile.pipeline, prompt,
                                              call=call, telephone_agent=agent)
            application.conversation = conversation
            return Assist(call, AssistServices(conversation, call), speak_first=bool(prompt or profile.greeting))
        bind_application_policy(application, policy)

        async def consume():
            try:
                await application.policy.run()
            finally:
                await application.conversation.stop_turn()

        # An answered application can lend Assist its PCM attachment without
        # another SIP answer. Publish the new destination and permissions only
        # if its consumer can start, keeping the previous host for rollback.
        registry = session.state_runtime
        with SessionHandoff(registry, session):
            if agent is not None:
                routes = profile.destinations if "transfer" in profile.tools else frozenset()
                if "voicemail" in profile.tools:
                    routes = routes.union("voicemail:" + key.removeprefix("phone:")
                                          for key in profile.destinations if key.startswith("phone:"))
                session.set_routing(permissions=replace(CallPermissions.for_session(session), allowed_routes=routes))
            if request.previous is not None and registry.transition(
                session.call_id, owner=application.owner, route_kind=application.owner,
                callee=application.connected_party, expected_control=application.commit_receipt.control,
                expected_revision=session.revision,
            ) is None:
                raise OperationRevoked("The call changed before Assist could take control")
            application.consumer_task = application.media.start_consumer(consume,
                create_task=lambda operation: application.policy.call.spawn(operation,
                    name=f"assist-consumer:{id(application):x}"))
    except BaseException:
        try:
            await application.close("startup_failed")
        finally:
            rollback_application_preparation(application)
        raise
    if request.previous is not None:
        await request.previous.retire_for_route()
    return ApplicationResult.accepted(application)
