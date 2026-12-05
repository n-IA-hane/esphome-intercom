"""Real UDP receive counts include duplicates while existing PCM stays unique."""


from tests.terminal_test_inputs import legacy_intent_for

import asyncio
from contextlib import suppress
import socket
import struct
from unittest.mock import AsyncMock

from aiohttp import WSMsgType, web
import pytest

from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from .test_automation_originate_ha import lab as lab, assert_call_resources_released

pytestmark = pytest.mark.ha


def datagram():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    return sock


def packet(sequence, value, payload_type=96):
    return rtp.build_packet(rtp.RtpPacket(payload_type, sequence, sequence * 320, 0xAABBCCDD,
        struct.pack("!320h", *([value] * 320))))


def loss_block(raw):
    _first, kind, words = struct.unpack_from("!BBH", raw)
    assert kind in {200, 201} and (words + 1) * 4 <= len(raw)
    offset = 28 if kind == 200 else 8
    _ssrc, loss, *_rest = struct.unpack_from("!IIIIII", raw, offset)
    signed = loss & 0xFFFFFF
    return signed - 2**24 if signed & 0x800000 else signed


async def wait_for(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.parametrize("owner_kind", ["local", "relay"])
async def test_udp_duplicate_rr_and_unique_pcm_for_local_and_relay(lab, owner_kind):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_audio
    from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer
    from .permanent_media_support import make_reserved_relay, close_relay
    wire = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    incoming, control, destination, destination_control = (datagram() for _ in range(4))
    reservation = reserve_rtp_ports(lab.hass)
    pcm = []
    if owner_kind == "local":
        contract = LocalAudioContract("duplicate-local", "127.0.0.1", incoming.getsockname()[1], wire, wire,
            local_audio_direction="recvonly", source_host="127.0.0.1", audio_rtcp_min_interval=5,
            remote_audio_rtcp_host="127.0.0.1", remote_audio_rtcp_port=control.getsockname()[1])
        lab.calls.upsert(contract.call_id, state="in_call", owner="automation")
        audio_leg = acquire_leg_audio(lab.hass, contract, reservation.ports[0], reservation=reservation)
        media = bind_local_call_media(
            lab.hass, invite=contract, port=audio_leg, reservation=reservation,
            session_id=contract.call_id, leg_id=contract.call_id, on_complete=AsyncMock(),
        )
        media.decoder.add_pcm_observer(lambda frame, _format: pcm.append(frame))
    else:
        def peer(sock, rtcp):
            return RtpPeer("127.0.0.1", sock.getsockname()[1], 96, AudioFormat(16000),
            rtp_format=wire, send_rtp_format=wire, rtcp_host="127.0.0.1", rtcp_port=rtcp.getsockname()[1],
            rtcp_minimum_interval=5)
        media = make_reserved_relay(lab.hass, reservation,
            peer(incoming, control), peer(destination, destination_control))
        reservation.release()
        media.observe_audio(lambda side, frame, _format: pcm.append(frame) if side == "left" else None)
    try:
        await media.start()
        port = media.local_rtp_port if owner_kind == "local" else media.left_port
        for sequence, value in [(10, 1000), (11, 2000), (11, 2000)]:
            await lab.hass.loop.sock_sendto(incoming, packet(sequence, value), ("127.0.0.1", port))
        await wait_for(lambda: len(pcm) == 2 and (media.counters["drop_sequence"] if owner_kind == "local" else media.left_media.counters["drop_sequence"]))
        assert b"".join(pcm) == struct.pack("<640h", *([1000] * 320 + [2000] * 320))
        owner = media.rtcp if owner_kind == "local" else media.audio_rtcp["left"]
        owner.send_report()
        raw, _address = await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), 2)
        assert loss_block(raw) == -1  # expected2 minus actually received3 (RFC3550 A.3).
        assert owner.reception.received == 3
    finally:
        await media.stop()
        if owner_kind == "local":
            await lab.calls.terminate_call_wait(contract.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        else:
            await close_relay(media)
        reservation.release()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        for sock in (incoming, control, destination, destination_control):
            sock.close()


async def test_browser_udp_duplicate_rr_preserves_the_same_two_pcm_frames(
    lab, monkeypatch, aiohttp_client, hass_admin_user,
):
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    from .http_document_test_inputs import open_document_audio, wait_document_media
    from .native_document_test_inputs import drain_tasks, register_documents

    endpoint = PhoneEndpoint(
        endpoint_id="duplicate-browser", name="Duplicate browser", username="duplicate-browser",
        device_id="duplicate-browser-device", kind="browser", availability="available",
    )
    document_id = "duplicate-browser-owner"
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document_id,))
    phone = lab.phones[0]
    phone.auto_answer = False
    control = datagram()

    @web.middleware
    async def authenticate(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[authenticate])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)
    tasks = []
    call_id, ws = "", None
    try:
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": endpoint.device_id, "destination": "bedroom0", "media_client_id": document_id,
        }, blocking=True, context=context))
        tasks.append(command)
        prepared = await wait_document_media(lab, endpoint.endpoint_id, document_id, command=command)
        call_id = prepared.call_id
        session = lab.calls.get_session(call_id)
        document = await open_document_audio(
            lab, http, endpoint.endpoint_id, document_id, command=command, media=prepared
        )
        ws = document.socket
        frame_audio = document.media.frame_audio
        frame_lease = frame_audio.document
        assert frame_lease.current
        await asyncio.wait_for(phone.invited.wait(), 2)
        sip_leg, = [leg for leg in session.legs.values() if leg.dialog is not None]
        client = sip_leg.dialog
        request = phone.last_request
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=duplicate"), ("Content-Type", "application/sdp"),
            ("Contact", f"<sip:phone@127.0.0.1:{phone.transport.get_extra_info('sockname')[1]}>")]
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Duplicate\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP 96\r\na=rtpmap:96 L16/16000\r\n"
            f"a=rtcp:{control.getsockname()[1]} IN IP4 127.0.0.1\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        phone.transport.sendto(sip.build_response(200, "OK", headers, body), phone.remote)
        await wait_for(lambda: _ha_softphone_state(lab.hass, endpoint.endpoint_id).get("state") == "in_call")
        await asyncio.wait_for(asyncio.shield(command), 2)
        media = sip_leg.media.audio
        assert media is client.audio_media
        await wait_for(lambda: media.rtcp is not None)
        pcm = []
        media.receiver.add_pcm_observer(lambda frame, _format: pcm.append(frame))
        for sequence, value in [(10, 1000), (11, 2000)]:
            await lab.hass.loop.sock_sendto(phone.rtp_socket,
                packet(sequence, value, client.dialog.recv_format.payload_type),
                ("127.0.0.1", client.local_rtp_port))
        delivered = []
        levels = set()
        async with asyncio.timeout(2):
            while True:
                message = await ws.receive()
                assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                if message.type != WSMsgType.BINARY:
                    continue
                frame = decode_audio_frame(message.data)
                delivered.append(frame)
                samples = struct.unpack("<" + "h" * (len(frame) // 2), frame)
                levels.update(value for value in (1000, 2000) if value in samples)
                if levels == {1000, 2000} and not any(frame):
                    break
        assert len(delivered) >= 2 and levels == {1000, 2000}
        await lab.hass.loop.sock_sendto(phone.rtp_socket,
            packet(11, 2000, client.dialog.recv_format.payload_type),
            ("127.0.0.1", client.local_rtp_port))
        await wait_for(lambda: media.counters["drop_sequence"] == 1)
        assert b"".join(pcm) == struct.pack("<640h", *([1000] * 320 + [2000] * 320))
        # Native rendering keeps its own clock. A duplicate may not create
        # another signal quantum; clock-generated zero PCM remains legitimate.
        with suppress(asyncio.TimeoutError):
            async with asyncio.timeout(.05):
                while True:
                    message = await ws.receive()
                    assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                    if message.type == WSMsgType.BINARY:
                        assert not any(decode_audio_frame(message.data))
        owner = media.rtcp
        owner.send_report()
        raw, _address = await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), 2)
        assert loss_block(raw) == -1 and owner.reception.received == 3
        assert frame_audio.document is frame_lease and frame_lease.current
        assert sip_leg.media.audio is media
    finally:
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": endpoint.device_id, "call_id": call_id,
            }, blocking=True, context=context)
        if ws is not None:
            await ws.close()
        await drain_tasks(tasks)
        await http.close()
        control.close()
        await lab.hass.async_block_till_done()
    assert frame_audio.closed and frame_lease.released.is_set()
    assert_call_resources_released(lab)
