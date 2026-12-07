"""Route retirement with real Call/Dial owners and controlled cleanup I/O."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import bind_document_controller


import asyncio
from dataclasses import replace
import struct

import pytest

from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate, DialDisposition, DialForkController, DialOutcome
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection, RouteChoice
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.call_scope import call_belongs_to_endpoint
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.dial.pickup_fork import run_pickup_fork
from tests.support.reference_driver import BackendFactory, DocumentPortDriver, Gate, PortDriver, prepare_connection


@pytest.mark.asyncio
async def test_reroute_admission_does_not_wait_for_the_predecessor_drain():
    """A held protocol close cannot block the next route's admission receipt."""
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("conversation", state="ringing", owner="router")
    documents = BrowserDocuments()
    contact = documents.acquire("desk", "document", object(), "owner")
    payload = BrowserLeg("desk", "desk", "Desk", "device",
        media_client_id="document", presence_token=contact.token, presence_record=contact)
    route = asyncio.get_running_loop().create_future()
    PendingRoute(future=route).publish(registry, session.call_id)
    owner = DialAttempt(session, offers=DocumentOffers(current=lambda leg: documents.is_current(leg.presence_record), legs=[payload]),
        attempts=[], route_future=route)
    candidate = owner.offers.candidate(payload)
    closing = Gate()
    started = asyncio.Event()
    closes = 0

    async def dial_document():
        started.set()
        return await candidate.dial()

    async def close_document(mode):
        nonlocal closes
        closes += 1
        await closing.wait()
        await candidate.close(mode)

    async def route_command():
        await asyncio.shield(route)
        return DialOutcome(DialDisposition.REROUTE)

    async def close_control(_mode):
        return None

    async def adopt_document(_payload):
        raise AssertionError("A rerouted pending offer cannot be adopted")

    candidates = [replace(candidate, dial=dial_document, close=close_document),
        DialCandidate("route", route_command, close_control, control=True)]
    task = asyncio.create_task(run_pickup_fork(session, candidates,
        {candidate.candidate_id: payload}, invite=None,
        commit_winner=lambda *_: True, adopt_winner=adopt_document))
    try:
        await asyncio.wait_for(started.wait(), 1)
        route.set_result(RouteChoice(action="forward", selection=DestinationSelection("next")))
        await asyncio.wait_for(closing.entered.wait(), 1)
        result, retained_owner = await asyncio.wait_for(asyncio.shield(task), 1)
        assert result.outcome.disposition is DialDisposition.REROUTE
        assert retained_owner is owner
        assert not owner.accepting
        assert not closing.release.is_set()
        assert closes == 1
    finally:
        closing.release.set()
        await asyncio.gather(task, return_exceptions=True)
        await owner.close()
        documents.close()


@pytest.mark.asyncio
async def test_candidate_cleanup_error_remains_a_public_fork_failure():
    """The same physical error must not disappear into a successful result."""
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("conversation", state="ringing")
    failure = OSError("captured close failed")
    closes = 0

    async def dial():
        return DialOutcome(DialDisposition.UNAVAILABLE)

    async def close(_mode):
        nonlocal closes
        closes += 1
        raise failure

    candidate = DialCandidate("candidate", dial, close)
    with pytest.raises(OSError) as caught:
        await DialForkController(session, [candidate]).run(lambda *_: True)
    assert caught.value is failure
    assert closes == 1


def claim_fixture():
    """Build actual Call and account owners without a protocol runtime."""
    registry = CallRegistry(allow_dark_sessions=True)
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("desk", "Desk", kind=EndpointKind.BROWSER))
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("conversation", state="ringing")
    assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
    return registry, endpoints, session


@pytest.mark.asyncio
async def test_claim_receipt_fences_a_successor_before_any_leg_exists():
    registry, endpoints, session = claim_fixture()
    original = registry.endpoint_claim_receipt(session.call_id, "desk")
    resource = original.resource
    assert original.current and not session.legs
    assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
    successor = registry.endpoint_claim_receipt(session.call_id, "desk")
    assert successor is not original and successor.ticket is not original.ticket
    assert not original.current and successor.current and not session.legs
    copied_label = replace(successor)
    assert copied_label.ticket is successor.ticket and not copied_label.current
    assert not registry.release_endpoint_claim(session.call_id, "desk", receipt=copied_label)
    assert not registry.release_endpoint_claim(session.call_id, "desk", receipt=original)
    await resource.close("late predecessor cleanup")
    assert successor.current
    assert endpoints.require("desk").active_call_id == session.call_id
    assert registry.release_endpoint_claim(session.call_id, "desk", receipt=successor)
    assert not successor.current
    assert not endpoints.require("desk").active_call_id


@pytest.mark.asyncio
async def test_releasing_a_retired_claim_keeps_a_new_active_claim_busy():
    registry, endpoints, session = claim_fixture()
    original = registry.endpoint_claim_receipt(session.call_id, "desk")
    assert registry.retire_endpoint_claim(original)
    assert original.retained and not original.current
    assert not call_belongs_to_endpoint(registry, session.call_id, "desk")
    assert endpoints.require("desk").active_call_id == session.call_id
    assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
    successor = registry.endpoint_claim_receipt(session.call_id, "desk")
    assert registry.release_endpoint_claim(session.call_id, "desk", receipt=original)
    assert not original.retained and successor.current
    assert endpoints.require("desk").active_call_id == session.call_id
    assert call_belongs_to_endpoint(registry, session.call_id, "desk")
    assert registry.release_endpoint_claim(session.call_id, "desk", receipt=successor)
    assert not endpoints.require("desk").active_call_id


@pytest.mark.parametrize("failure_point", ["projection", "publication"])
def test_failed_claim_renewal_restores_the_exact_previous_receipt(monkeypatch, failure_point):
    registry, endpoints, session = claim_fixture()
    original = registry.endpoint_claim_receipt(session.call_id, "desk")
    resource = original.resource
    revision = session.revision
    records = []
    registry.subscribe_committed(records.append)
    failure = RuntimeError("claim publication rejected")

    def reject(*_args, **_kwargs):
        raise failure

    with monkeypatch.context() as fault:
        if failure_point == "projection":
            fault.setattr(endpoints, "claim_call", reject)
        else:
            fault.setattr(registry, "capture_view_facts", reject)
        with pytest.raises(RuntimeError) as caught:
            registry.claim_endpoint(session.call_id, "desk", role="destination")
    assert caught.value is failure
    assert registry.endpoint_claim_receipt(session.call_id, "desk") is original
    assert original.resource is resource and original.current
    assert session.endpoint_claims == {"desk": "group_candidate"}
    assert endpoints.require("desk").active_call_id == session.call_id
    assert session.revision == revision
    assert records == []


def offered_document(registry, session, documents, *, identity="old"):
    """Install a real reference port and the actual document admission grant."""
    participant = registry.add_leg(session.call_id, "browser:desk", kind=LegKind.BROWSER, role='browser_phone',
        endpoint_id="desk", state="ringing")
    driver = participant.bind_driver(DocumentPortDriver(registry, session, participant))
    registry.attach_leg_media(session.call_id, participant.leg_id, "audio", driver.port)
    participant.media_client_id = identity
    binding = bind_document_controller(registry, session.call_id,
        leg_id=participant.leg_id, document_id=identity, user_id="owner")
    contact = documents.acquire("desk", identity, object(), "owner")
    payload = BrowserLeg("desk", "desk", "Desk", "device", media_client_id=identity,
        presence_token=contact.token, presence_record=contact)
    owner = DialAttempt(session,
        offers=DocumentOffers(current=lambda leg: documents.is_current(leg.presence_record), legs=[payload]),
        attempts=[],
        claims=(registry.endpoint_claim_receipt(session.call_id, "desk"),))
    owner.offers.candidate(payload)
    return owner, participant, driver, binding.grant


@pytest.mark.asyncio
async def test_failed_dynamic_claim_publication_keeps_the_original_retirement_owner(monkeypatch):
    """A failed pickup admission cannot replace the Dial's captured claim."""
    from custom_components.voip_stack.pbx.call.session import SessionHandoff

    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    owner, participant, driver, _grant = offered_document(registry, session, documents)
    original = registry.endpoint_claim_receipt(session.call_id, "desk")
    failure = RuntimeError("dynamic offer publication rejected")
    records = []
    registry.subscribe_committed(records.append)

    def reject(*_args, **_kwargs):
        raise failure

    with monkeypatch.context() as fault:
        with pytest.raises(RuntimeError) as caught:
            with SessionHandoff(registry, session):
                assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
                unpublished = registry.endpoint_claim_receipt(session.call_id, "desk")
                owner.retain_claim(unpublished)
                fault.setattr(registry, "capture_view_facts", reject)
    assert caught.value is failure
    assert registry.endpoint_claim_receipt(session.call_id, "desk") is original
    assert original.current and not unpublished.retained
    assert session.legs[participant.leg_id] is participant and driver.current()
    assert records == []
    closing = Gate()
    receipt = owner.retire_for_route(closing.wait)
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        assert original.retained and not original.current
        assert not call_belongs_to_endpoint(registry, session.call_id, "desk")
        assert endpoints.require("desk").active_call_id == session.call_id
        closing.release.set()
        await receipt.wait()
        assert not original.retained
        assert not endpoints.require("desk").active_call_id
        assert driver.port.closes == 1
    finally:
        closing.release.set()
        await asyncio.gather(receipt.drain, return_exceptions=True)
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()


@pytest.mark.asyncio
async def test_retirement_does_not_discover_a_new_claim_before_its_leg_exists():
    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    owner, old_leg, old_driver, _grant = offered_document(registry, session, documents)
    original = registry.endpoint_claim_receipt(session.call_id, "desk")
    assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
    successor = registry.endpoint_claim_receipt(session.call_id, "desk")
    closing = Gate()
    receipt = owner.retire_for_route(closing.wait)
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        assert old_leg.leg_id not in session.legs
        assert not original.retained and successor.current
        assert call_belongs_to_endpoint(registry, session.call_id, "desk")
        closing.release.set()
        await receipt.wait()
        assert old_driver.port.closed and old_driver.port.closes == 1
        assert registry.endpoint_claim_receipt(session.call_id, "desk") is successor
        assert successor.current and not session.legs
        assert endpoints.require("desk").active_call_id == session.call_id
    finally:
        closing.release.set()
        await asyncio.gather(receipt.drain, return_exceptions=True)
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()


@pytest.mark.asyncio
async def test_admitted_claim_is_revoked_before_a_candidate_or_leg_is_published():
    """The exact admitted receipt is authority even before the candidate list."""
    registry, endpoints, session = claim_fixture()
    claim = registry.endpoint_claim_receipt(session.call_id, "desk")
    owner = DialAttempt(session, offers=DocumentOffers(current=lambda _leg: False, legs=[]),
        attempts=[])
    owner.retain_claim(claim)
    closing = Gate()
    receipt = owner.retire_for_route(closing.wait)
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        assert not session.legs
        assert claim.retained and not claim.current
        assert not call_belongs_to_endpoint(registry, session.call_id, "desk")
        assert endpoints.require("desk").active_call_id == session.call_id
        closing.release.set()
        await receipt.wait()
        assert not claim.retained
        assert not endpoints.require("desk").active_call_id
    finally:
        closing.release.set()
        await asyncio.gather(receipt.drain, return_exceptions=True)
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))


@pytest.mark.asyncio
async def test_retired_dial_cannot_release_same_account_leg_or_grant_successor():
    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    owner, old_leg, old_driver, old_grant = offered_document(registry, session, documents)
    old_claim = registry.endpoint_claim_receipt(session.call_id, "desk")
    closing = Gate()
    receipt = owner.retire_for_route(closing.wait)
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        assert not owner.accepting and not old_driver.current()
        assert old_leg.leg_id not in session.legs
        assert old_claim.retained and not old_claim.current
        assert not call_belongs_to_endpoint(registry, session.call_id, "desk")
        assert registry.endpoint_claim_receipt(session.call_id, "desk") is None
        assert endpoints.require("desk").active_call_id == session.call_id
        assert any(resource.value is old_leg and resource.name.startswith("retired_destination:")
            for resource in session.resources)
        assert owner.retire_for_route(closing.wait) is receipt

        assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
        new_claim = registry.endpoint_claim_receipt(session.call_id, "desk")
        new_owner, new_leg, new_driver, new_grant = offered_document(
            registry, session, documents, identity="new")
        assert new_leg.leg_id == old_leg.leg_id and new_leg is not old_leg
        assert new_grant is not old_grant
        closing.release.set()
        await receipt.wait()
        await owner.close()

        assert old_driver.port.closed and old_driver.port.closes == 1
        assert session.legs[new_leg.leg_id] is new_leg
        assert session.controllers.document_grant_for(new_leg.leg_id) is new_grant
        assert new_driver.current() and not new_driver.port.closed
        assert new_owner.accepting
        assert new_claim.current and not old_claim.current
        assert endpoints.require("desk").active_call_id == session.call_id
        assert not any(resource.value is old_leg for resource in session.resources)
    finally:
        closing.release.set()
        await asyncio.gather(receipt.drain, return_exceptions=True)
        terminated = await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()
    assert set(terminated.closed_resources) == {resource.name for resource in session.resources}
    assert terminated.errors == ()
    assert not registry.sessions and not session.cleanup_tasks and not session.endpoint_claims
    assert all(leg.closed for leg in session.legs.values())
    assert old_driver.port.closes == new_driver.port.closes == 1
    assert not endpoints.require("desk").active_call_id


@pytest.mark.asyncio
async def test_retirement_waiter_cancel_and_physical_error_keep_the_same_owner():
    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    owner, old_leg, driver, _grant = offered_document(registry, session, documents)
    closing = Gate()
    failure = OSError("retained protocol drain failed")
    physical_closes = 0

    async def drain():
        nonlocal physical_closes
        physical_closes += 1
        await closing.wait()
        raise failure

    receipt = owner.retire_for_route(drain)
    cancelled = asyncio.create_task(receipt.wait())
    retained = asyncio.create_task(receipt.wait())
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not receipt.drain.done() and not retained.done()
        closing.release.set()
        with pytest.raises(OSError) as caught:
            await retained
        assert caught.value is failure
        with pytest.raises(OSError) as repeated:
            await receipt.wait()
        assert repeated.value is failure
        assert physical_closes == 1
        assert driver.port.closed and driver.port.closes == 1
        assert not endpoints.require("desk").active_call_id
        assert any(resource.value is old_leg for resource in session.resources)
        assert session.task_failure_count == 1
        assert session.task_failures[0].exception_type == "OSError"
    finally:
        closing.release.set()
        await asyncio.gather(cancelled, retained, receipt.drain, return_exceptions=True)
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()


@pytest.mark.asyncio
async def test_failed_retirement_publication_preserves_exact_inventory(monkeypatch):
    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    owner, leg, driver, grant = offered_document(registry, session, documents)
    claim = registry.endpoint_claim_receipt(session.call_id, "desk")
    resources = tuple(session.resources)
    records = []
    registry.subscribe_committed(records.append)
    physical_closes = 0

    async def drain():
        nonlocal physical_closes
        physical_closes += 1

    def reject(_session):
        raise RuntimeError("retirement publication rejected")

    try:
        with monkeypatch.context() as fault:
            fault.setattr(registry, "capture_view_facts", reject)
            with pytest.raises(RuntimeError, match="retirement publication rejected"):
                owner.retire_for_route(drain)
        assert owner.accepting and owner.route_retirement is None
        assert session.legs[leg.leg_id] is leg and driver.current()
        assert session.controllers.document_grant_for(leg.leg_id) is grant
        assert claim.current and claim.resource in resources
        assert tuple(session.resources) == resources
        assert physical_closes == 0 and not driver.port.closed
        assert not session.cleanup_tasks
        assert endpoints.require("desk").active_call_id == session.call_id
        assert records == []
    finally:
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()


@pytest.mark.asyncio
async def test_successor_frames_flow_before_and_after_exact_predecessor_drain():
    """Common membership keeps both frame inputs live while old I/O is held."""
    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    previous, old_leg, old_driver, _old_grant = offered_document(registry, session, documents)
    source = registry.add_leg(session.call_id, "caller", kind=LegKind.SIP, role="caller", state="in_call")
    caller = source.bind_driver(PortDriver(registry, session, source))
    registry.attach_leg_media(session.call_id, source.leg_id, "audio", caller.port)
    registry.connection_factory = BackendFactory()
    caller_media = source.media
    closing = Gate()
    retirement = previous.retire_for_route(closing.wait)
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        assert registry.claim_endpoint(session.call_id, "desk", role="group_candidate")
        _successor_dial, destination, recipient, _grant = offered_document(
            registry, session, documents, identity="successor")
        destination_media = destination.media
        prepared = await prepare_connection(session, caller, recipient)
        prepared.commit(connected_party="Desk")
        await prepared.complete()
        receipt = prepared.receipt
        attachments = tuple(prepared.relay.media_connection.attachments)
        forward_pcm = struct.pack("<320h", *range(320))
        reverse_pcm = struct.pack("<320h", *range(-320, 0))
        caller.port.dispatch(forward_pcm, None)
        recipient.port.dispatch(reverse_pcm, None)
        assert prepared.relay.received == [forward_pcm, reverse_pcm]
        assert not closing.release.is_set() and not retirement.drain.done()
        assert source.media is caller_media and destination.media is destination_media
        assert source.driver is caller and destination.driver is recipient

        closing.release.set()
        await retirement.wait()
        await old_leg.close("repeated predecessor close")
        assert receipt.current and all(attachment.current for attachment in attachments)
        assert tuple(prepared.relay.media_connection.attachments) == attachments
        assert not caller.port.closed and not recipient.port.closed
        assert old_driver.port.closes == 1
        assert endpoints.require("desk").active_call_id == session.call_id
        caller.port.dispatch(reverse_pcm, None)
        recipient.port.dispatch(forward_pcm, None)
        assert prepared.relay.received == [forward_pcm, reverse_pcm, reverse_pcm, forward_pcm]
        assert caller.answers == 1
    finally:
        closing.release.set()
        await asyncio.gather(retirement.drain, return_exceptions=True)
        result = await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()
    assert result.errors == ()
    assert caller.port.closes == recipient.port.closes == old_driver.port.closes == 1
    assert not registry.sessions and not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
async def test_call_hangup_waits_for_the_retained_drain_exactly_once():
    registry, endpoints, session = claim_fixture()
    documents = BrowserDocuments()
    owner, _leg, driver, _grant = offered_document(registry, session, documents)
    closing = Gate()
    drains = 0

    async def physical_drain():
        nonlocal drains
        drains += 1
        await closing.wait()

    retirement = owner.retire_for_route(physical_drain)
    try:
        await asyncio.wait_for(closing.entered.wait(), 1)
        terminated = session.start_termination(TerminationIntent(TerminalReason.CANCELLED))
        await session.termination_started.wait()
        # Termination has revoked the Call; its exact physical owner remains.
        assert not owner.accepting and not driver.current()
        assert retirement.drain in session.cleanup_tasks
        assert not terminated.done() and not retirement.drain.done()
        assert drains == 1
        closing.release.set()
        result = await asyncio.wait_for(terminated, 1)
        await retirement.wait()
        assert result.errors == ()
        assert drains == driver.port.closes == 1
        assert not endpoints.require("desk").active_call_id
    finally:
        closing.release.set()
        await asyncio.gather(retirement.drain, return_exceptions=True)
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        documents.close()
    assert not registry.sessions and not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
async def test_old_closed_observation_cannot_remove_same_label_successor():
    """The SIP projection retires its captured Leg, never a reused wire label."""
    from custom_components.voip_stack.core.sip import parse_sip_uri
    from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
    from custom_components.voip_stack.drivers.sip.dial_participant import group_leg_observer
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    registry, _endpoints, session = claim_fixture()
    client = SipCallClient(local_ip="127.0.0.1", local_name="Caller",
        local_sip_port=5060, local_rtp_port=10000, call_id="reused-wire-label")

    class UnboundReservation:
        """Observe release of an unsent candidate; allocate no network ports."""

        releases = 0

        def release(self) -> None:
            self.releases += 1

    ports = UnboundReservation()
    outbound = OutboundLeg("Desk", parse_sip_uri("sip:desk@example.invalid"),
        client, ports, endpoint_id="desk", candidate_id="old")
    observe = group_leg_observer(registry, session)
    observe(outbound, "calling")
    predecessor = session.legs[client.dialog_ids.call_id]
    await predecessor.close("withdrawn")
    registry.remove_leg(session.call_id, predecessor.leg_id)
    successor = registry.add_leg(session.call_id, predecessor.leg_id,
        kind=LegKind.SIP, role="callee", endpoint_id="desk", state="in_call")
    driver = successor.bind_driver(PortDriver(registry, session, successor))
    registry.attach_leg_media(session.call_id, successor.leg_id, "audio", driver.port)
    try:
        observe(outbound, "closed")
        observe(outbound, "remote_ringing")
        observe(outbound, "in_call")
        assert session.legs[predecessor.leg_id] is successor
        assert successor.state == "in_call" and driver.current()
        assert not driver.port.closed and predecessor.closed
        assert outbound.retirement.participant is predecessor
    finally:
        await registry.shutdown()
    assert driver.port.closes == 1
    assert ports.releases == 1
