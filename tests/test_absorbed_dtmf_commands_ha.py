"""An absorbed public call ID is not a keypad command alias."""

from types import SimpleNamespace

import pytest
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
from custom_components.voip_stack.ha.automation.dtmf_action import async_send_dtmf
from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)


pytestmark = pytest.mark.ha


@pytest.fixture
async def absorbed_call_lab(phone_lab):
    """Compose actual HA/Call owners; this test controls only digit output I/O."""
    lab = phone_lab
    lab.calls = lab.runtime.sip
    assert lab.runtime.services.get("state_publisher").registry is lab.calls
    for endpoint_id in ("caller", "callee"):
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id, endpoint_id,
            kind=EndpointKind.SIP_ACCOUNT, username=endpoint_id,
            device_id=f"device-{endpoint_id}"))
    yield lab
    await lab.calls.shutdown()
    assert not lab.calls.sessions
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("selected", ["C1", "C2"])
@pytest.mark.parametrize("surface", ["phone", "application"])
async def test_keypad_cannot_resolve_absorbed_public_id_as_retained_wire(absorbed_call_lab, selected, surface):
    lab = absorbed_call_lab
    calls = lab.calls
    first = calls.upsert("C1", state="in_call", owner="bridge")
    second = calls.upsert("C2", state="in_call", owner="bridge")
    assert calls.claim_endpoint(first.call_id, "caller", role="source")
    assert calls.claim_endpoint(second.call_id, "callee", role="destination")
    leg = calls.add_leg("C2", "C2", kind=LegKind.SIP, role="callee", endpoint_id="callee", state="in_call")
    driver = leg.driver
    with SessionHandoff(calls, first, second):
        calls.remove_leg(second.call_id, leg.leg_id)
        first.add_leg(leg)
        calls.add_leg(first.call_id, leg.leg_id, kind=LegKind.SIP, role="callee", endpoint_id="callee", state="in_call")
        calls.transfer_endpoint_claim(second.call_id, first.call_id, "callee")
        first.absorb_consultation(second)
    await calls.request_termination(second.call_id, TerminationIntent(TerminalReason.FORWARDED))
    assert calls.resolve_session_id("C2") == "C1"
    assert calls.control_session("C2") is None
    assert first.legs[leg.leg_id] is leg and leg.driver is driver
    assert driver.session is first and driver.current()
    sent = []

    async def schedule(*args, duration_ms):
        sent.append((*args, duration_ms))
        return True

    relay = SimpleNamespace(relay_dtmf=lambda *_args, **_kwargs: False,
        schedule_dtmf=schedule, discard_output=lambda: None)
    calls.own_resource(first.call_id, "relay:C1", relay, None)
    data = {"call_id": selected, "expected_generation": first.generation,
            "digits": "1", "duration_ms": 40, "gap_ms": 0}
    if surface == "application":
        contact = RosterEntry("automation", metadata={
            "virtual_endpoint": "automation", "automation_timeout": 60})
        application = attach_automation_application(lab.hass, first, None, contact, "127.0.0.1")
        # Only the physical digit sink is controlled. The normal attachment
        # composes Automation, ApplicationCall and its exact initial receipt.
        # Publish the already answered sink under that same application's
        # control; the real action policy then validates its media receipt.
        with SessionHandoff(calls, first) as handoff:
            handoff.preserve(application, "media", "answered", "commit_receipt")
            application.media, application.answered = relay, True
            application.commit_receipt = ApplicationCommitReceipt.capture(first, application)
        assert application.policy.call.current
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
