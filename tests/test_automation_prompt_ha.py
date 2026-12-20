"""HA keypad prompts share the call's current playback and digit acquisition."""
import asyncio

import pytest
from homeassistant.components import tts
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.dtmf import build_telephone_event_payload
from custom_components.voip_stack.drivers.ws.browser_playback import BrowserPlayback
from custom_components.voip_stack.ha.automation import automation_call
from custom_components.voip_stack.ha.services import services
from custom_components.voip_stack.ha.sip.in_dialog import call_digits
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from tests.terminal_test_inputs import legacy_intent_from
from tests.support.virtual_clock import VirtualClock

from .test_announcement_media_ha import media_file as media_file, wav_audio
from .test_automation_call import application as application
from .test_automation_originate_ha import assert_call_resources_released, dial, lab as lab, tts_fixture
from .test_send_dtmf_action_ha import negotiate_phone_events

pytestmark = pytest.mark.ha

SPEECH = {"message": "Wake up", "tts_entity_id": "tts.test", "language": "en", "options": {"voice": "Sam"}}


async def keypad_action(app):
    await services.async_register_services(app.hass, {"wait_for_dtmf": automation_call.async_wait_for_dtmf})
    context = Context()

    def start(**data):
        return asyncio.create_task(app.hass.services.async_call("voip_stack", "wait_for_dtmf", {
            "call_id": app.session.call_id, "expected_generation": app.session.generation,
            "timeout": 3, **data,
        }, blocking=True, return_response=True, context=context))

    return start


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.005)


async def press(app, digit):
    request = sip.parse_message(sip.build_request("INFO", "sip:666@127.0.0.1", [
        ("Call-ID", app.session.call_id), ("Content-Type", "application/dtmf-relay"),
    ], f"Signal={digit}\r\nDuration=160\r\n".encode()))
    await call_digits(app.hass).handle_sip_info(request, ("127.0.0.1", 5060), "udp")


async def test_first_key_interrupts_real_rtp_output_and_retains_later_digits(application, monkeypatch):
    app, registry, peer, released = application
    stopped = asyncio.Event()

    class Speech:
        def async_set_message(self, message):
            assert message == SPEECH["message"]

        async def async_stream_result(self):
            try:
                while True:
                    yield b"\x80\x01" * 320
            finally:
                stopped.set()

    def create(hass, entity, language, options):
        assert hass is app.hass and entity == "tts.test" and language == "en" and options["voice"] == "Sam"
        return Speech()

    monkeypatch.setattr(tts, "async_create_stream", create)
    start = await keypad_action(app)
    waiting = start(**SPEECH, terminator="#")
    try:
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet(await app.hass.loop.sock_recv(peer, 4096))
                if any(packet.payload):
                    assert packet.payload == b"\x01\x80" * 320
                    break
        acquisition = app.session.dtmf_input.active
        assert acquisition.current and app.media.output_playback.active.current
        await press(app, "0")
        await asyncio.wait_for(stopped.wait(), 1)
        assert not waiting.done() and acquisition.current and app.media.tx_queue.empty()
        for digit in "42#":
            await press(app, digit)
        assert await asyncio.wait_for(waiting, 1) == {"status": "received", "digits": "042"}
        assert not acquisition.current and app.session.dtmf_input.active is None
        assert app.media.output_playback.active is None and not app.lock.locked()
        assert app.session.live
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await asyncio.gather(waiting, return_exceptions=True)
    assert len(released) == 1


async def test_finished_prompt_keeps_listening_without_replaying(application, monkeypatch):
    app, _registry, _peer, _released = application
    stream = tts_fixture(monkeypatch, app)
    start = await keypad_action(app)
    waiting = start(**SPEECH, max_digits=1)
    await asyncio.wait_for(stream.cancelled.wait(), 1)
    await until(lambda: app.media.output_playback.active is None)
    assert not waiting.done() and app.session.dtmf_input.active.current
    await press(app, "4")
    assert await asyncio.wait_for(waiting, 1) == {"status": "received", "digits": "4"}
    assert len(stream.calls) == 1 and app.session.dtmf_input.active is None


@pytest.mark.parametrize("stage", ["answer", "readiness"])
async def test_immediate_digit_skips_generation_even_while_waiting_for_audio(application, monkeypatch, stage):
    app, _registry, _peer, _released = application
    start = await keypad_action(app)
    stream = tts_fixture(monkeypatch, app)
    if stage == "answer":
        answer = app.answer

        async def answer_and_press():
            await answer()
            app.handle_dtmf("left", "7", "sip_info")

        monkeypatch.setattr(app, "answer", answer_and_press)
    else:
        app.playback = BrowserPlayback()
    waiting = start(**SPEECH, max_digits=1)
    if stage == "readiness":
        await until(lambda: app.answered and app.media.output_playback.active is not None)
        await press(app, "7")
    assert await asyncio.wait_for(waiting, 1) == {"status": "received", "digits": "7"}
    assert not stream.calls and app.session.dtmf_input.active is None and app.media.output_playback.active is None


@pytest.mark.parametrize("finish", ["timeout", "hangup", "cancel", "provider", "end-key"])
async def test_prompt_releases_input_and_output_on_every_exit(application, monkeypatch, finish):
    app, registry, _peer, _released = application
    stream = tts_fixture(monkeypatch, app, block=True)
    start = await keypad_action(app)
    if finish == "provider":
        def broken(*args):
            raise RuntimeError("speech unavailable")

        monkeypatch.setattr(tts, "async_create_stream", broken)
    waiting = start(**SPEECH, terminator="#", timeout=.2 if finish == "timeout" else 3)
    if finish == "provider":
        with pytest.raises(ServiceValidationError, match="Keypad prompt failed"):
            await waiting
    else:
        await asyncio.wait_for(stream.started.wait(), 2)
        if finish == "timeout":
            assert await asyncio.wait_for(waiting, 1) == {"status": "timeout", "digits": ""}
        elif finish == "end-key":
            await press(app, "#")
            assert await asyncio.wait_for(waiting, 1) == {"status": "received", "digits": ""}
        else:
            if finish == "hangup":
                await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "remote_hangup"))
            else:
                waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert stream.cancelled.is_set()
    assert app.session.dtmf_input.active is None and app.media.output_playback.active is None
    assert app.media.tx_queue.empty() and not app.lock.locked()
    if finish != "hangup":
        assert app.session.live
        second = start(max_digits=1)
        await until(lambda: app.session.dtmf_input.active is not None)
        await press(app, "8")
        assert await asyncio.wait_for(second, 1) == {"status": "received", "digits": "8"}


@pytest.mark.parametrize("prompt", [False, True])
@pytest.mark.parametrize("deadline", ["total", "inter_digit"])
@pytest.mark.parametrize("early", [False, True])
async def test_keypad_deadline_uses_sip_info_arrival(application, monkeypatch, prompt, deadline, early):
    """The input and the timer can both wake their tasks before the loop resumes."""
    app, registry, _peer, _released = application
    clock = VirtualClock()
    monkeypatch.setattr(registry, "clock", clock)
    stream = tts_fixture(monkeypatch, app, block=True)
    start = await keypad_action(app)
    prefix = "0" if deadline == "inter_digit" else ""
    waiting = start(**(SPEECH if prompt else {}), max_digits=len(prefix) + 1,
                    timeout=5, inter_digit_timeout=2)
    try:
        if prompt:
            await asyncio.wait_for(stream.started.wait(), 1)
        await until(lambda: any(t.when == 5 for t in clock.pending))
        if prefix:
            clock.advance(1)
            await press(app, prefix)
            await until(lambda: any(t.when == 3 for t in clock.pending))
        expires = 3 if prefix else 5
        clock.advance(expires - clock.time() + (-.25 if early else .25))
        await press(app, "7")
        if early:
            clock.advance(.5)
        expected = ({"status": "received", "digits": prefix + "7"} if early
                    else {"status": "timeout", "digits": prefix})
        assert await asyncio.wait_for(waiting, 1) == expected
        assert app.session.live and app.session.dtmf_input.active is None
        assert app.media.output_playback.active is None and not app.lock.locked()
        if prompt:
            assert stream.cancelled.is_set()
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


async def test_outgoing_audio_prompt_interrupted_by_the_negotiated_peer(lab, monkeypatch, media_file, tmp_path):
    media_id, _ = media_file
    (tmp_path / "notice.wav").write_bytes(wav_audio(8)[0])
    phone = lab.phones[0]
    negotiate_phone_events(phone, monkeypatch, 8000)
    context = Context()
    token = await dial(lab, context)
    app = lab.calls.resource_for(token["call_id"], "automation")
    waiting = asyncio.create_task(lab.hass.services.async_call("voip_stack", "wait_for_dtmf", {
        "media": {"media_content_id": media_id, "media_content_type": "audio/wav"},
        "max_digits": 1, "timeout": 3,
    }, blocking=True, return_response=True, context=context))
    async with asyncio.timeout(2):
        while not any(rtp.parse_packet((await phone.audio.get())[0]).payload):
            pass
    assert app.media.output_playback.active.current
    event = app.media.invite.recv_dtmf_formats[0]
    raw = rtp.build_packet(rtp.RtpPacket(event.payload_type, 1, 1000, 123,
        build_telephone_event_payload("8", duration=800, end=True)))
    await lab.hass.loop.sock_sendto(phone.rtp_socket, raw, ("127.0.0.1", app.media.local_rtp_port))
    assert await asyncio.wait_for(waiting, 1) == {"status": "received", "digits": "8"}
    assert app.media.tx_queue.empty() and app.media.output_playback.active is None
    assert app.session.dtmf_input.active is None and app.session.live
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
    assert_call_resources_released(lab)
