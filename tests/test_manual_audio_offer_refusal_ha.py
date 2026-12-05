"""Unsupported trunk filters use the public call and forward failure boundaries."""

import asyncio
import socket

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core.media import offers
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config
from custom_components.voip_stack.ha.runtime.entry import sip_trunk
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from tests.native_document_test_inputs import begin_call, drain_tasks, register_documents
from tests.test_automation_originate_ha import assert_call_resources_released
from tests.test_automation_originate_ha import dial
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("origin", ["automation", "browser"])
async def test_public_call_rejects_nonproducible_trunk_filter_and_releases_resources(
    trunks, monkeypatch, hass_admin_user, origin,
):
    from homeassistant.core import Context, callback
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT

    runtime = trunks
    home = sip_trunk(runtime.hass, "home")
    available = offers.codec_available
    monkeypatch.setattr(offers, "codec_available", lambda name, *, receive=False:
        False if name == "L24" and not receive else available(name, receive=receive))
    runtime.runtime.trunk_configs["home"].update(trunk_audio_codecs=["L24"])
    home.config = trunk_client_config(runtime.runtime.trunk_configs["home"])
    data = {"destination": "External", "trunk_id": "home"}
    if origin == "browser":
        source = PhoneEndpoint("filter-browser", "Filter browser", EndpointKind.BROWSER,
            username="filter-browser", device_id="filter-browser-device", availability="available")
        runtime.runtime.endpoints.register(source)
        context = await register_documents(runtime, (source,), hass_admin_user, ("filter-document",))
        data.update(device_id=source.device_id, media_client_id="filter-document")
    else:
        context = Context()
        data["source_automation"] = "Wakeup-Caller"
    events = []

    @callback
    def observe(event):
        events.append(dict(event.data))

    unsubscribe = runtime.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        if origin == "automation":
            with pytest.raises(ServiceValidationError):
                await runtime.hass.services.async_call("voip_stack", "call", data,
                    blocking=True, return_response=True, context=context)
        else:
            try:
                response = await runtime.hass.services.async_call("voip_stack", "call", data,
                    blocking=True, return_response=True, context=context)
            except ServiceValidationError:
                pass
            else:
                # Browser Call acknowledges admission. Its later preparation
                # failure must publish the same typed terminal cause.
                call_id = response["call"]["call_id"]
                async with asyncio.timeout(3):
                    while not any(row.get("call_id") == call_id
                                  and row.get("terminal_reason") == "media_incompatible" for row in events):
                        await asyncio.sleep(0)
    finally:
        unsubscribe()
    assert not runtime.phones[0].invites
    assert not home._outbound_dialogs
    assert_call_resources_released(runtime)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_public_forward_rejects_nonproducible_trunk_filter_and_reuses_call(trunks, monkeypatch, hass_admin_user):
    runtime = trunks
    source = PhoneEndpoint("manual-codec-browser", "Manual codec browser", EndpointKind.BROWSER,
        username="manual-codec-browser", device_id="manual-codec-browser-device", availability="available")
    runtime.runtime.endpoints.register(source)
    context = await register_documents(runtime, (source,), hass_admin_user, ("manual-codec-document",))
    tasks, outcomes, pending_forwards = [], [], []
    home = sip_trunk(runtime.hass, "home")
    controller = runtime.runtime.forwarding
    forward = type(controller).forward

    async def observe(owner, *args, **kwargs):
        result = await forward(owner, *args, **kwargs)
        pending_forwards.append(result)
        return result

    monkeypatch.setattr(type(controller), "forward", observe)
    available = offers.codec_available
    monkeypatch.setattr(offers, "codec_available", lambda name, *, receive=False:
        False if name == "L24" and not receive else available(name, receive=receive))
    try:
        session, _document, started = await begin_call(runtime, source, "bedroom1", "manual-codec-document", context, tasks)
        await started
        before = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
        runtime.runtime.trunk_configs["home"].update(trunk_audio_codecs=["L24"])
        home.config = trunk_client_config(runtime.runtime.trunk_configs["home"])
        service_error = None
        try:
            await runtime.hass.services.async_call("voip_stack", "forward", {
                "device_id": source.device_id, "call_id": session.call_id,
                "destination": "External", "trunk_id": "home", "on_failure": "resume",
            }, blocking=True, context=context)
        except ServiceValidationError as error:
            service_error = type(error).__name__
        if service_error is None:
            assert pending_forwards
            outcomes.append(await asyncio.wait_for(asyncio.shield(pending_forwards[-1]), 3))
            assert outcomes and outcomes[-1].cause is TerminalReason.MEDIA_INCOMPATIBLE, outcomes
        assert not runtime.phones[0].invites
        assert not home._outbound_dialogs
        assert session.live
        after = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
        assert len(after) == len(before)
        for port in before - after:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", port))
        runtime.runtime.trunk_configs["home"].update(trunk_audio_codecs=["L16"])
        home.config = trunk_client_config(runtime.runtime.trunk_configs["home"])
        await runtime.hass.services.async_call("voip_stack", "forward", {
            "device_id": source.device_id, "call_id": session.call_id,
            "destination": "External", "trunk_id": "home", "on_failure": "resume",
        }, blocking=True, context=context)
        outcomes.append(await asyncio.wait_for(asyncio.shield(pending_forwards[-1]), 3))
        assert len(runtime.phones[0].invites) == 1
        assert session.live and session.answer_committed
        await runtime.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": session.call_id,
        }, blocking=True, context=context)
        assert not runtime.calls.sessions
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        assert_call_resources_released(runtime)
    finally:
        for session in tuple(runtime.calls.sessions.values()):
            from tests.terminal_test_inputs import legacy_intent_for
            await runtime.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_cleanup"))
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_unrelated_planning_value_error_is_not_a_media_refusal(trunks, monkeypatch):
    from homeassistant.core import Context
    from custom_components.voip_stack.ha.composition.routing import endpoint_dialing

    def broken_profile(*args, **kwargs):
        raise ValueError("injected unrelated planning defect")

    monkeypatch.setattr(endpoint_dialing, "sip_target_rtp_audio_profile", broken_profile)
    with pytest.raises(ValueError, match="injected unrelated planning defect"):
        await dial(trunks, Context(), destination="External", trunk_id="home")
    assert not trunks.phones[0].invites
    assert not trunks.calls.sessions
    assert not trunks.runtime.rtp_port_pool.snapshot().used_ports
    assert_call_resources_released(trunks)
