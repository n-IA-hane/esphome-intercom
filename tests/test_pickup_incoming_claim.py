"""Reentrant commit cannot lend a successor claim to a failed incoming pickup."""

from dataclasses import replace

import pytest

from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.pbx.bridge.pickup_connection import PreparedIncomingPickup
from tests.test_pickup_owner import drain, pickup_fixture


@pytest.mark.asyncio
async def test_incoming_pickup_rollback_preserves_claim_admitted_by_commit_observer():
    registry, session, _prior, source, incoming = pickup_fixture()
    captured = []
    replacements = []
    source_identity = (source.leg, source, source.leg.media, source.port)

    def renew_after_claim_publication(_record):
        current = registry.endpoint_claim_receipt(session.call_id, "picker")
        if current is None or captured:
            return
        captured.append(current)
        assert registry.claim_endpoint(session.call_id, "picker", role="group_candidate")
        replacements.append(registry.endpoint_claim_receipt(session.call_id, "picker"))

    failure = OSError("physical incoming contract refused")

    def reject_contract():
        raise failure

    operation = PreparedIncomingPickup(
        session, replace(incoming, prepare_contract=reject_contract)
    )
    unsubscribe = registry.subscribe_committed(renew_after_claim_publication)
    try:
        with pytest.raises((PickupError, OSError)):
            await operation.prepare()
        assert len(captured) == len(replacements) == 1
        original, successor = captured[0], replacements[0]
        assert successor is not original
        assert successor.current, "A failed pickup released the observer's successor claim"
        assert registry.endpoint_claim_receipt(session.call_id, "picker") is successor
        assert session.endpoint_claims["picker"] == "group_candidate"
        assert not original.current
        assert incoming.leg.leg_id not in session.legs
        if incoming.leg.driver is not None:
            assert incoming.leg.driver.port.closed
            assert incoming.leg.driver.port.closes == 1
        assert (source.leg, source, source.leg.media, source.port) == source_identity
        assert source.current() and not source.port.closed and source.port.attachment is None
        assert registry.resource_for(session.call_id, "pickup") is None
        await operation.rollback()
        assert successor.current
    finally:
        unsubscribe()
        await drain(registry)
    assert not session.endpoint_claims and not session.tasks and not session.cleanup_tasks
