"""Automatic transcription belongs to the target SIP account and its mailbox."""

import asyncio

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
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    form = await account_form(hass)
    fields = {k.schema: v for k, v in settings(form).schema.schema.items()}
    assert isinstance(fields["voicemail_email_enabled"], BooleanSelector)
    assert "voicemail_email_recipient" not in fields
    assert not form["data_schema"]({})["voicemail_email_enabled"]
    result = await submit(hass, form, settings={"voicemail_enabled": True, "voicemail_email_enabled": True})
    assert result["errors"]["voicemail_email_enabled"] == "phone_mail_address"
    assert result["errors"]["settings"] == "phone_mail_address"
    assert not settings(result).options["collapsed"]
    hass.config_entries.subentries.async_abort(form["flow_id"])
    update_phone_subentry(hass, config_entry(hass), "kitchen", {
        "voicemail": {"enabled": True, "email_recipient": recipient.id}})
    registry.async_update_entity(recipient.entity_id, new_entity_id="notify.renamed_sales")
    form = await account_form(hass)
    assert form["data_schema"]({})["voicemail_email_enabled"]
    assert (await submit(hass, form, name="Kitchen phone"))["reason"] == "reconfigure_successful"
    assert mailbox_settings(hass, "kitchen")["email_recipient"] == recipient.id
    form = await account_form(hass)
    await submit(hass, form, settings={"voicemail_enabled": True, "voicemail_email_enabled": False})
    assert "email_recipient" not in mailbox_settings(hass, "kitchen")


async def submit(hass, form, **changes):
    return await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"](changes))


@pytest.mark.parametrize(("language", "expected"), [
    ("it-IT", "Lascia il tuo messaggio dopo il segnale acustico."),
    ("de_DE", "Bitte hinterlassen Sie Ihre Nachricht nach dem Signalton."),
    ("pt-BR", "Deixe sua mensagem após o sinal."),
    ("ar", "يرجى ترك رسالتك بعد سماع النغمة."),
    ("xx", ""),
    (None, ""),
])
async def test_new_account_offers_an_editable_greeting_in_the_mailbox_voice_language(
    mailbox_lab, custom_integrations, language, expected
):
    hass = mailbox_lab.hass
    entry = config_entry(hass)
    voice = {"tts_entity_id": "tts.test", "language": language} if language else {}
    hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": voice})
    form = await account_form(hass, create=True)
    defaults = form["data_schema"]({})
    assert defaults["voicemail_greeting"] == ("speech" if expected else "tone")
    assert defaults["voicemail_greeting_text"] == expected
    assert (await submit(hass, form, name="Study", username="study", extension="202"))["type"] == "create_entry"
    saved = {"enabled": True, "max_seconds": 180}
    if expected:
        saved["greeting_text"] = expected
    assert mailbox_settings(hass, "study") == saved
    # Configuring a voice later must not replace a saved text or a tone-only mailbox.
    hass.config_entries.async_update_entry(entry, data={
        **entry.data, "voicemail": {"tts_entity_id": "tts.other", "language": "en"},
    })
    assert mailbox_settings(hass, "study") == saved
    existing = await account_form(hass)
    assert existing["data_schema"]({})["voicemail_greeting"] == "tone"
    await submit(hass, existing, name="Kitchen phone")
    assert mailbox_settings(hass, "kitchen") == {"enabled": True, "max_seconds": 2}


@pytest.mark.parametrize(("options", "greeting"), [
    ({"voicemail_greeting": "tone"}, {}),
    ({"voicemail_greeting": "speech", "voicemail_greeting_text": "Welcome to the library."},
     {"greeting_text": "Welcome to the library."}),
    ({"voicemail_greeting": "recording", "voicemail_greeting_media": {
        "media_content_type": "audio/wav", "media_content_id": "media-source://media_source/local/hello.wav"}},
     {"greeting_media": "media-source://media_source/local/hello.wav"}),
])
async def test_explicit_greeting_wins_on_a_new_account(mailbox_lab, custom_integrations, options, greeting):
    hass = mailbox_lab.hass
    form = await account_form(hass, create=True)
    assert form["data_schema"]({})["voicemail_greeting_text"] == "Please leave your message after the tone."
    result = await submit(hass, form, name="Study", username="study", extension="202", voicemail_options=options)
    assert result["type"] == "create_entry"
    assert mailbox_settings(hass, "study") == {"enabled": True, "max_seconds": 180, **greeting}


async def test_new_account_checkbox_follows_voicemail_and_inherits_speech(mailbox_lab, speech_entity, custom_integrations):
    hass = mailbox_lab.hass
    global_speech(hass, speech_entity.entity_id, "en")
    form = await account_form(hass, create=True)
    fields = {key.schema: value for key, value in settings(form).schema.schema.items()}
    assert list(fields).index("voicemail_email_enabled") == list(fields).index("voicemail_enabled") + 1
    assert list(fields).index(TRANSCRIBE) == list(fields).index("voicemail_email_enabled") + 1
    assert isinstance(fields[TRANSCRIBE], BooleanSelector)
    defaults = form["data_schema"]({})
    assert defaults["voicemail_enabled"] and defaults[TRANSCRIBE]
    assert not defaults["voicemail_email_enabled"]
    result = await submit(hass, form, name="Study", username="study", extension="202")
    assert result["type"] == "create_entry"
    assert mailbox_settings(hass, "study") == {"enabled": True, "transcription_enabled": True, "max_seconds": 180,
        "greeting_text": "Please leave your message after the tone."}
    assert mailbox_settings(hass, "kitchen") == {"enabled": True, "max_seconds": 2}


async def test_first_deposit_creates_the_account_directory_and_uses_shared_speech(
    mailbox_lab, speech_entity, custom_integrations
):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.core.mailbox_media import media_root
    from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_destinations
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices

    hass = mailbox_lab.hass
    global_speech(hass, speech_entity.entity_id, "en")
    form = await account_form(hass, create=True)
    assert (await submit(hass, form, name="Study", username="study", extension="202"))["type"] == "create_entry"
    assert "study" in mailbox_destinations(config_entry(hass), "{name}")
    archive = await get_archive(hass)
    folder = media_root(archive.root) / "Study"
    assert archive.counts("study") == (0, 0)
    assert not folder.exists() and not (archive.root / "Study").exists()
    writer = await archive.begin("study", account_name="Study", caller="Delivery")
    assert folder.is_dir()
    assert writer.offer(b"\x00\x10\x00\xf0" * 1600, AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    await MailboxServices(hass, archive, {}).received("study", message)
    await asyncio.wait_for(archive._transcriptions[message["id"]], 5)
    assert archive.segment_path(message["id"], "study").parent == folder
    assert archive.message(message["id"], "study")["transcription"]["text"] == "A package arrived"
    assert archive.counts("study") == (1, 0)


@pytest.mark.parametrize("speech", ["none", "unavailable", "unsupported"])
async def test_new_mailbox_works_without_a_usable_speech_default(
    mailbox_lab, speech_entity, custom_integrations, speech
):
    hass = mailbox_lab.hass
    if speech == "unavailable":
        global_speech(hass, "stt.missing", "en")
    elif speech == "unsupported":
        global_speech(hass, speech_entity.entity_id, "xx")
    form = await account_form(hass, create=True)
    defaults = form["data_schema"]({})
    assert defaults["voicemail_enabled"] and not defaults[TRANSCRIBE]
    result = await submit(hass, form, name="Study", username="study", extension="202")
    assert result["type"] == "create_entry"
    assert mailbox_settings(hass, "study") == {"enabled": True, "max_seconds": 180,
        "greeting_text": "Please leave your message after the tone."}
    global_speech(hass, speech_entity.entity_id, "en")
    assert not mailbox_settings(hass, "study").get("transcription_enabled")


@pytest.mark.parametrize("turn_off", ["voicemail_enabled", TRANSCRIBE])
async def test_new_account_can_decline_either_default(mailbox_lab, speech_entity, custom_integrations, turn_off):
    hass = mailbox_lab.hass
    global_speech(hass, speech_entity.entity_id, "en")
    form = await account_form(hass, create=True)
    result = await submit(hass, form, name="Study", username="study", extension="202", settings={turn_off: False})
    assert result["type"] == "create_entry"
    saved = mailbox_settings(hass, "study")
    assert bool(saved.get("enabled")) == (turn_off == TRANSCRIBE)
    assert ("greeting_text" in saved) == (turn_off == TRANSCRIBE)
    assert not saved.get("transcription_enabled")


@pytest.mark.parametrize("reason", ["disabled", "missing", "unknown", "language", "format"])
async def test_transcription_rejects_unusable_new_settings(mailbox_lab, speech_entity, custom_integrations, reason):
    hass = mailbox_lab.hass
    if reason not in {"missing", "disabled"}:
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


async def test_account_greeting_duration_and_private_pin(mailbox_lab, custom_integrations):
    from custom_components.voip_stack.ha.configuration.mailbox_config import verify_pin

    hass = mailbox_lab.hass
    form = await account_form(hass)
    message = "Please leave a message after the tone."
    pin = "047381"
    options = {"voicemail_greeting": "speech", "voicemail_greeting_text": message,
               "voicemail_max_seconds": 42, "voicemail_pin": pin}
    result = await submit(hass, form, voicemail_options=options)
    assert result["type"] == "abort"
    saved = mailbox_settings(hass, "kitchen")
    assert saved["greeting_text"] == message and saved["max_seconds"] == 42
    assert verify_pin(pin, saved["pin_hash"])
    form = await account_form(hass)
    defaults = form["data_schema"]({})
    assert "voicemail_pin" not in defaults and "pin_hash" not in defaults
    assert defaults["voicemail_greeting"] == "speech"
    assert defaults["voicemail_greeting_text"] == message
    assert defaults["voicemail_max_seconds"] == 42
    media = {"media_content_id": "media-source://media_source/local/hello.wav", "media_content_type": "audio/wav"}
    result = await submit(hass, form, voicemail_options={"voicemail_greeting": "recording",
        "voicemail_greeting_media": media})
    assert result["type"] == "abort"
    saved = mailbox_settings(hass, "kitchen")
    assert saved["greeting_media"] == media["media_content_id"] and "greeting_text" not in saved
    assert verify_pin(pin, saved["pin_hash"])
    form = await account_form(hass)
    assert form["data_schema"]({})["voicemail_greeting_media"]["media_content_id"] == media["media_content_id"]
    result = await submit(hass, form, voicemail_options={"voicemail_greeting": "tone", "voicemail_remove_pin": True})
    assert result["type"] == "abort"
    assert mailbox_settings(hass, "kitchen") == {"enabled": True, "max_seconds": 42}


@pytest.mark.parametrize("changes,field,error", [
    ({"voicemail_pin": "1"}, "voicemail_pin", "phone_mail_pin"),
    ({"voicemail_greeting": "speech"}, "voicemail_greeting_text", "phone_mail_text"),
    ({"voicemail_greeting": "speech", "voicemail_greeting_text": "Hello"}, "voicemail_greeting_text", "phone_mail_voice"),
    ({"voicemail_greeting": "recording"}, "voicemail_greeting_media", "phone_mail_recording"),
])
async def test_rejected_greeting_never_returns_or_saves_pin(mailbox_lab, custom_integrations, changes, field, error):
    hass = mailbox_lab.hass
    entry = config_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {}})
    form = await account_form(hass)
    result = await submit(hass, form, voicemail_options={"voicemail_pin": "523641", **changes})
    assert result["errors"][field] == error
    assert result["errors"]["voicemail_options"] == error
    assert "voicemail_pin" not in result["data_schema"]({})
    section = next(value for key, value in result["data_schema"].schema.items() if key.schema == "voicemail_options")
    pin = next(key for key in section.schema.schema if key.schema == "voicemail_pin")
    assert not (pin.description or {}).get("suggested_value")
    assert mailbox_settings(hass, "kitchen") == {"enabled": True, "max_seconds": 2}
