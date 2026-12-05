"""Public HA actions reject a replaced Call or Dial before acting on its successor."""

import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers
from custom_components.voip_stack.ha.services import service_handlers, services
from custom_components.voip_stack.pbx.call.pending_route import PendingRoute
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


_ACTIONS = {
    "route": (service_handlers._handle_sip_route_service, {"action": "default"}),
    "select_inbound_destination": (service_handlers._handle_select_inbound_destination_service, {"destination": "bedroom1"}),
    "set_deadline": (service_handlers._handle_sip_set_deadline_service, {"phase": "ringing", "timeout": 1}),
    "cancel_deadline": (service_handlers._handle_sip_cancel_deadline_service, {}),
    "transfer": (service_handlers._handle_sip_transfer_service, {"device_id": "device-bedroom0", "destination": "bedroom1"}),
}


@pytest.mark.parametrize("service", _ACTIONS)
@pytest.mark.parametrize("stale", ["expected_generation", "dial_id"])
async def test_public_action_refuses_an_explicit_stale_occurrence(lab, service, stale):
    await services.async_register_services(lab.hass, {name: callback for name, (callback, _) in _ACTIONS.items()})
    session = lab.calls.upsert("explicit-guard", owner="router", state="ringing", source_endpoint_id="bedroom0")
    route = PendingRoute(future=asyncio.get_running_loop().create_future())
    route.publish(lab.calls, session.call_id)
    dial = DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
    values = {"call_id": session.call_id, "expected_generation": session.generation,
              "dial_id": dial.operation.operation_id, **_ACTIONS[service][1]}
    values[stale] += 1
    try:
        with pytest.raises(ServiceValidationError) as refused:
            await lab.hass.services.async_call("voip_stack", service, values, blocking=True)
        assert refused.value.translation_key == "call_changed_during_operation"
        assert not route.future.done() and lab.calls.resource_for(session.call_id, "deadline") is None
        assert session.artifacts.dial_attempt is dial and dial.operation.current
    finally:
        await dial.close()
        route.withdraw()
        if not route.future.done():
            route.future.cancel()


@pytest.mark.parametrize("service", ["route", "select_inbound_destination", "set_deadline", "cancel_deadline"])
async def test_public_action_accepts_the_exact_call_and_dial(lab, service):
    await services.async_register_services(lab.hass, {name: callback for name, (callback, _) in _ACTIONS.items()})
    session = lab.calls.upsert("matched-guard", owner="router", state="ringing")
    route = PendingRoute(future=asyncio.get_running_loop().create_future())
    route.publish(lab.calls, session.call_id)
    dial = DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
    guard = {"call_id": session.call_id, "expected_generation": session.generation, "dial_id": dial.operation.operation_id}
    try:
        if service == "cancel_deadline":
            await lab.hass.services.async_call("voip_stack", "set_deadline", {**guard, **_ACTIONS["set_deadline"][1]}, blocking=True)
            assert lab.calls.resource_for(session.call_id, "deadline") is not None
        await lab.hass.services.async_call("voip_stack", service, {**guard, **_ACTIONS[service][1]}, blocking=True)
        if service in {"route", "select_inbound_destination"}:
            choice = route.future.result()
            assert choice.action == ("forward" if service == "select_inbound_destination" else "default")
            if service == "select_inbound_destination":
                assert choice.destination == "bedroom1"
        else:
            assert (lab.calls.resource_for(session.call_id, "deadline") is None) == (service == "cancel_deadline")
    finally:
        await dial.close()
        route.withdraw()
        if not route.future.done():
            route.future.cancel()


async def test_guarded_transfer_rechecks_the_dial_after_phone_authorization(lab, monkeypatch):
    await services.async_register_services(lab.hass, {"transfer": _ACTIONS["transfer"][0]})
    session = lab.calls.upsert("transfer-guard", owner="router", state="in_call", source_endpoint_id="bedroom0")
    release = asyncio.Event()
    entered = asyncio.Event()
    resolve = lab.runtime.phones.resolve_source

    async def authorize(call):
        phone = await resolve(call)
        entered.set()
        await release.wait()
        return phone

    monkeypatch.setattr(lab.runtime.phones, "resolve_source", authorize)
    previous = DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
    successor = None
    task = asyncio.create_task(lab.hass.services.async_call("voip_stack", "transfer", {
        **_ACTIONS["transfer"][1], "call_id": session.call_id, "dial_id": previous.operation.operation_id,
        "expected_generation": session.generation,
    }, blocking=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        successor = DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
        release.set()
        with pytest.raises(ServiceValidationError) as refused:
            await task
        assert refused.value.translation_key == "call_changed_during_operation"
        assert session.artifacts.dial_attempt is successor and successor.operation.current
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await previous.close()
        if successor is not None:
            await successor.close()


async def test_a_dial_scoped_deadline_expires_without_publishing_for_a_replacement(lab):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT

    await services.async_register_services(lab.hass, {"set_deadline": _ACTIONS["set_deadline"][0]})
    session = lab.calls.upsert("timeout-guard", owner="router", state="ringing")
    previous = DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
    successor = None
    published = []

    @callback
    def observe(event):
        if event.data.get("event_type") == "ringing_timeout_requested":
            published.append(event.data)

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        await lab.hass.services.async_call("voip_stack", "set_deadline", {
            "call_id": session.call_id, "phase": "ringing", "timeout": 1, "dial_id": previous.operation.operation_id,
        }, blocking=True)
        deadline = lab.calls.resource_for(session.call_id, "deadline")
        assert deadline is not None
        successor = DialAttempt(session, offers=DocumentOffers(current=lambda _: True))
        deadline._expired()
        await asyncio.sleep(0)
        assert not published and lab.calls.resource_for(session.call_id, "deadline") is None
    finally:
        unsubscribe()
        await previous.close()
        if successor is not None:
            await successor.close()
