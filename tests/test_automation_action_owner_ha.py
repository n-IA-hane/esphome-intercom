"""Implicit call actions address the triggering account before its ESP client."""

import pytest
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.automation import automation_context
from custom_components.voip_stack.ha.composition.native_services import register_native_services
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from .test_automation_originate_ha import lab as lab
from .test_media_rtp_audit_ha import audio_path, receive_datagram
from .test_send_dtmf_action_ha import active_call


pytestmark = pytest.mark.ha


@pytest.fixture
async def triggering_call(hass, monkeypatch):
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    session = calls.upsert(
        "managed-account-owner", state="ringing", owner="automation",
        caller="Caller", callee="Receiver", route_kind="direct",
    )
    execution = automation_context.CallExecution(session.token, {
        "automation_control": "routable",
        "device_id": "esp-client-device",
        "account_device_id": "receiver-account-device",
        "endpoint_id": "receiver",
        "leg_id": "receiver-sip-leg",
    })
    monkeypatch.setattr(automation_context, "call_registry", lambda _hass: calls)
    token = automation_context.current_execution.set(execution)
    try:
        yield session, execution
    finally:
        automation_context.current_execution.reset(token)
        await calls.shutdown()


@pytest.mark.parametrize("action", [
    "forward", "answer", "decline", "hangup", "transfer", "park",
    "start_recording", "stop_recording",
])
async def test_implicit_action_selects_receiving_account(hass, triggering_call, action):
    session, _execution = triggering_call
    data = {"destination": "Reception"} if action in {"forward", "transfer"} else {}
    call = ServiceCall(hass, "voip_stack", action, data)

    bound = automation_context.bind_call_action(call)

    assert bound.data["device_id"] == "receiver-account-device"
    assert bound.data["call_id"] == session.call_id
    assert "device_id" not in call.data


@pytest.mark.parametrize("action", ["answer", "decline", "hangup"])
@pytest.mark.parametrize("control", ["routable", "observed"])
async def test_explicit_esp_selection_is_preserved(hass, triggering_call, action, control):
    _session, execution = triggering_call
    execution.snapshot["automation_control"] = control
    call = ServiceCall(hass, "voip_stack", action, {"device_id": "explicit-esp-device"})

    bound = automation_context.bind_call_action(call)

    assert bound.data["device_id"] == "explicit-esp-device"


@pytest.mark.parametrize("account_device_id", [None, ""])
async def test_action_without_account_device_keeps_hardware_fallback(
    hass, triggering_call, account_device_id,
):
    _session, execution = triggering_call
    execution.snapshot["account_device_id"] = account_device_id

    bound = automation_context.bind_call_action(
        ServiceCall(hass, "voip_stack", "forward", {"destination": "Reception"})
    )

    assert bound.data["device_id"] == "esp-client-device"


async def test_implicit_pickup_targets_receiving_account(hass, triggering_call):
    session, _execution = triggering_call

    bound = automation_context.bind_call_action(
        ServiceCall(hass, "voip_stack", "pickup", {"device_id": "pickup-account-device"})
    )

    assert bound.data["device_id"] == "pickup-account-device"
    assert bound.data["target_device_id"] == "receiver-account-device"
    assert bound.data["call_id"] == session.call_id
    assert bound.data["expected_generation"] == session.generation
    assert bound.data["leg_id"] == "receiver-sip-leg"


@pytest.mark.parametrize("selection", [
    {"target_device_id": "explicit-target-device"},
    {"slot": "701"},
])
async def test_explicit_pickup_selection_is_preserved(hass, triggering_call, selection):
    bound = automation_context.bind_call_action(
        ServiceCall(hass, "voip_stack", "pickup", {
            "device_id": "pickup-account-device", **selection,
        })
    )

    assert bound.data["device_id"] == "pickup-account-device"
    for key, value in selection.items():
        assert bound.data[key] == value
    if "slot" in selection:
        assert "target_device_id" not in bound.data


@pytest.mark.parametrize("hardware", ["esp-client-device", ""])
async def test_pickup_without_account_device_keeps_existing_fallback(
    hass, triggering_call, hardware,
):
    _session, execution = triggering_call
    execution.snapshot.pop("account_device_id")
    execution.snapshot["device_id"] = hardware

    bound = automation_context.bind_call_action(
        ServiceCall(hass, "voip_stack", "pickup", {"device_id": "pickup-account-device"})
    )

    assert bound.data["target_device_id"] == (hardware or "receiver")


@pytest.mark.parametrize("selection", [
    "account", "account_without_hardware", "hardware_fallback", "explicit", "standalone",
])
async def test_established_trigger_dtmf_uses_its_account_media(lab, monkeypatch, selection):
    """The native action reaches the existing relay and emits the negotiated RTP event."""
    await register_native_services(lab.hass)
    endpoint, session = active_call(lab)
    snapshot = {
        "automation_control": "ha_anchored",
        "device_id": "esp-client-device",
        "account_device_id": endpoint.ha_device_id,
    }
    data = {"digits": "5", "duration_ms": 80}
    if selection == "account_without_hardware":
        snapshot.pop("device_id")
    elif selection == "hardware_fallback":
        snapshot.pop("account_device_id")
        snapshot["device_id"] = endpoint.ha_device_id
    elif selection == "explicit":
        data["device_id"] = endpoint.ha_device_id
    elif selection == "standalone":
        lab.runtime.preferred_phone_device_id = endpoint.ha_device_id

    resolved = []
    original = lab.runtime.phones.resolve_source

    async def resolve_source(call, operation=None):
        resolved.append(dict(call.data))
        return await original(call, operation)

    monkeypatch.setattr(lab.runtime.phones, "resolve_source", resolve_source)
    execution = None if selection == "standalone" else automation_context.CallExecution(session.token, snapshot)
    binding = automation_context.current_execution.set(execution)
    fmt = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    try:
        async with audio_path(fmt, events=True) as (relay, _left, right, _observed):
            lab.calls.attach_relay(session.call_id, relay)
            result = await lab.hass.services.async_call(
                "voip_stack", "send_dtmf", data, blocking=True, return_response=True,
            )

            assert result == {"call_id": session.call_id, "generation": session.generation,
                              "digits": "5", "sent": 1}
            assert len(resolved) == 1
            if selection == "standalone":
                assert "device_id" not in resolved[0]
            else:
                assert resolved[0]["device_id"] == endpoint.ha_device_id
                assert resolved[0]["call_id"] == session.call_id
                assert resolved[0]["expected_generation"] == session.generation
            packet = rtp.parse_packet(await receive_datagram(right))
            assert packet.payload_type == 110 and packet.payload[0] == 5
            assert session.owner == "sip_bridge"
            assert lab.calls.resource_for(session.call_id, "relay") is relay
    finally:
        automation_context.current_execution.reset(binding)


@pytest.mark.parametrize("invalid", ["observed", "generation", "call_id"])
async def test_implicit_dtmf_rejects_foreign_or_observed_call_before_dispatch(lab, monkeypatch, invalid):
    await register_native_services(lab.hass)
    endpoint, session = active_call(lab)
    snapshot = {"automation_control": "ha_anchored", "device_id": "esp-client-device",
                "account_device_id": endpoint.ha_device_id}
    data = {"digits": "5"}
    if invalid == "observed":
        snapshot["automation_control"] = "observed"
    elif invalid == "generation":
        data["expected_generation"] = session.generation + 1
    else:
        data["call_id"] = "another-call"

    async def reject_dispatch(*args, **kwargs):
        pytest.fail("Invalid implicit keypad action reached phone dispatch")

    monkeypatch.setattr(lab.runtime.phones, "resolve_source", reject_dispatch)
    binding = automation_context.current_execution.set(
        automation_context.CallExecution(session.token, snapshot)
    )
    try:
        with pytest.raises(ServiceValidationError):
            await lab.hass.services.async_call("voip_stack", "send_dtmf", data, blocking=True)
    finally:
        automation_context.current_execution.reset(binding)
