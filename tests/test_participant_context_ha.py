"""Participant operations retain admission and roll back prepared resources."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.voip_stack import participant_control
from custom_components.voip_stack.browser_source_control import RetainedBrowserSource
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.forward_plan import TransferResult
from custom_components.voip_stack.pending_sip_destination import PendingSipDestination
from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.retained_transfer import RetainedTransfer
from custom_components.voip_stack.routing_selection import DestinationSelection, RouteChoice
from custom_components.voip_stack.runtime_data import require_runtime_data

from .test_call_forwarder_behavior import _runtime
from .test_committed_projection_ha import projection as projection

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("allow_external", [False, True])
async def test_ha_frame_transfer_preserves_the_departing_participants_selection(hass, projection, monkeypatch, allow_external):
    from custom_components.voip_stack.call_transfer import async_transfer_call, CallTransferRequest
    from custom_components.voip_stack.local_softphone_bridge import LocalSoftphoneBridge
    from custom_components.voip_stack.phone_directory import PhoneDirectory
    from custom_components.voip_stack.roster import RosterEntry

    runtime, _events = projection
    runtime.transport_config["sip_port"] = 5060
    for endpoint in tuple(runtime.endpoints):
        runtime.endpoints.update(endpoint.endpoint_id, availability="available")
    runtime.endpoints.register(PhoneEndpoint("hall", "Hall", "browser", availability="available"))
    runtime.directory = PhoneDirectory([RosterEntry(endpoint.endpoint_id,
        metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id})
        for endpoint in runtime.endpoints])
    bridge = LocalSoftphoneBridge(runtime.endpoints, call_registry=runtime.sip)
    runtime.local_bridge = bridge
    selected = DestinationSelection.collected("kitchen", allow_external_numbers=allow_external)
    bridge.start_call("office", "kitchen", call_id="collected-frame-transfer", selection=selected)
    bridge.answer("collected-frame-transfer", "kitchen")
    session = runtime.sip.get_session("collected-frame-transfer")
    retained = session.browser_participant("office")
    original = retained.frame_transport
    origin, permissions = session.routing_origin, session.routing_permissions
    receipt = await async_transfer_call(runtime, CallTransferRequest(
        session.call_id, "hall", endpoint_id="kitchen"), hass=hass)
    assert receipt.accepted and receipt.retained_call
    assert session.browser_participant("office") is retained
    assert retained.frame_transport is original
    assert session.routing_origin == origin
    assert set(permissions.endpoint_ids) <= set(session.routing_permissions.endpoint_ids)
    assert session.routing_permissions.registration_only_caller == permissions.registration_only_caller
    receiver = session.browser_participant("hall")
    assert receiver.selection == selected.redirected("hall")
    runtime.transport_config["external_call_blocked_endpoints"] = ["kitchen"]
    assert session.routing_permissions.denied(runtime.transport_config) == "kitchen"
    if not allow_external:
        from custom_components.voip_stack.endpoint_routing import EndpointRouteResolver
        from custom_components.voip_stack.router import RouteAction, RouteDecision

        bridge.answer(session.call_id, "hall")
        # The canonical resolver's provider decision is deterministic here;
        # the public operation must reject it before touching the media graph.
        monkeypatch.setattr(EndpointRouteResolver, "route", lambda *_args:
            RouteDecision(RouteAction.TRUNK, sip_uri="sip:12025550123@provider.example"))
        control, connection, claims = session.control, bridge.connection_for(session.call_id), dict(session.endpoint_claims)
        refused = await async_transfer_call(runtime, CallTransferRequest(
            session.call_id, "sip:12025550123@provider.example", endpoint_id="hall"), hass=hass)
        assert not refused.accepted and refused.status == 403
        assert refused.state == "collected_external_destination_denied"
        assert session.control is control and bridge.connection_for(session.call_id) is connection
        assert session.endpoint_claims == claims and retained.frame_transport is original


async def test_retained_transfer_passes_the_same_selection_to_the_forward_authority():
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111").redirected("222")
    result = asyncio.get_running_loop().create_future()
    result.set_result(TransferResult("connected", "222", committed=True,
        owner="bridge", generation=session.generation, call_id=session.call_id))
    runtime.sip.forward_call = AsyncMock(return_value=result)
    source = SimpleNamespace(restore=AsyncMock(), finish=Mock())
    before = session.routing_origin, session.routing_permissions
    try:
        receipt = await RetainedTransfer(runtime, session, source=source).run("222", selection=selected)
        assert receipt.accepted and receipt.retained_call
        assert runtime.sip.forward_call.await_args.kwargs["selection"] is selected
        assert runtime.sip.forward_call.await_args.kwargs["destination"] == "222"
        assert (session.routing_origin, session.routing_permissions) == before
        source.restore.assert_not_awaited()
        source.finish.assert_called_once_with(success=True)
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


@pytest.mark.parametrize("failure", [RuntimeError("replaced control"), asyncio.CancelledError()])
async def test_prepared_application_is_rolled_back_if_ownership_changes_after_preparation(monkeypatch, failure):
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    leg = runtime.sip.add_leg("C1", "callee", role="callee", state="in_call", selection=selected)
    before = session.control, session.routing_origin, session.routing_permissions
    order = []
    prepared = SimpleNamespace(rollback=AsyncMock(side_effect=lambda: order.append("released media")))
    driver = SimpleNamespace(prepare=AsyncMock(return_value=prepared),
        validate=Mock(side_effect=failure), withdraw=Mock(side_effect=lambda: order.append("withdrew source")))
    monkeypatch.setattr(participant_control, "_SipParticipant", lambda *_args, **_kwargs: driver)
    try:
        with pytest.raises(type(failure)):
            await session.control.prepare_application_handoff(forward.hass, "", AsyncMock())
        prepared.rollback.assert_awaited_once()
        assert order == ["released media", "withdrew source"]
        assert (session.control, session.routing_origin, session.routing_permissions) == before
        assert session.legs["callee"] is leg and leg.selection is selected
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_pending_destination_restore_reinstates_exact_control_and_keeps_permissions():
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="ringing", owner="bridge",
        callee="original", origin="trunk", inbound_trunk_id="provider",
        source_endpoint_id="restricted")
    client = SimpleNamespace(dialog=None)
    runtime.sip.attach_sip_client("C1", "callee", client, role="callee", state="ringing")
    selected = DestinationSelection.collected("111")
    session.legs["callee"].selection = selected
    control, origin, permissions = session.control, session.routing_origin, session.routing_permissions
    pending = PendingSipDestination(forward.hass, runtime.sip, session, object(),
        "callee", client, "phone", "original", original_owner=session.owner,
        original_state=session.state, original_route_kind=session.route_kind)
    try:
        runtime.sip.transition("C1", owner="forward", state="connecting", callee="replacement")
        assert session.control is not control
        await pending.restore_preparation()
        assert session.control is control and session.callee == "original"
        assert session.state == "ringing"
        assert session.routing_origin == origin and session.routing_permissions == permissions
        assert session.legs["callee"].selection is selected
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_retaining_a_local_sip_participant_does_not_rewrite_provider_origin():
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    retained = runtime.sip.add_leg("C1", "callee", role="callee", state="in_call", selection=selected)
    retained.trunk_id = ""
    driver = object.__new__(participant_control._SipParticipant)
    driver.session, driver.registry, driver.retained = session, runtime.sip, retained
    driver.retained_endpoint, driver.endpoint_id = "local-phone", ""
    driver.retirement = SimpleNamespace(commit=Mock())
    before = session.routing_origin, session.routing_permissions
    try:
        driver.publish(None)
        assert (session.routing_origin, session.routing_permissions) == before
        assert retained.role == "caller" and retained.selection is selected
        driver.retirement.commit.assert_called_once_with()
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_retained_browser_source_consumes_the_canonical_route_choice():
    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    endpoint = PhoneEndpoint(endpoint_id="browser-destination", name="Destination", kind="browser")
    runtime.endpoints.register(endpoint)
    source = object.__new__(RetainedBrowserSource)
    source.registry, source.invite, source.committed = runtime.sip, object(), False
    source.validate = lambda: session
    connected = []

    def connect(endpoint_id, client_id, *, selection):
        assert selection is selected
        source.committed = True
        connected.append((endpoint_id, client_id))

    source.connect_answered_browser = connect
    selected = DestinationSelection.collected("111")
    choice = RouteChoice(action="answer_ha", selection=selected,
                         endpoint_id=endpoint.endpoint_id, media_client_id="answering-document")
    response = SimpleNamespace(publish_pending_ringing=lambda *_args, **_kwargs:
        session.artifacts.pending_route["future"].set_result(choice))
    before = session.routing_origin, session.routing_permissions
    try:
        await source.forward_to_browser(response, endpoint, timeout=1, selection=selected)
        assert connected == [(endpoint.endpoint_id, "answering-document")]
        assert session.artifacts.pending_route is None
        assert session.routing_origin == before[0]
        assert set(before[1].endpoint_ids) <= set(session.routing_permissions.endpoint_ids)
        assert "selection" not in session.metadata
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_directed_pickup_retains_one_active_selection_and_rejects_conflicting_offers():
    from custom_components.voip_stack.call_pickup import pickup_selection
    from homeassistant.exceptions import ServiceValidationError

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("pickup-context", state="ringing", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    target = SimpleNamespace(endpoint_id="destination")
    runtime.sip.add_leg(session.call_id, "active-offer", role="callee", state="ringing",
        endpoint_id=target.endpoint_id, selection=selected)
    runtime.sip.add_leg(session.call_id, "retired-offer", role="callee", state="closed",
        endpoint_id=target.endpoint_id, selection=DestinationSelection.configured("222"))
    before = session.routing_origin, session.routing_permissions, session.control
    try:
        assert pickup_selection(session, target_endpoint=target) is selected
        runtime.sip.add_leg(session.call_id, "conflicting-offer", role="callee", state="ringing",
            endpoint_id=target.endpoint_id, selection=DestinationSelection.collected("111", allow_external_numbers=True))
        with pytest.raises(ServiceValidationError, match="ambiguous routing authority"):
            pickup_selection(session, target_endpoint=target)
        assert (session.routing_origin, session.routing_permissions, session.control) == before
        assert session.legs["active-offer"].selection is selected
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
