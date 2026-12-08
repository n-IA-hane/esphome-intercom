"""A retired parking startup cannot terminate the phone that picked it up."""

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import json
import struct

import pytest

from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.composition.parking import ParkingCall, get_parking_lot
from .test_automation_originate_ha import lab as lab
from .test_prebound_media_consumers_ha import make_caller
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.fixture
async def parkable_call(lab, tmp_path):
    caller, audio = await make_caller(lab, "Startup race caller")
    async def accept_media(_previous, _updated, _method):
        async def commit():
            return None
        return commit
    caller.on_media_update = accept_media
    watcher = None
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        watcher = asyncio.create_task(caller.wait_for_dialog_termination())
        call_id = caller.dialog_ids.call_id
        await wait_until(lambda: lab.calls.get_session(call_id).state == "in_call")
        yield lab, caller, audio, lab.calls.get_session(call_id)
    finally:
        (tmp_path / "startup-race-wire.json").write_text(json.dumps([
            {"method": request.method, "call_id": request.header("Call-ID"), "cseq": request.header("CSeq")}
            for request in lab.phones[0].requests], indent=2) + "\n")
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        await caller.close()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        audio.close()


async def verify_pcm(lab, caller, audio):
    from custom_components.voip_stack.core import rtp, sdp
    peer = lab.phones[0]
    while not peer.audio.empty():
        peer.audio.get_nowait()
    while True:
        try:
            audio.recv(65535)
        except BlockingIOError:
            break
    for incoming, outgoing, target, payload_type, frames, sample in (
        (peer.audio.get, audio, (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port),
            caller.dialog.send_format.payload_type, caller.dialog.send_format.audio_format.nominal_frame_samples, 4567),
        (lambda: lab.hass.loop.sock_recv(audio, 4096), peer.rtp_socket,
            ("127.0.0.1", int(sdp.parse_sdp(peer.last_request.body)["media_port"])), peer.payload_type, 320, -5678),
    ):
        payload = struct.pack(f"!{frames}h", *([sample] * frames))
        for index in range(4):
            outgoing.sendto(rtp.build_packet(rtp.RtpPacket(payload_type, 100 + index,
                (100 + index) * frames, 0x1111, payload)), target)
        async with asyncio.timeout(2):
            while True:
                value = await incoming()
                packet = rtp.parse_packet(value[0] if isinstance(value, tuple) else value)
                if packet.payload and all(item == sample for item in struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)):
                    break


@pytest.mark.parametrize("completion", ["raises", "returns"])
async def test_immediate_public_pickup_survives_delayed_parking_startup(parkable_call, monkeypatch, completion):
    lab, caller, audio, session = parkable_call
    release_startup = asyncio.Event()
    original_answer = ParkingCall.answer
    async def delayed_answer(application):
        await release_startup.wait()
        if completion == "raises":
            await original_answer(application)
    monkeypatch.setattr(ParkingCall, "answer", delayed_answer)
    try:
        result = await lab.hass.services.async_call("voip_stack", "park", {
            "device_id": "device-bedroom0"}, blocking=True, return_response=True)
        startup = session.named_tasks.get("parking-start")
        await lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom0", "slot": result["slot"], "answer_timeout": 3}, blocking=True)
        release_startup.set()
        if startup is not None:
            await asyncio.shield(startup)
        assert session.live and session.owner == "bridge"
        assert lab.calls.get_session(session.call_id) is session
        assert not get_parking_lot(lab.hass).calls
        relay = lab.calls.resource_for(session.call_id, "relay")
        assert relay is not None and not relay._stop_requested
        await verify_pcm(lab, caller, audio)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom0"}, blocking=True)
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release_startup.set()


async def test_current_parking_startup_failure_terminates_only_its_owned_call(parkable_call, monkeypatch):
    lab, _caller, _audio, session = parkable_call
    async def fail_answer(_application):
        raise RuntimeError("injected current parking startup failure")
    monkeypatch.setattr(ParkingCall, "answer", fail_answer)
    await lab.hass.services.async_call("voip_stack", "park", {
        "device_id": "device-bedroom0"}, blocking=True, return_response=True)
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    assert not get_parking_lot(lab.hass).calls
