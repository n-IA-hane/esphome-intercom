"""An answered caller must hear the actual progress of an Assist transfer."""

import asyncio
import struct
from types import SimpleNamespace

import pytest
from homeassistant.components.conversation.agent_manager import async_converse

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.pbx.contacts.model import ContactNumber
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from .test_assist_contact_choices_ha import (
    book_lab as book_lab, lab as lab, office as office, publish, queue_lab as queue_lab, trunks as trunks,
)
from .test_sip_audio_conference_ha import isolated_room as isolated_room

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.mark.parametrize("name,answer,voice", [
    ("Chiara", True, "tts"), ("Maurizio", False, "off"), ("Chiara", True, "off"),
    ("Chris", True, "streaming"),
])
async def test_caller_hears_transfer_before_colleague_answers(isolated_room, office, monkeypatch, name, answer, voice):
    from custom_components.voip_stack.ha.assist import assist_pipeline

    phone = office.phones[0]
    phone.auto_answer = False
    office.runtime.endpoints.update("bedroom0", name=name + " Example", extension="205")
    publish(office, [ContactNumber("205", label="work", preferred=True)],
            name=name + " Example", linked=True, directory_only=True)
    office.runtime.transport_config['default_ringing_timeout'] = 2
    utterances = []

    async def speak(self, message, *_args, **kwargs):
        utterances.append(message)
        yield struct.pack("<h", 7111) * 1600

    pipeline = SimpleNamespace(tts_engine="tts.test" if voice != "off" else None, tts_voice=None,
                               tts_language="it", language="it")
    monkeypatch.setattr(assist_pipeline, "configured_pipeline", lambda *_: pipeline)
    monkeypatch.setattr(assist_pipeline, "speech_stream", speak)
    office.hass.config.country = "IT"
    if voice == "streaming":
        async def already_speaking():
            yield struct.pack("<h", 7111) * 16000

        app = office.session.control.application
        app.media.output_playback.start(app, already_speaking, name="agent-speaking")
    command = asyncio.create_task(async_converse(office.hass, "Passami " + name, None, office.context, language="it"))
    try:
        offered = asyncio.create_task(phone.invited.wait())
        try:
            await asyncio.wait((offered, command), timeout=2, return_when=asyncio.FIRST_COMPLETED)
            assert not command.done(), command.result().response.speech
            assert offered.done()
        finally:
            offered.cancel()
            await asyncio.gather(offered, return_exceptions=True)
        frames = []
        async with asyncio.timeout(1.5):
            while len(frames) < 12 + (50 if voice == "streaming" else 0):
                raw = await office.hass.loop.sock_recv(office.caller_audio, 4096)
                frame = struct.unpack(">320h", rtp.parse_packet(raw).payload)
                # The caller also receives silence while HA parses the sentence.
                if frames or any(frame):
                    frames.append(frame)
        ringing = [sample for block in frames if 0 < max(block) < 3000 for sample in block]
        assert len(ringing) >= 320 * 5, "No ringback reached the caller during the SIP 180"
        crossings = sum(a <= 0 < b for a, b in zip(ringing, ringing[1:]))
        assert 410 <= crossings * 16000 / len(ringing) <= 440
        if voice == "tts":
            assert len(utterances) == 1 and name in utterances[0]
            assert any(7111 in block for block in frames)
        else:
            assert not utterances
            if voice == "streaming":
                assert sum(7111 in block for block in frames) == 50
        assert not command.done()
        if answer:
            phone.answer()
        await asyncio.wait_for(command, 4)
        assert len(phone.invites) == 1
        assert office.conversation.detached == answer
        if not answer:
            application = office.session.control.application
            assert application.conversation is office.conversation
            assert application.media.output_playback.active is None
            assert office.session.metadata["assist_transfer_result"] == "not_answered"
    finally:
        command.cancel()
        await asyncio.gather(command, return_exceptions=True)


async def test_opening_has_no_artificial_status_or_resume_step(office):
    actions = {t.action for t in current_call_tools(office.hass, office.context)}
    assert "transfer" in actions
    assert actions.isdisjoint({"status", "resume"})
