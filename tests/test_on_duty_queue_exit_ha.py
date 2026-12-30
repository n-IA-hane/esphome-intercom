"""HA routes the original DID through an unanswered queue to just one on-duty account."""

import asyncio

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.contact_devices import (
    async_sync_automation_contact_devices, automation_contact_device_identifier, automation_contact_records,
)
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from custom_components.voip_stack.ha.sip.mobile import mobile_resolver
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.plan.routing import RouteAction

from .test_automation_originate_ha import assert_call_resources_released
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_mobile_forwarding_ha import link
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]

DID = "00990044"
MAILBOX = "voicemail+bedroom0"
DESK, SOFTPHONE = "bedroom0", "bedroom1"


def duty_automations(line_device_id, contacts):
    def flow(contact, actions, *extra):
        return {
            "alias": contact, "mode": "parallel",
            "triggers": [{"trigger": "voip_stack.call_received", "options": {"destination_device": contacts[contact]}}],
            "conditions": [
                {"condition": "voip_stack.is_call_origin", "options": {"ingress": "trunk", "trunk": line_device_id}},
                {"condition": "template", "value_template":
                    "{{ trigger.call.called_number | default('', true) == '" + DID + "' }}"},
                *extra,
            ],
            "actions": [
                {"event": "test_duty_route", "event_data": {
                    "contact": contact, "line": "{{ trigger.call.inbound_trunk_id }}",
                    "number": "did-{{ trigger.call.called_number }}",
                    "reason": "{{ trigger.call.queue_exit_reason | default('', true) }}",
                    "call_id": "{{ trigger.call.call_id }}",
                }},
                *actions,
            ],
        }

    def forward(destination, **options):
        return {"action": "voip_stack.forward",
                "data": {"destination": destination, "on_failure": "resume", **options}}

    return [
        flow("On duty", [forward("Reception")]),
        flow("Queue exit", [{"choose": [
            {"conditions": [{"condition": "state", "entity_id": "person.on_duty", "state": state}],
             "sequence": [forward(account, follow_account_forwarding=False, ringing_timeout=1)]}
            for state, account in (("home", DESK), ("not_home", SOFTPHONE))
        ], "default": [forward(MAILBOX)]}], {"condition": "or", "conditions": [
            {"condition": "voip_stack.is_queue_exit_reason", "options": {"queue_exit_reason": reason}}
            for reason in ("queue_timeout", "queue_no_agents", "queue_join_empty")
        ]}),
    ]


@pytest.fixture
async def duty_lab(book_lab, queue_lab, custom_integration_path, tmp_path):
    lab, hass = queue_lab, queue_lab.hass
    hass.config.config_dir = str(tmp_path)
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    desk = phone_subentry_by_endpoint_id(book_lab.entry, DESK)
    hass.config_entries.async_update_subentry(book_lab.entry, desk, data={
        **desk.data, "voicemail": {"enabled": True, "max_seconds": 10}})
    _, person = link(book_lab)
    mobile = {"kind": "mobile", "target": person.numbers[1].number_id}
    resolve_mobile = mobile_resolver(hass, "home")
    assert resolve_mobile(lab.runtime.endpoints.require(SOFTPHONE), mobile["target"]).action is RouteAction.TRUNK
    for identity, diversion in ((DESK, {"kind": "contact", "target": "External"}), (SOFTPHONE, mobile)):
        lab.runtime.endpoints.update(identity, policy=PhonePolicy.from_data({
            "always": diversion, "no_answer": diversion, "busy": diversion, "unavailable": diversion}))
    bind_peer(lab)
    devices = dr.async_get(hass)
    entry = book_lab.entry
    lab.lines = {key: devices.async_get_or_create(config_entry_id=entry.entry_id,
        identifiers={("voip_stack", "trunk:" + key)}, model="SIP trunk").id for key in ("remote", "work")}
    lab.runtime.trunk_configs["remote"]["trunk_did_exceptions"] = [
        {"number": number, "destination": "On duty"} for number in (DID, "00990045")]
    for key, name, extension, fallback in (
        ("duty", "On duty", "750", ""), ("exit", "Queue exit", "751", MAILBOX),
    ):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="contact", title=name, unique_id="contact:" + key,
            data={"id": key, "name": name, "extension": extension, "ha_bridge": True,
                  "metadata": {"virtual_endpoint": "automation", "automation_timeout": 1,
                               "fallback_destination": fallback}}))
    async_sync_automation_contact_devices(hass, entry)
    contacts = automation_contact_records(entry)
    lab.contacts = {row.name: devices.async_get_device_by_identifier(
        ("voip_stack", automation_contact_device_identifier(entry.entry_id, key)), entry.entry_id).id
        for key, row in contacts.items()}
    lab.roster.extend(contacts.values())
    lab.runtime.directory.replace(lab.roster)
    # Directory refreshes rebuild the queue catalog from native declarations.
    # Keep the same members and fallbacks even if a refresh runs during setup.
    queue = normalize_group_data({
        "kind": "queue", "name": "Reception", "extension": "401", "members": [DESK, SOFTPHONE],
        "policy": {"join_when": "always", "stay_when": "online", "no_agent_wait": .1, "max_wait": 1,
                   "ring_timeout": 3, "retry_delay": .1, "wrap_up": 1, "fallback_timeout": "Queue exit",
                   "fallback_no_agents": "Queue exit", "fallback_join_empty": "Queue exit"},
    }, identity=lab.identity)
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title=queue["name"], unique_id="group:" + lab.identity, data=queue))
    lab.manager.refresh()
    for phone in lab.phones:
        phone.auto_answer = False
    lab.events = []

    @callback
    def observe(event):
        lab.events.append(dict(event.data))

    remove = hass.bus.async_listen("test_duty_route", observe)
    caller = lab.peer = peer_client("UDP", caller="555")
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        yield lab
    finally:
        remove()
        if lab.calls.get_session(caller.dialog_ids.call_id) is not None:
            await caller.terminate()
        await caller.close()


async def dial(lab, presence, *, did=DID, selected_line="remote"):
    lab.hass.states.async_set("person.on_duty", presence)
    recipes = duty_automations(lab.lines[selected_line], lab.contacts)
    assert await async_setup_component(lab.hass, "automation", {"automation": recipes})
    await lab.hass.async_block_till_done()
    assert [a.state for a in lab.hass.states.async_all("automation")] == ["on", "on"]
    state = await lab.peer.invite(target=did, remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
    return await lab.peer.wait_for_final(timeout=4) if state == "ringing" else state


@pytest.mark.parametrize(("did", "selected_line"), [("00990045", "remote"), (DID, "work")])
async def test_other_did_or_line_never_starts_the_queue(duty_lab, did, selected_line):
    lab = duty_lab
    assert await dial(lab, "home", did=did, selected_line=selected_line) == "sip_480"
    await wait_until(lambda: not lab.calls.sessions)
    assert not lab.events and not lab.queue_events and not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)


async def test_same_line_and_did_without_a_queue_exit_cannot_ring_the_on_duty_account(duty_lab):
    lab = duty_lab
    lab.runtime.trunk_configs["remote"]["trunk_did_exceptions"] = [{"number": DID, "destination": "Queue exit"}]
    assert await dial(lab, "home") == "in_call"
    call_id = lab.peer.dialog_ids.call_id
    assert lab.calls.resource_for(call_id, "voicemail").policy.mailbox_id == DESK
    assert not lab.events and not lab.queue_events and not any(phone.invites for phone in lab.phones)
    await lab.peer.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.mark.parametrize(("exit_reason", "presence", "answer"), [
    ("no_agents", "home", True),
    ("no_agents", "not_home", True),
    ("timeout", "home", True),
    ("timeout", "not_home", False),
    ("join_empty", "not_home", True),
    ("join_empty", "home", False),
    ("no_agents", "unknown", False),
    ("no_agents", "unavailable", False),
])
async def test_on_duty_queue_exit_retains_original_line_and_number(duty_lab, exit_reason, presence, answer):
    lab, caller, events = duty_lab, duty_lab.peer, duty_lab.events
    queued = int(exit_reason == "timeout")
    lab.manager.agent_states[lab.identity] = dict.fromkeys((DESK, SOFTPHONE), "available" if queued else "logged_out")
    if exit_reason == "join_empty":
        lab.manager.configure(lab.identity, {"join_when": "logged_in"})
    target = {"home": 0, "not_home": 1}.get(presence)
    # A queue that rejects entry has not answered the caller yet. Only delay
    # an answer when the same phone must first miss a real queue invitation.
    if answer and not queued:
        lab.phones[target].auto_answer = True
    assert await dial(lab, presence) == "in_call", events
    call_id = caller.dialog_ids.call_id
    session = lab.calls.get_session(call_id)
    assert session.metadata["called_number"] == DID
    assert session.routing_origin.inbound_trunk_id == "remote"
    expected = {DESK: queued + int(presence == "home"), SOFTPHONE: queued + int(presence == "not_home")}
    if answer and queued:
        phone = lab.phones[target]
        async with asyncio.timeout(4):
            while len(phone.invites) <= queued and session.live and session.owner != "voicemail":
                await asyncio.sleep(.01)
        assert len(phone.invites) == queued + 1, events
        phone.answer()
    async with asyncio.timeout(6):
        while session.live and session.owner not in {"bridge", "voicemail"}:
            await asyncio.sleep(.01)
    assert session.live
    assert [(event["contact"], event["line"], event["number"], event["reason"], event["call_id"])
            for event in events] == [
        ("On duty", "remote", "did-" + DID, "", call_id),
        ("Queue exit", "remote", "did-" + DID, "queue_" + exit_reason, call_id),
    ]
    for (account, count), phone in zip(expected.items(), lab.phones, strict=True):
        assert [sip.parse_sip_uri(request.uri).user for request in phone.invites] == [account] * count
        assert sum(request.method == "CANCEL" for request in phone.requests) == count - int(phone.answered.is_set())
    mailbox = lab.calls.resource_for(call_id, "voicemail")
    if answer:
        assert mailbox is None and lab.phones[target].answered.is_set()
    else:
        assert mailbox is not None and mailbox.policy.mailbox_id == DESK
    assert not lab.manager.waiting and not lab.manager.reservations
    await caller.terminate()
    await asyncio.wait_for(session.terminated.wait(), 3)
    assert_call_resources_released(lab)
