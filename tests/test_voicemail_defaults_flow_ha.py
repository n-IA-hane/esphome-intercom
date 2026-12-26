"""Global transcription defaults through the native Home Assistant reconfigure flow."""

from types import SimpleNamespace

import pytest
from homeassistant.data_entry_flow import InvalidData
from homeassistant.helpers.selector import EntitySelector, LanguageSelector

from custom_components.voip_stack.ha.configuration import voicemail_config
from custom_components.voip_stack.ha.configuration.entry import config_entry

from .support.ha_frontend import prepare_frontend_dependency
from .test_automation_originate_ha import lab as lab
from .test_voicemail_ha import (
    custom_integrations as custom_integrations,
    mailbox_lab as mailbox_lab,
    speech_entity as speech_entity,
)

pytestmark = pytest.mark.ha

ENTITY = "voicemail_stt_entity_id"
LANGUAGE = "voicemail_stt_language"
STEP = "voicemail_transcription"


@pytest.fixture
def entry(mailbox_lab, custom_integrations):
    hass = mailbox_lab.hass
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    return config_entry(hass)


async def open_panel(hass, entry, step=STEP):
    menu = await hass.config_entries.flow.async_init(
        "voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    assert step in menu["menu_options"]
    return await hass.config_entries.flow.async_configure(menu["flow_id"], {"next_step_id": step})


async def test_stt_without_tts_survives_voice_changes_and_can_be_cleared(hass, entry, speech_entity, monkeypatch):
    speech_entity.supported_languages = ["en", "en-US"]
    hass.config_entries.async_update_entry(entry, data={})
    form = await open_panel(hass, entry)
    schema = form["data_schema"]
    assert isinstance(schema.schema[ENTITY], EntitySelector)
    assert isinstance(schema.schema[LANGUAGE], LanguageSelector)
    assert schema.schema[LANGUAGE].config["languages"] == ["en", "en-US"]
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(form["flow_id"], {
            ENTITY: speech_entity.entity_id, LANGUAGE: "ital"})
    assert schema({}) == {}
    configure = hass.config_entries.flow.async_configure
    with pytest.raises(InvalidData):
        await configure(form["flow_id"], {ENTITY: "tts.wrong", LANGUAGE: "en"})
    settings = {ENTITY: speech_entity.entity_id, LANGUAGE: "en-US"}
    result = await configure(form["flow_id"], settings)
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.data) == settings
    assert not speech_entity.received

    monkeypatch.setattr(voicemail_config, "voice_engine", lambda *_: SimpleNamespace(
        available=True, supported_languages=["it"], default_language="it"
    ))
    form = await open_panel(hass, entry, "voicemail")
    language = await configure(form["flow_id"], {"tts_entity_id": "tts.test"})
    result = await configure(language["flow_id"], {"language": "it"})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["voicemail"] == {"tts_entity_id": "tts.test", "language": "it"}
    assert settings.items() <= entry.data.items()

    form = await open_panel(hass, entry)
    schema = form["data_schema"]
    assert {str(k): k.description["suggested_value"] for k in schema.schema if k in settings} == settings
    # Defaults on optional keys would silently restore values removed in the UI.
    assert schema({}) == {}
    current = {**entry.data, "sip_registrar_enabled": True}
    hass.config_entries.async_update_entry(entry, data=current)
    result = await configure(form["flow_id"], {**settings, "voicemail_stt_clear": True})
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.data) == {k: v for k, v in current.items() if k not in settings}


async def test_changing_defaults_preserves_the_voice_and_current_mailbox(hass, entry, speech_entity):
    stored = {**entry.data, ENTITY: "stt.old", LANGUAGE: "it"}
    hass.config_entries.async_update_entry(entry, data=stored)
    account = next(s for s in entry.subentries.values() if s.unique_id == "phone:kitchen")
    data = {**account.data, "voicemail": {"enabled": True, "max_seconds": 30, "transcription_enabled": True}}
    hass.config_entries.async_update_subentry(entry, account, data=data)
    form = await open_panel(hass, entry)
    updated = {ENTITY: speech_entity.entity_id, LANGUAGE: "en"}
    result = await hass.config_entries.flow.async_configure(form["flow_id"], updated)
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.data) == {**stored, **updated}
    assert entry.subentries[account.subentry_id].data == data


async def test_stt_pair_and_provider_are_validated_only_on_change(hass, entry, speech_entity):
    saved = {**entry.data, ENTITY: "stt.offline", LANGUAGE: "it"}
    hass.config_entries.async_update_entry(entry, data=saved)
    form = await open_panel(hass, entry)
    configure = hass.config_entries.flow.async_configure
    for changes, error in [
        ({ENTITY: speech_entity.entity_id}, "voicemail_stt_pair"),
        ({LANGUAGE: "en"}, "voicemail_stt_pair"),
        ({ENTITY: "stt.missing", LANGUAGE: "en"}, "voicemail_stt_unsupported"),
        ({ENTITY: speech_entity.entity_id, LANGUAGE: "it"}, "phone_language_unsupported"),
    ]:
        form = await configure(form["flow_id"], changes)
        assert form["errors"] == {LANGUAGE if error == "phone_language_unsupported" else "base": error}
        assert dict(entry.data) == saved
    speech_entity.supported_sample_rates = []
    form = await configure(form["flow_id"], {ENTITY: speech_entity.entity_id, LANGUAGE: "en"})
    assert form["errors"] == {"base": "voicemail_stt_unsupported"}
    result = await configure(form["flow_id"], {ENTITY: "stt.offline", LANGUAGE: "it"})
    assert result["reason"] == "reconfigure_successful"
    assert dict(entry.data) == saved


@pytest.mark.parametrize("mailbox,blocked", [
    ({"enabled": True, "transcription_enabled": True}, True),
    ({"enabled": True, "transcription_enabled": True, "stt_entity_id": "stt.other", "stt_language": "en"}, False),
    ({"enabled": True, "transcription_enabled": False}, False),
    ({"enabled": False, "transcription_enabled": True}, False),
])
async def test_removing_defaults_checks_current_mailboxes(hass, entry, mailbox, blocked):
    saved = {**entry.data, ENTITY: "stt.offline", LANGUAGE: "it"}
    hass.config_entries.async_update_entry(entry, data=saved)
    form = await open_panel(hass, entry)
    account = next(s for s in entry.subentries.values() if s.unique_id == "phone:kitchen")
    data = {**account.data, "voicemail": {"max_seconds": 30, **mailbox}}
    hass.config_entries.async_update_subentry(entry, account, data=data)
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {})
    if blocked:
        assert result["errors"] == {"base": "voicemail_stt_in_use"}
        assert dict(entry.data) == saved
    else:
        assert result["reason"] == "reconfigure_successful"
        assert ENTITY not in entry.data and LANGUAGE not in entry.data
    assert entry.subentries[account.subentry_id].data == data


async def test_single_speech_provider_suggests_ha_language_without_saving(hass, entry, speech_entity):
    speech_entity.supported_languages = ["af-ZA", "en-US", "it-IT"]
    hass.config.language = "it"
    form = await open_panel(hass, entry)
    schema = form["data_schema"]
    assert {str(k): k.description["suggested_value"] for k in schema.schema} == {
        ENTITY: speech_entity.entity_id, LANGUAGE: "it-IT",
    }
    assert schema.schema[LANGUAGE].config["languages"] == ["af-ZA", "en-US", "it-IT"]
    assert ENTITY not in entry.data and LANGUAGE not in entry.data
    assert not speech_entity.received
