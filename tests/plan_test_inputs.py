"""Shared real Plan composition for destination and authorization contracts."""

from types import SimpleNamespace

from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.composition.application_composition import compose_plan
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.origin import CallOrigin, CallPermissions
from custom_components.voip_stack.pbx.plan.targets import resolve_phone_target, phone_refusal
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.plan.plan import ApplicationResult
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime


def plan_runtime(hass, entries=(), *, endpoints=None, applications=None, blocked=False):
    """Compose the actual Call, account, driver and projection owners for Plan."""
    calls = CallRegistry(allow_dark_sessions=True)
    phones = endpoints or EndpointRegistry()
    config = initialize_duration_config({"sip_port": 5060, "rtp_port": 48000,
        "advertise_host": "192.0.2.1",
        "external_call_blocked_endpoints": ["restricted"] if blocked else []})
    runtime = VoipStackRuntime(transport_config=config, assist_config={},
        trunk_config={"trunk_enabled": True, "trunk_server": "provider.example",
            "trunk_port": 5060, "trunk_transport": "udp", "trunk_register": False},
        endpoints=phones, phones=None, sip=calls, directory=PhoneDirectory(entries))
    entry = MockConfigEntry(domain="voip_stack", data={**config,
        "parking": {**config["parking"], "access": "700", "slots": ["701", "702"]}})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    compose_call_runtime(hass, runtime)
    runtime.services.attach("trunk", SimpleNamespace(ready=True))
    resolver = EndpointRouteResolver(hass, "192.0.2.1", 5060)
    plan = compose_plan(hass, resolver, "192.0.2.1", applications=applications)
    runtime.plan = plan
    return SimpleNamespace(hass=hass, runtime=runtime, calls=calls, entry=entry,
        resolver=resolver, plan=plan,
        origin=CallOrigin("extension", "extension"), permissions=CallPermissions(("restricted",)))


def resolve_target(lab, destination, *, selection=None, call_id=""):
    """Use the production logical policy and consume its exact Plan decision."""
    entries = lab.runtime.directory.snapshot()
    decision = lab.resolver.route(destination, entries)
    target = resolve_phone_target(decision=decision,
        endpoint_registry=lab.runtime.endpoints, roster_entries=entries,
        route_resolver=lab.resolver.route, call_id=call_id)
    failure = target.failure or phone_refusal(target.endpoint, call_id)
    if failure is not None:
        return target, ApplicationResult.refused(failure.cause, failure.detail)
    return target, lab.plan.resolve(lab.origin, lab.permissions,
        selection or DestinationSelection(destination), destination,
        entries=entries, decision=target.decision)


async def close_plan(lab):
    """Drain the captured Call/services before retiring this fixture's contacts."""
    for session in tuple(lab.calls.sessions.values()):
        barrier = lab.calls.request_termination(session.call_id,
            TerminationIntent(TerminalReason.LOCAL_HANGUP))
        if barrier is not None:
            await barrier
    await lab.runtime.services.shutdown(lab.calls)
    lab.runtime.browser_documents.close()
    lab.runtime.directory.close()
    lab.runtime.endpoints.close()
