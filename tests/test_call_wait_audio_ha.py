"""What reaches the callers during a real SIP wait, up to answer or BYE."""

import asyncio
from dataclasses import replace
from itertools import groupby
import socket
import struct
import wave

import pytest

from custom_components.voip_stack.core import rtp
from .test_announcement_media_ha import media_file as media_file
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_queue_call_ha import (
    lab as lab, queue_lab as queue_lab, trunks as trunks, dial_queue, wait_for_bridge, wait_until,
)
from .test_sip_audio_conference_ha import isolated_room as isolated_room

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.mark.parametrize("seconds,track_ms", [
    pytest.param(1, 150, id="partial-frame"),
    pytest.param(60, 3000, id="one-minute", marks=[pytest.mark.slow, pytest.mark.timeout(90)]),
])
async def test_music_repeats_sample_exactly_until_answer(isolated_room, monkeypatch, media_file, tmp_path, seconds, track_ms):
    """Distinguish a silent packet from a missing one, even across a partial last frame."""

    room = isolated_room
    phone = room.phones[0]
    phone.auto_answer = False
    room.manager.agent_states[room.identity]["bedroom1"] = "logged_out"
    room.manager.policies[room.identity] = replace(room.manager.policy(room.identity),
        max_wait=seconds + 10, ring_timeout=0, hold_media=media_file[0])
    with wave.open(str(tmp_path / "notice.wav"), "wb") as file:
        file.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        file.writeframes(b"\x96\x0c" * (track_ms * 16))

    decoders = []
    spawn = asyncio.create_subprocess_exec

    async def record_decoder(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        if "-ar" in args:
            decoders.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_decoder)
    client, audio = await dial_queue(room)
    call_id = client.dialog_ids.call_id
    try:
        await asyncio.wait_for(phone.invited.wait(), 2)
        packets = []
        async with asyncio.timeout(seconds + 4):
            while len(packets) < seconds * 50:
                raw = await room.hass.loop.sock_recv(audio, 4096)
                packet = rtp.parse_packet(raw)
                if packets or any(packet.payload):
                    packets.append(packet)
        assert all((b.sequence - a.sequence) % 65536 == 1 for a, b in zip(packets, packets[1:]))
        silence = [sum(1 for _ in frames) * 20 for muted, frames in
                   groupby(packets, key=lambda x: not any(x.payload)) if muted]
        assert not silence, f"PBX inserted silent intervals (ms): {silence}"
        assert all(p.payload == b"\x0c\x96" * 320 for p in packets)
        playback = room.calls.get_session(call_id).control.application.media.output_playback
        phone.answer()
        await wait_for_bridge(room, call_id)
        assert playback.active is None
        decoder, = decoders
        await wait_until(lambda: decoder.returncode is not None)
    finally:
        await client.terminate()
        await wait_until(lambda: not room.calls.sessions)
    assert not room.manager.reservations and not room.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("concurrent", [False, True])
async def test_unstaffed_trunk_to_empty_automation_hears_only_the_greeting(
    isolated_room, book_lab, custom_integration_path, media_file, tmp_path, concurrent,
):
    """The first handler has no matching branch. A second may still be choosing a destination."""
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from custom_components.voip_stack.apps.queue.policy import QueuePolicy
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client

    room, hass = isolated_room, isolated_room.hass
    hass.config.config_dir = str(tmp_path)
    for name, value in (("offer", 3200), ("greeting", 7500)):
        with wave.open(str(tmp_path / f"{name}.wav"), "wb") as file:
            file.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            file.writeframes(struct.pack("<h", value) * 16000)

    bind_peer(room)
    room.runtime.trunk_configs["remote"].update(
        trunk_did_blocks=[{"prefix": "009900", "digits": 2, "extension_prefix": "4"}],
        trunk_did_exceptions=[{"number": "00990044", "destination": "Reception"}])
    owner = phone_subentry_by_endpoint_id(book_lab.entry, "bedroom0")
    prefix = "media-source://media_source/local/"
    hass.config_entries.async_update_subentry(book_lab.entry, owner, data={
        **owner.data, "voicemail": {"enabled": True, "max_seconds": 10, "greeting_media": prefix + "greeting.wav"}})
    for name, extension, timeout in (("Queue exit", "1111", 1), ("On call", "2000", 6)):
        room.roster.append(RosterEntry(name, extension=extension, metadata={
            "virtual_endpoint": "automation", "automation_timeout": timeout, "fallback_destination": "voicemail+bedroom0"}))
    room.runtime.directory.replace(room.roster)
    room.manager.agent_states[room.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    record = normalize_group_data({"kind": "queue", "name": "Reception", "members": ["bedroom0", "bedroom1"],
        "policy": {"max_wait": 20, "hold_media": prefix + "offer.wav", "fallback_no_agents": "Queue exit"}})
    room.manager.policies[room.identity] = QueuePolicy.from_data(record["policy"])

    def handler(target, actions):
        return {"alias": f"Handle {target}", "mode": "parallel", "actions": actions,
                "triggers": [{"trigger": "voip_stack.call_received", "options": {"destination": target}}]}

    def forward(target):
        return {"action": "voip_stack.forward", "data": {"destination": target, "on_failure": "resume"}}

    hass.states.async_set("calendar.on_call", "off")
    handlers = [handler("Queue exit", [forward("On call")]), handler("On call", [{"choose": [{
        "conditions": [{"condition": "state", "entity_id": "calendar.on_call", "state": "on"}],
        "sequence": [forward("bedroom1")]}], "default": []}])]
    if concurrent:
        handlers.append({**handler("On call", [{"delay": {"milliseconds": 200}}, forward("bedroom1")]),
                         "alias": "Offer the call to an alternate agent"})
    assert await async_setup_component(hass, "automation", {"automation": handlers})
    await hass.async_block_till_done()

    caller = peer_client("UDP", caller="+390123456789")
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as audio:
        audio.bind(("127.0.0.7", 0))
        audio.setblocking(False)
        caller.local_rtp_port = audio.getsockname()[1]
        try:
            # Both outcomes must beat the configured six-second idle timeout.
            async with asyncio.timeout(3):
                state = await caller.invite(target="00990044", remote_host="127.0.0.1",
                    remote_sip_port=room.runtime.transport_config["sip_port"], timeout=8)
                if state in ("ringing", "progress"):
                    state = await caller.wait_for_final(timeout=8)
                assert state == "in_call"
                if concurrent:
                    await wait_for_bridge(room, caller.dialog_ids.call_id)
                    assert len(room.phones[1].invites) == 1
                else:
                    while True:
                        packet = rtp.parse_packet(await hass.loop.sock_recv(audio, 4096))
                        if any(packet.payload):
                            assert packet.payload == struct.pack(">h", 7500) * 320
                            break
                    assert not any(phone.invites for phone in room.phones)
        finally:
            await caller.terminate()
            await caller.close()
            await wait_until(lambda: not room.calls.sessions)
    assert not room.manager.reservations and not room.runtime.rtp_port_pool.snapshot().used_ports
