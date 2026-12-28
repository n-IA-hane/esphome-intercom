"""Registered answerer re-offers H.264 after declining an ESP JPEG call."""

import asyncio
import base64
import socket
import subprocess
from unittest.mock import AsyncMock

import av
import numpy as np
import pytest

from custom_components.voip_stack.core import rtp, sdp, sip, video_rtp
from custom_components.voip_stack.core.opus_codec import OpusDecoder, OpusEncoder
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_invite_size import InviteSizePolicy
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .sip_peer_sockets import bind_media_pair
from .terminal_test_inputs import legacy_intent_from
from .test_automation_originate_ha import assert_call_resources_released, lab as lab, refresh_shared_phone
from .test_bridge_video_framerate_wire_ha import _jpeg_frame
from .test_browser_video_lifecycle import encoded_picture
from .test_trunk_calls_ha import sip_test_account

pytestmark = pytest.mark.ha


class EspPeer(SipCallClient):
    """Model the ESP's own offer independently of the PBX's offer planner."""

    def _render_initial_offer(self, plan):
        if self.video_direction == "recvonly":
            return (
                "v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Round\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n"
                f"m=audio {self.local_rtp_port} RTP/AVP 96 97 120 122 126\r\n"
                "a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\n"
                "a=rtpmap:120 telephone-event/8000\r\na=rtpmap:122 telephone-event/16000\r\n"
                "a=rtpmap:126 telephone-event/48000\r\na=ptime:10\r\na=maxptime:20\r\na=sendrecv\r\n"
                f"m=video {self.local_video_rtp_port} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
                "a=imageattr:26 recv [x=[8:8:240],y=[8:8:240],sar=1.0,q=1.0]\r\n"
                "a=framerate:10\r\na=recvonly\r\n"
            )
        return (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=P4\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n"
            f"m=audio {self.local_rtp_port} RTP/AVP 96 97 9 120 122 126\r\n"
            "a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\na=rtpmap:9 G722/8000/1\r\n"
            "a=rtpmap:120 telephone-event/8000\r\na=rtpmap:122 telephone-event/16000\r\n"
            "a=rtpmap:126 telephone-event/48000\r\na=ptime:20\r\na=sendrecv\r\n"
            f"m=video {self.local_video_rtp_port} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
            "a=imageattr:26 send [x=800,y=800,sar=1.0] recv [x=[8:8:800],y=[8:8:800],sar=1.0,q=1.0]\r\n"
            "a=framerate:10\r\na=sendrecv\r\n"
        )


def peer_sdp(audio_port, video_port, version):
    # The answerer assigns its own event PTs. PT 101 is 8 kHz in the HA
    # offer, but 48 kHz in both the peer's answer and its subsequent offer.
    return (
        f"v=0\r\no=- 22 {version} IN IP4 127.0.0.1\r\ns=Peer\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        f"m=audio {audio_port} RTP/AVP 98 9 0 8 18 3 101 97\r\n"
        "a=rtpmap:98 opus/48000/2\r\na=rtpmap:18 G729/8000\r\n"
        "a=rtpmap:101 telephone-event/48000\r\na=rtpmap:97 telephone-event/8000\r\na=sendrecv\r\n"
        f"m=video {video_port} RTP/AVP 105 116 118\r\na=rtpmap:105 H264/90000\r\n"
        "a=fmtp:105 profile-level-id=42e020;packetization-mode=1;level-asymmetry-allowed=1\r\n"
        "a=rtpmap:116 VP8/90000\r\na=rtpmap:118 H264/90000\r\n"
        "a=fmtp:118 profile-level-id=42e020;packetization-mode=0\r\na=sendrecv\r\n"
    ).encode()


async def video_upgrade(phone, video_port, monkeypatch, *, cseq=2, direction="sendrecv", sprop="", offer=None):
    replies = asyncio.Queue()
    receive = phone.datagram_received

    def observe(raw, address):
        msg = sip.parse_message(raw)
        if msg.is_response and msg.header("CSeq") == f"{cseq} INVITE":
            replies.put_nowait(msg)
        else:
            receive(raw, address)

    monkeypatch.setattr(phone, "datagram_received", observe)
    request = phone.last_request
    port = phone.transport.get_extra_info("sockname")[1]
    target = str(sip.parse_sip_uri(request.header("Contact")))
    headers = [
        ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-zoiper-video-{cseq};rport"),
        ("From", request.header("To") + ";tag=bedroom"),
        ("To", request.header("From")), ("Call-ID", request.header("Call-ID")),
        ("Contact", f"<sip:bedroom@127.0.0.1:{port}>"),
    ]
    if offer is None:
        offer = peer_sdp(phone.rtp_socket.getsockname()[1], video_port, cseq)
    if sprop:
        offer = offer.replace(b"level-asymmetry-allowed=1", f"sprop-parameter-sets={sprop}".encode())
    offer = offer.removesuffix(b"a=sendrecv\r\n") + f"a={direction}\r\n".encode()
    phone.transport.sendto(sip.build_request("INVITE", target, headers + [
        ("CSeq", f"{cseq} INVITE"), ("Content-Type", "application/sdp")], offer), phone.remote)
    async with asyncio.timeout(5):
        while (reply := await replies.get()).status_code < 200:
            pass
    if 200 <= reply.status_code < 300:
        headers[0] = ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-zoiper-ack-{cseq};rport")
    phone.transport.sendto(sip.build_request("ACK", target, headers + [("CSeq", f"{cseq} ACK")]), phone.remote)
    return reply


async def check_audio(relay, p4_socket, phone, phase):
    """Distinguish both directions and the pre/post-upgrade audio with different tones."""
    loop = asyncio.get_running_loop()
    assert relay.left.rtp_format.encoding == "L16" and relay.right.rtp_format.encoding == "OPUS"
    encoder = OpusEncoder(48000, 1, frame_ms=relay.right.rtp_format.frame_ms)
    decoder = OpusDecoder(48000, 1)
    for side, source, freq in (("left", p4_socket, 600 + 200 * phase),
                               ("right", phone.rtp_socket, 1200 + 200 * phase)):
        fmt = getattr(relay, side).rtp_format
        samples = int(fmt.sample_rate * fmt.frame_ms / 1000)
        wave = np.sin(np.arange(samples) * 2 * np.pi * freq / fmt.sample_rate) * 10000
        for seq in range(phase * 10, phase * 10 + 10):
            payload = wave.astype(">i2").tobytes() if side == "left" else encoder.encode(wave.astype("<i2").tobytes())
            packet = rtp.RtpPacket(fmt.payload_type, seq, seq * samples, 0x1234 + (side == "right"), payload)
            await loop.sock_sendto(source, rtp.build_packet(packet), ("127.0.0.1", getattr(relay, f"{side}_port")))
        destination = relay.right if side == "left" else relay.left
        expected = destination.outbound_rtp_format
        async with asyncio.timeout(3):
            while True:
                raw = (await phone.audio.get())[0] if side == "left" else await loop.sock_recv(p4_socket, 65535)
                if len(raw) < 12 or raw[1] & 127 != expected.payload_type:
                    continue
                payload = rtp.parse_packet(raw).payload
                if not payload:
                    continue
                received = (np.frombuffer(decoder.decode(payload), dtype="<i2") if side == "left"
                            else np.frombuffer(payload, dtype=">i2"))
                if received.size and np.max(np.abs(received)) > 500:
                    peak = np.argmax(np.abs(np.fft.rfft(received))) * expected.sample_rate / received.size
                    if abs(peak - freq) < 30:
                        break


async def check_video(video, camera, peer):
    """Decode real JPEG-to-H.264 and H.264-to-JPEG RTP in opposite colors."""
    loop = asyncio.get_running_loop()
    jpeg = await _jpeg_frame((800, 800))
    h264 = await asyncio.to_thread(encoded_picture, "H264", "blue")
    for source, target, port, frame, packetize, src_pt, dst_pt, depacketizer, codec, color in (
        (camera, peer, video.left_port, jpeg, video_rtp.packetize_jpeg, 26, 105,
         video_rtp.H264Depacketizer(), "h264", 0),
        (peer, camera, video.right_port, h264, video_rtp.packetize_annex_b, 105, 26,
         video_rtp.JpegDepacketizer(), "mjpeg", 2),
    ):
        async def send():
            sequence = 300
            for index in range(30):
                for packet in packetize(frame, payload_type=src_pt, sequence=sequence,
                                        timestamp=90000 + index * 9000, ssrc=0x4567):
                    await loop.sock_sendto(source, rtp.build_packet(packet), ("127.0.0.1", port))
                    sequence = rtp.next_sequence(packet.sequence)
                await asyncio.sleep(.1)  # 10 fps, including FFmpeg probe and decode latency.

        sender = asyncio.create_task(send())
        seen = set()
        try:
            async with asyncio.timeout(5):
                while True:
                    raw = await loop.sock_recv(target, 65535)
                    if len(raw) < 12:
                        continue
                    seen.add(raw[1] & 127)
                    if raw[1] & 127 != dst_pt:
                        continue
                    picture = depacketizer.push(rtp.parse_packet(raw))
                    if picture is not None:
                        break
        except TimeoutError:
            pytest.fail(f"{codec}: PTs={seen} transcode={video.transcoded_input_packets}/"
                        f"{video.transcoded_output_packets} drops={video.rtp_drop_reasons}")
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        decoder = av.CodecContext.create(codec, "r")
        frames = decoder.decode(av.Packet(picture.data)) + decoder.decode(None)
        decoded = frames[0].to_image().convert("RGB")
        pixel = decoded.getpixel((decoded.width // 2, decoded.height // 2))
        assert pixel[color] > 180 and sum(pixel) - pixel[color] < 80


def portrait_frame(color):
    return subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        f"color=c={color}:s=1080x2400:r=10", "-frames:v", "1", "-c:v", "libx264",
        "-threads", "1", "-profile:v", "baseline", "-tune", "zerolatency", "-f", "h264", "pipe:1",
    ])


async def check_round_resume(relay, client, receiver, phone, video, camera, monkeypatch, blue, sprop):
    """Inactive retires the converter. A new accepted offer needs a fresh worker."""
    port = video.getsockname()[1]
    ports = (relay.left_port, relay.right_port)
    sequence, timestamp = 300, 90000

    async def picture(frame, channel):
        nonlocal sequence, timestamp
        loop = asyncio.get_running_loop()
        decoder = video_rtp.JpegDepacketizer()
        for _ in range(30):
            for packet in video_rtp.packetize_annex_b(frame, payload_type=105, sequence=sequence,
                                                      timestamp=timestamp, ssrc=0x4567):
                await loop.sock_sendto(video, rtp.build_packet(packet), ("127.0.0.1", relay.right_port))
                sequence = rtp.next_sequence(packet.sequence)
            timestamp += 9000
            try:
                async with asyncio.timeout(.1):
                    while True:
                        raw, source = await loop.sock_recvfrom(camera, 65535)
                        if len(raw) < 12 or raw[1] & 127 != 26:
                            continue
                        assert source == ("127.0.0.1", relay.left_port)
                        jpeg = decoder.push(rtp.parse_packet(raw))
                        if jpeg is None:
                            continue
                        decoded = av.CodecContext.create("mjpeg", "r").decode(av.Packet(jpeg.data))[0].to_image()
                        assert decoded.size == (112, 240)
                        pixel = decoded.convert("RGB").getpixel((56, 120))
                        if pixel[channel] > 180 and sum(pixel) - pixel[channel] < 80:
                            return
            except TimeoutError:
                continue
        pytest.fail(f"No new JPEG on the round receiver, drops={relay.rtp_drop_reasons}")

    await picture(blue, 2)
    for cseq, direction, expected in ((3, "inactive", "inactive"), (4, "sendrecv", "recvonly")):
        async with asyncio.timeout(3):
            while client.remote_offer_pending or receiver.remote_offer_pending:
                await asyncio.sleep(0)
        reply = await video_upgrade(phone, port, monkeypatch, cseq=cseq, direction=direction, sprop=sprop)
        assert reply.status_code == 200
        section = sdp.parse_video_sdp(reply.body)
        assert section and section["direction"] == expected, reply.body
        assert section["media_port"] == relay.right_port
        async with asyncio.timeout(3):
            while client.remote_offer_pending or receiver.remote_offer_pending:
                await asyncio.sleep(0)
        assert relay.transcodes_from("right") == (direction != "inactive")
        assert not relay.transcodes_from("left")
        assert (relay.left_port, relay.right_port) == ports
    await picture(await asyncio.to_thread(portrait_frame, "red"), 0)


@pytest.mark.parametrize(("hangup", "receive_only"), [
    pytest.param("p4", False, id="p4"),
    pytest.param("zoiper", False, id="zoiper"),
    pytest.param("round", True, id="round-resume"),
])
async def test_registered_answerer_adds_h264_to_p4_jpeg_call(lab, monkeypatch, hangup, receive_only):
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_TRANSCODING: True})
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host",
                        AsyncMock(return_value="127.0.0.1"))
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    lab.runtime.endpoints.update("bedroom0", availability="available")
    # No pinned video codec in the registered Contact's audio OPTIONS.
    # HA must therefore offer both the source JPEG and its H.264 fallback.
    await refresh_shared_phone(lab, 0, capabilities=peer_sdp(0, 0, 0).split(b"m=video")[0])
    phone = lab.phones[0]

    def answer_audio():
        phone.respond(phone.last_request, phone.remote, 200, peer_sdp(phone.rtp_socket.getsockname()[1], 0, 1))
        phone.answered.set()

    monkeypatch.setattr(phone, "answer", answer_audio)
    account = sip_test_account(lab, "bedroom1", audio_codecs=["L16", "G722"])
    video, control = bind_media_pair()
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    camera = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for sock in (audio, camera):
        sock.bind(("127.0.0.2", 0))
        sock.setblocking(False)
    jpeg = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=10,
        image_attributes=sdp.parse_imageattr("26 send [x=800,y=800,sar=1.0] recv [x=[8:8:800],y=[8:8:800],sar=1.0,q=1.0]")[1])
    sprop = ""
    if receive_only:
        jpeg = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=10,
            image_attributes=sdp.parse_imageattr("26 recv [x=[8:8:240],y=[8:8:240],sar=1.0,q=1.0]")[1])
        blue = await asyncio.to_thread(portrait_frame, "blue")
        sprop = ",".join(base64.b64encode(nal).decode("ascii") for nal in video_rtp.split_annex_b(blue)
                         if nal[0] & 31 in (7, 8))
        assert sprop
    p4 = EspPeer(local_ip="127.0.0.2", local_name="P4", local_sip_port=0,
        username=account.username, password=account.password, local_rtp_port=audio.getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=20)],
        local_video_rtp_port=camera.getsockname()[1],
        video_formats=(jpeg,), generic_video_relay=True,
        video_direction="recvonly" if receive_only else "sendrecv")
    if receive_only:
        p4.invite_size_policy = InviteSizePolicy(path_mtu=4096)
    updates = []

    async def accept(previous, updated, method):
        async def commit():
            updates.append((method, previous, updated))
        return commit

    p4.on_media_update = accept
    watcher = None
    try:
        result = await p4.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await p4.wait_for_final(timeout=3)
        assert result == "in_call", phone.last_request.body if phone.last_request else result
        call_id = p4.dialog_ids.call_id
        watcher = asyncio.create_task(p4.wait_for_dialog_termination())
        session = lab.calls.get_session(call_id)
        relay = lab.calls.resource_for(call_id, "relay")
        client = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_for(call_id)[1])
        assert client.dialog.video_format is None and p4.dialog.video_format is None
        assert relay.video_relay is None
        assert [f.payload_type for f in sdp.offered_video_formats(phone.last_request.body)] == [26, 105], phone.last_request.body
        assert {(f.payload_type, f.sample_rate) for f in sdp.offered_dtmf_formats(phone.last_request.body)} == {(101, 8000), (96, 48000)}
        audio_owners = (relay.left_media, relay.right_media, relay.left_port, relay.right_port)
        await check_audio(relay, audio, phone, 0)
        before_upgrade = client.dialog
        answer = await video_upgrade(phone, video.getsockname()[1], monkeypatch, sprop=sprop)
        assert answer.status_code == 200
        assert sdp.parse_video_sdp(answer.body), answer.body
        async with asyncio.timeout(3):
            while client.dialog is before_upgrade or not updates:
                await asyncio.sleep(0)
        assert client.dialog.call_id == before_upgrade.call_id
        assert answer.header("Call-ID") == before_upgrade.call_id
        assert p4.dialog.video_format.encoding == "JPEG"
        assert client.dialog.video_format.encoding == "H264"
        assert relay.video_relay is not None
        assert relay.video_relay.transcodes_from("left") == (not receive_only)
        assert relay.video_relay.transcodes_from("right")
        assert [(method, new.video_format.encoding) for method, _, new in updates] == [("INVITE", "JPEG")]
        _, before, after = updates[0]
        assert before.call_id == after.call_id == call_id
        for direction in ("send_format", "recv_format"):
            old, new = getattr(before, direction), getattr(after, direction)
            assert (old.payload_type, old.sample_rate, old.frame_ms) == (
                new.payload_type, new.sample_rate, new.frame_ms)
        assert before.audio_payloads.receive == after.audio_payloads.receive
        assert p4.dialog.local_video_direction == client.dialog.local_video_direction == (
            "recvonly" if receive_only else "sendrecv")
        assert {(f.payload_type, f.sample_rate) for f in sdp.offered_dtmf_formats(answer.body)} == {(101, 8000), (96, 48000)}
        assert {(f.payload_type, f.sample_rate) for f in client.dialog.send_dtmf_formats} == {(101, 48000), (97, 8000)}
        assert lab.calls.resource_for(call_id, "relay") is relay
        assert audio_owners == (relay.left_media, relay.right_media, relay.left_port, relay.right_port)
        await check_audio(relay, audio, phone, 1)
        if receive_only:
            assert p4.signaling_transport == client.signaling_transport == "UDP"
            await check_round_resume(relay.video_relay, client, p4, phone, video, camera, monkeypatch, blue, sprop)
            assert audio_owners == (relay.left_media, relay.right_media, relay.left_port, relay.right_port)
            await check_audio(relay, audio, phone, 2)
        else:
            await check_video(relay.video_relay, camera, video)
        if hangup != "zoiper":
            assert p4.bye()
        else:
            phone.remote_hangup(cseq=3)
        await asyncio.wait_for(session.termination_started.wait(), 3)
        task = lab.calls.request_termination(call_id, session.termination_intent)
        if task is not None:
            await task
        if hangup != "zoiper":
            await asyncio.wait_for(phone.bye.wait(), 2)
        else:
            await asyncio.wait_for(watcher, 2)
            assert p4.dialog is None
        assert not lab.runtime.media.transcoders
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert_call_resources_released(lab)
    finally:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await p4.close()
        for active in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(active.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        for sock in (audio, camera, video, control):
            sock.close()
