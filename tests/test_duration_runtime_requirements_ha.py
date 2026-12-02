"""Application leaves require their stored duration instead of inventing one."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.voip_stack.call_ivr import CallIVR
from custom_components.voip_stack import parking
from custom_components.voip_stack.parking_lot import ParkingLot
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("settings", [{}, {"timeout": 47}])
async def test_parking_never_arms_a_default_residence_when_policy_is_missing(hass, monkeypatch, settings):
    registry = SipEndpointRuntime()
    registry.activate()
    session = registry.upsert("parked", state="in_call", owner="parking")
    lot = ParkingLot(("701",))
    parked = lot.reserve(session)
    subject = parking.ParkingCall(hass, session, None, parking._parking_contact(parked.slot),
        "127.0.0.1", settings=settings, lot=lot, parked=parked)
    registry.own_resource(session.call_id, f"parking:{session.call_id}", subject, lambda _reason: None)
    monkeypatch.setattr(parking.ParkingCall, "answer", AsyncMock())
    monkeypatch.setattr(lot, "arm_return", Mock(wraps=lot.arm_return))
    monkeypatch.setattr(registry, "request_termination", Mock(wraps=registry.request_termination))
    monkeypatch.setattr(parking, "call_registry", lambda _hass: registry)
    monkeypatch.setattr(parking, "publish_bridge_projection", Mock())
    try:
        await subject.run()
        if settings:
            subject.lot.arm_return.assert_called_once_with(subject.parked, 47, subject._return)
            registry.request_termination.assert_not_called()
        else:
            subject.lot.arm_return.assert_not_called()
            intent = registry.request_termination.call_args.args[1]
            assert intent.reason == "route_failed"
            assert intent.detail == "parking_failed"
            assert intent.response_status == 503
    finally:
        await lot.close()
        await registry.shutdown()


@pytest.mark.parametrize("method", ["next_digit", "collect"])
async def test_keypad_wait_requires_an_explicit_resolved_duration(method):
    ivr = CallIVR(SimpleNamespace(discard_output=Mock()), None)
    # Queue a valid reply so a hidden default cannot turn this witness into a
    # long wall-clock wait. The call must refuse an absent policy nevertheless.
    ivr.feed("#")
    with pytest.raises(TypeError, match="timeout"):
        await getattr(ivr, method)()
