"""Follow the same caller through a queue, optional automation, group and receptionist."""

import asyncio
from dataclasses import replace
from itertools import product
import socket
import struct

from homeassistant.helpers.llm import ToolInput
import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from custom_components.voip_stack.ha.configuration.queue_config import new_queue_defaults
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .test_assist_profiles_ha import (
    call_context, conversations as conversations, provider as provider, custom_integration_path as custom_integration_path,
    lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until,
)
from .test_automation_originate_ha import assert_call_resources_released
from .test_native_route_precedence_ha import attach
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_sip_audio_conference_ha import isolated_room as isolated_room
from .support.virtual_clock import VirtualClock

pytestmark = [pytest.mark.ha, pytest.mark.slow, pytest.mark.parametrize("trunks", [True], indirect=True)]


def journeys():
    """Only enumerate reachable branches. An answer terminates the search."""
    unstaffed = ("logged_out", "paused", "dnd", "offline")
    waiting = ("busy", "timeout")
    failed_group = ("empty", "busy", "offline", "dnd", "timeout", "refuse")
    transfer = ("connect", "return", "no_answer", "hangup")
    for origin in ("trunk", "extension"):
        yield origin, "answered", False, "skipped", "skipped"
        for queue, automation in product(unstaffed + waiting, (False, True)):
            yield origin, queue, automation, "answer", "skipped"
            for group, last in product(failed_group, transfer):
                yield origin, queue, automation, group, last


async def call_source(room, origin):
    if origin == "extension":
        caller, audio = await room.caller()
        return caller, audio, "401"
    bind_peer(room)
    room.runtime.trunk_configs["remote"].update(
        trunk_did_blocks=[{"prefix": "009900", "digits": 2, "extension_prefix": "4"}],
        trunk_did_exceptions=[{"number": "00990044", "destination": "Reception"}])
    caller = peer_client("UDP", caller="+390123456789")
    caller.transport, caller.protocol = await room.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.7", 0))
    audio.setblocking(False)
    caller.local_rtp_port = audio.getsockname()[1]
    return caller, audio, "00990044"


async def arrange(room, queue, automation, group):
    agent, desk = room.phones
    agent.auto_answer = queue == "answered"
    desk.auto_answer = group in ("busy", "answer", "refuse")
    desk.final_status = {"busy": 486, "refuse": 603}.get(group, 200)
    endpoints = room.runtime.endpoints
    for target, state in (("bedroom0", queue), ("bedroom1", group)):
        if state == "offline":
            endpoints.update(target, availability="offline")
        elif state == "dnd":
            endpoints.update(target, dnd=True)
    if queue == "busy":
        endpoints.claim_call("bedroom0", "unrelated")

    room.roster.append(RosterEntry("Dispatch", extension="1010", ha_bridge=True, metadata={
        "group_type": "ring", "members": [] if group == "empty" else ["bedroom1"],
        "step_timeout": 1, "ring_timeout": 1, "fallback_destination": "404"}))
    room.roster.append(RosterEntry("Duty", extension="2000", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 2, "fallback_destination": "404"}))
    room.runtime.directory.replace(room.roster)
    manager, key = room.manager, room.identity
    manager.definitions[key] = replace(manager.definitions[key], members=("bedroom0",))
    manager.agent_states[key] = {"bedroom0": queue if queue in ("logged_out", "paused") else "available"}
    fallback = "Duty" if automation else "Dispatch"
    manager.policies[key] = replace(manager.policy(key), **new_queue_defaults(), max_wait=.45,
        ring_timeout=0, waiting_tone=True, fallback_no_agents=fallback, fallback_timeout=fallback)
    if automation:
        return await attach(room, {"destination": "Duty"}, [
            {"action": "voip_stack.forward", "data": {"destination": "Dispatch", "on_failure": "resume"}}
        ], trigger_name="voip_stack.call_received")
    return None


def assert_one_offer(requests, *, cancelled):
    """Only identical UDP retransmissions belong to the same offer."""
    invite, = {r for r in requests if r.method == "INVITE"}
    if cancelled:
        cancel, = {r for r in requests if r.method == "CANCEL"}
        assert cancel.header("Call-ID") == invite.header("Call-ID")
        assert cancel.header("Via") == invite.header("Via")


async def enter_queue(room, caller, target, queue):
    """Drive the queue deadline separately from the SIP and audio clocks."""
    if queue in ("timeout", "answered"):
        clock = VirtualClock()
        room.manager.clock = clock.time
    result = await caller.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=room.runtime.transport_config["sip_port"], timeout=5)
    if result in ("ringing", "progress"):
        result = await caller.wait_for_final(timeout=5)
    assert result == "in_call"
    if queue == "timeout":
        agent = room.phones[0]
        await asyncio.wait_for(agent.invited.wait(), 2)
        clock.advance(room.manager.policy(room.identity).max_wait)
        await wait_until(lambda: any(r.method == "CANCEL" for r in agent.requests))
        assert_one_offer(agent.requests, cancelled=True)


async def receptionist_transfer(room, session, caller, audio, last):
    """The former operator becomes reachable again when the receptionist tries them."""
    conversation = session.control.application.conversation
    tools = current_call_tools(room.hass, conversation.context, telephone_only=True)
    transfer = next(t for t in tools if t.action == "transfer")
    identity = room.conversations[conversation.context.id][1]
    room.runtime.endpoints.release_call("bedroom0", "unrelated")
    room.runtime.endpoints.update("bedroom0", availability="available", dnd=False)
    room.runtime.transport_config["default_ringing_timeout"] = 1
    agent = room.phones[0]
    agent.auto_answer = False
    agent.invited.clear()
    before = len(agent.requests)
    request = ToolInput(transfer.name, {"destination": "bedroom0"})
    action = asyncio.create_task(transfer.async_call(room.hass, request, call_context(conversation.context)))
    try:
        await asyncio.wait_for(agent.invited.wait(), 2)
        assert not action.done()
        # Ignore packets already in the socket from the preceding group. A
        # subsequent real 180 must be audible on the already answered dialog.
        while True:
            try:
                audio.recvfrom(4096)
            except BlockingIOError:
                break
        samples = []
        async with asyncio.timeout(.9):
            while len(samples) < 1600:
                raw = await room.hass.loop.sock_recv(audio, 4096)
                packet = rtp.parse_packet(raw)
                if any(packet.payload):
                    samples.extend(x for x, in struct.iter_unpack(">h", packet.payload))
        crossings = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
        assert 410 <= 16000 * crossings / len(samples) <= 440
        if last == "hangup":
            await caller.terminate()
            await wait_until(lambda: not room.calls.sessions)
            assert_one_offer(agent.requests[before:], cancelled=True)
            return
        if last != "no_answer":
            agent.final_status = 200 if last == "connect" else 486
            agent.answer()
        result = await asyncio.wait_for(action, 3)
        assert_one_offer(agent.requests[before:], cancelled=last == "no_answer")
        if last == "connect":
            assert result.data == {"status": "connected"}
            await wait_for_bridge(room, session.call_id)
        else:
            assert result.data == {"status": "not_answered", "resumed": True}
            assert session.control.application.conversation is conversation
            assert room.conversations[conversation.context.id][1] == identity
    finally:
        action.cancel()
        await asyncio.gather(action, return_exceptions=True)


@pytest.mark.parametrize("origin,queue,automation,group,last", journeys())
async def test_queue_journey(isolated_room, conversations, origin, queue, automation, group, last):
    room = conversations
    assert room is isolated_room
    room.hass.config.country = "IT"
    native = await arrange(room, queue, automation, group)
    caller, audio, target = await call_source(room, origin)
    try:
        await enter_queue(room, caller, target, queue)
        call_id = caller.dialog_ids.call_id
        if queue == "answered" or group == "answer":
            await wait_for_bridge(room, call_id)
            assert room.phones[int(group == "answer")].answered.is_set()
            assert not room.conversations
            return
        async with asyncio.timeout(5):
            while not room.conversations and room.calls.get_session(call_id):
                await asyncio.sleep(.01)
        session = room.calls.get_session(call_id)
        assert session and room.conversations and session.routing_origin.ingress == origin
        assert session.control.application.telephone_agent is not None
        assert not room.manager.reservations and not room.manager.waiting
        assert len(set(room.phones[0].invites)) == int(queue == "timeout")
        assert len(set(room.phones[1].invites)) == int(group in ("busy", "refuse", "timeout"))
        if native is not None:
            assert len(native.snapshots) == 1
        await receptionist_transfer(room, session, caller, audio, last)
    finally:
        if native is not None:
            native.detach()
        if caller.dialog:
            await caller.terminate()
        await caller.close()
        audio.close()
        await wait_until(lambda: not room.calls.sessions)
        assert not room.manager.reservations
        if queue == "busy" and group == "answer":
            # The unrelated call has to survive this one. Release only the
            # simulated claim we put on the operator before checking cleanup.
            assert room.runtime.endpoints.release_call("bedroom0", "unrelated")
        assert_call_resources_released(room)
