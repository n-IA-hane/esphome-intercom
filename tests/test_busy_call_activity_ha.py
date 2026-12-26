"""An authenticated caller reaching an occupied phone leaves one Activity entry."""

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.configuration.const import SIP_CALL_ENDED_EVENT
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .test_queue_call_ha import queue_lab as queue_lab, trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_busy_before_ringing_preserves_the_existing_call_and_records_the_attempt(queue_lab):
    runtime = queue_lab
    active = runtime.calls.upsert("already-talking", state="in_call", owner="bridge")
    runtime.calls.claim_endpoint(active.call_id, "bedroom0", role="destination")
    summaries = []

    @callback
    def record(event):
        summaries.append(event.data)

    remove = runtime.hass.bus.async_listen(SIP_CALL_ENDED_EVENT, record)
    client, _audio = await runtime.caller()
    try:
        result = await client.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=2)
        assert result == "busy" and client.last_sip_status_code == 486
        await runtime.hass.async_block_till_done()
        assert active.live and runtime.runtime.endpoints.require("bedroom0").active_call_id == active.call_id
        assert not runtime.phones[0].invites
        assert len(summaries) == 1
        from custom_components.voip_stack.logbook import _describe_call, _account_terminal_message

        event = summaries[0]
        assert event["state"] == "busy" and event["pbx_phase"] == "terminated"
        assert _describe_call(event)["message"].startswith("Missed call from Source to ")
        assert _account_terminal_message(event, "bedroom0") == "Missed call from Source · busy · SIP 486"
        assert event["reason"] == "busy" and event["sip_status_code"] == 486
        assert event["dest_endpoint_id"] == "bedroom0" and event["source_endpoint_id"] == "source"
        assert event["call_id"] != active.call_id
        assert runtime.calls.get_session(event["call_id"]) is None
    finally:
        remove()
        await client.close()
        await runtime.calls.terminate_call_wait(active.call_id, intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))


@pytest.mark.parametrize("route_window", [False, True])
async def test_busy_browser_destination_records_one_missed_call_on_document_retry(lab, hass_admin_user, route_window):
    from types import SimpleNamespace

    from homeassistant.exceptions import ServiceValidationError

    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.web import websocket_api
    from custom_components.voip_stack.logbook import _account_terminal_message
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from .native_document_test_inputs import connect_pair, drain_tasks, exchange_pcm, register_documents
    from .test_automation_originate_ha import assert_call_resources_released
    from .test_ha_bindings_ha import dashboard, owner
    from .test_native_route_precedence_ha import attach

    phones = tuple(PhoneEndpoint(name.lower(), name, kind=EndpointKind.SIP_ACCOUNT, username=name.lower(),
        device_id="device-" + name.lower(), availability="available", capabilities=frozenset({"audio"}))
        for name in ("Kitchen", "Tablet", "Hall"))
    for endpoint in phones:
        lab.runtime.endpoints.register(endpoint)
    dashboard(lab.hass, {"views": [{"cards": [
        {"type": "custom:voip-stack-card", "mode": "sip_account", "device_id": phone.device_id}
        for phone in phones]}]})
    bindings, _ = await owner(lab.hass, lab.runtime, config_entry(lab.hass))
    documents = ("kitchen-doc", "tablet-doc", "hall-doc")
    context = await register_documents(lab, phones, hass_admin_user, documents)
    tasks, session = [], None
    events, summaries = [], []
    observer = None
    connection = SimpleNamespace(user=hass_admin_user, subscriptions={}, send_result=lambda *args: None,
                                 send_event=lambda _id, event: events.append(event))
    websocket_api.websocket_subscribe_call_events(lab.hass, connection, {"id": 5, "include_runtime_ready": True})
    remove_summary = lab.hass.bus.async_listen(SIP_CALL_ENDED_EVENT, summaries.append)
    try:
        session, audio = await connect_pair(lab, phones[:2], documents[:2], context, tasks)
        await exchange_pcm(audio["kitchen"].socket, audio["tablet"].socket, 3020)
        data = {"device_id": phones[2].device_id, "media_client_id": documents[2],
                "request_id": "2:hall-attempt", "destination": phones[0].name}
        with pytest.raises(ServiceValidationError):
            await lab.hass.services.async_call("voip_stack", "call",
                {**data, "media_client_id": "unregistered"}, blocking=True, context=context)
        with pytest.raises(ServiceValidationError) as stale:
            await lab.hass.services.async_call("voip_stack", "call", {
                "device_id": phones[2].device_id, "media_client_id": "unregistered",
                "destination": phones[0].name}, blocking=True, context=context)
        assert stale.value.translation_key == "phone_busy"
        lab.runtime.endpoints.update("kitchen", dnd=True)
        with pytest.raises(ServiceValidationError):
            await lab.hass.services.async_call("voip_stack", "call",
                {**data, "request_id": "1:dnd"}, blocking=True, context=context)
        lab.runtime.endpoints.update("kitchen", dnd=False)
        if route_window:
            observer = await attach(lab, {"destination": "Kitchen"}, [{"event": "route_observed"}])
        for _ in range(2):
            with pytest.raises(ServiceValidationError) as error:
                await lab.hass.services.async_call("voip_stack", "call", data,
                    blocking=True, context=context, return_response=True)
            assert error.value.translation_domain == "voip_stack"
            assert error.value.translation_key == "phone_busy"
            assert error.value.translation_placeholders == {"phone": "Kitchen"}
        await lab.hass.async_block_till_done()
        missed = [e["data"] for e in events if e["event_type"] == CALL_EVENT
                  and e["data"].get("state") == "busy" and e["data"].get("pbx_phase") == "terminated"]
        assert len(missed) == len(summaries) == 1
        attempt = missed[0]
        assert attempt["caller"] == "Hall" and attempt["callee"] == "Kitchen"
        assert attempt["reason"] == "busy"
        assert attempt["source_endpoint_id"] == "hall" and attempt["dest_endpoint_id"] == "kitchen"
        assert attempt["call_id"] == summaries[0].data["call_id"] != session.call_id
        assert _account_terminal_message(summaries[0].data, "kitchen") == "Missed call from Hall · busy"
        assert attempt["generation"] > 0
        if observer:
            assert len(observer.snapshots) == 1
            assert observer.snapshots[0]["call_id"] == attempt["call_id"]
        assert not attempt.get("sip_status_code")
        assert lab.calls.get_session(attempt["call_id"]) is None
        assert not lab.runtime.endpoints.require("hall").active_call_id
        assert lab.runtime.endpoints.require("kitchen").active_call_id == session.call_id
        assert _account_state(lab.hass, "kitchen")["state"] == "in_call"
        await exchange_pcm(audio["tablet"].socket, audio["kitchen"].socket, 4050)
    finally:
        connection.subscriptions.pop(5)()
        remove_summary()
        if observer:
            observer.detach()
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": session.call_id}, blocking=True, context=context)
        await drain_tasks(tasks)
        await bindings.async_close()
    assert_call_resources_released(lab)
