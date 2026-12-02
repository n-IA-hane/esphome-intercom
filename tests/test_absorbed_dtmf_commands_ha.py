"""An absorbed public call ID is not a keypad command alias."""

from types import SimpleNamespace

import pytest
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.automation_call import AutomationCall
from custom_components.voip_stack.dtmf_action import async_send_dtmf
from custom_components.voip_stack.endpoint_session import SessionHandoff, TerminationIntent
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.roster import RosterEntry
from .test_local_source_runtime import local_source_lab as local_source_lab


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("selected", ["C1", "C2"])
@pytest.mark.parametrize("surface", ["phone", "application"])
async def test_keypad_cannot_resolve_absorbed_public_id_as_retained_wire(local_source_lab, selected, surface):
    lab = local_source_lab
    calls = lab.calls
    first = calls.upsert("C1", state="in_call", owner="bridge")
    second = calls.upsert("C2", state="in_call", owner="bridge")
    calls.claim_endpoint(first.call_id, "caller", role="source")
    calls.claim_endpoint(second.call_id, "callee", role="destination")
    leg = calls.add_leg("C2", "C2", role="callee", endpoint_id="callee", state="in_call")
    with SessionHandoff(calls, first, second):
        calls.remove_leg(second.call_id, leg.leg_id)
        first.add_leg(leg)
        calls.add_leg(first.call_id, leg.leg_id, role="callee", endpoint_id="callee", state="in_call")
        calls.transfer_endpoint_claim(second.call_id, first.call_id, "callee")
        first.absorb_consultation(second)
    await calls.request_termination(second.call_id, TerminationIntent(TerminalReason.FORWARDED))
    assert calls.resolve_session_id("C2") == "C1"
    assert calls.control_session("C2") is None
    sent = []

    async def schedule(*args, duration_ms):
        sent.append((*args, duration_ms))
        return True

    relay = SimpleNamespace(schedule_dtmf=schedule, discard_output=lambda: None)
    calls.own_resource(first.call_id, "relay:C1", relay, None)
    data = {"call_id": selected, "expected_generation": first.generation,
            "digits": "1", "duration_ms": 40, "gap_ms": 0}
    if surface == "application":
        contact = RosterEntry("automation", metadata={
            "virtual_endpoint": "automation", "automation_timeout": 60})
        application = AutomationCall(lab.hass, first, None, contact, "127.0.0.1",
                                     media=relay, answered=True)
        first.control.bind_application(application)
        calls.own_resource(first.call_id, "automation:C1", application, application.close)
    else:
        data["device_id"] = "device-callee"
    call = ServiceCall(lab.hass, "voip_stack", "send_dtmf", {
        **data,
    })
    if selected == "C2":
        with pytest.raises(ServiceValidationError):
            await async_send_dtmf(call)
        assert not sent
    else:
        result = await async_send_dtmf(call)
        assert result["call_id"] == "C1" and result["sent"] == 1
        assert sent == ([("left", "1", 40)] if surface == "phone" else [("1", 40)])
