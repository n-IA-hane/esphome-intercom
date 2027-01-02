"""The direct number key, its lamp and the switch change one account's own line."""

import asyncio
from types import MappingProxyType
from xml.etree import ElementTree

import pytest
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.configuration.trunk_config import TRUNK_UPDATE_SIGNAL
from custom_components.voip_stack.ha.sip.direct_number import set_direct_number
from .support.ha_frontend import prepare_frontend_dependency
from .test_account_settings_transactions_ha import account
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_contacts_websocket_ha import ws as ws
from .test_dialog_info_ha import NS
from .test_group_configuration_native_ha import add_account
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path, managed as managed, phone_lab as phone_lab)
from .test_queue_agent_wire_ha import _dial_key, agents as agents
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks

pytestmark = pytest.mark.ha

BLOCK = {"trunk_did_blocks": [{"prefix": "0610203", "digits": 2, "extension_prefix": "4"}]}


def line(**values):
    return normalized_trunk_config({"trunk_enabled": True, "trunk_server": "pbx.example", "trunk_username": "line",
                                    "trunk_password": "fixture", **values})


def lines(runtime, default="main", policy="direct"):
    runtime.trunk_configs = {"main": line(), "direct": line(trunk_caller_id_policy=policy, **BLOCK)}
    runtime.default_trunk_id = default


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_the_key_toggles_only_its_own_phone_and_lights_its_lamp(agents):
    lab, _manager, peers, listener = agents
    entry, endpoints = config_entry(lab.hass), lab.runtime.endpoints
    lines(lab.runtime)
    for index, peer in enumerate(peers):
        sub = ConfigSubentry(subentry_type="phone", title=peer.username, unique_id=f"phone:sip:{peer.username}",
            data=MappingProxyType({"kind": "sip_account", "name": peer.username, "username": peer.username,
                "password": "queue-fixture-only", "extension": f"41{index}", "enabled": True,
                "call_policy": {"outbound_caller_id": f"06102031{index}"}}))
        lab.hass.config_entries.async_add_subentry(entry, sub)
        from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
        endpoints.update("sip:" + peer.username, policy=PhonePolicy.from_data(sub.data["call_policy"]))
    for peer in peers:
        peer.transport.sendto(peer.request("SUBSCRIBE", "directnumber", "lamp-" + peer.username,
            extra=(("Event", "dialog"), ("Expires", "300"), ("Accept", "application/dialog-info+xml"))), listener)
        assert (await peer.response("lamp-" + peer.username, method="SUBSCRIBE")).status_code == 200
        assert not ElementTree.fromstring((await asyncio.wait_for(peer.notifies.get(), 3)).body).findall("d:dialog", NS)
    a, b = peers

    def selected():
        return [endpoints.require("sip:" + peer.username).policy.outbound_trunk_id for peer in peers]

    for press, (expected, lamp) in enumerate((("direct", ["confirmed"]), ("", []), ("direct", ["confirmed"]))):
        await _dial_key(lab, a, listener, "directnumber", f"press-{press}", retransmit=True)
        assert selected() == [expected, ""]
        root = ElementTree.fromstring((await asyncio.wait_for(a.notifies.get(), 3)).body)
        assert [state.text for state in root.findall("d:dialog/d:state", NS)] == lamp
        assert b.notifies.empty()
    # With the direct line as the default there is nothing left to switch.
    lines(lab.runtime, default="direct")
    await _dial_key(lab, b, listener, "directnumber", "already-direct", expected=404)
    assert selected() == ["direct", ""]


@pytest.fixture
async def desk(phone_lab):
    lab = phone_lab
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                       "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(lab.hass)
    lines(lab.runtime)
    await account(lab, "desk", "desk", "410", username_source="user", call_policy={"outbound_caller_id": "061020310"})
    await account(lab, "plain", "plain", "411", username_source="user")
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, ["switch"])
    await lab.hass.async_block_till_done()
    yield lab
    await lab.hass.config_entries.async_unload_platforms(lab.entry, ["switch"])


def switch_id(lab, identity):
    return er.async_get(lab.hass).async_get_entity_id(
        "switch", "voip_stack", f"phone_endpoint_{identity}_direct_number")


async def test_the_switch_follows_the_line_and_exists_only_with_a_direct_number(desk):
    hass, runtime = desk.hass, desk.runtime
    entity = switch_id(desk, "desk")
    assert switch_id(desk, "plain") is None
    assert hass.states.get(entity).state == "off" and hass.states.get(entity).name == "Desk Use direct number"
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "on"
    assert runtime.endpoints.require("desk").policy.outbound_trunk_id == "direct"
    await hass.services.async_call("switch", "turn_off", {"entity_id": entity}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "off"
    assert runtime.endpoints.require("desk").policy.outbound_trunk_id == ""
    # Removing the number plan, or making that line the default, leaves no choice.
    for default, policy in (("direct", "direct"), ("main", "trunk")):
        lines(runtime, default, policy)
        async_dispatcher_send(hass, TRUNK_UPDATE_SIGNAL, "")
        await hass.async_block_till_done()
        assert hass.states.get(entity).state == "unavailable"
        with pytest.raises(ServiceValidationError):
            set_direct_number(hass, "desk", True)
    assert runtime.endpoints.require("desk").policy.outbound_trunk_id == ""


async def test_card_lines_report_the_default_and_where_the_direct_number_shows(ws):
    from custom_components.voip_stack.ha.web.outgoing_lines import websocket_outgoing_lines
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

    websocket_api.async_register_command(ws.hass, websocket_outgoing_lines)
    add_account(ws, "desk", extension="410")
    ws.runtime.endpoints.update("desk", entity_ids=("event.test_desk",),
                                policy=PhonePolicy.from_data({"outbound_caller_id": "061020310"}))
    for identity, title in (("main", "Main line"), ("direct", "Direct line"), ("retired", "Retired")):
        ws.hass.config_entries.async_add_subentry(ws.entry, ConfigSubentry(
            subentry_type="trunk", title=title, unique_id=f"trunk:{identity}", data=MappingProxyType({"trunk_id": identity})))
    lines(ws.runtime)

    async def ask(device="desk"):
        await ws.client.send_json_auto_id({"type": "voip_stack/outgoing_lines", "device_id": device})
        return await ws.client.receive_json()

    answer = (await ask())["result"]
    assert answer["selected"] == "main"
    assert [(line["id"], line["name"], line["direct_number"]) for line in answer["lines"]] == [
        ("direct", "Direct line", True), ("main", "Main line", False)]
    ws.runtime.endpoints.update("desk", policy=PhonePolicy.from_data(
        {"outbound_caller_id": "061020310", "outbound_trunk_id": "direct"}))
    assert (await ask())["result"]["selected"] == "direct"
    assert (await ask("missing"))["error"]["code"] == "not_found"


def test_one_call_can_keep_the_line_number(monkeypatch):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.runtime import entry as runtime_entry
    from custom_components.voip_stack.ha.sip.caller_identity import outbound_identity

    policy = SimpleNamespace(outbound_caller_id="061020310", outbound_caller_name="")
    endpoint = SimpleNamespace(policy=policy, username="desk", sip_uri_user="desk")
    call = SimpleNamespace(policy=SimpleNamespace(hide_direct_number=False))
    runtime = SimpleNamespace(endpoints=None, sip=SimpleNamespace(get_session=lambda _call: call))
    monkeypatch.setattr(runtime_entry, "runtime_data", lambda _hass: runtime)
    config = line(trunk_caller_id_policy="direct", trunk_caller_id="0610203", **BLOCK)

    def shown():
        return outbound_identity(None, config, endpoint=endpoint, caller_user="desk", source_call_id="call").user

    assert shown() == "061020310"
    call.policy.hide_direct_number = True
    assert shown() == "0610203"
