"""One Automation contact can ring just the selected account after a queue exit."""

import asyncio
from dataclasses import replace

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .test_automation_originate_ha import assert_call_resources_released
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_local_redirect_ha import _redirect_phone
from .test_mobile_forwarding_ha import link
from .test_native_route_precedence_ha import attach
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_queue_call_ha import (
    dial_queue, lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until,
)

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.mark.parametrize(("case", "slot", "rings"), [
    ("answered", "always", 1),
    ("offline", "unavailable", 0),
    ("dnd", "busy", 0),
    ("busy", "busy", 0),
    ("sip_busy", "busy", 1),
    ("timeout", "no_answer", 1),
    ("voicemail", "no_answer", 1),
    ("redirect", "no_answer", 1),
])
async def test_queue_exit_can_try_only_the_selected_account(
    book_lab, queue_lab, case, slot, rings, tmp_path, monkeypatch,
):
    lab, hass = queue_lab, queue_lab.hass
    hass.config.config_dir = str(tmp_path)
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    for identity in ("bedroom0", "bedroom1"):
        record = phone_subentry_by_endpoint_id(book_lab.entry, identity)
        hass.config_entries.async_update_subentry(book_lab.entry, record, data={
            **record.data, "voicemail": {"enabled": True, "max_seconds": 10}})
    _, person = link(book_lab)
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_did_exceptions"] = [
        {"number": "00990044", "destination": "Reception"}]
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="logged_in", fallback_join_empty="On call")
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 1, "fallback_destination": "voicemail+bedroom0"}))
    lab.runtime.directory.replace(lab.roster)
    destination = ({"kind": "voicemail", "target": "bedroom1"} if case == "voicemail"
                   else {"kind": "mobile", "target": person.numbers[1].number_id})
    policy = PhonePolicy.from_data({slot: destination, "ringing_timeout": 30})
    endpoints = lab.runtime.endpoints
    endpoints.update("bedroom1", dnd=case == "dnd", policy=policy,
        **({"availability": "offline"} if case == "offline" else {}))
    if case == "busy":
        endpoints.claim_call("bedroom1", "another-call")
    other, selected = lab.phones
    selected.auto_answer = case not in {"timeout", "voicemail"}
    if case == "sip_busy":
        selected.final_status = 486
    port = lab.runtime.transport_config["sip_port"]
    if case == "redirect":
        _redirect_phone(monkeypatch, selected, [f"<sip:bedroom0@127.0.0.1:{port}>"])
    run = await attach(lab, {"destination": "On call"}, [{
        "action": "voip_stack.forward", "data": {
            "destination": "bedroom1", "follow_account_forwarding": False, "ringing_timeout": 1,
        },
    }], trigger_name="voip_stack.call_received")
    caller = peer_client("UDP")
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        state = await caller.invite(target="00990044", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=5)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=5)
        assert state == "in_call"
        await asyncio.gather(*run.tasks)
        event, = run.snapshots
        assert event["queue_id"] == lab.identity and event["queue_exit_reason"] == "queue_join_empty"
        assert event["inbound_trunk_id"] == "remote"
        assert not other.invites
        assert len(selected.invites) == rings
        assert all(sip.parse_sip_uri(request.uri).user == "bedroom1" for request in selected.invites)
        mailbox = lab.calls.resource_for(caller.dialog_ids.call_id, "voicemail")
        if case == "answered":
            assert selected.answered.is_set() and mailbox is None
        else:
            assert mailbox is not None and mailbox.policy.mailbox_id == "bedroom0"
        if case in {"timeout", "voicemail"}:
            assert any(request.method == "CANCEL" for request in selected.requests)
        if case == "busy":
            assert endpoints.require("bedroom1").active_call_id == "another-call"
            endpoints.release_call("bedroom1", "another-call")
        assert endpoints.require("bedroom1").policy == policy
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        assert not lab.manager.waiting and not lab.manager.reservations
        assert_call_resources_released(lab)
    finally:
        run.detach()
        await caller.close()
        await asyncio.gather(*run.tasks, return_exceptions=True)


@pytest.mark.parametrize("route", ["queue", "group"])
async def test_active_member_cannot_replace_the_queue_or_group_fallback(book_lab, queue_lab, route):
    """A direct call can reach the member's mobile. A shared offer belongs to the team."""
    lab = queue_lab
    _, person = link(book_lab)
    mobile = {"kind": "mobile", "target": person.numbers[1].number_id}
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy.from_data({
        "always": mobile, "no_answer": mobile}))
    fallback, agent = lab.phones
    agent.auto_answer = False
    if route == "queue":
        lab.manager.agent_states[lab.identity]["bedroom0"] = "logged_out"
        lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
            max_wait=1, ring_timeout=3, fallback_timeout="bedroom0")
        target = "401"
    else:
        target = "405"
        data = normalize_group_data({"kind": "ring", "name": "Support", "extension": target,
            "members": ["bedroom1"], "fallback": "bedroom0", "policy": {"overall_timeout": 1}})
        lab.hass.config_entries.async_add_subentry(book_lab.entry, ConfigSubentry(
            subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data))
        lab.roster.extend(group_roster_entries(lab.hass, book_lab.entry))
        lab.runtime.directory.replace(lab.roster)
    caller, _audio = await lab.caller()
    state = await caller.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
    await asyncio.wait_for(agent.invited.wait(), 2)
    assert not fallback.invites
    if state == "ringing":
        state = await caller.wait_for_final(timeout=4)
    assert state == "in_call"
    await wait_for_bridge(lab, caller.dialog_ids.call_id)
    assert any(request.method == "CANCEL" for request in agent.requests)
    assert [sip.parse_sip_uri(request.uri).user for request in agent.invites] == ["bedroom1"]
    assert [sip.parse_sip_uri(request.uri).user for request in fallback.invites] == ["bedroom0"]
    await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert not lab.manager.waiting and not lab.manager.reservations
    assert_call_resources_released(lab)


async def test_router_override_does_not_change_subsequent_direct_calls(book_lab, queue_lab):
    lab = queue_lab
    _, person = link(book_lab)
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy.from_data({
        "always": {"kind": "mobile", "target": person.numbers[1].number_id}}))
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "paused")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), no_agent_wait=5)
    provider, desk = lab.phones
    caller, _audio = await dial_queue(lab)
    task = await lab.runtime.forwarding.forward(call_id=caller.dialog_ids.call_id,
        destination="bedroom1", selection=DestinationSelection("bedroom1", follow_account_forwarding=False),
        ringing_timeout=20)
    assert (await asyncio.wait_for(asyncio.shield(task), 3)).status == "connected"
    assert len(desk.invites) == 1 and not provider.invites
    await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)

    direct, _audio = await lab.caller()
    state = await direct.invite(target="bedroom1", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
    if state == "ringing":
        state = await direct.wait_for_final(timeout=4)
    assert state == "in_call"
    assert len(desk.invites) == 1
    invite, = provider.invites
    assert sip.parse_sip_uri(invite.uri).user == "+393331234567"
    await direct.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
