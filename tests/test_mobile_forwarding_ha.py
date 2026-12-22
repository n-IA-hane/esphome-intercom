"""Linked mobile routing on the existing SIP listener and config subentry flow."""
import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.mobile import mobile_route_choices, mobile_route_usage, selected_mobile
from custom_components.voip_stack.ha.configuration.phone_flow import PhoneSubentryFlowHandler
from custom_components.voip_stack.ha.sip.mobile import mobile_resolver
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, ContactNumber
from custom_components.voip_stack.pbx.plan.routing import RouteAction

from .test_automation_originate_ha import assert_call_resources_released
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = pytest.mark.ha


def link(lab, identity="bedroom1"):
    record = phone_subentry_by_endpoint_id(lab.entry, identity)
    lab.store.update_settings(home_region="IT")
    lab.store.upsert_manual([Contact("person", "manual", "Sample", numbers=(
        ContactNumber("0212345678", label="work", preferred=True),
        ContactNumber("+39 333 123 4567", label="cell", private=True),
        ContactNumber("3331234568", label="cell", private=True),
    ), account_links=(AccountLink(lab.entry.entry_id, record.subentry_id),))])
    return record, lab.store.manual_contact("person")


async def test_account_menu_uses_only_the_chosen_mobile_after_edits(book_lab):
    lab = book_lab
    record, person = link(lab)
    cell = person.numbers[1]
    flow = PhoneSubentryFlowHandler()
    flow.hass = lab.hass
    flow.context = {"entry_id": lab.entry.entry_id, "subentry_id": record.subentry_id, "language": "en"}
    flow._reconfigure = True
    flow._get_entry = lambda: lab.entry
    flow._get_reconfigure_subentry = lambda: record
    await flow._common_schema()
    routes = flow._route_choices
    assert len(mobile_route_choices(lab.entry, lab.runtime, record.subentry_id)) == 2
    inputs = {field: next(label for label in choices if "+393331234567" in label)
              for field, choices in routes.items()}
    data, errors = flow._normalized_common(inputs, kind=EndpointKind.SIP_ACCOUNT)
    assert not errors
    policy = PhonePolicy.from_data(data["call_policy"])
    assert all(value.kind == "mobile" and value.target == cell.number_id for _, value in policy.destinations())
    assert "+393331234567" not in str(policy.as_data())
    assert policy.rekey_destinations({cell.number_id: "other"}) == policy
    lab.hass.config_entries.async_update_subentry(lab.entry, record, data={**record.data, "call_policy": policy.as_data()})
    assert mobile_route_usage(lab.entry, record.subentry_id) == {cell.number_id: 4}
    lab.store.upsert_manual([replace(person, numbers=(person.numbers[2], replace(cell, raw="+393331234569")))])
    assert selected_mobile(lab.entry, lab.runtime, "bedroom1", cell.number_id) == "+393331234569"
    lab.store.upsert_manual([replace(person, numbers=(person.numbers[2],))])
    assert not selected_mobile(lab.entry, lab.runtime, "bedroom1", cell.number_id)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_mobile_is_not_a_directory_alias_and_respects_the_account_permission(trunks, book_lab):
    lab = book_lab
    _, person = link(lab)
    endpoint = lab.runtime.endpoints.require("bedroom1")
    number_id = person.numbers[1].number_id
    resolve = mobile_resolver(lab.hass, "work")
    selected = resolve(endpoint, number_id)
    assert selected.action == RouteAction.TRUNK and selected.target == "+393331234567"
    assert selected.trunk_id == "work" and selected.entry is None
    assert resolve(lab.runtime.endpoints.require("bedroom0"), number_id).action == RouteAction.REJECT
    from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
    lab.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom1"]
    assert resolve(endpoint, number_id).action == RouteAction.REJECT
    lab.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
    lab.runtime.trunk_configs["work"]["trunk_enabled"] = False
    assert resolve(endpoint, number_id).action == RouteAction.REJECT
    lab.store.remove_manual(["person"])
    assert mobile_resolver(lab.hass)(endpoint, number_id).action == RouteAction.REJECT


@pytest.mark.parametrize("field", ["forward_route", "busy_route", "unavailable_route", "no_answer_route"])
async def test_stale_mobile_selection_never_becomes_a_public_alias_or_another_number(book_lab, field):
    lab = book_lab
    record, person = link(lab)
    flow = PhoneSubentryFlowHandler()
    flow.hass = lab.hass
    flow.context = {"entry_id": lab.entry.entry_id, "subentry_id": record.subentry_id, "language": "en"}
    flow._reconfigure = True
    flow._get_entry = lambda: lab.entry
    flow._get_reconfigure_subentry = lambda: record
    await flow._common_schema()
    choice = next(label for label in flow._route_choices[field] if "+393331234567" in label)
    lab.store.upsert_manual([replace(person, numbers=(person.numbers[2],))])
    for attempt in range(3):
        data, errors = flow._normalized_common({field: choice}, kind=EndpointKind.SIP_ACCOUNT)
        assert errors[field] == "phone_mobile_missing"
        assert "3331234567" not in str(PhonePolicy.from_data(data["call_policy"]).public_data())
        if attempt == 1:
            lab.store.upsert_manual([replace(person, numbers=(replace(person.numbers[1], number_id=""),))])
        await flow._common_schema(errors)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("slot", ["always", "busy", "unavailable", "no_answer"])
async def test_incoming_sip_mobile_route_uses_live_cell_and_releases_both_legs(trunks, book_lab, slot):
    lab = book_lab
    _, person = link(lab)
    bind_peer(lab)
    target = lab.phones[1]
    target.auto_answer = False
    changes = {"busy": {"dnd": True}, "unavailable": {"availability": "offline"}}.get(slot, {})
    lab.runtime.endpoints.update("bedroom1", **changes, policy=PhonePolicy.from_data({
        slot: {"kind": "mobile", "target": person.numbers[1].number_id}, "ringing_timeout": 1,
    }))
    caller = peer_client("UDP", caller="+390123456789")
    # Keep the originating peer separate from both simulated providers.
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        state = await caller.invite(target="bedroom1", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=4)
        assert state == "in_call"
        await asyncio.wait_for(lab.phones[0].answered.wait(), 4)
        assert len(target.invites) == int(slot == "no_answer")
        invite, = lab.phones[0].invites
        assert sip.parse_sip_uri(invite.uri).user == "+393331234567"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        await caller.terminate()
        await asyncio.wait_for(session.terminated.wait(), 4)
        assert_call_resources_released(lab)
    finally:
        if caller.dialog_ids and lab.calls.get_session(caller.dialog_ids.call_id):
            await caller.terminate()
        await caller.close()
