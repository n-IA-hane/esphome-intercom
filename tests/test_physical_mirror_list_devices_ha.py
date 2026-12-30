"""Native WS lists physical mirror targets independently from SIP accounts."""

from copy import deepcopy

import pytest
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, MockUser

from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.web.phone_views import phone_views
from custom_components.voip_stack.ha.web import websocket_api
from .test_account_settings_transactions_ha import account
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
    managed as managed,
    account_service_device,
    phone_record,
    phone_subentry,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def mirror_lab(managed):
    lab = managed
    await lab.controller.async_sync()
    endpoint = lab.runtime.endpoints.require(phone_record(lab).endpoint_id)
    assert endpoint.supports_ha_client and endpoint.kind.value == "sip_account"
    managed_device = account_service_device(lab)
    desk_row = await account(lab, "desk", "desk", "301")
    desk_device = async_ensure_endpoint_device(lab.hass, lab.entry,
        lab.runtime.endpoints.require("desk"), lab.runtime.endpoints)
    lab.account_entities = []
    for row, device, identity in (
        (phone_subentry(lab), managed_device, endpoint.endpoint_id),
        (desk_row, desk_device, "desk"),
    ):
        event = er.async_get(lab.hass).async_get_or_create("event", "voip_stack",
            "phone_endpoint_" + identity + "_call", config_entry=lab.entry,
            config_subentry_id=row.subentry_id, device_id=device.id)
        lab.hass.states.async_set(event.entity_id, "idle")
        lab.account_entities.append(event.entity_id)
    lab.native_entity = next(row.entity_id for row in er.async_get(lab.hass).entities.values()
        if row.device_id == lab.device.id and row.platform == "esphome")
    generic_entry = MockConfigEntry(domain="esphome", title="Temperature node", data={})
    generic_entry.add_to_hass(lab.hass)
    lab.generic_device = dr.async_get(lab.hass).async_get_or_create(
        config_entry_id=generic_entry.entry_id, identifiers={("esphome", "temperature-only")},
        name="Temperature node")
    temperature = er.async_get(lab.hass).async_get_or_create("sensor", "esphome", "temperature-only-value",
        config_entry=generic_entry, device_id=lab.generic_device.id)
    lab.hass.states.async_set(temperature.entity_id, "20")
    # Exercise the entry-installed provider and native inventory, never a fake view.
    views = phone_views(lab.hass)
    lab.account_devices = deepcopy(views.account_devices())
    assert len(lab.account_devices) == 2
    physical, = await views.physical_devices()
    assert physical["device_id"] == lab.device.id and physical["managed"]
    lab.native_physical = deepcopy(physical)
    return lab


async def connection(lab, hass_ws_client, *, native_read, native_control, account_read=True):
    user = MockUser(name="Mirror user").add_to_hass(lab.hass)
    user.mock_policy({"entities": {"entity_ids": {
        **{identity: {"read": account_read, "control": account_read} for identity in lab.account_entities},
        lab.native_entity: {"read": native_read, "control": native_control},
    }}})
    refresh = await lab.hass.auth.async_create_refresh_token(user, "http://mirror-test.local/")
    token = lab.hass.auth.async_create_access_token(refresh)
    client = await hass_ws_client(lab.hass, access_token=token)
    websocket_api.async_register_websocket_api(lab.hass)
    return client


async def request(client, request_id, command, **fields):
    await client.send_json({"id": request_id, "type": "voip_stack/" + command, **fields})
    response = await client.receive_json()
    assert response["id"] == request_id and response["success"], response
    return response["result"]


async def test_managed_ha_account_retains_its_separate_native_mirror_target(mirror_lab, hass_ws_client):
    lab = mirror_lab
    client = await connection(lab, hass_ws_client, native_read=True, native_control=True)
    result = await request(client, 1, "list_devices")
    physical, = result["physical_devices"]
    assert physical == {**lab.native_physical, "can_control": True}
    assert physical["device_id"] == lab.device.id
    assert physical["endpoint_type"] == "sip_account" and physical["managed"]
    assert physical["device_id"] not in {row["device_id"] for row in lab.account_devices}
    assert lab.generic_device.id not in {row["device_id"] for row in result["physical_devices"]}
    assert result["devices"] == [{**row, "can_control": True} for row in lab.account_devices]
    resolved = await request(client, 2, "resolve_device", device_id=lab.device.id)
    assert resolved["device"] == physical


@pytest.mark.parametrize("native_read,native_control", [(False, False), (False, True), (True, False)])
async def test_physical_mirror_permissions_use_native_entities_not_account_access(
    mirror_lab, hass_ws_client, native_read, native_control,
):
    lab = mirror_lab
    client = await connection(lab, hass_ws_client, native_read=native_read, native_control=native_control)
    result = await request(client, 1, "list_devices")
    assert result["devices"] == [{**row, "can_control": True} for row in lab.account_devices]
    if native_read:
        assert result["physical_devices"] == [{**lab.native_physical, "can_control": native_control}]
        resolved = await request(client, 2, "resolve_device", device_id=lab.device.id)
        assert resolved["device"] == result["physical_devices"][0]
    else:
        assert result["physical_devices"] == []


async def test_native_mirror_permission_does_not_grant_account_access(mirror_lab, hass_ws_client):
    lab = mirror_lab
    client = await connection(lab, hass_ws_client, native_read=True, native_control=True, account_read=False)
    result = await request(client, 1, "list_devices")
    assert result["devices"] == []
    assert result["physical_devices"] == [{**lab.native_physical, "can_control": True}]


async def test_a_reconnecting_page_learns_the_build_before_the_frontend_is_registered(mirror_lab, hass_ws_client):
    from custom_components.voip_stack.frontend import async_frontend_build
    from custom_components.voip_stack.ha.configuration.const import INTEGRATION_VERSION

    lab = mirror_lab
    client = await connection(lab, hass_ws_client, native_read=True, native_control=True)
    build = (await request(client, 1, "list_devices"))["frontend_build"]
    assert build.startswith(INTEGRATION_VERSION + "-") and build.rpartition("-")[2].isdigit()
    assert build == await async_frontend_build(lab.hass, refresh=True)
