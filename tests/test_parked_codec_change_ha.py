"""A held SIP participant may negotiate a new codec on the same media leg."""

import asyncio
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
    wait_until,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [False, True], indirect=True)
async def test_public_parked_peer_changes_jpeg_to_h264_without_transport_or_decoder_move(source_call, monkeypatch):
    state = source_call
    calls = state.lab.calls
    previous = state.client.dialog
    owner = calls.get_leg_media(state.call_id, previous.call_id)
    audio, stream = owner.audio, owner.video
    assert previous.video_format.encoding == "JPEG"
    identity = (owner, audio, audio.sender, audio.encoder, audio.stream.rtp_socket.fileno(),
        audio.stream.rtcp_socket.fileno(), stream, stream.rtp_socket.fileno(),
        stream.rtcp_socket.fileno(), stream.lease)
    parked = await state.lab.hass.services.async_call("voip_stack", "park",
        {"device_id": state.endpoint.device_id}, blocking=True, return_response=True)
    assert parked["slot"] == "701"
    application = calls.resource_for(state.call_id, "parking")
    hold = application.media.video_hold
    assert hold.current and hold.stream is stream
    used = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    offers = len(state.peer.events)
    replies = asyncio.Queue()
    receive = state.peer.phone.datagram_received

    def observe(raw, address):
        reply = sip.parse_message(raw)
        if reply.is_response and reply.header("CSeq") == "80 INVITE":
            replies.put_nowait(reply)
        receive(raw, address)

    monkeypatch.setattr(state.peer.phone, "datagram_received", observe)
    peer_port = state.peer.phone.transport.get_extra_info("sockname")[1]
    headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-parked-new-codec;rport"),
        ("From", f"<{previous.remote_uri}>;tag={state.client.dialog_ids.remote_tag}"),
        ("To", f"<{previous.local_uri}>;tag={state.client.dialog_ids.local_tag}"),
        ("Call-ID", previous.call_id), ("CSeq", "80 INVITE"),
        ("Contact", f"<sip:bedroom@127.0.0.1:{peer_port}>"), ("Content-Type", "application/sdp")]
    pt = state.peer.phone.payload_type
    body = ("v=0\r\no=- 80 80 IN IP4 127.0.0.1\r\ns=Parked codec change\r\n"
        "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        f"m=audio {state.peer.phone.rtp_socket.getsockname()[1]} RTP/AVP {pt}\r\n"
        f"a=rtpmap:{pt} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
        f"m=video {state.peer.video_socket.getsockname()[1]} RTP/AVP 105\r\n"
        "a=rtpmap:105 H264/90000\r\na=fmtp:105 packetization-mode=1;profile-level-id=42e01f;level-asymmetry-allowed=1\r\n"
        "a=sendrecv\r\n")
    state.peer.phone.transport.sendto(sip.build_request("INVITE", previous.local_uri,
        headers, body.encode()), state.peer.phone.remote)
    async with asyncio.timeout(3):
        while True:
            response = await replies.get()
            if response.status_code >= 200:
                break
    assert response.status_code == 200
    answer_video = sdp.parse_video_sdp(response.body)
    assert answer_video is not None and answer_video["media_port"] == stream.local_port
    assert answer_video["direction"] == "inactive"
    assert sdp.offered_video_formats(response.body)[0].encoding == "H264"
    ack = [(key, value) for key, value in headers if key not in {"CSeq", "Content-Type"}]
    ack.append(("CSeq", "80 ACK"))
    state.peer.phone.transport.sendto(sip.build_request("ACK", previous.local_uri,
        ack), state.peer.phone.remote)
    await wait_until(lambda: state.client.dialog is not previous)
    assert calls.resource_for(state.call_id, "parking") is application
    assert application.media.video_hold is hold and hold.current
    assert video_leg(stream).peer is hold.peer
    assert hold.peer.send_format.encoding == hold.peer.recv_format.encoding == "H264"
    assert hold.peer.video_format.direction == "inactive"
    assert application.media.invite.video_format.encoding == "H264"
    assert (calls.get_leg_media(state.call_id, previous.call_id), audio, audio.sender,
        audio.encoder, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(),
        stream, stream.rtp_socket.fileno(), stream.rtcp_socket.fileno(), stream.lease) == identity
    assert not stream.lease.released and set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == used
    assert len(state.peer.events) == offers, "A held codec change needs no opposite SIP offer"

    received = []
    unsubscribe = audio.observe_pcm(lambda pcm, *_: received.append(pcm))
    try:
        fmt = audio.contract.recv_format
        payload = struct.pack(f"!{fmt.audio_format.nominal_frame_samples}h",
            *([1234] * fmt.audio_format.nominal_frame_samples))
        for offset in range(3):
            sequence = state.media_sequence + offset
            state.peer.phone.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(
                fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step,
                0x1111, payload)), ("127.0.0.1", audio.local_port))
        await wait_until(lambda: bool(received))
        assert any(pcm and all(value == 1234 for value in
            struct.unpack(f"<{len(pcm)//2}h", pcm)) for pcm in received)
    finally:
        unsubscribe()
