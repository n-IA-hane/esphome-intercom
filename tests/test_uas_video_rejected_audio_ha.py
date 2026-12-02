"""An inbound SIP dialog commits accepted audio independently of rejected video."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import socket
from types import SimpleNamespace

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack import audio_ws, audio_ws_view
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.media.bridge import plan_browser_audio
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.websocket_api import _ha_softphone_store
from tests.test_automation_originate_ha import assert_call_resources_released, lab as lab
from tests.test_browser_paging_ha import Browser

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

    def __init__(self, old_port, new_port, video_port):
        self.old_port, self.new_port, self.video_port = old_port, new_port, video_port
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
            f"m=audio {port} RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\n"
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
            return identity
        raise AssertionError("Authenticated incoming INVITE was not accepted")


@pytest.mark.parametrize("accept_video,audio_delta", [(False, True), (True, True), (True, False)],
    ids=["rejected-video-accepted-audio", "accepted-video-accepted-audio", "video-only-keeps-audio-generation"])
async def test_inbound_send_video_preserves_active_audio_owner(lab, monkeypatch, accept_video, audio_delta):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components import voip_stack
    from custom_components.voip_stack import directory_runtime, endpoint_runtime, softphone_video_intent
    from custom_components.voip_stack.roster import dump_roster_json
    from custom_components.voip_stack.store import config_entry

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
    lab.roster[:] = await directory_runtime.async_refresh_directory(lab.hass)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)
    intent_results = []
    apply_intent = softphone_video_intent.async_apply_send_video_intent

    async def observe_intent(*args, **kwargs):
        result = await apply_intent(*args, **kwargs)
        intent_results.append(result)
        return result

    monkeypatch.setattr(softphone_video_intent, "async_apply_send_video_intent", observe_intent)
    old_audio, new_audio, video = (media_socket() for _ in range(3))
    new_port = (new_audio if audio_delta else old_audio).getsockname()[1]
    peer_transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: Peer(old_audio.getsockname()[1], new_port, video.getsockname()[1] if accept_video else 0),
        local_addr=("127.0.0.1", 0))
    invite = asyncio.create_task(peer.invite(phone.sip_uri_user, lab.runtime.transport_config["sip_port"]))
    worker = None
    browser = Browser()
    call_id = ""
    try:
        try:
            await until(lambda: invite.done() or _ha_softphone_store(lab.hass, phone.endpoint_id).get("state") in {"incoming", "ringing"})
        except TimeoutError:
            raise AssertionError((peer.statuses, _ha_softphone_store(lab.hass, phone.endpoint_id))) from None
        if invite.done():
            await invite
        call_id = _ha_softphone_store(lab.hass, phone.endpoint_id)["call_id"]
        await lab.hass.services.async_call("voip_stack", "answer", {"device_id": phone.device_id,
            "call_id": call_id, "media_client_id": "active-audio-owner", "accept_video": False,
            "send_video": False}, blocking=True)
        assert await invite == call_id
        assert 401 in peer.statuses
        media = lab.calls.resource_for(call_id, "softphone_media")
        original = media["invite"]
        active = audio_ws_view._active_softphone_media_session(lab.hass, phone.endpoint_id)
        assert active is not None and active.remote_rtp_port == old_audio.getsockname()[1]
        worker = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, active,
            endpoint_id=phone.endpoint_id))
        await until(lambda: lab.runtime.media.sessions_for("audio").get((call_id, phone.endpoint_id)) is active)
        await until(lambda: bool(browser.contracts))
        browser.ready()
        generation = active.media_generation
        used_before = set(lab.runtime.rtp_port_pool.get("used", ()))
        await lab.hass.services.async_call("voip_stack", "set_send_video", {
            "device_id": phone.device_id, "send_video": True}, blocking=True)
        await asyncio.wait_for(peer.ack.wait(), 2)
        assert peer.failure is None
        assert intent_results == [accept_video]
        committed = media["invite"]
        assert committed is not original
        assert committed.remote_rtp_port == active.remote_rtp_port == new_port
        assert committed.send_format.encoding == active.send_format.encoding == "PCMA"
        assert committed.send_format.sample_rate == active.send_format.sample_rate == 8000
        assert active.send_format.frame_ms == (10 if audio_delta else 20)
        assert active.send_format.max_frame_ms == (10 if audio_delta else 20)
        assert active.media_generation == generation + int(audio_delta)
        assert lab.runtime.media.sessions_for("audio")[(call_id, phone.endpoint_id)] is active
        assert not worker.done()
        store = _ha_softphone_store(lab.hass, phone.endpoint_id)
        assert store["video_negotiated"] is accept_video
        assert store["video_failure_reason"] == ("" if accept_video else "video_rejected")
        if not accept_video:
            assert media["local_video_rtp_port"] == 0
            retained_video = lab.calls.get_leg_media(call_id, call_id).video
            assert retained_video is media["video_stream"]
            assert media["video_rtp_socket"] is retained_video.rtp_socket
            assert media["video_rtcp_socket"] is retained_video.rtcp_socket
            assert not retained_video.closed and not retained_video.lease.released
            assert set(lab.runtime.rtp_port_pool.get("used", ())) == used_before | {retained_video.local_port}
            offered_video = sdp.parse_video_sdp(peer.requests[0].body)
            assert offered_video is not None and offered_video["media_port"] > 0
            assert offered_video["media_port"] == retained_video.local_port
            for port in (offered_video["media_port"], offered_video["media_port"] + 1):
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    with pytest.raises(OSError):
                        probe.bind(("0.0.0.0", port))
        if audio_delta:
            await until(lambda: any(item.get("type") == "media_update" for item in browser.contracts))
        # Audio continues on the previous route while the offer is pending.
        # Retire that generation only after the browser owner applies the new
        # contract, then prove that subsequent media uses the committed route.
        while True:
            try:
                old_audio.recv(2048)
            except BlockingIOError:
                break
        # Feed browser PCM after the committed update and inspect the real RTP
        # destination and packet budget, rather than relying only on a DTO.
        frame = plan_browser_audio(active.send_format, active.recv_format).microphone
        for _ in range(10):
            browser.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(b"\x20\x10" * frame.nominal_frame_samples)))
        destination = new_audio if audio_delta else old_audio
        async with asyncio.timeout(2):
            while True:
                raw = await lab.hass.loop.sock_recv(destination, 2048)
                packet = rtp.parse_packet(raw)
                assert packet.payload_type == 8
                assert 0 < len(packet.payload) <= (80 if audio_delta else 160)
                if any(value != 0xD5 for value in packet.payload):
                    break
        if audio_delta:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(lab.hass.loop.sock_recv(old_audio, 2048), .05)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": phone.device_id, "call_id": call_id}, blocking=True)
        await asyncio.wait_for(peer.bye.wait(), 2)
        await until(lambda: not lab.calls.sessions)
        browser.force_close()
        await asyncio.wait_for(worker, 2)
        assert_call_resources_released(lab)
        if not accept_video:
            assert retained_video.closed and retained_video.lease.released
            assert retained_video.rtp_socket.fileno() == -1
            assert retained_video.rtcp_socket.fileno() == -1
    finally:
        browser.force_close()
        if not invite.done():
            invite.cancel()
        await asyncio.gather(invite, return_exceptions=True)
        if worker is not None:
            await asyncio.wait_for(worker, 2)
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        peer_transport.close()
        for handle in (old_audio, new_audio, video):
            handle.close()
