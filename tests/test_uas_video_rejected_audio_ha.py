"""An inbound SIP dialog commits accepted audio independently of rejected video."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import socket
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.presentation.browser_phone_data import _browser_phone_store
from tests.test_automation_originate_ha import assert_call_resources_released, lab as lab
from tests.document_media_test_inputs import DocumentSocket
from tests.native_document_test_inputs import answer_call, drain_tasks, register_documents

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


def media_socket():
    result = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    result.bind(("127.0.0.1", 0))
    result.setblocking(False)
    return result


class Peer(asyncio.DatagramProtocol):
    """Independent SDP answerer; production helpers only encode SIP and digest."""

    def __init__(self, old_port, new_port, video_port, encoding):
        self.old_port, self.new_port, self.video_port = old_port, new_port, video_port
        self.encoding = encoding
        self.payload_type = 8 if encoding == "PCMA" else 0
        self.responses = asyncio.Queue()
        self.requests = []
        self.ack = asyncio.Event()
        self.bye = asyncio.Event()
        self.failure = None
        self.statuses = []

    def connection_made(self, transport):
        self.transport = transport

    def audio_sdp(self, port, frame_ms):
        return ("v=0\r\no=- 901 1 IN IP4 127.0.0.1\r\ns=Independent peer\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP {self.payload_type}\r\na=rtpmap:{self.payload_type} {self.encoding}/8000\r\n"
            f"a=ptime:{frame_ms}\r\na=maxptime:{frame_ms}\r\na=sendrecv\r\n")

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            self.statuses.append(message.status_code)
            self.responses.put_nowait(message)
            return
        self.requests.append(message)
        if message.method == "ACK":
            self.ack.set()
            return
        headers = [(name, message.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
        headers.append(("Contact", f"<sip:bedroom1@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}>"))
        body = b""
        if message.method == "INVITE":
            frame_ms = 20 if self.new_port == self.old_port else 10
            body = (self.audio_sdp(self.new_port, frame_ms).replace("901 1", "901 2")
                + f"m=video {self.video_port} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n").encode()
            if self.video_port:
                offered = sdp.parse_video_sdp(message.body)
                assert offered is not None
                body += f"a={sdp.local_direction_for_remote(offered['direction'])}\r\n".encode()
            try:
                sdp.validate_sdp_answer(message.body, body)
            except Exception as error:
                self.failure = error
                return
            headers.append(("Content-Type", "application/sdp"))
        elif message.method == "BYE":
            self.bye.set()
        self.transport.sendto(sip.build_response(200, "OK", headers, body), address)

    async def invite(self, target, listener_port):
        port = self.transport.get_extra_info("sockname")[1]
        uri = str(sip.SipUri(target, "127.0.0.1", listener_port))
        remote = ("127.0.0.1", listener_port)
        identity = "inbound-video-audio-commit"
        authorization = ""
        for sequence in (1, 2):
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-initial-{sequence};rport"),
                ("From", f"<sip:bedroom1@127.0.0.1:{port}>;tag=independent-peer"),
                ("To", f"<{uri}>"), ("Call-ID", identity), ("CSeq", f"{sequence} INVITE"),
                ("Contact", f"<sip:bedroom1@127.0.0.1:{port}>"), ("Content-Type", "application/sdp")]
            if authorization:
                headers.append(("Authorization", authorization))
            self.transport.sendto(sip.build_request("INVITE", uri, headers,
                self.audio_sdp(self.old_port, 20).encode()), remote)
            async with asyncio.timeout(3):
                while True:
                    response = await self.responses.get()
                    if response.status_code >= 200:
                        break
            ack = [(name, value) for name, value in headers if name not in {"To", "CSeq", "Content-Type", "Authorization"}]
            if response.status_code == 200:
                ack = [(name, value) for name, value in ack if name != "Via"]
                ack.append(("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-connected-ack;rport"))
            ack.extend([("To", response.header("To")), ("CSeq", f"{sequence} ACK")])
            self.transport.sendto(sip.build_request("ACK", uri, ack), remote)
            if response.status_code == 401:
                authorization = build_digest_authorization(challenge_header=response.header("WWW-Authenticate"),
                    username="bedroom1", password="isolated-test-only", method="INVITE", uri=uri)
                continue
            assert response.status_code == 200
            self.initial_answer = response
            return identity
        raise AssertionError("Authenticated incoming INVITE was not accepted")


@pytest.mark.parametrize("accept_video,audio_delta,encoding,profile", [
    (False, True, "PCMA", "RTP/AVP"), (True, True, "PCMA", "RTP/AVP"),
    (True, False, "PCMA", "RTP/AVP"), (True, False, "PCMU", "RTP/AVP"),
    (True, False, "PCMU", "RTP/AVPF"),
], ids=["rejected-video-accepted-audio", "accepted-video-accepted-audio",
        "video-only-keeps-audio-generation", "video-only-keeps-pcmu-audio-generation",
        "video-only-keeps-pcmu-avpf"])
async def test_inbound_send_video_preserves_active_audio_owner(
    lab, monkeypatch, accept_video, audio_delta, encoding, profile, hass_admin_user,
):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.services import browser_video_intent
    from custom_components.voip_stack.ha.configuration.store import config_entry

    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    phone = PhoneEndpoint(endpoint_id="inbound-browser", device_id="inbound-browser-device",
        name="Inbound browser", kind=EndpointKind.BROWSER,
        capabilities=frozenset({"audio", "video", "dtmf"}))
    lab.runtime.endpoints.register(phone)
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone",
        title=phone.name, unique_id="phone:" + phone.endpoint_id,
        data={"kind": "browser", "name": phone.name, "username": "inbound-browser", "video_enabled": True}))
    document_id = "active-audio-owner"
    context = await register_documents(
        lab, (phone,), hass_admin_user, (document_id,),
    )
    lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
    intent_results = []
    apply_intent = browser_video_intent.async_apply_send_video_intent

    async def observe_intent(*args, **kwargs):
        result = await apply_intent(*args, **kwargs)
        intent_results.append(result)
        return result

    monkeypatch.setattr(browser_video_intent, "async_apply_send_video_intent", observe_intent)
    old_audio, new_audio, video = (media_socket() for _ in range(3))
    new_port = (new_audio if audio_delta else old_audio).getsockname()[1]
    peer_transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: Peer(old_audio.getsockname()[1], new_port, video.getsockname()[1] if accept_video else 0, encoding),
        local_addr=("127.0.0.1", 0))
    audio_sdp = peer.audio_sdp
    monkeypatch.setattr(peer, "audio_sdp", lambda port, frame_ms:
        audio_sdp(port, frame_ms).replace("RTP/AVP", profile))
    invite = asyncio.create_task(peer.invite(phone.sip_uri_user, lab.runtime.transport_config["sip_port"]))
    worker = None
    browser = DocumentSocket()
    tasks = []
    call_id = ""
    try:
        try:
            await until(lambda: invite.done() or _browser_phone_store(lab.hass, phone.endpoint_id).get("state") in {"incoming", "ringing"})
        except TimeoutError:
            raise AssertionError((peer.statuses, _browser_phone_store(lab.hass, phone.endpoint_id))) from None
        if invite.done():
            await invite
        call_id = _browser_phone_store(lab.hass, phone.endpoint_id)["call_id"]
        session = lab.calls.get_session(call_id)
        assert session is not None
        document = await answer_call(
            lab, session, phone, document_id, context, tasks,
            send_video=False, accept_video=False, boundary=browser,
        )
        assert await invite == call_id
        assert 401 in peer.statuses
        manager = lab.runtime.services.get("udp_listener")
        original = manager.invite_for_call(call_id)
        source_leg = session.legs[call_id]
        source_owner = source_leg.media
        source_audio = source_owner.audio
        assert source_leg.sip_call_id == call_id
        assert source_audio.contract.remote_rtp_port == old_audio.getsockname()[1]
        source_stream = source_audio.stream
        source_generation = source_audio.media_generation
        source_fd = source_audio.transport.get_extra_info("socket").fileno()
        source_encoder, source_receiver = source_audio.encoder, source_audio.receiver
        initial_audio = sdp.parse_sdp(peer.initial_answer.body)
        assert f"m=audio {initial_audio['media_port']} {profile} ".encode() in peer.initial_answer.body
        assert initial_audio["ptime"] == source_audio.contract.recv_format.frame_ms
        assert initial_audio["maxptime"] == source_audio.contract.recv_format.max_frame_ms

        async def receive_long_packet(sequence, octet, sample):
            # A 40 ms G.711 datagram contains 320 samples even when HA requests 20 ms.
            decoded = []
            remove = source_receiver.add_pcm_observer(lambda pcm, _format: decoded.append(pcm))
            try:
                header = struct.pack("!BBHII", 0x80, peer.payload_type, sequence, sequence * 320, 9182)
                await lab.hass.loop.sock_sendto(old_audio, header + bytes([octet]) * 320,
                    ("127.0.0.1", initial_audio["media_port"]))
                await until(lambda: struct.pack("<h", sample) * 320 in decoded)
            finally:
                remove()

        if not audio_delta:
            await receive_long_packet(1, 0xD5 if encoding == "PCMA" else 0x80, 8 if encoding == "PCMA" else 32124)
        active, worker = document.media, document.worker
        participant = find_document_participant(session, phone.endpoint_id, media_client_id=document_id)
        assert participant is not None and document_audio_port(participant) is active.frame_audio
        descriptor = browser_media_descriptor(
            lab.calls, call_id, phone.endpoint_id, document_id=document_id,
        )
        assert descriptor is not None and descriptor["frame_audio"] is active.frame_audio
        assert descriptor["media_client_id"] == document_id and browser.contracts
        frame_port = active.frame_audio
        frame_formats = frame_port.input_format, frame_port.output_format
        browser_generation = frame_port.media_generation
        initial_browser_contracts = tuple(browser.contracts)
        used_before = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
        await lab.hass.services.async_call("voip_stack", "set_send_video", {
            "device_id": phone.device_id, "send_video": True}, blocking=True, context=context)
        await asyncio.wait_for(peer.ack.wait(), 2)
        assert peer.failure is None
        assert intent_results == [accept_video]
        committed = manager.invite_for_call(call_id)
        assert committed is not original
        assert committed.remote_rtp_port == source_audio.contract.remote_rtp_port == new_port
        assert committed.send_format.encoding == source_audio.contract.send_format.encoding == encoding
        assert committed.send_format.sample_rate == source_audio.contract.send_format.sample_rate == 8000
        assert source_audio.contract.send_format.frame_ms == (10 if audio_delta else 20)
        assert source_audio.contract.send_format.max_frame_ms == (10 if audio_delta else 20)
        assert source_leg.media is source_owner and source_owner.audio is source_audio
        assert source_audio.stream is source_stream
        # The SIP owner commits one complete accepted revision, including an
        # equivalent audio contract. Codec reuse is checked separately below.
        assert source_audio.media_generation == source_generation + 1
        assert source_stream.media_generation == source_audio.media_generation
        assert source_audio.transport.get_extra_info("socket").fileno() == source_fd
        assert active.frame_audio is frame_port and not frame_port.closed
        assert (frame_port.input_format, frame_port.output_format) == frame_formats
        assert frame_port.media_generation == browser_generation
        assert browser_media_descriptor(
            lab.calls, call_id, phone.endpoint_id, document_id=document_id,
        ) is descriptor
        assert not worker.done()
        if not audio_delta:
            offered_audio = sdp.parse_sdp(peer.requests[0].body)
            assert (offered_audio["media_port"], offered_audio["ptime"], offered_audio["maxptime"]) == (
                initial_audio["media_port"], initial_audio["ptime"], initial_audio["maxptime"])
            assert source_audio.encoder is source_encoder
            assert source_audio.receiver is source_receiver
            assert initial_audio["ptime"] == 20 and initial_audio["maxptime"] == 0
            await receive_long_packet(2, 0x55 if encoding == "PCMA" else 0x00, -8 if encoding == "PCMA" else -32124)
        store = _browser_phone_store(lab.hass, phone.endpoint_id)
        assert store["video_negotiated"] is accept_video
        assert store["video_failure_reason"] == ("" if accept_video else "video_rejected")
        if not accept_video:
            retained_video = lab.calls.get_leg_media(call_id, call_id).video
            assert retained_video is source_owner.video
            assert committed.video_format is None
            assert not retained_video.closed and not retained_video.lease.released
            assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == used_before | {retained_video.local_port}
            offered_video = sdp.parse_video_sdp(peer.requests[0].body)
            assert offered_video is not None and offered_video["media_port"] > 0
            assert offered_video["media_port"] == retained_video.local_port
            for port in (offered_video["media_port"], offered_video["media_port"] + 1):
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    with pytest.raises(OSError):
                        probe.bind(("0.0.0.0", port))
        # The SIP codec/packet duration changes on its own permanent leg.
        # A native document keeps its negotiated capture and playback formats.
        assert tuple(browser.contracts) == initial_browser_contracts
        # Discard packets emitted before the accepted SIP contract was
        # committed, then verify the new peer target and packet duration.
        while True:
            try:
                old_audio.recv(2048)
            except BlockingIOError:
                break
        # Feed browser PCM after the committed update and inspect the real RTP
        # destination and packet budget, rather than relying only on a DTO.
        frame = frame_port.input_format
        for _ in range(10):
            browser.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(b"\x20\x10" * frame.nominal_frame_samples)))
        destination = new_audio if audio_delta else old_audio
        async with asyncio.timeout(2):
            while True:
                raw = await lab.hass.loop.sock_recv(destination, 2048)
                packet = rtp.parse_packet(raw)
                assert packet.payload_type == peer.payload_type
                assert 0 < len(packet.payload) <= (80 if audio_delta else 160)
                if any(value != (0xD5 if encoding == "PCMA" else 0xFF) for value in packet.payload):
                    break
        if audio_delta:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(lab.hass.loop.sock_recv(old_audio, 2048), .05)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": phone.device_id, "call_id": call_id}, blocking=True, context=context)
        await asyncio.wait_for(peer.bye.wait(), 2)
        await until(lambda: not lab.calls.sessions)
        browser.force_close()
        await asyncio.wait_for(worker, 2)
        assert_call_resources_released(lab)
        assert frame_port.closed and document.owner.released.is_set()
        assert browser_media_descriptor(
            lab.calls, call_id, phone.endpoint_id, document_id=document_id,
        ) is None
        if not accept_video:
            assert retained_video.closed and retained_video.lease.released
            assert retained_video.rtp_socket.fileno() == -1
            assert retained_video.rtcp_socket.fileno() == -1
    finally:
        browser.force_close()
        if not invite.done():
            invite.cancel()
        await asyncio.gather(invite, return_exceptions=True)
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        await drain_tasks(tasks)
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        peer_transport.close()
        for handle in (old_audio, new_audio, video):
            handle.close()
