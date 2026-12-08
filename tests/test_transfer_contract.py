"""Transfer policy uses permanent drivers, including a third port technology."""

import asyncio

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module
from tests.support.reference_driver import BackendFactory, BrokenDescriptor, Gate, PortDriver

runtime = load_voip_stack_module("pbx.runtime.registry")
view_adapter = load_voip_stack_module("ha.presentation.call_snapshot")
connection = load_voip_stack_module("pbx.bridge.connection")
participation = load_voip_stack_module("pbx.bridge.participation")

transfer = load_voip_stack_module("pbx.transfer")
termination = load_voip_stack_module("pbx.call.termination")
causes = load_voip_stack_module("pbx.call.causes")


async def conversations():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    registry.capture_view_facts = view_adapter.capture_call_view
    factory = BackendFactory()
    registry.connection_factory = factory
    calls, drivers, relays = [], [], []
    for call_id in ("C1", "C2"):
        session = registry.upsert(call_id, state="in_call")
        pair = []
        for suffix, role in (("caller", "caller"), ("callee", "callee")):
            registry.observe_leg(call_id, f"{call_id}:{suffix}", kind=LegKind.SIP, role=role, state="in_call")
            leg = session.legs[f"{call_id}:{suffix}"]
            pair.append(leg.bind_driver(PortDriver(registry, session, leg)))
        prepared = await connection.prepare_participant_connection(session, *pair)
        prepared.commit()
        await prepared.complete()
        calls.append(session)
        drivers.append(pair)
        relays.append(prepared.relay)
    return registry, calls, drivers, relays, factory


def exchange(original, consultation, drivers):
    operator = participation.select_participant(original, leg_id=drivers[0][1].leg_id)
    consultation_operator = participation.select_participant(consultation,
        leg_id=drivers[1][0].leg_id)
    return transfer.attended_transfer(original, operator, consultation,
        consultation_operator=consultation_operator, authorize=lambda: True)


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_index", [0, 1], ids=["caller-retained", "callee-retained"])
@pytest.mark.parametrize("placing_trunk", ["", "consultation-line"])
async def test_third_driver_transfers_canonical_membership_and_keeps_c1_identity(retained_index, placing_trunk):
    registry, (original, consultation), drivers, old, _factory = await conversations()
    token = original.token
    original.set_routing(origin=runtime.CallOrigin(ingress="trunk", origin="trunk", inbound_trunk_id="receiving-line"))
    original.configure_policy(outbound_trunk_id="retired-line")
    drivers[1][1].leg.trunk_id = "destination-line"
    consultation.configure_policy(outbound_trunk_id=placing_trunk)
    retained, destination = drivers[0][retained_index], drivers[1][1]
    departing = drivers[0][1 - retained_index]
    try:
        outcome = await transfer.attended_transfer(original,
            participation.select_participant(original, leg_id=departing.leg_id), consultation,
            consultation_operator=participation.select_participant(consultation,
                leg_id=drivers[1][0].leg_id), authorize=lambda: True)
        assert outcome.accepted and outcome.receipt.current
        assert original.routing_origin.inbound_trunk_id == "receiving-line"
        assert original.policy.outbound_trunk_id == (placing_trunk or "destination-line")
        assert registry.get_session("C1") is original and original.owns(token)
        assert registry.control_session("C2") is None
        assert original.absorbed_call_ids == ("C2",)
        assert original.legs[retained.leg_id] is retained.leg
        assert original.legs[destination.leg_id] is destination.leg
        assert destination.session is original
        await asyncio.wait_for(consultation.terminated.wait(), 1)
        relay = outcome.receipt.connection
        retained.port.dispatch(b"retained audio", None)
        destination.port.dispatch(b"destination audio", None)
        assert relay.received == [b"retained audio", b"destination audio"]
        assert all(previous.stops == 1 for previous in old)
        assert all(item.current for item in relay.media_connection.attachments)
        assert all(driver.leg.closed for driver in (departing, drivers[1][0]))
        # A late termination report from either departing driver has no new owner.
        intent = termination.TerminationIntent(causes.TerminalReason.REMOTE_HANGUP)
        assert not await departing.report_termination(intent)
        assert not await drivers[1][0].report_termination(intent)
        assert outcome.receipt.current and original.live
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_crossed_transfers_refuse_a_second_owner_without_deadlock():
    registry, (original, consultation), drivers, old, factory = await conversations()
    factory.gate = Gate()
    first = asyncio.create_task(exchange(original, consultation, drivers))
    try:
        await factory.gate.entered.wait()
        with pytest.raises(RuntimeError, match="already owned"):
            await exchange(consultation, original, (drivers[1], drivers[0]))
        assert registry.resource_for("C1", "relay") is old[0]
        assert registry.resource_for("C2", "relay") is old[1]
        assert all(token.current for relay in old for token in relay.media_connection.attachments)
        factory.gate.release.set()
        result = await asyncio.wait_for(first, 1)
        assert result.accepted and result.receipt.current
        assert not original.executor._scopes and not consultation.executor._scopes
    finally:
        factory.gate.release.set()
        await asyncio.gather(first, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_revoked_preparation_never_adopts_the_other_conversation():
    registry, (original, consultation), drivers, old, factory = await conversations()
    factory.gate = Gate()
    pending = asyncio.create_task(exchange(original, consultation, drivers))
    try:
        await factory.gate.entered.wait()
        await original.terminate(termination.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP))
        factory.gate.release.set()
        with pytest.raises(RuntimeError):
            await pending
        assert consultation.live and not consultation.absorbed_into_call_id
        assert drivers[1][1].session is consultation
        assert registry.resource_for("C2", "relay") is old[1]
        drivers[1][0].port.dispatch(b"uninterrupted", None)
        assert old[1].received == [b"uninterrupted"]
        assert factory.prepared[-1].rollbacks == 1
    finally:
        factory.gate.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_outer_publication_failure_restores_both_memberships_and_drivers():
    registry, (original, consultation), drivers, old, _factory = await conversations()
    identities = [dict(session.legs) for session in (original, consultation)]
    prepared = transfer.PreparedTransferConnection(original,
        drivers[0][0], drivers[1][1], authorize=lambda: True)
    try:
        await prepared.prepare()
        receipt = None
        with pytest.raises(ValueError, match="descriptor snapshot"):
            with registry.state_operation():
                receipt = prepared.commit()
                original.add_resource("softphone_media:C1", BrokenDescriptor(), lambda _reason: None)
                original.state_changed()
        await prepared.rollback()
        assert receipt is not None and not receipt.current
        assert original.legs == identities[0] and consultation.legs == identities[1]
        assert drivers[1][1].session is consultation
        assert not original.absorbed_call_ids and not consultation.absorbed_into_call_id
        assert not original.executor._scopes and not consultation.executor._scopes
        for session, pair, relay in zip((original, consultation), drivers, old, strict=True):
            assert registry.resource_for(session.call_id, "relay") is relay and relay.stops == 0
            pair[0].port.dispatch(b"still connected", None)
            assert relay.received == [b"still connected"]
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_replaced_blind_transfer_operator_releases_topology_without_routing():
    """A stale same-ID Leg cannot reserve the conversation or start a Dial."""
    from dataclasses import replace
    registry, (original, consultation), drivers, relays, _ = await conversations()
    operator = drivers[0][1].leg
    stale = replace(operator)

    async def reject_unexpected_route(membership, selection):
        pytest.fail("A stale participation submitted a route")

    try:
        with pytest.raises(RuntimeError, match="no longer belongs"):
            await transfer.blind_transfer(original, stale, "222", routing=reject_unexpected_route)
        assert original.legs[operator.leg_id] is operator
        assert registry.resource_for(original.call_id, "relay") is relays[0]
        drivers[0][1].port.dispatch(b"unchanged after rejected transfer", None)
        assert relays[0].received == [b"unchanged after rejected transfer"]
        # The real next transfer must still acquire the same topology scope.
        successor = await exchange(original, consultation, drivers)
        assert successor.accepted and successor.receipt.current
    finally:
        await registry.shutdown()
