"""Decode real preanswer PCMA RTP through the authenticated production audio WS."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import socket
import struct

from aiohttp import WSMsgType, WSServerHandshakeError, web
import pytest

from custom_components.voip_stack.core import sip
from tests.http_document_test_inputs import open_document_audio, wait_document_media
from tests.native_document_test_inputs import drain_tasks, register_documents
from tests.test_automation_originate_ha import lab as lab, assert_call_resources_released
from tests.test_trunk_calls_ha import trunks as trunks
from tests.test_sip_phone_transfers_ha import registered_phones as registered_phones

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("final_answer", [False, True])
async def test_pcma_rtp_is_decoded_on_audio_ws_before_any_200(
    lab, monkeypatch, aiohttp_client, hass_admin_user, final_answer,
    *, check_rtcp=False, before_connect=None, alerted=True,
):
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state

    endpoint = PhoneEndpoint(
        endpoint_id="early-pcm", name="Early PCM", username="EarlyPCM",
        device_id="early-pcm-device", kind="browser", availability="available",
        capabilities={"audio", "dtmf"},
    )
    document_id = "early-pcm-browser-owner"
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document_id,))
    from .test_automation_originate_ha import refresh_shared_phone
    await refresh_shared_phone(lab, 0, capabilities=(
        b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=PCMA phone\r\n"
        b"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 8\r\n"
        b"a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n"
    ))
    phone = lab.phones[0]
    phone.auto_answer = False
    if not alerted:
        original = phone.respond
        def no_alert(request, address, status, body=b""):
            if status != 180:
                original(request, address, status, body)
        monkeypatch.setattr(phone, "respond", no_alert)
    tasks = []
    call_id = ""
    ws = None
    peer_rtcp = None
    rtcp_owner = None
    if check_rtcp:
        peer_rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer_rtcp.bind(("127.0.0.1", 0))
        peer_rtcp.setblocking(False)

    @web.middleware
    async def authenticated(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[authenticated])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)

    def response(status, *, direction="sendonly"):
        request = phone.last_request
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=bedroom"), ("Content-Type", "application/sdp"),
            ("Contact", f'<sip:bedroom@127.0.0.1:{phone.transport.get_extra_info("sockname")[1]}>')]
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=PCMA peer\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP 8\r\n"
            f"a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na={direction}\r\n").encode()
        if peer_rtcp is not None:
            body += f"a=rtcp:{peer_rtcp.getsockname()[1]} IN IP4 127.0.0.1\r\n".encode()
        phone.transport.sendto(sip.build_response(
            status, "Session Progress" if status == 183 else "OK", headers, body
        ), phone.remote)

    async def wait_for(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(.01)

    try:
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": endpoint.device_id, "destination": "bedroom0",
            "media_client_id": document_id,
        }, blocking=True, context=context))
        tasks.append(command)
        prepared_document = await wait_document_media(
            lab, endpoint.endpoint_id, document_id, command=command
        )
        call_id = prepared_document.call_id
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(phone.invited.wait(), 2)
        sip_leg, = [leg for leg in session.legs.values() if leg.dialog is not None]
        client = sip_leg.dialog
        response(183)
        await wait_for(lambda: any(dialog is not None for dialog in client.early_dialogs.values()))
        assert client.dialog is None and not session.answer_committed
        if before_connect is not None:
            before_connect()
        document = await open_document_audio(
            lab, http, endpoint.endpoint_id, document_id, command=command,
            call_id=call_id, media=prepared_document,
        )
        ws = document.socket
        await wait_for(lambda: _account_state(lab.hass, endpoint.endpoint_id).get("early_media"))
        before_audio = _account_state(lab.hass, endpoint.endpoint_id)
        assert before_audio["ringback"] is alerted and not before_audio["early_audio"]
        # The service returns admission, not the eventual Dial answer.
        assert not session.answer_committed
        assert not session.committed_state.answer_committed
        assert client.dialog is None
        source_leg = find_document_participant(session, endpoint.endpoint_id, media_client_id=document_id)
        frame_audio = document.media.frame_audio
        assert document_audio_port(source_leg) is frame_audio
        document_lease = frame_audio.document
        assert document_lease.current
        assert document.contract["media_transport"] == "websocket"
        assert document.contract["audio_direction"] == frame_audio.document_direction
        assert not hasattr(document.media, "local_rtp_port") and not hasattr(document.media, "remote_rtp_port")
        permanent = lab.calls.get_leg_media(call_id, sip_leg.leg_id)
        assert permanent is not None and permanent.audio is client.audio_media
        audio_leg = permanent.audio
        assert audio_leg.contract.local_audio_direction == "recvonly"
        rtp_socket = audio_leg.stream.rtp_socket
        rtcp_socket = audio_leg.stream.rtcp_socket
        rtp_fd, rtcp_fd = rtp_socket.fileno(), rtcp_socket.fileno()
        original_identity = (audio_leg, audio_leg.receiver, audio_leg.sender,
            audio_leg.stream.rtp_transport, audio_leg.stream.rtcp_transport, audio_leg.stream.lease)
        prior_generation = audio_leg.media_generation
        selected = next(dialog for dialog in client.early_dialogs.values() if dialog is not None)

        async def send_golden_audio():
            # Independent G.711 A-law codewords: AA = +32256, 2A = -32256.
            # No production encoder or decoder constructs the expected samples.
            payload = b"\xaa" * 80 + b"\x2a" * 80
            for sequence in range(12):
                raw = struct.pack("!BBHII", 0x80, 8, sequence, sequence * 160, 0x11223344) + payload
                await lab.hass.loop.sock_sendto(phone.rtp_socket, raw, ("127.0.0.1", selected.local_rtp_port))
                await asyncio.sleep(.02)

        sending = asyncio.create_task(send_golden_audio())
        samples = []
        binary_frames = 0
        try:
            async with asyncio.timeout(3):
                while binary_frames < 6:
                    message = await ws.receive()
                    assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                    if message.type != WSMsgType.BINARY:
                        continue
                    pcm = decode_audio_frame(message.data)
                    samples.extend(struct.unpack("<" + "h" * (len(pcm) // 2), pcm))
                    # A native PCM port has its own clock. Silence from that
                    # clock cannot satisfy the six received-signal frames.
                    if any(pcm):
                        binary_frames += 1
        finally:
            await sending
        assert binary_frames >= 6
        assert sum(abs(value - 32256) <= 32 for value in samples) > 500
        assert sum(abs(value + 32256) <= 32 for value in samples) > 500
        assert client.dialog is None, "The decoded audio must arrive before any final answer"
        state = _account_state(lab.hass, endpoint.endpoint_id)
        assert state["state"] == ("remote_ringing" if alerted else "connecting")
        assert state["connected_elapsed"] == 0
        assert state["early_audio"] and not state["ringback"]
        assert not session.answer_committed
        if not alerted:
            # A later 180 can announce alerting without covering an announcement.
            original(phone.last_request, phone.remote, 180)
            await wait_for(lambda: _account_state(lab.hass, endpoint.endpoint_id)["state"] == "remote_ringing")
            later = _account_state(lab.hass, endpoint.endpoint_id)
            assert later["early_audio"] and not later["ringback"]
            assert later["connected_elapsed"] == 0

        if check_rtcp:
            async with asyncio.timeout(5):
                report, sender = await lab.hass.loop.sock_recvfrom(peer_rtcp, 65535)
            # Independent RFC 3550 RR header and its first reception block.
            version_count, packet_type, length = struct.unpack_from("!BBH", report)
            assert version_count == 0x81 and packet_type == 201 and length == 7
            assert struct.unpack_from("!I", report, 8)[0] == 0x11223344
            assert sender[1] == selected.local_rtp_port + 1
            rtcp_owner = audio_leg.rtcp
            assert rtcp_owner is not None and sip_leg.media.audio is audio_leg
            assert rtcp_owner.bound_socket is rtcp_socket

        if final_answer:
            response(200, direction="sendrecv")
            await wait_for(lambda: _account_state(lab.hass, endpoint.endpoint_id)["state"] == "in_call")
            await asyncio.wait_for(asyncio.shield(command), 3)
            final = _account_state(lab.hass, endpoint.endpoint_id)
            assert final["state"] == "in_call" and session.answer_committed
            assert audio_leg.contract.local_audio_direction == "sendrecv"
            assert document_audio_port(source_leg) is frame_audio
            assert frame_audio.document is document_lease and document_lease.current
            assert rtp_socket.fileno() == rtp_fd
            assert rtp_socket.getsockname()[1] == audio_leg.local_port
            assert client.audio_media is sip_leg.media.audio is audio_leg
            assert lab.calls.get_leg_media(call_id, sip_leg.leg_id) is permanent
            assert (audio_leg, audio_leg.receiver, audio_leg.sender,
                audio_leg.stream.rtp_transport, audio_leg.stream.rtcp_transport,
                audio_leg.stream.lease) == original_identity
            assert rtcp_socket.fileno() == rtcp_fd and not audio_leg.stream.lease.released
            # The complete accepted send/receive contract revises the encoder
            # on the existing SIP leg; the native document port remains native.
            assert audio_leg.encoder.fmt == client.dialog.send_format
            assert audio_leg.contract.local_audio_direction == "sendrecv"
            assert frame_audio.document.owner is document_lease.owner
            assert audio_leg.media_generation == prior_generation + 1
            if check_rtcp:
                assert audio_leg.rtcp is rtcp_owner
                async with asyncio.timeout(8):
                    while True:
                        report, _sender = await lab.hass.loop.sock_recvfrom(peer_rtcp, 65535)
                        if report[1] == 200:
                            break
                assert struct.unpack_from("!I", report, 20)[0] > 0
    finally:
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": endpoint.device_id, "call_id": call_id,
            }, blocking=True, context=context)
        if ws is not None:
            await ws.close()
        await drain_tasks(tasks)
        await http.close()
        await lab.hass.async_block_till_done()
        if peer_rtcp is not None:
            try:
                async with asyncio.timeout(2):
                    while True:
                        report, _sender = await lab.hass.loop.sock_recvfrom(peer_rtcp, 65535)
                        offset = 0
                        packet_types = []
                        while offset + 4 <= len(report):
                            _version, packet_type, length = struct.unpack_from("!BBH", report, offset)
                            packet_types.append(packet_type)
                            offset += (length + 1) * 4
                        if 203 in packet_types:
                            break
                if rtcp_owner is not None:
                    assert rtcp_owner.closed and rtcp_owner.transport is None
            finally:
                peer_rtcp.close()
    assert sum(request.method == "BYE" for request in phone.requests) == int(final_answer)
    assert any(request.method == "CANCEL" for request in phone.requests) is (not final_answer)
    assert frame_audio.closed and document_lease.released.is_set()
    assert_call_resources_released(lab)



async def test_183_alone_plays_remote_audio_without_local_ringback(
    lab, monkeypatch, aiohttp_client, hass_admin_user,
):
    await test_pcma_rtp_is_decoded_on_audio_ws_before_any_200(
        lab, monkeypatch, aiohttp_client, hass_admin_user, True, alerted=False,
    )


async def test_browser_rtcp_rr_before_answer_sr_after_answer_and_bye(
    lab, monkeypatch, aiohttp_client, hass_admin_user,
):
    await test_pcma_rtp_is_decoded_on_audio_ws_before_any_200(
        lab, monkeypatch, aiohttp_client, hass_admin_user, True, check_rtcp=True
    )


async def test_pcma_preanswer_witness_detects_confirmed_only_gate(
    lab, monkeypatch, aiohttp_client, hass_admin_user,
):
    """The same HTTP/PCM witness rejects a confirmed-only admission regression."""
    from custom_components.voip_stack.ha.web import media_call_lifetime

    def reject_preanswer_participant():
        monkeypatch.setattr(media_call_lifetime, "_media_participant_active",
            lambda _registry, _session, participant: participant.state in {"connecting", "in_call"})

    with pytest.raises(WSServerHandshakeError) as failure:
        await test_pcma_rtp_is_decoded_on_audio_ws_before_any_200(
            lab, monkeypatch, aiohttp_client, hass_admin_user, False,
            before_connect=reject_preanswer_participant,
        )
    assert failure.value.status == 409
    assert_call_resources_released(lab)
