"""The SIP participant owns RTCP before READY and across document attachment."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import socket
import struct

from aiohttp import web
import pytest

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
from .http_document_test_inputs import open_document_audio, wait_document_media
from .native_document_test_inputs import drain_tasks, register_documents
from .test_automation_originate_ha import lab as lab, assert_call_resources_released

pytestmark = pytest.mark.ha


@pytest.fixture(autouse=True)
def rtcp_peer_options_match_its_pcma_answer(monkeypatch):
    """The Contact advertises the same codec used by this test's SDP answer."""
    from . import test_automation_originate_ha as originate

    monkeypatch.setattr(originate, "PHONE_CAPABILITIES",
        originate.PHONE_CAPABILITIES.replace(b"RTP/AVP 96", b"RTP/AVP 8").replace(
            b"a=rtpmap:96 L16/16000/1", b"a=rtpmap:8 PCMA/8000/1"))


@pytest.mark.parametrize("provisional", [True, False], ids=["early-noWS", "answered-noWS"])
async def test_rtcp_precedes_browser_connection_and_reuses_same_call_resource(
    lab, monkeypatch, aiohttp_client, hass_admin_user, provisional,
):
    endpoint = PhoneEndpoint(
        endpoint_id="rtcp-no-ws", name="RTCP no WS", username="rtcp-no-ws",
        device_id="rtcp-no-ws-device", kind="browser", availability="available",
        capabilities={"audio", "dtmf"},
    )
    document_id = "rtcp-no-ws-browser-owner"
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document_id,))
    phone = lab.phones[0]
    phone.auto_answer = False
    control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    control.bind(("127.0.0.1", 0))
    control.setblocking(False)
    tasks = []
    call_id = ""
    ws = None

    @web.middleware
    async def authenticated(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[authenticated])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)

    def answer(status):
        request = phone.last_request
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=bedroom"), ("Content-Type", "application/sdp"),
            ("Contact", f"<sip:bedroom@127.0.0.1:{phone.transport.get_extra_info('sockname')[1]}>")]
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=RTCP no card\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP 8\r\n"
            f"a=rtcp:{control.getsockname()[1]} IN IP4 127.0.0.1\r\na=rtpmap:8 PCMA/8000\r\n"
            "a=ptime:20\r\na=sendrecv\r\n").encode()
        phone.transport.sendto(sip.build_response(
            status, "Session Progress" if status == 183 else "OK", headers, body
        ), phone.remote)

    async def wait_for(predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(.005)

    try:
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": endpoint.device_id, "destination": "bedroom0",
            "media_client_id": document_id,
        }, blocking=True, context=context))
        tasks.append(command)
        prepared = await wait_document_media(lab, endpoint.endpoint_id, document_id, command=command)
        call_id = prepared.call_id
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(phone.invited.wait(), 2)
        sip_leg, = [leg for leg in session.legs.values() if leg.dialog is not None]
        client = sip_leg.dialog
        answer(183 if provisional else 200)
        await wait_for(lambda: client.audio_media is not None and client.audio_media.rtcp is not None)
        leg = lab.calls.get_leg_media(call_id, sip_leg.leg_id).audio
        assert leg is client.audio_media
        owner = leg.rtcp
        assert leg.stream.resources["audio-rtcp"][0] is owner
        timer = owner.task
        rtp_source = leg.sender
        assert owner.transport is not None and timer is not None
        assert client.audio_rtcp_socket is None
        source_leg = find_document_participant(session, endpoint.endpoint_id, media_client_id=document_id)
        frame_audio = document_audio_port(source_leg)
        assert frame_audio is prepared.frame_audio and frame_audio.document is None
        # The service can acknowledge admission before document READY; the
        # committed Call and its exact native port remain unanswered.
        phone_state = await lab.hass.services.async_call("voip_stack", "get_phone_state",
            {"device_id": endpoint.device_id}, blocking=True, return_response=True, context=context)
        assert any(row["call_id"] == call_id for row in phone_state["calls"])
        assert phone_state["state"] != "in_call"
        assert client.dialog is None if provisional else client.dialog is not None
        # The peer's SDP is enough to start its RTCP owner. No browser socket or
        # READY exists yet, so the PBX cannot accept this document's Call.
        report, address = await asyncio.wait_for(lab.hass.loop.sock_recvfrom(control, 4096), 4)
        assert struct.unpack_from("!BBH", report) == (0x80, 201, 1)
        assert struct.unpack_from("!I", report, 4)[0] == rtp_source.ssrc
        assert address[1] == client.local_rtp_port + 1
        assert owner.sent_packets == 0
        assert phone.audio.empty()
        document = await open_document_audio(
            lab, http, endpoint.endpoint_id, document_id, command=command,
            call_id=call_id, media=prepared,
        )
        ws = document.socket
        await wait_for(lambda: _ha_softphone_state(lab.hass, endpoint.endpoint_id).get("early_media")
            if provisional else _ha_softphone_state(lab.hass, endpoint.endpoint_id).get("state") == "in_call")
        if provisional:
            assert not session.answer_committed
            assert not session.committed_state.answer_committed
            assert not source_leg.driver.answered
        else:
            await asyncio.wait_for(asyncio.shield(command), 3)
            assert session.answer_committed
        assert document_audio_port(source_leg) is frame_audio and frame_audio.document.current
        assert document.media.frame_audio is frame_audio
        assert sip_leg.media.audio is leg and leg.rtcp is owner and owner.task is timer
        assert leg.sender is rtp_source

        # The same participant becomes an RTP sender when the microphone
        # actually contributes samples. Observe both UDP ports at the peer.
        pcm = struct.pack("<h", 4096) * (frame_audio.input_format.nominal_frame_bytes // 2)
        for _ in range(8):
            await ws.send_bytes(audio_ws.encode_audio_frame(pcm))
        async with asyncio.timeout(3):
            while True:
                raw, _ = await phone.audio.get()
                packet = rtp.parse_packet(raw)
                assert packet.ssrc == rtp_source.ssrc and packet.payload_type == 8
                if any(octet not in {0x55, 0xD5} for octet in packet.payload):
                    break
        async with asyncio.timeout(owner.minimum_interval * 2 + 1):
            while True:
                report, address = await lab.hass.loop.sock_recvfrom(control, 4096)
                if report[1] == 200:
                    break
        assert address[1] == client.local_rtp_port + 1
        assert struct.unpack_from("!BBHI", report) == (0x80, 200, 6, packet.ssrc)
        packets, octets = struct.unpack_from("!II", report, 20)
        assert 0 < packets <= owner.sent_packets and octets >= len(packet.payload)
        assert leg.rtcp is owner and owner.task is timer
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
    assert owner.closed and owner.transport is owner.task is None
    assert frame_audio.closed and frame_audio.document is None
    assert_call_resources_released(lab)
