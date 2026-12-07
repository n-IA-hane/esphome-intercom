"""Camera-send intent must not rebuild the unchanged public phone directory."""

from .browser_document_test_inputs import connect_browser
import asyncio
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import WSMsgType
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import Unauthorized
import pytest

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.composition import config_entry_runtime as updates
from custom_components.voip_stack.ha.configuration import phone_config
from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
from custom_components.voip_stack.ha.runtime.phonebook import async_refresh_directory as refresh_directory
from custom_components.voip_stack.ha.services import softphone_video_intent
from custom_components.voip_stack.ha.presentation import browser_phone_data
from custom_components.voip_stack.ha.presentation import browser_phone_runtime
from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.test_phone_settings_ha import phones as phones

pytestmark = pytest.mark.ha


def establish_browser(calls, call_id):
    calls.observe_leg(call_id, "browser:kitchen", kind=LegKind.BROWSER, role="ha_softphone",
        projects_account=True, endpoint_id="kitchen", state="in_call")
    participant = calls.get_session(call_id).legs["browser:kitchen"]
    participant.media_client_id = "camera-directory-client"
    return participant


@pytest.fixture
async def setup_camera(hass, monkeypatch, enable_custom_integrations, socket_enabled, request):
    """Run normal entry composition; only unrelated platform/network I/O is inert."""
    from homeassistant.config_entries import ConfigSubentry
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.composition import integration
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.configuration.const import CONF_INITIAL_PHONE_CREATED
    from .test_ha_integration_runtime import _prepare_integration_dependencies

    _prepare_integration_dependencies(hass)
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({
        CONF_INITIAL_PHONE_CREATED: True, "phone_provisioning": {"enabled": False},
    }))
    entry.add_to_hass(hass)
    for name in ("kitchen", "bedroom"):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone",
            unique_id="phone:" + name, title=name.title(), data={"kind": "sip_account",
                "name": name.title(), "username": name, "password": "fixture-kept-password",
                "send_video": False, "enabled": True}))
    monkeypatch.setattr(integration, "_async_start_sip_endpoint", AsyncMock(return_value=True))
    monkeypatch.setattr(integration, "_async_start_sip_trunk", AsyncMock())
    setup_running = True
    async def reload_entry(_entry_id):
        assert not setup_running, "Reload must not wait on the setup operation invoking it"
        return False
    reload = AsyncMock(side_effect=reload_entry)
    if getattr(request, "param", {}).get("transport_change"):
        async def forward(_entry, _platforms):
            hass.config_entries.async_update_entry(entry, data={**entry.data, "sip_port": 6381})
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
        monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    else:
        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True))
    assert await integration.async_setup_entry(hass, entry)
    setup_running = False
    await hass.async_block_till_done(wait_background_tasks=True)
    runtime = entry.runtime_data
    runtime.sip.activate()
    runtime.sip.upsert("setup-camera-call", state="in_call", owner="bridge",
        endpoint_id="kitchen", source_endpoint_id="kitchen")
    runtime.sip.claim_endpoint("setup-camera-call", "kitchen", role="source")
    establish_browser(runtime.sip, "setup-camera-call")
    intent = AsyncMock(return_value=True)
    monkeypatch.setattr(softphone_video_intent, "async_apply_send_video_intent", intent)
    try:
        yield SimpleNamespace(entry=entry, runtime=runtime, intent=intent, reload=reload)
    finally:
        await integration.async_unload_entry(hass, entry)


async def test_first_camera_setting_after_entry_setup_updates_only_selected_account(hass, setup_camera, monkeypatch):
    from custom_components.voip_stack.ha.composition import mailbox, physical_phone_runtime
    from custom_components.voip_stack.ha.device import phone_services
    from custom_components.voip_stack.ha.sip import trunk_runtime

    lab = setup_camera
    endpoint = lab.runtime.endpoints.require("kitchen")
    other = lab.runtime.endpoints.require("bedroom")
    owner = lab.runtime.sip
    owner.upsert("setup-camera-call", state="in_call", owner="bridge", endpoint_id="kitchen",
        source_endpoint_id="kitchen")
    owner.claim_endpoint("setup-camera-call", "kitchen", role="source")
    participant = establish_browser(owner, "setup-camera-call")
    before_claims = owner.endpoint_claims_snapshot()
    sync = Mock(wraps=phone_config.sync_registry_from_entry)
    validate = Mock(wraps=phone_config.validate_phone_subentry_data)
    publish = Mock(wraps=updates._publish_ha_softphone_state)
    trunks, services, mailboxes, physical = (AsyncMock() for _ in range(4))
    monkeypatch.setattr(phone_config, "sync_registry_from_entry", sync)
    monkeypatch.setattr(phone_config, "validate_phone_subentry_data", validate)
    monkeypatch.setattr(updates, "sync_registry_from_entry", sync)
    monkeypatch.setattr(updates, "_publish_ha_softphone_state", publish)
    monkeypatch.setattr(browser_phone_runtime, "_publish_ha_softphone_state", publish)
    monkeypatch.setattr(trunk_runtime, "async_reconcile_trunks", trunks)
    monkeypatch.setattr(phone_services, "async_reconcile_phone_services", services)
    monkeypatch.setattr(mailbox, "async_refresh_mailbox_state", mailboxes)
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", physical)
    await hass.services.async_call("voip_stack", "set_send_video", {
        "device_id": endpoint.device_id, "send_video": True}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    saved = phone_config.phone_subentry_by_endpoint_id(lab.entry, "kitchen")
    assert saved.data["send_video"] is False
    assert lab.runtime.endpoints.require("kitchen").send_video is False
    assert lab.runtime.endpoints.require("kitchen").active_call_id == "setup-camera-call"
    assert lab.runtime.endpoints.require("bedroom") == other
    assert owner.endpoint_claims_snapshot() == before_claims
    assert "send_video" not in browser_phone_data._ha_softphone_store(hass, "kitchen")
    validate.assert_not_called()
    sync.assert_not_called()
    trunks.assert_not_awaited()
    services.assert_not_awaited()
    mailboxes.assert_not_awaited()
    physical.assert_not_awaited()
    assert {call.kwargs["endpoint_id"] for call in publish.call_args_list} == {"kitchen"}
    assert lab.intent.await_count == 1 and lab.intent.await_args.args == (hass, "kitchen", True)
    assert lab.intent.await_args.kwargs["target"].participant is participant


@pytest.mark.parametrize("mutation", ["parent", "options", "other-subentry", "pbx-title"])
async def test_camera_with_complete_entry_delta_keeps_normal_reconciliation(hass, setup_camera, monkeypatch, mutation):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.composition import mailbox, physical_phone_runtime
    from custom_components.voip_stack.ha.device import phone_services
    from custom_components.voip_stack.ha.sip import trunk_runtime

    lab = setup_camera
    trunks, services, mailboxes, physical = (AsyncMock() for _ in range(4))
    monkeypatch.setattr(trunk_runtime, "async_reconcile_trunks", trunks)
    monkeypatch.setattr(phone_services, "async_reconcile_phone_services", services)
    monkeypatch.setattr(mailbox, "async_refresh_mailbox_state", mailboxes)
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", physical)
    if mutation == "parent":
        hass.config_entries.async_update_entry(lab.entry,
            data={**lab.entry.data, "parking": {"slots": ["701", "702"], "timeout": 120}})
    elif mutation == "options":
        hass.config_entries.async_update_entry(lab.entry, options={"future": {"nested": [False, 0]}})
    elif mutation == "other-subentry":
        hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(subentry_type="future-owner",
            unique_id="future:kept", title="Future owner", data={"nested": {"enabled": False}}))
    else:
        pbx = next(row for row in lab.entry.subentries.values() if row.subentry_type == "pbx")
        hass.config_entries.async_update_subentry(lab.entry, pbx, title="Renamed PBX grouping")
    endpoint = lab.runtime.endpoints.require("kitchen")
    await hass.services.async_call("voip_stack", "set_send_video", {
        "device_id": endpoint.device_id, "send_video": True}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert lab.runtime.endpoints.require("kitchen").send_video is False
    assert phone_config.phone_subentry_by_endpoint_id(lab.entry, "kitchen").data["send_video"] is False
    trunks.assert_awaited()
    services.assert_awaited()
    mailboxes.assert_awaited()
    physical.assert_awaited()
    if mutation == "parent":
        from custom_components.voip_stack.ha.configuration.parking_config import parking_settings
        assert parking_settings(hass)["slots"] == ["701", "702"]
    elif mutation == "options":
        assert lab.entry.options == {"future": {"nested": [False, 0]}}
    elif mutation == "other-subentry":
        assert next(row for row in lab.entry.subentries.values() if row.subentry_type == "future-owner").data == {
            "nested": {"enabled": False}}
    else:
        assert next(row for row in lab.entry.subentries.values() if row.subentry_type == "pbx").title == "Renamed PBX grouping"


@pytest.mark.parametrize("invalid", ["alias", "forward-loop"])
async def test_camera_boolean_keeps_existing_namespace_validation(hass, setup_camera, invalid):
    lab = setup_camera
    bedroom = phone_config.phone_subentry_by_endpoint_id(lab.entry, "bedroom")
    if invalid == "alias":
        candidate = {"send_video": True, "extension": "kitchen"}
    else:
        phone_config.update_phone_subentry(hass, lab.entry, "kitchen",
            {"call_policy": {"always": {"kind": "contact", "target": "bedroom"}}})
        await hass.async_block_till_done(wait_background_tasks=True)
        candidate = {"send_video": True,
            "call_policy": {"always": {"kind": "contact", "target": "kitchen"}}}
    before = dict(bedroom.data)
    with pytest.raises(ValueError):
        phone_config.update_phone_subentry(hass, lab.entry, "bedroom", candidate)
    assert dict(bedroom.data) == before
    assert lab.runtime.endpoints.require("bedroom").send_video is False
    lab.intent.assert_not_awaited()


@pytest.mark.parametrize("error", [RuntimeError("reconcile failed"), asyncio.CancelledError()])
async def test_failed_or_cancelled_config_apply_retries_before_camera_selection(hass, setup_camera, monkeypatch, error):
    from custom_components.voip_stack.ha.composition import physical_phone_runtime

    lab = setup_camera
    physical = AsyncMock(side_effect=error)
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", physical)
    with pytest.raises(type(error)):
        await updates.async_config_entry_updated(hass, lab.entry)
    physical.side_effect = None
    await updates.async_config_entry_updated(hass, lab.entry)
    physical.reset_mock()
    sync = Mock(wraps=phone_config.sync_registry_from_entry)
    monkeypatch.setattr(phone_config, "sync_registry_from_entry", sync)
    monkeypatch.setattr(updates, "sync_registry_from_entry", sync)
    endpoint = lab.runtime.endpoints.require("kitchen")
    await hass.services.async_call("voip_stack", "set_send_video", {
        "device_id": endpoint.device_id, "send_video": True}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert lab.runtime.endpoints.require("kitchen").send_video is False
    sync.assert_not_called()
    physical.assert_not_awaited()


@pytest.mark.parametrize("setup_camera", [{"transport_change": True}], indirect=True)
async def test_transport_edit_during_setup_defers_reload_and_keeps_update_unapplied(setup_camera):
    lab = setup_camera
    assert lab.entry.data["sip_port"] == 6381
    lab.reload.assert_awaited_once_with(lab.entry.entry_id)
    assert lab.runtime.entry_configuration_signature is None


async def test_config_aba_while_owner_waits_does_not_confirm_camera_early(hass, setup_camera, monkeypatch):
    from custom_components.voip_stack.ha.composition import physical_phone_runtime

    lab = setup_camera
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed(_hass, _entry):
        entered.set()
        await release.wait()
    physical = AsyncMock(side_effect=delayed)
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", physical)
    first = hass.async_create_task(updates.async_config_entry_updated(hass, lab.entry))
    await asyncio.wait_for(entered.wait(), 1)
    sync = Mock(wraps=phone_config.sync_registry_from_entry)
    monkeypatch.setattr(phone_config, "sync_registry_from_entry", sync)
    monkeypatch.setattr(updates, "sync_registry_from_entry", sync)
    old_options = dict(lab.entry.options)
    try:
        hass.config_entries.async_update_entry(lab.entry, options={"temporary": True})
        hass.config_entries.async_update_entry(lab.entry, options=old_options)
        phone_config.update_phone_subentry(hass, lab.entry, "kitchen", {"send_video": True})
        assert sync.call_count == 1
    finally:
        release.set()
        await first
    await hass.async_block_till_done(wait_background_tasks=True)
    assert lab.entry.options == old_options
    assert lab.runtime.endpoints.require("kitchen").send_video is True
    assert "send_video" not in browser_phone_data._ha_softphone_store(hass, "kitchen")
    sync.reset_mock()
    physical.reset_mock()
    endpoint = lab.runtime.endpoints.require("kitchen")
    await hass.services.async_call("voip_stack", "set_send_video", {
        "device_id": endpoint.device_id, "send_video": False}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    sync.assert_not_called()
    physical.assert_not_awaited()


async def test_camera_callback_never_publishes_old_preference_after_await(hass, setup_camera, monkeypatch):
    lab = setup_camera
    entered, release = asyncio.Event(), asyncio.Event()
    original_load = updates._async_load_ha_softphone_store
    original_publish = updates._publish_ha_softphone_state
    blocked = False
    observed = []

    async def delayed(*args, **kwargs):
        nonlocal blocked
        if kwargs['endpoint_id'] == 'kitchen' and not blocked:
            blocked = True
            entered.set()
            await release.wait()
        await original_load(*args, **kwargs)

    def published(_hass, *, endpoint_id):
        saved = phone_config.phone_subentry_by_endpoint_id(lab.entry, endpoint_id)
        observed.append((endpoint_id, browser_phone_data._ha_softphone_store(hass, endpoint_id).get('send_video', False),
            saved.data.get('send_video', False)))
        original_publish(_hass, endpoint_id=endpoint_id)

    monkeypatch.setattr(updates, '_async_load_ha_softphone_store', delayed)
    monkeypatch.setattr(updates, '_publish_ha_softphone_state', published)
    endpoint = lab.runtime.endpoints.require('kitchen')
    try:
        phone_config.update_phone_subentry(hass, lab.entry, 'kitchen', {'extension': '573'})
        await asyncio.wait_for(entered.wait(), 1)
        await hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': endpoint.device_id, 'send_video': True}, blocking=True)
        await hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': endpoint.device_id, 'send_video': False}, blocking=True)
    finally:
        release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert observed and all(projected == saved for _endpoint_id, projected, saved in observed)
    assert lab.runtime.endpoints.require('kitchen').send_video is False
    assert 'send_video' not in browser_phone_data._ha_softphone_store(hass, 'kitchen')


async def test_camera_with_other_stored_json_type_change_keeps_normal_writer(hass, setup_camera, monkeypatch):
    lab = setup_camera
    phone_config.update_phone_subentry(hass, lab.entry, 'kitchen', {'future_setting': False})
    await hass.async_block_till_done(wait_background_tasks=True)
    sync = Mock(wraps=phone_config.sync_registry_from_entry)
    monkeypatch.setattr(phone_config, 'sync_registry_from_entry', sync)
    phone_config.update_phone_subentry(hass, lab.entry, 'kitchen', {'send_video': True, 'future_setting': 0})
    sync.assert_called_once()
    await hass.async_block_till_done(wait_background_tasks=True)
    saved = phone_config.phone_subentry_by_endpoint_id(lab.entry, 'kitchen')
    assert saved.data['send_video'] is True and type(saved.data['future_setting']) is int


@pytest.fixture
async def camera(hass, phones, monkeypatch):
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts

    runtime = phones.entry.runtime_data
    entry_phonebook(hass, runtime)
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    owner = compose_call_runtime(hass, runtime)
    owner.activate()
    runtime.transport_config.update(
        sip_port=5099, rtp_port=40000, advertise_host="127.0.0.1"
    )
    store = browser_phone_data._ha_softphone_store(hass, "kitchen")
    store.update(
        config_entry_id=phones.entry.entry_id, state="in_call", call_id="camera-call"
    )
    owner.upsert("camera-call", state="in_call", owner="bridge", endpoint_id="kitchen",
        source_endpoint_id="kitchen")
    owner.claim_endpoint("camera-call", "kitchen", role="source")
    monkeypatch.setattr(updates, "async_refresh_directory", refresh_directory)
    await updates.async_refresh_directory(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    from .test_account_settings_transactions_ha import capture_applied_signatures
    capture_applied_signatures(SimpleNamespace(runtime=runtime, entry=phones.entry))
    runtime.entry_contacts_signature = tuple(contact_dicts(phones.entry))
    completed = asyncio.Event()
    directory = runtime.directory
    publications = []
    unsubscribe_directory = directory.subscribe(
        lambda: publications.append((directory.generation, directory.snapshot()))
    )

    async def updated(_hass, entry):
        await updates.async_config_entry_updated(_hass, entry)
        completed.set()

    remove = phones.entry.add_update_listener(updated)
    refresh = AsyncMock(wraps=updates.async_refresh_directory)
    publish = Mock(wraps=updates._publish_ha_softphone_state)
    intent = AsyncMock(return_value=True)
    monkeypatch.setattr(updates, "async_refresh_directory", refresh)
    monkeypatch.setattr(updates, "_publish_ha_softphone_state", publish)
    monkeypatch.setattr(browser_phone_runtime, "_publish_ha_softphone_state", publish)
    monkeypatch.setattr(softphone_video_intent, "async_apply_send_video_intent", intent)

    async def send(enabled, context=None):
        completed.clear()
        await voip_stack._handle_set_send_video_service(
            ServiceCall(
                hass,
                "voip_stack",
                "set_send_video",
                {"device_id": "device-kitchen", "send_video": enabled},
                context=context or Context(),
            )
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    yield SimpleNamespace(
        **vars(phones),
        runtime=runtime,
        store=store,
        completed=completed,
        directory=directory,
        publications=publications,
        refresh=refresh,
        publish=publish,
        intent=intent,
        send=send,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    remove()
    unsubscribe_directory()
    await owner.shutdown()


async def test_camera_service_persists_publishes_and_keeps_live_intent_without_directory_scan(
    hass, camera
):
    participant = establish_browser(camera.runtime.sip, "camera-call")
    for enabled in (True, False):
        await camera.send(enabled)
        saved = phone_config.phone_subentry_by_endpoint_id(camera.entry, "kitchen")
        assert saved.data.get("send_video", False) is False
        assert camera.registry.require("kitchen").send_video is False
        assert camera.registry.require("kitchen").active_call_id == "camera-call"
        assert "send_video" not in camera.store
        assert camera.store["call_id"] == "camera-call"
        assert camera.store["state"] == "in_call"
        assert camera.runtime.entry_phone_records["kitchen"].get("send_video", False) is False
        assert camera.runtime.entry_phone_signature == updates.entry_phone_signature(
            camera.entry
        )
        assert camera.publish.call_args.kwargs["endpoint_id"] == "kitchen"
        assert camera.intent.await_args.args == (hass, "kitchen", enabled)
        assert camera.intent.await_args.kwargs["target"].participant is participant
    assert camera.intent.await_count == 2
    camera.refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        {"name": "New kitchen"},
        {"extension": "567"},
        {"ring_group": "family"},
        {"conference_group": "family"},
        {"conference_ring": True},
        {"enabled": False},
        {"dnd": True},
        {"auto_answer": True},
        {"call_policy": {"always": {"target": "bedroom"}}},
        {"video_enabled": False},
        {"kind": "sip_account", "username": "desk", "password": "fixture-password"},
    ],
)
@pytest.mark.parametrize("with_camera", [False, True])
async def test_routing_and_mixed_phone_changes_still_refresh(
    hass, camera, change, with_camera
):
    values = {**change, **({"send_video": True} if with_camera else {})}
    if 'username' in change:
        from copy import deepcopy
        before = deepcopy(dict(phone_config.phone_subentry_by_endpoint_id(camera.entry, 'kitchen').data))
        with pytest.raises(ValueError, match='native account configuration'):
            phone_config.update_phone_subentry(hass, camera.entry, 'kitchen', values)
        assert dict(phone_config.phone_subentry_by_endpoint_id(camera.entry, 'kitchen').data) == before
        camera.refresh.assert_not_awaited()
        return
    before = (camera.directory.generation, camera.directory.snapshot(), len(camera.publications))
    phone_config.update_phone_subentry(hass, camera.entry, "kitchen", values)
    await asyncio.wait_for(camera.completed.wait(), 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    if "ring_group" in change:
        assert camera.directory.generation == before[0] + 1
        assert camera.directory.snapshot() != before[1]
        assert len(camera.publications) == before[2] + 1
        group = next(row for row in camera.directory.snapshot()
                     if row.name == "family" and row.metadata.get("group_type") == "ring")
        assert "kitchen" in group.metadata["members"]
    else:
        camera.refresh.assert_awaited_once_with(hass)


async def test_phone_removal_with_camera_change_still_refreshes_and_retires_state(
    hass, camera, monkeypatch
):
    from custom_components.voip_stack.ha.media import mailbox

    remove_mailbox = AsyncMock()
    monkeypatch.setattr(mailbox, "async_remove_mailbox", remove_mailbox)
    # Coalesce changes before the callback, as HA can do for concurrent edits.
    bedroom = phone_config.phone_subentry_by_endpoint_id(camera.entry, "bedroom")
    connect_browser(camera.runtime, "bedroom")
    hass.config_entries.async_remove_subentry(camera.entry, bedroom.subentry_id)
    phone_config.update_phone_subentry(
        hass, camera.entry, "kitchen", {"send_video": True}
    )
    await asyncio.wait_for(camera.completed.wait(), 1)
    await hass.async_block_till_done()
    assert camera.refresh.await_count >= 1
    assert camera.registry.get("bedroom") is None
    assert "bedroom" not in camera.runtime.browser_documents.counts
    remove_mailbox.assert_awaited_once_with(hass, "bedroom")


@pytest.mark.parametrize("mutation", ["title", "add_phone", "add_contact"])
async def test_directory_structure_changes_with_camera_still_refresh(
    hass, camera, mutation
):
    from homeassistant.config_entries import ConfigSubentry

    establish_browser(camera.runtime.sip, "camera-call")
    if mutation == "title":
        child = phone_config.phone_subentry_by_endpoint_id(camera.entry, "kitchen")
        hass.config_entries.async_update_subentry(
            camera.entry, child, title="New title"
        )
    elif mutation == "add_phone":
        phone_config._add_phone_subentry(
            hass,
            camera.entry,
            data={
                "endpoint_id": "new-phone",
                "kind": "browser",
                "name": "New phone",
            },
            title="New phone",
        )
    else:
        hass.config_entries.async_add_subentry(
            camera.entry,
            ConfigSubentry(
                subentry_type="contact",
                unique_id="contact:new-peer",
                title="New peer",
                data={"id": "new-peer", "number": "42", "name": "New peer"},
            ),
        )
    await camera.send(True)
    await hass.async_block_till_done()
    assert camera.refresh.await_count >= 1


@pytest.mark.parametrize(
    "change",
    [
        {"username": "renamed-desk"},
        {"password": "updated-fixture-password"},
        {"send_video": True},
    ],
)
async def test_sip_account_identity_changes_refresh_but_ha_camera_preference_does_not(hass, camera, change):
    phone_config._add_phone_subentry(
        hass,
        camera.entry,
        data={
            "endpoint_id": "desk",
            "kind": "sip_account",
            "name": "Desk",
            "username": "desk",
            "password": "fixture-password",
        },
        title="Desk",
    )
    await asyncio.wait_for(camera.completed.wait(), 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    camera.completed.clear()
    camera.refresh.reset_mock()
    before = (camera.directory.generation, camera.directory.snapshot(), len(camera.publications))
    account_id = phone_config.phone_subentry_by_endpoint_id(camera.entry, "desk").subentry_id
    if 'username' in change:
        from custom_components.voip_stack.ha.configuration.sip_account_identity import async_migrate_account_identities
        from custom_components.voip_stack.pbx.call.causes import TerminalReason
        from custom_components.voip_stack.pbx.call.termination import TerminationIntent
        # Account identity migration is admitted only after the current calls
        # drain. The fixture now owns a real Call, rather than a view-only ID.
        await camera.runtime.sip.terminate_call_wait("camera-call",
            intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
        row = phone_config.phone_subentry_by_endpoint_id(camera.entry, 'desk')
        await async_migrate_account_identities(hass, camera.entry,
            account_updates={row.subentry_id: {**row.data, **change, 'username_source': 'user'}})
    else:
        phone_config.update_phone_subentry(hass, camera.entry, 'desk', change)
    await asyncio.wait_for(camera.completed.wait(), 1)
    await hass.async_block_till_done(wait_background_tasks=True)
    for field, value in change.items():
        assert camera.entry.subentries[account_id].data[field] == value
    if "username" in change:
        assert camera.directory.generation == before[0] + 1
        assert camera.directory.snapshot() != before[1]
        assert len(camera.publications) == before[2] + 1
        identities = {row.metadata.get("endpoint_id") for row in camera.directory.snapshot()}
        assert "renamed-desk" in identities and "desk" not in identities
    else:
        assert camera.directory.generation == before[0]
        assert camera.directory.snapshot() == before[1]
        assert len(camera.publications) == before[2]
        if "password" in change:
            camera.refresh.assert_awaited_once_with(hass)


async def test_camera_change_keeps_parent_reconciliations(hass, camera, monkeypatch):
    from custom_components.voip_stack.ha.composition import mailbox as mailbox_observers
    from custom_components.voip_stack.ha.sip import trunk_runtime
    from custom_components.voip_stack.ha.device import phone_services

    participant = establish_browser(camera.runtime.sip, "camera-call")
    trunks = AsyncMock()
    services = AsyncMock()
    mailboxes = AsyncMock()
    monkeypatch.setattr(trunk_runtime, "async_reconcile_trunks", trunks)
    monkeypatch.setattr(phone_services, "async_reconcile_phone_services", services)
    monkeypatch.setattr(mailbox_observers, "async_refresh_mailbox_state", mailboxes)
    hass.config_entries.async_update_entry(
        camera.entry,
        data={
            **camera.entry.data,
            "parking": {"slots": ["701", "702"], "timeout": 120},
            "default_trunk_id": "new-default",
            "phone_services": {},
            "voicemail": {"enabled": False},
        },
    )
    await camera.send(True)
    await hass.async_block_till_done()
    trunks.assert_awaited_with(hass, camera.entry)
    services.assert_awaited_with(hass, camera.entry)
    mailboxes.assert_awaited_with(hass)
    from custom_components.voip_stack.ha.configuration.parking_config import parking_settings

    assert parking_settings(hass)["slots"] == ["701", "702"]
    assert camera.runtime.entry_phone_records["kitchen"].get("send_video", False) is False
    assert camera.intent.await_count == 1 and camera.intent.await_args.args == (hass, "kitchen", True)
    assert camera.intent.await_args.kwargs["target"].participant is participant


async def test_camera_service_keeps_authorization(hass, camera, hass_read_only_user):
    with pytest.raises(Unauthorized):
        await camera.send(True, Context(user_id=hass_read_only_user.id))
    camera.intent.assert_not_awaited()
    camera.refresh.assert_not_awaited()
    assert not camera.registry.require("kitchen").send_video


async def test_camera_preference_keeps_real_pcm_owner_and_packets(
    hass, camera, hass_admin_user, socket_enabled
):
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.core import rtp, sdp
    from .native_pcm_peer_test_inputs import registered_pcm_peer

    lab = SimpleNamespace(hass=hass, calls=camera.runtime.sip, runtime=camera.runtime)
    endpoint, destination = (camera.registry.require(key) for key in ("kitchen", "bedroom"))
    from homeassistant.helpers import entity_registry as er
    switch = er.async_get(hass).async_get_or_create("switch", "voip_stack", "kitchen_camera",
        config_entry=camera.entry, suggested_object_id="kitchen_camera")
    camera.registry.update(endpoint.endpoint_id, entity_ids=(*endpoint.entity_ids, switch.entity_id))
    contact = connect_browser(camera.runtime, endpoint.endpoint_id,
        document_id="camera-preference-document", user_id=hass_admin_user.id)
    tx = sdp.RtpPcmFormat(100, "L16", 48000, 1, 10)
    rx = sdp.RtpPcmFormat(97, "L16", 16000, 1, 10)
    wire = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as remote:
            remote.bind(("127.0.0.1", 0))
            remote.setblocking(False)
            async with registered_pcm_peer(lab, endpoint, destination, contact.document_id,
                    remote, call_id="camera-call", send=tx, receive=rx) as graph:
                browser = graph.document.socket
                frame, sip = graph.source.audio_leg, graph.sip.audio
                lease, attachment, media = frame.document, sip.attachment, graph.sip.driver.leg.accepted_media_receipt
                captured = (sip.transport, sip.stream.rtp_socket, sip.stream.rtcp_socket)

                async def source():
                    for index in range(60):
                        browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                            data=audio_ws.encode_audio_frame(struct.pack("<480h", *([1000 + index] * 480)))))
                        await asyncio.sleep(.01)

                async def receive():
                    while True:
                        packet = rtp.parse_packet(await hass.loop.sock_recv(remote, 2048))
                        assert packet.payload_type == 100 and len(packet.payload) == 960
                        wire.append(packet)

                reader = asyncio.create_task(receive())
                producer = asyncio.create_task(source())
                try:
                    await asyncio.sleep(.15)
                    await camera.send(True, Context(user_id=hass_admin_user.id))
                    assert frame.document is lease and lease.current and lease.owner is graph.document.owner
                    assert graph.receipt.current and sip.attachment is attachment and attachment.current
                    assert captured == (sip.transport, sip.stream.rtp_socket, sip.stream.rtcp_socket)
                    assert graph.sip.driver.leg.accepted_media_receipt is media and media.current
                    assert not graph.document.worker.done() and len(browser.contracts) == 1
                    await producer
                    await asyncio.sleep(.12)
                finally:
                    producer.cancel()
                    reader.cancel()
                    results = await asyncio.gather(producer, reader, return_exceptions=True)
                    for result in results:
                        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                            raise result
    finally:
        camera.runtime.browser_documents.withdraw(contact)
    received = {struct.unpack("!480h", packet.payload)[-1] for packet in wire}
    assert set(range(1000, 1060)) <= received
    assert all((b.sequence - a.sequence) & 65535 == 1 for a, b in zip(wire, wire[1:]))
    assert all((b.timestamp - a.timestamp) & 0xFFFFFFFF == 480 for a, b in zip(wire, wire[1:]))
    camera.refresh.assert_not_awaited()
