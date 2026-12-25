"""Presence gates delivery while authenticated SIP contacts remain registered."""

import asyncio

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

from .browser_document_test_inputs import connect_browser
from .test_automation_originate_ha import assert_call_resources_released, dial, lab as lab
from .test_peer_trunk_ingress_ha import bind_peer, peer_client

pytestmark = pytest.mark.ha


@pytest.fixture
def presence(lab):
    entry = config_entry(lab.hass)
    row = next(item for item in entry.subentries.values() if item.unique_id == "phone:bedroom0")
    lab.hass.config_entries.async_update_subentry(entry, row, data={
        **row.data, "person": "person.owner", "follow_presence": True,
    })

    def change(state):
        lab.hass.states.async_set("person.owner", state)
        recompute_account_availability(lab.hass, "bedroom0")
        assert lab.runtime.endpoints.require("bedroom0").presence_away == (state != "home")

    change("not_home")
    return change


async def test_registered_automation_destination_does_not_ring_while_away(lab, presence):
    with pytest.raises(ServiceValidationError, match="unavailable"):
        await dial(lab, Context())
    assert not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)
    presence("home")
    context = Context()
    await dial(lab, context)
    assert len(lab.phones[0].invites) == 1
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
    assert_call_resources_released(lab)


async def test_registered_sip_and_live_document_follow_presence_and_unavailable_forwarding(lab, presence):
    bind_peer(lab)
    registrar = lab.runtime.services.get("registrar")
    contacts = registrar.registered_contacts("bedroom0")
    assert contacts
    document = connect_browser(lab.runtime, "bedroom0")
    presence("not_home")

    async def invite(expected, target="bedroom0"):
        caller = peer_client("UDP")
        try:
            state = await caller.invite(target=target, remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if state == "ringing":
                state = await caller.wait_for_final(timeout=3)
            assert caller.last_sip_status_code == expected
            if expected == 200:
                assert state == "in_call"
                await caller.terminate()
        finally:
            await caller.close()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.01)
        assert_call_resources_released(lab)
        assert registrar.registered_contacts("bedroom0") == contacts
        assert lab.runtime.browser_documents.is_current(document)

    await invite(480)
    assert not any(phone.invites for phone in lab.phones)
    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "unavailable": {"target": "bedroom1"}}))
    lab.runtime.endpoints.update("bedroom0", dnd=True)
    await invite(486)
    assert not any(phone.invites for phone in lab.phones)
    lab.runtime.endpoints.update("bedroom0", dnd=False)
    await invite(200)
    assert [len(phone.invites) for phone in lab.phones] == [0, 1]

    entry = config_entry(lab.hass)
    group = normalize_group_data({"kind": "ring", "name": "Team", "members": ["bedroom0", "bedroom1"]})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title=group["name"], unique_id="group:" + group["group_id"], data=group))
    lab.roster.extend(group_roster_entries(lab.hass, entry))
    lab.runtime.directory.replace(lab.roster)
    await invite(200, "Team")
    assert [len(phone.invites) for phone in lab.phones] == [0, 2]
    presence("home")
    await invite(200)
    assert [len(phone.invites) for phone in lab.phones] == [1, 2]


async def test_away_account_can_still_originate_and_keep_an_active_call(lab, presence):
    from .test_automation_originate_ha import PHONE_PASSWORD

    caller = peer_client("UDP", caller="bedroom0", username="bedroom0", password=PHONE_PASSWORD)
    try:
        state = await caller.invite(target="bedroom1", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=3)
        assert state == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        for location in ("home", "not_home"):
            presence(location)
            assert session.live
            assert lab.runtime.endpoints.require("bedroom0").active_call_id == session.call_id
        await caller.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
    finally:
        await caller.close()
    assert_call_resources_released(lab)


async def test_offline_agent_stays_logged_in_and_can_receive_the_waiting_call_on_return(lab, presence):
    from .test_queue_agent_blf_ha import declared_queue

    manager, _ = declared_queue(lab, ["bedroom0"])
    state = manager.get_state("support")["members"][0]
    assert state["logged_in"] and state["unavailable_reasons"] == ["offline"]
    ticket = manager.enqueue("support", "incoming", 1)
    assert manager.claim_turn(ticket) == ()
    presence("home")
    assert manager.claim_turn(ticket) == ("bedroom0",)
    manager.finish(ticket)
    assert not manager.reservations
