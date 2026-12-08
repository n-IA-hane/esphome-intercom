"""A reentrant publication cannot return a revoked pickup offer to Dial."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

import asyncio

import pytest

from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate, LegCloseMode
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission, PickupError
from custom_components.voip_stack.pbx.dial.pickup_offers import (
    PickupOfferPreparation,
    PreparedPickupOffer,
    admit_pickup_offer,
)
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from tests.support.reference_driver import ReferencePort


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", [False, True], ids=["retired", "successor-before-leg"])
async def test_pickup_publication_retirement_drains_only_the_captured_offer(successor):
    registry = CallRegistry(allow_dark_sessions=True)
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("picker", "Picker", kind=EndpointKind.BROWSER))
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("C1", state="ringing")
    dial = DialAttempt(session, offers=DocumentOffers(current=lambda _payload: True))
    admission = PickupAdmission("picker", session.token)

    async def close_admission(_reason):
        return None

    admission.install(registry, session, close=close_admission)
    preparation = PickupOfferPreparation(session, dial, admission)
    port = ReferencePort()
    inventory = []
    close_modes = []
    drain_released = asyncio.Event()
    captured = []
    retirements = []
    replacements = []
    records = []

    async def unstarted_candidate():
        raise AssertionError("A retired offer must never start signaling")

    async def close_candidate(mode):
        close_modes.append(mode)
        await port.close()

    async def drain_workers():
        await drain_released.wait()

    def retire_after_claim_publication(_record):
        receipt = admission.receiving_claim
        if receipt is None or captured:
            return
        captured.append(receipt)
        retirements.append(dial.retire_for_route(drain_workers))
        if successor:
            assert registry.claim_endpoint(session.call_id, "picker", role="group_candidate")
            replacements.append(registry.endpoint_claim_receipt(session.call_id, "picker"))

    observe_records = registry.subscribe_committed(records.append)
    observe_retirement = registry.subscribe_committed(retire_after_claim_publication)
    candidate = DialCandidate("picker-attempt", unstarted_candidate, close_candidate,
                              endpoint_id="picker")
    try:
        with pytest.raises(PickupError, match="ringing Dial changed"):
            await admit_pickup_offer(preparation, PreparedPickupOffer(candidate, port), inventory)
        assert len(captured) == len(retirements) == 1
        assert not dial.accepting and not session.legs
        assert inventory == []
        assert close_modes == [LegCloseMode.CLOSE]
        assert port.closed and port.closes == 1
        assert not captured[0].retained
        assert not any(record.activities for record in records)
        if successor:
            replacement = replacements[0]
            assert replacement is not captured[0] and replacement.current
            assert registry.endpoint_claim_receipt(session.call_id, "picker") is replacement
            assert endpoints.require("picker").active_call_id == session.call_id
        else:
            assert not session.endpoint_claims
            assert not endpoints.require("picker").active_call_id
        drain_released.set()
        await asyncio.wait_for(asyncio.shield(retirements[0].drain), 1)
        assert port.closes == 1
        if successor:
            assert replacements[0].current
    finally:
        observe_retirement()
        observe_records()
        drain_released.set()
        if retirements:
            await asyncio.gather(*(receipt.drain for receipt in retirements), return_exceptions=True)
        admission.release(registry, session)
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        await port.close()
    assert not session.tasks and not session.cleanup_tasks and not session.endpoint_claims
