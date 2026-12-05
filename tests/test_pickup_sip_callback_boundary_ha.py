"""Public SIP pickup callbacks preserve refusal while real PBX owners retire."""

from __future__ import annotations

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.sip.pickup import SipPickupCallbacks
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.pbx.bridge.pickup_connection import PreparedIncomingPickup

from .test_pickup_owner import drain, pickup_fixture


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("callback", ["validate", "commit"])
@pytest.mark.parametrize("revocation", ["control", "terminal"])
async def test_sip_pickup_callback_preserves_public_refusal_after_real_revocation(
    callback, revocation,
):
    registry, session, _prior, source, incoming = pickup_fixture()
    operation = PreparedIncomingPickup(session, incoming)
    accepted_contracts, records = [], []
    registry.subscribe_committed(records.append)
    adapter = SipPickupCallbacks(operation, lambda: accepted_contracts.append(incoming.leg))
    try:
        await operation.prepare()
        adapter.validate()
        picker = incoming.leg.driver
        if revocation == "control":
            session.install_conversation_control("replacement")
        else:
            await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        with pytest.raises(PickupError) as original:
            operation.validate()
        with pytest.raises(ServiceValidationError) as caught:
            if callback == "validate":
                adapter.validate()
            else:
                await adapter.commit()
        assert str(caught.value) == str(original.value)
        assert isinstance(caught.value.__cause__, PickupError)
        assert caught.value.__cause__.refusal is original.value.refusal
        assert accepted_contracts == []
        assert not operation.committed and not operation.prepared.committed
        assert not any(activity.kind.value == "picked_up"
                       for record in records for activity in record.activities)
        assert source.port.attachment is None
        await operation.rollback()
        assert not picker.current()
        assert picker.port.closes == 1
        if session.live:
            assert not source.port.closed
        assert not set(session.endpoint_claims) - {"source"}
    finally:
        await drain(registry)
    assert source.port.closes == 1 and not session.endpoint_claims
    assert not session.tasks and not session.cleanup_tasks
