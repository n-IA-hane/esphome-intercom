"""Home Assistant level service tests through supported public APIs."""

from __future__ import annotations

from tests.legacy_identifier_test_inputs import (
    LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID,
)

import asyncio
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from homeassistant import loader
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.helpers import entity_registry as er
import pytest
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.config_flow import VoipStackConfigFlow
from pytest_homeassistant.common import MockConfigEntry

from .support.ha_frontend import prepare_frontend_dependency
from .test_managed_phones_ha import phone_lab as phone_lab, managed as managed


DOMAIN = "voip_stack"
INTEGRATION_DEPENDENCIES = {
    "assist_pipeline",
    "http",
    "lovelace",
    "network",
}

pytestmark = pytest.mark.ha


async def test_final_entry_removal_forgets_runtime_but_preserves_global_views(hass):
    from custom_components.voip_stack import async_remove_entry

    registration = object()
    bucket = {
        "registration": registration,
        "media_shutdown": object(),
        "debug_capture_tasks": {"finishing-write"},
        "manual_roster_entries": [{"name": "Kitchen"}],
        "entry-id": {"legacy": True},
    }
    hass.data[DOMAIN] = bucket
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-id", data={})
    await async_remove_entry(hass, entry)
    assert "manual_roster_entries" not in bucket
    assert "entry-id" not in bucket
    assert bucket["registration"] is registration
    assert bucket["debug_capture_tasks"] == {"finishing-write"}


async def test_phonebook_duplicate_name_notification(hass, caplog):
    from homeassistant.components import persistent_notification as notifications
    from homeassistant.core import callback
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator

    updates = []

    @callback
    def updated(kind, items):
        updates.append((kind, items))

    unsubscribe = notifications.async_register_callback(hass, updated)
    phone = RosterEntry("browser-a", "Casa", extension="100",
                        metadata={"endpoint_kind": "browser"})
    assist = RosterEntry("desk-b", "CASA", extension="777",
                         metadata={"endpoint_kind": "sip_account"})
    owner = PhonebookCoordinator(hass, None)
    try:
        owner._report_name_conflicts([phone, assist])
        await hass.async_block_till_done()
        assert len(updates) == 1
        notification = updates[0][1]["voip_stack_duplicate_phonebook_names"]
        assert "browser phone, username browser-a, extension 100" in notification["message"]
        assert "phone/contact, username desk-b, extension 777" in notification["message"]
        assert "may share a display name" in notification["message"]
        assert "must be unique" not in notification["message"]
        assert "Ambiguous VoIP dial names" in caplog.text
        assert all(record.levelname != "ERROR" for record in caplog.records)

        owner._report_name_conflicts([assist, phone])
        await hass.async_block_till_done()
        assert len(updates) == 1
        assert caplog.text.count("Ambiguous VoIP dial names") == 1

        # Reloading after a rename must also clear the previous notification.
        renamed = RosterEntry("desk-b", "Assistant", extension="777")
        PhonebookCoordinator(hass, None)._report_name_conflicts([phone, renamed])
        await hass.async_block_till_done()
        assert updates[-1][0] is notifications.UpdateType.REMOVED
    finally:
        unsubscribe()


async def test_shared_label_does_not_warn_when_public_group_name_resolves(hass):
    from unittest.mock import patch
    from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry, find_entry

    phone = RosterEntry("desk_1", "Studio", extension="101", account_username="desk_1",
                        metadata={"endpoint_kind": "sip_account"})
    group = RosterEntry("ring:studio", "Studio", extension="600",
                        metadata={"group_type": "ring"})
    assert find_entry([phone, group], "Studio") == group
    assert find_entry([phone, group], "desk_1") == phone
    with patch("custom_components.voip_stack.ha.composition.phonebook.persistent_notification.async_create") as notify:
        PhonebookCoordinator(hass, None)._report_name_conflicts([phone, group])
    notify.assert_not_called()


async def test_phonebook_unique_names_do_not_notify(hass):
    from homeassistant.components import persistent_notification as notifications
    from homeassistant.core import callback
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.composition.phonebook import PhonebookCoordinator

    updates = []

    @callback
    def updated(kind, items):
        updates.append(kind)

    unsubscribe = notifications.async_register_callback(hass, updated)
    try:
        PhonebookCoordinator(hass, None)._report_name_conflicts([
            RosterEntry("a", "Home", metadata={"ring_group": "All rooms"}),
            RosterEntry("b", "Kitchen", metadata={"ring_group": "All rooms"}),
            RosterEntry("c", "Home", enabled=False),
        ])
        await hass.async_block_till_done()
        assert updates == []
    finally:
        unsubscribe()


def _prepare_integration_dependencies(hass: HomeAssistant) -> None:
    """Provide dependency surfaces without starting unrelated HA services."""
    # These service tests model completed dependency setup, locally. The real
    # frontend-before-VoIP lifecycle is exercised by test_popup_frontend_ha.
    hass.config.components.update(INTEGRATION_DEPENDENCIES)
    prepare_frontend_dependency(hass)
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()


@asynccontextmanager
async def _native_contact_events(hass, entry):
    """Load the actual event platform for the configured contact owner only."""
    from homeassistant.config_entries import ConfigEntryState
    from pytest_homeassistant.common import mock_component
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    for dependency in (DOMAIN, "assist_pipeline", "ffmpeg", "frontend", "http", "lovelace", "media_source", "network", "web_rtc"):
        if dependency not in hass.config.components:
            mock_component(hass, dependency)
    endpoints = EndpointRegistry()
    entry.runtime_data = VoipStackRuntime(entry_transport_config(entry), {}, {},
        endpoints, PhoneAdapterRegistry(hass, endpoints))
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await hass.config_entries.async_forward_entry_setups(entry, ["event"])
    await hass.async_block_till_done()
    try:
        yield entry.runtime_data
    finally:
        assert await hass.config_entries.async_unload_platforms(entry, ["event"])


def _assert_native_contact_owner(hass, entry, contact_id):
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.configuration.contact_devices import (
        AUTOMATION_CONTACT_MODEL, automation_contact_device_identifier,
        automation_contact_event_unique_id, automation_contact_id_for_entity,
    )
    identifier = automation_contact_device_identifier(entry.entry_id, contact_id)
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
    assert device is not None and device.identifiers == {(DOMAIN, identifier)}
    assert device.model == AUTOMATION_CONTACT_MODEL and device.entry_type is dr.DeviceEntryType.SERVICE
    assert device.config_entry_id == entry.entry_id
    contact = next(row for row in entry.subentries.values() if row.subentry_type == "contact" and row.data["id"] == contact_id)
    assert device.config_subentry_id == contact.subentry_id
    entities = er.async_get(hass)
    entity_id = entities.async_get_entity_id("event", DOMAIN,
        automation_contact_event_unique_id(entry.entry_id, contact_id))
    entity = entities.async_get(entity_id)
    assert entity is not None and entity.device_id == device.id
    assert entity.config_entry_id == entry.entry_id and entity.config_subentry_id == contact.subentry_id
    assert automation_contact_id_for_entity(hass, entity_id, entry.entry_id) == contact_id
    assert hass.states.get(entity_id) is not None
    assert {row.unique_id for row in er.async_entries_for_config_entry(entities, entry.entry_id)} == {
        "voip_stack_call_event", automation_contact_event_unique_id(entry.entry_id, contact_id)}
    assert not any(row.subentry_type == "phone" for row in entry.subentries.values())
    assert not entry.runtime_data.endpoints.endpoints
    owned = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert {row.model for row in owned} == {"VoIP Stack PBX", AUTOMATION_CONTACT_MODEL}
    assert {frozenset(row.identifiers) for row in owned} == {
        frozenset({(DOMAIN, entry.entry_id)}), frozenset({(DOMAIN, identifier)})}
    return device, entity


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations) -> Iterator[None]:
    """Allow loading the checked-out custom integration."""
    import custom_components

    component_root = str(Path(__file__).parents[1] / "custom_components")
    original_path = custom_components.__path__
    custom_components.__path__ = [*original_path, component_root]
    yield
    custom_components.__path__ = original_path


async def test_physical_phone_call_response_uses_the_selected_esp_endpoint(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    components = await loader.async_get_custom_components(hass)
    assert DOMAIN in components
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    from custom_components.voip_stack.ha.services import service_handlers as voip_stack

    service_response = {
        "schema_version": 2,
        "success": True,
        "operation": "originate",
        "phone": {
            "device_id": "device-kitchen",
            "kind": "esphome",
            "name": "Waveshare P4 Touch",
        },
        "call": {
            "call_id": "",
            "state": "accepted",
            "destination": "Casa",
        },
    }
    action_result = MagicMock()
    action_result.as_service_response.return_value = service_response
    originate = AsyncMock(return_value=action_result)
    monkeypatch.setattr(voip_stack, "_originate_phone_action", originate)

    response = await hass.services.async_call(
        DOMAIN,
        "call",
        {
            "device_id": "device-kitchen",
            "destination": "Casa",
            "send_video": True,
        },
        blocking=True,
        return_response=True,
    )

    assert response == service_response
    originate.assert_awaited_once()
    action_result.as_service_response.assert_called_once_with()


async def test_default_browser_call_response_does_not_require_an_open_card(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    from custom_components.voip_stack.ha.services import service_handlers as voip_stack

    action_result = MagicMock()
    action_result.as_service_response.return_value = {
        "schema_version": 2,
        "success": True,
    }
    originate = AsyncMock(return_value=action_result)
    monkeypatch.setattr(voip_stack, "_originate_phone_action", originate)

    response = await hass.services.async_call(
        DOMAIN,
        "call",
        {"destination": "427"},
        blocking=True,
        return_response=True,
    )

    assert response == {"schema_version": 2, "success": True}
    originate.assert_awaited_once()


@pytest.mark.parametrize("admitted", [True, False], ids=["current-participant", "metadata-only"])
async def test_transfer_service_returns_the_refer_subscription_result(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    admitted: bool,
) -> None:
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    from custom_components.voip_stack.ha.services import transfer as call_transfer
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts as call_registry
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.account.phone_endpoint import (
        EndpointAvailability,
        EndpointKind,
        PhoneEndpoint,
    )
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.pbx.transfer import TransferOutcome
    from custom_components.voip_stack.pbx.call.causes import TerminalReason

    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.ha.sip import endpoint_termination

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint(
        endpoint_id="phone-endpoint",
        name="Office phone",
        kind=EndpointKind.SIP_ACCOUNT,
        username="phone-endpoint",
        device_id="phone-device",
        availability=EndpointAvailability.AVAILABLE,
    ))
    phones = PhoneAdapterRegistry(hass, endpoints)
    resolve_source = AsyncMock(wraps=phones.resolve_source)
    monkeypatch.setattr(phones, "resolve_source", resolve_source)
    registry = CallRegistry()
    registry.activate()
    registry.bind_endpoint_registry(endpoints)
    runtime = VoipStackRuntime({}, {}, {}, endpoints, phones, sip=registry)
    entry.runtime_data = runtime
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    assert compose_call_runtime(hass, runtime) is registry
    assert call_registry(hass) is registry
    session = registry.upsert(
        "active-call", state="in_call", owner="bridge", endpoint_id="phone-endpoint"
    )
    if admitted:
        registry.claim_endpoint(session.call_id, "phone-endpoint", role="source")
        registry.observe_leg(session.call_id, "native-source", kind=LegKind.SIP, role="caller",
            endpoint_id="phone-endpoint", state="in_call")
    terminate = AsyncMock()
    monkeypatch.setattr(endpoint_termination, "EndpointTerminationHandler",
                        lambda _hass: SimpleNamespace(terminate_reason=terminate))
    transfer = AsyncMock(
        return_value=TransferOutcome(True, TerminalReason.FORWARDED)
    )
    monkeypatch.setattr(call_transfer, "async_transfer_call", transfer)

    try:
        if not admitted:
            with pytest.raises(ServiceValidationError, match="selected phone does not own"):
                await hass.services.async_call(DOMAIN, "transfer", {
                    "device_id": "phone-device", "call_id": "active-call", "destination": "427",
                }, blocking=True, return_response=True)
            transfer.assert_not_awaited()
            terminate.assert_not_awaited()
            assert registry.get_session(session.call_id) is session and session.live
            return
        response = await hass.services.async_call(
            DOMAIN,
            "transfer",
            {
                "device_id": "phone-device",
                "call_id": "active-call",
                "destination": "427",
            },
            blocking=True,
            return_response=True,
        )

        assert response == {
            "schema_version": 1,
            "success": True,
            "call_id": "active-call",
            "destination": "427",
            "replaces_call_id": "",
            "status": 200,
            "state": "transferred",
        }
        resolve_source.assert_awaited_once()
        transfer.assert_awaited_once_with(
            runtime,
            call_transfer.CallTransferRequest(
                call_id="active-call", destination="427", endpoint_id="phone-endpoint"
            ),
            hass=hass,
        )
        assert registry.get_session("active-call") is session
        terminate.assert_not_awaited()
    finally:
        await registry.shutdown()
        endpoints.close()


async def test_default_phone_call_state_keeps_its_historical_entity_id(hass):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.configuration.sip_account_identity import async_migrate_account_identities
    entry = MockConfigEntry(domain=DOMAIN, version=7, minor_version=3, data={})
    entry.add_to_hass(hass)
    sub = ConfigSubentry(subentry_type='phone', title='Casa', unique_id='phone:default',
        data={'kind':'sip_account','name':'Casa','username':'Casa','password':'fixture-historical-secret',
              'ha_bindings':[{'source':'migration','reference':'legacy_ha_phone:default'}]})
    hass.config_entries.async_add_subentry(entry, sub)
    registry = er.async_get(hass)
    old = registry.async_get_or_create('sensor', DOMAIN, LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID,
        suggested_object_id='voip_stack_call_state', config_entry=entry)
    registry.async_update_entity(old.entity_id, name='Chosen call state')
    duplicate = registry.async_get_or_create('sensor', DOMAIN, 'phone_endpoint_Casa_call_state', config_entry=entry)
    from custom_components.voip_stack.ha.configuration.account_records import PhoneIdentityConflict
    with pytest.raises(PhoneIdentityConflict):
        await async_migrate_account_identities(hass, entry)
    assert registry.async_get(old.entity_id).unique_id == LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID
    assert registry.async_get(duplicate.entity_id).id == duplicate.id
    registry.async_remove(duplicate.entity_id)
    await async_migrate_account_identities(hass, entry)
    migrated = registry.async_get(old.entity_id)
    assert migrated.id == old.id and migrated.entity_id == old.entity_id
    assert migrated.unique_id == 'phone_endpoint_Casa_call_state'
    assert migrated.name == 'Chosen call state'


async def test_initial_phone_becomes_preferred_when_multiple_phones_exist() -> None:
    from custom_components.voip_stack.ha.composition.integration import _preferred_phone_device_id
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    registry = EndpointRegistry()
    registry.register(
        PhoneEndpoint(
            endpoint_id="default",
            device_id="device-casa",
            name="Casa",
            kind=EndpointKind.BROWSER,
        )
    )
    registry.register(
        PhoneEndpoint(
            endpoint_id="browser:test",
            device_id="device-test",
            name="Test",
            kind=EndpointKind.BROWSER,
        )
    )

    assert _preferred_phone_device_id(registry, "") == "device-casa"
    assert _preferred_phone_device_id(registry, "device-test") == "device-test"


async def test_purge_devices_is_disabled_before_resolving_or_removing_devices(
    hass: HomeAssistant,
) -> None:
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "purge_devices",
            {},
            blocking=True,
        )


async def test_entry_runtime_exposes_configuration_without_global_mirrors(
    hass: HomeAssistant,
) -> None:
    from custom_components.voip_stack.ha.configuration.config import (
        assist_config,
        debug_mode,
        media_capture_enabled,
        transport_config,
        trunk_config,
    )
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    runtime = VoipStackRuntime(
        transport_config={"sip_port": 5099, "rtp_port": 45000},
        assist_config={"assist_extension": "900"},
        trunk_config={"trunk_enabled": True},
        endpoints=MagicMock(),
        phones=MagicMock(),
        debug_mode=True,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    assert debug_mode(hass)
    assert not media_capture_enabled(hass)
    assert transport_config(hass)["sip_port"] == 5099
    assert assist_config(hass)["assist_extension"] == "900"
    assert trunk_config(hass)["trunk_enabled"] is True

    runtime.media_capture = True
    assert media_capture_enabled(hass)
    assert not {
        "transport_config",
        "assist_config",
        "trunk_config",
        "debug_mode",
        "media_capture",
    }.intersection(hass.data.get(DOMAIN, {}))


async def test_entry_runtime_owns_call_projection_and_detached_tasks(
    hass: HomeAssistant,
) -> None:
    from custom_components.voip_stack.ha.runtime.tasks import cancel_runtime_tasks, create_runtime_task
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts as call_registry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    runtime = VoipStackRuntime(
        transport_config={},
        assist_config={},
        trunk_config={},
        endpoints=MagicMock(),
        phones=MagicMock(),
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime

    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    registry = compose_call_runtime(hass, runtime)
    assert call_registry(hass) is registry
    task = create_runtime_task(hass, asyncio.sleep(60))

    assert runtime.sip is registry
    assert task in runtime.tasks
    assert not {"call_registry", "runtime_tasks"}.intersection(
        hass.data.get(DOMAIN, {})
    )

    await cancel_runtime_tasks(hass)
    assert task.cancelled()
    assert runtime.tasks == set()


@pytest.mark.parametrize('advertised_host', ['192.0.2.10', '198.51.100.20', None])
async def test_phonebook_pushes_only_changed_content_and_rehydrates_one_device(managed, monkeypatch, advertised_host):
    from aioesphomeapi import DeviceInfo
    from homeassistant.components.esphome.entry_data import RuntimeEntryData
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.device import esphome_provisioning
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    from .test_phone_services_ha import directory_actions
    lab = managed
    lab.runtime.transport_config['advertise_host'] = advertised_host or ''
    monkeypatch.setattr(esphome_provisioning.network, 'async_get_source_ip', AsyncMock(return_value='127.0.0.1'))
    directory_actions(lab.native.runtime_data)
    other = MockConfigEntry(domain='esphome', data={'host':'127.0.0.3','device_name':'second_node'})
    other.add_to_hass(lab.hass)
    device = dr.async_get(lab.hass).async_get_or_create(config_entry_id=other.entry_id,
        identifiers={('esphome','84c7bb000002')}, connections={(dr.CONNECTION_NETWORK_MAC,'84:c7:bb:00:00:02')}, name='Second phone')
    sent = []
    async def execute(service, data):
        sent.append((service.name, dict(data)))
    other.runtime_data = RuntimeEntryData(entry_id=other.entry_id, title=other.title,
        client=SimpleNamespace(is_connected=True, execute_service=execute), store=MagicMock(),
        device_info=DeviceInfo(name='second_node',friendly_name='Second phone',mac_address='84:C7:BB:00:00:02'),
        services=dict(lab.native.runtime_data.services), available=True)
    other.runtime_data.first_connect_done.set()
    state = er.async_get(lab.hass).async_get_or_create('sensor','esphome','84c7bb000002-voip_state',config_entry=other,device_id=device.id)
    lab.hass.states.async_set(state.entity_id,'idle')
    # Complete enrollment before testing delivery of an unchanged directory.
    await lab.controller.async_sync()
    coordinator = entry_phonebook(lab.hass,lab.runtime)
    store_manual_roster_entries(lab.hass,[RosterEntry('Casa',name='Casa',number='410')])
    lab.controller.configure_directory_service({'enabled':True,'ldap_port':1389,'base_dn':'ou=phonebook,dc=voip','tls':False},epoch='fixture-directory')
    lab.controller.start()
    try:
        await coordinator.async_start()
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        counts = [sum(name=='refresh_ldap_directory' for name,_ in calls) for calls in (lab.sent,sent)]
        assert all(value>=1 for value in counts)
        first = coordinator.roster_json
        await coordinator.async_refresh(deliver=True)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert [sum(name=='refresh_ldap_directory' for name,_ in calls) for calls in (lab.sent,sent)] == counts
        store_manual_roster_entries(lab.hass,[RosterEntry('Casa',name='Casa',number='410'),RosterEntry('Test',name='Test',number='411')])
        await coordinator.async_refresh(deliver=True)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert coordinator.roster_json!=first
        changed = [sum(name=='refresh_ldap_directory' for name,_ in calls) for calls in (lab.sent,sent)]
        assert changed==[value+1 for value in counts]
        replay=[]
        async def restored(service,data): replay.append((service.name,dict(data)))
        lab.native.runtime_data.client=SimpleNamespace(is_connected=True,execute_service=restored)
        lab.controller.schedule()
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert sum(name=='refresh_ldap_directory' for name,_ in replay)==1
        assert sum(name=='refresh_ldap_directory' for name,_ in sent)==changed[1]
        assert not any('roster_json' in values for calls in (lab.sent,sent,replay) for _name,values in calls)
    finally:
        await coordinator.async_close()


async def test_phonebook_hides_offline_peer_but_keeps_reconnect_metadata(managed):
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot
    from .test_managed_phones_ha import phone_record, bind_account
    lab=managed
    await lab.controller.async_sync()
    phone=phone_record(lab)
    update_phone_subentry(lab.hass,lab.entry,phone.username,{'extension':'669','conference_group':'all','conference_ring':True})
    set_phone_memberships(lab.hass,lab.entry,phone.username,'ring_group',['home'])
    await bind_account(lab,phone_record(lab))
    original,=await async_build_peer_snapshot(lab.hass)
    lab.native.runtime_data.available=False
    lab.native.runtime_data.client.is_connected=False
    await lab.controller.async_sync()
    current,=await async_build_peer_snapshot(lab.hass)
    assert current.endpoint_id==original.endpoint_id and current.extension=='669'
    for contact in lab.registrar.registered_contacts(phone.username):
        lab.registrar.remove_contact(contact.flow_key)
    assert await async_build_peer_snapshot(lab.hass)==[]
    lab.native.runtime_data.available=True
    lab.native.runtime_data.client.is_connected=True
    await lab.controller.async_sync()
    assert await async_build_peer_snapshot(lab.hass)==[]
    restored=phone_record(lab)
    assert restored.password==phone.password and restored.extension=='669'
    assert restored.ring_group=='home' and restored.conference_group=='all' and restored.conference_ring
    await bind_account(lab,restored)
    peer,=await async_build_peer_snapshot(lab.hass)
    assert peer.endpoint_id==original.endpoint_id and peer.extension=='669'


async def test_stale_esphome_state_event_uses_entry_generation(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.voip_stack.ha.presentation import esphome_state_bridge
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    runtime = VoipStackRuntime(
        transport_config={},
        assist_config={},
        trunk_config={},
        endpoints=EndpointRegistry(),
        phones=MagicMock(),
        esp_state_event_generations={"sensor.p4_voip_state": 2},
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    get_devices = AsyncMock()
    monkeypatch.setattr(esphome_state_bridge, "_get_voip_devices", get_devices)

    await esphome_state_bridge.async_emit_state_event(
        hass,
        "sensor.p4_voip_state",
        "idle",
        "in_call",
        generation=1,
    )

    get_devices.assert_not_awaited()
    assert "esp_state_event_generations" not in hass.data.get(DOMAIN, {})


async def test_renamed_esphome_state_entity_keeps_its_stable_role(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from homeassistant.helpers import entity_registry as er

    from custom_components.voip_stack.ha.presentation import esphome_state_bridge
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    runtime = VoipStackRuntime(
        transport_config={},
        assist_config={},
        trunk_config={},
        endpoints=EndpointRegistry(),
        phones=MagicMock(),
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        "esphome",
        "p4-text_sensor-voip_state",
        suggested_object_id="renamed_phone_status",
    )
    emit = AsyncMock()
    monkeypatch.setattr(esphome_state_bridge, "async_emit_state_event", emit)
    esphome_state_bridge.register_state_event_bridge(hass)

    hass.states.async_set(entity.entity_id, "ringing")
    await hass.async_block_till_done()

    emit.assert_awaited_once()
    assert emit.await_args.args[1] == entity.entity_id


async def test_device_resolver_is_cached_on_entry_runtime(
    hass: HomeAssistant,
) -> None:
    from custom_components.voip_stack.ha.directory.device_resolver import get_resolver
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    runtime = VoipStackRuntime(
        transport_config={},
        assist_config={},
        trunk_config={},
        endpoints=EndpointRegistry(),
        phones=MagicMock(),
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime

    assert get_resolver(hass) is get_resolver(hass) is runtime.device_resolver
    assert "device_resolver" not in hass.data.get(DOMAIN, {})


async def test_system_health_and_media_capture_repair_are_privacy_safe(
    hass: HomeAssistant,
    request,
) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.voip_stack.pbx.account.phone_endpoint import (
        EndpointAvailability,
        EndpointKind,
        PhoneEndpoint,
    )
    from custom_components.voip_stack.ha.diagnostics.configuration_issues import (
        MEDIA_CAPTURE_ISSUE_ID,
        async_sync_runtime_issues,
    )
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.system_health import system_health_info

    runtime = VoipStackRuntime(
        transport_config={},
        assist_config={},
        trunk_config={},
        endpoints=SimpleNamespace(
            endpoints=(
                PhoneEndpoint(
                    endpoint_id="esphome:health", kind=EndpointKind.ESPHOME, username="esp-health", name="ESP health", extension="",
                    availability=EndpointAvailability.AVAILABLE,
                ),
            )
        ),
        phones=MagicMock(),
        media_capture=True,
    )
    runtime.sip = MagicMock()
    runtime.sip.active_count.return_value = 2
    reservation = runtime.rtp_port_pool.admit((40000,))
    request.addfinalizer(reservation.release)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime

    async_sync_runtime_issues(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, MEDIA_CAPTURE_ISSUE_ID)
    health = await system_health_info(hass)

    assert issue is not None
    assert health["configured_phones"] == 1
    assert health["online_esphome_phones"] == 1
    assert health["active_calls"] == 2
    assert health["reserved_rtp_ports"] == 1
    assert health["advertise_host"] == "automatic"
    assert health["media_workers"] == 0
    assert not {"call_id", "device_id", "caller", "callee"}.intersection(health)

    runtime.media_capture = False
    async_sync_runtime_issues(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, MEDIA_CAPTURE_ISSUE_ID) is None


async def test_esphome_call_control_repair_tracks_missing_actions(
    phone_lab,
) -> None:
    from homeassistant.helpers import issue_registry as ir

    from custom_components.voip_stack.ha.diagnostics.provisioning_issues import (
        ESPHOME_ACTION_ISSUE_PREFIX,
        async_sync_esphome_action_issue,
    )
    from .test_managed_phones_ha import native_services

    lab = phone_lab
    hass = lab.hass
    lab.native.runtime_data.services = {}

    device = {
        "device_id": lab.device.id,
        "name": "P4",
        "route_id": "p4",
    }
    issue_id = f"{ESPHOME_ACTION_ISSUE_PREFIX}{lab.device.id}"

    lab.native.runtime_data.first_connect_done.clear()
    async_sync_esphome_action_issue(hass, device)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    lab.native.runtime_data.first_connect_done.set()

    async_sync_esphome_action_issue(hass, device)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)

    assert issue is not None
    assert issue.translation_placeholders == {
        "phone": "P4",
        "actions": "start_call_on_line, answer_call, decline_call, hangup_call",
        "configuration_url": "https://github.com/n-IA-hane/esphome-intercom/blob/main/yamls/README.md",
    }

    lab.native.runtime_data.services = native_services()
    async_sync_esphome_action_issue(hass, device)

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_deleting_the_last_browser_phone_does_not_restore_a_default(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.voip_stack.ha.composition.config_entry_runtime import (
        async_config_entry_updated,
        entry_phone_signature,
        entry_runtime_signature,
    )
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    entry = MockConfigEntry(domain=DOMAIN, data=initialize_duration_config({}), version=4)
    entry.add_to_hass(hass)
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    entry.runtime_data = VoipStackRuntime(
        transport_config=entry_transport_config(entry),
        assist_config={},
        trunk_config={},
        endpoints=EndpointRegistry(),
        phones=MagicMock(),
        entry_runtime_signature=entry_runtime_signature(entry),
        entry_phone_signature=entry_phone_signature(entry),
        entry_contacts_signature=(),
    )
    reload_entry = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload_entry)

    await async_config_entry_updated(hass, entry)

    assert not entry.subentries
    reload_entry.assert_not_awaited()


async def test_new_entry_bootstraps_one_normal_named_account(
    hass: HomeAssistant,
) -> None:
    from custom_components.voip_stack.ha.configuration.phone_config import (
        phone_endpoint_id,
        CONF_PHONE_KIND,
        CONF_PHONE_NAME,
        async_bootstrap_initial_account,
    )

    entry = MockConfigEntry(domain=DOMAIN, data={}, version=5)
    entry.add_to_hass(hass)
    hass.config.location_name = "Casa al Mare"

    created = async_bootstrap_initial_account(hass, entry)

    assert created is not None
    assert phone_endpoint_id(created) == "Casa al Mare"
    assert created.data[CONF_PHONE_KIND] == "sip_account"
    assert created.data["username"] == "Casa al Mare" and created.data["password"]
    assert created.data["voicemail"] == {"enabled": True, "max_seconds": 180}
    assert not created.data.get("ha_bindings")
    assert created.data[CONF_PHONE_NAME] == "Casa al Mare"
    assert async_bootstrap_initial_account(hass, entry) is None
    assert len(entry.subentries) == 1


async def test_v4_migration_marks_existing_phone_bootstrap_as_complete(
    hass: HomeAssistant,
) -> None:
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.const import CONF_INITIAL_PHONE_CREATED

    entry = MockConfigEntry(domain=DOMAIN, data={}, version=4)
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry)

    assert (entry.version, entry.minor_version) == (VoipStackConfigFlow.VERSION, VoipStackConfigFlow.MINOR_VERSION) == (7, 7)
    assert entry.data[CONF_INITIAL_PHONE_CREATED] is True
    assert not entry.subentries


async def test_contact_migration_preserves_routes_without_phone_entities(hass):
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
    from homeassistant.helpers import device_registry, entity_registry

    records = [
        {"id": "Sample contact", "name": "Sample contact", "extension": "", "ha_bridge": True,
         "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}},
        {"id": "external", "name": "External", "number": "+12025550123", "metadata": {"custom": "retained"}},
    ]
    entry = MockConfigEntry(domain=DOMAIN, data={"phonebook_contacts": records}, version=5)
    entry.add_to_hass(hass)
    assert await async_migrate_entry(hass, entry)
    assert contact_dicts(entry) == records
    assert "phonebook_contacts" not in entry.data
    identities = tuple(entry.subentries)
    async with _native_contact_events(hass, entry):
        device, event = _assert_native_contact_owner(hass, entry, "Sample contact")
        replace_contacts(hass, entry, records)
        await hass.async_block_till_done()
        assert tuple(entry.subentries) == identities
        same_device, same_event = _assert_native_contact_owner(hass, entry, "Sample contact")
        assert same_device.id == device.id and same_event.entity_id == event.entity_id
        replace_contacts(hass, entry, [])
        await hass.async_block_till_done()
        assert contact_dicts(entry) == []
        assert not entry.subentries
        assert device_registry.async_get(hass).async_get(device.id) is None
        assert entity_registry.async_get(hass).async_get(event.entity_id) is None


async def test_native_add_contact_flow_creates_only_a_contact(hass):
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    _prepare_integration_dependencies(hass)
    entry = MockConfigEntry(domain=DOMAIN, data=initialize_duration_config({}), version=6)
    entry.add_to_hass(hass)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "contact"), context={"source": "user"},
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"type": "automation"})
    assert result["step_id"] == "contact"
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"name": "Sample contact", "extension": "", "timeout": 30})
    assert result["type"] == "create_entry"
    contacts = contact_dicts(entry)
    assert len(contacts) == 1
    assert contacts[0]["name"] == "Sample contact"
    assert contacts[0]["metadata"]["virtual_endpoint"] == "automation"
    assert not contacts[0]["extension"]
    async with _native_contact_events(hass, entry):
        _assert_native_contact_owner(hass, entry, contacts[0]["id"])


async def _entry_with_contact_store(hass):
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry

    _prepare_integration_dependencies(hass)
    entry = MockConfigEntry(domain=DOMAIN, data=initialize_duration_config({}), version=7, minor_version=7)
    entry.add_to_hass(hass)
    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    entry.runtime_data = VoipStackRuntime(entry_transport_config(entry), {}, {}, EndpointRegistry(), MagicMock(),
                                          contacts=store)
    return entry, store


async def _submit_contact(hass, entry, values, *, kind="contact"):
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "contact"), context={"source": "user"},
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"type": kind})
    return await hass.config_entries.subentries.async_configure(result["flow_id"], values)


async def test_native_add_contact_flow_keeps_a_plain_contact_in_its_subentry(hass):
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    entry, store = await _entry_with_contact_store(hass)
    result = await _submit_contact(hass, entry, {"name": "Pizza", "extension": "55", "number": "+12025550123"})
    assert result["type"] == "create_entry"
    (pizza,) = contact_dicts(entry)
    assert (pizza["id"], pizza["name"], pizza["extension"]) == ("Pizza", "Pizza", "55")
    assert pizza["number"] == "+12025550123"
    assert store.contacts(MANUAL_SOURCE) == ()
    # The same name is a routing conflict, so the form re-opens instead of overwriting.
    again = await _submit_contact(hass, entry, {"name": "Pizza", "number": "+12025550199"})
    assert again["type"] == "form" and again["errors"] == {"base": "invalid_contact"}
    assert contact_dicts(entry) == [pizza] and store.contacts(MANUAL_SOURCE) == ()


async def test_native_add_contact_flow_keeps_device_contacts_as_subentries(hass):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    entry, store = await _entry_with_contact_store(hass)
    dahua = await _submit_contact(hass, entry, {
        "name": "Doorbell", "sip_uri": "sip:8001@192.0.2.20", "sip_profile": "dahua"})
    assert dahua["type"] == "create_entry"
    assert [row.title for row in entry.subentries.values()] == ["Doorbell"]
    assert store.contacts(MANUAL_SOURCE) == ()


async def test_native_reconfigure_of_a_contact_subentry_stays_a_subentry(hass):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    entry, store = await _entry_with_contact_store(hass)
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="contact", title="Legacy", unique_id="contact:Legacy",
        data={"id": "Legacy", "name": "Legacy", "number": "+12025550123", "extension": "", "address": "",
              "sip_uri": "", "port": 0, "enabled": True, "ha_bridge": False, "metadata": {}}))
    row = next(iter(entry.subentries.values()))
    form = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "contact"), context={"source": "reconfigure", "subentry_id": row.subentry_id})
    result = await hass.config_entries.subentries.async_configure(
        form["flow_id"], {**form["data_schema"]({}), "number": "+12025550188"})
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert entry.subentries[row.subentry_id].data["number"] == "+12025550188"
    assert store.contacts(MANUAL_SOURCE) == ()


async def test_native_cookbook_triggers_and_conditions_validate(hass, tmp_path):
    import re
    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers.trigger import async_validate_trigger_config
    from homeassistant.helpers.condition import async_validate_condition_config
    from homeassistant.util.yaml import Secrets, load_yaml
    from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    _prepare_integration_dependencies(hass)
    entry = MockConfigEntry(domain=DOMAIN, data=initialize_duration_config({}))
    entry.add_to_hass(hass)
    replace_contacts(hass, entry, [{"id": "welcome", "name": "Welcome",
        "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}}])

    def load_examples():
        text = (Path(__file__).parents[1] / "docs/AUTOMATION_DIALPLAN.md").read_text()
        # File-managed examples resolve secrets through HA's configuration loader.
        (tmp_path / "secrets.yaml").write_text('voip_gate_pin: "0042"\n')
        secrets = Secrets(tmp_path)
        examples = []
        for index, block in enumerate(re.findall(r"```yaml\n(.*?)```", text, re.S)):
            path = tmp_path / f"cookbook-{index}.yaml"
            path.write_text(block)
            examples.append(load_yaml(path, secrets))
        return examples

    examples = await hass.async_add_executor_job(load_examples)
    counts = {"triggers": 0, "conditions": 0}

    async def validate(value):
        if isinstance(value, dict):
            if str(value.get("trigger", "")).startswith("voip_stack."):
                await async_validate_trigger_config(hass, cv.TRIGGER_SCHEMA([value]))
                counts["triggers"] += 1
            if str(value.get("condition", "")).startswith("voip_stack."):
                await async_validate_condition_config(hass, cv.CONDITION_SCHEMA(value))
                counts["conditions"] += 1
            for child in value.values():
                await validate(child)
        elif isinstance(value, list):
            for child in value:
                await validate(child)

    async with _native_contact_events(hass, entry):
        _device, event = _assert_native_contact_owner(hass, entry, "welcome")
        assert event.entity_id == "event.welcome_call"
        for example in examples:
            await validate(example)
    assert counts["triggers"] >= 15
    assert counts["conditions"] >= 3


@pytest.mark.parametrize("device_id", ["spotpear-device", "p4-device"])
async def test_assist_llm_discovers_and_executes_existing_voip_intents(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, device_id: str
) -> None:
    """Exercise real HA platform discovery and IntentTool dispatch, not a tool stub."""
    from homeassistant.core import Context
    from homeassistant.helpers import llm as llm_helper
    from homeassistant.components import llm as llm_component

    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    assert await async_setup_component(hass, "llm", {})
    await hass.async_block_till_done()

    from custom_components.voip_stack.ha.assist import assist_intents
    from custom_components.voip_stack.llm import async_get_tools

    context = llm_helper.LLMContext(
        platform="openai_conversation", context=Context(), language="it",
        assistant="conversation", device_id=device_id,
    )
    api = await llm_helper.async_get_api(hass, "assist", context)
    assert not any(tool.name.startswith("voip_stack__") or tool.name in assist_intents.INTENT_TYPES for tool in api.tools)

    assist_intents.async_register_assist_intents(hass)
    api = await llm_helper.async_get_api(hass, "assist", context)
    tools = [tool for tool in api.tools if tool.integration == DOMAIN]
    assert {tool.name for tool in tools} == {f"voip_stack__{name}" for name in assist_intents.INTENT_TYPES}
    assert all(tool.name == f"voip_stack__{tool.intent_type}" for tool in tools)
    assert "voip_stack__VoipCall" in api.api_prompt
    assert async_get_tools(hass, context, "unrelated_api") is None

    origin = AsyncMock(return_value={"device_id": device_id, "name": "Satellite"})
    monkeypatch.setattr(assist_intents, "_origin_device", origin)
    monkeypatch.setattr(
        assist_intents, "_resolve_contact_or_area",
        AsyncMock(return_value=assist_intents.ContactResolution(canonical="Casa")),
    )
    monkeypatch.setattr(assist_intents, "_ha_peer_name", lambda _: "HA")
    calls = []

    async def record_call(call):
        calls.append(call)

    hass.services.async_register(DOMAIN, "call", record_call)
    result = await api.async_call_tool(
        llm_helper.ToolInput(tool_name="voip_stack__VoipCall", tool_args={"target": "casa"})
    )
    assert isinstance(result, llm_helper.ToolResult)
    assert len(calls) == 1
    assert calls[0].data == {"destination": "Casa", "device_id": device_id}
    assert calls[0].context is context.context
    received_intent = origin.await_args.args[0]
    assert received_intent.device_id == device_id

    # A text chat has no phone. It may only search the phonebook.
    context.device_id = None
    assert [tool.name for tool in async_get_tools(hass, context, "assist").tools] == ["voip_stack__VoipFindContact"]
    context.device_id = device_id
    assist_intents.async_unregister_assist_intents(hass)
    # The platform is cached by HA, but disabled intents must disappear immediately.
    api = await llm_helper.async_get_api(hass, "assist", context)
    assert not any(tool.name.startswith("voip_stack__") or tool.name in assist_intents.INTENT_TYPES for tool in api.tools)
    assert "VoipCall" not in api.api_prompt
    assert llm_component.DATA_PLATFORMS in hass.data


async def test_sip_capture_admin_action_download_and_clear(
    hass, hass_client_no_auth, hass_admin_user
):
    """HA's signed download works without tools inside the host/container."""
    from homeassistant.core import Context
    from custom_components.voip_stack.ha.composition.sip_capture import async_register_sip_capture
    from custom_components.voip_stack.drivers.sip.sip_capture import capture_io

    assert await async_setup_component(hass, "http", {})
    await async_register_sip_capture(hass)
    client = await hass_client_no_auth()
    hass.config.internal_url = "http://ha.example.test:8123"
    context = Context(user_id=hass_admin_user.id)
    async def action(operation):
        return await hass.services.async_call(
            DOMAIN, "capture_sip", {"operation": operation},
            blocking=True, return_response=True, context=context,
        )
    started = await action("start")
    assert started["active"]
    with pytest.raises(ServiceValidationError, match="already running"):
        await action("start")
    capture_io(
        b"BYE sip:peer@example.test SIP/2.0\r\nCall-ID: test\r\nCSeq: 2 BYE\r\nContent-Length: 0\r\n\r\n",
        SimpleNamespace(get_extra_info=lambda _: ("127.0.0.1", 5060)),
        ("127.0.0.2", 5060), outgoing=True,
    )
    stopped = await action("stop")
    assert not stopped["active"] and stopped["messages"] == 1
    assert stopped["download_url"] == "http://ha.example.test:8123" + stopped["download_path"]
    url = stopped["download_path"]
    response = await client.get(url)
    assert response.status == 200
    assert b"BYE sip:peer" in await response.read()
    assert response.headers["Cache-Control"] == "no-store"
    unsigned = await client.get(url.split("?", 1)[0])
    assert unsigned.status == 401
    await action("clear")
    expired = await client.get(url)
    assert expired.status == 404


async def test_sip_capture_rejects_non_admin_control(hass, hass_client_no_auth, hass_read_only_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized
    from custom_components.voip_stack.ha.composition.sip_capture import async_register_sip_capture

    assert await async_setup_component(hass, "http", {})
    await async_register_sip_capture(hass)
    await hass_client_no_auth()
    for operation in ("start", "stop", "status", "clear"):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN, "capture_sip", {"operation": operation},
                blocking=True, return_response=True,
                context=Context(user_id=hass_read_only_user.id),
            )


@pytest.mark.parametrize('extension', ['1000000003', '001000000003', '1' * 255])
async def test_long_extension_remains_in_account_state(phone_lab, extension):
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.composition.native_services import register_native_services as _async_register_services
    from .test_account_settings_transactions_ha import account

    lab = phone_lab
    row = await account(lab, "long-extension", "long-extension", extension)
    device = async_ensure_endpoint_device(lab.hass, lab.entry,
        lab.runtime.endpoints.require("long-extension"), lab.runtime.endpoints)
    await _async_register_services(lab.hass)
    state = await lab.hass.services.async_call(DOMAIN, "get_phone_state", {"device_id": device.id},
        blocking=True, return_response=True)
    assert state["extension"] == extension
    await lab.hass.services.async_call(DOMAIN, "set_account_settings",
        {"device_id": device.id, "extension": "1000000004"}, blocking=True)
    assert row.data["extension"] == "1000000004"
    state = await lab.hass.services.async_call(DOMAIN, "get_phone_state", {"device_id": device.id},
        blocking=True, return_response=True)
    assert state["extension"] == "1000000004"


async def test_retired_native_phones_migrate_without_removing_supported_phones(hass):
    from copy import deepcopy
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.duration_config import initial_service_timeouts
    from custom_components.voip_stack.drivers.sip.sip_registration_policy import (
        registrar_policy_defaults, AUDIO_RTCP_INTERVAL_FIELD, LOCAL_REDIRECT_HOPS_FIELD,
        SIP_INVITE_TIMEOUT_FIELD,
    )

    entry = MockConfigEntry(
        domain=DOMAIN, version=6, minor_version=1,
        data={"companion_enabled": True, "sip_port": 5060,
              "default_ringing_timeout": 37, "max_dialog_subscription_expires": 90,
              "registrar_contact_limit": 23, "service_timeouts": {"automation_timeout": 47},
              "parking": {"timeout": 321}},
    )
    entry.add_to_hass(hass)
    kinds = ("browser", "sip_account", "companion")
    children = {}
    registry = er.async_get(hass)
    for kind in kinds:
        child = ConfigSubentry(
            data={"kind": kind, "endpoint_id": kind, "name": kind},
            subentry_type="phone", title=kind, unique_id=kind,
        )
        hass.config_entries.async_add_subentry(entry, child)
        children[kind] = child
        registry.async_get_or_create(
            "sensor", DOMAIN, kind, config_entry=entry,
            config_subentry_id=child.subentry_id,
        )
    mobile = MockConfigEntry(domain="mobile_app", data={"device_name": "Phone"})
    mobile.add_to_hass(hass)
    tracker = registry.async_get_or_create(
        "device_tracker", "mobile_app", "phone", config_entry=mobile,
    )

    assert await async_migrate_entry(hass, entry)
    assert (entry.version, entry.minor_version) == (VoipStackConfigFlow.VERSION, VoipStackConfigFlow.MINOR_VERSION) == (7, 7)
    assert dict(entry.data) == {
        'sip_port': 5060, 'sip_registrar_enabled': True,
        'default_ringing_timeout': 37, 'max_dialog_subscription_expires': 90,
        **registrar_policy_defaults(), 'registrar_contact_limit': 23,
        'audio_rtcp_min_interval': AUDIO_RTCP_INTERVAL_FIELD.default,
        'sip_invite_timeout': SIP_INVITE_TIMEOUT_FIELD.default,
        'local_redirect_max_hops': LOCAL_REDIRECT_HOPS_FIELD.default,
        'service_timeouts': initial_service_timeouts({'automation_timeout': 47}),
        'parking': {'timeout': 321, 'return_destination': ''},
    }
    assert set(entry.subentries) == {children[k].subentry_id for k in ("browser", "sip_account")}
    assert registry.async_get_entity_id("sensor", DOMAIN, "companion") is None
    assert registry.async_get(tracker.entity_id) is tracker
    assert hass.config_entries.async_get_entry(mobile.entry_id) is mobile
    migrated = deepcopy(entry.as_dict())
    assert await async_migrate_entry(hass, entry)
    assert entry.as_dict() == migrated
    assert len(entry.subentries) == 2


async def test_duplicate_extension_repair_names_conflicts_and_clears(hass):
    from homeassistant.helpers import issue_registry as ir
    from custom_components.voip_stack.ha.diagnostics.configuration_issues import async_sync_extension_issues
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    esp = RosterEntry(id="spotpear", name="Spotpear", extension="1000", metadata={"endpoint_id": "esphome:ball"})
    assist = RosterEntry(id="assist", name="Assist", extension="1000", metadata={"virtual_endpoint": "assist_pipeline"})
    async_sync_extension_issues(hass, [esp, assist])
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "duplicate_extensions")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_placeholders == {"conflicts": "1000: Assist, Spotpear"}
    async_sync_extension_issues(hass, [esp, esp])
    assert ir.async_get(hass).async_get_issue(DOMAIN, "duplicate_extensions") is None
    async_sync_extension_issues(hass, [esp, assist])
    assist = RosterEntry(id="assist", name="Assist", extension="1001")
    async_sync_extension_issues(hass, [esp, assist])
    assert ir.async_get(hass).async_get_issue(DOMAIN, "duplicate_extensions") is None


async def test_flow_namespace_includes_discovered_esphome_extensions(hass):
    from custom_components.voip_stack.config_flow import _entry_route_mappings
    from custom_components.voip_stack.ha.configuration.config_validation import route_namespace_conflicts
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(endpoints=SimpleNamespace(endpoints=(
        PhoneEndpoint(endpoint_id="esphome:ball", kind=EndpointKind.ESPHOME, username="ball", name="Spotpear", extension="1000"),
    )))
    mappings = _entry_route_mappings(entry, {}, include_assist=False)
    assert route_namespace_conflicts(candidate_routes=("1000",), existing=mappings)
    assert not route_namespace_conflicts(candidate_routes=("1001",), existing=mappings)


async def test_identity_repair_uses_native_subentry_ownership_when_available(hass):
    from inspect import signature
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.helpers import issue_registry as ir
    from custom_components.voip_stack.ha.configuration.account_records import PhoneIdentityConflict
    from custom_components.voip_stack.ha.configuration.account_issues import async_sync_phone_identity_issue

    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    child = ConfigSubentry(subentry_type="phone", title="Desk", unique_id="phone:canonical", data={})
    hass.config_entries.async_add_subentry(entry, child)
    error = PhoneIdentityConflict("Desk", "canonical", "conflict", subentry_id=child.subentry_id)
    async_sync_phone_identity_issue(hass, entry, error)
    issues = ir.async_get(hass)
    key = (DOMAIN, "phone_identity_conflict_" + entry.entry_id)
    assert issues.issues[key].config_entry_id == entry.entry_id
    native_subentry = "config_subentry_id" in signature(ir.async_create_issue).parameters
    assert getattr(issues.issues[key], "config_subentry_id", None) == (child.subentry_id if native_subentry else None)
    hass.config_entries.async_remove_subentry(entry, child.subentry_id)
    await hass.async_block_till_done()
    if native_subentry:
        assert key not in issues.issues
    else:
        assert key in issues.issues  # Stable11.1 keeps the existing entry owner.
    async_sync_phone_identity_issue(hass, entry)


@pytest.mark.parametrize(('selection', 'result', 'expected'), [
    ({'digits': '1'}, {'status': 'received', 'digits': '1'}, True),
    ({'digits': '1'}, {'status': 'timeout', 'digits': '1'}, False),
    ({'status': 'completed', 'digits': '1'}, {'status': 'received', 'digits': '1'}, True),
    ({'status': 'completed', 'digits': '1'}, {'status': 'timeout', 'digits': '1'}, True),
    ({'status': 'completed', 'digits': '1'}, {'status': 'timeout', 'digits': '111'}, False),
    ({'status': 'completed', 'digits': '0042'}, {'status': 'timeout', 'digits': '0042'}, True),
    ({'status': 'completed', 'digits': '0042'}, {'status': 'received', 'digits': '42'}, False),
    ({'status': 'completed', 'digits': ''}, {'status': 'timeout', 'digits': ''}, True),
    ({'status': 'completed'}, {'status': 'cancelled', 'digits': '1'}, False),
    ({'status': 'completed'}, None, False),
])
async def test_keypad_completion_condition_keeps_existing_result_contract(hass, selection, result, expected):
    from homeassistant.helpers.condition import ConditionConfig
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution
    from custom_components.voip_stack.condition import DtmfResultCondition
    from custom_components.voip_stack.pbx.call.session import CallToken

    validated = await DtmfResultCondition.async_validate_config(hass, {'options': selection})
    checker = DtmfResultCondition(hass, ConditionConfig(options=validated['options']))
    execution = CallExecution(CallToken('condition-contract', 1), {}, dtmf_result=result)
    binding = current_execution.set(execution)
    try:
        assert checker._async_check() is expected
        assert execution.dtmf_result == result
    finally:
        current_execution.reset(binding)


async def test_voip_stack_uses_only_native_media_directories(hass, tmp_path):
    """Multiple local roots keep their existing IDs and no extra source appears."""
    from homeassistant.components import media_source
    from homeassistant.components.media_player import BrowseError

    hass.config.media_dirs = {"local": str(tmp_path), "cameras": str(tmp_path / "cameras")}
    (tmp_path / "cameras").mkdir()
    assert await async_setup_component(hass, "media_source", {})
    _prepare_integration_dependencies(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    sources = await media_source.async_browse_media(hass, "media-source://")
    identifiers = {child.media_content_id for child in sources.children}
    assert "media-source://media_source" in identifiers
    assert "media-source://voip_stack" not in identifiers
    with pytest.raises(BrowseError):
        await media_source.async_browse_media(hass, "media-source://voip_stack")
    with pytest.raises(media_source.Unresolvable):
        await media_source.async_resolve_media(hass, "media-source://voip_stack/kitchen/messages/sent/demo", None)
    assert set(hass.config.media_dirs) == {"local", "cameras"}


async def test_private_message_history_requires_account_control(
    hass, hass_ws_client, hass_read_only_access_token, tmp_path,
):
    """Read SIP history over HA's authenticated WebSocket without publishing files."""
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.composition.sip_events import HAEventServices
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    media = tmp_path / "media"
    hass.config.media_dirs = {"local": str(media)}
    client = await hass_ws_client(hass)
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    try:
        _prepare_integration_dependencies(hass)
        assert await async_setup_component(hass, DOMAIN, {})
        entry = MockConfigEntry(domain=DOMAIN, version=7, data={})
        entry.add_to_hass(hass)
        registry = EndpointRegistry()
        entry.runtime_data = VoipStackRuntime({}, {}, {}, registry, MagicMock())
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
            data={"name": "Kitchen", "username": "kitchen", "kind": "sip_account"}))
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, "kitchen")})
        er.async_get(hass).async_get_or_create("sensor", DOMAIN, "inbox_status",
            device_id=device.id, config_entry=entry)
        registry.register(PhoneEndpoint(endpoint_id="kitchen", name="Kitchen", username="kitchen",
                          kind=EndpointKind.SIP_ACCOUNT, device_id=device.id))
        command = {"type": "voip_stack/messages/list", "endpoint_id": "kitchen"}
        await client.send_json({"id": 1, **command})
        assert (await client.receive_json())["result"] == {"received": [], "sent": []}
        event = HAEventServices(hass)
        event.message_received("kitchen", "desk", "text/plain", "Hello from Kitchen")
        event.message_received("desk", "kitchen", "text/plain", "Hello from Desk")
        event.message_received("kitchen", "desk", "text/plain", "Ready")
        await hass.async_block_till_done()
        await reader.send_json({"id": 1, **command})
        denied = await reader.receive_json()
        assert denied["error"]["code"] == "unauthorized" and "Hello" not in str(denied)
        await client.send_json({"id": 2, **command, "limit": 1})
        page = (await client.receive_json())["result"]
        received, = page["received"]
        sent, = page["sent"]
        assert received["text"] == "Hello from Desk" and sent["text"] == "Ready"
        assert received["peer"] == sent["peer"] == "desk"
        assert received["id"] != sent["id"]
        await client.send_json({"id": 3, **command, "offset": 1})
        older = (await client.receive_json())["result"]
        assert older["received"] == [] and [item["text"] for item in older["sent"]] == ["Hello from Kitchen"]
        assert not list(media.rglob("*"))
    finally:
        await reader.close()
        await client.close()
