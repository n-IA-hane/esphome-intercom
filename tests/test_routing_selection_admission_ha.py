"""Destination admission is shared by initial selection, redirects and REFER."""

from custom_components.voip_stack.ha.directory.directory_runtime import routing_snapshot
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.sip.trunk_access import admit_selection

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.sip.transfer import async_transfer_target
from custom_components.voip_stack.core.sip_transfer import SipReferTarget
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
from custom_components.voip_stack.ha.composition.routing.local_redirect import LocalAccountRedirect
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
from custom_components.voip_stack.drivers.sip.sip_registration_policy import LOCAL_REDIRECT_MAX_HOPS

from .test_call_forwarder_behavior import _runtime

pytestmark = pytest.mark.ha


def test_admitted_plan_classifies_routes_against_its_own_entry_after_reload():
    from custom_components.voip_stack.ha.composition.application_composition import compose_plan
    from custom_components.voip_stack.pbx.call.origin import CallOrigin, CallPermissions

    configured = _runtime()
    entry = configured.hass.config_entries.async_entries("voip_stack")[0]
    entry.runtime_data.trunk_config = {"trunk_server": "192.0.2.37"}
    plan = compose_plan(configured.hass, configured.route_resolver, configured.local_ip)
    destination = "111"
    decision = RouteDecision(RouteAction.FORWARD, target=destination, sip_uri="sip:111@192.0.2.37")
    selection = DestinationSelection.collected(destination)
    replacement = _runtime()
    entry.runtime_data = require_runtime_data(replacement.hass)

    with pytest.raises(PlanAdmissionError) as rejected:
        plan.resolve(CallOrigin(), CallPermissions(), selection, destination, decision=decision)
    assert rejected.value.code == "collected_external_destination_denied"


@pytest.mark.parametrize("derive", [lambda value: value,
                                    lambda value: value.redirected("12025550123")])
def test_local_selection_and_remote_redirect_reject_provider_before_mutation(derive):
    runtime = _runtime()
    selected = derive(DestinationSelection.collected("111"))
    call = runtime.hass.config_entries.async_entries("voip_stack")[0].runtime_data.sip.upsert(
        "incoming", state="in_call", owner="automation", origin="trunk", inbound_trunk_id="provider")
    before = (call.token, call.revision, dict(call.metadata))
    with pytest.raises(PlanAdmissionError) as error:
        admit_selection(runtime.hass, selected, RouteDecision(RouteAction.TRUNK, target="12025550123"))
    assert error.value.code == "collected_external_destination_denied"
    assert error.value.cause is TerminalReason.FORBIDDEN
    assert (call.token, call.revision, dict(call.metadata)) == before


@pytest.mark.parametrize("selected", [
    DestinationSelection.collected("12025550123", allow_external_numbers=True),
    DestinationSelection.configured("12025550123"),
])
def test_permitted_selection_does_not_promote_origin_or_drop_account_restriction(selected):
    runtime = _runtime()
    registry = require_runtime_data(runtime.hass).sip
    call = registry.upsert("incoming", state="in_call", owner="automation",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    before = (call.routing_origin, call.routing_permissions, dict(call.metadata))
    admitted = admit_selection(runtime.hass, selected, RouteDecision(RouteAction.TRUNK, target="12025550123"))
    assert admitted.selection is selected
    assert (call.routing_origin, call.routing_permissions, dict(call.metadata)) == before
    assert call.routing_permissions.denied(("restricted",)) == "restricted"


async def test_refer_uses_the_retained_leg_selection_and_rejects_external_target(monkeypatch):
    from custom_components.voip_stack.ha.composition.routing import call_forwarder
    from tests.support.reference_driver import PortDriver

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    runtime.transport_config["sip_port"] = 5060
    runtime.directory = PhoneDirectory()
    registry = runtime.sip
    call = registry.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider")
    selected = DestinationSelection.collected("111")
    for identity, role in (("caller-wire", "caller"), ("callee-wire", "callee")):
        registry.add_leg("C1", identity, kind=LegKind.SIP, role=role, state="in_call",
            selection=selected if role == "callee" else None)
        leg = call.legs[identity]
        driver = leg.bind_driver(PortDriver(registry, call, leg))
        registry.attach_leg_media(call.call_id, identity, "audio", driver.port)
    from custom_components.voip_stack.ha.composition.transfer import BlindTransferRoute
    registry.activate()
    runtime.forwarding = call_forwarder.bind_forward_admission(forward, registry)
    runtime.blind_transfer_route = BlindTransferRoute(runtime.forwarding)
    forward.route_resolver.route.return_value = RouteDecision(RouteAction.TRUNK, target="12025550123")
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_registered_roster_entries", lambda _: [])
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_: [])
    before = (call.token, call.revision, dict(call.metadata), tuple(call.legs))
    try:
        result = await async_transfer_target(runtime, "callee-wire",
            SipReferTarget("sip:12025550123@provider.example"), directory_reader=routing_snapshot)
        assert not result.accepted and result.status == 403
        assert result.state == "collected_external_destination_denied"
        assert (call.token, call.revision, dict(call.metadata), tuple(call.legs)) == before
        assert call.legs["callee-wire"].selection is selected
        assert all(not leg.driver.port.closed for leg in call.legs.values())
        assert not call.artifacts.forward_claim and not call.tasks
    finally:
        await registry.request_termination(call.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


@pytest.mark.parametrize("restricted_redirect", [False, True])
async def test_real_redirect_admission_uses_leg_selection_before_retiring_the_original_offer(monkeypatch, restricted_redirect):
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    runtime.directory = PhoneDirectory()
    runtime.transport_config.update(sip_port=5060, **{LOCAL_REDIRECT_MAX_HOPS: 5})
    runtime.endpoints.register(PhoneEndpoint(endpoint_id="local-phone", name="Local phone",
                                           kind=EndpointKind.SIP_ACCOUNT))
    registry = runtime.sip
    call = registry.upsert("C1", state="ringing", owner="bridge",
        origin="trunk", inbound_trunk_id="provider")
    selected = DestinationSelection.collected("111", allow_external_numbers=restricted_redirect)
    if restricted_redirect:
        runtime.transport_config["external_call_blocked_endpoints"] = ["local-phone"]
        runtime.transport_config["external_call_allowed_numbers"] = {"local-phone": ["12025550129"]}
    original = SimpleNamespace(endpoint_id="local-phone", trunk_id="", redirect_path=(),
        selection=selected, client=SimpleNamespace(
            last_redirect_contacts=("<sip:12025550123@provider.example>",)))
    close = AsyncMock(side_effect=AssertionError("Rejected redirect must preserve the ringing offer"))
    route_future = asyncio.get_running_loop().create_future()
    redirect = LocalAccountRedirect(forward.hass, runtime.transport_config, "127.0.0.1",
        call, registry, runtime.endpoints, None, SimpleNamespace(call_id=call.call_id), [], [], "", route_future,
        [original], [], lambda _legs: None, None, 5, on_leg_close=close)
    monkeypatch.setattr(EndpointRouteResolver, "route", lambda *_args:
                        RouteDecision(RouteAction.TRUNK, target="12025550123"))
    before = (call.token, call.revision, dict(call.metadata), tuple(call.legs))
    try:
        outcome = await redirect.follow(original, AsyncMock())
        assert outcome.status == 403
        assert outcome.reason == ("external_calls_disabled" if restricted_redirect else "collected_external_destination_denied")
        assert outcome.terminal_reason is TerminalReason.FORBIDDEN
        assert original.selection is selected
        close.assert_not_awaited()
        assert not route_future.done()
        assert (call.token, call.revision, dict(call.metadata), tuple(call.legs)) == before
    finally:
        route_future.cancel()
        await registry.request_termination(call.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
