"""Private Assist forwarding through the account's stable contact link."""

import asyncio
from dataclasses import replace

import pytest
from homeassistant.core import Context

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.assist.account_commands import account_command
from custom_components.voip_stack.ha.assist.mobile_commands import self_mobile
from custom_components.voip_stack.ha.configuration.phone_config import (
    persisted_phone_policy, update_phone_policy,
)
from custom_components.voip_stack.ha.sip.linked_number import linked_number_resolver
from custom_components.voip_stack.pbx.account.phone_policy import DestinationKind, PhoneDestination
from custom_components.voip_stack.pbx.plan.routing import RouteAction
from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS

from .test_automation_originate_ha import assert_call_resources_released
from .test_mobile_forwarding_ha import book_lab as book_lab, lab as lab, link, trunks as trunks
from .test_peer_trunk_ingress_ha import bind_peer, peer_client

pytestmark = pytest.mark.ha


def _linked(lab):
    row, owner = link(lab)
    work, cell, _ = owner.numbers
    lab.store.upsert_manual([replace(owner, numbers=(work, cell))])
    assert work.preferred and cell.private
    return row, cell


def _policy(lab, row):
    return persisted_phone_policy(lab.entry.subentries[row.subentry_id].data)


@pytest.mark.parametrize("condition", ["unavailable", "busy", "no_answer", "always"])
async def test_caller_changes_one_private_mobile_rule_on_their_own_active_account(book_lab, condition):
    lab = book_lab
    row, cell = _linked(lab)
    other_slot = "busy" if condition != "busy" else "no_answer"
    update_phone_policy(lab.hass, lab.entry, "bedroom1", {
        other_slot: PhoneDestination(DestinationKind.CONTACT, "bedroom0"),
        "ringing_timeout": 23,
    })
    original = _policy(lab, row)
    registry = lab.runtime.endpoints
    registry.update("bedroom1", account_device_id="account-device", device_id="esp-hardware")
    registry.claim_call("bedroom1", "active-assist")
    lab.refresh.reset_mock()
    try:
        for enabled in (True, True, False, False):
            result = await self_mobile(lab.hass, Context(), "account-device", condition, enabled)
            assert result == {"condition": condition, "enabled": enabled}
            target = PhoneDestination(DestinationKind.MOBILE, cell.number_id) if enabled else None
            expected = replace(original, **{condition: target})
            assert _policy(lab, row) == registry.require("bedroom1").policy == expected
            assert registry.require("bedroom1").active_call_id == "active-assist"
            assert not registry.require("bedroom0").policy.requires_ha_routing
            assert cell.raw not in str(expected.as_data())
            assert cell.number_id not in str(expected.public_data())
        assert lab.refresh.await_count == 2
    finally:
        registry.release_call("bedroom1", "active-assist")


async def test_ambiguous_cells_need_an_explicit_choice_and_a_stale_choice_never_retargets(book_lab):
    lab = book_lab
    row, owner = link(lab)
    device = lab.runtime.endpoints.require("bedroom1").ha_device_id
    assert await self_mobile(lab.hass, Context(), device, "busy", True) == {"error": "mobile_ambiguous"}
    assert _policy(lab, row).busy is None
    selected = PhoneDestination(DestinationKind.MOBILE, owner.numbers[1].number_id)
    update_phone_policy(lab.hass, lab.entry, "bedroom1", {"busy": selected})
    assert await self_mobile(lab.hass, Context(), device, "busy", True) == {"condition": "busy", "enabled": True}
    assert _policy(lab, row).busy == selected
    lab.store.upsert_manual([replace(owner, numbers=(owner.numbers[2],))])
    for enabled in (True, False):
        assert await self_mobile(lab.hass, Context(), device, "busy", enabled) == {"error": "mobile_missing"}
        assert _policy(lab, row).busy == selected


@pytest.mark.parametrize("change", ["disabled", "unlinked", "work_only", "other_account"])
async def test_only_the_enabled_linked_contact_can_supply_a_mobile(book_lab, change):
    lab = book_lab
    row, owner = link(lab, "bedroom0" if change == "other_account" else "bedroom1")
    if change != "other_account":
        edits = {"disabled": {"enabled": False}, "unlinked": {"account_links": ()},
                 "work_only": {"numbers": owner.numbers[:1]}}
        lab.store.upsert_manual([replace(owner, **edits[change])])
    device = lab.runtime.endpoints.require("bedroom1").ha_device_id
    assert await self_mobile(lab.hass, Context(), device, "always", True) == {"error": "mobile_missing"}
    assert _policy(lab, row).always is None
    assert lab.runtime.endpoints.require("bedroom1").policy.always is None


@pytest.mark.parametrize("destination", [
    PhoneDestination(DestinationKind.CONTACT, "bedroom0"),
    PhoneDestination(DestinationKind.VOICEMAIL, "bedroom0"),
    PhoneDestination(DestinationKind.HANGUP),
])
async def test_assist_neither_replaces_nor_removes_an_unrelated_fallback(book_lab, destination):
    lab = book_lab
    row, _ = _linked(lab)
    update_phone_policy(lab.hass, lab.entry, "bedroom1", {"no_answer": destination})
    device = lab.runtime.endpoints.require("bedroom1").ha_device_id
    for enabled in (True, False):
        result = await self_mobile(lab.hass, Context(), device, "no_answer", enabled)
        assert result == {"error": "mobile_conflict"}
        assert _policy(lab, row).no_answer == destination


async def test_device_only_control_and_authorization_precede_mobile_disclosure(book_lab, hass_read_only_user):
    lab = book_lab
    row, _ = link(lab)
    registry = lab.runtime.endpoints
    registry.update("bedroom1", account_device_id="account-device", device_id="esp-hardware",
                    entity_ids={"sensor.bedroom1_state"})
    for device, context, condition, enabled in (
        ("account-device", Context(user_id=hass_read_only_user.id), "busy", True),
        ("account-device", Context(user_id="no-such-user"), "busy", True),
        ("account-device", None, "busy", True),
        ("account-device", Context(), "outbound_trunk_id", True),
        ("account-device", Context(), "always", "yes"),
        ("bedroom1", Context(), "always", True),
        ("esp-hardware", Context(), "always", True),
        ("", Context(), "always", True),
    ):
        assert await self_mobile(lab.hass, context, device, condition, enabled) == {"error": "mobile_failed"}
    assert not _policy(lab, row).requires_ha_routing


@pytest.mark.parametrize("change", ["device", "destination"])
async def test_permission_lookup_cannot_commit_against_a_stale_account_or_rule(
    book_lab, hass_admin_user, monkeypatch, change,
):
    lab = book_lab
    row, _ = _linked(lab)
    registry = lab.runtime.endpoints
    registry.update("bedroom1", entity_ids={"sensor.bedroom1_state"})
    device = registry.require("bedroom1").ha_device_id
    replacement = PhoneDestination(DestinationKind.CONTACT, "bedroom0")

    async def lookup(_user_id):
        if change == "device":
            registry.update("bedroom1", device_id="replaced")
            registry.update("bedroom0", device_id=device)
        else:
            update_phone_policy(lab.hass, lab.entry, "bedroom1", {"busy": replacement})
        return hass_admin_user

    monkeypatch.setattr(lab.hass.auth, "async_get_user", lookup)
    result = await self_mobile(lab.hass, Context(user_id=hass_admin_user.id), device, "busy", True)
    assert result == {"error": "mobile_failed" if change == "device" else "mobile_conflict"}
    assert _policy(lab, row).busy == (None if change == "device" else replacement)
    assert registry.require("bedroom0").policy.busy is None


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_forwarding_follows_edits_and_rechecks_outgoing_call_access(trunks, book_lab):
    lab = book_lab
    row, cell = _linked(lab)
    device = lab.runtime.endpoints.require("bedroom1").ha_device_id
    result = await self_mobile(lab.hass, Context(), device, "unavailable", True)
    assert result == {"condition": "unavailable", "enabled": True}
    endpoint = lab.runtime.endpoints.require("bedroom1")
    target = _policy(lab, row).unavailable.target
    assert target == cell.number_id
    resolve = linked_number_resolver(lab.hass, "work")
    assert resolve(endpoint, target).action == RouteAction.TRUNK
    owner = lab.store.manual_contact("person")
    lab.store.upsert_manual([replace(owner, numbers=(replace(cell, raw="+393331234569"),))])
    assert resolve(endpoint, target).target == "+393331234569"
    lab.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom1"]
    assert resolve(endpoint, target).action == RouteAction.REJECT


async def test_concurrent_edit_during_refresh_is_neither_undone_nor_confirmed(book_lab):
    lab = book_lab
    row, _ = _linked(lab)
    device = lab.runtime.endpoints.require("bedroom1").ha_device_id
    other = PhoneDestination(DestinationKind.CONTACT, "bedroom0")

    async def edit(**_kwargs):
        update_phone_policy(lab.hass, lab.entry, "bedroom1", {"busy": other})

    lab.refresh.side_effect = edit
    assert await self_mobile(lab.hass, Context(), device, "busy", True) == {"error": "mobile_failed"}
    assert _policy(lab, row).busy == other


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_unavailable_call_reaches_private_mobile_through_the_local_sip_provider(trunks, book_lab):
    lab = book_lab
    _linked(lab)
    device = lab.runtime.endpoints.require("bedroom1").ha_device_id
    result = await account_command(lab.hass, Context(), device, "self_mobile",
                                   {"condition": "unavailable", "enabled": True})
    assert result == {"condition": "unavailable", "enabled": True}
    bind_peer(lab)
    lab.runtime.endpoints.update("bedroom1", availability="offline")
    caller = peer_client("UDP", caller="+390123456789")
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
        assert not lab.phones[1].invites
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
