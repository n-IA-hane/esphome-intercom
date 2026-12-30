"""Managed phones through HA registries and their existing native API owner."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from .support.sip_policy import configured_registrar_policy

import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

from aioesphomeapi import DeviceInfo, UserService, UserServiceArg, UserServiceArgType
from homeassistant.components.esphome.entry_data import RuntimeEntryData
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
import pytest
from homeassistant.setup import async_setup_component

pytestmark = pytest.mark.ha


@pytest.fixture(autouse=True)
def custom_integration_path(enable_custom_integrations):
    import custom_components

    previous = custom_components.__path__
    custom_components.__path__ = [*previous, str(Path(__file__).parents[1] / "custom_components")]
    yield
    custom_components.__path__ = previous


def native_services(*, managed=True):
    string = UserServiceArgType.STRING
    integer = UserServiceArgType.INT
    boolean = UserServiceArgType.BOOL
    fields = {
        "set_ha_display_name": [("name", string)],
        "set_account": [(name, integer if name in {"port", "proxy_port", "expires"}
                         else boolean if name == "persist" else string)
                        for name in ("account_id", "registrar", "port", "domain", "username",
                                     "password", "auth_username", "proxy", "proxy_port",
                                     "transport", "expires", "persist")],
        "register_account": [("account_id", string)],
        "answer_call": [], "decline_call": [("reason", string)], "hangup_call": [],
    }
    if managed:
        fields["register_ha_account"] = []
    fields["start_call_on_line"] = [("dest", string), ("line", string),
        ("send_video", boolean), ("receive_video", boolean)]
    return {key: UserService(name=name, key=key,
                            args=[UserServiceArg(name=arg, type=kind) for arg, kind in args])
            for key, (name, args) in enumerate(fields.items(), 1)}


@pytest.fixture
async def phone_lab(hass):
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipRegistrar

    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config

    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({
        "initial_phone_created": True, "advertise_host": "127.0.0.1"}))
    entry.add_to_hass(hass)
    hass.data.setdefault("voip_stack", {})
    endpoints = EndpointRegistry()
    calls = CallRegistry(allow_dark_sessions=True)
    def registration_changed(username, _registered):
        from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability

        endpoint = endpoints.by_username(username)
        if endpoint is not None:
            recompute_account_availability(hass, endpoint.endpoint_id)

    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=False, accounts=[], local_ip="127.0.0.1", local_sip_port=5060,
        on_registration_change=registration_changed)
    calls.activate()
    entry.runtime_data = VoipStackRuntime(transport_config={**entry_transport_config(entry), "sip_port": 5060,
        "rtp_port": 40000, "advertise_host": "127.0.0.1"}, assist_config={},
        trunk_config={}, endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints), sip=calls)
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    compose_call_runtime(hass, entry.runtime_data)
    _integration_services(hass).attach("registrar", registrar)
    native = MockConfigEntry(domain="esphome", title="Technical name", data={
        "host": "127.0.0.2", "device_name": "phone_node"})
    native.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=native.entry_id,
        identifiers={("esphome", "84c7bb000001")},
        connections={(dr.CONNECTION_NETWORK_MAC, "84:c7:bb:00:00:01")}, name="Ingresso")
    sent, events = [], []
    gate = SimpleNamespace(entered=None, release=None)

    async def execute_service(service, data):
        sent.append((service.name, dict(data)))
        if gate.entered is not None:
            gate.entered.set()
            await gate.release.wait()

    native.runtime_data = RuntimeEntryData(entry_id=native.entry_id, title=native.title,
        client=SimpleNamespace(is_connected=True, execute_service=execute_service), store=MagicMock(),
        device_info=DeviceInfo(name="phone_node", friendly_name="Ingresso", mac_address="84:C7:BB:00:00:01"),
        services=native_services(), available=True)
    native.runtime_data.first_connect_done.set()
    state_entity = er.async_get(hass).async_get_or_create(
        "sensor", "esphome", "84c7bb000001-voip_state", config_entry=native,
        device_id=device.id, suggested_object_id="phone_node_voip_state")
    hass.states.async_set(state_entity.entity_id, "idle")
    @callback
    def record_service_event(event):
        # This is a nonblocking receipt observer. An undecorated listener is
        # dispatched to an executor and can still be pending after the native
        # service has completed, making the command/event assertions race.
        events.append(dict(event.data))

    unsub = hass.bus.async_listen("call_service", record_service_event)
    lab = SimpleNamespace(hass=hass, entry=entry, native=native, device=device,
        registrar=registrar, runtime=entry.runtime_data, sent=sent, events=events, gate=gate)
    yield lab
    if gate.release is not None:
        gate.release.set()
    phone_services = getattr(entry.runtime_data, "phone_services", None)
    if phone_services is not None:
        await phone_services.async_close()
    owner = getattr(entry.runtime_data, "phone_provisioning", None)
    if owner is not None:
        await owner.async_close()
    if entry.runtime_data.sip is not None:
        await entry.runtime_data.sip.shutdown()
    from custom_components.voip_stack.ha.runtime.tasks import cancel_runtime_tasks
    await cancel_runtime_tasks(hass)
    unsub()


async def test_setup_entry_provisions_device_name_on_existing_native_owner(phone_lab, monkeypatch, socket_enabled):
    """The integration setup hook, rather than a test-only provisioner, must run."""
    from custom_components.voip_stack.ha.composition import integration as voip_stack
    from custom_components.voip_stack.ha.composition import mailbox as mailbox_observers

    lab = phone_lab
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_services": {"listen_host": "127.0.0.1", "ldap_port": 0}})
    for name in ("_async_setup_shared", "_async_apply_assist_intents", "_async_start_sip_trunk",
                 "_initialize_directory"):
        monkeypatch.setattr(voip_stack, name, AsyncMock())
    monkeypatch.setattr(mailbox_observers, "async_setup_mailboxes", AsyncMock())
    monkeypatch.setattr(lab.hass.config_entries, "async_forward_entry_setups", AsyncMock())

    async def start(_hass):
        from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
        owner = CallRegistry(allow_dark_sessions=True)
        _integration_services(lab.hass).attach('registrar', lab.registrar)
        owner.activate()
        lab.entry.runtime_data.sip = owner
        return True

    monkeypatch.setattr(voip_stack, "_async_start_sip_endpoint", start)
    assert await async_setup_component(lab.hass, "http", {})
    assert await voip_stack.async_setup_entry(lab.hass, lab.entry)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    pbx_rows = [row for row in lab.entry.subentries.values() if row.subentry_type == "pbx"]
    assert len(pbx_rows) == 1
    pbx = dr.async_get(lab.hass).async_get_device_by_identifier(
        ("voip_stack", lab.entry.entry_id), lab.entry.entry_id)
    assert pbx is not None and pbx.config_subentry_id == pbx_rows[0].subentry_id
    account = phone_subentry(lab)
    assert set(lab.entry.subentries) == {account.subentry_id, pbx_rows[0].subentry_id}
    assert account.data["username"] == "Ingresso" and "managed_esphome_phones" not in lab.entry.data
    assert [name for name, _data in lab.sent] == [
        "set_ha_display_name", "set_account", "register_ha_account"]
    assert lab.events == []
    assert len(dr.async_get(lab.hass).devices) == 3
    account_service_device(lab)


@pytest.fixture
async def managed(phone_lab):
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
    lab = phone_lab
    lab.controller = EspHomeProvisioner(lab.hass, lab.entry)
    lab.runtime.phone_provisioning = lab.controller
    return lab


async def drain_provisioning(lab, owner):
    """Wait for the captured coordinator's scheduled continuation, without replacing it."""
    assert lab.runtime.phone_provisioning is owner
    task = owner._task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), 2)
    assert lab.runtime.phone_provisioning is owner and owner._task is task
    assert task.done() and not task.cancelled()


def phone_record(lab):
    from custom_components.voip_stack.ha.configuration.managed_phones import managed_records
    return managed_records(lab.entry)[lab.device.id]


def phone_subentry(lab):
    from custom_components.voip_stack.ha.configuration.managed_phones import managed_account_subentries
    return managed_account_subentries(lab.entry)[lab.device.id]


def account_service_device(lab):
    phone = phone_record(lab)
    devices = dr.async_get(lab.hass)
    service = devices.async_get_device_by_identifier(
        ("voip_stack", "phone_endpoint:" + phone.endpoint_id), lab.entry.entry_id)
    hardware = devices.async_get(lab.device.id)
    assert service and hardware and service.id != hardware.id
    assert hardware.config_entry_id == phone.origin_entry_id and hardware.config_subentry_id is None
    assert service.config_subentry_id == phone_subentry(lab).subentry_id
    assert service.entry_type is dr.DeviceEntryType.SERVICE and service.model == "SIP account"
    assert service.configuration_url == f"homeassistant://config/devices/device/{hardware.id}"
    assert not service.connections
    return service


async def test_idle_camera_action_does_not_write_or_repeat_managed_enrollment(managed, monkeypatch):
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings
    from custom_components.voip_stack.ha.device import esphome_provisioning

    lab = managed
    _add_phone_subentry(lab.hass, lab.entry, title="Camera", data={"kind": "sip_account",
        "username": "camera", "name": "Camera", "password": "fixture-camera-password", "send_video": False})
    sync_registry_from_entry(lab.hass, lab.entry)
    lab.controller.start()
    await drain_provisioning(lab, lab.controller)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    sync = MagicMock(wraps=esphome_provisioning.sync_registry_from_entry)
    enrollment = AsyncMock(wraps=lab.controller.async_sync)
    monkeypatch.setattr(esphome_provisioning, "sync_registry_from_entry", sync)
    monkeypatch.setattr(lab.controller, "async_sync", enrollment)
    lab.sent.clear()
    before = {key: deepcopy(row.as_dict()) for key, row in lab.entry.subentries.items()}
    endpoint_before = lab.runtime.endpoints.require("camera")
    store_before = deepcopy(lab.runtime.browser_phone_states.get("camera"))
    for enabled in (True, False):
        # Camera actions require an admitted active client, even when setting OFF.
        with pytest.raises(ServiceValidationError, match="active browser client"):
            await async_set_account_settings(lab.hass, endpoint_id="camera", send_video=enabled,
                auto_answer=True)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert {key: row.as_dict() for key, row in lab.entry.subentries.items()} == before
        assert lab.runtime.endpoints.require("camera") == endpoint_before
        assert lab.runtime.browser_phone_states.get("camera") == store_before
    enrollment.assert_not_awaited()
    sync.assert_not_called()
    assert lab.sent == []
    account_service_device(lab)


async def test_origin_reconnect_pending_enrollment_survives_rejected_idle_camera_action(managed, monkeypatch):
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings

    lab = managed
    camera = _add_phone_subentry(lab.hass, lab.entry, title="Camera", data={"kind": "sip_account",
        "username": "camera", "name": "Camera", "password": "fixture-camera-password", "send_video": False})
    sync_registry_from_entry(lab.hass, lab.entry)
    lab.controller.start()
    await drain_provisioning(lab, lab.controller)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    account = phone_record(lab)
    service_id = account_service_device(lab).id
    execute = lab.native.runtime_data.client.execute_service
    lab.native.runtime_data.client = SimpleNamespace(is_connected=True, execute_service=execute)
    lab.gate.entered, lab.gate.release = asyncio.Event(), asyncio.Event()
    enrollment = AsyncMock(wraps=lab.controller.async_sync)
    monkeypatch.setattr(lab.controller, "async_sync", enrollment)
    lab.sent.clear()
    lab.hass.config_entries.async_update_entry(lab.native, title="Reconnected origin")
    await asyncio.wait_for(lab.gate.entered.wait(), 1)
    pending = lab.controller._task
    before_camera = deepcopy(lab.entry.subentries[camera.subentry_id].as_dict())
    try:
        with pytest.raises(ServiceValidationError, match="active browser client"):
            await async_set_account_settings(lab.hass, endpoint_id="camera", send_video=True)
        assert lab.entry.subentries[camera.subentry_id].as_dict() == before_camera
        assert not pending.done()
    finally:
        lab.gate.release.set()
    await drain_provisioning(lab, lab.controller)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert enrollment.await_count == 1
    assert not pending.cancelled()
    assert phone_record(lab) == account and account_service_device(lab).id == service_id
    assert [name for name, _data in lab.sent] == ["set_ha_display_name", "set_account", "register_ha_account"]
    assert lab.runtime.endpoints.require("camera").send_video is False
    assert lab.entry.subentries[camera.subentry_id].as_dict() == before_camera


async def test_provisioning_state_listener_is_indexed_and_tracks_registry_changes(managed, monkeypatch):
    from homeassistant.core import callback

    lab = managed
    seen = []
    original = lab.controller._state_changed

    @callback
    def observed(event):
        seen.append(event.data["entity_id"])
        original(event)

    monkeypatch.setattr(lab.controller, "_state_changed", observed)
    monkeypatch.setattr(lab.controller, "schedule", MagicMock())
    lab.controller.start()
    await lab.hass.async_block_till_done()
    seen.clear()
    lab.hass.states.async_set("sensor.unrelated", "on")
    await lab.hass.async_block_till_done()
    assert seen == []
    registry = er.async_get(lab.hass)
    entity = registry.async_get_or_create("sensor", "esphome", "84c7bb000001-voip_state",
        config_entry=lab.native, device_id=lab.device.id)
    await lab.hass.async_block_till_done()
    lab.hass.states.async_set(entity.entity_id, "ringing")
    await lab.hass.async_block_till_done()
    assert seen == [entity.entity_id]
    registry.async_update_entity(entity.entity_id, new_entity_id="sensor.renamed_phone_state")
    await lab.hass.async_block_till_done()
    lab.hass.states.async_set(entity.entity_id, "Old identity")
    lab.hass.states.async_set("sensor.renamed_phone_state", "in_call")
    await lab.hass.async_block_till_done()
    assert seen == [entity.entity_id, "sensor.renamed_phone_state"]
    registry.async_remove("sensor.renamed_phone_state")
    await lab.hass.async_block_till_done()
    lab.hass.states.async_set("sensor.renamed_phone_state", "Removed")
    await lab.hass.async_block_till_done()
    assert len(seen) == 2
    await lab.controller.async_close()
    lab.hass.states.async_set("sensor.phone_node_voip_state", "calling")
    await lab.hass.async_block_till_done()
    assert len(seen) == 2


async def test_state_bridge_indexes_only_ESP_state_entities_and_rebinds(phone_lab, monkeypatch):
    from custom_components.voip_stack.ha.presentation import esphome_state_bridge as bridge

    lab = phone_lab
    emit = AsyncMock()
    monkeypatch.setattr(bridge, "async_emit_state_event", emit)
    bridge.register_state_event_bridge(lab.hass)
    registry = er.async_get(lab.hass)
    try:
        lab.hass.states.async_set("sensor.unrelated", "calling")
        await lab.hass.async_block_till_done()
        emit.assert_not_awaited()
        entity = registry.async_get_or_create("sensor", "esphome", "second-voip_state",
            config_entry=lab.native, device_id=lab.device.id)
        await lab.hass.async_block_till_done()
        lab.hass.states.async_set(entity.entity_id, "calling")
        await lab.hass.async_block_till_done()
        assert emit.await_args.args[1] == entity.entity_id
        registry.async_update_entity(entity.entity_id, new_entity_id="sensor.renamed_phone_state")
        await lab.hass.async_block_till_done()
        emit.reset_mock()
        lab.hass.states.async_set(entity.entity_id, "in_call")
        lab.hass.states.async_set("sensor.renamed_phone_state", "ringing")
        await lab.hass.async_block_till_done()
        assert emit.await_count == 1 and emit.await_args.args[1] == "sensor.renamed_phone_state"
        lab.runtime.esp_state_event_bridge_unsub()
        emit.reset_mock()
        lab.hass.states.async_set("sensor.renamed_phone_state", "in_call")
        await lab.hass.async_block_till_done()
        emit.assert_not_awaited()
    finally:
        if lab.runtime.esp_state_event_bridge_unsub is not None:
            lab.runtime.esp_state_event_bridge_unsub()


async def bind_account(lab, phone):
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization
    uri = "sip:127.0.0.1:5060"
    userinfo = quote(phone.username, safe="-._~")
    auth = build_digest_authorization(challenge_header=lab.registrar._challenge()[1],
        username=phone.username, password=phone.password, method="REGISTER", uri=uri)
    request = sip.parse_message(sip.build_request("REGISTER", uri, [
        ("Via", "SIP/2.0/UDP 127.0.0.2:41000;branch=z9hG4bK-managed;rport"),
        ("From", f"<sip:{userinfo}@127.0.0.1>;tag=managed"),
        ("To", f"<sip:{userinfo}@127.0.0.1>"), ("Call-ID", "managed-register"),
        ("CSeq", "1 REGISTER"), ("Contact", f"<sip:{userinfo}@127.0.0.2:41000>"),
        ("Expires", "120"), ("Authorization", auth)]))
    assert (await lab.registrar.handle_register(request, ("127.0.0.2", 41000), "UDP")).status == 200


async def test_identity_idempotence_secret_boundaries_and_sip_readiness(managed, caplog):
    from custom_components.voip_stack.diagnostics import async_get_config_entry_diagnostics
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    assert phone.username == "Ingresso"
    assert phone_subentry(lab).data["voicemail"] == {"enabled": True, "max_seconds": 180}
    assert lab.registrar.accounts[phone.username.casefold()].password == phone.password
    assert lab.sent[1][1] == dict(account_id="ha", registrar="127.0.0.1", port=5060,
        domain="127.0.0.1", username=phone.username, password=phone.password,
        auth_username=phone.username, proxy="", proxy_port=5060, transport="auto", expires=3600, persist=True)
    await lab.controller.async_sync()
    assert len(lab.sent) == 3
    assert len(lab.runtime.endpoints.endpoints) == 1
    device, = await _get_voip_devices(lab.hass)
    assert device["managed"] and not device["registered"]
    assert lab.runtime.endpoints.get(phone.endpoint_id).availability.value == "offline"
    await bind_account(lab, phone)
    device, = await _get_voip_devices(lab.hass)
    assert device["registered"]
    assert lab.runtime.endpoints.get(phone.endpoint_id).availability.value == "available"
    diagnostics = await async_get_config_entry_diagnostics(lab.hass, lab.entry)
    for public in (device, diagnostics, lab.events, caplog.text, repr(phone)):
        assert phone.password not in str(public)
    assert len(dr.async_get(lab.hass).devices) == 2
    account_service_device(lab)


async def test_name_node_and_address_changes_keep_commissioned_credential_and_endpoint(managed):
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    subentry_id = phone_subentry(lab).subentry_id
    dr.async_get(lab.hass).async_update_device(lab.device.id, name_by_user="Camera")
    lab.native.runtime_data.device_info = replace(lab.native.runtime_data.device_info, name="renamed_node")
    lab.hass.config_entries.async_update_entry(lab.native, data={**lab.native.data, "host": "127.0.0.3"})
    await lab.controller.async_sync()
    renamed = phone_record(lab)
    assert renamed.username == phone.username and renamed.password == phone.password
    assert renamed.endpoint_id == phone.endpoint_id
    account = phone_subentry(lab)
    assert account.subentry_id == subentry_id and account.title == phone.display_name
    assert account_service_device(lab).name == phone.display_name
    assert renamed.route_id == "renamed_node" and renamed.api_host == "127.0.0.3"
    assert lab.sent[3:] == []
    assert len(lab.runtime.endpoints.endpoints) == 1


async def test_managed_account_in_native_list_links_to_device_and_delete_revokes_login(managed, hass_ws_client):
    from homeassistant.components import websocket_api
    from homeassistant.components.config import config_entries
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentries
    from custom_components.voip_stack.ha.configuration.store import sip_accounts
    from .support.ha_frontend import prepare_frontend_dependency

    lab = managed
    client = await hass_ws_client(lab.hass)
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "lovelace", "media_source",
                                       "network", "stream", "web_rtc", "stt", "tts"})
    prepare_frontend_dependency(lab.hass)
    websocket_api.async_register_command(lab.hass, config_entries.config_subentry_list)
    websocket_api.async_register_command(lab.hass, config_entries.config_subentry_delete)
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    phone = phone_record(lab)
    row = phone_subentry(lab)
    await client.send_json({"id": 1, "type": "config_entries/subentries/list", "entry_id": lab.entry.entry_id})
    response = await client.receive_json()
    assert response["success"] and response["result"] == [{
        "subentry_id": row.subentry_id, "subentry_type": "phone", "title": "Ingresso", "unique_id": row.unique_id}]
    assert row.unique_id == "phone:" + phone.endpoint_id
    assert row.data["kind"] == "sip_account" and row.data["managed_esphome"] and row.data["device_id"] == lab.device.id
    assert (row.data["username"], row.data["password"]) == (phone.username, phone.password)
    assert "endpoint_id" not in row.data and "account_subentry_id" not in row.data
    assert "managed_esphome_phones" not in lab.entry.data
    assert phone.password not in str(response)
    assert phone_subentries(lab.entry) == [row]
    service = account_service_device(lab)
    assert len(dr.async_get(lab.hass).devices) == 2
    result = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    assert result["type"] == "form" and result["step_id"] == "sip_account"
    assert result["data_schema"]({"name": "Ingresso", "password": phone.password})["username"] == phone.username
    lab.hass.config_entries.subentries.async_abort(result['flow_id'])
    await bind_account(lab, phone)
    await client.send_json({"id": 2, "type": "config_entries/subentries/delete", "entry_id": lab.entry.entry_id,
                            "subentry_id": row.subentry_id})
    assert (await client.receive_json())["success"]
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert dr.async_get(lab.hass).async_get(service.id) is None
    assert not sip_accounts(lab.hass) and not lab.registrar.registrations
    assert not lab.runtime.endpoints.endpoints and not lab.entry.subentries
    assert "managed_esphome_phones" not in lab.entry.data
    await lab.controller.async_close()
    lab.runtime.phone_provisioning = EspHomeProvisioner(lab.hass, lab.entry)
    await lab.runtime.phone_provisioning.async_sync()
    assert not lab.entry.subentries and not lab.registrar.accounts
    assert dr.async_get(lab.hass).async_get(lab.device.id).config_entry_id == lab.native.entry_id


async def test_managed_line_entities_follow_the_pbx_and_keep_native_selectors(managed):
    from homeassistant.config_entries import ConfigEntryState
    from custom_components.voip_stack.ha.device.esphome_actions import async_resolve_source_device
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_devices

    lab = managed
    from .support.ha_frontend import prepare_frontend_dependency

    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                       "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(lab.hass)
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
    entry_phonebook(lab.hass, lab.runtime)
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    platforms = ["sensor", "binary_sensor", "event", "switch"]
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, platforms)
    try:
        lab.controller.start()
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        service = account_service_device(lab)
        phone = phone_record(lab)
        entities = er.async_get(lab.hass)
        account_rows = list(er.async_entries_for_device(entities, service.id))
        account_entities = {e.domain: e for e in account_rows}
        assert set(account_entities) == {"sensor", "binary_sensor", "event", "switch"}
        assert all(e.platform == "voip_stack" and e.config_subentry_id == service.config_subentry_id
                   for e in account_rows)
        assert all(e.platform == "esphome" for e in er.async_entries_for_device(entities, lab.device.id))
        assert [row['endpoint_id'] for row in _account_devices(lab.hass)] == [phone.endpoint_id]
        assert lab.hass.states.get(account_entities["binary_sensor"].entity_id).state == "off"
        await bind_account(lab, phone)
        hardware, = await _get_voip_devices(lab.hass)
        assert hardware["device_id"] == lab.device.id
        assert lab.hass.states.get(account_entities["binary_sensor"].entity_id).state == "on"
        for selected in (service.id, lab.device.id):
            source = await async_resolve_source_device(lab.hass, SimpleNamespace(data={"device_id": selected}))
            assert source["device_id"] == lab.device.id and source["endpoint_id"] == phone.endpoint_id
        state_id = next(e.entity_id for e in account_rows if e.unique_id.endswith("_call_state"))
        assert any(e.unique_id.endswith("_media_processing") for e in account_rows)
        assert not any(e.unique_id.endswith("_external_call_access") for e in account_rows)
        assert lab.hass.states.get(state_id).state == "idle"
        calls = lab.runtime.sip
        calls._bind_endpoint_registry(lab.runtime.endpoints)
        with calls.state_operation():
            session = calls.upsert("incoming-esp-line", state="ringing", owner="router", caller="Office",
                callee="Ingresso", dest_endpoint_id=phone.endpoint_id)
            calls.add_leg(session.call_id, 'managed-callee', kind=LegKind.SIP, role='callee', state='ringing', endpoint_id=phone.endpoint_id)
            calls.claim_endpoint(session.call_id, phone.endpoint_id, role="destination")
        assert lab.hass.states.get(state_id).state == "ringing"
        assert lab.hass.states.get(state_id).attributes["call_id"] == session.call_id
        lab.hass.config_entries.async_remove_subentry(lab.entry, service.config_subentry_id)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert not calls.sessions and not lab.runtime.endpoints.endpoints
        assert dr.async_get(lab.hass).async_get(service.id) is None
        assert all(entities.async_get(e.entity_id) is None and lab.hass.states.get(e.entity_id) is None
                   for e in account_rows)
    finally:
        await lab.hass.config_entries.async_unload_platforms(lab.entry, platforms)


async def test_deleted_account_stays_revoked_if_provisioner_was_stopped(managed):
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
    from custom_components.voip_stack.ha.configuration.store import sip_accounts

    lab = managed
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    account = phone_subentry(lab)
    phone = phone_record(lab)
    await bind_account(lab, phone)
    await lab.controller.async_close()
    lab.hass.config_entries.async_remove_subentry(lab.entry, account.subentry_id)
    assert not sip_accounts(lab.hass)
    lab.controller = EspHomeProvisioner(lab.hass, lab.entry)
    lab.runtime.phone_provisioning = lab.controller
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not lab.entry.subentries and not lab.registrar.accounts
    assert not lab.registrar.registered_contacts(phone.username)
    assert not lab.runtime.endpoints.endpoints and len(lab.sent) == 3


async def test_old_offline_managed_account_migrates_to_native_subentry_without_rotating_login(managed):
    lab = managed
    lab.native.runtime_data.available = False
    old = {"origin_entry_id": lab.native.entry_id, "device_id": lab.device.id, "mac": "84c7bb000001",
           "username": "esp_84c7bb000001", "password": "retained-test-login", "display_name": "Ingresso"}
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "managed_esphome_phones": {lab.device.id: old}})
    await lab.controller.async_sync()
    await lab.controller.async_sync()
    phone = phone_record(lab)
    assert phone.password == old["password"] and phone.username == "Ingresso"
    assert lab.entry.data['legacy_phone_references'][old['username']] == phone.username
    row = phone_subentry(lab)
    assert list(lab.entry.subentries) == [row.subentry_id] and not lab.sent
    account_service_device(lab)
    assert row.unique_id == "phone:" + phone.endpoint_id and row.data["password"] == old["password"]
    assert "managed_esphome_phones" not in lab.entry.data


@pytest.mark.parametrize("mode", ["incomplete", "wrong-mac", "legacy", "no-register-action"])
async def test_only_complete_mac_verified_real_native_actions_enroll(managed, mode):
    lab = managed
    native = lab.native.runtime_data
    if mode == "incomplete":
        native.first_connect_done.clear()
    elif mode == "wrong-mac":
        native.device_info = replace(native.device_info, mac_address="84:C7:BB:00:00:02")
    elif mode == "legacy":
        native.services = {}
    else:
        native.services = {key: service for key, service in native.services.items() if service.name != "register_ha_account"}
    await lab.controller.async_sync()
    assert not lab.entry.subentries
    assert not lab.registrar.accounts and not lab.sent
    assert [device.id for device in dr.async_get(lab.hass).devices] == [lab.device.id]
    from homeassistant.helpers import issue_registry as ir
    issue_id = 'esphome_account_setup_' + lab.entry.entry_id + '_' + lab.device.id
    assert ir.async_get(lab.hass).async_get_issue('voip_stack', issue_id) is None


async def test_manual_account_collision_is_rejected_without_partial_owner(managed, caplog):
    from homeassistant.helpers import issue_registry as ir

    lab = managed
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sip_account_phone_data, sync_registry_from_entry
    manual = _add_phone_subentry(lab.hass, lab.entry, title="Manual QA", data=sip_account_phone_data({
        "username": "ingresso", "password": "manual-fixture-only", "display_name": "Manual QA"}))
    sync_registry_from_entry(lab.hass, lab.entry)
    before = dict(manual.data)
    await lab.controller.async_sync()
    assert list(lab.entry.subentries) == [manual.subentry_id] and not lab.sent
    assert [endpoint.username for endpoint in lab.runtime.endpoints.endpoints] == ["ingresso"]
    assert dict(manual.data) == before
    assert "manual-fixture-only" not in caplog.text
    issues = ir.async_get(lab.hass)
    issue_id = f"esphome_account_name_{lab.device.id}"
    issue = issues.async_get_issue("voip_stack", issue_id)
    assert issue.translation_key == "esphome_account_name_collision"
    assert issue.translation_placeholders == {"phone": "Ingresso", "username": "Ingresso"}
    native = lab.native.runtime_data
    native.device_info = replace(native.device_info, friendly_name="Studio")
    await lab.controller.async_sync()
    assert phone_record(lab).username == "Studio"
    assert issues.async_get_issue("voip_stack", issue_id) is None


async def test_account_admin_edit_preserves_the_managed_hardware_owner(managed):
    from custom_components.voip_stack.ha.configuration.store import update_sip_accounts
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    account = phone_subentry(lab)
    native_id = account.subentry_id
    associations = {key: account.data[key] for key in ("device_id", "origin_entry_id", "mac", "managed_esphome")}
    update_sip_accounts(lab.hass, [{"username": phone.username, "display_name": "Edited account",
                                  "password": "manual-fixture-only"}])
    assert account.subentry_id == native_id
    assert {key: account.data[key] for key in associations} == associations
    assert account.data["name"] == "Edited account"
    assert lab.registrar.accounts[phone.username.casefold()].password == "manual-fixture-only"


async def test_live_settings_owner_retains_unknown_but_clears_explicit_empty(managed):
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices
    lab = managed
    await lab.controller.async_sync()
    account = phone_record(lab)
    update_phone_subentry(lab.hass, lab.entry, account.endpoint_id,
        {'extension': '301', 'conference_group': 'Famiglia', 'conference_ring': True})
    set_phone_memberships(lab.hass, lab.entry, account.endpoint_id, 'ring_group', ['Casa'])
    entities = {}
    for domain, role, value in (("text", "voip_extension", "301"),
            ("text", "voip_ring_groups", "Casa"), ("text", "voip_conference_groups", "Famiglia"),
            ("switch", "voip_ring_on_conference", "on")):
        entity = er.async_get(lab.hass).async_get_or_create(domain, "esphome", f"84c7bb000001-{role}",
            config_entry=lab.native, device_id=lab.device.id, suggested_object_id=role)
        entities[role] = entity.entity_id
        lab.hass.states.async_set(entity.entity_id, value)
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    phone = phone_record(lab)
    endpoint = lab.runtime.endpoints.get(phone.endpoint_id)
    assert (endpoint.extension, endpoint.ring_group, endpoint.conference_group, endpoint.conference_ring) == (
        "301", "Casa", "Famiglia", True)
    for entity_id in entities.values():
        lab.hass.states.async_set(entity_id, "unavailable")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab) == phone
    # Firmware fields project the account; clearing them cannot change HA policy.
    lab.hass.states.async_set(entities["voip_ring_groups"], "Casa")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    lab.hass.states.async_set(entities["voip_ring_groups"], "")
    lab.hass.states.async_set(entities["voip_conference_groups"], "")
    lab.hass.states.async_set(entities["voip_ring_on_conference"], "off")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    endpoint = lab.runtime.endpoints.get(phone.endpoint_id)
    assert (endpoint.ring_group, endpoint.conference_group, endpoint.conference_ring) == ('Casa', 'Famiglia', True)
    update_phone_subentry(lab.hass, lab.entry, phone.endpoint_id,
        {'conference_group': '', 'conference_ring': False})
    set_phone_memberships(lab.hass, lab.entry, phone.endpoint_id, 'ring_group', [])
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    device, = await _get_voip_devices(lab.hass)
    endpoint = lab.runtime.endpoints.get(phone.endpoint_id)
    assert (device["ring_group"], endpoint.ring_group, endpoint.conference_group, endpoint.conference_ring) == ("", "", "", False)
    assert len(lab.sent) == 3


async def test_queue_declaration_changes_preserve_native_delivery_and_unknown_cache(managed):
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    from custom_components.voip_stack.ha.configuration.group_memberships import iter_phone_queue_memberships
    lab = managed
    await lab.controller.async_sync()
    set_phone_memberships(lab.hass, lab.entry, phone_record(lab).endpoint_id, 'queues', ['Support', '7100'])
    entity = er.async_get(lab.hass).async_get_or_create("text", "esphome",
        "84c7bb000001-voip_queues", config_entry=lab.native,
        device_id=lab.device.id, suggested_object_id="voip_queues")
    lab.hass.states.async_set(entity.entity_id, "Support, 7100, support")
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    phone = phone_record(lab)
    assert phone.queues == ("Support", "7100")
    assert lab.runtime.endpoints.get(phone.endpoint_id).queues == phone.queues
    assert dict(iter_phone_queue_memberships(lab.hass, lab.entry))[phone.endpoint_id] == phone.queues
    sent = list(lab.sent)
    lab.hass.states.async_set(entity.entity_id, "unavailable")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == phone.queues
    lab.hass.states.async_set(entity.entity_id, "Support, 7100")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    lab.hass.states.async_set(entity.entity_id, "7100, New queue")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == phone.queues
    set_phone_memberships(lab.hass, lab.entry, phone.endpoint_id, 'queues', ['7100', 'New queue'])
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ("7100", "New queue")
    lab.hass.states.async_set(entity.entity_id, "")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ('7100', 'New queue')
    set_phone_memberships(lab.hass, lab.entry, phone.endpoint_id, 'queues', [])
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ()
    assert lab.runtime.endpoints.get(phone.endpoint_id).queues == ()
    assert lab.sent == sent


async def test_offline_ha_membership_ignores_retired_firmware_delivery_and_live_edits(managed):
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    lab = managed
    await lab.controller.async_sync()
    set_phone_memberships(lab.hass, lab.entry, phone_record(lab).endpoint_id, 'queues', ['Old'])
    entity = er.async_get(lab.hass).async_get_or_create("text", "esphome",
        "84c7bb000001-voip_queues", config_entry=lab.native,
        device_id=lab.device.id, suggested_object_id="voip_queues")
    lab.hass.states.async_set(entity.entity_id, "Old")
    delivered = []
    async def set_value(call):
        delivered.append(dict(call.data))
    lab.hass.services.async_register("text", "set_value", set_value)
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    phone = phone_record(lab)
    sent = list(lab.sent)
    lab.native.runtime_data.available = False
    lab.native.runtime_data.client.is_connected = False
    lab.hass.states.async_set(entity.entity_id, "unavailable")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    set_phone_memberships(lab.hass, lab.entry, phone.endpoint_id, "queues", [])
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ()
    assert "membership_pending" not in phone_record(lab).record()
    assert not delivered
    lab.native.runtime_data.available = True
    lab.native.runtime_data.client.is_connected = True
    lab.hass.states.async_set(entity.entity_id, "Old")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ()
    assert not delivered
    lab.hass.states.async_set(entity.entity_id, "")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert "membership_pending" not in phone_record(lab).record()
    lab.hass.states.async_set(entity.entity_id, "unavailable")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    lab.hass.states.async_set(entity.entity_id, "Old")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ()
    assert not delivered
    lab.hass.states.async_set(entity.entity_id, "")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    lab.hass.states.async_set(entity.entity_id, "New local")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ()
    set_phone_memberships(lab.hass, lab.entry, phone.endpoint_id, 'queues', ['New local'])
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert phone_record(lab).queues == ("New local",)
    assert "membership_pending" not in phone_record(lab).record()
    assert lab.sent == sent


async def test_central_group_batch_updates_browser_sip_and_offline_esp_atomically(managed):
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    from custom_components.voip_stack.ha.configuration.group_config import async_apply_group_updates, group_records, group_subentries
    from .group_flow_test_inputs import account_devices, member_rows, open_group_form, submit_group_form
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    for endpoint_id, kind in (("browser_desk", "browser"), ("sip_desk", "sip_account")):
        _add_phone_subentry(lab.hass, lab.entry, data={"endpoint_id": endpoint_id,
            "kind": kind, "name": endpoint_id, "username": endpoint_id,
            "queues": ["Old", "Keep"], "ring_group": "Old ring, Keep ring"}, title=endpoint_id)
        set_phone_memberships(lab.hass, lab.entry, endpoint_id, 'queues', ['Old', 'Keep'])
        set_phone_memberships(lab.hass, lab.entry, endpoint_id, 'ring_group', ['Old ring', 'Keep ring'])
    sync_registry_from_entry(lab.hass, lab.entry)
    lab.native.runtime_data.available = False
    lab.native.runtime_data.client.is_connected = False
    selected = ["browser_desk", "sip_desk", phone.endpoint_id]
    devices = account_devices(lab, *selected)
    for kind, old_name, name in (("queue", "Old", "Renamed"), ("ring", "Old ring", "Renamed ring")):
        item = next(row for row in group_subentries(lab.entry)
            if row.data["kind"] == kind and row.data["name"] == old_name)
        form = await open_group_form(lab, subentry=item)
        result = await submit_group_form(lab, form,
            {"name": name, "members": member_rows(devices, *selected)})
        assert result["type"] == "abort"
        await async_apply_group_updates(lab.hass, lab.entry)
    assert lab.runtime.endpoints.get("browser_desk").queues == ("Renamed", "Keep")
    assert lab.runtime.endpoints.get("sip_desk").queues == ("Renamed", "Keep")
    assert phone_record(lab).queues == ("Renamed",)
    assert "membership_pending" not in phone_record(lab).record()
    assert lab.runtime.endpoints.get("browser_desk").ring_group == "Renamed ring, Keep ring"
    for kind, name in (('queue', 'Renamed'), ('ring', 'Renamed ring')):
        record = next(row for row in group_records(lab.entry, kind).values() if row['name'] == name)
        assert record['members'] == selected
    before = dict(lab.entry.data)
    before_groups = group_records(lab.entry)
    item = next(row for row in group_subentries(lab.entry) if row.data["name"] == "Renamed")
    form = await open_group_form(lab, subentry=item)
    result = await submit_group_form(lab, form, {"name": "Renamed",
        "members": [*member_rows(devices, *selected), {"device": "0" * 32}]})
    assert result["type"] == "form" and result["errors"] == {"base": "invalid_group"}
    assert dict(lab.entry.data) == before
    assert group_records(lab.entry) == before_groups
    result = await submit_group_form(lab, result, {"name": "Renamed", "members": []})
    assert result["type"] == "abort"
    await async_apply_group_updates(lab.hass, lab.entry)
    assert lab.runtime.endpoints.get("browser_desk").queues == ("Keep",)
    assert phone_record(lab).queues == ()
    assert len(lab.sent) == 3


async def test_legacy_direct_phone_uses_membership_only_record_and_removal_cleanup(managed):
    """A saved direct-phone association upgrades to an ordinary offline SIP account."""
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    from custom_components.voip_stack.ha.configuration.group_memberships import iter_phone_memberships
    from custom_components.voip_stack.ha.configuration.sip_account_identity import async_migrate_account_identities
    from custom_components.voip_stack.ha.configuration.group_config import reconcile_group_records
    from homeassistant.helpers import issue_registry as ir
    lab = managed
    old = 'esphome:' + lab.device.id
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=old, username='phone_node', name="Direct",
        kind=EndpointKind.ESPHOME, device_id=lab.device.id, queues=["Old"], ring_group="Old ring"))
    lab.hass.config_entries.async_update_entry(lab.entry, version=7, minor_version=3, data={**lab.entry.data,
        'esphome_phone_memberships': {old: {'device_id': lab.device.id, 'queues': ['Old'], 'ring_group': 'Old ring'}}})
    lab.native.runtime_data.services = {}
    lab.native.runtime_data.available = False
    await async_migrate_account_identities(lab.hass, lab.entry)
    reconcile_group_records(lab.hass, lab.entry)
    await lab.controller.async_sync()
    phone = phone_record(lab)
    assert phone.username == phone.endpoint_id == 'Ingresso'
    assert phone_subentry(lab).data['kind'] == 'sip_account'
    assert not lab.entry.data['esphome_phone_memberships']
    assert lab.runtime.endpoints.get(old) is None
    assert lab.runtime.endpoints.require(phone.username).availability.value == 'offline'
    assert not lab.sent
    issue = ir.async_get(lab.hass).async_get_issue('voip_stack', 'esphome_account_setup_' + lab.entry.entry_id + '_' + lab.device.id)
    assert issue.translation_key == 'esphome_account_setup_required'
    set_phone_memberships(lab.hass, lab.entry, phone.username, "queues", ["New"])
    assert dict(iter_phone_memberships(lab.hass, lab.entry, "queue"))[phone.username] == ("New",)
    dr.async_get(lab.hass).async_remove_device(lab.device.id)
    await lab.controller.async_sync()
    assert not lab.entry.data['esphome_phone_memberships']
    assert not lab.registrar.accounts and not lab.runtime.endpoints.endpoints


@pytest.mark.parametrize("replacement", ["native", "client", "inventory", "runtime", "close"])
async def test_api_await_cannot_commit_into_replaced_owner(managed, replacement):
    lab = managed
    lab.gate.entered, lab.gate.release = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(lab.controller.async_sync())
    await asyncio.wait_for(lab.gate.entered.wait(), 1)
    if replacement == "native":
        lab.native.runtime_data = replace(lab.native.runtime_data, services=native_services())
    elif replacement == "client":
        lab.native.runtime_data.client = SimpleNamespace(is_connected=True, execute_service=AsyncMock())
    elif replacement == "inventory":
        lab.native.runtime_data.services = {}
    elif replacement == "runtime":
        lab.entry.runtime_data = replace(lab.runtime, phone_provisioning=None)
    else:
        closing = asyncio.create_task(lab.controller.async_close())
        await asyncio.sleep(0)
    lab.gate.release.set()
    await task
    if replacement == "close":
        await closing
    assert [name for name, _data in lab.sent] == ["set_ha_display_name"]
    assert not lab.controller._delivered


async def test_offline_and_legacy_suspend_without_mailbox_or_credential_purge(managed):
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices
    from custom_components.voip_stack.ha.configuration.store import sip_accounts
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "esphome_mailboxes": {phone.endpoint_id: {"enabled": True, "greeting_media": "media-source://fixture"}}})
    await bind_account(lab, phone)
    native = lab.native.runtime_data
    native.available = False
    native.client.is_connected = False
    await lab.controller.async_sync()
    assert phone_record(lab) == phone
    assert lab.registrar.registered_contacts(phone.username)
    native.available = True
    native.client.is_connected = True
    native.services = {}
    await lab.controller.async_sync()
    suspended = phone_record(lab)
    assert not suspended.active and suspended.password == phone.password
    assert lab.entry.data["esphome_mailboxes"][phone.endpoint_id]["enabled"]
    assert [account.username for account in sip_accounts(lab.hass)] == [phone.username]
    assert lab.registrar.registered_contacts(phone.username)
    device, = await _get_voip_devices(lab.hass)
    assert device.get("managed") and device['registered'] and device["host"] == "127.0.0.2"
    assert lab.runtime.endpoints.get(phone.endpoint_id).username == phone.username
    # An incomplete API inventory cannot revoke a standard SIP account.
    native.first_connect_done.clear()
    native.services = native_services()
    assert [account.username for account in sip_accounts(lab.hass)] == [phone.username]
    native.first_connect_done.set()
    await lab.controller.async_sync()
    assert phone_record(lab).active and phone_record(lab).password == phone.password
    assert len(lab.runtime.endpoints.endpoints) == 1


async def test_setup_repair_requires_verified_missing_native_actions(managed):
    """An offline inventory is unknown, while verified missing HA actions need repair."""
    from homeassistant.helpers import issue_registry as ir

    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    await bind_account(lab, phone)
    row = phone_subentry(lab)
    account_id, password = row.subentry_id, phone.password
    contacts = lab.registrar.registered_contacts(phone.username)
    issue_id = 'esphome_account_setup_' + lab.entry.entry_id + '_' + lab.device.id
    issues = ir.async_get(lab.hass)
    assert issues.async_get_issue('voip_stack', issue_id) is None

    native = lab.native.runtime_data
    info = native.device_info
    native.available = False
    native.client.is_connected = False
    native.first_connect_done.clear()
    native.device_info = None
    await lab.controller.async_sync()
    assert phone_record(lab) == phone
    assert phone_subentry(lab).subentry_id == account_id
    assert phone_subentry(lab).data['password'] == password
    assert lab.registrar.registered_contacts(phone.username) == contacts
    assert issues.async_get_issue('voip_stack', issue_id) is None

    native.available = True
    native.client.is_connected = True
    native.device_info = info
    native.first_connect_done.set()
    native.services = native_services(managed=False)
    await lab.controller.async_sync()
    issue = issues.async_get_issue('voip_stack', issue_id)
    assert issue is not None and issue.translation_key == 'esphome_account_setup_required'
    assert not phone_record(lab).active
    assert phone_subentry(lab).subentry_id == account_id
    assert phone_record(lab).password == password
    assert lab.registrar.registered_contacts(phone.username) == contacts

    native.first_connect_done.clear()
    await lab.controller.async_sync()
    assert issues.async_get_issue('voip_stack', issue_id) is None
    assert not phone_record(lab).active
    assert lab.registrar.registered_contacts(phone.username) == contacts

    native.first_connect_done.set()
    native.services = native_services()
    await lab.controller.async_sync()
    assert issues.async_get_issue('voip_stack', issue_id) is None
    assert phone_record(lab).active
    assert phone_record(lab).password == password
    assert phone_subentry(lab).subentry_id == account_id
    assert lab.registrar.registered_contacts(phone.username) == contacts


def varint(value):
    encoded = bytearray()
    while value > 127:
        encoded.append((value & 127) | 128)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


async def read_varint(reader):
    value, shift = 0, 0
    while True:
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 127) << shift
        if not byte & 128:
            return value
        shift += 7


async def test_private_native_rpc_uses_real_api_client_and_protobuf_wire(managed, socket_enabled):
    from aioesphomeapi import APIClient, api_pb2
    from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO
    lab = managed
    messages, completed, actors = [], asyncio.Event(), set()

    async def serve(reader, writer):
        actors.add(asyncio.current_task())
        try:
            while True:
                assert await reader.readexactly(1) == b"\0"
                size, kind = await read_varint(reader), await read_varint(reader)
                raw = await reader.readexactly(size)
                request = MESSAGE_TYPE_TO_PROTO[kind].FromString(raw)
                response = None
                if kind == 1:
                    response = (2, api_pb2.HelloResponse(api_version_major=1, api_version_minor=10, name="phone_node"))
                elif kind == 3:
                    response = (4, api_pb2.AuthenticationResponse())
                elif kind == 7:
                    response = (8, api_pb2.PingResponse())
                elif kind == 5:
                    response = (6, api_pb2.DisconnectResponse())
                elif isinstance(request, api_pb2.ExecuteServiceRequest):
                    messages.append(request)
                    if len(messages) == 3:
                        completed.set()
                if response is not None:
                    payload = response[1].SerializeToString()
                    writer.write(b"\0" + varint(len(payload)) + varint(response[0]) + payload)
                    await writer.drain()
                if kind == 5:
                    return
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            actors.discard(asyncio.current_task())

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    client = APIClient("127.0.0.1", server.sockets[0].getsockname()[1], expected_name="phone_node")
    try:
        await client.connect(login=True)
        lab.native.runtime_data.client = client
        await lab.controller.async_sync()
        await asyncio.wait_for(completed.wait(), 2)
        assert client.is_connected and len(messages) == 3
        phone = phone_record(lab)
        services = {service.name: service for service in lab.native.runtime_data.services.values()}
        assert [message.key for message in messages] == [services[name].key for name in (
            "set_ha_display_name", "set_account", "register_ha_account")]
        account = {arg.name: value for arg, value in zip(services["set_account"].args, messages[1].args, strict=True)}
        assert account["account_id"].string_ == "ha"
        assert account["username"].string_ == phone.username
        assert account["password"].string_ == phone.password
        assert account["transport"].string_ == "auto" and account["persist"].bool_
        assert account["port"].int_ == 5060 and account["expires"].int_ == 3600
        assert not lab.events
    finally:
        await client.disconnect()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*tuple(actors), return_exceptions=True)


async def test_managed_default_does_not_replace_multiple_manual_qa_accounts(managed):
    from custom_components.voip_stack.ha.configuration.store import update_sip_accounts
    lab = managed
    manual = [{"username": f"qa_{index}", "display_name": f"QA {index}", "password": "fixture-only"}
              for index in range(2)]
    update_sip_accounts(lab.hass, manual)
    before = {row.subentry_id: row.as_dict() for row in lab.entry.subentries.values() if row.subentry_type == 'phone'}
    await lab.controller.async_sync()
    phone = phone_record(lab)
    assert set(lab.registrar.accounts) == {phone.username.casefold(), "qa_0", "qa_1"}
    assert 'sip_accounts' not in lab.entry.data
    assert all(lab.entry.subentries[identity].as_dict() == value for identity, value in before.items())
    assert [data["account_id"] for action, data in lab.sent if action == "set_account"] == ["ha"]


async def test_managed_physical_peer_and_contact_have_one_roster_identity(managed):
    from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot
    from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    await bind_account(lab, phone)
    peers = await async_build_peer_snapshot(lab.hass)
    entries = roster_from_peers(lab.hass, peers, lab.registrar.registered_roster_entries())
    phones = [entry for entry in entries if entry.metadata.get("endpoint_id") == phone.endpoint_id]
    assert len(phones) == 1
    assert phones[0].id == phone.username and phones[0].sip_uri.startswith(f"sip:{phone.username}@")
    assert len(dr.async_get(lab.hass).devices) == 2
    account_service_device(lab)


async def test_restart_keeps_credential_and_replays_only_on_current_native_owner(managed):
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    await lab.controller.async_close()
    lab.controller = EspHomeProvisioner(lab.hass, lab.entry)
    lab.runtime.phone_provisioning = lab.controller
    await lab.controller.async_sync()
    assert phone_record(lab) == phone
    assert len(lab.sent) == 6 and len(lab.runtime.endpoints.endpoints) == 1
    await lab.controller.async_sync()
    assert len(lab.sent) == 6


@pytest.mark.parametrize(("explicit_identity", "username"), [
    (False, "phone_node"), (True, "esp_84c7bb000001"), (True, "Caffè"),
])
async def test_quarantine_record_migration_preserves_matching_mac_origin_identity(managed, explicit_identity, username):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    lab = managed
    historical_id = "esphome:retained-physical-identity" if explicit_identity else f"esphome:{lab.device.id}"
    record = dict(device_id=lab.device.id, origin_entry_id=lab.native.entry_id,
        mac="84:C7:BB:00:00:01", username=username, password="synthetic-retained-password",
        display_name="Ingresso", route_id="phone_node", api_host="127.0.0.2", extension="301",
        sip_transport="udp")
    if explicit_identity:
        record["endpoint_id"] = historical_id
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "managed_esphome_phones": {lab.device.id: record}})
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=historical_id, device_id=lab.device.id,
        username=username, name="Ingresso", kind=EndpointKind.ESPHOME))
    await lab.controller.async_sync()
    await drain_provisioning(lab, lab.controller)
    migrated = phone_record(lab)
    expected = username if username == 'Caffè' else 'Ingresso'
    assert migrated.username == expected
    assert migrated.password == "synthetic-retained-password"
    assert migrated.endpoint_id == expected
    assert lab.entry.data['legacy_phone_references'][historical_id] == expected
    assert list(lab.registrar.accounts) == [expected.casefold()]
    assert len(lab.runtime.endpoints.endpoints) == 1
    assert lab.sent[1][1]["username"] == expected
    assert lab.sent[1][1]["password"] == "synthetic-retained-password"


@pytest.mark.parametrize(("node", "friendly", "expected"), [
    ("door-000001", "Piano Terra 000001", "Piano Terra 000001"),
    ("door-000001", "Piano Terra", "Piano Terra"),
    ("door", "", "door"),
    ("door", "Ingresso Caffè 2", "Ingresso Caffè 2"),
    ("door", "esp_84c7bb000001", "esp_84c7bb000001"),
])
async def test_native_name_selection_is_exact_and_independent_of_ha(managed, node, friendly, expected):
    lab = managed
    native = lab.native.runtime_data
    native.device_info = replace(native.device_info, name=node, friendly_name=friendly)
    native.services = native_services()
    dr.async_get(lab.hass).async_update_device(lab.device.id, name_by_user="My HA label")
    await lab.controller.async_sync()
    phone = phone_record(lab)
    assert phone.username == expected and phone.display_name == expected
    assert lab.sent[1][1]["username"] == lab.sent[1][1]["auth_username"] == expected
    assert lab.sent[2] == ("register_ha_account", {})
    await bind_account(lab, phone)
    assert lab.registrar.registered_contacts(expected)
    from .test_sip_account_username_identity_ha import register_client
    await register_client(lab, phone, host='127.0.0.9', port=42001)
    account_device = account_service_device(lab)
    dr.async_get(lab.hass).async_update_device(account_device.id, name_by_user='Chosen account caption')
    native_id, subentry_id = account_device.id, phone_subentry(lab).subentry_id
    contacts = {row.flow_key for row in lab.registrar.registered_contacts(expected)}
    assert len(contacts) == 2
    native.device_info = replace(native.device_info, name="new_node", friendly_name="New friendly name")
    await lab.controller.async_sync()
    assert phone_record(lab).username == expected
    assert phone_record(lab).display_name == expected
    assert phone_subentry(lab).data['name'] == expected
    assert phone_record(lab).password == phone.password
    assert {row.flow_key for row in lab.registrar.registered_contacts(expected)} == contacts
    assert phone_subentry(lab).subentry_id == subentry_id
    assert account_service_device(lab).id == native_id
    assert dr.async_get(lab.hass).async_get(native_id).name_by_user == 'Chosen account caption'
    assert len(lab.sent) == 3


@pytest.mark.parametrize(("node", "friendly"), [("door-000001", "Desk"), ("door", "Piano Terra")])
async def test_unsupported_native_surface_waits_for_the_complete_current_contract(managed, node, friendly):
    lab = managed
    native = lab.native.runtime_data
    native.device_info = replace(native.device_info, name=node, friendly_name=friendly)
    native.services = native_services(managed=False)
    await lab.controller.async_sync()
    assert not lab.sent and not lab.registrar.accounts
    native.services = native_services()
    await lab.controller.async_sync()
    assert phone_record(lab).username == friendly


async def test_name_limit_repairs_and_native_named_account_recovers_after_unavailable_surface(managed):
    from homeassistant.helpers import issue_registry as ir

    lab = managed
    native = lab.native.runtime_data
    native.services = native_services()
    native.device_info = replace(native.device_info, friendly_name="à" * 33)
    await lab.controller.async_sync()
    issue = ("voip_stack", f"esphome_account_name_{lab.device.id}")
    assert ir.async_get(lab.hass).issues[issue].translation_key == "esphome_account_name"
    assert not lab.sent and not lab.registrar.accounts
    native.device_info = replace(native.device_info, friendly_name="Piano Terra")
    await lab.controller.async_sync()
    commissioned = phone_record(lab)
    assert issue not in ir.async_get(lab.hass).issues
    native.services = native_services(managed=False)
    await lab.controller.async_sync()
    assert phone_record(lab) == replace(commissioned, active=False) and len(lab.sent) == 3
    assert lab.registrar.accounts[commissioned.username.casefold()].password == commissioned.password
    native.services = native_services()
    native.device_info = replace(native.device_info, friendly_name="Renamed")
    await lab.controller.async_sync()
    renamed = phone_record(lab)
    assert renamed.username == commissioned.username and renamed.password == commissioned.password
    assert renamed.device_id == commissioned.device_id and renamed.origin_entry_id == commissioned.origin_entry_id
    assert lab.sent[-2][1]["username"] == commissioned.username
    assert issue not in ir.async_get(lab.hass).issues


async def test_source_ip_await_cannot_send_to_replaced_api_owner(managed, monkeypatch):
    from custom_components.voip_stack.ha.device import esphome_provisioning as module
    lab = managed
    entered, release = asyncio.Event(), asyncio.Event()

    async def address(*_args, **_kwargs):
        entered.set()
        await release.wait()
        return "127.0.0.1"

    lab.runtime.transport_config["advertise_host"] = ""
    monkeypatch.setattr(module.network, "async_get_source_ip", address)
    task = asyncio.create_task(lab.controller.async_sync())
    await entered.wait()
    lab.native.runtime_data = replace(lab.native.runtime_data, services=native_services())
    release.set()
    await task
    assert not lab.sent and not lab.controller._delivered


async def test_rpc_error_never_logs_secret_parameters(managed, caplog):
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)

    async def fail(_service, _data):
        raise RuntimeError("third-party-error=" + phone.password)

    lab.native.runtime_data.client = SimpleNamespace(is_connected=True, execute_service=fail)
    await lab.controller.async_sync()
    assert "RuntimeError" in caplog.text
    assert phone.password not in caplog.text and "third-party-error" not in caplog.text


@pytest.mark.parametrize("remove", ["device", "origin"])
async def test_permanent_removal_drains_calls_subscriptions_and_media_before_forgetting(managed, tmp_path, remove):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.pbx.call.session import CleanupStage
    from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_settings
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    await bind_account(lab, phone)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    assert update_phone_subentry(lab.hass, lab.entry, phone.endpoint_id,
                                 {"voicemail": {"enabled": True}})
    assert mailbox_settings(lab.hass, phone.endpoint_id) == {"enabled": True}
    archive = await get_archive(lab.hass)
    files = []
    for kind in ("voicemail", "recording"):
        writer = await archive.begin(phone.endpoint_id, kind=kind)
        assert writer.offer(b"\x01\x02" * 320, AudioFormat(16000, frame_ms=20))
        await writer.finish()
        files.append(archive.segment_path(writer.identity, phone.endpoint_id))
    assert all(path.exists() for path in files)
    methods = compose_sip_application(lab.hass, lab.registrar)
    lab.runtime.services.adopt("sip_application", methods, closer=methods.stop)
    notify_entered, notify_cancelled = asyncio.Event(), asyncio.Event()

    async def sender(_request, _address, _result):
        notify_entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            notify_cancelled.set()

    request = sip.parse_message(sip.build_request("SUBSCRIBE", f"sip:{phone.username}@127.0.0.1", [
        ("Via", "SIP/2.0/UDP 127.0.0.2:41000;branch=z9hG4bK-sub"),
        ("From", f"<sip:{phone.username}@127.0.0.1>;tag=subscriber"),
        ("To", f"<sip:{phone.username}@127.0.0.1>"), ("Call-ID", "managed-subscribe"),
        ("CSeq", "1 SUBSCRIBE"), ("Contact", f"<sip:{phone.username}@127.0.0.2:41000>"),
        ("Event", "presence"), ("Expires", "120")]))
    result = await methods.handle(request, ("127.0.0.2", 41000), "UDP", sender)
    assert result.status == 200
    result.follow_up_scheduler()
    await asyncio.wait_for(notify_entered.wait(), 1)
    calls = lab.runtime.sip
    calls._bind_endpoint_registry(lab.runtime.endpoints)
    session = calls.upsert("managed-early-call", owner="router", state="ringing")
    assert calls.claim_endpoint(session.call_id, phone.endpoint_id)
    closed = []

    async def close(reason):
        closed.append(reason)
        assert all(path.exists() for path in files)

    assert calls.own_resource(session.call_id, "managed-fixture", object(), close, stage=CleanupStage.MEDIA)
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=False)
    if remove == "device":
        dr.async_get(lab.hass).async_remove_device(lab.device.id)
    else:
        assert await lab.hass.config_entries.async_remove(lab.native.entry_id)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert closed == ["phone_removed"]
    assert not calls.sessions and not lab.runtime.endpoints.endpoints
    assert not methods.subscriptions and not methods.notifiers
    assert notify_cancelled.is_set()
    assert not lab.entry.subentries
    assert mailbox_settings(lab.hass, phone.endpoint_id) == {}
    assert not lab.registrar.accounts and not lab.registrar.registrations
    assert not any(path.exists() for path in files)
    await methods.stop()
    await archive.close()


async def test_removal_during_api_await_cannot_resurrect_account(managed):
    from homeassistant.config_entries import ConfigEntryChange, SIGNAL_CONFIG_ENTRY_CHANGED
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    lab = managed
    lab.gate.entered, lab.gate.release = asyncio.Event(), asyncio.Event()
    lab.controller.start()
    await asyncio.wait_for(lab.gate.entered.wait(), 1)
    async_dispatcher_send(lab.hass, SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.REMOVED, lab.native)
    await asyncio.sleep(0)
    assert not lab.registrar.accounts
    lab.gate.release.set()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert [name for name, _data in lab.sent] == ["set_ha_display_name"]
    assert not lab.entry.subentries and not lab.runtime.endpoints.endpoints


@pytest.mark.parametrize(("inflight", "delete_account"), [(False, False), (True, False), (False, True)],
                         ids=["after-cleanup", "during-old-rpc", "after-native-account-deletion"])
async def test_readding_same_mac_enrolls_restored_device_with_new_entry_and_login(managed, inflight, delete_account):
    lab = managed
    native = lab.native.runtime_data
    legacy = "esp_84c7bb000001"
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "managed_esphome_phones": {lab.device.id: {
            "device_id": lab.device.id, "origin_entry_id": lab.native.entry_id,
            "mac": native.device_info.mac_address, "username": legacy,
            "password": "fixture-previous-password", "display_name": "Ingresso",
        }}})
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    original = phone_record(lab)
    original_account = phone_subentry(lab)
    original_service = account_service_device(lab)
    assert original.username == 'Ingresso'
    await bind_account(lab, original)
    if delete_account:
        lab.hass.config_entries.async_remove_subentry(lab.entry, original_account.subentry_id)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert not lab.registrar.accounts and not lab.entry.subentries
        assert dr.async_get(lab.hass).async_get(original_service.id) is None
    if inflight:
        lab.gate.entered, lab.gate.release = asyncio.Event(), asyncio.Event()
        native.services = dict(native.services)
        lab.controller.schedule()
        await asyncio.wait_for(lab.gate.entered.wait(), 2)
    old_rpc_count = len(lab.sent)
    assert await lab.hass.config_entries.async_remove(lab.native.entry_id)
    if not inflight:
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert not lab.entry.subentries and not lab.registrar.accounts

    new = MockConfigEntry(domain="esphome", title="Waveshare S3 Audio", data=dict(lab.native.data))
    new.add_to_hass(lab.hass)
    restored = dr.async_get(lab.hass).async_get_or_create(config_entry_id=new.entry_id,
        identifiers=lab.device.identifiers, connections=lab.device.connections, name=new.title)
    assert new.entry_id != lab.native.entry_id and restored.id == lab.device.id
    client = SimpleNamespace(is_connected=True, execute_service=AsyncMock())
    new.runtime_data = RuntimeEntryData(entry_id=new.entry_id, title=new.title, client=client, store=MagicMock(),
        device_info=replace(native.device_info, friendly_name=new.title),
        services=native_services(), available=True)
    new.runtime_data.first_connect_done.set()
    if inflight:
        lab.gate.release.set()
    await lab.hass.async_block_till_done(wait_background_tasks=True)

    phone = phone_record(lab)
    assert phone.endpoint_id == new.title and phone.origin_entry_id == new.entry_id
    assert phone.username == new.title and phone.password != original.password
    account = phone_subentry(lab)
    service = account_service_device(lab)
    assert len(dr.async_get(lab.hass).devices) == 2
    assert lab.runtime.endpoints.by_device_id(service.id) is lab.runtime.endpoints.by_device_id(restored.id)
    assert account.subentry_id != original_account.subentry_id
    assert account.unique_id == 'phone:' + new.title and account.unique_id != original_account.unique_id
    assert list(lab.entry.subentries) == [account.subentry_id]
    assert "managed_esphome_phones" not in lab.entry.data
    assert len(lab.sent) == old_rpc_count
    assert [a.username for a in lab.registrar.accounts.values()] == [new.title]
    assert not lab.registrar.registered_contacts(legacy)
    assert len(lab.runtime.endpoints.endpoints) == 1
    assert [call.args[0].name for call in client.execute_service.await_args_list] == [
        "set_ha_display_name", "set_account", "register_ha_account"]
    assert client.execute_service.await_args_list[1].args[1]["account_id"] == "ha"
    await bind_account(lab, phone)
    assert len(lab.registrar.registered_contacts(new.title)) == 1


@pytest.mark.parametrize("global_registrar,refused", [(False, 405), (True, 401)])
async def test_managed_register_uses_generated_secret_on_real_udp_then_legacy_revokes(
        managed, socket_enabled, global_registrar, refused):
    import socket
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.sip.sip_listener import SipUdpServer
    from custom_components.voip_stack.ha.configuration.const import CONF_REGISTRAR_ENABLED
    lab = managed
    lab.runtime.transport_config[CONF_REGISTRAR_ENABLED] = global_registrar
    await lab.controller.async_sync()
    phone = phone_record(lab)
    server = SipUdpServer(host="127.0.0.1", port=0, local_ip="127.0.0.1", local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)], on_invite=AsyncMock(),
        on_register=lab.registrar.handle_register)
    assert await server.start()
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.2", 0))
    peer.setblocking(False)
    address = server.transport.get_extra_info("sockname")
    port = peer.getsockname()[1]
    uri = f"sip:127.0.0.1:{address[1]}"
    statuses = []

    async def send(cseq, authorization=""):
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.2:{port};branch=z9hG4bK-{cseq};rport"),
            ("From", f"<sip:{phone.username}@127.0.0.1>;tag=managed"),
            ("To", f"<sip:{phone.username}@127.0.0.1>"), ("Call-ID", "wire-managed"),
            ("CSeq", f"{cseq} REGISTER"), ("Contact", f"<sip:{phone.username}@127.0.0.2:{port}>"),
            ("Expires", "120")]
        if authorization:
            headers.append(("Authorization", authorization))
        await lab.hass.loop.sock_sendto(peer, sip.build_request("REGISTER", uri, headers), address)
        raw, _ = await asyncio.wait_for(lab.hass.loop.sock_recvfrom(peer, 8192), 2)
        response = sip.parse_message(raw)
        statuses.append(response.status_code)
        return response

    try:
        challenge = await send(1)
        assert challenge.status_code == 401
        authorization = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=phone.username, password=phone.password, method="REGISTER", uri=uri)
        assert (await send(2, authorization)).status_code == 200
        assert lab.registrar.registered_contacts(phone.username)
        lab.native.runtime_data.services = {}
        await lab.controller.async_sync()
        assert lab.registrar.registered_contacts(phone.username)
        authorization = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=phone.username, password=phone.password, method="REGISTER", uri=uri, nonce_count=2)
        assert (await send(3, authorization)).status_code == 200
        if global_registrar:
            lab.hass.config_entries.async_remove_subentry(lab.entry, phone_subentry(lab).subentry_id)
            await lab.controller.async_sync()
        else:
            lab.runtime.transport_config[CONF_REGISTRAR_ENABLED] = False
            lab.registrar.enabled = False
        assert (await send(4, authorization)).status_code == refused
        assert statuses == [401, 200, 200, refused]
    finally:
        peer.close()
        await server.stop()


async def test_public_esphome_action_follows_registered_owner_and_emits_service_data(managed):
    import probatio
    from homeassistant.components.esphome.manager import _async_register_service
    from custom_components.voip_stack.ha.device.esphome_actions import async_call_action

    lab = managed
    original = lab.native.runtime_data
    original.device_info = replace(original.device_info, name="phone-node")
    advertised = original.services[1]
    replacement_advertisement = replace(advertised, key=101)
    assert advertised.name == "set_ha_display_name"
    replacement_calls = []

    async def receive_replacement(service, data):
        replacement_calls.append((service, dict(data)))

    # The name in the public service registry can be registered by another
    # entry. Provisioning holds the MAC-verified entry and its native records.
    replacement = replace(
        original,
        entry_id="replacement",
        services={101: replacement_advertisement},
        client=SimpleNamespace(is_connected=True, execute_service=receive_replacement),
        device_info=replace(original.device_info, mac_address="84:C7:BB:00:00:02"),
    )
    device = {"route_id": "phone_node"}
    _async_register_service(lab.hass, original, original.device_info, advertised)
    with pytest.raises(probatio.Invalid):
        await async_call_action(lab.hass, device, advertised.name, {})
    lab.gate.entered, lab.gate.release = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(async_call_action(lab.hass, device, advertised.name, {"name": "First label"}))
    await asyncio.wait_for(lab.gate.entered.wait(), 1)
    _async_register_service(lab.hass, replacement, replacement.device_info, replacement_advertisement)
    lab.gate.release.set()
    await first
    await async_call_action(lab.hass, device, advertised.name, {"name": "Second label"})
    await lab.hass.async_block_till_done()

    assert lab.sent == [(advertised.name, {"name": "First label"})]
    assert replacement_calls == [(replacement_advertisement, {"name": "Second label"})]
    assert [event["service_data"] for event in lab.events] == [
        {"name": "First label"}, {"name": "Second label"}
    ]
    await lab.controller.async_sync()
    assert [name for name, _data in lab.sent[1:]] == [
        "set_ha_display_name", "set_account", "register_ha_account"
    ]
    assert replacement_calls == [(replacement_advertisement, {"name": "Second label"})]
    await lab.hass.async_block_till_done()
    assert len(lab.events) == 2


async def test_hardware_removal_during_mailbox_cleanup_cannot_recreate_entities(managed, monkeypatch, caplog):
    """A second ESPHome event during teardown must not register the retiring phone again."""
    from homeassistant.config_entries import ConfigEntryState
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
    from custom_components.voip_stack.ha.media import mailbox
    from .support.ha_frontend import prepare_frontend_dependency

    lab = managed
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                       "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(lab.hass)
    entry_phonebook(lab.hass, lab.runtime)
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    platforms = ["sensor", "binary_sensor", "event", "switch"]
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, platforms)
    try:
        lab.controller.start()
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        phone = phone_record(lab)
        device = account_service_device(lab)
        registry = er.async_get(lab.hass)
        entity_ids = [row.entity_id for row in er.async_entries_for_device(registry, device.id)]
        assert {"binary_sensor", "sensor", "event", "switch"} <= {
            key.partition(".")[0] for key in entity_ids
        }
        original = mailbox.async_remove_mailbox
        events = []

        async def remove_during_hardware_change(hass, endpoint_id):
            monkeypatch.setattr(mailbox, "async_remove_mailbox", original)
            lab.controller.schedule()
            await original(hass, endpoint_id)

        monkeypatch.setattr(mailbox, "async_remove_mailbox", remove_during_hardware_change)
        unsubscribe = lab.runtime.endpoints.subscribe(
            lambda event: events.append(event.event_type.value) if event.endpoint.endpoint_id == phone.endpoint_id else None)
        try:
            dr.async_get(lab.hass).async_remove_device(lab.device.id)
            await lab.hass.async_block_till_done(wait_background_tasks=True)
        finally:
            unsubscribe()
        assert [event for event in events if event in ("removed", "registered")] == ["removed"]
        assert not lab.entry.subentries and not lab.runtime.endpoints.endpoints
        assert all(registry.async_get(key) is None and lab.hass.states.get(key) is None for key in entity_ids)
        assert not any(f"phone_endpoint_{phone.endpoint_id}_" in record.message
                       and "already exists" in record.message for record in caplog.records)
    finally:
        await lab.hass.config_entries.async_unload_platforms(lab.entry, platforms)
