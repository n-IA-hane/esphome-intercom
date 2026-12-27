"""One-way H.264 door video reaches the JPEG-only winner of a SIP ring group."""

import asyncio
from io import BytesIO
import socket

from PIL import Image
import pytest
from homeassistant.helpers.script import Script
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack import trigger
from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.ha.configuration.const import CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import (
    PHONE_CAPABILITIES, assert_call_resources_released, refresh_shared_phone,
)
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
@pytest.mark.parametrize("route", ["direct", "forward"])
async def test_ring_group_converts_sendonly_door_to_jpeg_winner(queue_lab, route):
    via_menu = route == "forward"
    lab = queue_lab
    lab.runtime.transport_config[CONF_VIDEO_TRANSCODING] = True
    other, spotpear = lab.phones
    for phone in lab.phones:
        phone.auto_answer = False
    await refresh_shared_phone(lab, 0, capabilities=PHONE_CAPABILITIES + (
        b"m=video 0 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\n"
        b"a=fmtp:103 profile-level-id=42801f;packetization-mode=1\r\na=recvonly\r\n"))
    await refresh_shared_phone(lab, 1, capabilities=PHONE_CAPABILITIES + (
        b"m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=framerate:10\r\na=recvonly\r\n"))
    lab.roster.append(RosterEntry("DoorGroup", metadata={
        "group_type": "ring", "members": ["bedroom0", "bedroom1"], "step_timeout": 15,
    }))
    if via_menu:
        lab.roster.append(RosterEntry("Entry menu", extension="999",
            metadata={"virtual_endpoint": "automation", "automation_timeout": 30}))
    lab.runtime.directory.replace(lab.roster)
    # A red 32x32 Baseline IDR (libx264, level 1.3) matches profile 42800d.
    picture = bytes.fromhex(
        "000000016742800dda25b0110000030001000003000a8f142aa0"
        "0000000168ce0fc8"
        "000000016588843a118a000218f1c00040f63800087949d75e")
    output, control = bind_media_pair()
    with output, control, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as video:
        video.bind(("127.0.0.2", 0))
        fmt = sdp.RtpVideoFormat(payload_type=103, profile_level_id="42800d", packetization_mode=1,
                                 level_asymmetry_allowed=False, direction="sendonly")
        audio = (sdp.RtpPcmFormat(9, "G722", 8000, 1, 20),)
        client, _ = await lab.caller(local_video_rtp_port=video.getsockname()[1],
            video_formats=(fmt,), video_direction="sendonly", generic_video_relay=True,
            supported_send_rtp_formats=audio, supported_recv_rtp_formats=audio)
        detach = None
        try:
            if via_menu:
                menu = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
                    options={"destination": "Entry menu"}))
                actions = [{"action": "voip_stack.forward",
                    "data": {"destination": "DoorGroup", "on_failure": "terminate"}}]
                script = Script(lab.hass, actions, "Entry menu", "automation")
                detach = await menu.async_attach_runner(lambda payload, _, context: lab.hass.async_create_task(
                    script.async_run({"trigger": payload}, context)))
            result = await client.invite(target="999" if via_menu else "DoorGroup", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            assert result == "ringing"
            await asyncio.wait_for(asyncio.gather(*(p.invited.wait() for p in lab.phones)), 3)
            request, = spotpear.invites
            assert not other.answered.is_set()
            assert any(f.encoding == "H264" and f.direction == "sendonly"
                       for f in sdp.offered_video_formats(other.invites[0].body))
            assert any(f.encoding == "JPEG" and f.direction == "sendonly"
                       for f in sdp.offered_video_formats(request.body)), request.body
            pcm = next(f for f in sdp.offered_pcm_formats(request.body)
                       if f.encoding == "L16" and f.sample_rate == 16000)
            body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Receiver\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                    f"m=audio {spotpear.rtp_socket.getsockname()[1]} RTP/AVP {pcm.payload_type}\r\n"
                    f"a=rtpmap:{pcm.payload_type} L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n"
                    f"m=video {output.getsockname()[1]} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
                    "a=framerate:10\r\na=imageattr:26 recv [x=[8:8:240],y=[8:8:240],sar=1.0,q=1.0]\r\na=recvonly\r\n")
            spotpear.respond(request, spotpear.remote, 200, body.encode())
            assert await client.wait_for_final(timeout=3) == "in_call"
            call_id = client.dialog_ids.call_id
            await wait_for_bridge(lab, call_id)
            await wait_until(lambda: any(r.method == "CANCEL" for r in other.requests))
            await wait_until(lambda: any(r.method == "ACK" for r in spotpear.requests))
            relay = lab.calls.resource_for(call_id, "relay")
            assert relay.video_relay is not None and relay.video_relay.transcoding
            assert client.dialog.local_video_direction == "sendonly"
            assert client.dialog.send_video_format.encoding == "H264"
            decoder = video_rtp.JpegDepacketizer()
            seq, timestamp, frame = 1, 90000, None
            async with asyncio.timeout(6):
                while frame is None:
                    for packet in video_rtp.packetize_annex_b(picture,
                            payload_type=client.dialog.send_video_format.payload_type,
                            sequence=seq, timestamp=timestamp, ssrc=42, max_payload=1100):
                        video.sendto(rtp.build_packet(packet),
                            (client.dialog.remote_video_rtp_host, client.dialog.remote_video_rtp_port))
                        seq += 1
                    timestamp += 9000
                    try:
                        async with asyncio.timeout(.1):
                            while frame is None:
                                data = await lab.hass.loop.sock_recv(output, 65535)
                                if data[4:8] != bytes.fromhex("2112a442"):
                                    image = rtp.parse_packet(data)
                                    assert image.payload_type == 26
                                    frame = decoder.push(image)
                    except TimeoutError:
                        pass
            with Image.open(BytesIO(frame.data)) as decoded:
                assert decoded.format == "JPEG"
                assert all(0 < n <= 240 for n in decoded.size)
                red, green, blue = decoded.convert("RGB").getpixel((decoded.width // 2, decoded.height // 2))
                assert red > 200 and green < 30 and blue < 30
        finally:
            if detach:
                detach()
            await client.terminate()
            await wait_until(lambda: not lab.calls.sessions)
        assert not lab.runtime.media.transcoders
        assert not lab.runtime.media_streams.snapshot()
        assert_call_resources_released(lab)
