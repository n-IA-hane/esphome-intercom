"""A document sees its own call direction, counterpart and hangup origin."""

import asyncio

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
from custom_components.voip_stack.ha.presentation.phone_state import phone_state, phone_state_observer
from custom_components.voip_stack.ha.runtime.event_types import PHONE_STATE_CHANGED
from custom_components.voip_stack.logbook import _account_activity
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .native_document_test_inputs import answer_call, begin_call, connect_pair, drain_tasks, register_documents, until
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha
DOCUMENTS = ("office-document", "kitchen-document")


async def accounts(lab, user, room=""):
    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, device_id="device-" + name,
        username=name, kind=EndpointKind.SIP_ACCOUNT, availability="available",
        conference_group=room, conference_ring=bool(room)) for name in ("Office", "Kitchen"))
    context = await register_documents(lab, phones, user, DOCUMENTS)
    return phones, context


async def hangup(lab, phone, session, context):
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": phone.device_id, "call_id": session.call_id, "expected_generation": session.generation,
    }, blocking=True, context=context)
    await asyncio.wait_for(session.terminated.wait(), 3)


@pytest.mark.parametrize("actor", [0, 1])
async def test_local_hangup_is_remote_on_the_other_account_only(lab, hass_admin_user, actor):
    phones, context = await accounts(lab, hass_admin_user)
    tasks, events = [], []
    @callback
    def observe(event):
        events.append(event.data)
    detach = lab.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        session, _ = await connect_pair(lab, phones, DOCUMENTS, context, tasks)
        await hangup(lab, phones[actor], session, context)
        assert session.terminal_reason == "local_hangup"
        assert session.termination_intent.actor_endpoint_id == phones[actor].endpoint_id
        for index, phone in enumerate(phones):
            state = _account_state(lab.hass, phone.endpoint_id)
            assert state["terminal_reason"] == ("local_hangup" if index == actor else "remote_hangup")
            terminal = [event for event in events if event.get("endpoint_id") == phone.endpoint_id
                        and event.get("terminal_reason")]
            assert terminal and terminal[-1]["terminal_reason"] == "local_hangup"
    finally:
        detach()
        await drain_tasks(tasks)


async def test_conference_invitee_keeps_incoming_room_identity_after_answer(lab, hass_admin_user):
    room = "Family"
    phones, context = await accounts(lab, hass_admin_user, room)
    tasks, events = [], []
    @callback
    def observe(event):
        if event.data.get("endpoint_id") == "Kitchen":
            events.append(event.data)
    detach = lab.hass.bus.async_listen(CALL_EVENT, observe)
    activity = []
    @callback
    def changed(event):
        if event.data.get("endpoint_id") == "Kitchen":
            activity.extend(_account_activity(event.data))
    stop = phone_state_observer(lab.hass).subscribe(lambda *_: None)
    unsubscribe = lab.hass.bus.async_listen(PHONE_STATE_CHANGED, changed)
    try:
        owner, _, command = await begin_call(lab, phones[0], room, DOCUMENTS[0], context, tasks)
        await command
        await until(lambda: _account_state(lab.hass, "Kitchen")["state"] == "ringing")
        ringing = _account_state(lab.hass, "Kitchen")
        member = lab.calls.get_session(ringing["call_id"])
        await answer_call(lab, member, phones[1], DOCUMENTS[1], context, tasks)
        active = _account_state(lab.hass, "Kitchen")
        caller = _account_state(lab.hass, "Office")
        monitor, = phone_state(lab.hass, "Kitchen")["calls"]
        await hangup(lab, phones[1], member, context)
        if owner.live:
            await hangup(lab, phones[0], owner, context)
        assert (caller["direction"], caller["peer_name"]) == ("outgoing", room)
        assert monitor["direction"] == "recipient" and monitor["peer_name"] == room
        assert not monitor["peer_endpoint_id"]
        assert active["connected_party"] == active["caller"] == room
        for state in (ringing, active, _account_state(lab.hass, "Kitchen")):
            assert (state["direction"], state["peer_name"]) == ("incoming", room)
        answered = [event for event in events if event.get("event_type") == "answered"]
        entries = _account_activity({"endpoint_id": "Kitchen", "phone": {"calls": [monitor]}, "call": answered[0]})
        assert [row["message"] for row in activity if row["phase"] == "answered"] == [
            "Incoming call from Family answered"]
        assert entries[0]["message"] == "Incoming call from Family answered"
        assert answered and all((item["direction"], item["peer_name"]) == ("incoming", room) for item in answered)
    finally:
        unsubscribe()
        stop()
        detach()
        await drain_tasks(tasks)
