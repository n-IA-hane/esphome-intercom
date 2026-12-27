"""One caller owns the page and receives the only return mix."""

import asyncio
import re
import struct
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.ha.composition.paging_runtime import PagingRuntime
from custom_components.voip_stack.ha.configuration.paging_config import paging_group_entries
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("recipient_leaves", [False, True])
async def test_two_way_page(queue_lab, recipient_leaves, caplog):
    import logging
    caplog.set_level(logging.INFO)
    lab = queue_lab
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs.clear()
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    identity = "780e47a5b85c4563a3390db63be9fd3f"
    data = {"paging_group_id": identity, "name": "Intercom", "extension": "402",
            "members": ["bedroom0"], "answer_timeout": 1, "timeout": 10,
            "two_way": True}
    entry = SimpleNamespace(subentries={identity: SimpleNamespace(
        subentry_type="paging", subentry_id=identity, data=data)})
    owner = PagingRuntime(lab.hass, entry)
    integration_services(lab.hass).adopt("paging", owner, closer=owner.close)
    lab.roster.extend(paging_group_entries(entry))
    phone = lab.phones[0]
    phone.direction = "sendrecv"
    phone.auto_answer = False
    client, audio = await lab.caller()
    try:
        state = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"],
            timeout=3, audio_direction="sendrecv")
        assert state == "ringing"
        await asyncio.wait_for(phone.invited.wait(), 2)
        phone.answer()
        state = await client.wait_for_final(timeout=3)
        assert state == "in_call", client.last_sip_status_code
        assert client.dialog.local_audio_direction == "sendrecv"
        assert len(phone.invites) == 1 and not lab.phones[1].invites
        request = phone.invites[0]
        assert request.header("Answer-Mode") == "Manual"
        assert not request.header("Alert-Info") and not request.header("Call-Info")
        assert b"a=sendrecv\r\n" in request.body
        session = lab.calls.get_session(client.dialog_ids.call_id)
        job = next(iter(owner.jobs.values()))
        await wait_until(lambda: job.report()["state"] == "playing")
        fmt = client.dialog.send_format
        payload = struct.pack("!h", 2300) * (fmt.audio_format.nominal_frame_bytes // 2)
        for seq in range(8):
            audio.sendto(rtp.build_packet(rtp.RtpPacket(fmt.payload_type, seq,
                seq * fmt.rtp_timestamp_step, 444, payload)),
                (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)
        async with asyncio.timeout(2):
            while True:
                raw, _ = await phone.audio.get()
                if rtp.parse_packet(raw).payload == payload:
                    break
        port = int(re.search(rb"m=audio (\d+)", request.body)[1])
        reverse = struct.pack("!320h", *([-1700] * 320))
        for seq in range(8):
            packet = rtp.build_packet(rtp.RtpPacket(phone.payload_type, seq,
                seq * 320, 555, reverse))
            await lab.hass.loop.sock_sendto(phone.rtp_socket, packet, ("127.0.0.1", port))
            await asyncio.sleep(.02)
        async with asyncio.timeout(2):
            while True:
                raw = await lab.hass.loop.sock_recv(audio, 4096)
                if rtp.parse_packet(raw).payload == reverse:
                    break
        if recipient_leaves:
            phone.remote_hangup()
        else:
            await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        async with asyncio.timeout(2):
            while owner.jobs:
                await asyncio.sleep(0.01)
        assert not owner.jobs
        assert not lab.calls.sessions
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
        if not recipient_leaves:
            assert phone.bye.is_set()
        else:
            assert '[001] Paging ended: "Intercom" | Recipients disconnected' in caplog.messages
    finally:
        await client.terminate()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("recipient_leaves", [False, True])
async def test_browser_two_way_page(queue_lab, recipient_leaves):
    from custom_components.voip_stack.core.sdp_types import RtpPcmFormat
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from .native_document_test_inputs import begin_call, _exchange_peer_pcm
    from .test_queue_call_ha import queue_document

    lab = queue_lab
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs.clear()
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    identity = "780e47a5b85c4563a3390db63be9fd3f"
    data = {"paging_group_id": identity, "name": "Intercom", "extension": "402",
            "members": ["bedroom0"], "answer_timeout": 1, "timeout": 15,
            "two_way": True}
    entry = SimpleNamespace(subentries={identity: SimpleNamespace(
        subentry_type="paging", subentry_id=identity, data=data)})
    owner = PagingRuntime(lab.hass, entry)
    integration_services(lab.hass).adopt("paging", owner, closer=owner.close)
    lab.roster.extend(paging_group_entries(entry))
    lab.runtime.directory.replace(lab.roster)
    source = PhoneEndpoint(endpoint_id="browser-intercom", name="Browser intercom",
        username="browser-intercom", device_id="browser-intercom-device",
        kind=EndpointKind.BROWSER, availability="available")
    lab.runtime.endpoints.register(source)
    document_id = queue_document(lab, source)
    phone = lab.phones[0]
    phone.direction = "sendrecv"
    phone.auto_answer = False
    session, document, command = await begin_call(lab, source, "Intercom", document_id,
        lab.context, lab.document_tasks)
    await asyncio.wait_for(phone.invited.wait(), 2)
    phone.answer()
    await asyncio.wait_for(command, 3)
    await wait_until(lambda: session.state == "in_call")
    job = next(iter(owner.jobs.values()))
    await wait_until(lambda: job.report()["state"] == "playing")
    assert len(phone.invites) == 1 and not lab.phones[1].invites
    request = phone.invites[0]
    assert request.header("Answer-Mode") == "Manual"
    assert not request.header("Alert-Info") and not request.header("Call-Info")
    assert b"a=sendrecv\r\n" in request.body
    port = int(re.search(rb"m=audio (\d+)", request.body)[1])
    fmt = RtpPcmFormat(phone.payload_type, "L16", 16000, 1, 20)
    await _exchange_peer_pcm(lab, document.socket, phone, fmt, fmt,
        ("127.0.0.1", port), level=2300, peer_level=-1700)
    if recipient_leaves:
        phone.remote_hangup()
    else:
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": session.call_id,
        }, blocking=True, context=lab.context)
    await asyncio.wait_for(session.terminated.wait(), 3)
    await wait_until(lambda: not owner.jobs)
    assert not lab.calls.sessions
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
    if not recipient_leaves:
        assert phone.bye.is_set()


def _wire_frame(level):
    return struct.pack("!h", level) * 320


async def _reply(lab, phone, seq, level, ssrc):
    port = int(re.search(rb"m=audio (\d+)", phone.invites[0].body)[1])
    packet = rtp.build_packet(rtp.RtpPacket(phone.payload_type, seq, seq * 320, ssrc, _wire_frame(level)))
    await lab.hass.loop.sock_sendto(phone.rtp_socket, packet, ("127.0.0.1", port))


async def _caller_hears(lab, audio, level, *, allowed):
    async with asyncio.timeout(2):
        while True:
            raw = await lab.hass.loop.sock_recv(audio, 4096)
            payload = rtp.parse_packet(raw).payload
            assert payload in {_wire_frame(value) for value in allowed}
            if payload == _wire_frame(level):
                return


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_live_sip_page_fans_out_and_mixes_while_the_host_is_busy(queue_lab):
    """All three phones exchange fresh audio before the host loop can run."""
    import select
    import time
    from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
    from custom_components.voip_stack.ha.composition.integration import _audio_failed
    from .test_automation_originate_ha import assert_call_resources_released
    from .test_paging_authorization_ha import prepare_paging

    lab = queue_lab
    owner = await prepare_paging(lab)
    next(iter(owner.entry.subentries.values())).data["two_way"] = True
    engine = lab.runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(lab.runtime, legs))
    for phone in lab.phones:
        phone.direction = "sendrecv"
        phone.auto_answer = False
    client, caller = await lab.caller()
    try:
        await engine.start()
        assert await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3,
            audio_direction="sendrecv") == "ringing"
        for phone in lab.phones:
            await asyncio.wait_for(phone.invited.wait(), 2)
            phone.answer()
        assert await client.wait_for_final(timeout=3) == "in_call"
        job = next(iter(owner.jobs.values()))
        await wait_until(lambda: len(job.delivery.output_tasks) == 2 and len(engine.ports) == 3)
        first, second = lab.phones
        ports = [int(re.search(rb"m=audio (\d+)", phone.invites[0].body)[1]) for phone in lab.phones]
        peers = [(caller, client.dialog.send_format.payload_type, client.dialog.remote_rtp_port, 2300),
                 (first.rtp_socket, first.payload_type, ports[0], 12500),
                 (second.rtp_socket, second.payload_type, ports[1], 8400)]
        received = {sock: [] for sock, *_ in peers}
        # No await while sending or observing the live phone traffic.
        start = time.monotonic()
        for seq in range(10):
            for ssrc, (sock, pt, port, level) in enumerate(peers, 101):
                packet = rtp.RtpPacket(pt, seq, seq * 320, ssrc, _wire_frame(level))
                sock.sendto(rtp.build_packet(packet), ("127.0.0.1", port))
            deadline = start + (seq + 1) * .02
            while (remaining := deadline - time.monotonic()) > 0:
                for sock in select.select(list(received), [], [], remaining)[0]:
                    received[sock].append(rtp.parse_packet(sock.recv(4096)).payload)
        for sock, *_ in peers:
            expected = _wire_frame(20900 if sock is caller else 2300)
            assert received[sock].count(expected) >= 3
            assert all(p in (_wire_frame(0), expected) for p in received[sock])
    finally:
        await client.terminate()
        try:
            await wait_until(lambda: not owner.jobs and not lab.calls.sessions)
            assert not engine.ports
            assert_call_resources_released(lab)
        finally:
            await engine.close()
            lab.runtime.media_streams.engine = None


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("second_direction", ["sendrecv", "recvonly"])
async def test_only_caller_hears_the_mix_and_one_departure_keeps_the_other_room(queue_lab, second_direction):
    from .test_automation_originate_ha import assert_call_resources_released
    from .test_paging_authorization_ha import prepare_paging

    lab = queue_lab
    owner = await prepare_paging(lab)
    next(iter(owner.entry.subentries.values())).data["two_way"] = True
    first, second = lab.phones
    first.direction, second.direction = "sendrecv", second_direction
    for phone in lab.phones:
        phone.auto_answer = False
    client, audio = await lab.caller()
    try:
        assert await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3,
            audio_direction="sendrecv") == "ringing"
        for phone in lab.phones:
            await asyncio.wait_for(phone.invited.wait(), 2)
            request = phone.invites[0]
            assert request.header("Answer-Mode") == "Manual"
            assert not request.header("Call-Info") and not request.header("Alert-Info")
            assert b"a=sendrecv\r\n" in request.body
            phone.answer()
        assert await client.wait_for_final(timeout=3) == "in_call"
        session = lab.calls.get_session(client.dialog_ids.call_id)
        job = next(iter(owner.jobs.values()))
        await wait_until(lambda: len(job.delivery.output_tasks) == 2)
        assert [worker.get_name() for worker in job.delivery.workers].count("paging-return") == 1

        async def caller_sends(seq, level):
            fmt = client.dialog.send_format
            payload = struct.pack("!h", level) * (fmt.audio_format.nominal_frame_bytes // 2)
            audio.sendto(rtp.build_packet(rtp.RtpPacket(fmt.payload_type, seq, seq * fmt.rtp_timestamp_step,
                444, payload)), (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)

        for seq in range(14):
            # A receive-only peer can send stray RTP. Never admit it into the mix.
            await _reply(lab, first, seq, 25000, 555)
            await _reply(lab, second, seq, 18000, 777)
            await caller_sends(seq, 2300)
        if second_direction == "sendrecv":
            await _caller_hears(lab, audio, 32767, allowed=(0, 25000, 18000, 32767))
        else:
            await _caller_hears(lab, audio, 25000, allowed=(0, 25000))

        for phone in lab.phones:
            received = [rtp.parse_packet(phone.audio.get_nowait()[0]).payload for _ in range(phone.audio.qsize())]
            assert _wire_frame(2300) in received
            assert all(data in (_wire_frame(0), _wire_frame(2300)) for data in received)
        second.remote_hangup()
        await wait_until(lambda: sum(task.done() for task in job.delivery.output_tasks.values()) == 1)
        assert session.live and not first.bye.is_set()
        for seq in range(14, 24):
            await _reply(lab, first, seq, -1800, 555)
            await caller_sends(seq, 3000)
        allowed = (0, 25000, -1800) if second_direction == "recvonly" else (0, 25000, 18000, 32767, -1800)
        await _caller_hears(lab, audio, -1800, allowed=allowed)
        assert any(rtp.parse_packet(first.audio.get_nowait()[0]).payload == _wire_frame(3000)
                   for _ in range(first.audio.qsize()))
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        await wait_until(lambda: not owner.jobs and not lab.calls.sessions)
        assert first.bye.is_set()
        assert all(task.done() for task in job.delivery.workers)
        assert_call_resources_released(lab)
    finally:
        await client.terminate()


async def test_announce_to_two_way_group_keeps_one_way_headers(lab, monkeypatch):
    from custom_components.voip_stack.ha.services import paging
    from .test_automation_originate_ha import assert_call_resources_released, tts_fixture
    from .test_paging_ha import announce, manager

    owner = manager(lab)
    owner.entry.subentries["all"].data["two_way"] = True
    stream = tts_fixture(monkeypatch, lab)
    report = await paging.async_announce(announce(lab))
    assert report["state"] == "completed" and len(stream.calls) == 1
    for phone in lab.phones:
        request = phone.invites[0]
        assert request.header("Answer-Mode") == "Auto"
        assert b"a=sendonly\r\n" in request.body
    assert_call_resources_released(lab)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_way_page_requires_duplex_caller_before_dialing_rooms(queue_lab):
    from .test_automation_originate_ha import assert_call_resources_released
    from .test_paging_authorization_ha import prepare_paging

    lab = queue_lab
    owner = await prepare_paging(lab)
    next(iter(owner.entry.subentries.values())).data["two_way"] = True
    client, _audio = await lab.caller()
    try:
        state = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3,
            audio_direction="sendonly")
        if state == "ringing":
            await client.wait_for_final(timeout=3)
        assert client.last_sip_status_code == 488
        assert not owner.jobs and not any(phone.invites for phone in lab.phones)
        await wait_until(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        await client.terminate()
