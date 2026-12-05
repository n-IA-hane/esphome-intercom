"""Canonical account writes remain atomic while HA projections lag behind."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigSubentry, SOURCE_USER
from pytest_homeassistant.common import MockConfigEntry

from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)

pytestmark = pytest.mark.ha


async def account(lab, identity, username, extension, **settings):
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry, phone_subentry_data
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _async_load_ha_softphone_store

    data = {"endpoint_id": identity, "kind": "sip_account", "name": username.title(),
            "username": username, "extension": extension,
            "password": "fixture-account-password", "enabled": True, **settings}
    sub = ConfigSubentry(subentry_type="phone", title=data["name"],
                         unique_id="phone:" + identity, data={key:value for key,value in data.items() if key!='endpoint_id'})
    lab.hass.config_entries.async_add_subentry(lab.entry, sub)
    lab.runtime.endpoints.register(endpoint_from_subentry(lab.entry, sub))
    await _async_load_ha_softphone_store(lab.hass, lab.entry, endpoint_id=identity,
                                        endpoint_data=phone_subentry_data(sub))
    return sub


async def test_account_preferences_service_persists_and_requires_admin(phone_lab, hass_admin_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized
    from custom_components.voip_stack.ha.composition.native_services import register_native_services as _async_register_services
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device

    lab = phone_lab
    sub = await account(lab, "201", "201", "201")
    device = async_ensure_endpoint_device(lab.hass, lab.entry, lab.runtime.endpoints.require("201"), lab.runtime.endpoints)
    payload = {"device_id": device.id, "send_video": True}
    await _async_register_services(lab.hass)
    assert not lab.hass.services.has_service("voip_stack", "set_ha_softphone_settings")
    user = await lab.hass.auth.async_create_user("Phone user")
    with pytest.raises(Unauthorized):
        await lab.hass.services.async_call(
            "voip_stack", "set_account_settings", payload, blocking=True,
            context=Context(user_id=user.id),
        )
    assert not sub.data.get("send_video")
    await lab.hass.services.async_call(
        "voip_stack", "set_account_settings", payload, blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    assert sub.data["send_video"] is True
    assert sub.data["extension"] == "201"


def isolate_listener_integrations(monkeypatch):
    """Keep this configuration test away from network/provisioning work."""
    from custom_components.voip_stack.ha.composition import config_entry_runtime
    from custom_components.voip_stack.ha.composition import mailbox as mailbox_observers
    from custom_components.voip_stack.ha.device import phone_services
    from custom_components.voip_stack.ha.composition import physical_phone_runtime

    monkeypatch.setattr(config_entry_runtime, "async_refresh_directory", AsyncMock())
    monkeypatch.setattr(mailbox_observers, "async_refresh_mailbox_state", AsyncMock())
    monkeypatch.setattr(phone_services, "async_reconcile_phone_services", AsyncMock())
    monkeypatch.setattr(physical_phone_runtime, "async_reconcile_physical_phone_runtime", AsyncMock())


async def test_camera_action_rejects_ambiguous_calls_before_changing_the_account(phone_lab, hass_admin_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.composition.native_services import register_native_services
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.pbx.call.phases import LegKind

    lab = phone_lab
    row = await account(lab, "desk", "Desk", "301", send_video=False)
    phone = lab.runtime.endpoints.require("desk")
    device = async_ensure_endpoint_device(lab.hass, lab.entry, phone, lab.runtime.endpoints)
    registry = lab.runtime.sip
    sessions = []
    for label in ("original", "consultation"):
        session = registry.upsert(label, state="in_call", owner="ha_softphone",
            endpoint_id=phone.endpoint_id, source_endpoint_id=phone.endpoint_id)
        assert registry.claim_endpoint(label, phone.endpoint_id, role="source")
        registry.observe_leg(label, "document-" + label, kind=LegKind.BROWSER, role="ha_softphone",
            projects_account=True, endpoint_id=phone.endpoint_id, state="in_call")
        leg = session.legs["document-" + label]
        leg.media_client_id = "same-account-browser-" + label
        registry.bind_document_controller(session, leg,
            document_id=leg.media_client_id, user_id=hass_admin_user.id)
        sessions.append(session)
    await register_native_services(lab.hass)
    payload = {"device_id": device.id, "send_video": True}
    context = Context(user_id=hass_admin_user.id)
    with pytest.raises(ServiceValidationError, match="Choose one current call"):
        await lab.hass.services.async_call("voip_stack", "set_account_settings", payload,
            blocking=True, context=context)
    assert row.data["send_video"] is False
    assert all(not session.camera_send_authorizations for session in sessions)
    selected = sessions[1]
    await lab.hass.services.async_call("voip_stack", "set_account_settings", {**payload,
        "call_id": selected.call_id, "expected_generation": selected.generation,
        "media_client_id": "same-account-browser-consultation"}, blocking=True, context=context)
    assert row.data["send_video"] is True
    assert not sessions[0].camera_send_authorizations and "desk" in selected.camera_send_authorizations


def capture_applied_signatures(lab):
    from custom_components.voip_stack.ha.configuration.phone_config import phone_endpoint_id, phone_subentry_data
    from custom_components.voip_stack.ha.composition.config_entry_runtime import (
        entry_phone_signature, entry_runtime_signature,
    )

    lab.runtime.entry_phone_signature = entry_phone_signature(lab.entry)
    lab.runtime.entry_phone_records = {
        phone_endpoint_id(sub): phone_subentry_data(sub) for sub in lab.entry.subentries.values()
        if sub.subentry_type == "phone"
    }
    lab.runtime.entry_runtime_signature = entry_runtime_signature(lab.entry)
    lab.runtime.entry_contacts_signature = ()


@pytest.mark.parametrize("field", ["extension", "ring_group", "conference_group"])
async def test_rejected_text_edit_keeps_saved_runtime_and_client_state(phone_lab, field):
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.text import PhoneEndpointSettingText, _SETTINGS

    lab = phone_lab
    first = await account(lab, "201", "201", "201")
    await account(lab, "202", "202", "202")
    before = deepcopy(dict(first.data))
    projection = deepcopy(lab.runtime.softphones["201"])
    endpoint = lab.runtime.endpoints.require("201")
    entity = PhoneEndpointSettingText(lab.hass, endpoint, lab.runtime.endpoints,
                                      setting=next(item for item in _SETTINGS if item.key == field))
    entity.hass = lab.hass
    with pytest.raises(ValueError):
        await entity.async_set_value("202")
    assert dict(first.data) == before
    assert lab.runtime.endpoints.require("201") == endpoint
    assert lab.runtime.softphones["201"] == projection
    rebuilt = EndpointRegistry()
    for sub in lab.entry.subentries.values():
        rebuilt.register(endpoint_from_subentry(lab.entry, sub))
    assert rebuilt.resolve("201").endpoint_id == "201"
    assert rebuilt.resolve("202").endpoint_id == "202"


@pytest.mark.parametrize("preference", ["auto_answer", "send_video", "dnd"])
async def test_preference_patch_preserves_native_edit_while_listener_waits(phone_lab, monkeypatch, preference):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
    from custom_components.voip_stack.switch import (
        PhoneEndpointAutoAnswerSwitch, PhoneEndpointDndSwitch, PhoneEndpointSendVideoSwitch,
    )

    lab = phone_lab
    sub = await account(lab, "201", "201", "201", send_video=True, dnd=True)
    capture_applied_signatures(lab)
    isolate_listener_integrations(monkeypatch)
    await lab.runtime.trunk_update_lock.acquire()
    listener = None
    try:
        lab.hass.config_entries.async_update_subentry(lab.entry, sub,
            data={**sub.data, "extension": "301", "send_video": False, "dnd": False})
        listener = lab.hass.async_create_task(async_config_entry_updated(lab.hass, lab.entry))
        for _ in range(4):
            await asyncio.sleep(0)
        assert not listener.done()
        assert lab.runtime.softphones["201"]["extension"] == "201"
        kind = {"auto_answer": PhoneEndpointAutoAnswerSwitch,
                "send_video": PhoneEndpointSendVideoSwitch, "dnd": PhoneEndpointDndSwitch}[preference]
        switch = kind(lab.hass, lab.runtime.endpoints.require("201"), lab.runtime.endpoints)
        switch.hass = lab.hass
        await switch.async_turn_on()
        assert sub.data["extension"] == "301"
        assert sub.data["send_video"] is (preference == "send_video")
        assert sub.data["dnd"] is (preference == "dnd")
        assert bool(sub.data.get("auto_answer")) is (preference == "auto_answer")
        assert sub.data["password"] == "fixture-account-password"
    finally:
        lab.runtime.trunk_update_lock.release()
        if listener is not None:
            await listener
    assert lab.runtime.endpoints.require("201").extension == "301"


async def test_competing_account_alias_edits_commit_only_one_candidate(phone_lab):
    from custom_components.voip_stack.ha.configuration.phone_config import phone_endpoint_id
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings

    lab = phone_lab
    first = await account(lab, "201", "201", "201")
    second = await account(lab, "202", "202", "202")
    outcomes = await asyncio.gather(*(
        async_set_account_settings(lab.hass, endpoint_id=identity, extension="301")
        for identity in ("201", "202")), return_exceptions=True)
    assert sum(isinstance(result, ValueError) for result in outcomes) == 1
    assert sorted(sub.data["extension"] for sub in (first, second)).count("301") == 1
    for sub in (first, second):
        assert lab.runtime.endpoints.require(phone_endpoint_id(sub)).extension == sub.data["extension"]


@pytest.mark.parametrize("owner", ["contact", "ring", "queue", "paging", "assist", "esphome", "mailbox"])
async def test_partial_account_edits_share_every_existing_route_namespace(phone_lab, owner):
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint

    lab = phone_lab
    sub = await account(lab, "201", "201", "201")
    target = "301"
    if owner in {"ring", "queue", "paging", "contact"}:
        data = {"name": "Other", "extension": target}
        if owner in {"ring", "queue"}:
            kind, data = "group", {**data, "group_id": "other", "kind": owner}
        elif owner == "paging":
            kind, data = "paging", {**data, "paging_group_id": "other"}
        else:
            kind, data = "contact", {**data, "id": "other"}
        lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
            subentry_type=kind, title="Other", unique_id="other:" + owner, data=data))
    elif owner == "assist":
        lab.hass.config_entries.async_update_entry(lab.entry,
            data={**lab.entry.data, "assist_endpoint_enabled": True, "assist_extension": target})
    elif owner == "esphome":
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="esp:other", kind="esphome",
            name="Other", extension=target))
    else:
        target = "voicemail.201"
    before = deepcopy(dict(sub.data))
    with pytest.raises(ValueError):
        update_phone_subentry(lab.hass, lab.entry, "201", {"extension": target})
    assert dict(sub.data) == before
    assert lab.runtime.endpoints.require("201").extension == "201"


async def test_existing_ring_group_is_reused_as_membership_but_not_as_account_alias(phone_lab):
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry

    lab = phone_lab
    sub = await account(lab, "201", "201", "201")
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(subentry_type="group",
        title="Staff", unique_id="group:staff", data={"group_id": "staff", "kind": "ring", "name": "Staff"}))
    update_phone_subentry(lab.hass, lab.entry, "201", {"ring_group": "Staff"})
    assert sub.data["ring_group"] == "Staff"
    with pytest.raises(ValueError):
        update_phone_subentry(lab.hass, lab.entry, "201", {"username": "staff"})
    assert sub.data["username"] == "201"


async def test_clearing_conference_membership_clears_ring_without_call_events(phone_lab):
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings

    lab = phone_lab
    sub = await account(lab, "201", "201", "201", conference_group="Staff", conference_ring=True)
    events = []
    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(event.data))
    try:
        await async_set_account_settings(lab.hass, endpoint_id="201", conference_group="")
        await lab.hass.async_block_till_done()
    finally:
        unsubscribe()
    assert sub.data["conference_group"] == "" and sub.data["conference_ring"] is False
    assert lab.runtime.endpoints.require("201").conference_ring is False
    assert events == []


async def test_v7_uses_the_softphone_name_once_and_preserves_its_groups(hass):
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_data

    entry = MockConfigEntry(domain="voip_stack", version=6, minor_version=4,
                            data={"initial_phone_created": True})
    entry.add_to_hass(hass)
    data = {"endpoint_id": "default", "kind": "browser", "name": "Casa", "extension": "221",
            "ring_group": "HA Phone Default", "send_video": True}
    sub = ConfigSubentry(subentry_type="phone", title="Casa", unique_id="phone:default", data=data)
    hass.config_entries.async_add_subentry(entry, sub)
    assert await async_migrate_entry(hass, entry)
    assert sub.data["username"] == "Casa"
    assert all(phone_subentry_data(sub)[key] == value for key, value in data.items() if key not in {"kind", "endpoint_id"})
    assert phone_subentry_data(sub)["endpoint_id"] == "Casa"
    saved = deepcopy(dict(sub.data))
    assert await async_migrate_entry(hass, entry)
    assert dict(sub.data) == saved and entry.version == 7


async def test_recreate_waits_for_deleted_accounts_existing_aliases_to_drain(phone_lab):
    from custom_components.voip_stack.ha.configuration.phone_config import (
        async_setup_endpoint_registry, sync_registry_from_entry,
    )
    from .support.ha_frontend import prepare_frontend_dependency

    lab = phone_lab
    old = await account(lab, "alice", "alice", "201")
    lab.runtime.endpoints = async_setup_endpoint_registry(lab.hass, lab.entry)
    lab.runtime.endpoints.claim_call("alice", "existing-call-token")
    lab.hass.config_entries.async_remove_subentry(lab.entry, old.subentry_id)
    sync_registry_from_entry(lab.hass, lab.entry)
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "phone"), context={"source": SOURCE_USER})
    values = {"name": "Alice", "username": "alice", "extension": "201",
              "password": "fixture-new-account-password", "enabled": True}
    rejected = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert rejected["type"] == "form" and rejected["errors"]
    assert not lab.entry.subentries
    assert lab.runtime.endpoints.resolve("alice").active_call_id == "existing-call-token"
    lab.runtime.endpoints.release_call("alice", "existing-call-token")
    await lab.hass.async_block_till_done()
    created = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert created["type"] == "create_entry"
    sync_registry_from_entry(lab.hass, lab.entry)
    current = lab.runtime.endpoints.resolve("alice")
    assert current.endpoint_id == "alice" and not current.active_call_id
    assert next(row for row in lab.entry.subentries.values() if row.subentry_type == "phone").subentry_id != old.subentry_id


@pytest.mark.parametrize("busy", [False, True])
async def test_native_delete_reserves_aliases_before_parent_listener_reconciles(phone_lab, monkeypatch, busy):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
    from custom_components.voip_stack.ha.configuration.phone_config import async_setup_endpoint_registry
    from .support.ha_frontend import prepare_frontend_dependency

    lab = phone_lab
    old = await account(lab, "alice", "alice", "201")
    lab.runtime.endpoints = async_setup_endpoint_registry(lab.hass, lab.entry)
    if busy:
        lab.runtime.endpoints.claim_call("alice", "existing-call-token")
    capture_applied_signatures(lab)
    isolate_listener_integrations(monkeypatch)
    entered = asyncio.Event()
    listeners = []

    async def actual_update(hass, entry):
        listeners.append(asyncio.current_task())
        entered.set()
        await async_config_entry_updated(hass, entry)

    unsubscribe = lab.entry.add_update_listener(actual_update)
    await lab.runtime.trunk_update_lock.acquire()
    try:
        lab.hass.config_entries.async_remove_subentry(lab.entry, old.subentry_id)
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.sleep(0)
        assert not listeners[0].done()
        assert "alice" not in lab.runtime.endpoints.pending_removals
        lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
        prepare_frontend_dependency(lab.hass)
        form = await lab.hass.config_entries.subentries.async_init(
            (lab.entry.entry_id, "phone"), context={"source": SOURCE_USER})
        values = {"name": "Alice", "username": "alice", "extension": "201",
                  "password": "fixture-new-account-password", "enabled": True}
        rejected = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert rejected["type"] == "form" and rejected["errors"]
        assert not lab.entry.subentries
        assert lab.runtime.endpoints.resolve("alice").endpoint_id == "alice"
    finally:
        lab.runtime.trunk_update_lock.release()
        await asyncio.gather(*listeners)
        unsubscribe()
    if busy:
        assert lab.runtime.endpoints.require("alice").active_call_id == "existing-call-token"
        lab.runtime.endpoints.release_call("alice", "existing-call-token")
        await lab.hass.async_block_till_done()
    assert lab.runtime.endpoints.get("alice") is None
    created = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert created["type"] == "create_entry"
    assert len(lab.entry.subentries) == 1


@pytest.mark.parametrize("writer", ["text", "native_flow"])
async def test_alias_handover_waits_for_native_edit_to_reconcile_before_save(phone_lab, monkeypatch, writer):
    from homeassistant.config_entries import SOURCE_RECONFIGURE
    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
    from custom_components.voip_stack.ha.configuration.phone_config import async_setup_endpoint_registry
    from custom_components.voip_stack.text import PhoneEndpointSettingText, _SETTINGS
    from .support.ha_frontend import prepare_frontend_dependency

    lab = phone_lab
    first = await account(lab, "first-account", "first-account", "201", name="First")
    second = await account(lab, "second-account", "second-account", "202", name="Second")
    lab.runtime.endpoints = async_setup_endpoint_registry(lab.hass, lab.entry)
    capture_applied_signatures(lab)
    isolate_listener_integrations(monkeypatch)
    entered = asyncio.Event()
    listeners = []

    async def actual_update(hass, entry):
        listeners.append(asyncio.current_task())
        entered.set()
        await async_config_entry_updated(hass, entry)

    entity = PhoneEndpointSettingText(lab.hass, lab.runtime.endpoints.require("first-account"), lab.runtime.endpoints,
        setting=next(item for item in _SETTINGS if item.key == "extension"))
    entity.hass = lab.hass
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": first.subentry_id})
    values = {"name": "First", "username": "first-account", "extension": "202", "enabled": True}
    unsubscribe = lab.entry.add_update_listener(actual_update)
    await lab.runtime.trunk_update_lock.acquire()
    before = deepcopy(dict(first.data))
    try:
        lab.hass.config_entries.async_update_subentry(lab.entry, second,
            data={**second.data, "extension": "203"})
        await asyncio.wait_for(entered.wait(), 1)
        assert not listeners[0].done()
        assert lab.runtime.endpoints.require("second-account").extension == "202"
        if writer == "text":
            with pytest.raises(ValueError):
                await entity.async_set_value("202")
        else:
            rejected = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
            assert rejected["type"] == "form" and rejected["errors"]
        assert dict(first.data) == before
        assert lab.runtime.endpoints.require("first-account").extension == "201"
    finally:
        lab.runtime.trunk_update_lock.release()
        await asyncio.gather(*listeners)
        unsubscribe()
    assert lab.runtime.endpoints.require("second-account").extension == "203"
    if writer == "text":
        await entity.async_set_value("202")
    else:
        accepted = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert accepted["type"] == "abort"
    assert first.data["extension"] == "202"
    # The candidate's own live identity remains excluded for ordinary edits.
    await entity.async_set_value("204")
    assert first.data["extension"] == "204"
    assert first.data["password"] == "fixture-account-password"


async def test_failed_registry_sync_does_not_mark_phone_configuration_applied(phone_lab, monkeypatch):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated, entry_phone_signature
    from custom_components.voip_stack.ha.configuration.phone_config import async_setup_endpoint_registry, sync_registry_from_entry

    lab = phone_lab
    old = await account(lab, "alice", "alice", "201")
    lab.runtime.endpoints = async_setup_endpoint_registry(lab.hass, lab.entry)
    capture_applied_signatures(lab)
    original_signature = lab.runtime.entry_phone_signature
    original_records = deepcopy(lab.runtime.entry_phone_records)
    lab.runtime.endpoints.claim_call("alice", "existing-call-token")
    lab.hass.config_entries.async_remove_subentry(lab.entry, old.subentry_id)
    sync_registry_from_entry(lab.hass, lab.entry)
    replacement = ConfigSubentry(subentry_type="phone", title="Alice", unique_id="phone:alice",
        data={**old.data, "endpoint_id": "alice"})
    lab.hass.config_entries.async_add_subentry(lab.entry, replacement)
    isolate_listener_integrations(monkeypatch)
    with pytest.raises(ValueError):
        await async_config_entry_updated(lab.hass, lab.entry)
    assert lab.runtime.entry_phone_signature == original_signature
    assert lab.runtime.entry_phone_records == original_records
    lab.runtime.endpoints.release_call("alice", "existing-call-token")
    await lab.hass.async_block_till_done()
    await async_config_entry_updated(lab.hass, lab.entry)
    assert lab.runtime.entry_phone_signature == entry_phone_signature(lab.entry)
    assert lab.runtime.endpoints.resolve("alice").endpoint_id == "alice"


async def test_configured_settings_use_the_canonical_entry_before_projection_bootstrap(phone_lab):
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings

    lab = phone_lab
    sub = _add_phone_subentry(lab.hass, lab.entry, title="Desk", data={"endpoint_id": "desk",
        "kind": "sip_account", "name": "Desk", "username": "desk", "password": "fixture-kept-password"})
    sync_registry_from_entry(lab.hass, lab.entry)
    assert "desk" not in lab.runtime.softphones
    await async_set_account_settings(lab.hass, endpoint_id="desk", auto_answer=True)
    assert sub.data["auto_answer"] is True
    assert sub.data["password"] == "fixture-kept-password"
    assert lab.runtime.softphones["desk"]["auto_answer"] is True


async def test_unconfigured_settings_have_a_service_error_and_create_no_hidden_configuration(phone_lab):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings

    lab = phone_lab
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="retired", name="Retired", kind="sip_account",
                                                username="retired"))
    with pytest.raises(ServiceValidationError, match="configured"):
        await async_set_account_settings(lab.hass, endpoint_id="retired", auto_answer=True)
    assert not lab.entry.subentries
    assert "retired" not in lab.runtime.softphones
