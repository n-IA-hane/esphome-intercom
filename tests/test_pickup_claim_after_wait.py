"""A superseded receiving claim cannot authorize a prepared pickup after I/O."""

import asyncio

import pytest

from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.pbx.bridge.pickup_connection import PreparedIncomingPickup
from tests.support.reference_driver import Gate
from tests.test_pickup_owner import drain, pickup_fixture


@pytest.mark.asyncio
async def test_incoming_pickup_checks_exact_receiving_claim_after_media_await():
    registry, session, _prior, source, incoming = pickup_fixture()
    gate = source.acquire_gate = Gate()
    operation = PreparedIncomingPickup(session, incoming)
    task = asyncio.create_task(operation.prepare())
    try:
        await asyncio.wait_for(gate.entered.wait(), 1)
        original = registry.endpoint_claim_receipt(session.call_id, "picker")
        assert original is operation.endpoint_claim and original.current
        assert registry.claim_endpoint(session.call_id, "picker", role="group_candidate")
        successor = registry.endpoint_claim_receipt(session.call_id, "picker")
        assert successor is not original and successor.current and not original.current
        gate.release.set()
        with pytest.raises(PickupError):
            await asyncio.wait_for(task, 1)
            operation.validate()
        await operation.rollback()
        assert successor.current
        assert registry.endpoint_claim_receipt(session.call_id, "picker") is successor
        assert incoming.leg.leg_id not in session.legs
        assert incoming.leg.driver.port.closed and incoming.leg.driver.port.closes == 1
        assert source.current() and not source.port.closed and source.port.attachment is None
        assert registry.resource_for(session.call_id, "pickup") is None
    finally:
        gate.release.set()
        await asyncio.gather(task, return_exceptions=True)
        await operation.rollback()
        await drain(registry)
    assert not session.endpoint_claims and not session.tasks and not session.cleanup_tasks
