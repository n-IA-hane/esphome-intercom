"""Destination admission is shared by initial selection, redirects and REFER."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.call_transfer import async_transfer_target
from custom_components.voip_stack.core.sip_transfer import SipReferTarget
from custom_components.voip_stack.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.local_redirect import LocalAccountRedirect
from custom_components.voip_stack.phone_directory import PhoneDirectory
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.router import RouteAction, RouteDecision
from custom_components.voip_stack.routing_selection import DestinationSelection
from custom_components.voip_stack.runtime_data import require_runtime_data
from custom_components.voip_stack.sip_registration_policy import LOCAL_REDIRECT_MAX_HOPS

from .test_call_forwarder_behavior import _runtime

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("derive", [lambda value: value,
                                    lambda value: value.redirected("12025550123")])
def test_local_selection_and_remote_redirect_reject_provider_before_mutation(derive):
    runtime = _runtime()
    selected = derive(DestinationSelection.collected("111"))
    call = runtime.hass.config_entries.async_entries("voip_stack")[0].runtime_data.sip.upsert(
        "incoming", state="in_call", owner="automation", origin="trunk", inbound_trunk_id="provider")
    before = (call.token, call.revision, dict(call.metadata))
    with pytest.raises(ServiceValidationError) as error:
        selected.admit(runtime.hass, RouteDecision(RouteAction.TRUNK, target="12025550123"))
    assert error.value.translation_key == "collected_external_destination_denied"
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
    admitted = selected.admit(runtime.hass, RouteDecision(RouteAction.TRUNK, target="12025550123"))
    assert admitted.selection is selected
    assert (call.routing_origin, call.routing_permissions, dict(call.metadata)) == before
    assert call.routing_permissions.denied({"external_call_blocked_endpoints": ["restricted"]}) == "restricted"


async def test_refer_uses_the_retained_leg_selection_and_rejects_external_target(monkeypatch):
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    runtime.transport_config["sip_port"] = 5060
    runtime.directory = PhoneDirectory()
    registry = runtime.sip
    call = registry.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider")
    selected = DestinationSelection.collected("111")
    registry.add_leg("C1", "callee-wire", role="callee", state="in_call", selection=selected)
    monkeypatch.setattr(EndpointRouteResolver, "for_call", lambda self, *_args, **_kwargs: self)
    monkeypatch.setattr(EndpointRouteResolver, "route", lambda *_args:
                        RouteDecision(RouteAction.TRUNK, target="12025550123"))
    before = (call.token, call.revision, dict(call.metadata), tuple(call.legs))
    try:
        result = await async_transfer_target(runtime, "callee-wire",
            SipReferTarget("sip:12025550123@provider.example"), hass=forward.hass)
        assert not result.accepted and result.status == 403
        assert result.state == "collected_external_destination_denied"
        assert (call.token, call.revision, dict(call.metadata), tuple(call.legs)) == before
        assert call.legs["callee-wire"].selection is selected
    finally:
        await registry.request_termination(call.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_real_redirect_admission_uses_leg_selection_before_retiring_the_original_offer(monkeypatch):
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    runtime.directory = PhoneDirectory()
    runtime.transport_config.update(sip_port=5060, **{LOCAL_REDIRECT_MAX_HOPS: 5})
    runtime.endpoints.register(PhoneEndpoint(endpoint_id="local-phone", name="Local phone",
                                           kind=EndpointKind.SIP_ACCOUNT))
    registry = runtime.sip
    call = registry.upsert("C1", state="ringing", owner="bridge",
        origin="trunk", inbound_trunk_id="provider")
    selected = DestinationSelection.collected("111")
    original = SimpleNamespace(endpoint_id="local-phone", trunk_id="", redirect_path=(),
        selection=selected, client=SimpleNamespace(
            last_redirect_contacts=("<sip:12025550123@provider.example>",)))
    close = AsyncMock()
    route_future = asyncio.get_running_loop().create_future()
    redirect = LocalAccountRedirect(forward.hass, runtime.transport_config, "127.0.0.1",
        call, registry, runtime.endpoints, None, SimpleNamespace(), [], [], "", route_future,
        [original], [], lambda _legs: None, None, 5, on_leg_close=close)
    monkeypatch.setattr(EndpointRouteResolver, "route", lambda *_args:
                        RouteDecision(RouteAction.TRUNK, target="12025550123"))
    before = (call.token, call.revision, dict(call.metadata), tuple(call.legs))
    try:
        outcome = await redirect.follow(original, AsyncMock())
        assert outcome.status == 403
        assert outcome.reason == "collected_external_destination_denied"
        assert outcome.terminal_reason is TerminalReason.FORBIDDEN
        assert original.selection is selected
        close.assert_not_awaited()
        assert not route_future.done()
        assert (call.token, call.revision, dict(call.metadata), tuple(call.legs)) == before
    finally:
        route_future.cancel()
        await registry.request_termination(call.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
