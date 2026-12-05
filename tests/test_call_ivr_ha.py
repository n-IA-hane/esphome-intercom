"""Keypad interruption crosses real RTP and retains the triggering command."""

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace
import struct

import pytest

from custom_components.voip_stack.pbx.application import ApplicationCall
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .test_automation_call import application as application

pytestmark = pytest.mark.ha


async def test_rtp_dtmf_interrupts_prompt_without_losing_digit_or_ending_call(application):
    app, registry, peer, _released = application
    from custom_components.voip_stack.core.media import negotiator
    offer = app.invite.remote_sdp.replace(b"RTP/AVP 96", b"RTP/AVP 96 101") + b"a=rtpmap:101 telephone-event/8000\r\na=fmtp:101 0-15\r\n"
    events = negotiator.negotiate_dtmf(offer,
        send_clock_rate=app.invite.send_format.rtp_clock_rate,
        receive_clock_rate=app.invite.recv_format.rtp_clock_rate)
    app.invite = replace(app.invite, remote_sdp=offer, dtmf_direction=events)
    registry.set_pending_invite(app.session.call_id, app.invite)
    await app.answer()
    ivr = ApplicationCall(app).menu()
    closed = asyncio.Event()

    async def speech():
        try:
            while True:
                yield struct.pack("<320h", *([1800] * 320))
        finally:
            closed.set()

    playback = asyncio.create_task(ivr.play(speech()))
    try:
        # The existing RTP sender maintains its clock with silence before
        # the prompt is queued. Wait for the first actual prompt packet.
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet(await app.hass.loop.sock_recv(peer, 4096))
                if any(packet.payload):
                    break
        for sequence, end in enumerate((False, True, True)):
            payload = struct.pack("!BBH", 2, (0x80 if end else 0) | 10, 800)
            raw = rtp.build_packet(rtp.RtpPacket(101, sequence, 1234, 991, payload))
            await app.hass.loop.sock_sendto(peer, raw, ("127.0.0.1", app.media.local_rtp_port))
        assert await asyncio.wait_for(playback, 2) is False
        assert closed.is_set()
        assert await ivr.next_digit(timeout=1) == "2"
        assert not ivr.has_digits, "Repeated RFC 4733 end packets are one key press"
        assert app.media.tx_queue.empty()
        assert app.session.live and not app.media.closed.is_set()
    finally:
        await ivr.close()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_prequeued_selection_survives_prompt_and_uses_explicit_terminator(application):
    app, registry, _peer, _released = application
    await app.answer()
    ivr = ApplicationCall(app).menu()
    started = False

    async def speech():
        nonlocal started
        started = True
        yield b"\x00\x00" * 320

    try:
        for digit in "01#2":
            app.handle_dtmf("left", digit, "sip_info")
        assert not await ivr.play(speech())
        assert not started
        assert await ivr.next_digit(timeout=1) == "0"
        assert await ivr.collect(timeout=1) == "1"
        assert await ivr.next_digit(timeout=1) == "2"
    finally:
        await ivr.close()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("terminator", ["", "#"])
async def test_menu_selection_completes_on_pause_with_an_optional_terminator(application, terminator):
    app, registry, _peer, _released = application
    await app.answer()
    ivr = ApplicationCall(app).menu()
    try:
        selected = asyncio.create_task(ivr.collect(timeout=.03, terminator=terminator))
        for digit in "111":
            app.handle_dtmf("left", digit, "sip_info")
            await asyncio.sleep(0)
            assert not selected.done(), "A menu prefix must not consume an extension"
        assert await selected == "111"
    finally:
        await ivr.close()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_pin_policy_requires_confirmation_and_keeps_secret_off_public_bus(application):
    from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT
    from custom_components.voip_stack.ha.composition.application_host import attach_application_policy
    from custom_components.voip_stack.apps.voicemail.menu import MenuSettings, VoicemailMenu

    app, registry, _peer, _released = application
    await app.answer()
    menu = attach_application_policy("voicemail", lambda call: VoicemailMenu(call, None,
        "mailbox", "source", MenuSettings("en", 1, 1, 1, .03)), app.hass, app.session,
        app.invite, app.contact, app.local_ip, previous=app, private_dtmf=True)
    ivr = menu.policy.ivr = menu.call.menu()
    events = []
    remove = app.hass.bus.async_listen(SIP_DTMF_EVENT, lambda event: events.append(event.data))
    try:
        # A private application receives internally; no public event supplies
        # its digits and a pause is not confirmation of a secret.
        for digit in "1234":
            menu.media.on_dtmf("left", digit, "sip_info")
        with pytest.raises(TimeoutError):
            await ivr.collect(timeout=.03, require_terminator=True)
        for digit in "1234#":
            menu.media.on_dtmf("left", digit, "sip_info")
        assert await ivr.collect(timeout=.03, require_terminator=True) == "1234"
        await asyncio.sleep(0)
        assert events == []
    finally:
        remove()
        await ivr.close()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
