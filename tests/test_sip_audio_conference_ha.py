"""Exercise the process-owned mixer through the real HA conference routes."""

import asyncio
import ctypes
import os
import re
import struct
import sys
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
from custom_components.voip_stack.ha.composition.conference import conference_manager
from custom_components.voip_stack.ha.composition.integration import _audio_failed
from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .native_document_test_inputs import begin_call, register_documents, until
from .test_automation_originate_ha import assert_call_resources_released
from .test_conference_media_transition_ha import duplex
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.fixture
async def isolated_room(queue_lab):
    runtime = queue_lab.runtime
    engine = runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(runtime, legs))
    try:
        await engine.start()
        assert engine.process.pid != os.getpid()
        yield queue_lab
    finally:
        await engine.close()
        runtime.media_streams.engine = None


def _group(runtime, source, members):
    group = RosterEntry("Process conference", ha_bridge=True, metadata={
        "group_type": "conference", "members": [source, *members], "ring_members": members})
    runtime.roster.append(group)
    runtime.runtime.directory.replace(runtime.roster)
    return group.display_name


async def _room(runtime, name, count):
    manager = conference_manager(runtime.hass, local_ip="127.0.0.1")
    await until(lambda: name in manager.rooms and len(manager.rooms[name].legs) == count)
    room = manager.rooms[name]
    assert room._task is None
    assert room._audio.process is runtime.runtime.media_streams.engine.process
    return room


async def _busy_parent(runtime, audio, phone):
    # Keep sending a distinct audio sample on the already negotiated socket
    # in an independent interpreter. Only the test peer sends from this FD.
    peer_port = int(re.search(rb"m=audio (\d+)", phone.invites[-1].body)[1])
    fd = phone.rtp_socket.fileno()
    peer = await asyncio.create_subprocess_exec(sys.executable, "-B", "-c", """
import socket, struct, sys, time
fd, port, pt = map(int, sys.argv[1:])
with socket.socket(fileno=fd) as sock:
    start = time.monotonic()
    for i in range(65):
        packet = struct.pack("!BBHII", 128, pt, 112+i, 32000+(12+i)*320, 0x4147454E)
        sock.sendto(packet + struct.pack("!h", 3612)*320, ("127.0.0.1", port))
        time.sleep(max(0, start+(i+1)*.02-time.monotonic()))
""", str(fd), str(peer_port), str(phone.payload_type), pass_fds=(fd,))
    try:
        expected = struct.pack("!h", 3612) * 320
        async with asyncio.timeout(2):
            while True:
                first = rtp.parse_packet(await runtime.hass.loop.sock_recv(audio, 4096))
                if first.payload == expected:
                    break
        # PyDLL keeps this interpreter's GIL through the whole native sleep.
        # Drain the peer socket before the HA loop can execute a single tick.
        assert ctypes.PyDLL(None).usleep(1_000_000) == 0
        packets = []
        with pytest.raises(BlockingIOError):
            while True:
                packets.append(rtp.parse_packet(audio.recv(4096)))
        assert sum(packet.payload == expected for packet in packets) >= 40
        for previous, packet in zip([first, *packets], packets):
            assert packet.ssrc == first.ssrc
            assert packet.sequence == (previous.sequence + 1) & 65535
            assert packet.timestamp == (previous.timestamp + 320) & 0xFFFFFFFF
        assert await peer.wait() == 0
    finally:
        if peer.returncode is None:
            peer.kill()
            await peer.wait()


async def test_sip_conference_survives_parent_gil_stall_and_hold(isolated_room):
    runtime = isolated_room
    name = _group(runtime, "source", ["bedroom0"])
    phone = runtime.phones[0]
    caller, audio = await runtime.caller()
    digits = []
    remove = runtime.hass.bus.async_listen(SIP_DTMF_EVENT, lambda event: digits.append(event.data["digit"]))
    try:
        result = await caller.invite(target=name, remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        room = await _room(runtime, name, 2)
        member = room.legs[caller.dialog_ids.call_id]
        await duplex(runtime, caller, audio, phone, phase=0)
        await _busy_parent(runtime, audio, phone)
        event = member.media.contract.receive_events()[0]
        packet = rtp.RtpPacket(event.payload_type, 1, 20000, 0x99887766,
            bytes([5, 0x80, 0, 160]), marker=True)
        audio.sendto(rtp.build_packet(packet), ("127.0.0.1", member.media.local_port))
        await until(lambda: digits == ["5"])
        offer = caller.dialog.local_sdp_body
        for held in (True, False):
            previous = caller.dialog
            candidate = await caller.async_prepare_video_reinvite(local_video_rtp_port=0,
                video_formats=(), video_direction="inactive", session_refresh=True,
                offer_template=offer.replace("a=sendrecv", "a=sendonly") if held else offer, timeout=3)
            assert candidate is not None and caller.commit_prepared_reinvite(previous, candidate)
            await until(lambda: member.media.can_send != held)
            if held:
                await until(lambda: member.tx_suppressed > 0)
        await duplex(runtime, caller, audio, phone, phase=1)
        assert digits == ["5"]
    finally:
        remove()
        await caller.terminate()
        phone.remote_hangup()
        await until(lambda: not runtime.calls.sessions)
    assert_call_resources_released(runtime)
    assert not runtime.runtime.media_streams.engine.ports


async def test_document_and_two_sip_members_receive_n_minus_one_and_detach(isolated_room, hass_admin_user):
    runtime = isolated_room
    source = PhoneEndpoint("conference-browser", "Conference browser", kind=EndpointKind.BROWSER,
        device_id="browser-1", availability="available", capabilities=frozenset({"audio"}))
    document = "conference-document"
    context = await register_documents(runtime, [source], hass_admin_user, [document])
    name = _group(runtime, source.endpoint_id, ["bedroom0", "bedroom1"])
    session, channel, command = await begin_call(runtime, source, name, document, context,
        runtime.document_tasks, receive_video=False)
    tasks = []
    try:
        await command
        room = await _room(runtime, name, 3)
        frame_port = channel.media.frame_audio
        token = frame_port.attachment

        async def microphone():
            fmt = frame_port.input_format
            block = encode_audio_frame(struct.pack("<h", 1000) * fmt.nominal_frame_samples)
            while True:
                channel.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=block))
                await asyncio.sleep(fmt.frame_ms / 1000)

        async def phone_audio(peer, sample):
            port = int(re.search(rb"m=audio (\d+)", peer.invites[-1].body)[1])
            index = 0
            while True:
                packet = rtp.RtpPacket(peer.payload_type, index, 320 * index, sample,
                    struct.pack("!h", sample) * 320)
                peer.rtp_socket.sendto(rtp.build_packet(packet), ("127.0.0.1", port))
                index += 1
                await asyncio.sleep(.02)

        async def hear(peer, sample):
            async with asyncio.timeout(3):
                while True:
                    if peer is None:
                        data = decode_audio_frame(await channel.socket.frames.get())
                        samples = struct.unpack(f"<{len(data)//2}h", data)
                    else:
                        raw, _ = await peer.audio.get()
                        data = rtp.parse_packet(raw).payload
                        samples = struct.unpack(f"!{len(data)//2}h", data)
                    if samples and all(abs(value - sample) <= 3 for value in samples):
                        return

        first, second = runtime.phones
        tasks = [asyncio.create_task(microphone()), asyncio.create_task(phone_audio(first, 2000)),
                 asyncio.create_task(phone_audio(second, 4000))]
        await asyncio.gather(hear(None, 6000), hear(first, 5000), hear(second, 3000))
        frame_port.set_hold_direction("inactive")
        await asyncio.gather(hear(first, 4000), hear(second, 2000))
        frame_port.set_hold_direction("sendrecv")
        await asyncio.gather(hear(first, 5000), hear(second, 3000))
        first.remote_hangup()
        await until(lambda: len(room.legs) == 2)
        await asyncio.gather(hear(None, 4000), hear(second, 1000))
        second.remote_hangup()
        await until(lambda: len(room.legs) == 1 and room._task is not None)
        assert token.current and room._audio.process is None
        await hear(None, 0)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if session.live:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source.device_id, "call_id": session.call_id}, blocking=True, context=context)
    await until(lambda: not runtime.calls.sessions)
    assert_call_resources_released(runtime)
    assert not runtime.runtime.media_streams.engine.ports
