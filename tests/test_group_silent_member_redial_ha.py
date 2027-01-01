"""A phone that never answers its INVITE cannot keep any line of the call busy."""

import asyncio
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.drivers.sip.sip_registration_policy import SIP_INVITE_TIMEOUT
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .native_document_test_inputs import DocumentBoundary, ready_audio, until
from .test_automation_originate_ha import assert_call_resources_released
from .test_conference_media_transition_ha import duplex
from .test_native_route_precedence_ha import attach
from .test_queue_call_ha import (lab as lab, queue_document, queue_lab as queue_lab, trunks as trunks,
                                 wait_for_bridge)
from .test_queue_join_waiting_caller_ha import caller_audio, expect_caller_audio

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


async def _ring(lab, client, target="Door phones"):
    status = await client.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if status == "ringing":
        status = await client.wait_for_final(timeout=3)
    return status


@pytest.mark.parametrize("answered", ["at_once", "after_the_silent_invite_expired"])
@pytest.mark.parametrize("ended_by", ["station", "phone", "unanswered"])
async def test_station_can_ring_again_while_a_silent_member_is_still_retired(
    queue_lab, monkeypatch, ended_by, answered,
):
    lab = queue_lab
    sleeping, answering = lab.phones
    lab.roster.append(RosterEntry("Door phones", metadata={
        "group_type": "ring", "members": ["bedroom0", "bedroom1"], "step_timeout": 15}))
    lab.runtime.directory.replace(lab.roster)
    unanswered = []
    receive = sleeping.datagram_received
    monkeypatch.setattr(sleeping, "datagram_received", lambda raw, address: unanswered.append((raw, address)))
    station, audio = await lab.caller()
    again, second_audio = await lab.caller()
    directory = lab.runtime.endpoints
    late = answered != "at_once"
    if late:
        lab.runtime.transport_config[SIP_INVITE_TIMEOUT] = 1
    answering.auto_answer = not late and ended_by != "unanswered"
    ringing = asyncio.create_task(_ring(lab, station))
    try:
        await asyncio.wait_for(answering.invited.wait(), 2)
        await until(lambda: unanswered)
        assert sip.parse_message(unanswered[0][0]).method == "INVITE"
        if late:
            await asyncio.sleep(1.5)
        if ended_by == "unanswered":
            await station.terminate()
            await asyncio.wait_for(ringing, 2)
        else:
            if late:
                answering.answer()
            assert await asyncio.wait_for(ringing, 3) == "in_call"
            first = await wait_for_bridge(lab, station.dialog_ids.call_id)
            await duplex(lab, station, audio, answering, phase=0)
        if ended_by == "station":
            assert await station.terminate() == "remote_hangup"
        elif ended_by == "phone":
            station._ensure_dialog_dispatcher()
            listener = integration_services(lab.hass).get("udp_listener").udp_server.endpoint
            answering.remote_hangup()
            await until(lambda: first.call_id not in listener.active_dialogs)
        answering.auto_answer = True
        ended = lab.hass.loop.time()
        status = await _ring(lab, again)
        assert status == "in_call", (status, again.last_sip_status_code, lab.hass.loop.time() - ended)
        second = await wait_for_bridge(lab, again.dialog_ids.call_id)
        assert directory.require("source").active_call_id == second.call_id
        assert directory.require("bedroom1").active_call_id == second.call_id
        await duplex(lab, again, second_audio, answering, phase=1)
        await again.terminate()
    finally:
        monkeypatch.setattr(sleeping, "datagram_received", receive)
        for raw, address in {sip.parse_message(raw).header("Call-ID"): (raw, address)
                             for raw, address in unanswered}.values():
            sleeping.respond(sip.parse_message(raw), address, 486)
        await asyncio.gather(station.terminate(), again.terminate())
        await asyncio.gather(ringing, return_exceptions=True)
    await until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("late_status", [180, 200])
@pytest.mark.parametrize("ending", ["caller", "expired"])
@pytest.mark.parametrize("route", ["bedroom0", "Door phones", "On call", "401"])
async def test_every_line_is_free_when_an_unanswered_call_ends(
    queue_lab, monkeypatch, route, ending, late_status,
):
    lab = queue_lab
    sleeping, answering = lab.phones
    lab.roster.append(RosterEntry("Door phones", metadata={
        "group_type": "ring", "members": ["bedroom0", "bedroom1"], "step_timeout": 1}))
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 6}))
    lab.runtime.directory.replace(lab.roster)
    if ending == "expired":
        lab.runtime.transport_config[SIP_INVITE_TIMEOUT] = 1
    action = await attach(lab, {"destination": "On call"}, [
        {"action": "voip_stack.forward", "data": {"destination": "Door phones", "ringing_timeout": 1}},
        {"action": "voip_stack.hangup"},
    ], trigger_name="voip_stack.call_received")
    answering.auto_answer = False
    unanswered = []
    receive = sleeping.datagram_received
    monkeypatch.setattr(sleeping, "datagram_received", lambda raw, address: unanswered.append((raw, address)))
    first, _audio = await lab.caller()
    again, second_audio = await lab.caller()
    directory = lab.runtime.endpoints
    lines = [directory.require(name) for name in ("source", "bedroom0", "bedroom1")]
    ringing = asyncio.create_task(_ring(lab, first, route))
    try:
        await until(lambda: unanswered)
        invite, address = unanswered[0]
        assert sip.parse_message(invite).method == "INVITE"
        if ending == "expired" and route != "401":
            await asyncio.wait_for(ringing, 5)
        else:
            await first.terminate()
        await until(lambda: not any(directory.require(line.endpoint_id).active_call_id for line in lines), timeout=1)
        answering.auto_answer = True
        assert await _ring(lab, again, "bedroom1") == "in_call"
        second = await wait_for_bridge(lab, again.dialog_ids.call_id)
        # The sleeping phone wakes up and answers the finished call.
        monkeypatch.setattr(sleeping, "datagram_received", receive)
        sleeping.last_request, sleeping.remote = sip.parse_message(invite), address
        if late_status == 200:
            sleeping.answer()
        else:
            sleeping.respond(sleeping.last_request, address, late_status)
        expected = {"ACK", "BYE"} if late_status == 200 else {"CANCEL"}
        old_call = sleeping.last_request.header("Call-ID")
        await until(lambda: expected <= {item.method for item in sleeping.requests
                                         if item.header("Call-ID") == old_call})
        assert directory.require("source").active_call_id == second.call_id
        assert directory.require("bedroom1").active_call_id == second.call_id
        assert not directory.require("bedroom0").active_call_id
        await duplex(lab, again, second_audio, answering, phase=1)
        assert await again.terminate() == "remote_hangup"
    finally:
        monkeypatch.setattr(sleeping, "datagram_received", receive)
        for raw, address in {sip.parse_message(raw).header("Call-ID"): (raw, address)
                             for raw, address in unanswered}.values():
            sleeping.respond(sip.parse_message(raw), address, 486)
        await asyncio.gather(first.terminate(), again.terminate())
        await asyncio.gather(ringing, return_exceptions=True)
        action.detach()
        await asyncio.gather(*action.tasks, return_exceptions=True)
    await until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


async def _card_talks(lab, document, client, audio):
    """Exchange two distinct levels between a card and a SIP caller."""
    capture = parse_audio_format_token(document.contracts[-1]["tx_format"])
    spoken = audio_ws.encode_audio_frame(struct.pack("<h", 3911) * (capture.nominal_frame_bytes // 2))

    async def speak():
        while True:
            document.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=spoken))
            await asyncio.sleep(capture.frame_ms / 1000)

    speaking = asyncio.create_task(speak())
    try:
        await expect_caller_audio(lab, client, audio, 3911)
    finally:
        speaking.cancel()
        await asyncio.gather(speaking, return_exceptions=True)
    while not document.frames.empty():
        document.frames.get_nowait()
    await caller_audio(lab, client, audio, 2310)
    async with asyncio.timeout(2):
        while True:
            heard = audio_ws.decode_audio_frame(await document.frames.get())
            if any(abs(value - 2310) <= 2 for value in struct.unpack(f"<{len(heard) // 2}h", heard)):
                return


@pytest.mark.parametrize("answered", [False, True], ids=["ringing", "answered"])
async def test_an_account_with_a_card_and_a_silent_phone_is_free_at_once(queue_lab, monkeypatch, answered):
    """The card used to look free while its account still refused calls."""
    lab = queue_lab
    sleeping = lab.phones[0]
    account = lab.runtime.endpoints.require("bedroom0")
    document_id = queue_document(lab, account)
    unanswered = []
    receive = sleeping.datagram_received
    monkeypatch.setattr(sleeping, "datagram_received", lambda raw, address: unanswered.append((raw, address)))
    first, _audio = await lab.caller()
    again, audio = await lab.caller()

    async def answer(session):
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": account.device_id, "media_client_id": document_id, "call_id": session.call_id,
        }, blocking=True, context=lab.context))
        boundary = DocumentBoundary()
        await ready_audio(lab, "bedroom0", document_id, lab.document_tasks, command=command, boundary=boundary)
        await command
        return boundary

    ringing = asyncio.create_task(_ring(lab, first, "bedroom0"))
    try:
        await until(lambda: unanswered)
        if answered:
            old, = lab.calls.sessions.values()
            await answer(old)
            assert await asyncio.wait_for(ringing, 2) == "in_call"
        await first.terminate()
        await until(lambda: not account.active_call_id and not lab.runtime.endpoints.require("bedroom0").active_call_id,
                    timeout=1)
        offered = len(unanswered)
        ringing = asyncio.create_task(_ring(lab, again, "bedroom0"))
        await until(lambda: len(unanswered) > offered)
        current = next(session for session in lab.calls.sessions.values() if session.live)
        document = await answer(current)
        assert await asyncio.wait_for(ringing, 2) == "in_call"
        # The sleeping phone wakes up and answers the finished call.
        monkeypatch.setattr(sleeping, "datagram_received", receive)
        invite, address = unanswered[0]
        sleeping.last_request, sleeping.remote = sip.parse_message(invite), address
        sleeping.answer()
        old_call = sleeping.last_request.header("Call-ID")
        await until(lambda: {"ACK", "BYE"} <= {item.method for item in sleeping.requests
                                               if item.header("Call-ID") == old_call})
        assert lab.runtime.endpoints.require("bedroom0").active_call_id == current.call_id
        await _card_talks(lab, document, again, audio)
        assert await again.terminate() == "remote_hangup"
    finally:
        monkeypatch.setattr(sleeping, "datagram_received", receive)
        for raw, address in {sip.parse_message(raw).header("Call-ID"): (raw, address)
                             for raw, address in unanswered}.values():
            sleeping.respond(sip.parse_message(raw), address, 486)
        await asyncio.gather(first.terminate(), again.terminate())
        await asyncio.gather(ringing, return_exceptions=True)
    await until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


async def test_a_card_can_call_again_while_a_silent_phone_is_still_retired(queue_lab, monkeypatch):
    lab = queue_lab
    sleeping, answering = lab.phones
    answering.auto_answer = True
    card = PhoneEndpoint(endpoint_id="card", name="Card", username="card", device_id="card-device",
                         kind=EndpointKind.BROWSER, availability="available")
    lab.runtime.endpoints.register(card)
    document_id = queue_document(lab, card)
    unanswered = []
    receive = sleeping.datagram_received
    monkeypatch.setattr(sleeping, "datagram_received", lambda raw, address: unanswered.append((raw, address)))

    def call(destination):
        return asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": card.device_id, "destination": destination, "media_client_id": document_id,
        }, blocking=True, context=lab.context))

    def hang_up():
        return asyncio.create_task(lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": card.device_id}, blocking=True, context=lab.context))

    commands = [call("bedroom0")]
    try:
        await until(lambda: unanswered)
        commands.append(hang_up())
        await until(lambda: not lab.runtime.endpoints.require("card").active_call_id, timeout=1)
        commands.append(call("bedroom1"))
        async with asyncio.timeout(2):
            await ready_audio(lab, "card", document_id, lab.document_tasks, command=commands[-1])
            await commands[-1]
        await until(lambda: any(session.live and session.answer_committed
                                for session in lab.calls.sessions.values()))
        assert lab.runtime.endpoints.require("bedroom1").active_call_id
        commands.append(hang_up())
    finally:
        monkeypatch.setattr(sleeping, "datagram_received", receive)
        for raw, address in {sip.parse_message(raw).header("Call-ID"): (raw, address)
                             for raw, address in unanswered}.values():
            sleeping.respond(sip.parse_message(raw), address, 486)
        await asyncio.gather(*commands, return_exceptions=True)
    await until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
