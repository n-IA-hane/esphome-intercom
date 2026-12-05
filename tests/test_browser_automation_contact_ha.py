"""Browser origination to a local application keeps the caller's perspective."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.automation.automation_call import automation_call
from custom_components.voip_stack.ha.runtime.phonebook import async_refresh_directory
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT, HA_SOFTPHONE_STATE_EVENT
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state

from .test_automation_originate_ha import lab as lab, assert_call_resources_released
from .native_document_test_inputs import (
    DocumentBoundary, answer_call, begin_call, drain_tasks, exchange_pcm,
    register_documents, until,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("handled", [False, True, "video"])
async def test_account_calls_automation_contact_then_accepts_an_independent_incoming_call(
    lab, handled, hass_admin_user,
):
    """Exercise public services, native documents and the actual application owner."""
    caller = PhoneEndpoint(endpoint_id="sip:account-caller", name="Account caller",
        username="account-caller", device_id="account-caller-device", kind=EndpointKind.SIP_ACCOUNT,
        availability="available", capabilities=frozenset({"audio", "dtmf", "video"}))
    next_caller = PhoneEndpoint(endpoint_id="next-caller", name="Next caller",
        device_id="next-caller-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    for endpoint in (caller, next_caller):
        lab.runtime.endpoints.register(endpoint)
        lab.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True,
            "endpoint_id": endpoint.endpoint_id, "endpoint_kind": endpoint.kind.value}))
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone",
        title=caller.name, unique_id="phone:" + caller.endpoint_id, data={
            "name": caller.name, "kind": caller.kind.value, "username": caller.username,
            "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:caller"}],
        }))
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    assert bindings.has_binding(caller.endpoint_id)
    if handled == "video":
        from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
            CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
        lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    contact = RosterEntry("office-announcements", name="Announcements", ha_bridge=True,
        metadata={"virtual_endpoint": "automation", "automation_timeout": 30})
    store_manual_roster_entries(lab.hass, [contact])
    lab.roster.append(contact)
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    context = await register_documents(lab, (caller, next_caller), hass_admin_user,
        ("caller-browser-owner", "next-browser-owner"))
    tasks = []
    requested = asyncio.Event()
    connected = asyncio.Event()
    events, snapshots = [], []

    @callback
    def observe(event):
        data = dict(event.data)
        if event.event_type == CALL_EVENT:
            events.append(data)
            if data.get("event_type") == "automation_requested":
                requested.set()
        elif data.get("endpoint_id") == caller.endpoint_id:
            snapshots.append(data)
            if data.get("state") == "in_call":
                connected.set()

    unsubs = [lab.hass.bus.async_listen(kind, observe) for kind in (CALL_EVENT, HA_SOFTPHONE_STATE_EVENT)]
    try:
        # Registration changes rebuild the directory from saved contacts. Finish
        # that real refresh so this test cannot depend on task scheduling.
        await async_refresh_directory(lab.hass)
        session, source, command = await begin_call(lab, caller, contact.name,
            "caller-browser-owner", context, tasks, send_video=handled == "video")
        await command
        await asyncio.wait_for(requested.wait(), 2)
        state = _ha_softphone_state(lab.hass, caller.endpoint_id)
        call_id = state["call_id"]
        session = lab.calls.get_session(call_id)
        application = automation_call(lab.hass, call_id)
        assert session is not None and application is not None
        assert session.state == "ringing" and session.owner == "automation"
        assert (state["state"], state["direction"], state["role"], state["can_answer"]) == (
            "remote_ringing", "outgoing", "caller", False)
        assert snapshots and all(item["state"] != "ringing" for item in snapshots)
        requested_events = [event for event in events if event.get("event_type") == "automation_requested"]
        assert len(requested_events) == 1
        assert requested_events[0]["direction"] == "incoming"
        assert requested_events[0]["scope"] == "sip_bridge"
        assert requested_events[0]["route_kind"] == "automation"
        assert requested_events[0]["call_id"] == call_id
        assert not any(event.get("scope") == "session" and event.get("direction") == "incoming"
            for event in events)
        control, media, revision = session.control, application.media, session.revision
        with pytest.raises(ServiceValidationError, match="no longer ringing") as refused:
            await lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": caller.device_id, "call_id": call_id,
                "media_client_id": "caller-browser-owner",
            }, blocking=True, context=context)
        assert refused.value.translation_key == "call_not_ringing"
        assert (session.control, application.media, session.revision) == (control, media, revision)
        assert not application.answered and session.owner == "automation"
        if handled:
            # The receiving application may answer its admitted source.
            await application.answer()
            await asyncio.wait_for(connected.wait(), 2)
            state = _ha_softphone_state(lab.hass, caller.endpoint_id)
            assert state["state"] == "in_call" and state["direction"] == "outgoing"
            assert not state["can_answer"]
            assert application.media.invite.video_format is None
            assert source.media.frame_audio.attachment.current
        # Native account media retains its frame port, without a synthetic UAC.
        assert sip_calls.sip_client_for(lab.calls, call_id) is None
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not any(phone.invites for phone in lab.phones)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": caller.device_id, "call_id": call_id,
        }, blocking=True, context=context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        await drain_tasks(tasks)
        assert_call_resources_released(lab)

        # A subsequent independent caller still offers Answer to this account.
        remote, local = DocumentBoundary(), DocumentBoundary()
        incoming_session, _source, command = await begin_call(lab, next_caller, caller.name,
            "next-browser-owner", context, tasks, boundary=remote, receive_video=False)
        await until(lambda: _ha_softphone_state(lab.hass, caller.endpoint_id).get("state") == "ringing",
            command=command)
        incoming = _ha_softphone_state(lab.hass, caller.endpoint_id)
        assert incoming["call_id"] != call_id
        assert (incoming["state"], incoming["direction"], incoming["role"], incoming["can_answer"]) == (
            "ringing", "incoming", "callee", True)
        await answer_call(lab, incoming_session, caller, "caller-browser-owner", context, tasks,
            boundary=local, accept_video=False)
        await command
        await exchange_pcm(remote, local, 3600)
        await exchange_pcm(local, remote, -2800)
        assert _ha_softphone_state(lab.hass, caller.endpoint_id)["state"] == "in_call"
        incoming_session = lab.calls.get_session(incoming["call_id"])
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": caller.device_id, "call_id": incoming["call_id"],
        }, blocking=True, context=context)
        await asyncio.wait_for(incoming_session.terminated.wait(), 2)
        await drain_tasks(tasks)
        assert_call_resources_released(lab)
        assert not any(phone.invites for phone in lab.phones)
    finally:
        for unsubscribe in unsubs:
            unsubscribe()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await bindings.async_close()
        await drain_tasks(tasks)
