"""Run the documented on-call automation from one public number to its last fallback."""

from dataclasses import replace
from pathlib import Path
import re

from homeassistant.setup import async_setup_component
import pytest
import yaml

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .test_contact_book_directory_ha import book_lab as book_lab
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_mobile_forwarding_ha import link
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = pytest.mark.ha
GUIDE = Path(__file__).parents[1] / "docs" / "AUTOMATION_DIALPLAN.md"
CUSTOMER, MOBILE = "+390123456789", "+393331234567"


def recipe():
    config = next(config for block in re.findall(r"```yaml\n(.*?)```", GUIDE.read_text(), re.DOTALL)
                  if isinstance(config := yaml.safe_load(block), dict)
                  and config.get("alias") == "VoIP - Call the person on call")
    assert config["actions"][0]["data"]["ringing_timeout"] == 25
    config["actions"][0]["data"]["ringing_timeout"] = 1
    return config


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("case", "softphone", "mobile", "ending"), [
    ("online", 1, 0, "person"),
    ("lower_case_title", 1, 0, "person"),
    ("offline", 0, 1, "person"),
    ("unanswered_then_mobile", 1, 1, "person"),
    ("do_not_disturb_then_mobile", 0, 1, "person"),
    ("unanswered", 1, 0, "mailbox"),
    ("declined", 1, 0, "mailbox"),
    ("mobile_busy", 0, 1, "mailbox"),
    ("mobile_unanswered", 0, 1, "mailbox"),
    ("no_shift", 0, 0, "mailbox"),
    ("unknown_title", 0, 0, "mailbox"),
    ("do_not_disturb", 0, 0, "mailbox"),
    ("offline_without_mobile", 0, 0, "mailbox"),
])
async def test_unstaffed_queue_reaches_the_person_on_call(
    trunks, book_lab, queue_lab, custom_integration_path, tmp_path, case, softphone, mobile, ending,
):
    lab, hass = queue_lab, queue_lab.hass
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    hass.config.config_dir = str(tmp_path)
    colleague = phone_subentry_by_endpoint_id(book_lab.entry, "bedroom0")
    hass.config_entries.async_update_subentry(book_lab.entry, colleague, data={
        **colleague.data, "voicemail": {"enabled": True, "max_seconds": 10}})
    _, person = link(book_lab)
    bind_peer(lab)
    for line in ("home", "work"):
        lab.runtime.trunk_configs[line]["trunk_caller_id_policy"] = "caller"
    lab.runtime.trunk_configs["remote"].update(
        trunk_did_blocks=[{"prefix": "009900", "digits": 2, "extension_prefix": "4"}],
        trunk_did_exceptions=[{"number": "00990044", "destination": "Reception"}])
    slots = {"unanswered_then_mobile": ("no_answer",), "do_not_disturb_then_mobile": ("busy",),
             "offline_without_mobile": ()}.get(case, ("unavailable",))
    lab.runtime.endpoints.update("bedroom1", name="Alex", dnd=case.startswith("do_not_disturb"),
        **({"availability": "offline"} if case.startswith(("offline", "mobile")) else {}),
        policy=PhonePolicy.from_data({slot: {"kind": "mobile", "target": person.numbers[1].number_id}
                                      for slot in slots}))
    for index, row in enumerate(lab.roster):
        if row.name == "bedroom1" or row.metadata.get("endpoint_id") == "bedroom1":
            lab.roster[index] = replace(row, name="Alex")
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 1, "fallback_destination": "voicemail+bedroom0"}))
    lab.runtime.directory.replace(lab.roster)
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="logged_in", fallback_join_empty="On call")
    provider, alex = lab.phones
    alex.auto_answer = not case.startswith("unanswered")
    alex.final_status = 603 if case == "declined" else 200
    provider.auto_answer = case != "mobile_unanswered"
    provider.final_status = 486 if case == "mobile_busy" else 200
    # Outside a shift the calendar already shows the title of the next event.
    hass.states.async_set("calendar.on_call", "off" if case == "no_shift" else "on",
        {"message": {"unknown_title": "Holiday", "lower_case_title": "alex"}.get(case, "Alex")})
    assert await async_setup_component(hass, "automation", {"automation": [recipe()]})
    await hass.async_block_till_done()
    caller = peer_client("UDP", caller=CUSTOMER)
    caller.local_name = "Customer"
    # Both registered fixture providers already use 127.0.0.1.
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        state = await caller.invite(target="00990044", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=8)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=8)
        assert state == "in_call"
        mailbox = lab.calls.resource_for(caller.dialog_ids.call_id, "voicemail")
        assert (mailbox is not None) == (ending == "mailbox")
        assert mailbox is None or mailbox.policy.mailbox_id == "bedroom0"
        assert (len(alex.invites), len(provider.invites)) == (softphone, mobile)
        for invite in (*alex.invites, *provider.invites):
            assert invite.header("From").startswith(f'"Customer" <sip:{CUSTOMER}@')
        assert all(sip.parse_sip_uri(invite.uri).user == MOBILE for invite in provider.invites)
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await caller.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_staffed_queue_keeps_the_call(trunks, book_lab, queue_lab, custom_integration_path):
    lab, hass = queue_lab, queue_lab.hass
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_did_exceptions"] = [
        {"number": "00990044", "destination": "Reception"}]
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 1}))
    lab.runtime.directory.replace(lab.roster)
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="logged_in", fallback_join_empty="On call")
    hass.states.async_set("calendar.on_call", "on", {"message": "External"})
    assert await async_setup_component(hass, "automation", {"automation": [recipe()]})
    await hass.async_block_till_done()
    caller = peer_client("UDP", caller=CUSTOMER)
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        await caller.invite(target="00990044", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=8)
        await wait_until(lambda: any(phone.invites for phone in lab.phones))
        targets = {sip.parse_sip_uri(invite.uri).user for phone in lab.phones for invite in phone.invites}
        assert targets <= {"bedroom0", "bedroom1"}
        state = next(iter(hass.states.async_all("automation")))
        assert state.attributes["last_triggered"] is None
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    finally:
        await caller.close()
