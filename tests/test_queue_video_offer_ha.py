"""One-way door video survives an automation menu and an agent account fork."""

import asyncio
from io import BytesIO
import socket
import subprocess
from PIL import Image
import pytest
from homeassistant.helpers.script import Script
from homeassistant.helpers.trigger import TriggerConfig
from custom_components.voip_stack import trigger
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.core import rtp, sdp, sip, video_rtp
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_queue_call_ha import queue_lab as queue_lab, lab as lab, trunks as trunks, wait_until, wait_for_bridge
from .test_native_blind_transfer_handoff_ha import attach_video_peer
from .test_automation_originate_ha import assert_call_resources_released, register_shared_phone, PHONE_CAPABILITIES

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
@pytest.mark.parametrize("mode", ["sendonly", "early", "refused", "audio", "inactive"])
async def test_sendonly_door_video_reaches_both_registered_queue_contacts(queue_lab, monkeypatch, mode):
    lab = queue_lab
    lab.runtime.transport_config["video_transcoding_enabled"] = True
    lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    for phone in lab.phones:
        phone.auto_answer = False
        phone.capabilities = PHONE_CAPABILITIES + (
            b"m=video 0 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\n"
            b"a=fmtp:103 profile-level-id=42801f;packetization-mode=1\r\na=recvonly\r\n")
    await register_shared_phone(lab, 0, network=True, peer=lab.phones[1])
    detach = await install_menu(lab)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        attach_video_peer(monkeypatch, lab.phones[1], receiver, "H264", "recvonly", [], 405)
        listener = None
        video.bind(("127.0.0.2", 0))
        direction = "inactive" if mode == "inactive" else "sendonly"
        fmt = sdp.RtpVideoFormat(payload_type=103, profile_level_id="42800d", packetization_mode=1,
                                 level_asymmetry_allowed=False, direction=direction)
        audio = (sdp.RtpPcmFormat(9, "G722", 8000, 1, 20),)
        client, _ = await lab.caller(local_video_rtp_port=video.getsockname()[1],
            video_formats=() if mode == "audio" else (fmt,), video_direction=direction, generic_video_relay=True,
            supported_send_rtp_formats=audio, supported_recv_rtp_formats=audio)
        try:
            result = await client.invite(target="999", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if result == "ringing":
                result = await client.wait_for_final(timeout=3)
            assert result == "in_call"
            await asyncio.wait_for(asyncio.gather(*(p.invited.wait() for p in lab.phones)), 3)
            for phone in lab.phones:
                formats = sdp.offered_video_formats(phone.invites[0].body)
                if mode in {"inactive", "audio"}:
                    assert not formats
                else:
                    assert any(f.direction == "sendonly" and f.encoding == "H264"
                               and f.packetization_mode == 1 and f.profile_level_id == "42800d"
                               for f in formats), phone.invites[0].body

            # A 32x32 red Baseline IDR (libx264, level 1.3), split into
            # independent single-NAL packets before the final ACK is sent.
            bootstrap = (
                bytes.fromhex("6742800dda25b0110000030001000003000a8f142aa0"),
                bytes.fromhex("68ce0fc8"),
                bytes.fromhex("6588843a118a000218f1c00040f63800087949d75e"),
            )
            early = []
            if mode == "early":
                from custom_components.voip_stack.drivers.sip.sip_server_dialogs import SipServerDialogs
                transaction = SipServerDialogs._run_client_transaction

                async def delay_ack(endpoint, **kwargs):
                    response = await transaction(endpoint, **kwargs)
                    if kwargs["method"] == "INVITE" and kwargs["ids"].call_id == client.dialog_ids.call_id:
                        assert response.status_code == 200
                        from custom_components.voip_stack.core import sip
                        offer = sdp.parse_video_sdp(sip.parse_message(kwargs["raw"]).body)
                        assert offer["direction"] == "recvonly"
                        mapping = sdp.offered_video_formats(response.body)[0]
                        for index, nal in enumerate(bootstrap):
                            data = rtp.build_packet(rtp.RtpPacket(mapping.payload_type, 100 + index,
                                90000, 12345, nal, marker=index == 2))
                            video.sendto(data, ("127.0.0.1", offer["media_port"]))
                            early.append(data)
                        await asyncio.sleep(.03)
                    return response

                monkeypatch.setattr(SipServerDialogs, "_run_client_transaction", delay_ack)

            async def accept_offer(_previous, updated, _method):
                async def commit():
                    assert updated.local_video_rtp_port == video.getsockname()[1]
                return commit

            if mode != "refused":
                client.on_media_update = accept_offer
            listener = asyncio.create_task(client.wait_for_dialog_termination())
            lab.phones[1].answer()
            call_id = client.dialog_ids.call_id
            await wait_for_bridge(lab, call_id)
            relay = lab.calls.resource_for(call_id, "relay")
            await asyncio.wait_for(relay.video_upgrade.wait(), 3)
            assert relay.connected
            if mode not in {"sendonly", "early"}:
                assert relay.video_relay is None
                return
            assert relay.video_relay is not None
            assert client.dialog.local_video_direction == "sendonly"
            if mode == "early":
                assert len(early) == 3
                received = []
                async with asyncio.timeout(1):
                    while len(received) < len(bootstrap):
                        raw = await lab.hass.loop.sock_recv(receiver, 2048)
                        if raw[4:8] == bytes.fromhex("2112a442"):
                            continue
                        received.append(rtp.parse_packet(raw))
                assert [p.payload for p in received] == list(bootstrap)
                assert [p.sequence for p in received] == [100, 101, 102]
                return
            # Check delivery on the selected wire, including the actual RTP
            # address negotiated when the source accepted the new offer.
            payload = bytes.fromhex("658884000af26280")
            for seq in range(5):
                packet = rtp.RtpPacket(client.dialog.send_video_format.payload_type, seq,
                    seq * 9000, 12345, payload, marker=True)
                video.sendto(rtp.build_packet(packet),
                    (client.dialog.remote_video_rtp_host, client.dialog.remote_video_rtp_port))
                await asyncio.sleep(.01)
            async with asyncio.timeout(2):
                while True:
                    raw = await lab.hass.loop.sock_recv(receiver, 2048)
                    if raw[4:8] == bytes.fromhex("2112a442"):  # STUN priming
                        continue
                    assert rtp.parse_packet(raw).payload == payload
                    break
        finally:
            detach()
            await client.terminate()
            if listener is not None:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
            await wait_until(lambda: not lab.calls.sessions)
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports


async def install_menu(lab, *, ring=False):
    lab.roster.append(RosterEntry("Entry menu", extension="999",
        metadata={"virtual_endpoint": "automation", "automation_timeout": 30}))
    lab.runtime.directory.replace(lab.roster)
    menu = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
        options={"destination": "Entry menu"}))
    actions = [{"action": "voip_stack.forward",
                "data": {"destination": "DoorGroup" if ring else "401", "on_failure": "terminate"}}]
    if ring:
        actions.insert(0, {"action": "voip_stack.wait_for_dtmf", "data": {"timeout": 0.1}})
    script = Script(lab.hass, actions, "Entry menu", "automation")
    return await menu.async_attach_runner(lambda payload, _, context: lab.hass.async_create_task(
        script.async_run({"trigger": payload}, context)))


JPEG_LIMITS = (b"a=imageattr:26 recv [x=[8:8:240],y=[8:8:240],sar=1.0,q=1.0]\r\n"
               b"a=framerate:10\r\n")


async def verify_jpeg(loop, target, video, receiver):
    stream = await asyncio.to_thread(subprocess.check_output, [
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
        "color=red:size=320x240:rate=10,drawbox=x=106:y=0:w=108:h=240:color=lime:t=fill,"
        "drawbox=x=214:y=0:w=106:h=240:color=blue:t=fill",
        "-frames:v", "9", "-c:v", "libx264", "-threads", "1", "-profile:v", "baseline",
        "-level:v", "1.3", "-tune", "zerolatency", "-x264-params", "aud=1:keyint=100",
        "-bsf:v", "filter_units=remove_types=6", "-f", "h264", "pipe:1",
    ], timeout=5)
    # Exercise a single key frame and small updates, not repeated IDRs.
    pictures = []
    for nal in video_rtp.split_annex_b(stream):
        if nal[0] & 31 == 9:
            pictures.append([])
        else:
            pictures[-1].append(nal)
    assert len(pictures) == 9 and len(stream) < 2048
    decoder = video_rtp.JpegDepacketizer()
    sequence = 1
    frame = None
    async with asyncio.timeout(6):
        for index, units in enumerate(pictures):
            for packet in video_rtp.packetize_annex_b(video_rtp.join_annex_b(units), payload_type=105,
                    sequence=sequence, timestamp=90000 + index * 9000, ssrc=12345, max_payload=510):
                video.sendto(rtp.build_packet(packet), target)
                sequence += 1
            try:
                async with asyncio.timeout(.1):
                    while frame is None:
                        raw = await loop.sock_recv(receiver, 65535)
                        if raw[0] >> 6 != 2:
                            continue
                        chunk = rtp.parse_packet(raw)
                        assert chunk.payload_type == 26
                        frame = decoder.push(chunk)
                break
            except TimeoutError:
                continue
    assert frame is not None
    image = Image.open(BytesIO(frame.data)).convert("RGB")
    assert image.width == 240 and 0 < image.height <= 240
    for channel, x in enumerate((40, 120, 200)):
        pixel = image.getpixel((x, image.height // 2))
        assert pixel[channel] > 170 and all(pixel[n] < 80 for n in range(3) if n != channel)


def camera_sdp(audio_port, video_port, *, initial):
    # The camera keeps its level even on the payload selected by the PBX.
    pt = 103 if initial else 105
    return (f"v=0\r\no=- 1 {1 if initial else 2} IN IP4 127.0.0.2\r\ns=Camera\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n"
            f"m=audio {audio_port} RTP/AVP 9 8 0 {'3 ' if initial else ''}101\r\na=sendrecv\r\n"
            "a=rtpmap:9 G722/8000/1\r\na=rtpmap:8 PCMA/8000/1\r\na=rtpmap:0 PCMU/8000/1\r\n"
            + ("a=rtpmap:3 GSM/8000/1\r\n" if initial else "")
            + "a=rtpmap:101 telephone-event/8000\r\na=fmtp:101 0-11\r\n"
            f"m=video {video_port} RTP/AVP {pt}{' 98' if initial else ''}\r\na=sendonly\r\n"
            f"a=rtpmap:{pt} H264/90000\r\n"
            f"a=fmtp:{pt} profile-level-id=42800d;packetization-mode=1;level-asymmetry-allowed=1\r\n"
            + ("a=rtpmap:98 H263-1998/90000\r\na=fmtp:98 CIF=1;QCIF=1\r\n" if initial else "")).encode()


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
@pytest.mark.parametrize("ring", [False, True], ids=["queue-contacts", "ring-group"])
async def test_sendonly_camera_reinvite_delivers_decoded_jpeg_to_the_answering_contact(queue_lab, ring):
    from .test_queue_agent_wire_ha import Peer
    from .test_trunk_calls_ha import sip_test_account
    from .support.sip_invite_auth import authenticated_invite_retry

    lab = queue_lab
    lab.runtime.transport_config["video_transcoding_enabled"] = True
    # The fixture has already started the listener with its own codec policy.
    for endpoint in sip_endpoint_manager(lab.hass)._dialog_endpoints():
        endpoint.enable_video_transcoding = True
    lab.runtime.endpoints.update("source", username="425", extension="425")
    if not ring:
        lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    lab.runtime.endpoints.update("bedroom1" if ring else "bedroom0", extension="418")
    other, phone = lab.phones
    other.auto_answer = phone.auto_answer = False
    phone.capabilities = PHONE_CAPABILITIES.replace(b"RTP/AVP 96", b"RTP/AVP 96 97").replace(
        b"a=ptime:20", b"a=rtpmap:97 L16/48000/1\r\na=ptime:20") + (
        b"m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=recvonly\r\n" + JPEG_LIMITS)
    if ring:
        from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
        from custom_components.voip_stack.ha.runtime.entry import sip_registrar

        # Different registered accounts ring in parallel, not two Contacts for one agent.
        await register_shared_phone(lab, 1, network=True, expires=0)
        await register_shared_phone(lab, 1, network=True, contact_user="418")
        lab.roster[:] = compose_directory_entries(lab.hass, [], sip_registrar(lab.hass).registered_roster_entries())
        lab.roster.append(RosterEntry("DoorGroup", metadata={
            "group_type": "ring", "members": ["bedroom0", "bedroom1"], "step_timeout": 15,
        }))
    else:
        await register_shared_phone(lab, 0, network=True, peer=phone, contact_user="418")
    account = sip_test_account(lab, "source")
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    call_id = "queue-camera-jpeg"
    transport, camera = await lab.hass.loop.create_datagram_endpoint(
        lambda: Peer("425"), local_addr=("127.0.0.2", 0))
    detach = await install_menu(lab, ring=ring)
    with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as microphone,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver):
        microphone.bind(("127.0.0.2", 0))
        video.bind(("127.0.0.2", 0))
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        ports = (microphone.getsockname()[1], video.getsockname()[1])
        try:
            raw = camera.request("INVITE", "999", call_id, body=camera_sdp(*ports, initial=True))
            transport.sendto(raw, listener)
            challenge = await camera.response(call_id, method="INVITE")
            ack, retry = authenticated_invite_retry(sip.parse_message(raw), challenge, account.username, account.password)
            transport.sendto(ack, listener)
            transport.sendto(retry, listener)
            initial = await camera.response(call_id, method="INVITE")
            assert initial.status_code == 200 and b"m=video 0 RTP/AVP 103 98" in initial.body
            tag = sip.extract_tag(initial.header("To"))
            transport.sendto(camera.request("ACK", "999", call_id, cseq=2, tag=tag), listener)
            await asyncio.wait_for(asyncio.gather(other.invited.wait(), phone.invited.wait()), 3)
            request = phone.last_request
            assert sip.parse_sip_uri(request.uri).user == "418"
            assert b"a=rtpmap:26 JPEG/90000" in request.body and b"a=imageattr:26 send * recv *" in request.body
            assert sdp.parse_video_sdp(request.body)["direction"] == "sendonly"
            assert b"a=rtpmap:97 L16/48000/1" in request.body, request.body
            body = (f"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Display\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                    f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP 97 96 99 98\r\n"
                    "a=rtpmap:97 L16/48000/1\r\na=rtpmap:96 L16/16000/1\r\n"
                    "a=rtpmap:99 telephone-event/48000\r\na=fmtp:99 0-15\r\n"
                    "a=rtpmap:98 telephone-event/16000\r\na=fmtp:98 0-15\r\n"
                    "a=ptime:10\r\na=maxptime:20\r\na=sendrecv\r\n"
                    f"m=video {receiver.getsockname()[1]} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=recvonly\r\n").encode()
            phone.respond(request, phone.remote, 200, body + JPEG_LIMITS)
            # If HA withdraws video, let that transaction finish so that
            # the regression fails on the missing relay, not on a timeout.
            def answer_again():
                phone.respond(phone.last_request, phone.remote, 200, body.split(b"m=video ")[0] + b"m=video 0 RTP/AVP 26\r\n")
            phone.answer = answer_again
            phone.auto_answer = True
            await wait_for_bridge(lab, call_id)
            offer = await asyncio.wait_for(camera.messages.get(), 3)
            assert offer.method == "INVITE" and offer.header("Call-ID") == call_id
            assert b"a=fmtp:105 profile-level-id=42c01f;packetization-mode=1;level-asymmetry-allowed=1" in offer.body, offer.body
            section = sdp.parse_video_sdp(offer.body)
            assert section["direction"] == "recvonly" and b"a=framerate:10" in offer.body
            headers = [(key, offer.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
            headers += [("Contact", f"<sip:425@127.0.0.2:{camera.address[1]}>"), ("Content-Type", "application/sdp")]
            transport.sendto(sip.build_response(200, "OK", headers, camera_sdp(*ports, initial=False)), listener)
            assert (await asyncio.wait_for(camera.messages.get(), 2)).method == "ACK"
            relay = lab.calls.resource_for(call_id, "relay")
            await asyncio.wait_for(relay.video_upgrade.wait(), 4)
            assert relay.connected
            await wait_until(lambda: any(r.method == "CANCEL" for r in other.requests))
            assert len(phone.invites) == 1, phone.invites[-1].body
            assert relay.video_relay is not None and relay.video_relay.transcoding
            assert relay.video_relay.right.send_format.max_framerate == 10
            await verify_jpeg(lab.hass.loop, ("127.0.0.1", section["media_port"]), video, receiver)
            transport.sendto(camera.request("BYE", "999", call_id, cseq=3, tag=tag), listener)
            assert (await camera.response(call_id, method="BYE")).status_code == 200
            await wait_until(lambda: not lab.calls.sessions)
            assert not lab.runtime.media.transcoders
            assert_call_resources_released(lab)
        finally:
            detach()
            try:
                for session in tuple(lab.calls.sessions.values()):
                    await lab.calls.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
            finally:
                transport.close()
