"""Automation calls use the same phone contacts and typed mailbox destinations."""

import asyncio
import wave

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_RECEIVED
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .native_document_test_inputs import answer_call, drain_tasks, register_documents, until
from .test_automation_originate_ha import assert_call_resources_released, dial, lab as lab, tts_fixture
from .test_announcement_media_ha import media_file as media_file
from .test_voicemail_ha import mailbox_lab as mailbox_lab

pytestmark = pytest.mark.ha


async def speak(lab, context, result):
    await lab.hass.services.async_call("voip_stack", "tts_say", {
        "call_id": result["call_id"], "expected_generation": result["generation"],
        "message": "Wake up", "tts_entity_id": "tts.test"}, blocking=True, context=context)


async def finish(lab, context, result):
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "call_id": result["call_id"], "expected_generation": result["generation"]},
        blocking=True, context=context)
    await lab.hass.async_block_till_done()
    assert_call_resources_released(lab)


@pytest.mark.parametrize("route", ["document", "mixed", "group"])
async def test_automation_calls_document(lab, hass_admin_user, monkeypatch, route):
    context = Context()
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.configuration.store import config_entry

    document = "desk-document-automation"
    if route == "mixed":
        phone = lab.runtime.endpoints.require("bedroom0")
    else:
        phone = PhoneEndpoint("desk", "Desk", username="desk", kind=EndpointKind.SIP_ACCOUNT,
            device_id="device-desk", availability="available", capabilities=frozenset({"audio"}))
        lab.hass.config_entries.async_add_subentry(config_entry(lab.hass), ConfigSubentry(subentry_type="phone",
            title=phone.name, unique_id="phone:desk", data={"kind": "sip_account", "name": phone.name, "username": "desk"}))
    source = next(row for row in lab.roster if row.id == "Wakeup-Caller")
    owner = await register_documents(lab, (phone,), hass_admin_user, (document,))
    lab.roster.append(source)
    target = phone.username
    if route == "group":
        target = "Team"
        lab.roster.append(RosterEntry(target, name=target, metadata={"group_type": "ring",
            "members": ["bedroom0", phone.username], "ring_policy": {"step_timeout": 2}}))
    lab.phones[0].auto_answer = False
    lab.runtime.directory.replace(lab.roster)
    tts_fixture(monkeypatch, lab)
    command = asyncio.create_task(dial(lab, context, destination=target, answer_timeout=4))
    tasks = [command]
    try:
        await until(lambda: _account_state(lab.hass, phone.endpoint_id)["state"] == "ringing", command=command)
        if route != "document":
            await until(lab.phones[0].invited.is_set, command=command)
        session = lab.calls.get_session(_account_state(lab.hass, phone.endpoint_id)["call_id"])
        audio = await answer_call(lab, session, phone, document, owner, tasks, accept_video=False)
        result = await command
        assert result["call_id"] == session.call_id
        if route != "document":
            await until(lambda: any(r.method == "CANCEL" for r in lab.phones[0].requests))
        with pytest.raises(ServiceValidationError):
            await speak(lab, Context(), result)
        await speak(lab, context, result)
        # The document renderer resamples the 16 kHz TTS stream to 48 kHz.
        frames = [memoryview(decode_audio_frame(audio.socket.frames.get_nowait())).cast("h")
            for _ in range(audio.socket.frames.qsize())]
        assert any(frame and max(abs(sample - 384) for sample in frame) <= 2 for frame in frames)
        if route == "document":
            await finish(lab, context, result)
        else:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phone.device_id, "call_id": session.call_id, "expected_generation": session.generation},
                blocking=True, context=owner)
            await lab.hass.async_block_till_done()
            assert_call_resources_released(lab)
    finally:
        await drain_tasks(tasks)


async def test_automation_calls_group_first_answer_receives_pcm(lab, monkeypatch):
    lab.roster.append(RosterEntry("Team", name="Team", metadata={"group_type": "ring",
        "members": ["bedroom0", "bedroom1"], "ring_policy": {"step_timeout": 2}}))
    lab.runtime.directory.replace(lab.roster)
    context = Context()
    tts_fixture(monkeypatch, lab)
    for phone in lab.phones:
        phone.auto_answer = False
    command = asyncio.create_task(dial(lab, context, destination="Team", answer_timeout=4))
    try:
        await until(lambda: all(p.invited.is_set() for p in lab.phones), command=command)
        lab.phones[1].answer()
        result = await command
        await until(lambda: any(r.method == "CANCEL" for r in lab.phones[0].requests))
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        await speak(lab, context, result)
        peer = lab.phones[1]
        assert any(b"\x01\x80" * 20 in rtp.parse_packet(peer.audio.get_nowait()[0]).payload
            for _ in range(peer.audio.qsize()))
        await finish(lab, context, result)
    finally:
        await drain_tasks([command])


async def test_automation_calls_offline_mailbox_with_tts(mailbox_lab, monkeypatch):
    lab = mailbox_lab
    lab.runtime.endpoints.update("kitchen", extension="3000", availability="offline")
    stream = tts_fixture(monkeypatch, lab)
    context = Context()
    saved = []
    unsubscribe = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, saved.append)
    try:
        result = await dial(lab, context, destination="voicemail+3000")
        await speak(lab, context, result)
        await finish(lab, context, result)
        assert len(saved) == 1 and saved[0].data["mailbox_id"] == "kitchen"
        archive = await get_archive(lab.hass)
        message, = archive.list("kitchen")
        assert message["caller"] == "Wakeup-Caller"
        assert not any(p.invites for p in lab.phones)
        with wave.open(str(archive.segment_path(message["id"], "kitchen"))) as audio:
            assert stream.pcm in audio.readframes(audio.getnframes())
    finally:
        unsubscribe()


async def test_automation_implicit_media_file_to_mailbox(mailbox_lab, media_file):
    lab = mailbox_lab
    reference, expected = media_file
    context = Context()
    await dial(lab, context, destination="voicemail.kitchen")
    await lab.hass.services.async_call("voip_stack", "play_media", {
        "media": {"media_content_id": reference, "media_content_type": "audio/wav"}},
        blocking=True, context=context)
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
    await lab.hass.async_block_till_done()
    archive = await get_archive(lab.hass)
    message, = archive.list("kitchen")
    with wave.open(str(archive.segment_path(message["id"], "kitchen"))) as audio:
        assert audio.readframes(audio.getnframes()) == expected
    assert_call_resources_released(lab)


@pytest.mark.parametrize("target", ["mailbox+kitchen", "voicemail.bedroom0"])
async def test_automation_cannot_read_or_deposit_to_disabled_mailbox(mailbox_lab, target):
    lab = mailbox_lab
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), destination=target)
    await lab.hass.async_block_till_done()
    assert not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)


async def test_automation_mailbox_removal_stops_deposit_without_notification(mailbox_lab, monkeypatch):
    from custom_components.voip_stack.ha.media.mailbox import async_remove_mailbox

    lab = mailbox_lab
    context = Context()
    tts_fixture(monkeypatch, lab)
    saved = []
    unsubscribe = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, saved.append)
    try:
        result = await dial(lab, context, destination="voicemail.kitchen")
        await speak(lab, context, result)
        await async_remove_mailbox(lab.hass, "kitchen")
        await lab.hass.async_block_till_done()
        assert not saved
        assert not (await get_archive(lab.hass)).list("kitchen")
        assert_call_resources_released(lab)
    finally:
        unsubscribe()


async def test_registered_sip_winner_retires_group_document(lab, hass_admin_user, monkeypatch):
    context = Context()
    phone = lab.runtime.endpoints.require("bedroom1")
    source = next(row for row in lab.roster if row.id == "Wakeup-Caller")
    await register_documents(lab, (phone,), hass_admin_user, ("desk-group-document",))
    lab.roster.extend([source, RosterEntry("Team", name="Team", metadata={"group_type": "ring",
        "members": ["bedroom0", "bedroom1"], "ring_policy": {"step_timeout": 2}})])
    lab.runtime.directory.replace(lab.roster)
    tts_fixture(monkeypatch, lab)
    for peer in lab.phones:
        peer.auto_answer = False
    command = asyncio.create_task(dial(lab, context, destination="Team", answer_timeout=4))
    try:
        await until(lambda: all(peer.invited.is_set() for peer in lab.phones) and
            _account_state(lab.hass, phone.endpoint_id)["state"] == "ringing", command=command)
        lab.phones[0].answer()
        result = await command
        assert _account_state(lab.hass, phone.endpoint_id)["state"] == "idle"
        assert not phone.active_call_id
        await speak(lab, context, result)
        lab.phones[0].remote_hangup()
        await until(lambda: not lab.calls.sessions)
        await lab.hass.async_block_till_done()
        assert_call_resources_released(lab)
    finally:
        await drain_tasks([command])


async def test_automation_mailbox_stops_at_recording_limit(mailbox_lab, monkeypatch):
    lab = mailbox_lab
    context = Context()
    result = await dial(lab, context, destination="voicemail.kitchen")
    tts_fixture(monkeypatch, lab)
    await speak(lab, context, result)
    await until(lambda: not lab.calls.sessions, timeout=4)
    await lab.hass.async_block_till_done()
    assert len((await get_archive(lab.hass)).list("kitchen")) == 1
    assert_call_resources_released(lab)


async def test_non_admin_cannot_originate_automation_call(mailbox_lab, hass_admin_user):
    from homeassistant.exceptions import Unauthorized

    lab = mailbox_lab
    from homeassistant.auth.const import GROUP_ID_USER
    hass_user = await lab.hass.auth.async_create_user("Caller", group_ids=[GROUP_ID_USER])
    assert not hass_user.is_admin
    with pytest.raises(Unauthorized):
        await dial(lab, Context(user_id=hass_user.id), destination="voicemail.kitchen")
    assert_call_resources_released(lab)


@pytest.mark.parametrize("kind", ["conference", "queue", "paging"])
async def test_automation_cannot_impersonate_account_for_live_applications(lab, kind):
    metadata = ({"group_type": "conference", "members": ["bedroom0", "bedroom1"],
        "ring_policy": {"step_timeout": 2}} if kind == "conference" else
        {"virtual_endpoint": kind, "queue_id": "Team", "paging_group_id": "Team"})
    lab.roster.append(RosterEntry("Team", name="Team", metadata=metadata))
    lab.runtime.directory.replace(lab.roster)
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), destination="Team")
    assert not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)
