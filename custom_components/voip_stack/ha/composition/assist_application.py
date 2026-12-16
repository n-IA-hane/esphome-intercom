# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Attach the native Assist pipeline on the active PBX application host."""

from __future__ import annotations

from ...apps.assist import Assist
from ...pbx.application import bind_application_policy
from ...pbx.plan.roster import RosterEntry
from ...pbx.plan.plan import ApplicationResult
from ..assist.assist_application import AssistCall
from ..media.local_application import rollback_application_preparation
from ..runtime.entry import call_runtime_artifacts as call_registry
from .local_application import attach_local_application


async def enter_assist_application(hass, request, local_ip):
    """Install Assist policy through the same PCM application boundary."""
    from ..assist.assist_pipeline import AssistConversation, AssistServices, build_call_connected_intent
    from ..configuration.config import assist_config
    from ..configuration.const import CONF_ASSIST_ADVANCED_CALL_CONTEXT, CONF_ASSIST_PIPELINE
    from ...pbx.plan.pbx_routing import roster_entry_for_target
    from ..directory.entries import registered_roster_entries
    from ..configuration.store import manual_roster_entries
    from ...pbx.call.causes import TerminalReason

    registry = call_registry(hass)
    if any(session is not request.session and session.live
            and isinstance(session.control.application, AssistCall)
            for session in registry.sessions.values()):
        return ApplicationResult.refused(TerminalReason.BUSY, "assist_in_use")
    config = assist_config(hass)
    source = request.source
    entries = [*registered_roster_entries(hass), *manual_roster_entries(hass)]
    caller_entry = roster_entry_for_target(source.routing_caller, entries)
    if caller_entry is None:
        caller_entry = next((entry for entry in entries
            if source.caller and str(entry.number or "").strip() == source.caller), None)
    caller_id = source.routing_caller or source.source_host or "Unknown"
    caller = (caller_entry.name or caller_entry.id) if caller_entry else source.caller or caller_id
    destination = str(config.get("name") or "Assist").strip() or "Assist"
    contact = request.decision.entry or RosterEntry("Assist", name=destination)
    application = attach_local_application(AssistCall, hass, request.session,
        source, contact, local_ip, previous=request.previous, local_source=request.participant,
        source_driver=request.source_driver, membership_change=request.membership_change)
    try:
        await application.answer()
        application.require_current()
        prompt = build_call_connected_intent(caller=caller, caller_id=caller_id,
            caller_in_phonebook=caller_entry is not None,
            source=request.session.routing_origin.ingress or "sip",
            called_extension=request.decision.target or source.target,
            include_advanced_context=bool(config.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)))
        def policy(call):
            conversation = AssistConversation(application.media,
                str(config.get(CONF_ASSIST_PIPELINE) or "preferred"), prompt, call=call)
            application.conversation = conversation
            return Assist(call, AssistServices(conversation, call), speak_first=bool(prompt))
        bind_application_policy(application, policy)
        async def consume():
            try:
                await application.policy.run()
            finally:
                await application.conversation.stop_turn()

        application.consumer_task = application.media.start_consumer(consume,
            create_task=lambda operation: application.policy.call.spawn(operation,
                name=f"assist-consumer:{id(application):x}"))
    except BaseException:
        try:
            await application.close("startup_failed")
        finally:
            rollback_application_preparation(application)
        raise
    return ApplicationResult.accepted(application)
