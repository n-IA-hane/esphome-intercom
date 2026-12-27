"""Application handoff and mailbox persistence through real SIP/RTP calls."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests import media_negotiation_inputs as media_inputs

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

from .support.sip_policy import configured_registrar_policy

import asyncio
import re
import struct
import wave
from pathlib import Path

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context, callback
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers import config_validation as cv

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_RECEIVED
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT


from .test_automation_originate_ha import PHONE_PASSWORD, lab as lab, simple_sequence, tts_fixture, dial
from .test_browser_phone_policy_ha import browser_lab as browser_lab, originate
from .test_trunk_calls_ha import trunks as trunks, sip_test_account
from .test_queue_call_ha import queue_lab as queue_lab

from .support.ha_frontend import prepare_frontend_dependency


pytestmark = pytest.mark.ha


@pytest.fixture(autouse=True)
def configured_tts_provider(monkeypatch):
    """The suite's injected TTS stream represents its configured test provider."""
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.configuration import voicemail_config
    monkeypatch.setattr(voicemail_config, "voice_engine", lambda _hass, identity:
                        SimpleNamespace(available=True) if identity == "tts.test" else None)


@pytest.fixture
async def speech_entity(mailbox_lab):
    import logging
    from homeassistant.components import stt
    from homeassistant.helpers.entity_component import EntityComponent

    class Speech(stt.SpeechToTextEntity):
        _attr_name = "Mailbox STT"
        _attr_should_poll = False
        supported_languages = ["en"]
        supported_formats = [stt.AudioFormats.WAV]
        supported_codecs = [stt.AudioCodecs.PCM]
        supported_bit_rates = [stt.AudioBitRates.BITRATE_16]
        supported_sample_rates = [stt.AudioSampleRates.SAMPLERATE_16000]
        supported_channels = [stt.AudioChannels.CHANNEL_MONO]

        def __init__(self):
            self.received = []
            self.wait = False
            self.fail = False
            self.started = asyncio.Event()
            self.stopped = asyncio.Event()

        async def async_process_audio_stream(self, metadata, stream):
            pcm = bytearray()
            try:
                async for chunk in stream:
                    self.started.set()
                    pcm.extend(chunk)
                    if self.wait:
                        await asyncio.Event().wait()
                self.received.append((metadata, bytes(pcm)))
                return stt.SpeechResult("A package arrived", stt.SpeechResultState.ERROR if self.fail else stt.SpeechResultState.SUCCESS)
            finally:
                self.stopped.set()

    hass = mailbox_lab.hass
    component = EntityComponent(logging.getLogger(__name__), "stt", hass)
    hass.data[stt.DATA_COMPONENT] = component
    engine = Speech()
    await component.async_add_entities([engine])
    yield engine
    await component.async_remove_entity(engine.entity_id)


async def test_transcription_uses_native_stt_and_preserves_message(mailbox_lab, speech_entity):
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen", caller="Delivery")
    pcm = struct.pack("<640h", *range(640))
    assert writer.offer(pcm, AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    result = await lab.hass.services.async_call("voip_stack", "transcribe_voicemail", {
        "mailbox": "mailbox-device", "message_id": message["id"],
        "stt_entity_id": speech_entity.entity_id, "language": "en",
    }, blocking=True, return_response=True)
    assert result == {"text": "A package arrived", "language": "en", "mailbox_id": "kitchen",
                      "message_id": message["id"], "caller": "Delivery"}
    assert speech_entity.received[0][1] == pcm
    assert speech_entity.received[0][0].sample_rate == 16000
    assert archive.counts("kitchen") == (1, 0)
    assert archive.message(message["id"], "kitchen") == message


@pytest.mark.parametrize("enabled", [False, True])
async def test_received_voicemail_automatically_transcribed_only_when_enabled(mailbox_lab, speech_entity, enabled):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices

    lab = mailbox_lab
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "mailbox-device", "transcription_enabled": enabled,
        "stt_entity_id": speech_entity.entity_id, "stt_language": "en",
    }, blocking=True)
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen", caller="Delivery")
    pcm = struct.pack("<640h", *range(640))
    assert writer.offer(pcm, AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    provider = MailboxServices(lab.hass, archive, {})
    await provider.received("kitchen", message)
    if enabled:
        job = archive._transcriptions[message["id"]]
        await asyncio.wait_for(job, 5)
        assert speech_entity.received[0][1] == pcm
        stored = archive.message(message["id"], "kitchen")
        assert stored["transcription"] == {
            "status": "complete", "language": "en", "text": "A package arrived"}
    else:
        assert not archive._transcriptions
        assert not speech_entity.received
        assert archive.message(message["id"], "kitchen") == message
    assert archive.counts("kitchen") == (1, 0)


def test_partial_message_duration_includes_gaps_and_uses_each_sample_rate():
    from custom_components.voip_stack.ha.media.mailbox import message_duration

    assert message_duration({"segments": []}) == 0
    assert message_duration({"status":"partial", "segments":[
        {"start": 0.0, "frames": 8000, "sample_rate": 8000},
        {"start": 2.0, "frames": 4000, "sample_rate": 16000},
    ]}) == 2.25


@pytest.mark.parametrize("speech,language,heading", [
    ("disabled", "en", "New voicemail from"), ("success", "it", "Nuovo messaggio da"),
    ("failure", "fr", "Nouveau message vocal de"),
])
async def test_one_smtp_delivery_uses_existing_audio_and_saved_transcript(
    mailbox_lab, speech_entity, speech, language, heading, monkeypatch
):
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id

    lab = mailbox_lab
    hass = lab.hass
    monkeypatch.setattr(hass.config, "language", language)
    smtp = er.async_get(hass).async_get_or_create("notify", "smtp", "test-inbox", suggested_object_id="test_inbox")
    entry = config_entry(hass)
    phone = phone_subentry_by_endpoint_id(entry, "kitchen")
    speech_entity.fail = speech == "failure"
    settings = {**phone.data["voicemail"], "email_recipient": smtp.id,
                "transcription_enabled": speech != "disabled",
                "stt_entity_id": speech_entity.entity_id, "stt_language": "en"}
    hass.config_entries.async_update_subentry(entry, phone, data={**phone.data, "voicemail": settings})
    delivered = []

    async def accept(call):
        delivered.append(call.data)

    hass.services.async_register("smtp", "send_message", accept)
    archive = await get_archive(hass)
    writer = await archive.begin("kitchen", caller="Pat", caller_name="Pat",
                                 caller_number="+393331234567", caller_origin="trunk")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    provider = MailboxServices(hass, archive, {})
    await provider.received("kitchen", message)
    await asyncio.wait_for(archive._deliveries[message["id"]], 5)
    await provider.received("kitchen", message)
    selection = {"mailbox": "mailbox-device", "message_id": message["id"]}
    basic = await hass.services.async_call("voip_stack", "get_voicemail", selection, blocking=True, return_response=True)
    assert "text" not in basic and "caller_number" not in basic
    rich = await hass.services.async_call("voip_stack", "get_voicemail", {
        **selection, "include_transcription": True, "include_details": True,
    }, blocking=True, return_response=True)
    assert rich["caller_name"] == "Pat" and rich["caller_number"] == "+393331234567"
    assert rich["caller_origin"] == "trunk" and rich["duration"] > 0
    assert rich["transcription_status"] == {"disabled": "unavailable", "success": "complete", "failure": "failed"}[speech]
    assert rich["text"] == ("A package arrived" if speech == "success" else "")
    assert len(speech_entity.received) == (0 if speech == "disabled" else 1)
    mail, = delivered
    assert mail["entity_id"] == smtp.entity_id and mail["title"] == f"{heading} Pat"
    if speech == "failure":
        assert "Transcription indisponible" in mail["message"]
    assert "+393331234567" in mail["message"]
    assert ("A package arrived" in mail["message"]) == (speech == "success")
    assert mail["attachments"][0]["media_source"]["media_content_id"] == basic["media_source_id"]
    assert archive.counts("kitchen") == (1, 0)
    if job := archive._transcriptions.get(message["id"]):
        await asyncio.wait_for(job, 5)
    assert len(speech_entity.received) == (0 if speech == "disabled" else 1)


async def test_two_department_mailboxes_without_registered_phones_remain_independent(mailbox_lab):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.media.mailbox import resolve_mailbox_route
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.pbx.plan.routing import RouteAction
    from custom_components.voip_stack.pbx.plan.directory import MailboxMode

    lab = mailbox_lab
    hass = lab.hass
    archive = await get_archive(hass)
    for extension, name in (("3000", "office"), ("3001", "sales")):
        hass.config_entries.async_add_subentry(config_entry(hass), ConfigSubentry(
            subentry_type="phone", title=name, unique_id="phone:" + name,
            data={"name": name, "kind": "sip_account", "username": name,
                  "extension": extension, "voicemail": {"enabled": True, "max_seconds": 30}},
        ))
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=name, name=name, username=name,
            kind=EndpointKind.SIP_ACCOUNT, device_id="device-" + name, extension=extension, availability="offline"))
        assert not _integration_services(hass).get("registrar").registered_contacts(name)
        for direct in ("voicemail." + name, "voicemail+" + name, "voicemail+" + extension, "*60" + extension):
            decision = resolve_mailbox_route(hass, direct, [])
            assert decision.action == RouteAction.VOICEMAIL
            assert decision.entry.mailbox.mode == MailboxMode.DEPOSIT
            assert decision.entry.mailbox.endpoint_id == name
        assert not lab.runtime.endpoints.get(name).policy.requires_ha_routing
        writer = await archive.begin(name, caller="Pat", caller_name="Pat", caller_number="+393331234567")
        assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
        await writer.finish()
        assert archive.counts(name) == (1, 0)
    office, = archive.list("office")
    assert office["id"] != archive.list("sales")[0]["id"]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("voip_stack", "get_voicemail", {
            "mailbox": "device-sales", "message_id": office["id"], "include_transcription": True,
        }, blocking=True, return_response=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("address", ["voicemail.kitchen", "voicemail+3000", "*603000"])
async def test_empty_queue_deposits_audio_without_a_registered_department_handset(queue_lab, mailbox_lab, address):
    from dataclasses import replace
    from custom_components.voip_stack.core import rtp
    from .test_queue_call_ha import dial_queue
    from .test_sip_capabilities_ha import wait_until

    lab = queue_lab
    assert mailbox_lab.hass is lab.hass
    lab.runtime.endpoints.update("kitchen", extension="3000", availability="offline")
    assert not _integration_services(lab.hass).get("registrar").registered_contacts("kitchen")
    manager = lab.manager
    manager.policies[lab.identity] = replace(manager.policy(lab.identity), no_agent_wait=0.1, fallback_no_agents=address)
    for member in ("bedroom0", "bedroom1"):
        manager.set_agent_state(lab.identity, member, "logged_out")
    saved = asyncio.Queue()
    recording = asyncio.Event()

    @callback
    def started(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def deposited(event):
        saved.put_nowait(event.data)

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, started)
    remove = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, deposited)
    try:
        client, audio = await dial_queue(lab)
        await asyncio.wait_for(recording.wait(), 4)
        assert not lab.manager.waiting and not lab.manager.reservations
        assert not any(phone.invites for phone in lab.phones)
        dialog = client.dialog
        fmt = dialog.send_format
        samples = fmt.audio_format.nominal_frame_bytes // 2
        for i in range(16):
            payload = struct.pack(f"!{samples}h", *([1540] * samples))
            packet = rtp.RtpPacket(fmt.payload_type, i, i * fmt.rtp_timestamp_step, 955, payload)
            audio.sendto(rtp.build_packet(packet), (dialog.remote_rtp_host, dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)
        await client.terminate()
        notice = await asyncio.wait_for(saved.get(), 4)
        assert notice["mailbox_id"] == "kitchen"
        archive = await get_archive(lab.hass)
        with wave.open(str(archive.segment_path(notice["message_id"], "kitchen")), "rb") as wav:
            assert struct.pack("<160h", *([1540] * 160)) in wav.readframes(wav.getnframes())
        await wait_until(lambda: not lab.calls.sessions)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        unsubscribe()
        remove()


async def test_transcription_defaults_only_apply_to_opted_in_mailboxes(mailbox_lab, speech_entity):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.configuration.mailbox_config import effective_transcription, mailbox_settings
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices

    lab = mailbox_lab
    entry = config_entry(lab.hass)

    def defaults(entity):
        lab.hass.config_entries.async_update_entry(entry, data={
            **entry.data, "voicemail_stt_entity_id": entity, "voicemail_stt_language": "en",
        })

    async def configure(**fields):
        await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
            "device_id": "mailbox-device", **fields,
        }, blocking=True)

    defaults(speech_entity.entity_id)
    archive = await get_archive(lab.hass)
    provider = MailboxServices(lab.hass, archive, {})
    pcm = struct.pack("<640h", *range(640))

    async def receive():
        writer = await archive.begin("kitchen", caller="Delivery")
        assert writer.offer(pcm, AudioFormat(16000, frame_ms=20))
        message = await writer.finish()
        await provider.received("kitchen", message)
        return message["id"]

    first = await receive()
    assert not archive._transcriptions
    await configure(transcription_enabled=True)
    saved = mailbox_settings(lab.hass, "kitchen")
    assert not {"stt_entity_id", "stt_language"} & saved.keys()
    second = await receive()
    await asyncio.wait_for(archive._transcriptions[second], 5)
    assert archive.message(second, "kitchen")["transcription"]["text"] == "A package arrived"
    assert "transcription" not in archive.message(first, "kitchen")
    defaults("stt.other")
    assert effective_transcription(lab.hass, saved) == ("stt.other", "en")
    assert effective_transcription(lab.hass, {"stt_language": "en"}) is None
    assert effective_transcription(lab.hass, {"stt_entity_id": "stt.gone"}) is None
    await configure(stt_entity_id=speech_entity.entity_id, stt_language="en")
    third = await receive()
    await asyncio.wait_for(archive._transcriptions[third], 5)
    assert archive.message(third, "kitchen")["transcription"]["status"] == "complete"
    await configure(transcription_enabled=False)
    fourth = await receive()
    assert fourth not in archive._transcriptions
    assert len(speech_entity.received) == 2
    assert archive.counts("kitchen") == (4, 0)
    assert archive.message(second, "kitchen")["transcription"]["text"] == "A package arrived"


async def test_message_reference_uses_existing_ha_media_file(mailbox_lab, tmp_path):
    from homeassistant.components import media_source
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    assert await async_setup_component(lab.hass, "media_source", {"media_source": {}})
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen", caller="Delivery")
    pcm = struct.pack("<640h", *range(640))
    assert writer.offer(pcm, AudioFormat(16000, frame_ms=20), offset=0)
    message = await writer.finish()
    result = await lab.hass.services.async_call("voip_stack", "get_voicemail", {
        "mailbox": "mailbox-device", "message_id": message["id"],
    }, blocking=True, return_response=True)
    resolved = await media_source.async_resolve_media(lab.hass, result["media_source_id"], None)
    assert resolved.path == Path(result["file_path"])
    assert resolved.path == archive.segment_path(message["id"], "kitchen")
    assert resolved.mime_type.startswith("audio/")
    with wave.open(result["file_path"], "rb") as audio:
        assert audio.readframes(audio.getnframes()) == pcm
    assert archive.counts("kitchen") == (1, 0)
    assert archive.message(message["id"], "kitchen") == message
    assert list(archive.root.glob("*.wav")) == [resolved.path]
    await archive.delete(message["id"], "kitchen")
    assert not resolved.path.exists()


async def test_message_metadata_selection_reaches_older_pages(mailbox_lab, hass_admin_user):
    from inspect import unwrap
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.web.mailbox_api import websocket_list
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    lab.runtime.endpoints.update("kitchen", entity_ids=frozenset({"sensor.kitchen"}))
    archive = await get_archive(lab.hass)
    identities = []
    for _ in range(3):
        writer = await archive.begin("kitchen")
        assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
        identities.append((await writer.finish())["id"])
    results, errors = [], []
    connection = SimpleNamespace(user=hass_admin_user,
                                 send_result=lambda _id, data: results.append(data),
                                 send_error=lambda *args: errors.append(args))
    request = {"id": 1, "endpoint_id": "kitchen", "offset": 0, "limit": 1}
    await unwrap(websocket_list)(lab.hass, connection, request)
    assert results[-1]["messages"][0]["id"] == identities[-1]
    await unwrap(websocket_list)(lab.hass, connection, {**request, "message_id": identities[0]})
    assert results[-1]["messages"][0]["id"] == identities[0]
    assert not errors


@pytest.mark.parametrize("failure", ["language", "provider", "timeout", "cancel"])
async def test_transcription_errors_leave_mailbox_reusable(mailbox_lab, speech_entity, failure):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    data = {"mailbox": "mailbox-device", "message_id": message["id"],
            "stt_entity_id": speech_entity.entity_id, "language": "xx" if failure == "language" else "en", "timeout": 1}
    speech_entity.fail = failure == "provider"
    speech_entity.wait = failure in {"timeout", "cancel"}
    task = asyncio.create_task(lab.hass.services.async_call("voip_stack", "transcribe_voicemail", data,
                                                         blocking=True, return_response=True))
    if failure == "cancel":
        await asyncio.wait_for(speech_entity.started.wait(), 2)
        task.cancel()
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else ServiceValidationError):
        await task
    assert archive.counts("kitchen") == (1, 0)
    assert not archive._active and not archive._reserved
    speech_entity.wait = speech_entity.fail = False
    result = await lab.hass.services.async_call("voip_stack", "transcribe_voicemail", {**data, "language": "en"},
                                              blocking=True, return_response=True)
    assert result["message_id"] == message["id"] and result["text"] == "A package arrived"


async def test_voicemail_trigger_binds_concurrent_messages_without_call_state(mailbox_lab, speech_entity):
    from homeassistant.helpers.trigger import TriggerConfig
    from custom_components.voip_stack.trigger import VoicemailReceivedTrigger
    from custom_components.voip_stack.ha.media.mailbox_actions import current_message
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    messages = []
    for caller in ("First", "Second"):
        writer = await archive.begin("kitchen", caller=caller)
        assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
        messages.append(await writer.finish())
    release = asyncio.Event()
    tasks = []

    async def transcribe():
        await release.wait()
        return await lab.hass.services.async_call("voip_stack", "transcribe_voicemail", {
            "stt_entity_id": speech_entity.entity_id, "language": "en",
        }, blocking=True, return_response=True)

    def runner(payload, description, context):
        tasks.append(asyncio.create_task(transcribe()))
        return tasks[-1]

    subject = VoicemailReceivedTrigger(lab.hass, TriggerConfig("voip_stack.voicemail_received", options={"mailbox": "mailbox-device"}))
    detach = await subject.async_attach_runner(runner)
    try:
        for message in messages:
            lab.hass.bus.async_fire(EVENT_VOICEMAIL_RECEIVED, {"mailbox_id": "kitchen", "message_id": message["id"]})
        await lab.hass.async_block_till_done()
        assert len(tasks) == 2
        release.set()
        results = await asyncio.gather(*tasks)
        assert {item["message_id"] for item in results} == {item["id"] for item in messages}
        assert current_message.get() is None
        assert not lab.calls.sessions
    finally:
        release.set()
        detach()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def custom_integrations(enable_custom_integrations):
    import custom_components
    previous = custom_components.__path__
    custom_components.__path__ = [*previous, str(Path(__file__).parents[1] / "custom_components")]
    yield
    custom_components.__path__ = previous


@pytest.fixture
def mailbox_lab(lab, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.configuration import voicemail_config
    from custom_components.voip_stack.ha.media.mailbox import async_remove_mailbox

    lab.runtime.remove_mailbox = lambda identity: async_remove_mailbox(lab.hass, identity)
    monkeypatch.setattr(voicemail_config, "voice_engine", lambda *_: SimpleNamespace(available=True))
    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
        data={"endpoint_id": "kitchen", "name": "Kitchen", "kind": "sip_account",
              "username": "kitchen", "username_source": "user", "password": PHONE_PASSWORD,
              "voicemail": {"enabled": True, "max_seconds": 2}},
    ))
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="kitchen", name="Kitchen", username="kitchen", kind=EndpointKind.SIP_ACCOUNT,
                                               device_id="mailbox-device", availability="available"))
    return lab


@pytest.mark.parametrize("termination", ["remote", "limit", "removed", "remote_then_removed", "finalize_then_removed", "unlimited_remote"])
async def test_tts_then_voicemail_reuses_media_and_saves_received_pcm(mailbox_lab, monkeypatch, termination):
    lab = mailbox_lab
    if termination == "unlimited_remote":
        from custom_components.voip_stack.ha.media.mailbox import mailbox_settings
        await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
            "device_id": "mailbox-device", "max_seconds": 0}, blocking=True)
        assert mailbox_settings(lab.hass, "kitchen")["max_seconds"] == 0
    stream = tts_fixture(monkeypatch, lab)
    recording, saved = asyncio.Event(), asyncio.Event()
    saved_events = []

    @callback
    def state(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def message(event):
        saved_events.append(dict(event.data))
        saved.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, state)
    unsubscribe_saved = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, message)
    actions = simple_sequence()
    actions[-1] = {"action": "voip_stack.send_to_voicemail", "data": {"mailbox": "mailbox-device"}}
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions)), "Voicemail", "automation")
    try:
        await script.async_run(context=Context())
        await asyncio.wait_for(recording.wait(), 3)
        assert len(lab.phones[0].invites) == 1 and len(stream.calls) == 1
        call_id = lab.phones[0].invites[0].header("Call-ID")
        session = lab.calls.get_session(call_id)
        voicemail = lab.calls.resource_for(call_id, "voicemail")
        assert session.live and session.owner == "voicemail"
        assert voicemail.media is lab.calls.resource_for(call_id, "relay")
        assert lab.calls.resource_for(call_id, "automation") is None
        received = asyncio.Event()
        chunks = []
        def observe(pcm, _format):
            chunks.append(pcm)
            if len(chunks) == 6:
                received.set()
        detach = voicemail.media.decoder.add_pcm_observer(observe)
        try:
            port = int(re.search(rb"m=audio (\d+)", lab.phones[0].invites[0].body)[1])
            for index in range(6):
                packet = rtp.build_packet(rtp.RtpPacket(lab.phones[0].payload_type, index, index * 320,
                                                       9876, struct.pack("!320h", *([2300] * 320))))
                await lab.hass.loop.sock_sendto(lab.phones[0].rtp_socket, packet, ("127.0.0.1", port))
            await asyncio.wait_for(received.wait(), 2)
        finally:
            detach()
        if termination in {"remote", "unlimited_remote"}:
            if termination == "unlimited_remote":
                assert voicemail.policy.settings.max_seconds == 0
                assert session.live and not saved.is_set()
            lab.phones[0].remote_hangup()
        if termination in {"removed", "remote_then_removed", "finalize_then_removed"}:
            from custom_components.voip_stack.ha.media.mailbox import async_remove_mailbox

            if termination == "remote_then_removed":
                archive = await get_archive(lab.hass)
                written, release = asyncio.Event(), asyncio.Event()
                original_io = archive.run_io

                async def blocked_finish(function, *args):
                    result = await original_io(function, *args)
                    if function.__name__ == "finish":
                        written.set()
                        await release.wait()
                    return result

                archive.run_io = blocked_finish
                lab.phones[0].remote_hangup()
                await asyncio.wait_for(written.wait(), 2)
                assert not session.live
                removal = asyncio.create_task(async_remove_mailbox(lab.hass, "kitchen"))
                try:
                    await asyncio.sleep(0)  # Start removal while finalization is held.
                finally:
                    release.set()
                await asyncio.wait_for(removal, 2)
            elif termination == "finalize_then_removed":
                writer = voicemail.policy.writer
                finalized, release = asyncio.Event(), asyncio.Event()
                original_finish = writer.finish

                async def blocked_result():
                    result = await original_finish()
                    finalized.set()
                    await release.wait()
                    return result

                monkeypatch.setattr(writer, "finish", blocked_result)
                lab.phones[0].remote_hangup()
                await asyncio.wait_for(finalized.wait(), 2)
                removal = asyncio.create_task(async_remove_mailbox(lab.hass, "kitchen"))
                try:
                    await asyncio.sleep(0)
                finally:
                    release.set()
                await asyncio.wait_for(removal, 2)
            else:
                await async_remove_mailbox(lab.hass, "kitchen")
            await lab.hass.async_block_till_done()
            assert not (await session.terminate(session.termination_intent)).errors
            archive = await get_archive(lab.hass)
            assert not lab.calls.sessions and not saved_events
            assert not archive.list("kitchen")
            assert not archive._active and archive._reserved == 0
            assert not tuple(archive.root.glob("*.wav"))
            await archive.load()
            assert not archive.list("kitchen")
            return
        await asyncio.wait_for(saved.wait(), 4)
        barrier = lab.calls.request_termination(call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions and len(saved_events) == 1
        archive = await get_archive(lab.hass)
        entry = archive.list("kitchen")[0]
        assert entry["caller"] == "bedroom0"
        assert archive.counts("kitchen") == (1, 0)
        with wave.open(str(archive.segment_path(entry["id"], "kitchen")), "rb") as wav:
            assert wav.getframerate() == 16000
            assert wav.readframes(wav.getnframes()) == struct.pack("<1920h", *([2300] * 1920))
        assert not archive._active and archive._reserved == 0
        from custom_components.voip_stack.core.media_archive import MediaArchive
        restored = MediaArchive(archive.root, archive.run_io)
        await restored.load()
        assert restored.message(entry["id"], "kitchen") == entry
    finally:
        unsubscribe()
        unsubscribe_saved()
        await script.async_stop()


async def test_reinvite_during_voicemail_keeps_recording_at_each_native_rate(mailbox_lab, monkeypatch, caplog):
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from .test_automation_originate_ha import assert_call_resources_released

    lab = mailbox_lab
    ready, saved = asyncio.Event(), asyncio.Event()

    @callback
    def state(event):
        if event.data.get("event_type") == "voicemail_recording":
            ready.set()

    @callback
    def message(_event):
        saved.set()

    unsub = lab.hass.bus.async_listen(CALL_EVENT, state)
    unsub_saved = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, message)
    ctx = Context()
    try:
        result = await dial(lab, ctx)
        await lab.hass.services.async_call("voip_stack", "send_to_voicemail", {"mailbox": "mailbox-device"},
                                           blocking=True, context=ctx)
        await asyncio.wait_for(ready.wait(), 2)
        voicemail = lab.calls.resource_for(result["call_id"], "voicemail")
        media = voicemail.media
        initial_revision = media.source_revision
        first, second = asyncio.Event(), asyncio.Event()
        def observe(_pcm, fmt):
            (first if fmt.sample_rate == 16000 else second).set()
        detach = voicemail.media.decoder.add_pcm_observer(observe)
        phone = lab.phones[0]
        port = int(re.search(rb"m=audio (\d+)", phone.invites[0].body)[1])
        await lab.hass.loop.sock_sendto(phone.rtp_socket, rtp.build_packet(rtp.RtpPacket(
            phone.payload_type, 0, 0, 9876, struct.pack("!320h", *([2100] * 320)))), ("127.0.0.1", port))
        await asyncio.wait_for(first.wait(), 2)
        response = asyncio.Queue()
        receive = phone.datagram_received
        def messages(raw, addr):
            msg = sip.parse_message(raw)
            if msg.is_response and msg.header("CSeq") == "2 INVITE":
                response.put_nowait(msg)
            else:
                receive(raw, addr)
        monkeypatch.setattr(phone, "datagram_received", messages)
        original = phone.invites[0]
        used_payloads = {int(value) for value in re.findall(rb"a=rtpmap:(\d+)", original.body)}
        new_payload = next(value for value in range(96, 128) if value not in used_payloads)
        local_port = phone.transport.get_extra_info("sockname")[1]
        target = str(sip.parse_sip_uri(original.header("Contact")))
        headers = [
            ("Via", f"SIP/2.0/UDP 127.0.0.1:{local_port};branch=z9hG4bK-mailbox-update"),
            ("From", original.header("To") + ";tag=bedroom"), ("To", original.header("From")),
            ("Call-ID", result["call_id"]), ("CSeq", "2 INVITE"),
            ("Contact", f"<sip:bedroom@127.0.0.1:{local_port}>"), ("Content-Type", "application/sdp"),
        ]
        body = ("v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=Phone\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP {new_payload}\r\n"
                f"a=rtpmap:{new_payload} L16/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        client = sip_calls.sip_client_for(lab.calls, result["call_id"])
        from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
        selected = media_inputs.negotiate_directional(body, client.supported_send_formats, client.supported_recv_formats,
            local_capabilities=HA_AUDIO_CAPABILITIES)
        assert selected is not None, (client.supported_send_formats, client.supported_recv_formats)
        phone.transport.sendto(sip.build_request("INVITE", target, headers, body), phone.remote)
        async with asyncio.timeout(2):
            while True:
                answer = await response.get()
                if answer.status_code >= 200:
                    break
        assert answer.status_code == 200
        ack_headers = [(key, "2 ACK" if key == "CSeq" else value.replace("mailbox-update", "mailbox-ack") if key == "Via" else value)
                       for key, value in headers if key != "Content-Type"]
        phone.transport.sendto(sip.build_request("ACK", target, ack_headers), phone.remote)
        await lab.hass.loop.sock_sendto(phone.rtp_socket, rtp.build_packet(rtp.RtpPacket(
            new_payload, 1, 160, 9876, struct.pack("!160h", *([3100] * 160)))), ("127.0.0.1", port))
        await asyncio.wait_for(second.wait(), 2)
        detach()
        # A decoder can switch rates even if publication to the application
        # subsequently fails. Check the committed owner before the remote BYE.
        assert "Accepted SIP media publication failed" not in caplog.text
        assert voicemail.session.live and voicemail.media is media
        assert media.source_revision == initial_revision + 1
        assert voicemail.invite == media.invite
        assert voicemail.invite.recv_format == client.dialog.recv_format
        assert voicemail.invite.recv_format.sample_rate == 8000
        assert voicemail.invite.recv_format.payload_type == new_payload
        assert voicemail.invite.max_forwards == sip.max_forwards(original)
        assert voicemail.invite.outbound_trunk_id == voicemail.session.policy.outbound_trunk_id
        phone.remote_hangup(cseq=3)
        await asyncio.wait_for(saved.wait(), 3)
        await asyncio.wait_for(voicemail.session.terminated.wait(), 3)
        assert voicemail.session.termination_intent.reason is TerminalReason.REMOTE_HANGUP
        assert_call_resources_released(lab)
        archive = await get_archive(lab.hass)
        entry = archive.list("kitchen")[0]
        assert [item["sample_rate"] for item in entry["segments"]] == [16000]
        with wave.open(str(archive.segment_path(entry["id"], "kitchen")), "rb") as wav:
            samples = struct.unpack(f"<{wav.getnframes()}h", wav.readframes(wav.getnframes()))
        assert sum(value == 2100 for value in samples) >= 300
        assert sum(3050 <= value <= 3150 for value in samples) >= 250
        path = archive.segment_path(entry["id"], "kitchen")
        assert path.parent.name == "Kitchen"
        assert path.parent.parent.name == "VoIP_Stack"
        assert list(path.parent.glob("*.wav")) == [path]
        assert not list(archive.root.glob("*.wav"))
    finally:
        unsub()
        unsub_saved()


@pytest.mark.parametrize("credentials", ["generated", "explicit"])
async def test_native_phone_flow_can_enable_mailbox(mailbox_lab, custom_integrations, credentials):
    from custom_components.voip_stack.ha.configuration.phone_config import phone_endpoint_id
    lab = mailbox_lab
    entry = config_entry(lab.hass)
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    form = await lab.hass.config_entries.subentries.async_init(
        (entry.entry_id, "phone"), context={"source": "user"},
    )
    # The native account editor creates the account and its mailbox together.
    assert form["step_id"] == "sip_account"
    values = {"name": "Study", "extension": "202", "voicemail_enabled": True}
    if credentials == "explicit":
        values.update(username="study", password="test-only")
        invalid = await lab.hass.config_entries.subentries.async_configure(
            form["flow_id"], form["data_schema"]({**values, "username": "invalid\ruser"}),
        )
        assert invalid["type"] == "form"
        assert invalid["errors"] == {"username": "phone_username_invalid"}
        assert not any(item.title == "Study" for item in entry.subentries.values())
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"](values))
    assert result["type"] == "create_entry"
    created = next(item for item in entry.subentries.values() if item.title == "Study")
    assert created.data["kind"] == "sip_account"
    assert created.data["voicemail"] == {"enabled": True, "max_seconds": 180}
    from custom_components.voip_stack.ha.media.mailbox import mailbox_settings
    assert mailbox_settings(lab.hass, phone_endpoint_id(created)) == {"enabled": True, "max_seconds": 180}


async def test_phone_rename_preserves_private_mailbox_settings(mailbox_lab, custom_integrations):
    from custom_components.voip_stack.ha.configuration.phone_config import phone_endpoint_id
    lab = mailbox_lab
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    child = next(item for item in entry.subentries.values() if item.data.get("endpoint_id") == "kitchen")
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    form = await lab.hass.config_entries.subentries.async_init(
        (entry.entry_id, "phone"), context={"source": "reconfigure", "subentry_id": child.subentry_id},
    )
    result = await lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], {**form["data_schema"]({}), "name": "New kitchen"},
    )
    assert result["type"] == "abort"
    updated = entry.subentries[child.subentry_id]
    assert updated.data["name"] == "New kitchen"
    assert updated.data["voicemail"] == {"enabled": True, "max_seconds": 2}
    assert phone_endpoint_id(updated) == "kitchen"




async def test_no_answer_routes_browser_into_mailbox_without_second_sip_call(browser_lab, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    lab = browser_lab
    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
        data={"endpoint_id": "kitchen", "name": "Kitchen", "kind": "sip_account",
              "username": "kitchen", "username_source": "user", "password": PHONE_PASSWORD,
              "voicemail": {"enabled": True, "max_seconds": 10}},
    ))
    lab.phones[0].auto_answer = False
    registrar = _integration_services(lab.hass).get("registrar")
    assert registrar.registered_contacts("bedroom0") and registrar.registered_contacts("bedroom1")
    for identity in ("browser", "bedroom0", "bedroom1"):
        endpoint = lab.runtime.endpoints.require(identity)
        if not any(row.subentry_type == "phone" and row.data.get("username") == endpoint.username
                   for row in entry.subentries.values()):
            _add_phone_subentry(lab.hass, entry, title=endpoint.name, data={
                "endpoint_id": endpoint.endpoint_id, "name": endpoint.name,
                "kind": endpoint.kind.value, "username": endpoint.username,
            })
    from custom_components.voip_stack.ha.composition import config_entry_runtime
    monkeypatch.setattr(config_entry_runtime, "async_refresh_directory", AsyncMock())
    await lab.hass.services.async_call("voip_stack", "set_phone_settings", {
        "device_id": "device-bedroom0", "ringing_timeout": 1,
        "no_answer_action": "voicemail", "no_answer_to": "kitchen",
    }, blocking=True)
    recording = asyncio.Event()
    projections = []

    @callback
    def state(event):
        projections.append(event.data)
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, state)
    try:
        session = await originate(lab)
        token = session.token
        await asyncio.wait_for(recording.wait(), 4)
        app = lab.calls.resource_for(session.call_id, "voicemail")
        assert session.token == token and session.owner == "voicemail"
        assert len(lab.phones[0].invites) == 1 and not lab.phones[1].invites
        assert any(request.method == "CANCEL" for request in lab.phones[0].requests)
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
        received = asyncio.Event()
        detach = app.media.observe_pcm(lambda *_args: received.set())
        document = lab.documents["browser"]
        assert app.media.audio_leg is document.media.frame_audio
        await asyncio.wait_for(app.playback.wait_ready(), .1)
        capture = parse_audio_format_token(document.socket.contracts[-1]["tx_format"])
        frames = capture.nominal_frame_samples
        payload = encode_audio_frame(struct.pack(f"<{frames}h", *([1800] * frames)))
        for _ in range(12):
            document.socket.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=payload))
            await asyncio.sleep(capture.frame_ms / 1000)
        await asyncio.wait_for(received.wait(), 2)
        detach()
        recorded_format = app.media.audio_leg.input_format
        await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_hangup"))
        archive = await get_archive(lab.hass)
        message = archive.list("kitchen")[0]
        with wave.open(str(archive.segment_path(message["id"], "kitchen")), "rb") as wav:
            assert wav.getframerate() == recorded_format.sample_rate
            assert wav.getnchannels() == recorded_format.channels
            recorded = wav.readframes(wav.getnframes())
            values = struct.unpack(f"<{len(recorded)//2}h", recorded)
            # The archive keeps the decoded native rate. Compare a complete
            # settled block; no fixed 16 kHz conversion is imposed on recording.
            assert any(all(abs(value - 1800) <= 1 for value in values[start:start + 320])
                for start in range(0, len(values) - 319, 320))
        assert message["caller"] == "browser"
        assert not lab.calls.sessions
    finally:
        unsubscribe()




@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("address", "direction"), [
    ("voicemail.kitchen", "sendrecv"), ("voicemail+401", "sendrecv"),
    ("*73401", "sendrecv"), ("*73401", "sendonly"),
])
async def test_sip_phone_deposits_through_real_listener_without_browser(trunks, tmp_path, address, direction):
    import socket
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol

    lab = trunks
    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail_deposit_prefix": "*73", "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
        data={"endpoint_id": "kitchen", "name": "Kitchen", "extension": "401", "kind": "browser",
              "voicemail": {"enabled": True, "max_seconds": 10}},
    ))
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="kitchen", name="Kitchen", extension="401", kind=EndpointKind.BROWSER))
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    account = sip_test_account(lab, "bedroom1")
    client = SipCallClient(local_ip="127.0.0.2", local_name="Caller", local_uri_user=account.username,
                           username=account.username, password=account.password,
                           local_sip_port=5060, local_rtp_port=audio.getsockname()[1],
                           supported_formats=[AudioFormat(sample_rate=16000, frame_ms=20)])
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0),
    )
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    recording = asyncio.Event()

    @callback
    def state(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, state)
    try:
        result = await client.invite(target=address, audio_direction=direction, remote_host="127.0.0.1",
                                     remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await client.wait_for_final(timeout=3)
        assert result == "in_call"
        await asyncio.wait_for(recording.wait(), 3)
        session = lab.calls.get_session(client.dialog_ids.call_id)
        app = lab.calls.resource_for(session.call_id, "voicemail")
        assert app is not None and app.playback is None and app.local_source is None
        assert not any(phone.invites for phone in lab.phones)
        received = asyncio.Event()
        detach = app.media.decoder.add_pcm_observer(lambda *_args: received.set())
        assert app.media.can_send is (direction == "sendrecv")
        dialog = client.dialog
        packet = rtp.build_packet(rtp.RtpPacket(dialog.send_format.payload_type, 0, 0, 918,
                                               struct.pack("!320h", *([2100] * 320))))
        await lab.hass.loop.sock_sendto(audio, packet, (dialog.remote_rtp_host, dialog.remote_rtp_port))
        await asyncio.wait_for(received.wait(), 2)
        detach()
        assert client.bye()
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(session.call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        archive = await get_archive(lab.hass)
        message = archive.list("kitchen")[0]
        with wave.open(str(archive.segment_path(message["id"], "kitchen")), "rb") as wav:
            assert wav.readframes(320) == struct.pack("<320h", *([2100] * 320))
        assert not lab.calls.sessions
    finally:
        unsubscribe()
        await client.close()
        audio.close()


async def test_mailbox_settings_reject_contact_collision_before_persisting(mailbox_lab):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.media.mailbox import mailbox_settings

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "mailbox-device", "enabled": False,
    }, blocking=True)
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="contact", title="Existing", unique_id="contact:existing",
        data={"id": "existing", "name": "voicemail.Kitchen", "number": "12345"},
    ))
    with pytest.raises(ServiceValidationError, match="conflicts"):
        await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
            "device_id": "mailbox-device", "enabled": True,
        }, blocking=True)
    assert mailbox_settings(lab.hass, "kitchen") == {}


async def test_enabled_mailbox_reserves_contact_aliases_and_can_be_reconfigured(mailbox_lab):
    from custom_components.voip_stack.ha.media.mailbox import mailbox_settings, resolve_mailbox_route
    from custom_components.voip_stack.ha.services.phonebook_services import _validate_contact_namespace
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    lab = mailbox_lab
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "Kitchen", "max_seconds": 60,
    }, blocking=True)
    assert mailbox_settings(lab.hass, "kitchen")["max_seconds"] == 60
    with pytest.raises(ValueError, match="conflicts"):
        _validate_contact_namespace(lab.hass, [RosterEntry("collision", name="voicemail.Kitchen")])
    assert resolve_mailbox_route(lab.hass, "voicemail.Kitchen", []).action is RouteAction.VOICEMAIL
    assert resolve_mailbox_route(lab.hass, "voicemail.Missing", []).action is RouteAction.REJECT
    assert resolve_mailbox_route(lab.hass, "sip:voicemail.Kitchen@example.com", []) is None
    assert resolve_mailbox_route(lab.hass, "voicemail.Kitchen@example.com", []) is None



@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_browser_dials_same_mailbox_destination_as_sip_phone(trunks, tmp_path, monkeypatch, hass_admin_user):
    from tests.native_document_test_inputs import register_documents, begin_call
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    lab = trunks
    # This case exercises a local application, not the two providers sharing
    # loopback in the trunk fixture. Remove their source classification first.
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs = {}
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
        data={"endpoint_id": "kitchen", "name": "Kitchen", "kind": "browser",
              "voicemail": {"enabled": True, "max_seconds": 10}},
    ))
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="kitchen", name="Kitchen", kind=EndpointKind.BROWSER))
    source = PhoneEndpoint(endpoint_id="browser", name="Browser", kind=EndpointKind.BROWSER,
                          device_id="browser-device", availability="available")
    lab.runtime.endpoints.register(source)
    lab.hass.states.async_set("sensor.voip_phonebook", "2", {"roster_json": dump_roster_json(lab.roster)})
    context = await register_documents(lab, (source,), hass_admin_user, ("browser-mailbox-caller",))
    tasks = []
    recording = asyncio.Event()
    sessions = []
    phone_updates = []
    connected_identity = asyncio.Event()

    @callback
    def state(event):
        if event.data.get("endpoint_id") == source.endpoint_id:
            phone_updates.append(event.data)
            if event.data.get("state") == "in_call" and event.data.get("peer_name") == "Kitchen":
                connected_identity.set()
        if event.data.get("event_type") == "voicemail_recording":
            sessions.append(event.data["call_id"])
            recording.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, state)
    try:
        session, document, command = await begin_call(lab, source, "voicemail.kitchen",
            "browser-mailbox-caller", context, tasks)
        await command
        await asyncio.wait_for(recording.wait(), 3)
        assert not any(phone.invites for phone in lab.phones)
        application = lab.calls.resource_for(sessions[0], "voicemail")
        assert application is not None and application.policy.mailbox_id == "kitchen"
        assert application.session is session
        participant = find_document_participant(session, source.endpoint_id)
        assert document_audio_port(participant) is document.media.frame_audio
        assert participant.state == "in_call"
        assert lab.runtime.browser_phone_states[source.endpoint_id]["state"] == "in_call"
        assert phone_updates[-1]["state"] == "in_call"
        await asyncio.wait_for(connected_identity.wait(), 3)
        assert lab.runtime.browser_phone_states[source.endpoint_id]["peer_name"] == "Kitchen"
        for session in tuple(lab.calls.sessions.values()):
            if session.live:
                await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_hangup"))
        assert not lab.calls.sessions
    finally:
        unsubscribe()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("conflict", [None, "*97", "mailbox.other", "*60101"])
@pytest.mark.parametrize("provider_default", ["en", "ja_JP"])
async def test_global_voicemail_configuration_requires_tts_and_language(mailbox_lab, custom_integrations, monkeypatch, conflict, provider_default):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.configuration import voicemail_config as config_module

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={})
    if conflict:
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="contact", title=conflict, unique_id="contact:feature-conflict",
            data={"id": "feature-conflict", "name": conflict, "number": "12345"},
        ))
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    monkeypatch.setattr(config_module, "voice_engine", lambda *_args: None)
    form = await lab.hass.config_entries.flow.async_init(
        "voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    form = await lab.hass.config_entries.flow.async_configure(
        form["flow_id"], {"next_step_id": "voicemail"},
    )
    assert form["step_id"] == "voicemail" and not entry.data.get("voicemail")
    form = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"tts_entity_id": "tts.missing"})
    assert form["errors"] == {"tts_entity_id": "voicemail_tts_unavailable"}
    monkeypatch.setattr(config_module, "voice_engine", lambda _hass, identity:
                        SimpleNamespace(available=True, supported_languages=["ja_JP", "en", "it"], default_language=provider_default)
                        if identity == "tts.test" else None)
    form = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"tts_entity_id": "tts.test"})
    assert form["step_id"] == "voicemail_language"
    assert form["data_schema"]({})["language"] in {"en", "it"}
    from homeassistant.data_entry_flow import InvalidData
    with pytest.raises(InvalidData):
        await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"language": "xx"})
    assert not entry.data.get("voicemail")
    result = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"language": "it"})
    if conflict:
        assert result["errors"] == {"base": "voicemail_route_conflict"}
        assert not entry.data.get("voicemail")
        contact = next(item for item in entry.subentries.values() if item.unique_id == "contact:feature-conflict")
        lab.hass.config_entries.async_remove_subentry(entry, contact.subentry_id)
        result = await lab.hass.config_entries.flow.async_configure(result["flow_id"], {"language": "it"})
    assert result["type"] == "abort"
    assert entry.data["voicemail"] == {"tts_entity_id": "tts.test", "language": "it"}


@pytest.mark.parametrize("language,expected", [
    ("it", "nove, nove, zero, uno"), ("en", "nine, nine, zero, one"),
    ("de", "neun, neun, null, eins"), ("pt-BR", "nove, nove, zero, um"),
    ("ar", "تسعة, تسعة, صفر, واحد"),
])
def test_voicemail_speaks_phone_digits_without_changing_named_callers(language, expected):
    from custom_components.voip_stack.ha.media.voicemail_prompts import phrase

    assert expected in phrase(language, "message", number=1, caller="9901")
    assert "Reception" in phrase(language, "message", number=1, caller="Reception")
    assert "9901" not in phrase(language, "message", number=1, caller="9901")
    assert phrase(language, "count", count=1) != phrase(language, "count", count=2)


def test_voicemail_preserves_leading_zeroes_and_phone_number_prefixes():
    from custom_components.voip_stack.ha.media.voicemail_prompts import spoken_caller

    assert spoken_caller("it", "00101") == "zero, zero, uno, zero, uno"
    assert spoken_caller("en", "+39 (055) 10-20") == "plus, three, nine, zero, five, five, one, zero, two, zero"
    assert spoken_caller("it", "") == "numero sconosciuto"


def test_voicemail_arabic_message_count_uses_dual_and_singular_noun_forms():
    from custom_components.voip_stack.ha.media.voicemail_prompts import phrase

    assert phrase("ar-LB", "count", count=1) == "لديك رسالة واحدة."
    assert phrase("ar", "count", count=2) == "لديك رسالتان."
    assert phrase("ar", "count", count=3) == "لديك ثلاث رسائل."
    assert phrase("ar", "count", count=10) == "لديك عشر رسائل."
    assert phrase("ar", "count", count=11) == "لديك 11 رسالة."


async def test_voicemail_voice_selection_uses_ha_catalog_and_persists(mailbox_lab, custom_integrations, monkeypatch):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.configuration import voicemail_config as config_module

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={})
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    engine = SimpleNamespace(available=True, supported_languages=["it"], default_language="it",
        async_get_supported_voices=lambda language: [SimpleNamespace(voice_id="raffa_reference", name="Raffa")])
    monkeypatch.setattr(config_module, "voice_engine", lambda *_args: engine)
    form = await lab.hass.config_entries.flow.async_init(
        "voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
    form = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "voicemail"})
    form = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"tts_entity_id": "tts.test"})
    form = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"language": "it"})
    assert form["step_id"] == "voicemail_voice" and not entry.data.get("voicemail")
    result = await lab.hass.config_entries.flow.async_configure(form["flow_id"], {"voice": "raffa_reference"})
    assert result["type"] == "abort"
    assert entry.data["voicemail"] == {
        "tts_entity_id": "tts.test", "language": "it", "voice": "raffa_reference"}


@pytest.mark.parametrize("played", [True, False])
async def test_last_voicemail_publishes_read_counts_after_playback(mailbox_lab, monkeypatch, played):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.voip_stack.apps.voicemail.menu import MenuSettings, VoicemailMenu
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.composition.mailbox import async_setup_mailboxes
    from custom_components.voip_stack.ha.configuration.const import ACCOUNT_STATE_EVENT, EVENT_VOICEMAIL_CHANGED
    from custom_components.voip_stack.ha.presentation.mailbox_state import mailbox_state
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices
    from tests.support.reference_applications import application_fixture

    hass = mailbox_lab.hass
    archive = await get_archive(hass)
    writer = await archive.begin("kitchen", caller="Door")
    for _ in range(3):
        assert writer.offer(b"\x01\x00" * 320, AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    await async_setup_mailboxes(hass, config_entry(hass))
    await hass.async_block_till_done()
    changes, snapshots = [], []

    @callback
    def changed(event):
        if event.data.get("endpoint_id") == "kitchen":
            changes.append(archive.counts("kitchen"))

    @callback
    def account(event):
        if event.data.get("endpoint_id") == "kitchen":
            snapshots.append(event.data["voicemail"])

    async def play(stream, *, source_format):
        assert source_format.sample_rate == 16000
        if not played:
            await stream.aclose()
            return False  # No audio was played, for example when a key was already queued.
        async for pcm in stream:
            assert pcm and archive.counts("kitchen") == (1, 0)
        return True

    stop_changes = hass.bus.async_listen(EVENT_VOICEMAIL_CHANGED, changed)
    stop_accounts = hass.bus.async_listen(ACCOUNT_STATE_EVENT, account)
    registry, _, _, host = application_fixture(kind="voicemail")
    monkeypatch.setattr(VoicemailMenu, "say", AsyncMock(return_value=True))
    try:
        menu = VoicemailMenu(host.call, MailboxServices(hass, archive, {}), "kitchen", "kitchen",
                             MenuSettings("en", 1, 1, 1, 1))
        menu.ivr = SimpleNamespace(has_digits=False, play=play)
        await menu._play_message(archive, message["id"], 1)
        await hass.async_block_till_done()
        expected = (0, 1) if played else (1, 0)
        assert archive.counts("kitchen") == expected
        assert archive.message(message["id"], "kitchen")["read"] is played
        assert changes == ([expected] if played else [])
        assert mailbox_state(hass, "kitchen") == {
            "enabled": True, "waiting": not played, "new": expected[0], "old": expected[1]}
        if played:
            assert snapshots[-1]["new"] == 0 and snapshots[-1]["old"] == snapshots[-1]["total"] == 1
        else:
            assert not snapshots
    finally:
        stop_changes()
        stop_accounts()
        await registry.shutdown()


async def test_voicemail_menu_passes_selected_voice_to_native_tts(mailbox_lab, monkeypatch):
    from types import SimpleNamespace
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.voicemail.menu import MenuSettings, VoicemailMenu
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices

    calls = []
    class Speech:
        def async_set_message(self, text):
            calls[-1]["text"] = text
        async def async_stream_result(self):
            yield bytes(640)
    def create(hass, identity, language, options):
        calls.append({"entity": identity, "language": language, "options": options})
        return Speech()
    async def play(stream):
        async for pcm in stream:
            assert pcm == bytes(640)
        return True
    monkeypatch.setattr(tts, "async_create_stream", create)
    services = MailboxServices(mailbox_lab.hass, None,
        {"tts_entity_id": "tts.test", "language": "it", "voice": "raffa_reference"})
    from tests.support.reference_applications import application_fixture
    registry, _, _, host = application_fixture(kind="voicemail")
    try:
        menu = VoicemailMenu(host.call, services, "test", "source", MenuSettings("it", 1, 1, 1, 1))
        menu.ivr = SimpleNamespace(has_digits=False, play=play)
        assert await menu.say("message", number=1, caller="9901")
    finally:
        await registry.shutdown()
    assert calls[0]["options"]["voice"] == "raffa_reference"
    assert calls[0]["text"] == "Messaggio 1, ricevuto da nove, nove, zero, uno."


@pytest.mark.parametrize("address", ["*97", "*98", "mailbox", "mailbox.Other", "voicemail.Other", "*60101"])
async def test_mailbox_addresses_are_reserved_but_do_not_steal_existing_routes(mailbox_lab, address):
    from custom_components.voip_stack.ha.media.mailbox import resolve_mailbox_route
    from custom_components.voip_stack.ha.services.phonebook_services import _validate_contact_namespace
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    lab = mailbox_lab
    contact = RosterEntry("existing", name=address, number="12345")
    with pytest.raises(ValueError, match="conflicts"):
        _validate_contact_namespace(lab.hass, [contact])
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {"enabled": False}})
    assert resolve_mailbox_route(lab.hass, address, [contact]) is None
    with pytest.raises(ValueError, match="conflicts"):
        _validate_contact_namespace(lab.hass, [contact])


async def test_feature_code_does_not_shadow_plain_numeric_extension(mailbox_lab):
    from custom_components.voip_stack.ha.configuration.config_validation import route_namespace_conflicts
    from custom_components.voip_stack.ha.media.mailbox import resolve_mailbox_route
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    lab = mailbox_lab
    ordinary = RosterEntry("Desk", extension="97")
    assert resolve_mailbox_route(lab.hass, "*97", [ordinary], source_endpoint_id="kitchen").action is RouteAction.VOICEMAIL
    assert resolve_mailbox_route(lab.hass, "97", [ordinary]) is None
    assert not route_namespace_conflicts(candidate_routes=("60101",), existing=(
        {"id": "kitchen", "extension": "101", "voicemail": {"enabled": True}},
        {"mailbox_feature_routes": True},
    ))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("digits_transport", "message_format"), [("info", "wav"), ("rtp", "wav"), ("info", "opus")])
@pytest.mark.parametrize(("other_mailbox", "selected"), [(False, True), (False, "named"), (False, False), (True, False),
                                                       ("extension", False), ("login", False)])
@pytest.mark.parametrize("mailbox_id", ["source", "esphome:fixture-device"])
async def test_standard_phone_own_mailbox_play_delete_and_hangup(trunks, tmp_path, monkeypatch, caplog, digits_transport, other_mailbox, mailbox_id, message_format, selected):
    import math
    import socket
    from homeassistant.components import tts
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    from custom_components.voip_stack.ha.media.mailbox import _pin_hash
    pin = "819273"
    lab = trunks
    lab.hass.config.config_dir = str(tmp_path)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail_login_code": "*72", "voicemail": {
        "enabled": True, "tts_entity_id": "tts.test", "language": "en",
    }})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Source", unique_id="phone:" + mailbox_id,
        data={"endpoint_id": mailbox_id, "name": "Source", "kind": "sip_account",
              "username": "source", "extension": "101", "voicemail": {"enabled": True, "pin_hash": _pin_hash(pin)}},
    ))
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=mailbox_id, name="Source", username="source",
                                               extension="101", kind=EndpointKind.SIP_ACCOUNT, availability="available"))
    lab.roster.append(RosterEntry("source", address="127.0.0.2", metadata={"endpoint_id": mailbox_id}))
    spoken = []
    class Speech:
        def async_set_message(self, text):
            spoken.append(text)
        async def async_stream_result(self):
            yield bytes(640)
    monkeypatch.setattr(tts, "async_create_stream", lambda *_args: Speech())
    archive = await get_archive(lab.hass)
    messages = []
    for caller, value in (("Older", 1100), ("Newer", 2200)):
        options = {"account_name": "Source", "audio_format": "opus"} if message_format == "opus" else {}
        writer = await archive.begin(mailbox_id, caller=caller, **options)
        samples = ([round(6000 * math.sin(2 * math.pi * value * i / 16000)) for i in range(3200)]
                   if message_format == "opus" else [value] * 3200)
        for _ in range(10):
            assert writer.offer(struct.pack("<3200h", *samples), AudioFormat(16000, frame_ms=20))
        messages.append(await writer.finish())
        assert archive.segment_path(messages[-1]["id"], mailbox_id).suffix == "." + message_format
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    caller_endpoint_id = mailbox_id
    if other_mailbox:
        caller_endpoint_id = "voicemail-other-source"
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=caller_endpoint_id, name="Other", username="other",
            kind=EndpointKind.SIP_ACCOUNT, availability="available"))
    account = sip_test_account(lab, caller_endpoint_id)
    client = SipCallClient(local_ip="127.0.0.2", local_name="Source", local_uri_user=account.username,
                           username=account.username, password=account.password,
                           local_sip_port=5060, local_rtp_port=audio.getsockname()[1],
                           supported_formats=[AudioFormat(sample_rate=16000, frame_ms=20)])
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0),
    )
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    deleted = asyncio.Event()
    results = []
    @callback
    def operation(event):
        results.append(event.data)
        deleted.set()
    unsubscribe = lab.hass.bus.async_listen("voip_stack_voicemail_operation", operation)
    sequence = 0
    async def press(digits):
        nonlocal sequence
        for digit in digits:
            if digits_transport == "info":
                assert await client.send_dtmf_info(digit)
            else:
                code = "0123456789*#ABCD".index(digit)
                timestamp = sequence * 1600
                for end in (False, True, True):
                    payload = struct.pack("!BBH", code, (0x80 if end else 0) | 10, 800)
                    raw = rtp.build_packet(rtp.RtpPacket(client.dialog.dtmf_payload_type, sequence, timestamp, 1931, payload))
                    sequence += 1
                    await lab.hass.loop.sock_sendto(audio, raw, (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
    try:
        target = {False: "*97", True: f"mailbox.{mailbox_id}", "extension": "mailbox+101", "login": "*72"}[other_mailbox]
        if selected == "named":
            target = "mailbox"
        if selected:
            from custom_components.voip_stack.pbx.plan.mailbox_address import message_selector
            target += "*" + message_selector(messages[0]["id"])
        result = await client.invite(target=target, remote_host="127.0.0.1",
                                     remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await client.wait_for_final(timeout=3)
        assert result == "in_call"
        session = lab.calls.get_session(client.dialog_ids.call_id)
        assert session.callee == ("Voicemail" if other_mailbox == "login" else "Voicemail: Source")
        application = lab.calls.resource_for(session.call_id, "voicemail")
        request_uri = application.invite.request_uri
        assert request_uri.user == target
        if other_mailbox is True and ":" in mailbox_id:
            assert "%3A" in str(request_uri)
        if other_mailbox == "login":
            await press("101#")
        if other_mailbox:
            await press("0000#" + pin + "#")
        async with asyncio.timeout(3):
            while True:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                if packet.payload_type == client.dialog.recv_format.payload_type and any(packet.payload):
                    samples = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
                    if message_format == "opus":
                        # Check the selected message's tone after Ogg decode, resampling and RTP.
                        def amplitude(frequency):
                            angle = 2 * math.pi * frequency / 16000
                            return abs(sum(sample * complex(math.cos(angle*i), math.sin(angle*i))
                                           for i, sample in enumerate(samples))) / len(samples)
                        expected, other = (1100, 2200) if selected else (2200, 1100)
                        assert amplitude(expected) > max(1000, 5 * amplitude(other))
                    else:
                        assert set(samples) == {1100 if selected else 2200}
                    break
        if not other_mailbox:
            assert not any("PIN" in text for text in spoken)
            from custom_components.voip_stack.ha.web.mailbox_api import _call_selections

            selections = await _call_selections(lab.hass, session.call_id, mailbox_id)
            assert selections == {messages[1]["id"]: "01#", messages[0]["id"]: "02#"}
            with pytest.raises(ValueError, match="own mailbox"):
                await _call_selections(lab.hass, session.call_id, "another-phone")
            writer = await archive.begin(mailbox_id, caller="Arrived during playback")
            assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
            added = await writer.finish()
            assert await _call_selections(lab.hass, session.call_id, mailbox_id) == selections
            await archive.delete(added["id"], mailbox_id)
        assert pin not in caplog.text
        await press("01#2")
        await asyncio.wait_for(deleted.wait(), 3)
        assert results[0]["message_id"] == messages[1]["id"]
        assert [item["id"] for item in archive.list(mailbox_id)] == [messages[0]["id"]]
        assert session.live
        assert client.bye()
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(session.call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions
    finally:
        unsubscribe()
        await client.close()
        audio.close()


@pytest.mark.parametrize("remove_mailbox", [False, True])
async def test_mwi_uses_existing_subscription_lifecycle_and_mailbox_counts(mailbox_lab, remove_mailbox):
    import time
    from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipRegistrar, SipAccount, SipRegistration
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_CHANGED

    lab = mailbox_lab
    lab.runtime.endpoints.update("kitchen", kind=EndpointKind.SIP_ACCOUNT, username="kitchen")
    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[SipAccount("kitchen", "Kitchen", "test-only")],
                             local_ip="127.0.0.1", local_sip_port=5060)
    registrar.registrations["kitchen"] = SipRegistration(
        username="kitchen", contact_uri="sip:kitchen@127.0.0.2:5060", source_host="127.0.0.2",
        source_port=5060, transport="UDP", expires_at=time.time() + 300,
    )
    methods = compose_sip_application(lab.hass, registrar)
    notifications = asyncio.Queue()
    async def send(request, address, result):
        await notifications.put(result.follow_up)
        return sip.SipMessage(status_code=200, reason="OK")
    def request(target="kitchen", *, tag="", expires=300, cseq=1):
        return sip.parse_message(sip.build_request("SUBSCRIBE", f"sip:{target}@127.0.0.1:5060", [
            ("From", "<sip:kitchen@127.0.0.1>;tag=caller"),
            ("To", f"<sip:{target}@127.0.0.1>" + (f";tag={tag}" if tag else "")),
            ("Contact", "<sip:kitchen@127.0.0.2:5060>"), ("Call-ID", "mailbox-mwi"),
            ("CSeq", f"{cseq} SUBSCRIBE"), ("Event", "message-summary"), ("Expires", str(expires)),
        ]))
    try:
        denied = await methods.handle(request(), ("127.0.0.3", 5060), "UDP", send)
        assert denied.status == 403
        denied = await methods.handle(request("other"), ("127.0.0.2", 5060), "UDP", send)
        assert denied.status == 403
        first = await methods.handle(request(), ("127.0.0.2", 5060), "UDP", send)
        assert first.status == 200 and first.follow_up.content_type == "application/simple-message-summary"
        assert b"Messages-Waiting: no\r\n" in first.follow_up.body
        assert b"Voice-Message: 0/0 (0/0)\r\n" in first.follow_up.body
        assert b"Message-Account: sip:mailbox.kitchen@127.0.0.1:5060\r\n" in first.follow_up.body
        first.follow_up_scheduler()
        initial_notify = await asyncio.wait_for(notifications.get(), 2)
        assert initial_notify.cseq == first.follow_up.cseq
        archive = await get_archive(lab.hass)
        writer = await archive.begin("kitchen", caller="Door")
        assert writer.offer(b"\x01\x00" * 320, AudioFormat(16000, frame_ms=20))
        message = await writer.finish()
        lab.hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": "kitchen"})
        created = await asyncio.wait_for(notifications.get(), 2)
        assert b"Messages-Waiting: yes\r\n" in created.body and b"Voice-Message: 1/0" in created.body
        assert created.cseq > first.follow_up.cseq
        await archive.mark_read(message["id"], "kitchen")
        lab.hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": "kitchen"})
        read = await asyncio.wait_for(notifications.get(), 2)
        assert b"Messages-Waiting: no\r\n" in read.body and b"Voice-Message: 0/1" in read.body
        await archive.delete(message["id"], "kitchen")
        lab.hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": "kitchen"})
        removed = await asyncio.wait_for(notifications.get(), 2)
        assert b"Voice-Message: 0/0" in removed.body
        if remove_mailbox:
            from custom_components.voip_stack.ha.media.mailbox import async_remove_mailbox

            await async_remove_mailbox(lab.hass, "kitchen")
            ended = await asyncio.wait_for(notifications.get(), 2)
            assert dict(ended.headers)["Subscription-State"] == "terminated;reason=noresource"
            assert ended.cseq > removed.cseq
        else:
            ended = await methods.handle(request(tag=first.to_tag, expires=0, cseq=2), ("127.0.0.2", 5060), "UDP", send)
            assert ended.status == 200 and dict(ended.follow_up.headers)["Subscription-State"].startswith("terminated")
        assert not methods.subscriptions and not methods.subscription_timers
    finally:
        await methods.stop()
    assert not methods.tasks and methods.mailbox_unsubscribe is None


async def test_phone_removal_purges_mailbox_but_offline_does_not(mailbox_lab):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import (
        async_config_entry_updated, entry_phone_signature, entry_runtime_signature,
    )
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen", caller="Door")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    await writer.finish()
    lab.runtime.entry_phone_signature = entry_phone_signature(entry)
    lab.runtime.entry_runtime_signature = entry_runtime_signature(entry)
    lab.runtime.endpoints.update("kitchen", availability="offline")
    await async_config_entry_updated(lab.hass, entry)
    assert len(archive.list("kitchen")) == 1
    child = next(item for item in entry.subentries.values() if item.data.get("endpoint_id") == "kitchen")
    lab.hass.config_entries.async_remove_subentry(entry, child.subentry_id)
    await async_config_entry_updated(lab.hass, entry)
    assert not archive.list("kitchen")
    await archive.load()
    assert not archive.list("kitchen")


async def test_removing_phone_without_voicemail_needs_no_media_directory(lab):
    from custom_components.voip_stack.ha.media.mailbox import async_remove_mailbox

    lab.hass.config.media_dirs = {}
    assert _integration_services(lab.hass).get("media_archive") is None
    await async_remove_mailbox(lab.hass, "bedroom0")
    assert _integration_services(lab.hass).get("media_archive") is None


async def test_cancelled_removal_waits_for_message_deletion(mailbox_lab):
    from custom_components.voip_stack.ha.media.mailbox import async_remove_mailbox
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    path = archive.segment_path(message["id"], "kitchen")
    written, release = asyncio.Event(), asyncio.Event()
    original_io = archive.run_io

    async def gated(function, *args):
        result = await original_io(function, *args)
        if function.__name__ == "remove":
            written.set()
            await release.wait()
        return result

    archive.run_io = gated
    task = asyncio.create_task(async_remove_mailbox(lab.hass, "kitchen"))
    try:
        await asyncio.wait_for(written.wait(), 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists() and not archive.list("kitchen")
        assert not archive._active and archive._reserved == 0
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_removing_integration_deletes_its_mailboxes_after_shutdown(mailbox_lab):
    from custom_components import voip_stack
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    paths = {}
    for kind in ("voicemail", "recording"):
        writer = await archive.begin("kitchen", kind=kind)
        assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
        message = await writer.finish()
        paths[kind] = archive.segment_path(message["id"], "kitchen")
    await voip_stack.async_remove_entry(lab.hass, config_entry(lab.hass))
    assert lab.calls.phase.value == "stopped"
    assert not paths["voicemail"].exists()
    assert paths["recording"].exists()
    await archive.load()
    assert not archive.list("kitchen")


async def test_permanent_esphome_device_removal_purges_mailbox(mailbox_lab):
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.media.mailbox import mailbox_settings
    from custom_components.voip_stack.ha.composition.mailbox import async_setup_mailboxes
    from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_CHANGED
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    devices = dr.async_get(lab.hass)
    native = MockConfigEntry(domain="esphome")
    native.add_to_hass(lab.hass)
    device = devices.async_get_or_create(config_entry_id=native.entry_id,
        identifiers={("esphome", "test-esp")}, connections={(dr.CONNECTION_NETWORK_MAC, "84:c7:bb:00:00:02")})
    _add_phone_subentry(lab.hass, entry, title="ESP", data={
        "kind": "sip_account", "name": "ESP", "username": "esp-test", "username_source": "user",
        "password": PHONE_PASSWORD, "enabled": True, "device_id": device.id,
        "origin_entry_id": native.entry_id, "mac": "84c7bb000002", "route_id": "test-esp",
        "managed_esphome": True, "managed_exclusive": True,
        "voicemail": {"enabled": True, "pin_hash": "test-placeholder"},
    })
    sync_registry_from_entry(lab.hass, entry)
    assert mailbox_settings(lab.hass, "esp-test") == {"enabled": True, "pin_hash": "test-placeholder"}
    from custom_components.voip_stack.ha.device.esphome_provisioning import setup_provisioning

    await async_setup_mailboxes(lab.hass, entry)
    setup_provisioning(lab.hass, entry)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    archive = await get_archive(lab.hass)
    writer = await archive.begin("esp-test")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    await writer.finish()
    deleted = asyncio.Event()
    @callback
    def changed(event):
        if event.data.get("endpoint_id") == "esp-test" and event.data.get("removed"):
            deleted.set()
    remove = lab.hass.bus.async_listen(EVENT_VOICEMAIL_CHANGED, changed)
    try:
        devices.async_remove_device(device.id)
        await asyncio.wait_for(deleted.wait(), 2)
        assert not archive.list("esp-test")
        assert mailbox_settings(lab.hass, "esp-test") == {}
    finally:
        remove()


@pytest.mark.parametrize("via_flow", [False, True, "section"])
async def test_disabling_mailbox_deletes_only_its_messages_and_recreates_empty(
    mailbox_lab, custom_integrations, via_flow,
):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.media.mailbox import mailbox_settings

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    paths = {}
    for mailbox, kind in (("kitchen", "voicemail"), ("other", "voicemail"), ("kitchen", "recording")):
        writer = await archive.begin(mailbox, kind=kind)
        assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
        message = await writer.finish()
        paths[mailbox, kind] = archive.segment_path(message["id"], mailbox)
    if via_flow:
        entry = config_entry(lab.hass)
        child = next(item for item in entry.subentries.values() if item.data.get("endpoint_id") == "kitchen")
        lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
        prepare_frontend_dependency(lab.hass)
        form = await lab.hass.config_entries.subentries.async_init(
            (entry.entry_id, "phone"), context={"source": "reconfigure", "subentry_id": child.subentry_id},
        )
        values = form["data_schema"]({})
        if via_flow == "section":
            from custom_components.voip_stack.ha.configuration.phone_flow import ACCOUNT_FORM_SECTIONS
            for name, fields in ACCOUNT_FORM_SECTIONS.items():
                values[name] = {key: values.pop(key) for key in fields if key in values}
            values["settings"]["voicemail_enabled"] = False
        else:
            values["voicemail_enabled"] = False
        result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert result["type"] == "abort"
    else:
        await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
            "device_id": "mailbox-device", "enabled": False,
        }, blocking=True)
    assert mailbox_settings(lab.hass, "kitchen") == {}
    assert archive.counts("kitchen") == (0, 0)
    assert not paths["kitchen", "voicemail"].exists()
    assert paths["other", "voicemail"].exists()
    assert paths["kitchen", "recording"].exists()
    await archive.load()
    assert archive.counts("kitchen") == (0, 0)
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "mailbox-device", "enabled": True,
    }, blocking=True)
    assert mailbox_settings(lab.hass, "kitchen") == {"enabled": True, "max_seconds": 180}
    assert archive.counts("kitchen") == (0, 0)


async def test_mailbox_delete_storage_failure_is_retryable(mailbox_lab):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.media.mailbox import mailbox_settings
    from homeassistant.exceptions import ServiceValidationError

    lab = mailbox_lab
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    path = archive.segment_path(message["id"], "kitchen")
    original_io = archive.run_io

    async def unavailable(function, *args):
        if function.__name__ == "remove":
            raise PermissionError("Media directory unavailable")
        return await original_io(function, *args)

    archive.run_io = unavailable
    data = {"device_id": "mailbox-device", "enabled": False}
    try:
        with pytest.raises(ServiceValidationError, match="could not be deleted"):
            await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", data, blocking=True)
        assert mailbox_settings(lab.hass, "kitchen")["enabled"]
        assert path.exists()
        assert archive.counts("kitchen") == (1, 0)
    finally:
        archive.run_io = original_io
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", data, blocking=True)
    assert not path.exists()
    assert mailbox_settings(lab.hass, "kitchen") == {}
    assert archive.counts("kitchen") == (0, 0)


async def test_transcript_controls_update_only_selected_mailbox_message(
    mailbox_lab, hass_ws_client, hass_read_only_access_token,
):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.web.mailbox_api import async_register_mailbox_api

    lab = mailbox_lab
    lab.runtime.endpoints.update("kitchen", entity_ids=frozenset({"sensor.kitchen_call"}))
    client = await hass_ws_client(lab.hass)
    async_register_mailbox_api(lab.hass)
    archive = await get_archive(lab.hass)
    identities = []
    for owner, kind in (("kitchen", "voicemail"), ("other", "voicemail"), ("kitchen", "recording")):
        writer = await archive.begin(owner, kind=kind)
        assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
        identities.append((await writer.finish())["id"])
    selected, foreign, recording = identities
    text = "Porta " * 60
    await archive.store_transcription(selected, "kitchen", {"status": "complete", "language": "it", "text": text})

    async def command(n, action, identity):
        await client.send_json({"id": n, "type": "voip_stack/voicemail/message", "endpoint_id": "kitchen",
                                "action": action, "message_id": identity})
        return await client.receive_json()

    reader = await hass_ws_client(lab.hass, access_token=hass_read_only_access_token)
    for n, action in enumerate(("read", "delete"), start=1):
        await reader.send_json({"id": n, "type": "voip_stack/voicemail/message",
            "endpoint_id": "kitchen", "message_id": selected, "action": action})
        denied = await reader.receive_json()
        assert denied["error"]["code"] == "unauthorized"
    assert archive.counts("kitchen") == (1, 0)
    await reader.send_json({"id": 3, "type": "voip_stack/voicemail/list",
                            "endpoint_id": "kitchen", "message_id": selected})
    listing = (await reader.receive_json())["result"]
    assert "transcription" not in listing["messages"][0]
    await reader.close()
    assert (await command(1, "read", selected))["result"] == {"unread": 0, "total": 1}
    assert (await command(2, "read", selected))["result"]["total"] == 1
    assert (await command(3, "delete", foreign))["success"] is False
    assert (await command(4, "delete", recording))["success"] is False
    await client.send_json({"id": 5, "type": "voip_stack/voicemail/message", "endpoint_id": "kitchen",
                            "message_id": selected, "action": "read", "include_text": True})
    assert (await client.receive_json())["result"]["text"] == text
    await client.send_json({"id": 6, "type": "voip_stack/voicemail/list", "endpoint_id": "kitchen"})
    listing = (await client.receive_json())["result"]
    assert listing["messages"][0]["transcription"]["text"] == text[:120]
    assert (await command(7, "delete", selected))["result"] == {"unread": 0, "total": 0}
    assert archive.segment_path(foreign, "other").exists()
    assert archive.segment_path(recording, "kitchen").exists()
    await client.close()


async def test_completed_service_activity_targets_account_and_omits_pin(mailbox_lab, caplog):
    import logging
    from homeassistant.helpers import entity_registry as er
    from homeassistant.exceptions import ServiceValidationError

    lab = mailbox_lab
    registry = er.async_get(lab.hass)
    sensor = registry.async_get_or_create("sensor", "voip_stack", "phone_endpoint_kitchen_call_state",
                                         config_entry=config_entry(lab.hass))
    events = []
    remove = lab.hass.bus.async_listen("logbook_entry", events.append)
    context = Context()
    options = dict(blocking=True, context=context)
    try:
        with caplog.at_level(logging.INFO):
            await lab.hass.services.async_call("voip_stack", "set_voicemail_settings",
                {"device_id": "mailbox-device", "pin": "8421"}, **options)
            with pytest.raises(ServiceValidationError):
                await lab.hass.services.async_call("voip_stack", "set_voicemail_settings",
                    {"device_id": "mailbox-device", "transcription_enabled": True}, **options)
            await lab.hass.async_block_till_done()
        rows = [e for e in events if e.data.get("entity_id") == sensor.entity_id]
        assert [e.data["message"] for e in rows] == ["Voicemail settings updated: Kitchen"]
        assert rows[0].context.id == context.id
        assert [r.getMessage() for r in caplog.records if r.name == "voip_stack" and "Voicemail settings" in r.getMessage()] == [
            "PBX Voicemail settings updated: Kitchen"]
    finally:
        remove()


@pytest.mark.parametrize("sensitive", [False, True])
async def test_keypad_visibility_is_explicit_and_never_renders_saved_pin_hash(mailbox_lab, caplog, sensitive):
    import logging
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "show_sensitive_data": sensitive})
    service = MailboxServices(lab.hass, None, {}, generation=12, party="Desk")
    with caplog.at_level(logging.INFO):
        assert not await service.verify_pin("0933", "invalid-hash")
    rows = [r.getMessage() for r in caplog.records if r.name == "voip_stack" and "PIN entered" in r.getMessage()]
    digit = ' "0933"' if sensitive else ""
    assert rows == [f"[012] PIN entered: Desk{digit} | Rejected"]


@pytest.mark.parametrize("audio_format", ["wav", "opus"])
async def test_media_archive_format_native_resolution_stt_and_id_only_event(
    mailbox_lab, tmp_path, speech_entity, audio_format,
):
    from homeassistant.components import media_source
    from homeassistant.setup import async_setup_component

    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_TRANSCRIBED
    from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_settings
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices

    lab = mailbox_lab
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    assert await async_setup_component(lab.hass, "media_source", {"media_source": {}})
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", {
        "device_id": "mailbox-device", "transcription_enabled": True, "audio_format": audio_format,
        "stt_entity_id": speech_entity.entity_id, "stt_language": "en",
    }, blocking=True)
    settings = mailbox_settings(lab.hass, "kitchen")
    assert settings["audio_format"] == audio_format
    archive = await get_archive(lab.hass)
    writer = await archive.begin("kitchen", caller="+39123", account_name="My Kitchen",
                                 audio_format=settings["audio_format"])
    pcm = struct.pack("<3200h", *range(3200))
    assert writer.offer(pcm, AudioFormat(16000, frame_ms=20), offset=0)
    message = await writer.finish()
    provider = MailboxServices(lab.hass, archive, {})
    ready = []
    unsubscribe = lab.hass.bus.async_listen(EVENT_VOICEMAIL_TRANSCRIBED, ready.append)
    try:
        await provider.received("kitchen", message)
        await asyncio.wait_for(archive._transcriptions[message["id"]], 5)
        await lab.hass.async_block_till_done()
        assert [event.data for event in ready] == [{"mailbox_id": "kitchen", "message_id": message["id"]}]
        metadata, stream = speech_entity.received[0]
        assert metadata.sample_rate == 16000 and any(stream)
        assert abs(len(stream) - len(pcm)) <= 640
        result = await lab.hass.services.async_call("voip_stack", "get_voicemail", {
            "mailbox": "mailbox-device", "message_id": message["id"],
        }, blocking=True, return_response=True)
        resolved = await media_source.async_resolve_media(lab.hass, result["media_source_id"], None)
        assert resolved.path == Path(result["file_path"])
        assert resolved.path.is_file() and resolved.path.suffix == "." + audio_format
        assert resolved.mime_type.startswith("audio/")
        assert resolved.path.parent == tmp_path / "media" / "VoIP_Stack" / "My Kitchen"
        text = resolved.path.parent / "txt" / (resolved.path.stem + ".txt")
        assert text.read_text() == "A package arrived"
        assert archive.counts("kitchen") == (1, 0)
    finally:
        unsubscribe()


@pytest.mark.parametrize("media_key", ["local", "custom"])
async def test_account_media_source_plays_current_and_legacy_audio(mailbox_lab, tmp_path, media_key):
    from homeassistant.components import media_source
    from homeassistant.components.media_player import BrowseError
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.media_source import async_get_media_source

    hass = mailbox_lab.hass
    base = tmp_path / "media"
    hass.config.media_dirs = {media_key: str(base)}
    assert await async_setup_component(hass, "media_source", {})
    archive = await get_archive(hass)
    source = await async_get_media_source(hass)

    async def browse(identifier=""):
        item = media_source.MediaSourceItem(hass, "voip_stack", identifier, None)
        return await source.async_browse_media(item)

    async def store(account, label="", kind="voicemail"):
        writer = await archive.begin(account, caller="Reception", account_name=label, kind=kind)
        assert writer.offer(struct.pack("<640h", *range(640)), AudioFormat(16000, frame_ms=20), offset=0)
        return await writer.finish()

    assert not (await browse()).children
    assert not (base / "VoIP_Stack").exists()
    empty = await archive.begin("kitchen", account_name="Kitchen")
    assert not (await browse()).children
    assert await empty.finish() is None
    assert not (await browse()).children
    assert not (base / "VoIP_Stack" / "Kitchen").exists()
    current = await store("kitchen", "Kitchen")
    first, = (await browse()).children
    assert first.title == "Kitchen"
    assert [child.title for child in (await browse(first.identifier)).children] == ["Voicemail"]
    previous = await store("kitchen")
    other = await store("bedroom0", "Bedroom")
    recording = await store("kitchen", kind="recording")
    path = archive.segment_path(current["id"], "kitchen")
    assert path.parent == base / "VoIP_Stack" / "Kitchen"
    assert archive.segment_path(other["id"], "bedroom0").parent == base / "VoIP_Stack" / "Bedroom"
    (archive.root / "unmanaged.wav").write_bytes(b"not a message")
    folders = {node.title: node for node in (await browse()).children}
    assert set(folders) == {"Kitchen", "bedroom0"}
    kitchen = folders["Kitchen"]
    categories = {node.title: node for node in (await browse(kitchen.identifier)).children}
    assert set(categories) == {"Voicemail", "Recordings"}
    for kind, expected in (("Voicemail", (current, previous)), ("Recordings", (recording,))):
        files = (await browse(categories[kind].identifier)).children
        assert len(files) == len(expected)
        paths = set()
        for audio in files:
            assert audio.can_play and not audio.can_expand
            resolved = await media_source.async_resolve_media(hass, audio.media_content_id, None)
            assert resolved.mime_type.startswith("audio/")
            paths.add(resolved.path)
        assert paths == {archive.segment_path(message["id"], "kitchen") for message in expected}
    assert archive.counts("kitchen") == (2, 0)
    await archive.delete(current["id"], "kitchen")
    assert len((await browse(categories["Voicemail"].identifier)).children) == 1
    mailbox_lab.runtime.endpoints.update("kitchen", name="Casa")
    renamed = next(child for child in (await browse()).children if child.title == "Casa")
    assert renamed.identifier == kitchen.identifier
    hass.config.language = "it"
    assert [child.title for child in (await browse(renamed.identifier)).children] == [
        "Segreteria", "Registrazioni",
    ]
    legacy = archive.segment_path(previous["id"], "kitchen")
    legacy.unlink()
    legacy.symlink_to(archive.segment_path(other["id"], "bedroom0"))
    assert not (await browse(categories["Voicemail"].identifier)).children
    with pytest.raises(media_source.Unresolvable):
        await source.async_resolve_media(media_source.MediaSourceItem(hass, "voip_stack", "../", None))
    assert [child.title for child in (await browse(renamed.identifier)).children] == ["Registrazioni"]
    await archive.delete(recording["id"], "kitchen")
    assert [child.title for child in (await browse()).children] == ["bedroom0"]
    await archive.delete(other["id"], "bedroom0")
    assert not (await browse()).children
    for invalid in ("../", "unknown", kitchen.identifier + "/../bedroom0"):
        with pytest.raises(BrowseError):
            await browse(invalid)


async def test_media_transcripts_and_messages_follow_the_account_and_permission(mailbox_lab, tmp_path):
    import base64
    from types import SimpleNamespace
    from homeassistant.components import media_source, websocket_api
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.composition.sip_events import HAEventServices
    from custom_components.voip_stack.ha.media.messages import MessageHistory, owner_id
    from custom_components.voip_stack.media_source import async_get_media_source

    lab = mailbox_lab
    hass = lab.hass
    hass.config.language = "it"
    source = await async_get_media_source(hass)
    entry = config_entry(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("voip_stack", "kitchen")})
    account = lab.runtime.endpoints.update("kitchen", device_id=device.id)
    other = lab.runtime.endpoints.get("bedroom0")
    assert owner_id(entry, other) and owner_id(entry, account)
    entity = er.async_get(hass).async_get_or_create("sensor", "voip_stack", "main_inbox",
        device_id=account.device_id, config_entry=entry)
    allowed = {entity.entity_id}
    user = SimpleNamespace(id="viewer", is_active=True, permissions=SimpleNamespace(
        check_entity=lambda identity, policy: identity in allowed and policy == "control"))
    def item(identifier):
        return media_source.MediaSourceItem(hass, "voip_stack", identifier, None)

    async def children(identifier):
        return (await source.async_browse_media(item(identifier))).children

    token = websocket_api.current_connection.set(SimpleNamespace(user=user))
    try:
        assert not await children("")
        event = HAEventServices(hass)
        event.message_received("bedroom0", "kitchen", "text/plain", "Hello <script> & caffè")
        await hass.async_block_till_done()
        assert [node.title for node in await children("")] == ["Kitchen"]
        assert [node.title for node in await children("kitchen")] == ["Messaggi"]
        assert [node.title for node in await children("kitchen/messages")] == ["Ricevuti"]
        received, = await children("kitchen/messages/received")
        assert "Hello" not in received.title
        assert not await children("bedroom0/messages/sent")
        text = await source.async_resolve_media(item(received.identifier))
        xml = base64.b64decode(text.url.split(",", 1)[1]).decode()
        assert "&lt;script&gt; &amp; caffè" in xml and "<script>" not in xml
        # The sender's copy and the recipient's copy survive a new storage instance.
        store = MessageHistory(hass, entry)
        assert len((await store.for_owner(owner_id(entry, other)))["sent"]) == 1
        assert len((await store.for_owner(owner_id(entry, account)))["received"]) == 1
        event.message_received("kitchen", "bedroom0", "text/plain", "Ready")
        await hass.async_block_till_done()
        assert [node.title for node in await children("kitchen/messages")] == ["Ricevuti", "Inviati"]
        sent, = await children("kitchen/messages/sent")
        assert sent.identifier != received.identifier
        archive = await get_archive(hass)
        writer = await archive.begin("kitchen", caller="Reception", account_name="Kitchen")
        assert writer.offer(struct.pack("<640h", *range(640)), AudioFormat(16000, frame_ms=20), offset=0)
        message = await writer.finish()
        assert [node.title for node in await children("kitchen")] == ["Segreteria", "Messaggi"]
        await archive.store_transcription(message["id"], "kitchen", {
            "status": "complete", "language": "it", "text": "Il pacco è arrivato"})
        assert [node.title for node in await children("kitchen")] == ["Segreteria", "Trascrizioni", "Messaggi"]
        transcript, = await children("kitchen/transcripts")
        rendered = await source.async_resolve_media(item(transcript.identifier))
        assert "Il pacco è arrivato" in base64.b64decode(rendered.url.split(",", 1)[1]).decode()
        assert archive.counts("kitchen") == (1, 0)
        allowed.clear()
        assert [node.title for node in await children("kitchen")] == ["Segreteria"]
        for node in (received, transcript, sent):
            with pytest.raises(media_source.Unresolvable):
                await source.async_resolve_media(item(node.identifier))
        allowed.add(entity.entity_id)
        await archive.delete(message["id"], "kitchen")
        assert [node.title for node in await children("kitchen")] == ["Messaggi"]
        with pytest.raises(media_source.Unresolvable):
            await source.async_resolve_media(item(transcript.identifier))
    finally:
        websocket_api.current_connection.reset(token)


async def test_custom_keypad_codes_replace_the_old_digits_and_preserve_named_routes(mailbox_lab):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import entry_runtime_signature
    from custom_components.voip_stack.ha.media.mailbox import resolve_mailbox_route
    from custom_components.voip_stack.pbx.plan.directory import MailboxMode
    from custom_components.voip_stack.pbx.plan.feature_address import FeatureCodes

    lab = mailbox_lab
    hass = lab.hass
    entry = config_entry(hass)
    lab.runtime.endpoints.update("kitchen", extension="0401")
    baseline = entry_runtime_signature(entry)
    custom = FeatureCodes("*71", "*72", "*73")
    hass.config_entries.async_update_entry(entry, data={**entry.data, **custom.as_data()})
    assert entry_runtime_signature(entry) == baseline
    for address, mode in (("*71", MailboxMode.OWN), ("mailbox", MailboxMode.OWN),
                          ("*72", MailboxMode.LOGIN), ("mailbox+0401", MailboxMode.ACCESS),
                          ("mailbox.0401", MailboxMode.ACCESS), ("*730401", MailboxMode.DEPOSIT),
                          ("voicemail+0401", MailboxMode.DEPOSIT), ("voicemail.0401", MailboxMode.DEPOSIT)):
        result = resolve_mailbox_route(hass, address, [], source_endpoint_id="kitchen")
        assert result.entry.mailbox.mode is mode
        if mode is not MailboxMode.LOGIN:
            assert result.entry.mailbox.endpoint_id == "kitchen"
    selection = "012345678901234"
    for address in ("*71*" + selection, "mailbox*" + selection, "Mailbox*" + selection):
        chosen = resolve_mailbox_route(hass, address, [], source_endpoint_id="kitchen").entry.mailbox
        assert (chosen.mode, chosen.endpoint_id, chosen.selection) == (MailboxMode.OWN, "kitchen", selection)
    for invalid in ("mailbox*", "mailbox*1", "mailbox*" + selection + "0", "mailbox*" + selection[:-1] + "a",
                    "*97*" + selection):
        assert resolve_mailbox_route(hass, invalid, [], source_endpoint_id="kitchen") is None
    for old in ("*97", "*98", "*600401", "*73", "sip:mailbox+0401@example.org", "voicemail+0401@example.org"):
        assert resolve_mailbox_route(hass, old, []) is None


@pytest.mark.parametrize("mode", ["speech", "skip", "clear", "failed", "unavailable", "stalled"])
async def test_custom_voicemail_speech_precedes_recording_and_preserves_tone_fallback(mailbox_lab, monkeypatch, mode):
    from homeassistant.components import tts
    from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_settings

    lab = mailbox_lab
    message = "Please leave your message after the tone."
    settings = {"device_id": "mailbox-device", "greeting_text": message}
    await lab.hass.services.async_call("voip_stack", "set_voicemail_settings", settings, blocking=True)
    assert mailbox_settings(lab.hass, "kitchen")["greeting_text"] == message
    if mode == "clear":
        await lab.hass.services.async_call("voip_stack", "set_voicemail_settings",
            {"device_id": "mailbox-device", "clear_greeting": True}, blocking=True)
        assert not mailbox_settings(lab.hass, "kitchen").get("greeting_text")
    if mode == "stalled":
        entry = config_entry(lab.hass)
        timeouts = {**entry.data["service_timeouts"], "voicemail_greeting_timeout": 1.5}
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "service_timeouts": timeouts})
    if mode == "unavailable":
        entry = config_entry(lab.hass)
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {}})
    events = []
    recording = asyncio.Event()

    class Stream:
        def async_set_message(self, text):
            events.append(text)

        async def async_stream_result(self):
            if mode == "failed":
                raise RuntimeError("The speech engine stopped")
            if mode == "stalled":
                await asyncio.Event().wait()
            yield bytes(640)

    def create(hass, entity_id, language, options):
        events.append((entity_id, language))
        return Stream()

    @callback
    def changed(event):
        if event.data.get("event_type") == "voicemail_recording":
            events.append("recording")
            recording.set()

    monkeypatch.setattr(tts, "async_create_stream", create)
    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, changed)
    actions = [*simple_sequence()[:2], {"action": "voip_stack.send_to_voicemail",
        "data": {"mailbox": "mailbox-device", "skip_greeting": mode == "skip"}}]
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions)),
                    "Voicemail greeting", "automation")
    try:
        await script.async_run(context=Context())
        await asyncio.wait_for(recording.wait(), 3)
        assert events == ([("tts.test", "en"), message, "recording"] if mode in {"speech", "failed", "stalled"}
                          else ["recording"])
        assert len(lab.phones[0].invites) == 1
        # The test speech source yields only silence. The L16 peer must
        # receive the actual cue even when the provider fails or hangs.
        packets = []
        while not lab.phones[0].audio.empty():
            raw, _ = lab.phones[0].audio.get_nowait()
            packets.append(rtp.parse_packet(raw))
        assert any(p.payload_type == lab.phones[0].payload_type and any(p.payload) for p in packets)
        lab.phones[0].remote_hangup()
        session = lab.calls.get_session(lab.phones[0].invites[0].header("Call-ID"))
        await asyncio.wait_for(session.terminated.wait(), 3)
    finally:
        unsubscribe()


@pytest.mark.parametrize("saved,ha_language,expected", [
    ("", "it", "it-IT"), ("", "cs", "en-GB"), ("pt-BR", "it", "pt-BR"),
])
async def test_voicemail_voice_prefers_saved_then_ha_then_provider(
    mailbox_lab, custom_integrations, monkeypatch, saved, ha_language, expected,
):
    from types import SimpleNamespace
    from homeassistant.helpers.selector import LanguageSelector
    from custom_components.voip_stack.ha.configuration import voicemail_config

    hass = mailbox_lab.hass
    entry = config_entry(hass)
    hass.config.language = ha_language
    hass.config_entries.async_update_entry(entry, data={**entry.data, "voicemail": {"language": saved}})
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    monkeypatch.setattr(voicemail_config, "voice_engine", lambda *_:
        SimpleNamespace(supported_languages=["pt-BR", "en-GB", "it-IT", "cs-CZ"], default_language="en-GB"))
    form = await hass.config_entries.flow.async_init(
        "voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "voicemail"})
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {"tts_entity_id": "tts.test"})
    selector = form["data_schema"].schema["language"]
    assert isinstance(selector, LanguageSelector)
    assert selector.config["languages"] == ["pt-BR", "en-GB", "it-IT"]
    assert form["data_schema"]({})["language"] == expected
