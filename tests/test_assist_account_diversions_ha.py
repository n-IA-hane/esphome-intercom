"""An internal assistant waits for the account's own mobile diversion to finish."""

import asyncio
import struct

import pytest

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.contacts.model import ContactNumber
from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS

from .test_assist_contact_choices_ha import (
    CELL, book_lab as book_lab, invoke, lab as lab, office as office, publish,
    queue_lab as queue_lab, trunks as trunks, wait_until,
)

pytestmark = [
    pytest.mark.ha,
    pytest.mark.parametrize("trunks", [True], indirect=True),
    # Separate listeners for the colleague's desk and the outgoing line.
    pytest.mark.parametrize("office", [{"line": "work"}], indirect=True),
]


async def hear_new_offer(room, phone, target):
    await asyncio.wait_for(phone.invited.wait(), 2.5)
    assert sip.parse_sip_uri(phone.invites[-1].uri).user == target
    # Ignore audio already waiting in the socket from the previous offer.
    while True:
        try:
            room.caller_audio.recvfrom(4096)
        except BlockingIOError:
            break
    samples = []
    async with asyncio.timeout(.85):
        while len(samples) < 1920:
            raw = await room.hass.loop.sock_recv(room.caller_audio, 4096)
            packet = rtp.parse_packet(raw)
            if any(packet.payload):
                samples.extend(x for x, in struct.iter_unpack(">h", packet.payload))
    crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
    assert 410 <= 16000 * crossings / len(samples) <= 440


@pytest.mark.parametrize("condition", ["always", "busy", "unavailable", "no_answer"])
@pytest.mark.parametrize("outcome", [
    "answer", "busy", "decline", "unavailable", "timeout", "hangup", "deleted", "blocked", "no_line",
])
async def test_assist_waits_for_the_last_personal_destination(office, condition, outcome):
    room = office
    room.hass.config.country = "IT"
    publish(room, [ContactNumber(CELL, label="cell", private=True)], linked=True, directory_only=True)
    number_id = room.store.manual_contact("alex").numbers[0].number_id
    room.runtime.transport_config["default_ringing_timeout"] = 1
    state = {"busy": {"dnd": True}, "unavailable": {"availability": "offline"}}.get(condition, {})
    room.runtime.endpoints.update("bedroom0", **state, policy=PhonePolicy.from_data({
        condition: {"kind": "mobile", "target": number_id}, "ringing_timeout": 1}))
    if outcome == "blocked":
        room.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom0"]
    elif outcome == "deleted":
        room.store.remove_manual(["alex"])
    elif outcome == "no_line":
        for line in room.runtime.trunk_configs.values():
            line["trunk_enabled"] = False

    desk, mobile = room.phones
    desk.auto_answer = mobile.auto_answer = False
    action = asyncio.create_task(invoke(room, "bedroom0"))
    try:
        if condition == "no_answer":
            await hear_new_offer(room, desk, "bedroom0")
        if outcome not in ("blocked", "deleted", "no_line"):
            await hear_new_offer(room, mobile, CELL)
            assert not action.done() and room.session.live
            if outcome == "hangup":
                await room.client.terminate()
                await wait_until(lambda: not room.calls.sessions)
                assert any(request.method == "CANCEL" for request in mobile.requests)
                return
            if outcome != "timeout":
                mobile.final_status = {"busy": 486, "decline": 603, "unavailable": 503}.get(outcome, 200)
                mobile.answer()
        result = await asyncio.wait_for(action, 3)
        assert len(desk.invites) == int(condition == "no_answer")
        assert len(mobile.invites) == int(outcome not in ("blocked", "deleted", "no_line"))
        if outcome == "answer":
            assert result == {"status": "connected"}
            return
        assert result == {"status": "not_answered", "resumed": True}
        assert room.session.control.application.conversation is room.conversation
        assert not room.conversation.detached
        if outcome == "busy":
            # A second explicit request is a new attempt, not a diversion loop.
            mobile.auto_answer = True
            mobile.final_status = 200
            assert await asyncio.wait_for(invoke(room, "bedroom0"), 3) == {"status": "connected"}
            assert len(mobile.invites) == 2
            assert sip.parse_sip_uri(mobile.invites[-1].uri).user == CELL
    finally:
        action.cancel()
        await asyncio.gather(action, return_exceptions=True)
