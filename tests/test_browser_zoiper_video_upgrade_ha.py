"""A registered SIP answerer adds its camera to a browser-originated audio call."""

import asyncio

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip, video_rtp
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from .native_document_test_inputs import begin_call, connect_video, drain_tasks, register_documents, until
from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import assert_call_resources_released, lab as lab, PHONE_PASSWORD
from .test_browser_video_lifecycle import encoded_picture, outgoing_center


pytestmark = pytest.mark.ha


def peer_sdp(audio, video, version):
    # The answer rejects video on port zero. A later offer reuses its VP8 PT.
    return (
        f"v=0\r\no=- 22 {version} IN IP4 127.0.0.1\r\ns=Phone\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        f"m=audio {audio} RTP/AVP 8 0 3 101\r\na=rtpmap:101 telephone-event/8000\r\n"
        "a=fmtp:101 0-16\r\na=sendrecv\r\na=rtcp-mux\r\n"
        f"m=video {video} RTP/AVP 104\r\na=rtpmap:104 VP8/90000\r\na=sendrecv\r\na=rtcp-mux\r\n"
    ).encode()


async def tcp_peer(lab, reader, writer, camera, media_port, invited, established, answer, feedback):
    """Authenticate and keep one SIP flow through answer, remote offer, INFO and BYE."""
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization
    from custom_components.voip_stack.drivers.sip.sip_tcp_io import read_sip_stream_message

    port = writer.get_extra_info("sockname")[1]
    contact = f"<sip:bedroom0@127.0.0.1:{port};transport=tcp>"
    uri = f"sip:127.0.0.1:{lab.runtime.transport_config['sip_port']}"

    def via(n):
        return ("Via", f"SIP/2.0/TCP 127.0.0.1:{port};branch=z9hG4bK-zoiper-{n};rport")

    auth = []
    for i in [1, 2]:
        headers = [
            via(i),
            ("From", "<sip:bedroom0@127.0.0.1>;tag=reg"),
            ("To", "<sip:bedroom0@127.0.0.1>"),
            ("Call-ID", "zoiper-reg"),
            ("CSeq", f"{i} REGISTER"),
            ("Contact", contact),
            ("User-Agent", "Zoiper"),
            ("Expires", "60"),
            *auth,
        ]
        writer.write(sip.build_request("REGISTER", uri, headers))
        await writer.drain()
        if i == 1:
            res = sip.parse_message(await read_sip_stream_message(reader))
            assert res.status_code == 401
            auth = [
                (
                    "Authorization",
                    build_digest_authorization(
                        challenge_header=res.header("WWW-Authenticate"),
                        username="bedroom0",
                        password=PHONE_PASSWORD,
                        method="REGISTER",
                        uri=uri,
                    ),
                )
            ]
    invite = target = dialog = None
    while True:
        request = sip.parse_message(await read_sip_stream_message(reader))
        if request.is_response:
            if request.header("CSeq") == "2 REGISTER":
                assert request.status_code == 200
                continue
            if request.status_code >= 200:
                assert request.header("CSeq") == "3 INVITE"
                writer.write(sip.build_request("ACK", target, [via(4), *dialog, ("CSeq", "3 ACK")]))
                await writer.drain()
                answer.set_result(request)
            continue
        if request.method == "ACK":
            if not established.is_set():
                assert invite is not None
                established.set()
                await camera.wait()
                target = str(sip.parse_sip_uri(invite.header("Contact")))
                dialog = [
                    ("From", invite.header("To") + ";tag=zoiper"),
                    ("To", invite.header("From")),
                    ("Call-ID", invite.header("Call-ID")),
                    ("Contact", contact),
                ]
                writer.write(
                    sip.build_request(
                        "INVITE",
                        target,
                        [via(3), *dialog, ("CSeq", "3 INVITE"), ("Content-Type", "application/sdp")],
                        peer_sdp(media_port[0], media_port[1], 2),
                    )
                )
                await writer.drain()
            continue
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        to = request.header("To")
        headers += [("To", to if ";tag=" in to else to + ";tag=zoiper"), ("Contact", contact)]
        body = b""
        if request.method == "INFO" and request.header("Content-Type") == "application/media_control+xml":
            feedback.append(lab.hass.loop.time())
            writer.write(sip.build_response(488, "Not Acceptable Here", headers))
            await writer.drain()
            continue
        if request.method == "INVITE":
            invite = request
            writer.write(sip.build_response(180, "Ringing", headers))
            body = peer_sdp(media_port[0], 0, 1)
            headers.append(("Content-Type", "application/sdp"))
        writer.write(sip.build_response(200, "OK", headers, body))
        await writer.drain()
        if request.method == "OPTIONS":
            invited.set()
        if request.method == "BYE":
            break


@pytest.mark.parametrize("send_camera", [False, True])
@pytest.mark.parametrize("early_frame", [False, True])
async def test_registered_answerer_adds_camera_to_browser_audio_call(
    lab, send_camera, early_frame, hass_admin_user
):
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    endpoint = PhoneEndpoint(
        endpoint_id="test",
        name="Test",
        username="test",
        device_id="test-device",
        kind="sip_account",
        availability="available",
        capabilities={"audio", "video", "dtmf"},
    )
    document = "dashboard-test"
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document,))
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries

    # The UDP registration rings too, but the user's TCP client answers.
    lab.phones[0].auto_answer = False
    tasks = []
    video, control = bind_media_pair()
    audio_sock, audio_ctrl = bind_media_pair()
    reader, writer = await asyncio.open_connection("127.0.0.1", lab.runtime.transport_config["sip_port"])
    camera, invited, established = asyncio.Event(), asyncio.Event(), asyncio.Event()
    feedback = []
    reply = lab.hass.loop.create_future()
    task = asyncio.create_task(
        tcp_peer(
            lab,
            reader,
            writer,
            camera,
            (audio_sock.getsockname()[1], video.getsockname()[1]),
            invited,
            established,
            reply,
            feedback,
        )
    )
    tasks.append(task)
    from .test_browser_media_projection_authority_ha import Connection
    from custom_components.voip_stack.ha.web.websocket_api import websocket_subscribe_account_state

    state_stream = Connection(hass_admin_user)
    session = None
    try:
        await until(invited.is_set, command=task)
        registrar = sip_registrar(lab.hass)
        assert len(registrar.registered_contacts("bedroom0")) == 2
        lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
        lab.runtime.directory.replace(lab.roster)
        websocket_subscribe_account_state(
            lab.hass, state_stream, dict(id=1, endpoint_id=endpoint.endpoint_id, media_client_id=document)
        )
        session, audio, command = await begin_call(
            lab, endpoint, "bedroom0", document, context, tasks, send_video=send_camera, receive_video=True
        )
        await command
        await until(lambda: session.state == "in_call" and established.is_set(), command=task)
        (client,) = [
            leg.dialog
            for leg in session.legs.values()
            if leg.dialog is not None and leg.dialog.signaling_transport == "TCP"
        ]
        assert client.dialog.video_format is None
        camera.set()
        await until(reply.done, command=task)
        answer = reply.result()
        assert answer.status_code == 200, answer
        section = sdp.parse_video_sdp(answer.body)
        expected = "sendrecv" if send_camera else "recvonly"
        assert section and section["direction"] == expected, (answer.body, client.video_offer_formats)
        await until(lambda: _account_state(lab.hass, endpoint.endpoint_id)["video_active"])
        await until(lambda: state_stream.events[-1][1]["video_active"])
        assert state_stream.events[-1][1]["media_owner"] == "self"
        assert state_stream.events[-1][1]["send_video"] is send_camera
        frame = await asyncio.to_thread(encoded_picture, "VP8", "red")
        from custom_components.voip_stack.ha.web.video_ws_view import _active_video_session

        active = _active_video_session(
            lab.hass, endpoint.endpoint_id, document_id=document, call_id=session.call_id
        )

        async def send_frame(sequence, ts):
            for packet in video_rtp.packetize_vp8(
                frame, payload_type=104, sequence=sequence, timestamp=ts, ssrc=0x4567
            ):
                await lab.hass.loop.sock_sendto(
                    video, rtp.build_packet(packet), ("127.0.0.1", section["media_port"])
                )
            return rtp.next_sequence(packet.sequence)

        sequence = 300
        if early_frame:
            # The phone can start sending before the browser opens its video socket.
            sequence = await send_frame(sequence, 90000)
            await until(lambda: active.port.suppressed_frames > 0)
            assert not feedback
        admitted = lab.hass.loop.time()
        media, boundary = await connect_video(lab, session, endpoint.endpoint_id, document, tasks)
        assert media.port.direction == expected
        if early_frame:
            await until(lambda: feedback and feedback[-1] >= admitted, command=task)
        assert boundary.frames.empty()
        await send_frame(sequence, 99000)
        received = await asyncio.wait_for(boundary.frames.get(), 2)
        red, green, blue = await asyncio.to_thread(outgoing_center, received, "VP8")
        assert red > 200 and green < 30 and blue < 30
        await until(lambda: feedback, command=task)
        assert len(feedback) == 1
        assert media.port.document_can_send is send_camera
        assert session.live and not audio.worker.done()
    finally:
        for unsub in state_stream.subscriptions.values():
            unsub()
        camera.set()
        if session and session.live:
            await lab.hass.services.async_call(
                "voip_stack",
                "hangup",
                {"device_id": endpoint.device_id, "call_id": session.call_id},
                blocking=True,
                context=context,
            )
        await drain_tasks(tasks)
        writer.close()
        await writer.wait_closed()
        audio_sock.close()
        audio_ctrl.close()
        video.close()
        control.close()
    assert_call_resources_released(lab)


@pytest.mark.parametrize("agent", ["Zoiper v2.10.20.18", "SIP phone", ""])
async def test_browser_answer_prefers_first_h264_before_vp8(lab, monkeypatch, hass_admin_user, agent):
    """A camera using the first mode-1 payload must not fall through to VP8."""
    await _registered_video_answer(lab, monkeypatch, hass_admin_user,
        user_agent=agent, pt=105, profile="42E020")


@pytest.mark.parametrize(("pt", "profile"), [(103, "42801f"), (105, "42c01f")])
async def test_registered_camera_keeps_existing_browser_h264_payloads(lab, monkeypatch, hass_admin_user, pt, profile):
    """Ordinary registered clients retain both original mode-1 payload mappings."""
    await _registered_video_answer(lab, monkeypatch, hass_admin_user,
        user_agent="SIP camera", pt=pt, profile=profile)


async def _registered_video_answer(lab, monkeypatch, hass_admin_user, *, user_agent, pt, profile):
    import base64
    import subprocess

    from .test_automation_originate_ha import register_shared_phone

    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    endpoint = PhoneEndpoint(endpoint_id="test", name="Test", username="test", device_id="test-device",
        kind="sip_account", availability="available", capabilities={"audio", "video", "dtmf"})
    document = "dashboard-test"
    phone = lab.phones[0]
    audio_sdp = (
        "v=0\r\no=- 22 1 IN IP4 127.0.0.1\r\ns=Phone\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        "m=audio {port} RTP/AVP 98 9 0 8 18 3 101 97\r\na=rtpmap:98 opus/48000/2\r\n"
        "a=fmtp:98 sprop-maxcapturerate=16000; minptime=20; useinbandfec=1\r\n"
        "a=rtpmap:18 G729/8000\r\na=fmtp:18 annexb=no\r\n"
        "a=rtpmap:101 telephone-event/48000\r\na=fmtp:101 0-16\r\n"
        "a=rtpmap:97 telephone-event/8000\r\na=fmtp:97 0-16\r\na=sendrecv\r\na=rtcp-mux\r\n"
    )
    phone.capabilities = audio_sdp.format(port=0).encode()
    await register_shared_phone(lab, 0, network=True, expires=0)
    await register_shared_phone(lab, 0, network=True, user_agent=user_agent)
    context = await register_documents(lab, (endpoint,), hass_admin_user, (document,))

    # Reproduce the observed level 3.2 answer and level 4.0 SPS using an
    # independently generated picture. Never derive the wire PT from the PBX.
    level = "4.0" if profile == "42E020" else "3.1"
    frame = await asyncio.to_thread(subprocess.check_output, [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=red:s=160x120:r=10", "-frames:v", "1", "-c:v", "libx264",
        "-profile:v", "baseline", "-level:v", level, "-threads", "1",
        "-tune", "zerolatency", "-f", "h264", "pipe:1",
    ])
    parameters = [nal for nal in video_rtp.split_annex_b(frame) if nal[0] & 31 in (7, 8)]
    if level == "4.0":
        assert parameters[0][:4] == bytes.fromhex("6742c028")
    sprop = ",".join(base64.b64encode(nal).decode("ascii") for nal in parameters)
    video, control = bind_media_pair()

    def answer():
        body = audio_sdp.format(port=phone.rtp_socket.getsockname()[1]) + (
            f"m=video {video.getsockname()[1]} RTP/AVP {pt} 116 118\r\na=rtpmap:{pt} H264/90000\r\n"
            f"a=fmtp:{pt} profile-level-id={profile}; packetization-mode=1; sprop-parameter-sets={sprop}\r\n"
            "a=rtpmap:116 VP8/90000\r\na=rtpmap:118 H264/90000\r\n"
            f"a=fmtp:118 profile-level-id=42E020; packetization-mode=0; sprop-parameter-sets={sprop}\r\n"
            "a=sendrecv\r\na=rtcp-mux\r\n"
        )
        phone.respond(phone.last_request, phone.remote, 200, body.encode())
        phone.answered.set()

    monkeypatch.setattr(phone, "answer", answer)
    tasks, session = [], None
    try:
        session, audio, command = await begin_call(lab, endpoint, "bedroom0", document, context, tasks,
            send_video=False, receive_video=True)
        await command
        await until(lambda: session.state == "in_call")
        offer = sdp.parse_video_sdp(phone.invites[0].body)
        assert offer["direction"] == "recvonly" and offer["rtpmap"][pt] == "H264/90000"
        formats = sdp.offered_video_formats(phone.invites[0].body)
        assert [(f.payload_type, f.profile_level_id) for f in formats if f.encoding == "H264"] == [
            (105, "42c028"), (103, "42801f")]
        if level == "4.0":
            assert formats[0].payload_type == pt
        client, = (leg.dialog for leg in session.legs.values() if leg.dialog is not None)
        assert client.signaling_transport == "UDP"
        incoming = client.dialog.recv_video_format
        assert (incoming.encoding, incoming.payload_type, incoming.packetization_mode) == ("H264", pt, 1)
        media, boundary = await connect_video(lab, session, endpoint.endpoint_id, document, tasks)
        assert media.port.direction == "recvonly" and not media.port.document_can_send
        assert boundary.contracts[-1]["receive"]["encoding"] == "H264"
        assert _account_state(lab.hass, endpoint.endpoint_id)["video_receive_format"] == "H264/90000"
        packets = video_rtp.packetize_annex_b(frame, payload_type=pt, sequence=300,
            timestamp=90000, ssrc=0x4567, max_payload=42)
        assert any(packet.payload[:2] == bytes.fromhex("7c85") for packet in packets)
        for packet in packets:
            await lab.hass.loop.sock_sendto(video, rtp.build_packet(packet), ("127.0.0.1", offer["media_port"]))
        received = await asyncio.wait_for(boundary.frames.get(), 2)
        red, green, blue = await asyncio.to_thread(outgoing_center, received, "H264")
        assert red > 200 and green < 30 and blue < 30
        assert session.live and not audio.worker.done()
    finally:
        if session and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": endpoint.device_id, "call_id": session.call_id,
            }, blocking=True, context=context)
        await drain_tasks(tasks)
        video.close()
        control.close()
    assert_call_resources_released(lab)
