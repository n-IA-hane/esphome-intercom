"""Retiring one ringing participation cannot release a renewed account claim."""

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.pbx.bridge.pickup_connection import PreparedIncomingPickup
from tests.test_pickup_owner import drain, pickup_fixture


@pytest.mark.asyncio
async def test_incoming_pickup_retires_only_its_captured_destination_claim():
    registry, session, _prior, source, incoming = pickup_fixture()
    target = registry.add_leg(session.call_id, "target-leg", kind=LegKind.SIP, role="callee",
                              endpoint_id="target", state="ringing")
    assert registry.claim_endpoint(session.call_id, "target", role="destination")
    session.update_participants(target_endpoint_id="target", ring_endpoint_ids=("target",))
    original = registry.endpoint_claim_receipt(session.call_id, "target")
    operation = PreparedIncomingPickup(session, incoming, target_endpoint_id="target")
    try:
        await operation.prepare()
        assert original.current and target.driver.current()
        assert registry.claim_endpoint(session.call_id, "target", role="group_candidate")
        successor = registry.endpoint_claim_receipt(session.call_id, "target")
        assert successor is not original and successor.current and not original.current
        try:
            await operation.commit()
        except PickupError:
            await operation.rollback()
        assert successor.current, "Retiring the old destination released a later account claim"
        assert registry.endpoint_claim_receipt(session.call_id, "target") is successor
        assert source.current() and not source.port.closed
    finally:
        await operation.rollback()
        if operation.retirement is not None and operation.retirement.task is not None:
            await operation.retirement.task
        await drain(registry)
    assert not session.endpoint_claims and not session.tasks and not session.cleanup_tasks
