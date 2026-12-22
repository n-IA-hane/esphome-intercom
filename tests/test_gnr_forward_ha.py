"""A trunk number can be rewritten by a native HA template on the same call."""

import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.const import DOMAIN
from custom_components.voip_stack.ha.configuration.phone_config import (
    phone_subentry_by_endpoint_id,
    sync_registry_from_entry,
)
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_native_route_precedence_ha import attach
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_contact_book_directory_ha import book_lab as book_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize(("number", "display", "expected"), [
    ("+393331234567", "3331234567", "Pat"),
    ("+393331234567", "00393331234567", "Pat"),
    ("3331234567", "+393331234567", "Pat"),
    ("+393331234567", "PBX name", "Pat"),
    ("+393331234567", "3331234568", "Pat"),
])
async def test_forwarded_trunk_keeps_original_number_and_resolves_secondary_mobile(
    book_lab, number, display, expected,
):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber
    from custom_components.voip_stack.ha.runtime.counterpart_display import counterpart_display

    lab = book_lab
    lab.store.update_settings(home_region="IT")
    lab.store.upsert_manual([Contact("test-client", MANUAL_SOURCE, "Pat", share_override="hide", numbers=(
        ContactNumber("0212345678", label="work", preferred=True),
        ContactNumber("3331234567", label="cell"),
    ))])
    bind_peer(lab)
    peer = peer_client("UDP", caller=number)
    peer.local_name = display
    run = await attach(lab, {"ingress": "trunk", "trunk": "remote"}, [
        {"action": "voip_stack.forward", "data": {"destination": "bedroom0"}},
    ])
    try:
        state = await peer.invite(target="0550000007", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await peer.wait_for_final(timeout=3)
        assert state == "in_call"
        await asyncio.wait_for(lab.phones[0].answered.wait(), 3)
        await asyncio.gather(*run.tasks)
        snapshot, = run.snapshots
        assert (snapshot["caller_number"], snapshot["caller_name"]) == (number, display)
        received, = lab.phones[0].invites
        assert sip.parse_sip_uri(sip.name_addr_uri(received.header("From"))).user == number
        assert sip.name_addr_display_name(received.header("From")) == expected
        session = lab.calls.get_session(peer.dialog_ids.call_id)
        assert counterpart_display(direction="incoming", caller=session.caller, display_name=display,
                                    directory=lab.runtime.directory) == expected
        await peer.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
    finally:
        run.detach()
        if peer.dialog_ids and lab.calls.get_session(peer.dialog_ids.call_id):
            await peer.terminate()
        await peer.close()
        await asyncio.gather(*run.tasks, return_exceptions=True)


@pytest.mark.parametrize("second_forward", [False, True], ids=["direct", "forward-again"])
async def test_forward_template_preserves_original_numbers_and_leading_zero(lab, second_forward):
    entry, = lab.hass.config_entries.async_entries(DOMAIN)
    phone_index = 1 if second_forward else 0
    phone = phone_subentry_by_endpoint_id(entry, f"bedroom{phone_index}")
    extension = "456" if second_forward else "007"
    lab.hass.config_entries.async_update_subentry(
        entry, phone, data={**phone.data, "extension": extension}
    )
    if second_forward:
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="contact",
            title="Range reception",
            unique_id="contact:range-reception",
            data={
                "id": "range-reception",
                "name": "Range reception",
                "extension": "007",
                "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30},
            },
        ))
    sync_registry_from_entry(lab.hass, entry)
    registrar = integration_services(lab.hass).get("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set(
        "sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)}
    )
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = f"bedroom{1 - phone_index}"
    caller_number = "+3902123456"
    called_number = "055007"
    caller = peer_client("UDP", caller=caller_number)
    runs = []
    try:
        runs.append(await attach(lab, {"ingress": "trunk"}, [
            {"condition": "template", "value_template":
                "{{ (trigger.call.called_number_raw | default('', true)) is match('^055[0-9]{3}$') }}"},
            {"action": "voip_stack.forward", "data": {"destination": "{{ trigger.call.called_number_raw[3:] }}"}},
        ]))
        if second_forward:
            runs.append(await attach(lab, {"destination": "Range reception"}, [
                {"action": "voip_stack.forward", "data": {
                    "destination": "{{ '456' if trigger.call.called_number_raw == '055007' else 'missing' }}",
                }},
            ], trigger_name="voip_stack.call_received"))

        state = await caller.invite(
            target=called_number, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3,
        )
        if state == "ringing":
            state = await caller.wait_for_final(timeout=3)
        assert state == "in_call"
        await asyncio.wait_for(lab.phones[phone_index].answered.wait(), 3)
        await asyncio.gather(*(task for run in runs for task in run.tasks))
        assert all(len(run.snapshots) == 1 for run in runs)
        snapshots = [run.snapshots[0] for run in runs]
        assert {item["call_id"] for item in snapshots} == {caller.dialog_ids.call_id}
        assert len({item["generation"] for item in snapshots}) == 1
        for item in snapshots:
            assert item["caller_number"] == caller_number
            assert item["called_number"] == item["called_number_raw"] == called_number
        invite, = lab.phones[phone_index].invites
        assert sip.parse_sip_uri(sip.name_addr_uri(invite.header("From"))).user == caller_number
        assert not lab.phones[1 - phone_index].invites
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        await caller.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
    finally:
        for run in runs:
            run.detach()
            for task in run.tasks:
                if not task.done():
                    task.cancel()
        active = lab.calls.get_session(caller.dialog_ids.call_id)
        if active is not None and active.live:
            await caller.terminate()
        await caller.close()
        await asyncio.gather(*(task for run in runs for task in run.tasks), return_exceptions=True)


def add_ringtone(lab, key):
    entry, = lab.hass.config_entries.async_entries(DOMAIN)
    row = ConfigSubentry(subentry_type="ringtone", title=key, unique_id=f"ringtone:{key}", data={
        "name": key, "alert_info": key, "media": f"media-source://media_source/local/{key}.wav",
    })
    lab.hass.config_entries.async_add_subentry(entry, row)
    return row.subentry_id


@pytest.mark.parametrize(("fallback", "personal", "next_label", "next_key"), [
    ("Support", True, "Pat - Support", "personal"),
    ("Support", False, "Pat - Support", "support"),
    ("Unlabelled", False, "Pat", "line"),
    ("bedroom1", False, "Pat", "line"),
])
async def test_keypad_group_fallback_uses_only_current_offer(book_lab, fallback, personal, next_label, next_key):
    """Observe two SIP offers from one answered menu, including a busy first team."""
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.ha.automation import automation_call
    from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

    lab = book_lab
    bind_peer(lab)
    number = "+393331234567"
    lab.store.update_settings(home_region="IT")
    lab.store.upsert_manual([Contact("test-client", MANUAL_SOURCE, "Pat", share_override="hide",
        numbers=(ContactNumber("3331234567", label="cell"),),
        ringtone_id=add_ringtone(lab, "personal") if personal else "missing-profile")])
    lab.runtime.trunk_configs["remote"].update(
        trunk_inbound_default_target="Wakeup-Caller", ringtone_id=add_ringtone(lab, "line"))
    groups = [
        {"name": "First team", "extension": "7", "members": ["bedroom0"], "fallback": fallback,
         "caller_label": "Sales", "ringtone_id": add_ringtone(lab, "sales")},
        {"name": "Support", "members": ["bedroom1"], "caller_label": "Support",
         "caller_label_position": "after", "ringtone_id": add_ringtone(lab, "support")},
        {"name": "Unlabelled", "members": ["bedroom1"]},
    ]
    for group in groups:
        data = normalize_group_data({"kind": "ring", **group})
        lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
            subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data))
    lab.roster.extend(group_roster_entries(lab.hass, lab.entry))
    lab.runtime.directory.replace(lab.roster)
    before = lab.runtime.directory.snapshot()
    lab.phones[0].final_status = 486
    run = await attach(lab, {"ingress": "trunk", "destination": "Wakeup-Caller"}, [
        {"action": "voip_stack.wait_for_dtmf", "data": {"timeout": 3, "max_digits": 1}},
        {"action": "voip_stack.forward", "data": {"use_collected_digits": True}},
    ], trigger_name="voip_stack.call_received")
    client = peer_client("UDP", caller=number)
    client.local_name = "Provider text"
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.7", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    try:
        state = await client.invite(target="0550000007", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await client.wait_for_final(timeout=3)
        assert state == "in_call"
        session = lab.calls.get_session(client.dialog_ids.call_id)
        app = automation_call.automation_call(lab.hass, session.call_id)
        async with asyncio.timeout(3):
            while app.operation is None or app.operation.get_name() != "automation-wait_for_dtmf":
                await asyncio.sleep(.01)
        assert await client.send_dtmf_info("7")
        await asyncio.wait_for(asyncio.gather(*run.tasks), 3)
        await asyncio.wait_for(lab.phones[1].answered.wait(), 3)
        async with asyncio.timeout(3):
            while session.control.application is not None:
                await asyncio.sleep(.01)
        for phone, label, key in (
            (lab.phones[0], "Sales - Pat", "personal" if personal else "sales"),
            (lab.phones[1], next_label, next_key),
        ):
            offer = phone.invites[0]
            assert sip.name_addr_display_name(offer.header("From")) == label
            assert sip.parse_sip_uri(sip.name_addr_uri(offer.header("From"))).user == number
            assert offer.header("Alert-Info") == f"<http://127.0.0.1>;info={key}"
            assert not offer.header("Answer-Mode")
        assert session.caller == "Pat"
        assert (session.metadata["caller_number"], session.metadata["caller_name"]) == (number, "Provider text")
        assert session.metadata["called_number"] == "0550000007"
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
        assert lab.runtime.directory.snapshot() == before
    finally:
        run.detach()
        await client.terminate()
        await client.close()
        await asyncio.gather(*run.tasks, return_exceptions=True)


@pytest.mark.parametrize("destination", ["bedroom1", "Support"])
async def test_blind_transfer_replaces_team_label_and_preserves_caller(
    book_lab, hass_admin_user, destination,
):
    from homeassistant.core import Context

    from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
    from .test_contact_book_directory_ha import remote
    from .test_queue_call_ha import wait_for_bridge

    lab = book_lab
    bind_peer(lab)
    number = "+393331234567"
    lab.store.replace_partition(lab.source_id, [remote(lab.source_id, "caller1", "Pat", number)])
    from homeassistant.helpers import entity_registry as er
    entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack",
        "transfer-test-phone", config_entry=lab.entry, suggested_object_id="transfer_test_phone")
    lab.runtime.endpoints.update("bedroom0", device_id="transfer-test", entity_ids=(entity.entity_id,))
    for team, member in (("Sales", "bedroom0"), ("Support", "bedroom1")):
        data = normalize_group_data({"kind": "ring", "name": team, "members": [member],
            "caller_label": team, "ringtone_id": add_ringtone(lab, team)})
        lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
            subentry_type="group", title=team, unique_id="group:" + data["group_id"], data=data))
    lab.roster.extend(group_roster_entries(lab.hass, lab.entry))
    lab.runtime.directory.replace(lab.roster)
    before = lab.runtime.directory.snapshot()
    peer = peer_client("UDP", caller=number)
    peer.local_name = "Provider text"
    try:
        state = await peer.invite(target="Sales", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await peer.wait_for_final(timeout=3)
        assert state == "in_call"
        session = lab.calls.get_session(peer.dialog_ids.call_id)
        await wait_for_bridge(lab, session.call_id)
        first = lab.phones[0].invites[0]
        assert sip.name_addr_display_name(first.header("From")) == "Sales - Pat"
        assert first.header("Alert-Info") == "<http://127.0.0.1>;info=Sales"
        result = await lab.hass.services.async_call(DOMAIN, "transfer", {
            "device_id": "transfer-test", "call_id": session.call_id, "destination": destination,
        }, blocking=True, return_response=True, context=Context(user_id=hass_admin_user.id))
        assert result["success"], result
        await asyncio.wait_for(lab.phones[1].answered.wait(), 3)
        second = lab.phones[1].invites[0]
        assert sip.name_addr_display_name(second.header("From")) == (
            "Support - Pat" if destination == "Support" else "Pat")
        assert sip.name_addr_uri(second.header("From")) == sip.name_addr_uri(first.header("From"))
        assert second.header("Alert-Info") == (
            "<http://127.0.0.1>;info=Support" if destination == "Support" else "")
        assert lab.calls.get_session(session.call_id) is session
        assert session.metadata["caller_number"] == number and session.metadata["caller_name"] == "Provider text"
        await peer.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
        assert lab.runtime.directory.snapshot() == before
    finally:
        await peer.terminate()
        await peer.close()


@pytest.mark.parametrize("enabled", [True, False])
async def test_local_contact_ringtone_follows_the_authenticated_account_not_its_name(book_lab, enabled):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, AccountLink, Contact
    from .test_queue_call_ha import wait_for_bridge
    from .test_trunk_calls_ha import sip_test_account

    lab = book_lab
    source = phone_subentry_by_endpoint_id(lab.entry, "bedroom1")
    account = sip_test_account(lab, "bedroom1")
    lab.store.upsert_manual([Contact("linked", MANUAL_SOURCE, "Personal name", enabled=enabled,
        account_links=(AccountLink(lab.entry.entry_id, source.subentry_id),),
        ringtone_id=add_ringtone(lab, "linked"))])
    client = peer_client("UDP", caller=account.username, username=account.username, password=account.password)
    client.local_name = "Office phone"
    try:
        state = await client.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if state == "ringing":
            state = await client.wait_for_final(timeout=3)
        assert state == "in_call"
        session = await wait_for_bridge(lab, client.dialog_ids.call_id)
        invite = lab.phones[0].invites[0]
        assert sip.name_addr_display_name(invite.header("From")) == "Office phone"
        assert sip.parse_sip_uri(sip.name_addr_uri(invite.header("From"))).user == account.username
        assert invite.header("Alert-Info") == ("<http://127.0.0.1>;info=linked" if enabled else "")
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
    finally:
        await client.terminate()
        await client.close()
