"""Participant operations retain admission and roll back prepared resources."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.composition import participant_control
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.route_receipt import TransferResult
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection, RouteChoice
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data

from .test_call_forwarder_behavior import _runtime
from .test_committed_projection_ha import projection as projection

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("allow_external", [False, True])
async def test_ha_frame_transfer_preserves_the_departing_participants_selection(hass, projection, monkeypatch, caplog, allow_external):
    from custom_components.voip_stack.ha.composition.routing import call_forwarder
    from custom_components.voip_stack.ha.composition.application_composition import compose_plan
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import EndpointDialer
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
    from custom_components.voip_stack.ha.services.transfer import async_transfer_call, CallTransferRequest
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.sip.signaling import uri_transport, enable_reused_tcp_connection
    from .browser_document_test_inputs import connect_browser
    from .document_media_test_inputs import connected_document

    runtime, _events = projection
    registry = runtime.sip
    runtime.transport_config.update(initialize_duration_config({
        "sip_port": 5060, "advertise_host": "127.0.0.1"}))
    entry, = hass.config_entries.async_entries("voip_stack")
    hass.config_entries.async_update_entry(entry, data=initialize_duration_config(entry.data))
    runtime.endpoints.register(PhoneEndpoint("hall", "Hall", "browser", availability="available"))
    for endpoint in tuple(runtime.endpoints):
        runtime.endpoints.update(endpoint.endpoint_id, availability="available")
        connect_browser(runtime, endpoint.endpoint_id, document_id=f"document-{endpoint.endpoint_id}")
    entries = [RosterEntry(endpoint.endpoint_id,
        metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id})
        for endpoint in runtime.endpoints]
    runtime.directory = PhoneDirectory(entries)
    compose_call_runtime(hass, runtime)
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    runtime.plan = compose_plan(hass, resolver, "127.0.0.1")
    dialer = EndpointDialer(hass, "127.0.0.1", runtime.transport_config,
        resolver, uri_transport, enable_reused_tcp_connection)
    forward = call_forwarder.ForwardRuntime(hass=hass, config=runtime.transport_config,
        local_ip="127.0.0.1", route_resolver=resolver, plan=runtime.plan,
        browser_legs_for_member=dialer.browser_legs_for_member,
        prepare_outbound_leg=dialer.prepare_outbound_leg)
    from custom_components.voip_stack.ha.composition.transfer import BlindTransferRoute
    runtime.blind_transfer_route = BlindTransferRoute(call_forwarder.bind_forward_admission(forward, registry))
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_: entries)
    selected = DestinationSelection.collected("kitchen", allow_external_numbers=allow_external)
    session = registry.upsert("collected-frame-transfer", state="in_call", owner="bridge",
        origin="ha", source_endpoint_id="office", dest_endpoint_id="kitchen")
    source = prepare_document_endpoint(hass, session, "office", "document-office", selection=selected)
    departing = prepare_document_endpoint(hass, session, "kitchen", "document-kitchen", selection=selected)
    lab = SimpleNamespace(hass=hass, runtime=runtime, calls=registry)
    transfer = None
    async with connected_document(lab, "office", "document-office", call_id=session.call_id), \
               connected_document(lab, "kitchen", "document-kitchen", call_id=session.call_id) as departed_document:
        await source.wait_ready()
        await departing.wait_ready()
        initial = await prepare_participant_connection(session,
            source.leg.driver, departing.leg.driver)
        initial.commit(publish=lambda _: (source.adopt_connection(initial.receipt),
            departing.adopt_connection(initial.receipt)))
        await initial.complete()
        retained = find_document_participant(session, "office")
        original = document_audio_port(retained)
        origin, permissions = session.routing_origin, session.routing_permissions
        try:
            transfer = asyncio.create_task(async_transfer_call(runtime, CallTransferRequest(
                session.call_id, "hall", endpoint_id="kitchen"), hass=hass))
            async with asyncio.timeout(3):
                while session.artifacts.dial_attempt is None or not session.artifacts.dial_attempt.offers.pending:
                    if transfer.done():
                        await transfer
                    await asyncio.sleep(0)
            dial = session.artifacts.dial_attempt
            assert dial.offers.respond(RouteChoice(action="answer_ha", endpoint_id="hall",
                media_client_id="document-hall"))
            async with connected_document(lab, "hall", "document-hall", command=transfer,
                    call_id=session.call_id):
                receipt = await asyncio.wait_for(transfer, 3)
                assert receipt.accepted and receipt.retained_call and receipt.receipt.current
                assert find_document_participant(session, "office") is retained
                assert document_audio_port(retained) is original
                assert session.routing_origin == origin
                assert set(permissions.endpoint_ids) <= set(session.routing_permissions.endpoint_ids)
                assert session.routing_permissions.registration_only_caller == permissions.registration_only_caller
                receiver = find_document_participant(session, "hall")
                assert receiver.selection == selected.redirected("hall")
                assert departing.leg.leg_id not in session.legs
                await asyncio.wait_for(departed_document.owner.released.wait(), 1)
                assert "Committed call observer failed" not in caplog.text
                runtime.transport_config["external_call_blocked_endpoints"] = ["kitchen"]
                assert session.routing_permissions.denied(
                    runtime.transport_config.get("external_call_blocked_endpoints", ())
                ) == "kitchen"
                from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
                # The inherited account restriction and the keypad scope each
                # independently refuse a provider before media preparation.
                monkeypatch.setattr(EndpointRouteResolver, "route", lambda *_args:
                    RouteDecision(RouteAction.TRUNK, sip_uri="sip:12025550123@provider.example"))
                control, connection, claims = session.control, registry.resource_for(session.call_id, "relay"), dict(session.endpoint_claims)
                refused = await async_transfer_call(runtime, CallTransferRequest(
                    session.call_id, "sip:12025550123@provider.example", endpoint_id="hall"), hass=hass)
                assert not refused.accepted and refused.cause is TerminalReason.FORBIDDEN
                assert refused.detail == "external_calls_disabled"
                assert session.control is control and registry.resource_for(session.call_id, "relay") is connection
                assert session.endpoint_claims == claims and document_audio_port(retained) is original
                if not allow_external:
                    runtime.transport_config["external_call_blocked_endpoints"] = []
                    refused = await async_transfer_call(runtime, CallTransferRequest(
                        session.call_id, "sip:12025550123@provider.example", endpoint_id="hall"), hass=hass)
                    assert not refused.accepted and refused.cause is TerminalReason.FORBIDDEN
                    assert refused.detail == "collected_external_destination_denied"
                    assert session.control is control and registry.resource_for(session.call_id, "relay") is connection
                    assert session.endpoint_claims == claims and document_audio_port(retained) is original
        finally:
            if transfer is not None and not transfer.done():
                transfer.cancel()
                await asyncio.gather(transfer, return_exceptions=True)
            await registry.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_retained_transfer_passes_the_same_selection_to_the_forward_authority():
    from custom_components.voip_stack.pbx.transfer import blind_transfer
    from custom_components.voip_stack.pbx.dial.forward_plan import ForwardAdmission
    from custom_components.voip_stack.ha.composition.transfer import BlindTransferRoute
    from custom_components.voip_stack.pbx.call.route_receipt import ForwardAdmissionReceipt
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    from tests.support.reference_driver import BackendFactory, PortDriver

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    registry = runtime.sip
    registry.activate()
    registry.connection_factory = BackendFactory()
    session = registry.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111").redirected("222")
    for key, role in (("retained", "caller"), ("operator", "callee")):
        leg = registry.add_leg("C1", key, kind=LegKind.SIP, role=role, state="in_call", selection=selected)
        leg.bind_driver(PortDriver(registry, session, leg))
    observed = []

    async def submit(request):
        from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
        observed.append(request)
        operation = session.control.admit_route()
        async def execute():
            target = registry.add_leg("C1", "destination", kind=LegKind.SIP, role="callee", state="in_call", selection=selected)
            target.bind_driver(PortDriver(registry, session, target))
            # The pending destination is admitted after membership preparation;
            # the previous participants still have their exact identities.
            prepared = await prepare_participant_connection(session,
                request.source_driver, target.driver,
                membership_change=request.membership_change)
            prepared.commit()
            await prepared.complete()
            return TransferResult("connected", "222", committed=True,
                receipt=prepared.receipt)
        task = session.create_task(execute(), name="test-route")
        return ForwardAdmissionReceipt(session, task, operation)

    routing = BlindTransferRoute(ForwardAdmission(registry, lambda: runtime.sip, submit))
    before = session.routing_origin, session.routing_permissions
    try:
        outcome = await blind_transfer(session,
            select_participant(session, leg_id="operator"), "222", routing=routing, selection=selected)
        assert outcome.accepted and outcome.receipt.current
        request, = observed
        assert request.selection is selected and request.destination == "222"
        assert request.source_driver is session.legs["retained"].driver
        assert (session.routing_origin, session.routing_permissions) == before
        assert "operator" not in session.legs
        assert session.legs["retained"].selection is selected
    finally:
        await registry.shutdown()


@pytest.mark.parametrize("failure", [RuntimeError("replaced control"), asyncio.CancelledError()])
async def test_prepared_application_is_rolled_back_if_ownership_changes_after_preparation(failure):
    from tests.support.reference_driver import PortDriver

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    prepared = SimpleNamespace(rollback=AsyncMock())

    class PreparingDriver(PortDriver):
        prepared = False
        def require_current(self):
            super().require_current()
            if self.prepared:
                raise failure
        async def prepare_application(self, _complete, *, validate_source, caller):
            assert caller == session.caller
            validate_source()
            self.prepared = True
            return prepared

    retained = runtime.sip.add_leg("C1", "retained", kind=LegKind.SIP, role="caller", state="in_call", selection=selected)
    retained.bind_driver(PreparingDriver(runtime.sip, session, retained))
    operator = runtime.sip.add_leg("C1", "operator", kind=LegKind.SIP, role="callee", state="in_call")
    operator.bind_driver(PortDriver(runtime.sip, session, operator))
    before = session.control, session.routing_origin, session.routing_permissions
    try:
        with pytest.raises(type(failure)):
            await participant_control.prepare_application_handoff(forward.hass,
                session.control, "", wire_id=operator.leg_id)
        prepared.rollback.assert_awaited_once()
        assert (session.control, session.routing_origin, session.routing_permissions) == before
        assert session.legs[retained.leg_id] is retained and retained.selection is selected
        assert session.legs[operator.leg_id] is operator and not operator.closed
        assert not session.resources
    finally:
        await runtime.sip.shutdown()


async def test_abandoned_destination_preparation_restores_exact_control_and_permissions():
    from custom_components.voip_stack.pbx.call.control import CallControl
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from tests.support.reference_driver import PortDriver

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="ringing", owner="bridge",
        callee="original", origin="trunk", inbound_trunk_id="provider",
        source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    leg = runtime.sip.add_leg("C1", "callee", kind=LegKind.SIP, role="callee", state="ringing", selection=selected)
    driver = leg.bind_driver(PortDriver(runtime.sip, session, leg))
    control, origin, permissions = session.control, session.routing_origin, session.routing_permissions
    try:
        with pytest.raises(RuntimeError, match="publication failed"):
            with SessionHandoff(runtime.sip, session):
                runtime.sip.transition("C1", control=CallControl(session, "forward"),
                    state="connecting", callee="replacement")
                assert session.control is not control
                raise RuntimeError("publication failed")
        assert session.control is control and session.callee == "original"
        assert session.state == "ringing"
        assert session.routing_origin == origin and session.routing_permissions == permissions
        assert session.legs["callee"].selection is selected
        assert session.legs["callee"] is leg and leg.driver is driver and not leg.closed
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_abandoned_destination_preparation_cannot_restore_over_a_successor():
    from custom_components.voip_stack.pbx.call.control import CallControl
    from custom_components.voip_stack.pbx.call.operations import OperationRevoked

    forward = _runtime()
    registry = require_runtime_data(forward.hass).sip
    session = registry.upsert("superseded-preparation", state="ringing", owner="bridge",
        callee="original", origin="trunk", inbound_trunk_id="provider",
        source_endpoint_id="restricted")
    original = session.control
    operation = session.executor.admit("forward", scope="route")
    successor = CallControl(session, "successor")
    registry.transition(session.call_id, control=successor, callee="successor", state="connecting")
    before = session.routing_origin, session.routing_permissions, session.revision
    try:
        with pytest.raises(OperationRevoked):
            operation.commit(lambda: registry.transition(session.call_id,
                control=original, callee="original", state="ringing"))
        assert session.control is successor and session.callee == "successor"
        assert session.state == "connecting"
        assert (session.routing_origin, session.routing_permissions, session.revision) == before
    finally:
        await registry.shutdown()


async def test_retaining_a_participant_does_not_rewrite_provider_origin():
    from custom_components.voip_stack.pbx.bridge.membership import MembershipChange
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from tests.support.reference_driver import PortDriver

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    retained = runtime.sip.add_leg("C1", "retained", kind=LegKind.SIP, role="callee", state="in_call", selection=selected)
    retained.bind_driver(PortDriver(runtime.sip, session, retained))
    operator = runtime.sip.add_leg("C1", "operator", kind=LegKind.SIP, role="caller", state="in_call")
    operator.bind_driver(PortDriver(runtime.sip, session, operator))
    membership = MembershipChange(session.control,
        select_participant(session, leg_id=operator.leg_id))
    before = session.routing_origin, session.routing_permissions
    try:
        with SessionHandoff(runtime.sip, session) as handoff:
            membership.preserve(handoff)
            membership.publish(None)
        assert (session.routing_origin, session.routing_permissions) == before
        assert retained.role == "caller" and retained.selection is selected
        assert operator.leg_id not in session.legs
        membership.retirement.retire()
        await membership.retirement.task
        assert operator.closed and not retained.closed
    finally:
        await runtime.sip.shutdown()


async def test_document_dial_consumes_the_canonical_route_choice(hass, projection):
    from dataclasses import replace
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
    from custom_components.voip_stack.pbx.dial.dial_fork import DialForkController
    from custom_components.voip_stack.drivers.ws.document_connections import DocumentAdmission
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from .browser_document_test_inputs import connect_browser

    runtime, _events = projection
    registry = runtime.sip
    compose_call_runtime(hass, runtime)
    for identity in ("restricted", "browser-destination"):
        runtime.endpoints.register(PhoneEndpoint(identity, identity, kind="browser"))
        connect_browser(runtime, identity, document_id=f"document-{identity}")
    session = registry.upsert("canonical-document-choice", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    source = prepare_document_endpoint(hass, session, "restricted", "document-restricted",
        selection=selected)
    source_socket = object()
    source.playback.attach(source_socket)
    source.playback.ready(source_socket)
    await source.wait_ready()
    source.adopt()
    target = runtime.endpoints.get("browser-destination")
    contact, = runtime.browser_documents.documents_for(target.endpoint_id)
    payload = BrowserLeg(target.endpoint_id, target.endpoint_id, target.name, target.device_id,
        selection=selected, media_client_id=contact.document_id,
        presence_token=contact.token, presence_record=contact)
    ready = asyncio.Event()
    prepared = []

    async def prepare_document(leg, choice):
        assert choice.selection is selected and leg.selection is selected
        value = prepare_document_endpoint(hass, session, leg.endpoint_id, leg.media_client_id,
            selection=leg.selection, admission=DocumentAdmission.capture(session, required=True))
        prepared.append(value)
        ready.set()
        try:
            await value.wait_ready()
            return value
        except BaseException:
            await value.rollback()
            raise

    dial = DialAttempt(session,
        offers=DocumentOffers(current=lambda leg: runtime.browser_documents.is_current(leg.presence_record), prepare=prepare_document),
        )
    candidate = dial.offers.candidate(payload)

    async def commit(_payload):
        destination = dial.offers.prepared_for(payload)
        connection = await prepare_participant_connection(session,
            source.leg.driver, destination.leg.driver)
        def publish(_connection):
            destination.adopt_connection(connection.receipt)
            dial.adopt(payload, destination.leg, complete=False)
        connection.commit(publish=publish)
        await connection.complete(on_connected=lambda _receipt: dial.complete_adoption(payload))

    async def adopt():
        return await dial.commit_offer(payload, commit)

    candidate = replace(candidate, adopt=adopt, transferred=lambda: dial.owns_adoption(payload))
    before = session.routing_origin, session.routing_permissions
    task = asyncio.create_task(DialForkController(session, (candidate,), overall_timeout=1).run(lambda *_: True))
    try:
        choice = RouteChoice(action="answer_ha", selection=selected,
            endpoint_id=target.endpoint_id, media_client_id=contact.document_id)
        assert dial.offers.respond(choice)
        await asyncio.wait_for(ready.wait(), 1)
        destination, = prepared
        assert destination.leg.selection is selected
        assert not dial.adoptions and not destination.committed
        target_socket = object()
        destination.playback.attach(target_socket)
        destination.playback.ready(target_socket)
        result = await task
        assert result.outcome.answered and result.winner.candidate_id == payload.candidate_id
        receipt = await dial.offers.wait_for_adoption(target.endpoint_id, contact.document_id)
        assert receipt.current and receipt.leg is destination.leg
        assert destination.committed and destination.audio.attachment.current
        assert source.audio.attachment.current
        assert registry.resource_for(session.call_id, "relay").connected
        assert session.routing_origin == before[0]
        assert set(before[1].endpoint_ids) <= set(session.routing_permissions.endpoint_ids)
        assert "selection" not in session.metadata
        assert dial.offers.choice_for(payload) is choice
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await dial.close()
        await registry.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_directed_pickup_retains_one_active_selection_and_rejects_conflicting_offers():
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError, pickup_selection

    forward = _runtime()
    runtime = require_runtime_data(forward.hass)
    session = runtime.sip.upsert("pickup-context", state="ringing", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = DestinationSelection.collected("111")
    target = SimpleNamespace(endpoint_id="destination")
    runtime.sip.add_leg(session.call_id, "active-offer", kind=LegKind.SIP, role="callee", state="ringing",
        endpoint_id=target.endpoint_id, selection=selected)
    runtime.sip.add_leg(session.call_id, "retired-offer", kind=LegKind.SIP, role="callee", state="terminated",
        endpoint_id=target.endpoint_id, selection=DestinationSelection.configured("222"))
    before = session.routing_origin, session.routing_permissions, session.control
    try:
        assert pickup_selection(session, target_endpoint_id=target.endpoint_id) is selected
        runtime.sip.add_leg(session.call_id, "conflicting-offer", kind=LegKind.SIP, role="callee", state="ringing",
            endpoint_id=target.endpoint_id, selection=DestinationSelection.collected("111", allow_external_numbers=True))
        with pytest.raises(PickupError, match="ambiguous routing authority"):
            pickup_selection(session, target_endpoint_id=target.endpoint_id)
        assert (session.routing_origin, session.routing_permissions, session.control) == before
        assert session.legs["active-offer"].selection is selected
    finally:
        await runtime.sip.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
