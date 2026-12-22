"""Automatic transcription belongs to the target SIP account and its mailbox."""

import pytest
from homeassistant.helpers.selector import BooleanSelector

from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_settings

from .support.ha_frontend import prepare_frontend_dependency
from .test_voicemail_ha import (
    custom_integrations as custom_integrations,
    lab as lab,
    mailbox_lab as mailbox_lab,
    speech_entity as speech_entity,
)


pytestmark = pytest.mark.ha
TRANSCRIBE = "voicemail_transcription_enabled"


def global_speech(hass, entity_id, language):
    entry = config_entry(hass)
    hass.config_entries.async_update_entry(entry, data={
        **entry.data, "voicemail_stt_entity_id": entity_id, "voicemail_stt_language": language,
    })


async def account_form(hass, *, create=False):
    entry = config_entry(hass)
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    context = {"source": "user"}
    if not create:
        row = phone_subentry_by_endpoint_id(entry, "kitchen")
        context = {"source": "reconfigure", "subentry_id": row.subentry_id}
    form = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"), context=context)
    assert form["step_id"] == "sip_account"
    return form


def settings(form):
    return next(value for key, value in form["data_schema"].schema.items() if key.schema == "settings")


async def test_mailbox_email_recipient_is_opt_in_and_survives_entity_rename(mailbox_lab, custom_integrations):
    from homeassistant.helpers import entity_registry as er

    hass = mailbox_lab.hass
    registry = er.async_get(hass)
    recipient = registry.async_get_or_create("notify", "smtp", "sales-inbox", suggested_object_id="sales_mail")
    other = registry.async_get_or_create("notify", "other", "other-inbox", suggested_object_id="other_mail")
    form = await account_form(hass)
    field = next(value for key, value in settings(form).schema.schema.items()
                 if key.schema == "voicemail_email_recipient")
    choices = {item["value"] for item in field.config["options"]}
    assert choices == {"off", recipient.id} and other.id not in choices
    assert form["data_schema"]({})["voicemail_email_recipient"] == "off"
    result = await submit(hass, form, settings={"voicemail_enabled": True, "voicemail_email_recipient": recipient.id})
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    registry.async_update_entity(recipient.entity_id, new_entity_id="notify.renamed_sales")
    assert mailbox_settings(hass, "kitchen")["email_recipient"] == recipient.id
    form = await account_form(hass)
    assert form["data_schema"]({})["voicemail_email_recipient"] == recipient.id
    await submit(hass, form, settings={"voicemail_enabled": True, "voicemail_email_recipient": "off"})
    assert "email_recipient" not in mailbox_settings(hass, "kitchen")


async def submit(hass, form, **changes):
    return await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"](changes))


async def test_new_account_checkbox_follows_voicemail_and_inherits_speech(mailbox_lab, speech_entity, custom_integrations):
    hass = mailbox_lab.hass
    global_speech(hass, speech_entity.entity_id, "en")
    form = await account_form(hass, create=True)
    fields = {key.schema: value for key, value in settings(form).schema.schema.items()}
    assert list(fields).index(TRANSCRIBE) == list(fields).index("voicemail_enabled") + 1
    assert isinstance(fields[TRANSCRIBE], BooleanSelector)
    assert form["data_schema"]({})[TRANSCRIBE] is False
    result = await submit(hass, form, name="Study", username="study", extension="202",
                          settings={"voicemail_enabled": True, TRANSCRIBE: True})
    assert result["type"] == "create_entry"
    assert mailbox_settings(hass, "study") == {"enabled": True, "transcription_enabled": True, "max_seconds": 180}
    assert mailbox_settings(hass, "kitchen") == {"enabled": True, "max_seconds": 2}


@pytest.mark.parametrize("reason", ["disabled", "missing", "unknown", "language", "format"])
async def test_transcription_rejects_unusable_new_settings(mailbox_lab, speech_entity, custom_integrations, reason):
    hass = mailbox_lab.hass
    if reason != "missing":
        global_speech(hass, "stt.unknown" if reason == "unknown" else speech_entity.entity_id,
                      "xx" if reason == "language" else "en")
    if reason == "format":
        speech_entity.supported_sample_rates = []
    form = await account_form(hass, create=True)
    result = await submit(hass, form, name="Study", username="study", extension="202",
                          settings={"voicemail_enabled": reason != "disabled", TRANSCRIBE: True})
    expected = "phone_transcription_requires_voicemail" if reason == "disabled" else "phone_transcription_unavailable"
    assert result["type"] == "form"
    assert result["errors"][TRANSCRIBE] == expected
    assert result["errors"]["settings"] == expected
    assert not settings(result).options["collapsed"]
    assert not any(row.title == "Study" for row in config_entry(hass).subentries.values())


async def test_account_transcription_retains_action_override_and_allows_offline_edits(
    mailbox_lab, speech_entity, custom_integrations
):
    hass = mailbox_lab.hass
    await hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "mailbox-device", "transcription_enabled": True,
        "stt_entity_id": speech_entity.entity_id, "stt_language": "en",
    }, blocking=True)
    saved = mailbox_settings(hass, "kitchen")
    global_speech(hass, "stt.missing", "xx")
    speech_entity.supported_languages = []
    form = await account_form(hass)
    assert form["data_schema"]({})[TRANSCRIBE] is True
    assert (await submit(hass, form, name="Kitchen phone"))["type"] == "abort"
    assert mailbox_settings(hass, "kitchen") == saved

    form = await account_form(hass)
    assert (await submit(hass, form, settings={TRANSCRIBE: False}))["type"] == "abort"
    assert mailbox_settings(hass, "kitchen") == {**saved, "transcription_enabled": False}
    form = await account_form(hass)
    result = await submit(hass, form, settings={TRANSCRIBE: True})
    assert result["errors"][TRANSCRIBE] == "phone_transcription_unavailable"
    speech_entity.supported_languages = ["en"]
    assert (await submit(hass, result, settings={TRANSCRIBE: True}))["type"] == "abort"
    assert mailbox_settings(hass, "kitchen") == saved


async def test_disabling_mailbox_with_transcription_checked_still_removes_it(
    mailbox_lab, speech_entity, custom_integrations
):
    hass = mailbox_lab.hass
    global_speech(hass, speech_entity.entity_id, "en")
    form = await account_form(hass)
    assert (await submit(hass, form, settings={TRANSCRIBE: True}))["type"] == "abort"
    assert mailbox_settings(hass, "kitchen") == {"enabled": True, "transcription_enabled": True, "max_seconds": 2}
    global_speech(hass, "stt.missing", "xx")
    form = await account_form(hass)
    assert form["data_schema"]({})[TRANSCRIBE] is True
    assert (await submit(hass, form, settings={"voicemail_enabled": False}))["type"] == "abort"
    assert mailbox_settings(hass, "kitchen") == {}


async def test_account_rejects_partial_action_override_without_mixing_defaults(
    mailbox_lab, speech_entity, custom_integrations
):
    hass = mailbox_lab.hass
    global_speech(hass, speech_entity.entity_id, "en")
    await hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "mailbox-device", "stt_language": "en",
    }, blocking=True)
    before = mailbox_settings(hass, "kitchen")
    form = await account_form(hass)
    result = await submit(hass, form, settings={TRANSCRIBE: True})
    assert result["errors"][TRANSCRIBE] == "phone_transcription_unavailable"
    assert mailbox_settings(hass, "kitchen") == before
