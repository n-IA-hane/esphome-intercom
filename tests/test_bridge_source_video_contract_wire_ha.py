"""Both UAC bridge sides add/remove video through the permanent AV engine."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
from PIL import Image
from dataclasses import replace
import json
import re
import struct
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.ha.media.bridge_media_updates import bridge_media_binder
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
from custom_components.voip_stack.core import sdp, sip, rtp, video_rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
from custom_components.voip_stack.drivers.sip.bridge_contract import dialog_video_rtp_peer
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
from .permanent_media_support import registered_relay, publish_relay_strategies
from .sip_peer_sockets import bind_media_pair
from .test_bridge_video_framerate_wire_ha import _jpeg_frame

pytestmark = pytest.mark.ha
JPEG = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG")


class Peer(asyncio.DatagramProtocol):
    def __init__(self, *, initial_video, vp8_pt=None):
        self.vp8_pt = vp8_pt
        self.initial_video = initial_video
        self.audio, self.rtcp = bind_media_pair()
        self.video, self.video_rtcp = bind_media_pair()
        self.requests = []
        self.responses = asyncio.Queue()
        self.transport = None
        self.address = None
        self.audio_format = None
        self.answer_ms = 20

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            self.responses.put_nowait(message)
            return
        self.requests.append(message)
        self.address = address
        if message.method == "ACK":
            return
        headers = [("Via", message.header("Via")), ("From", message.header("From")),
            ("To", message.header("To") if ";tag=" in message.header("To") else message.header("To") + ";tag=wire-peer"),
            ("Call-ID", message.header("Call-ID")), ("CSeq", message.header("CSeq")),
            ("Contact", f"<sip:peer@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}>")]
        body = ""
        if message.method == "INVITE":
            self.audio_format = sdp.offered_pcm_formats(message.body)[0]
            audio = replace(self.audio_format, frame_ms=self.answer_ms)
            first = sum(request.method == "INVITE" for request in self.requests) == 1
            offered = sdp.offered_video_formats(message.body)
            active = bool(sdp.parse_video_sdp(message.body)) and (self.initial_video or not first)
            body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", self.audio.getsockname()[1],
                audio, audio, remote_sdp=message.body, audio_rtcp=True,
                video_port=self.video.getsockname()[1] if active else 0,
                video_format=offered[0] if offered else JPEG,
                video_direction=sdp.local_direction_for_remote(offered[0].direction) if active else "inactive")
            body = re.sub(r"a=ptime:[^\r]+", f"a=ptime:{self.answer_ms}", body)
            if active and self.vp8_pt and any(fmt.encoding == "VP8" for fmt in offered):
                body = body.replace("RTP/AVP 26\r\n",
                    f"RTP/AVP 26 {self.vp8_pt}\r\na=rtpmap:{self.vp8_pt} VP8/90000\r\n")
            headers.append(("Content-Type", "application/sdp"))
        self.transport.sendto(sip.build_response(200, "OK", headers, body.encode()), address)

    async def offer(self, client, *, video, sequence=81):
        dialog = client.dialog
        port = self.transport.get_extra_info("sockname")[1]
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-fullsource-{sequence};rport"),
            ("From", f"<{dialog.remote_uri}>;tag={client.dialog_ids.remote_tag}"),
            ("To", f"<{dialog.local_uri}>;tag={client.dialog_ids.local_tag}"),
            ("Call-ID", dialog.call_id), ("CSeq", f"{sequence} INVITE"),
            ("Contact", f"<sip:peer@127.0.0.1:{port}>"), ("Content-Type", "application/sdp")]
        fmt = self.audio_format
        body = (f"v=0\r\no=- 1 {sequence} IN IP4 127.0.0.1\r\ns=Independent full AV offer\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {self.audio.getsockname()[1]} RTP/AVP {fmt.payload_type}\r\n"
            f"a=rtpmap:{fmt.payload_type} {fmt.encoding}/{fmt.sample_rate}\r\na=ptime:10\r\na=sendrecv\r\n"
            f"a=rtcp:{self.rtcp.getsockname()[1]} IN IP4 127.0.0.1\r\n"
            f"m=video {self.video.getsockname()[1] if video else 0} RTP/AVP 26\r\n"
            f"a=rtpmap:26 JPEG/90000\r\na={'sendrecv' if video else 'inactive'}\r\n")
        self.transport.sendto(sip.build_request("INVITE", dialog.local_uri, headers, body.encode()), self.address)
        async with asyncio.timeout(3):
            while True:
                response = await self.responses.get()
                if response.header("CSeq") == f"{sequence} INVITE" and response.status_code >= 200:
                    break
        ack = [(key, value) for key, value in headers if key not in {"CSeq", "Content-Type"}]
        ack.append(("CSeq", f"{sequence} ACK"))
        self.transport.sendto(sip.build_request("ACK", dialog.local_uri, ack), self.address)
        return response

    def close(self):
        self.transport.close()
        for sock in (self.audio, self.rtcp, self.video, self.video_rtcp):
            sock.close()


@asynccontextmanager
async def connected(initial_video, *, multi=False):
    peers, clients, watchers, audio, streams = [], [], [], [], []
    relay = None
    try:
        for index in range(2):
            data, control = bind_media_pair()
            audio_stream = MediaStream(data.getsockname()[1], rtp_socket=data, rtcp_socket=control)
            data, control = bind_media_pair()
            stream = MediaStream(data.getsockname()[1], rtp_socket=data, rtcp_socket=control)
            streams.append(stream)
            transport, peer = await asyncio.get_running_loop().create_datagram_endpoint(
                lambda: Peer(initial_video=initial_video, vp8_pt=116 + index if multi else None), local_addr=("127.0.0.1", 0))
            peers.append(peer)
            client = SipCallClient(local_ip="127.0.0.1", local_name=f"source-{index}",
                local_sip_port=0, local_rtp_port=audio_stream.local_port,
                local_video_rtp_port=stream.local_port, audio_rtcp_min_interval=5,
                video_formats=(JPEG, sdp.RtpVideoFormat(104 + index, encoding="VP8")) if multi else (JPEG,),
                supported_formats=(AudioFormat(16000, "s16le", 1, 20),))
            clients.append(client)
            assert await client.invite(target="peer", remote_host="127.0.0.1",
                remote_sip_port=transport.get_extra_info("sockname")[1], timeout=1) == "in_call"
            watchers.append(asyncio.create_task(client.wait_for_dialog_termination()))
            audio.append(AudioMediaLeg(audio_contract_from_negotiated(client.dialog), audio_stream))
            client.audio_media, client.audio_stream = audio[-1], audio_stream
            client.video_stream = stream
        relay = SipRtpRelay(left_media=audio[0], right_media=audio[1])
        if initial_video:
            video = SipVideoRtpRelay(left=dialog_video_rtp_peer(clients[0].dialog),
                right=dialog_video_rtp_peer(clients[1].dialog), left_stream=streams[0], right_stream=streams[1])
            await video.start()
            relay.attach_video_relay(video)
        context = registered_relay(relay, tuple(client.dialog for client in clients), clients=clients,
            compose_drivers=True)
        assert all(leg.accepted_media_receipt.current for leg in context.session.legs.values())
        from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
        require_runtime_data(context.hass).transport_config[CONF_SIP_VIDEO] = True
        for client, stream in zip(clients, streams, strict=True):
            context.registry.attach_leg_media(context.session.call_id, client.dialog_ids.call_id, "video", stream)
            await stream.start()
        builder = bridge_media_binder(context.hass)
        await publish_relay_strategies(context.hass, relay, {side: (client,
            builder.prepare_side(client, relay, source_call_id=context.session.call_id, side=side))
            for side, client in zip(("left", "right"), clients, strict=True)})
        yield SimpleNamespace(**vars(context), peers=peers, relay=relay, audio=audio, streams=streams)
    finally:
        if relay is not None:
            await relay.stop()
        for client in clients:
            if client.dialog is not None:
                await client.terminate(timeout=.3)
            await client.close()
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        await asyncio.gather(*(leg.close() for leg in audio), *(stream.close() for stream in streams))
        for peer in peers:
            peer.close()


@pytest.mark.parametrize("side", [0, 1], ids=["source-left", "source-right"])
@pytest.mark.parametrize("initial_video", [False, True], ids=["add", "remove"])
async def test_remote_uac_source_add_remove_keeps_owners_and_full_audio(socket_enabled, monkeypatch, tmp_path, side, initial_video):
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    monkeypatch.setattr(call_projection, "publish_bridge_projection", lambda *a, **k: None)
    async with connected(initial_video) as state:
        other = 1 - side
        before = tuple((audio, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
            stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
            for audio, stream in zip(state.audio, state.streams, strict=True))
        state.peers[other].answer_ms = 15
        previous = state.clients[side].dialog
        response = await state.peers[side].offer(state.clients[side], video=not initial_video)
        assert response.status_code == 200, response.raw.decode() if hasattr(response, "raw") else response
        async with asyncio.timeout(3):
            while state.clients[side].dialog is previous:
                await asyncio.sleep(.01)
        assert (sdp.parse_video_sdp(response.body) is not None) is (not initial_video)
        assert (state.relay.video_relay is not None) is (not initial_video)
        assert state.audio[side].contract.send_format.frame_ms == 10
        assert state.audio[other].contract.send_format.frame_ms == 15
        assert state.audio[side].contract.remote_audio_rtcp_port == state.peers[side].rtcp.getsockname()[1]
        for index, (audio, stream) in enumerate(zip(state.audio, state.streams, strict=True)):
            assert (audio, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
                stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == before[index]
            assert not stream.closed and not audio.closed
            if initial_video:
                assert video_leg(stream).peer is None
        if not initial_video:
            jpeg = await _jpeg_frame((240, 240))
            for index in range(2):
                packets = video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=100, timestamp=9000, ssrc=0x8400 + index)
                for packet in packets:
                    await asyncio.get_running_loop().sock_sendto(state.peers[index].video, rtp.build_packet(packet),
                        ("127.0.0.1", state.streams[index].local_port))
                decoder = video_rtp.JpegDepacketizer()
                frame = None
                async with asyncio.timeout(2):
                    while frame is None:
                        raw, _ = await asyncio.get_running_loop().sock_recvfrom(state.peers[1-index].video, 65535)
                        try:
                            packet = rtp.parse_packet(raw)
                        except rtp.RtpError:
                            continue  # Symmetric-RTP probe is not a video frame.
                        if packet.payload_type == 26:
                            frame = decoder.push(packet)
                assert Image.open(BytesIO(frame.data)).convert("RGB").tobytes() == Image.open(BytesIO(jpeg)).convert("RGB").tobytes()
        # Both new packetizers consume actual native PCM and preserve RTP
        # sender identity while adopting the accepted 10/15 ms durations.
        for index, value in enumerate((1200, -1800)):
            incoming = state.audio[index].contract.recv_format
            samples = incoming.sample_rate * incoming.frame_ms // 1000
            for sequence in range(1, 7):
                raw = rtp.build_packet(rtp.RtpPacket(incoming.payload_type, sequence,
                    sequence * samples, 0x8100 + index, struct.pack(">" + "h" * samples, *([value] * samples))))
                await asyncio.get_running_loop().sock_sendto(state.peers[index].audio, raw,
                    ("127.0.0.1", state.audio[index].local_port))
            target = 1 - index
            expected_samples = state.audio[target].contract.send_format.sample_rate * state.audio[target].contract.send_format.frame_ms // 1000
            async with asyncio.timeout(2):
                while True:
                    raw, _ = await asyncio.get_running_loop().sock_recvfrom(state.peers[target].audio, 65535)
                    try:
                        packet = rtp.parse_packet(raw)
                    except rtp.RtpError:
                        continue
                    if packet.payload_type != state.audio[target].contract.send_format.payload_type or not packet.payload:
                        continue
                    pcm = struct.unpack(">" + "h" * (len(packet.payload) // 2), packet.payload)
                    if value in pcm:
                        assert len(pcm) == expected_samples
                        break
        (tmp_path / "source-uac-full-contract.json").write_text(json.dumps({
            "side": side, "initial_video": initial_video, "source_answer": response.body.decode(),
            "opposite_offers": [message.body.decode() for message in state.peers[other].requests if message.method == "INVITE"],
            "audio_packet_ms": [leg.contract.send_format.frame_ms for leg in state.audio],
            "permanent_fds": [[item[1], item[2], item[4], item[5]] for item in before]}, indent=2))


@pytest.mark.parametrize("side", [0, 1], ids=["source-left", "source-right"])
@pytest.mark.parametrize("published", [False, True], ids=["prepared", "media-published"])
async def test_source_video_compensation_applies_fresh_full_answer(socket_enabled, monkeypatch, side, published):
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    monkeypatch.setattr(call_projection, "publish_bridge_projection", lambda *a, **k: None)
    async with connected(False) as state:
        other = 1 - side
        client = state.clients[side]
        previous = client.dialog
        old_audio = state.audio[side].contract
        identities = tuple((audio, audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
            stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
            for audio, stream in zip(state.audio, state.streams, strict=True))
        candidate = replace(previous, send_format=replace(previous.send_format, frame_ms=10),
            video_format=JPEG, local_video_format=JPEG, video_answer_format=JPEG,
            local_video_direction="sendrecv", remote_video_rtp_host="127.0.0.1",
            remote_video_rtp_port=state.peers[side].video.getsockname()[1],
            remote_video_rtcp_host="127.0.0.1", remote_video_rtcp_port=state.peers[side].video_rtcp.getsockname()[1])
        state.peers[other].answer_ms = 15
        prepared = await client.on_media_update(previous, candidate, "INVITE")
        assert prepared is not None
        prepared.validate()
        assert state.relay.video_relay is None
        if published:
            await prepared.commit()
            assert state.relay.video_relay is not None
            assert state.audio[other].contract.send_format.frame_ms == 15
        # Compensation is a new answer, with a different receive packet time.
        state.peers[other].answer_ms = 10
        await prepared.rollback()
        assert client.dialog is previous
        assert state.relay.video_relay is None
        assert state.audio[side].contract == old_audio
        assert state.audio[other].contract == audio_contract_from_negotiated(state.clients[other].dialog)
        assert state.audio[other].contract.send_format.frame_ms == 10
        assert state.clients[other].dialog.video_format is None
        assert all(video_leg(stream).peer is None and not stream.closed for stream in state.streams)
        assert tuple((audio, audio.sender, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
            stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
            for audio, stream in zip(state.audio, state.streams, strict=True)) == identities
        offers = [request for request in state.peers[other].requests if request.method == "INVITE"]
        assert len(offers) == 3
        assert sdp.parse_video_sdp(offers[1].body)["media_port"] == state.streams[other].local_port
        assert sdp.parse_video_sdp(offers[2].body) is None and b"m=video 0" in offers[2].body


async def test_two_uac_sip_answers_remap_vp8_and_reinvite_withdraws_it(socket_enabled, monkeypatch):
    from custom_components.voip_stack.ha.presentation import call_projection
    from .test_browser_video_lifecycle import encoded_picture

    monkeypatch.setattr(call_projection, "publish_bridge_projection", lambda *a, **k: None)
    picture = await asyncio.to_thread(encoded_picture, "VP8", "lime")
    jpeg = await _jpeg_frame((160, 120))
    loop = asyncio.get_running_loop()
    async with connected(True, multi=True) as state:
        relay = state.relay.video_relay
        assert relay and not relay.transcoding
        sequences = [0, 0]

        async def send(index, vp8=True):
            packetizer = video_rtp.packetize_vp8 if vp8 else video_rtp.packetize_jpeg
            packets = packetizer(picture if vp8 else jpeg,
                payload_type=104 + index if vp8 else 26, sequence=sequences[index],
                timestamp=9000 * (1 + sequences[index]), ssrc=0x8400 + index)
            for packet in packets:
                await loop.sock_sendto(state.peers[index].video, rtp.build_packet(packet),
                    ("127.0.0.1", state.streams[index].local_port))
            sequences[index] += len(packets)

        async def receive(index, vp8=True):
            decoder = video_rtp.Vp8Depacketizer() if vp8 else video_rtp.JpegDepacketizer()
            async with asyncio.timeout(1):
                while True:
                    data = await loop.sock_recv(state.peers[index].video, 65535)
                    if data[0] >> 6 != 2:
                        continue
                    packet = rtp.parse_packet(data)
                    assert packet.payload_type == (116 + index if vp8 else 26)
                    frame = decoder.push(packet)
                    if frame is not None:
                        if vp8:
                            assert frame.data == picture
                        else:
                            assert video_rtp.jpeg_dimensions(frame.data) == (160, 120)
                        return

        for i in range(2):
            assert sdp.parse_video_sdp(state.peers[i].requests[0].body)["payload_order"] == [26, 104+i]
            assert [fmt.payload_type for fmt in state.clients[i].dialog.send_video_formats] == [26, 116+i]
            await send(i)
            await receive(1-i)

        previous = state.clients[0].dialog
        result = await state.peers[0].offer(state.clients[0], video=True)
        assert result.status_code == 200 and sdp.parse_video_sdp(result.body)["payload_order"] == [26]
        async with asyncio.timeout(2):
            while state.clients[0].dialog is previous:
                await asyncio.sleep(.01)
        assert state.relay.video_relay and not state.relay.video_relay.transcoding
        for i in range(2):
            await send(i)
            await send(i, False)
            await receive(1-i, False)
