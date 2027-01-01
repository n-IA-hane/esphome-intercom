"""An automation asks a question on the call it already owns."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import subprocess
from unittest.mock import AsyncMock

from homeassistant.components import conversation as ha_conversation, stt
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
import pytest
import yaml

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.dtmf import build_telephone_event_payload
from custom_components.voip_stack.ha.composition.native_services import register_native_services
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

from .test_assist_repeat_calls_ha import Speech, _install_pipeline
from .test_automation_destinations_ha import finish, speak as announce
from .test_automation_originate_ha import (
    assert_call_resources_released, dial, lab as lab, tts_fixture,
)
from .test_send_dtmf_action_ha import negotiate_phone_events
from .test_sip_capabilities_ha import wait_until
from .test_voicemail_ha import mailbox_lab as mailbox_lab, record_message as record_message

pytestmark = pytest.mark.ha

ANSWERS = [
    {"id": "yes", "sentences": ["sì", "sì grazie", "ok"], "digit": "1"},
    {"id": "no", "sentences": ["no", "no grazie"], "digit": "2"},
]


async def ask(lab, context, **fields):
    return await lab.hass.services.async_call("voip_stack", "ask_question",
        {"message": "Wake up", "answers": ANSWERS, "timeout": .15, "retries": 0, **fields},
        blocking=True, return_response=True, context=context)


async def test_silence_repeats_once_without_ending_the_outgoing_call(lab, monkeypatch, hass_storage):
    await register_native_services(lab.hass)
    conversation = AsyncMock()
    await _install_pipeline(lab.hass, hass_storage, monkeypatch, conversation)
    speech = tts_fixture(monkeypatch, lab)
    ctx = Context()
    token = await dial(lab, ctx)
    try:
        answer = await ask(lab, ctx, retries=1)
        assert answer == {"status": "silence", "id": None, "sentence": "", "digit": "", "attempts": 2}
        assert len(speech.calls) == 2
        conversation.assert_not_called()
        assert lab.calls.get_session(token["call_id"]).live
    finally:
        await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=ctx)
    assert_call_resources_released(lab)


async def test_a_mailbox_cannot_confirm_but_can_still_take_a_message(mailbox_lab, pipeline):
    lab, ctx = mailbox_lab, Context()
    lab.runtime.endpoints.update("bedroom0", availability="offline", policy=PhonePolicy.from_data({
        "unavailable": {"kind": "voicemail", "target": "kitchen"},
    }))
    token = await dial(lab, ctx, destination="bedroom0", return_result=True)
    assert token["answer_type"] == "voicemail"
    try:
        assert await ask(lab, ctx, retries=1) == {
            "status": "silence", "id": None, "sentence": "", "digit": "", "attempts": 0}
        digits = await lab.hass.services.async_call("voip_stack", "wait_for_dtmf",
            {"timeout": .2, "max_digits": 1}, blocking=True, return_response=True, context=ctx)
        assert digits == {"status": "timeout", "digits": ""}
        assert not pipeline.calls
        await announce(lab, ctx, token)
        assert len(pipeline.calls) == 1
    finally:
        await finish(lab, ctx, token)


async def test_remote_bye_during_question_is_a_result(lab, monkeypatch, hass_storage):
    await register_native_services(lab.hass)
    await _install_pipeline(lab.hass, hass_storage, monkeypatch, AsyncMock())
    speech = tts_fixture(monkeypatch, lab, block=True)
    ctx = Context()
    await dial(lab, ctx)
    query = asyncio.create_task(ask(lab, ctx))
    try:
        await asyncio.wait_for(speech.started.wait(), 2)
        lab.phones[0].remote_hangup()
        assert (await asyncio.wait_for(query, 2))["status"] == "hung_up"
        assert speech.cancelled.is_set()
    finally:
        query.cancel()
        await asyncio.gather(query, return_exceptions=True)


@pytest.fixture(scope="module")
def telephone_voice():
    """Feed the real telephone speech gate with the repository's recorded voice."""
    return subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(Path(__file__).parents[1] / "assets/sounds/available.flac"),
        "-f", "s16be", "-ac", "1", "-ar", "16000", "pipe:1",
    ])


@pytest.fixture
async def pipeline(lab, monkeypatch, hass_storage):
    await register_native_services(lab.hass)
    conversation = AsyncMock()
    await _install_pipeline(lab.hass, hass_storage, monkeypatch, conversation)
    yield tts_fixture(monkeypatch, lab)
    ha_conversation.async_prepare_agent.assert_not_called()
    ha_conversation.async_handle_sentence_triggers.assert_not_called()
    conversation.assert_not_called()


@asynccontextmanager
async def outgoing(lab, **fields):
    ctx = Context()
    token = await dial(lab, ctx)
    app = lab.calls.resource_for(token["call_id"], "automation")
    fields.setdefault("timeout", 3)
    query = asyncio.create_task(ask(lab, ctx, **fields))
    try:
        yield ctx, app, query
    finally:
        query.cancel()
        await asyncio.gather(query, return_exceptions=True)
        if app.session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=ctx)
        await asyncio.wait_for(app.session.terminated.wait(), 2)
    assert_call_resources_released(lab)


async def speak(lab, app, audio, done):
    phone = lab.phones[0]
    target = ("127.0.0.1", app.media.local_rtp_port)
    for seq, start in enumerate(range(0, len(audio), 640)):
        packet = rtp.RtpPacket(phone.payload_type, seq, seq * 320, 123, audio[start:start + 640].ljust(640, b"\0"))
        await lab.hass.loop.sock_sendto(phone.rtp_socket, rtp.build_packet(packet), target)
        await asyncio.sleep(.02)
        if done():
            break


@pytest.mark.parametrize(("text", "identity"), [
    ("Sì!", "yes"), ("  SÌ, grazie. ", "yes"), ("OK", "yes"), ("No", "no"),
    ("Non ho detto sì", None), ("Pronto?", None), ("", None),
])
async def test_real_speech_is_transcribed_once_without_invoking_an_agent(
    lab, pipeline, telephone_voice, monkeypatch, text, identity,
):
    original = Speech.async_process_audio_stream

    async def recognize(self, metadata, stream):
        await original(self, metadata, stream)  # Requires non-silent PCM from the real HA pipeline.
        return stt.SpeechResult(text, stt.SpeechResultState.SUCCESS)

    monkeypatch.setattr(Speech, "async_process_audio_stream", recognize)
    # Also exercise a voice-only answer list.
    choices = ([{"id": "yes", "sentences": ["ok"]}] if text == "OK" else ANSWERS)
    async with outgoing(lab, pipeline_id="repeat", answers=choices) as (_, app, query):
        media = app.media
        await wait_until(lambda: media._accepting_input)
        assert len(pipeline.calls) == 1 and pipeline.calls[0][1:3] == ("tts.fixture", "en")
        # SIP playback can open with silent RTP before the prompt.
        received = bytearray()
        async with asyncio.timeout(1):
            while len(received) < len(pipeline.pcm):
                payload = rtp.parse_packet((await lab.phones[0].audio.get())[0]).payload
                if any(payload):
                    received.extend(payload)
        assert received == b"".join(pipeline.pcm[index:index + 2][::-1] for index in range(0, len(pipeline.pcm), 2))
        await speak(lab, app, telephone_voice, query.done)
        result = await asyncio.wait_for(query, 2)
        assert result == {"status": "answered" if identity else "unrecognized", "id": identity,
                          "sentence": text.strip(), "digit": "", "attempts": 1}
        assert media.counters["speech_gate_opens"] == media.counters["pipeline_runs"] == 1
        assert app.session.dtmf_input.active is None and not media._accepting_input
        assert app.session.live and not app.lock.locked()


async def keypress(lab, media, digit, seq=1):
    fmt = media.invite.recv_dtmf_formats[0]
    packet = rtp.RtpPacket(fmt.payload_type, seq, seq * 3200, 123,
        build_telephone_event_payload(digit, duration=800, end=True))
    await lab.hass.loop.sock_sendto(lab.phones[0].rtp_socket, rtp.build_packet(packet),
                                   ("127.0.0.1", media.local_rtp_port))


@pytest.mark.parametrize("digit", ["1", "2"])
async def test_documented_duty_check_returns_explicit_confirmation(lab, pipeline, monkeypatch, digit):
    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers.script import Script, async_validate_actions_config

    text = (Path(__file__).parents[1] / "docs/AUTOMATION_DIALPLAN.md").read_text()
    example = text.split("## Ask for a spoken or keypad confirmation", 1)[1].split("```yaml", 1)[1].split("```", 1)[0]
    sequence = yaml.safe_load(example)["sequence"]
    sequence[0]["data"].update(source_automation="Wakeup-Caller", destination="bedroom0")
    sequence[1]["then"][0]["data"]["message"] = "Wake up"
    config = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence))
    phone = lab.phones[0]
    negotiate_phone_events(phone, monkeypatch, 8000)
    script = Script(lab.hass, config, "Check the duty phone", "script")
    execution = asyncio.create_task(script.async_run(context=Context()))
    try:
        await wait_until(lambda: pipeline.calls or execution.done())
        if execution.done():
            await execution
        app = lab.calls.resource_for(phone.invites[-1].header("Call-ID"), "automation")
        await wait_until(lambda: app.session.dtmf_input.active)
        await keypress(lab, app.media, digit)
        result = await asyncio.wait_for(execution, 3)
        assert result.service_response == {"confirmed": digit == "1", "outcome": "answered"}
    finally:
        await script.async_stop()
        await asyncio.gather(execution, return_exceptions=True)
    assert_call_resources_released(lab)


@pytest.mark.parametrize(("mode", "digit", "identity"), [("rtp", "1", "yes"), ("info", "2", "no"), ("info", "8", None)])
async def test_keypad_uses_the_peer_of_the_same_call(lab, pipeline, monkeypatch, mode, digit, identity):
    phone = lab.phones[0]
    if mode == "rtp":
        negotiate_phone_events(phone, monkeypatch, 8000)
    async with outgoing(lab) as (_, app, query):
        media = app.media
        await wait_until(lambda: media._accepting_input and app.session.dtmf_input.active)
        if mode == "rtp":
            await keypress(lab, media, digit)
        else:
            request = phone.last_request
            phone.transport.sendto(sip.build_request("INFO", sip.contact_target_uri(request), [
                ("Via", f"SIP/2.0/UDP 127.0.0.1:{phone.transport.get_extra_info('sockname')[1]};branch=z9hG4bK-reply"),
                ("From", request.header("To") + ";tag=bedroom"), ("To", request.header("From")),
                ("Call-ID", request.header("Call-ID")), ("CSeq", "2 INFO"),
                ("Content-Type", "application/dtmf-relay")], f"Signal={digit}\r\nDuration=100\r\n".encode()), phone.remote)
        assert await asyncio.wait_for(query, 2) == {
            "status": "answered" if identity else "unrecognized", "id": identity,
            "sentence": "", "digit": digit, "attempts": 1,
        }
        assert not media._accepting_input and not app.session.dtmf_input.active
        assert media.counters["pipeline_runs"] == 0 and not app.lock.locked()


@pytest.mark.parametrize("reason", ["bye", "cancel"])
async def test_hangup_during_listening_is_distinct_from_cancelling_the_action(lab, pipeline, reason):
    async with outgoing(lab) as (ctx, app, query):
        media = app.media
        await wait_until(lambda: media._accepting_input and app.session.dtmf_input.active)
        with pytest.raises(ServiceValidationError, match="action is already running"):
            await ask(lab, ctx)
        if reason == "bye":
            lab.phones[0].remote_hangup()
            assert await asyncio.wait_for(query, 2) == {
                "status": "hung_up", "id": None, "sentence": "", "digit": "", "attempts": 1,
            }
        else:
            query.cancel()
            with pytest.raises(asyncio.CancelledError):
                await query
        assert not media._accepting_input and not app.session.dtmf_input.active
        assert not app.lock.locked()


async def test_greeting_before_the_question_is_not_an_answer(lab, pipeline, telephone_voice, monkeypatch):
    from homeassistant.components import tts

    create = tts.async_create_stream
    release = asyncio.Event()

    def delayed_prompt(*args):
        stream = create(*args)
        original = stream.async_stream_result

        async def hold():
            async for chunk in original():
                await release.wait()
                yield chunk

        stream.async_stream_result = hold
        return stream

    monkeypatch.setattr(tts, "async_create_stream", delayed_prompt)
    async with outgoing(lab, timeout=.2, answers=[{"id": "early", "sentences": ["Hello"]}]) as (_, app, query):
        media = app.media
        await asyncio.wait_for(pipeline.started.wait(), 2)
        await speak(lab, app, telephone_voice, query.done)
        assert not query.done() and not media._accepting_input
        release.set()
        assert (await asyncio.wait_for(query, 2))["status"] == "silence"
        assert not media.counters["pipeline_runs"] and app.session.live


async def test_incoming_contact_uses_the_trigger_and_only_its_call(lab, pipeline):
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution
    from .sip_peer_sockets import bind_media_pair
    from .test_automation_originate_ha import PHONE_PASSWORD
    from .test_peer_trunk_ingress_ha import peer_client

    before = lab.runtime.directory.snapshot()
    audio, control = bind_media_pair()
    with audio, control:
        caller = peer_client("UDP", caller="bedroom0", username="bedroom0", password=PHONE_PASSWORD, host="127.0.0.1")
        caller.audio_rtp_socket = audio
        caller.local_rtp_port = audio.getsockname()[1]
        caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.1", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
        try:
            assert await caller.invite(target="Wakeup-Caller", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
            session = lab.calls.get_session(caller.dialog_ids.call_id)
            assert session.owner == "automation"
            binding = current_execution.set(CallExecution(session.token, {"automation_control": "ha_anchored"}))
            query = asyncio.create_task(ask(lab, Context(), timeout=3))
            try:
                assert await caller.wait_for_final(timeout=3) == "in_call"
                await wait_until(lambda: session.dtmf_input.active)
                assert await caller.send_dtmf_info("1")
                assert await asyncio.wait_for(query, 2) == {
                    "status": "answered", "id": "yes", "sentence": "", "digit": "1", "attempts": 1,
                }
                assert session.live and not session.dtmf_input.active
            finally:
                current_execution.reset(binding)
                query.cancel()
                await asyncio.gather(query, return_exceptions=True)
            await caller.terminate(timeout=1)
            await asyncio.wait_for(session.terminated.wait(), 2)
        finally:
            await caller.close()
    assert lab.runtime.directory.snapshot() == before
    assert_call_resources_released(lab)


async def test_bad_choices_and_invalid_deadlines_fail_before_the_prompt(lab, pipeline):
    import voluptuous as vol

    first = ANSWERS[0]
    for fields in (
        {"message": " "}, {"message": "x" * 4097}, {"answers": []},
        {"answers": [{"id": "", "sentences": ["yes"]}]},
        {"answers": [{"id": "yes", "sentences": []}]},
        {"answers": [{**first, "digit": "12"}]},
        {"answers": [first, {**ANSWERS[1], "digit": "1"}]},
        {"answers": [first, {**ANSWERS[1], "id": "yes"}]},
        {"answers": [first, {**ANSWERS[1], "sentences": ["Sì, grazie!"]}]},
        {"answers": [{**first, "sentences": ["..."]}]},
        {"timeout": .01}, {"timeout": 301}, {"timeout": True}, {"timeout": float("nan")},
        {"retries": -1}, {"retries": 4}, {"retries": 1.5}, {"retries": False},
    ):
        with pytest.raises(vol.Invalid):
            await ask(lab, Context(), **fields)
    assert not pipeline.calls


async def test_only_the_authorized_current_execution_can_ask(lab, pipeline, hass_read_only_user):
    from homeassistant.auth.const import GROUP_ID_USER
    from homeassistant.exceptions import Unauthorized

    await lab.hass.auth.async_update_user(hass_read_only_user, group_ids=[GROUP_ID_USER])
    ctx = Context()
    token = await dial(lab, ctx)
    app = lab.calls.resource_for(token["call_id"], "automation")
    fields = {"call_id": token["call_id"], "expected_generation": token["generation"]}
    try:
        with pytest.raises(Unauthorized):
            await ask(lab, Context(user_id=hass_read_only_user.id), **fields)
        with pytest.raises(ServiceValidationError, match="another automation|Another automation"):
            await ask(lab, Context(), **fields)
        with pytest.raises(ServiceValidationError):
            await ask(lab, ctx, expected_generation=token["generation"] + 1)
        with pytest.raises(ServiceValidationError) as error:
            await ask(lab, ctx, pipeline_id="missing", **fields)
        assert error.value.translation_key == "question_pipeline_unavailable"
        assert not pipeline.calls and app.session.live and not app.lock.locked()
        assert (await ask(lab, ctx, **fields))["status"] == "silence"
    finally:
        await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=ctx)
    assert_call_resources_released(lab)


async def test_a_digit_during_slow_transcription_cancels_only_that_turn(lab, pipeline, telephone_voice, monkeypatch):
    entered, stopped = asyncio.Event(), asyncio.Event()
    original = Speech.async_process_audio_stream

    async def stalled(self, metadata, stream):
        await original(self, metadata, stream)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(Speech, "async_process_audio_stream", stalled)
    phone = lab.phones[0]
    negotiate_phone_events(phone, monkeypatch, 8000)
    async with outgoing(lab) as (ctx, app, query):
        media = app.media
        await wait_until(lambda: media._accepting_input)
        await speak(lab, app, telephone_voice, entered.is_set)
        await asyncio.wait_for(entered.wait(), 1)
        await keypress(lab, media, "1", seq=100)
        assert (await asyncio.wait_for(query, 2))["id"] == "yes"
        assert stopped.is_set() and app.session.dtmf_input.active is None
        assert (await ask(lab, ctx))["status"] == "silence"
        assert not media._accepting_input and app.session.live


async def test_a_provider_failure_does_not_count_as_silence(lab, pipeline, telephone_voice, monkeypatch):
    async def failure(self, metadata, stream):
        return stt.SpeechResult("", stt.SpeechResultState.ERROR)

    monkeypatch.setattr(Speech, "async_process_audio_stream", failure)
    async with outgoing(lab, retries=1) as (_, app, query):
        await wait_until(lambda: app.media._accepting_input)
        await speak(lab, app, telephone_voice, query.done)
        with pytest.raises(ServiceValidationError) as err:
            await asyncio.wait_for(query, 2)
        assert err.value.translation_key == "question_failed"
        assert len(pipeline.calls) == 1


async def test_default_retry_listens_afresh_and_returns_the_second_choice(lab, pipeline, monkeypatch):
    phone = lab.phones[0]
    negotiate_phone_events(phone, monkeypatch, 8000)
    ctx = Context()
    token = await dial(lab, ctx)
    app = lab.calls.resource_for(token["call_id"], "automation")
    fields = {"message": "Wake up", "answers": ANSWERS}
    query = asyncio.create_task(lab.hass.services.async_call("voip_stack", "ask_question", fields,
        blocking=True, return_response=True, context=ctx))
    try:
        for seq, digit in enumerate(("9", "2"), 1):
            await wait_until(lambda: len(pipeline.calls) == seq and app.session.dtmf_input.active)
            await keypress(lab, app.media, digit, seq)
        assert await asyncio.wait_for(query, 2) == {
            "status": "answered", "id": "no", "sentence": "", "digit": "2", "attempts": 2,
        }
        assert not app.session.dtmf_input.active and app.session.live
    finally:
        query.cancel()
        await asyncio.gather(query, return_exceptions=True)
        if app.session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=ctx)
    assert_call_resources_released(lab)
