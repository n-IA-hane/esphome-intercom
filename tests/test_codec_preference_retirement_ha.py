"""Remove unpublished codec preferences while retaining native storage owners."""

from copy import deepcopy
from unittest.mock import AsyncMock

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha

RETIRED = {"audio_codecs", "video_codecs", "audio_codecs_inherit", "video_codecs_inherit"}
DEV = {"audio_codecs": [{"codec": "unpublished-invalid", "enabled": True}],
       "video_codecs": [], "audio_codecs_inherit": False, "video_codecs_inherit": True}


def add_row(hass, entry, kind, identity, data):
    row = ConfigSubentry(subentry_type=kind, title=identity, unique_id=f"{kind}:{identity}", data=data)
    hass.config_entries.async_add_subentry(entry, row)
    return row


def stored_entry(hass, *, minor=7):
    from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=minor,
        data=initialize_duration_config({"initial_phone_created": True, **DEV,
            "future_configuration": {"audio_codecs": ["not-a-preference"]}}),
        options={**DEV, "preserved_option": {"nested": [False, 42]}})
    entry.add_to_hass(hass)
    phone = add_row(hass, entry, "phone", "Desk", {
        "kind": "sip_account", "name": "Desk", "username": "Desk",
        "password": "isolated-kept-password", "username_source": "user", **DEV,
        "call_policy": {"ringing_timeout": 0}, "future_phone": {"keep": True},
    })
    trunk = add_row(hass, entry, "trunk", "restricted", {
        **normalized_trunk_config({"trunk_enabled": False, "trunk_options_interval": 30,
            "trunk_audio_codecs": ["PCMU", "G722"], "trunk_video_codecs": [],
            "trunk_username": "line", "trunk_auth_username": "auth",
            "trunk_password": "isolated-trunk-password"}),
        "trunk_id": "restricted", "future_trunk": {"keep": True},
        "trunk_audio_codecs_inherit": True, "trunk_video_codecs_inherit": False,
    })
    other = add_row(hass, entry, "future_kind", "unrelated", {"audio_codecs": ["unrelated-value"]})
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id,
        config_subentry_id=phone.subentry_id, identifiers={("voip_stack", "phone_endpoint:Desk")}, name="Desk")
    entity = er.async_get(hass).async_get_or_create("sensor", "voip_stack", "kept_codec_retirement",
        config_entry=entry, config_subentry_id=phone.subentry_id, device_id=device.id)
    return entry, phone, trunk, other, device, entity


@pytest.mark.parametrize("minor", [6, 7])
async def test_migration_retires_only_dev_preferences_and_preserves_trunk_and_native_owners(hass, minor):
    from custom_components.voip_stack import async_migrate_entry

    entry, phone, trunk, other, device, entity = stored_entry(hass, minor=minor)
    parent = {key: value for key, value in deepcopy(dict(entry.data)).items() if key not in RETIRED}
    phone_data = {key: value for key, value in deepcopy(dict(phone.data)).items() if key not in RETIRED}
    trunk_data = {key: value for key, value in deepcopy(dict(trunk.data)).items()
                  if key not in {"trunk_audio_codecs_inherit", "trunk_video_codecs_inherit"}}
    identities = [(row.subentry_id, row.unique_id, row.title) for row in entry.subentries.values()]
    assert await async_migrate_entry(hass, entry)
    assert not RETIRED.intersection(entry.data)
    assert entry.data == parent
    assert entry.options == {"preserved_option": {"nested": [False, 42]}}
    assert entry.subentries[phone.subentry_id].data == phone_data
    assert entry.subentries[trunk.subentry_id].data == trunk_data
    assert entry.subentries[other.subentry_id].data == {"audio_codecs": ["unrelated-value"]}
    assert [(row.subentry_id, row.unique_id, row.title) for row in entry.subentries.values()] == identities
    assert dr.async_get(hass).async_get(device.id) == device
    assert er.async_get(hass).async_get(entity.entity_id) == entity
    assert (entry.version, entry.minor_version) == (7, 7)
    saved = deepcopy(entry.as_dict())
    assert await async_migrate_entry(hass, entry)
    assert entry.as_dict() == saved


async def test_load_converts_dev_trunk_rows_without_enabling_disabled_codecs(hass):
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config

    entry, _, trunk, _, _, _ = stored_entry(hass)
    data = {**trunk.data, "trunk_audio_codecs": [
        {"codec": "PCMU", "enabled": True}, {"codec": "G723", "enabled": False},
        {"codec": "CN", "enabled": False}],
        "trunk_video_codecs": [{"codec": "JPEG", "enabled": True}, {"codec": "H264", "enabled": False}]}
    hass.config_entries.async_update_subentry(entry, trunk, data=data)
    assert await async_migrate_entry(hass, entry)
    stored = entry.subentries[trunk.subentry_id].data
    assert stored["trunk_audio_codecs"] == ["PCMU"]
    assert stored["trunk_video_codecs"] == ["JPEG"]
    config = trunk_client_config(dict(stored))
    assert config.audio_codecs == ("PCMU",)
    assert config.video_codecs == ("JPEG",)
    assert config.username == "line" and config.auth_username == "auth"
    assert config.password == "isolated-trunk-password"


async def test_setup_cleans_current_dev_fields_before_runtime_initialization(phone_lab, monkeypatch, socket_enabled):
    from custom_components.voip_stack.ha.composition import integration, mailbox
    from custom_components.voip_stack.ha.runtime.entry import integration_services
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

    lab = phone_lab
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, **DEV,
        "phone_services": {"listen_host": "127.0.0.1", "ldap_port": 0}},
        options={**DEV, "preserved_option": "same"}, version=7, minor_version=7)
    phone = add_row(lab.hass, lab.entry, "phone", "Desk", {"kind": "sip_account", "name": "Desk",
        "username": "Desk", "password": "isolated-kept-password", "username_source": "user", **DEV})
    retired = er.async_get(lab.hass).async_get_or_create("switch", "voip_stack",
        "phone_endpoint_Desk_external_call_access", config_entry=lab.entry,
        config_subentry_id=phone.subentry_id)
    for name in ("_async_setup_shared", "_async_apply_assist_intents", "_async_start_sip_trunk", "_initialize_directory"):
        monkeypatch.setattr(integration, name, AsyncMock())
    monkeypatch.setattr(mailbox, "async_setup_mailboxes", AsyncMock())
    monkeypatch.setattr(lab.hass.config_entries, "async_forward_entry_setups", AsyncMock())

    async def start(_hass):
        assert not RETIRED.intersection(lab.entry.data)
        assert not RETIRED.intersection(lab.entry.subentries[phone.subentry_id].data)
        assert lab.entry.options == {"preserved_option": "same"}
        owner = CallRegistry(allow_dark_sessions=True)
        owner.activate()
        integration_services(lab.hass).attach("registrar", lab.registrar)
        lab.entry.runtime_data.sip = owner
        return True

    monkeypatch.setattr(integration, "_async_start_sip_endpoint", start)
    assert await async_setup_component(lab.hass, "http", {})
    assert await integration.async_setup_entry(lab.hass, lab.entry)
    assert er.async_get(lab.hass).async_get(retired.entity_id) is None
    assert lab.entry.subentries[phone.subentry_id].data["password"] == "isolated-kept-password"
