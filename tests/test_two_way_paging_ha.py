"""Pilot: a caller-owned full-duplex page to one SIP phone."""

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
from .test_paging_autoanswer_interop_ha import require_header_autoanswer
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("recipient_leaves", [False, True])
async def test_two_way_page(queue_lab, monkeypatch, recipient_leaves):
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
    require_header_autoanswer([phone], monkeypatch, "Alert-Info")
    client, audio = await lab.caller()
    try:
        state = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"],
            timeout=3, audio_direction="sendrecv")
        if state == "ringing":
            state = await client.wait_for_final(timeout=3)
        assert state == "in_call", client.last_sip_status_code
        assert client.dialog.local_audio_direction == "sendrecv"
        assert len(phone.invites) == 1 and not lab.phones[1].invites
        request = phone.invites[0]
        assert request.header("Answer-Mode") == "Auto"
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
    finally:
        await client.terminate()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("recipient_leaves", [False, True])
async def test_browser_two_way_page(queue_lab, monkeypatch, recipient_leaves):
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
    require_header_autoanswer([phone], monkeypatch, "Alert-Info")
    session, document, command = await begin_call(lab, source, "Intercom", document_id,
        lab.context, lab.document_tasks)
    await asyncio.wait_for(command, 3)
    await wait_until(lambda: session.state == "in_call")
    job = next(iter(owner.jobs.values()))
    await wait_until(lambda: job.report()["state"] == "playing")
    assert len(phone.invites) == 1 and not lab.phones[1].invites
    request = phone.invites[0]
    assert request.header("Answer-Mode") == "Auto"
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
