"""A card receives real video after a large Digest retry on its registered UDP trunk."""

import asyncio
import hashlib
import socket

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip, video_rtp
from custom_components.voip_stack.core.sip_auth import verify_digest_authorization
from custom_components.voip_stack.ha.runtime.entry import sip_trunks
from custom_components.voip_stack.ha.sip.trunk_runtime import async_start_sip_trunk, async_stop_sip_trunk
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .native_document_test_inputs import begin_call, connect_video, drain_tasks, register_documents, until
from .test_browser_video_lifecycle import encoded_picture, outgoing_center
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
@pytest.mark.parametrize("status", [401, 407])
async def test_registered_udp_trunk_delivers_large_authenticated_video(
    trunks, hass_admin_user, monkeypatch, record_property, status,
):
    lab = trunks
    provider = lab.phones[0]
    await async_stop_sip_trunk(lab.hass)
    # A valid provider domain grows the request independently of authentication.
    domain = ".".join(["provider" * 7] * 4)
    config = lab.runtime.trunk_configs["home"]
    config.update(trunk_domain=domain, trunk_video_codecs=["H264"], trunk_path_mtu=1500)
    lab.runtime.trunk_config = config
    nonce = "synthetic-trunk-challenge-" + "n" * 320
    header = "Authorization" if status == 401 else "Proxy-Authorization"
    challenge = "WWW-Authenticate" if status == 401 else "Proxy-Authenticate"
    reason = "Unauthorized" if status == 401 else "Proxy Authentication Required"
    registered, wire = [], []
    original = provider.datagram_received

    def receive(raw, address):
        msg = sip.parse_message(raw)
        if msg.method == "REGISTER":
            registered.append(address)
        elif msg.method in {"INVITE", "ACK", "BYE"}:
            wire.append((msg, address, raw))
        if msg.method == "INVITE" and not msg.header(header):
            provider.transport.sendto(sip.build_uas_response(msg, status, reason, to_tag="challenge",
                extra_headers=((challenge, f'Digest realm="test", nonce="{nonce}", qop="auth-int"'),)), address)
            return
        original(raw, address)

    def answer():
        request = provider.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body) if fmt.encoding == "L16")
        video = next(fmt for fmt in sdp.offered_video_formats(request.body) if fmt.encoding == "H264")
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", provider.rtp_socket.getsockname()[1],
            audio, audio, remote_sdp=request.body, video_format=video,
            video_port=source.getsockname()[1], video_direction="sendonly")
        provider.respond(request, provider.remote, 200, body.encode())
        provider.answered.set()

    monkeypatch.setattr(provider, "datagram_received", receive)
    monkeypatch.setattr(provider, "answer", answer)
    caller = PhoneEndpoint(endpoint_id="trunk-receiver", name="Trunk receiver", device_id="card-receiver",
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "video", "dtmf"}))
    document_id = "receive-camera"
    context = await register_documents(lab, (caller,), hass_admin_user, (document_id,))
    tasks = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as source:
        source.bind(("127.0.0.1", 0))
        source.setblocking(False)
        await async_start_sip_trunk(lab.hass, local_ip="127.0.0.1")
        trunk = sip_trunks(lab.hass)["home"]
        assert await trunk.wait_for_registration(timeout=2) and registered
        registration = trunk.transport
        session = None
        try:
            session, document, command = await begin_call(lab, caller, "External", document_id, context, tasks,
                send_video=False, receive_video=True)
            await command
            await until(lambda: session.answer_committed and len(wire) >= 4)
            assert [msg.method for msg, _, _ in wire] == ["INVITE", "ACK", "INVITE", "ACK"]
            initial, retry = wire[0][0], wire[2][0]
            assert retry.uri == initial.uri and sip.parse_sip_uri(retry.uri).host == domain
            assert all(retry.header(name) == initial.header(name) for name in ("Call-ID", "From", "To", "Contact"))
            for invite_index, ack_index in ((0, 1), (2, 3)):
                invite, ack = wire[invite_index][0], wire[ack_index][0]
                assert sip.parse_cseq(ack.header("CSeq")).number == sip.parse_cseq(invite.header("CSeq")).number
                assert ack.header("Call-ID") == invite.header("Call-ID")
            assert sip.parse_cseq(retry.header("CSeq")).number == sip.parse_cseq(initial.header("CSeq")).number + 1
            assert not initial.header(header)
            verify_digest_authorization(authorization_header=retry.header(header), username="home",
                password="test-only", method="INVITE", uri=retry.uri, realm="test", nonce=nonce, body=retry.body,
                offered_qops=frozenset({"auth-int"}))
            for stage, index in (("initial", 0), ("authenticated", 2)):
                msg, address, raw = wire[index]
                assert len(raw) >= 1619
                assert msg.header("Content-Length") == str(len(msg.body))
                assert sdp.parse_video_sdp(msg.body)["direction"] == "recvonly"
                assert address == registered[-1]
                assert "SIP/2.0/UDP" in msg.header("Via")
                record_property(f"{stage}_sip_bytes", len(raw))
                record_property(f"{stage}_sha256", hashlib.sha256(raw).hexdigest())
            assert session.metadata["outbound_trunk_id"] == "home"
            assert document.media.call_id == session.call_id
            _media, browser = await connect_video(lab, session, caller.endpoint_id, document_id, tasks)
            video = sdp.parse_video_sdp(retry.body)
            selected = next(fmt for fmt in sdp.offered_video_formats(retry.body) if fmt.encoding == "H264")
            picture = await asyncio.to_thread(encoded_picture, "H264", "red")
            for packet in video_rtp.packetize_annex_b(picture, payload_type=selected.payload_type,
                    sequence=5, timestamp=9000, ssrc=0x561234):
                await lab.hass.loop.sock_sendto(source, rtp.build_packet(packet),
                    (video["connection_ip"], video["media_port"]))
            frame = await asyncio.wait_for(browser.frames.get(), 2)
            center = await asyncio.to_thread(outgoing_center, frame, "H264")
            assert center[0] > 200 and center[1] < 30 and center[2] < 30
            record_property("decoded_160x120_center_rgb", str(center))
        finally:
            if session and session.call_id in lab.calls.sessions:
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": caller.device_id, "call_id": session.call_id,
                }, blocking=True, context=context)
            await drain_tasks(tasks)
    await asyncio.wait_for(provider.bye.wait(), 2)
    assert [msg.method for msg, _, _ in wire] == ["INVITE", "ACK", "INVITE", "ACK", "BYE"]
    assert all(address == registered[-1] for _, address, _ in wire)
    assert wire[-1][0].header("Call-ID") == retry.header("Call-ID")
    assert await trunk.register(timeout=2) == "registered" and len(set(registered)) == 1
    assert trunk.transport is registration and trunk.ready and not trunk._outbound_dialogs
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    assert not lab.runtime.media.owners_for("audio") and not lab.runtime.media.owners_for("video")
