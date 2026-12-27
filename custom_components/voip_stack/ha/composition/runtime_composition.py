# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Explicit construction of one HA adapter set around its Call runtime.

Reading a Call registry never installs drivers, services or projections.
Only entry setup and endpoint startup/restart call this composition boundary.
"""

from __future__ import annotations

from functools import partial

from .driver_composition import compose_leg_drivers
from ...drivers.sip.calls import remember_invite_identity
from ..sip.endpoints import inbound_signaling_endpoints
from ...drivers.sip.termination import prepare_termination
from ...drivers.sip.dialog_signaling import ensure_leg_signaling
from ...pbx.runtime.registry import CallRegistry
from ...pbx.runtime.state import RuntimePhase
from ..diagnostics.pbx_trace import CallStateTrace
from ..runtime.entry import require_runtime_data, runtime_data
from ..runtime.ports import AssistEditor
from .call_views import bind_state_publisher
from ..presentation.call_projection import project_session_termination
from ..runtime.services import RuntimeServices, ServicePhase


def compose_call_runtime(hass, runtime):
    """Bind one exact owner before it can admit calls or publish observations."""
    if require_runtime_data(hass) is not runtime:
        raise RuntimeError("Only the current entry may compose its Call runtime")
    if runtime.shutdown_task is not None and not runtime.shutdown_task.done():
        raise RuntimeError("Call runtime shutdown has not completed")
    services, calls = runtime.services, runtime.sip
    if services.phase is ServicePhase.CLOSING:
        raise RuntimeError("Call runtime shutdown has not completed")
    if services.phase is ServicePhase.CLOSED:
        if calls is not None:
            raise RuntimeError("A stopped Call runtime cannot be recomposed")
        services = runtime.services = RuntimeServices()
    if calls is None:
        if services.phase is not ServicePhase.BUILDING:
            raise RuntimeError("A new Call runtime requires unstarted services")
        calls = runtime.sip = CallRegistry()
    elif calls.phase in {RuntimePhase.STOPPING, RuntimePhase.STOPPED}:
        raise RuntimeError("A stopped Call runtime cannot be recomposed")
    publisher = services.get("state_publisher")
    if publisher is not None and publisher.registry is not calls:
        raise RuntimeError("The services belong to a different Call runtime")

    from ..assist.transfer_policy import destination_choices

    def check_assist_pipeline(pipeline_id: str, receptionist: bool) -> None:
        # A PBX runtime can serve calls without loading HA's conversation agent.
        from ..assist.receptionist import validate_pipeline

        validate_pipeline(hass, pipeline_id, receptionist)

    runtime.assist_editor = AssistEditor(check_assist_pipeline, partial(destination_choices, runtime))

    if services.get("call_digits") is None:
        from ..sip.in_dialog import CallDigits
        from ..presentation.dtmf_events import publish_dtmf_event
        services.adopt("call_digits", CallDigits(hass, calls, publish_dtmf_event))
    if not calls.has_termination_preparer:
        calls.bind_termination_preparer(lambda session, intent: prepare_termination(
            session, intent, servers=inbound_signaling_endpoints(services, runtime.trunk_configs)))
    if not calls.has_termination_observer:
        def terminal(session, intent):
            if runtime_data(hass) is runtime and runtime.sip is calls:
                from ..sip.capabilities import resume_busy_probes

                project_session_termination(hass, session, intent)
                resume_busy_probes(hass, runtime, session)
        calls.bind_termination_observer(terminal)
    calls.bind_endpoint_registry(runtime.endpoints)
    if calls.capture_source_identity is None:
        calls.capture_source_identity = (
            lambda call_id, source: remember_invite_identity(calls, call_id, source))
    if calls.leg_driver_factory is None:
        compose_leg_drivers(hass, runtime)
    if calls.media_signaling_factory is None:
        calls.media_signaling_factory = lambda client: ensure_leg_signaling(calls, client)
    if services.get("call_trace") is None:
        def publish_activity(record, message, accounts):
            if runtime_data(hass) is not runtime or runtime.sip is not calls:
                return
            from ...logbook import async_publish_pbx_activity
            from ..presentation.call_occurrence import ha_context

            async_publish_pbx_activity(hass, runtime, message, accounts,
                ha_context(calls, record.call_id, record.generation))

        def endpoint_name(identity):
            endpoint = runtime.endpoints.get(identity)
            return endpoint.name if endpoint is not None else identity

        def trunk_name(identity):
            from ..presentation.trunk_events import trunk_display_name

            return trunk_display_name(hass, identity) or identity

        from ..automation.automation_context import committed_choice
        trace = CallStateTrace(calls, publish=publish_activity,
            menu_choice=lambda record, target: committed_choice(hass, record, target),
            endpoint_name=endpoint_name, trunk_name=trunk_name)
        services.adopt("call_trace", trace, closer=trace.close)
    bind_state_publisher(hass, calls)
    from .parking import compose_parking

    compose_parking(hass, runtime)
    return calls
