"""A retained video caller can resume audio on an ordinary SIP pickup phone."""

import asyncio
import json
import re
import socket
import struct
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.const import CONF_SIP_VIDEO
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.sip_client import SipCallClient
from custom_components.voip_stack.store import config_entry
from .test_automation_originate_ha import lab as lab, register_shared_phone
from .test_trunk_calls_ha import sip_test_account
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


def media_socket(host):
    result = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    result.bind((host, 0))
    result.setblocking(False)
    return result


async def wait_for(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


async def invite(client, runtime, target):
    result = await client.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
    return await client.wait_for_final(timeout=3) if result == "ringing" else result


async def verify_browser_audio(lab, source, source_audio, endpoint_id):
    from aiohttp import WSMsgType
    from custom_components.voip_stack import audio_ws_view
    from custom_components.voip_stack.audio_ws import encode_audio_frame, decode_audio_frame

    class Browser:
        def __init__(self):
            self.ready, self.frames, self.messages = asyncio.Event(), asyncio.Queue(), asyncio.Queue()
            self.closed = False
        def __aiter__(self): return self
        async def __anext__(self): return await self.messages.get()
        async def send_json(self, value):
            self.negotiation = value
            self.ready.set()
        async def send_bytes(self, value): self.frames.put_nowait(value)
        async def close(self, **_kwargs): self.closed = True
        def force_close(self):
            self.closed = True
            self.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE, data=None))

    browser = Browser()
    audio = audio_ws_view._active_softphone_media_session(lab.hass, endpoint_id)
    assert audio is not None
    running = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, audio, endpoint_id=endpoint_id))
    try:
        await asyncio.wait_for(browser.ready.wait(), 2)
        while True:
            try:
                source_audio.recv(65535)
            except BlockingIOError:
                break
        source_payload = struct.pack("!320h", *([1234] * 320))
        rate, width, channels, frame_ms = browser.negotiation["tx_format"].split(":")
        assert width == "s16le"
        sample_count = round(int(rate) * float(frame_ms) / 1000 * int(channels))
        browser_payload = encode_audio_frame(struct.pack(f"<{sample_count}h", *([-2345] * sample_count)))
        for index in range(8):
            await lab.hass.loop.sock_sendto(source_audio,
                rtp.build_packet(rtp.RtpPacket(source.dialog.send_format.payload_type,
                    1000 + index, 320000 + 320 * index, 0x7878, source_payload)),
                (source.dialog.remote_rtp_host, source.dialog.remote_rtp_port))
            for _ in range(round(20 / float(frame_ms))):
                browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=browser_payload))
            await asyncio.sleep(.02)
        async with asyncio.timeout(2):
            while True:
                pcm = decode_audio_frame(await browser.frames.get())
                values = struct.unpack(f"<{len(pcm)//2}h", pcm)
                if values and abs(sum(values) / len(values) - 1234) < 20:
                    break
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(source_audio, 4096))
                values = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
                if values and abs(sum(values) / len(values) + 2345) < 20:
                    break
    finally:
        browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE, data=None))
        await asyncio.wait_for(running, 2)


async def verify_video_exchange(lab, video, left_socket, right_socket):
    from custom_components.voip_stack.core import video_rtp
    from custom_components.voip_stack.core.sip_stun import is_stun_message
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame

    frame = await _jpeg_frame((8, 8))
    for sock in (left_socket, right_socket):
        while True:
            try:
                sock.recv(65535)
            except BlockingIOError:
                break
    for incoming, outgoing, port, ssrc in (
        (left_socket, right_socket, video.left_port, 0x9191),
        (right_socket, left_socket, video.right_port, 0x9292),
    ):
        packets = video_rtp.packetize_jpeg(frame, payload_type=26, sequence=500,
            timestamp=450000, ssrc=ssrc)
        for packet in packets:
            await lab.hass.loop.sock_sendto(incoming, rtp.build_packet(packet), ("127.0.0.1", port))
        for packet in packets:
            async with asyncio.timeout(2):
                while is_stun_message(raw := await lab.hass.loop.sock_recv(outgoing, 65535)):
                    pass
            received = rtp.parse_packet(raw)
            assert received.payload_type == 26 and received.payload == packet.payload
            assert received.sequence == packet.sequence and received.timestamp == packet.timestamp


@pytest.mark.parametrize(("pickup_method", "pickup_failure"), [
    ("sip", None), ("sip_route", None), ("sip", "reject"), ("sip", "commit"), ("service", None),
    ("browser", None), ("browser_no_video", None), ("browser_video", None), ("sip_video", None), ("repark_video", None),
    ("repark_reject", None), ("repark_other_wire", None),
])
async def test_video_park_audio_only_pickup_keeps_audio_and_releases_resources(
    lab, monkeypatch, tmp_path, pickup_method, pickup_failure,
):
    from custom_components.voip_stack.sip_udp_io import SipDatagramQueueProtocol

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    # Configure the normal listener before accepting the first video offer.
    from custom_components.voip_stack import endpoint_runtime
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
    from custom_components.voip_stack.directory_runtime import compose_directory_entries
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    lab.runtime.sip = lab.calls = SipEndpointRuntime(allow_dark_sessions=True)
    lab.runtime.transport_config[CONF_SIP_VIDEO] = True
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    for index in range(2):
        await register_shared_phone(lab, index, network=True)
    registrar = lab.calls.component("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    source_audio, source_video, picker_audio, operator_video = (
        media_socket(host) for host in ("127.0.0.2", "127.0.0.2", "127.0.0.1", "127.0.0.1"))
    operator = lab.phones[0]
    answer_audio = operator.answer

    def answer_video():
        request = operator.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        offered = sdp.offered_video_formats(request.body)
        # The controlled peer's independent SDP follows the offered m-lines.
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Video operator\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {operator.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n")
        if offered:
            body += (f"m=video {operator_video.getsockname()[1]} RTP/AVP 26\r\n"
                "a=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n")
        operator.respond(request, operator.remote, 200, body.encode())
        operator.answered.set()

    monkeypatch.setattr(operator, "answer", answer_video)
    wire = []
    native_respond = operator.respond

    def respond(request, address, status, body=b""):
        wire.append({"method": None, "status": status, "call_id": request.header("Call-ID"),
            "cseq": request.header("CSeq"), "body": body.decode(errors="replace")})
        return native_respond(request, address, status, body)

    monkeypatch.setattr(operator, "respond", respond)
    native_receive = SipDatagramQueueProtocol.datagram_received

    def receive(protocol, raw, address):
        nonlocal reject_source_update
        try:
            message = sip.parse_message(raw)
        except sip.SipError:
            return native_receive(protocol, raw, address)
        wire.append({"method": message.method, "status": message.status_code,
            "call_id": message.header("Call-ID"), "cseq": message.header("CSeq"),
            "body": message.body.decode(errors="replace")})
        if reject_source_update and message.method == "INVITE" and protocol is source.protocol:
            reject_source_update = False
            headers = [(name, message.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
            protocol.transport.sendto(sip.build_response(488, "Not Acceptable Here", headers), address)
            return
        return native_receive(protocol, raw, address)

    monkeypatch.setattr(SipDatagramQueueProtocol, "datagram_received", receive)
    source_account, picker_account = (sip_test_account(lab, identity) for identity in ("bedroom1", "bedroom0"))
    common = {"local_sip_port": 0, "supported_formats": [AudioFormat(16000, frame_ms=20)],
        "codec_policy": CodecPolicy(audio=("L16",))}
    source = SipCallClient(local_ip="127.0.0.2", local_name="Video source",
        username=source_account.username, password=source_account.password,
        local_rtp_port=source_audio.getsockname()[1], local_video_rtp_port=source_video.getsockname()[1],
        video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),), **common)
    native_pickup = pickup_method in {"sip", "sip_route", "sip_video"} or pickup_method.startswith("repark_")
    picker = SipCallClient(local_ip="127.0.0.1", local_name="Pickup phone",
        username=picker_account.username, password=picker_account.password,
        local_rtp_port=picker_audio.getsockname()[1], **common,
        **({"local_video_rtp_port": operator_video.getsockname()[1],
            "video_formats": (sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),)}
           if pickup_method == "sip_video" else {}))
    reject_source_update = False

    async def accept_source_update(previous, updated, _method):
        # This peer keeps its actual audio/video UDP sockets across re-offers.
        assert updated.remote_rtp_port == previous.remote_rtp_port
        if (updated.remote_video_rtp_port != previous.remote_video_rtp_port
                and (previous.video_format.direction != "inactive" or updated.video_format.direction != "inactive")):
            return None
        async def commit():
            return None
        return commit

    source.on_media_update = accept_source_update
    watchers = []
    evidence = {"wire": wire}
    from custom_components.voip_stack.runtime_data import registration_data
    route_filters = registration_data(lab.hass).route_trigger_filters
    route_key = object()
    if pickup_method == "sip_route":
        route_filters[route_key] = {"destination": "701"}
    try:
        assert await invite(source, lab, "bedroom0") == "in_call"
        watchers.append(asyncio.create_task(source.wait_for_dialog_termination()))
        source_id = source.dialog_ids.call_id
        await wait_for(lambda: lab.calls.resource_for(source_id, "relay") is not None)
        session = lab.calls.get_session(source_id)
        initial = lab.calls.resource_for(source_id, "relay")
        video, original_transport = initial.video_relay, initial.left_transport
        assert video is not None and source.dialog.video_format is not None
        if pickup_method == "sip_video" or pickup_method.startswith("repark_"):
            await verify_video_exchange(lab, video, source_video, operator_video)
        result = await lab.hass.services.async_call("voip_stack", "park",
            {"device_id": "device-bedroom0"}, blocking=True, return_response=True)
        assert result["slot"] == "701" and result["call_id"] == source_id
        lot = get_parking_lot(lab.hass)
        await wait_for(lambda: "701" in lot.calls)
        parked_media = lab.calls.resource_for(source_id, "relay")
        assert parked_media.transport is original_transport and parked_media.video_relay is video
        assert video.left.video_format.direction == video.right.video_format.direction == "inactive"
        evidence.update(source_id=source_id, parked_ports=sorted(lab.runtime.rtp_port_pool["used"]))
        if pickup_failure:
            original_offer = lab.calls.resource_for(source_id, "parking_video_offer")
            original_source_offer = original_offer.source
            if pickup_failure == "reject":
                reject_source_update = True
            else:
                original_set_protocol = original_transport.set_protocol
                failed = False
                def set_protocol(protocol):
                    nonlocal failed
                    if not failed:
                        failed = True
                        raise RuntimeError("injected pickup ownership failure")
                    return original_set_protocol(protocol)
                monkeypatch.setattr(original_transport, "set_protocol", set_protocol)
            failure = await invite(picker, lab, "701")
            if pickup_failure == "reject":
                assert failure != "in_call"
            else:
                await wait_for(lambda: failed and lot.calls["701"].claim is None)
            assert lot.calls["701"].claim is None
            assert session.live and session.owner == "parking"
            assert lab.calls.resource_for(source_id, "relay") is parked_media
            assert parked_media.transport is original_transport and not original_transport.is_closing()
            assert parked_media.video_relay is video and not video._staged_peers
            assert video.left.video_format.direction == video.right.video_format.direction == "inactive"
            assert sorted(lab.runtime.rtp_port_pool["used"]) == evidence["parked_ports"]
            assert lab.calls.resource_for(source_id, "parking_video_offer") is original_offer
            assert original_offer.source is original_source_offer
            assert original_offer.held_peer is video.left
            evidence["rollback_preserved"] = True
            await picker.close()
            picker = SipCallClient(local_ip="127.0.0.1", local_name="Audio pickup retry",
                username=picker_account.username, password=picker_account.password,
                local_rtp_port=picker_audio.getsockname()[1], **common)
        if pickup_method in {"browser", "browser_no_video", "browser_video"}:
            from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
            from custom_components.voip_stack.roster import RosterEntry
            browser_endpoint = PhoneEndpoint(endpoint_id="audio-browser", device_id="audio-browser-device",
                name="Audio browser", username="audio_browser", kind=EndpointKind.BROWSER, availability="available",
                capabilities=frozenset({"audio", "dtmf", "video"} if pickup_method != "browser_no_video" else {"audio", "dtmf"}))
            lab.runtime.endpoints.register(browser_endpoint)
            lab.roster.append(RosterEntry(browser_endpoint.name,
                metadata={"local_ha": True, "endpoint_id": browser_endpoint.endpoint_id}))
            if pickup_method == "browser_video":
                from custom_components.voip_stack.const import CONF_VIDEO_CAMERA_SEND
                lab.runtime.transport_config[CONF_VIDEO_CAMERA_SEND] = True
            try:
                await lab.hass.services.async_call("voip_stack", "pickup", {
                    "device_id": browser_endpoint.device_id, "slot": "701",
                    "media_client_id": "audio-browser-owner",
                    "answer_timeout": 3,
                    **({"accept_video": False, "send_video": False} if pickup_method == "browser" else
                       {"send_video": True} if pickup_method == "browser_video" else {}),
                }, blocking=True)
            except Exception as error:
                evidence["pickup_error"] = str(error)
                raise
            await wait_for(lambda: not lot.calls)
            descriptor = lab.calls.resource_for(source_id, "softphone_media")
            expected_video_direction = "sendrecv" if pickup_method == "browser_video" else "inactive"
            assert descriptor["video_direction"] == expected_video_direction
            assert source.dialog.local_video_direction == expected_video_direction
            if pickup_method == "browser_video":
                # This leg is UAS at the PBX. Independent wire observations
                # require the same held-port transition as the outgoing case.
                offers = [item for item in wire if item["method"] == "INVITE"
                    and item["call_id"] == source_id and sdp.parse_video_sdp(item["body"])]
                inactive, active = [sdp.parse_video_sdp(item["body"]) for item in offers[-2:]]
                assert inactive["direction"] == "inactive" and active["direction"] == "sendrecv"
                assert inactive["media_port"] == active["media_port"]
            assert lab.calls.get_session(source_id) is session
            await verify_browser_audio(lab, source, source_audio, browser_endpoint.endpoint_id)
            evidence["audio_bidirectional"] = True
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": browser_endpoint.device_id}, blocking=True)
            await wait_for(lambda: not lab.calls.sessions)
            assert not lab.runtime.rtp_port_pool["used"]
            evidence["cleanup"] = True
            return
        if pickup_method == "service":
            from .test_video_originate_unknown_ha import set_configured_video_policy
            set_configured_video_policy(lab, "bedroom0", False)
            monkeypatch.setattr(operator, "answer", answer_audio)
            try:
                await lab.hass.services.async_call("voip_stack", "pickup",
                    {"device_id": "device-bedroom0", "slot": "701", "answer_timeout": 3}, blocking=True)
            except Exception as error:
                evidence["pickup_error"] = str(error)
                raise
            pickup_result = "in_call"
        else:
            pickup_result = await invite(picker, lab, "701")
        evidence.update(pickup_result=pickup_result, pickup_status=picker.last_sip_status_code)
        assert pickup_result == "in_call", evidence
        if native_pickup:
            watchers.append(asyncio.create_task(picker.wait_for_dialog_termination()))
        await wait_for(lambda: not lot.calls)
        relay = lab.calls.resource_for(source_id, "relay")
        assert lab.calls.get_session(source_id) is session
        assert relay.left_transport is original_transport
        destination_client = (picker if native_pickup else
            lab.calls.sip_client_for(lab.calls.bridge_link_for(source_id)))
        assert (destination_client.dialog.video_format is not None) == (pickup_method == "sip_video")
        assert relay.video_relay is video
        expected_direction = "sendrecv" if pickup_method == "sip_video" else "inactive"
        assert video.left.video_format.direction == video.right.video_format.direction == expected_direction
        assert not video.transcoding and not video._staged_peers
        pickup_answers = [item for item in wire if item["call_id"] == destination_client.dialog_ids.call_id
            and item["status"] == 200 and item["cseq"].endswith(" INVITE")]
        assert pickup_answers and pickup_answers[-1]["body"].count("m=") == (2 if pickup_method == "sip_video" else 1)
        if pickup_method == "service":
            await wait_for(lambda: any(request.method == "ACK" and
                request.header("Call-ID") == destination_client.dialog_ids.call_id for request in operator.requests))
        # Discard the parked application's already delivered silence before
        # measuring the resumed conversation's independently packetized PCM.
        await wait_for(lambda: parked_media.closed.is_set())
        for sock in (source_audio, picker_audio):
            while True:
                try:
                    sock.recv(65535)
                except BlockingIOError:
                    break
        source_payload = struct.pack("!320h", *([1234] * 320))
        picker_payload = struct.pack("!320h", *([-2345] * 320))
        if native_pickup:
            picker_destination = (picker.dialog.remote_rtp_host, picker.dialog.remote_rtp_port)
            picker_payload_type = picker.dialog.send_format.payload_type
            def receive_picker():
                return lab.hass.loop.sock_recv(picker_audio, 4096)
            send_picker = picker_audio
        else:
            while not operator.audio.empty():
                operator.audio.get_nowait()
            picker_destination = ("127.0.0.1", int(re.search(rb"m=audio (\d+)", operator.last_request.body)[1]))
            picker_payload_type = operator.payload_type
            async def receive_picker():
                raw, _time = await operator.audio.get()
                return raw
            send_picker = operator.rtp_socket
        for index in range(8):
            await lab.hass.loop.sock_sendto(source_audio,
                rtp.build_packet(rtp.RtpPacket(source.dialog.send_format.payload_type,
                    300 + index, 9600 + 320 * index, 0x1212, source_payload)),
                (source.dialog.remote_rtp_host, source.dialog.remote_rtp_port))
            await lab.hass.loop.sock_sendto(send_picker,
                rtp.build_packet(rtp.RtpPacket(picker_payload_type,
                    400 + index, 12800 + 320 * index, 0x3434, picker_payload)), picker_destination)
        from .support.rtp_samples import receive_l16_samples
        received_picker = await asyncio.wait_for(receive_l16_samples(receive_picker,
            8 * len(source_payload), destination_client.dialog.recv_format.payload_type
                if native_pickup else operator.payload_type), 2)
        received_source = await asyncio.wait_for(receive_l16_samples(
            lambda: lab.hass.loop.sock_recv(source_audio, 4096),
            8 * len(picker_payload), source.dialog.recv_format.payload_type), 2)
        assert received_picker == source_payload * 8
        assert received_source == picker_payload * 8
        evidence["audio_bidirectional"] = True
        if pickup_method == "sip_video":
            await verify_video_exchange(lab, video, source_video, operator_video)
            evidence["video_bidirectional"] = True
        else:
            await verify_video_held(lab, video, source_video, operator_video)
            evidence["video_remains_held"] = True
        if pickup_method.startswith("repark_"):
            offer = lab.calls.resource_for(source_id, "parking_video_offer")
            evidence["pre_repark_offer"] = {"present": offer is not None,
                "direction": offer.source.video_format.direction if offer is not None else "",
                "held_peer_current": offer.held_peer is video.left if offer is not None else False,
                "owner_type": type(offer.dialog_owner).__name__ if offer is not None else ""}
            if pickup_method == "repark_other_wire":
                # A retained offer from another wire identity must not supply
                # video intent for this call, even on the same account.
                offer.wire_id = "other-dialog"
                offer.source = replace(offer.source, connection_held=True)
                from custom_components.voip_stack.runtime_data import sip_endpoint_manager
                owned_offer = sip_endpoint_manager(lab.hass).peer_offer_for_call(source_id)
                assert sdp.parse_video_sdp(owned_offer)["direction"] == "sendrecv"
            await lab.hass.services.async_call("voip_stack", "park", {
                "device_id": "device-bedroom0"}, blocking=True)
            await wait_for(lambda: "701" in lot.calls)
            evidence["repark_offer_direction"] = lab.calls.resource_for(source_id, "parking").video_source.video_format.direction
            await picker.close()
            picker = SipCallClient(local_ip="127.0.0.1", local_name="Video pickup after audio",
                username=picker_account.username, password=picker_account.password,
                local_rtp_port=picker_audio.getsockname()[1], local_video_rtp_port=operator_video.getsockname()[1],
                video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),), **common)
            if pickup_method == "repark_reject":
                original_offer = lab.calls.resource_for(source_id, "parking_video_offer")
                original_source_offer = original_offer.source
                reject_source_update = True
                assert await invite(picker, lab, "701") != "in_call"
                assert lot.calls["701"].claim is None
                assert session.live and session.owner == "parking"
                assert lab.calls.resource_for(source_id, "parking_video_offer") is original_offer
                assert original_offer.source is original_source_offer
                assert video.left.video_format.direction == "inactive"
                await picker.close()
                picker = SipCallClient(local_ip="127.0.0.1", local_name="Video retry after peer rejection",
                    username=picker_account.username, password=picker_account.password,
                    local_rtp_port=picker_audio.getsockname()[1], local_video_rtp_port=operator_video.getsockname()[1],
                    video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),), **common)
            assert await invite(picker, lab, "701") == "in_call"
            watchers.append(asyncio.create_task(picker.wait_for_dialog_termination()))
            await wait_for(lambda: not lot.calls)
            resumed = lab.calls.resource_for(source_id, "relay")
            evidence["repark_source_video_direction"] = source.dialog.local_video_direction
            assert source.dialog.local_video_direction == "sendrecv"
            assert resumed.video_relay is video
            await verify_video_exchange(lab, video, source_video, operator_video)
            evidence["repark_video_bidirectional"] = True
            if pickup_method == "repark_other_wire":
                evidence["different_wire_offer_ignored_current_peer_offer_used"] = True
            for sock in (source_audio, picker_audio):
                while True:
                    try:
                        sock.recv(65535)
                    except BlockingIOError:
                        break
            for outgoing, incoming, dialog, sample in (
                (source_audio, picker_audio, source.dialog, 4567),
                (picker_audio, source_audio, picker.dialog, -5678),
            ):
                payload = struct.pack("!320h", *([sample] * 320))
                await lab.hass.loop.sock_sendto(outgoing,
                    rtp.build_packet(rtp.RtpPacket(dialog.send_format.payload_type, 800, 256000, 0x1212, payload)),
                    (dialog.remote_rtp_host, dialog.remote_rtp_port))
                received = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(incoming, 4096), 2))
                assert received.payload == payload
            evidence["repark_audio_bidirectional"] = True
        await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": "device-bedroom0"}, blocking=True)
        await wait_for(lambda: not lab.calls.sessions)
        assert not lot.calls and not lab.runtime.rtp_port_pool["used"]
        assert not lab.calls.endpoint_claims_snapshot() and not lab.calls.relays_snapshot()
        evidence["cleanup"] = True
    finally:
        route_filters.pop(route_key, None)
        (tmp_path / "video-park-audio-pickup.json").write_text(json.dumps(evidence, indent=2) + "\n")
        for call in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(call.call_id, TerminationIntent("test_cleanup"))
        for client in (picker, source):
            await client.close()
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        for sock in (source_audio, source_video, picker_audio, operator_video):
            sock.close()
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)


async def verify_video_held(lab, video, source_video, operator_video):
    video_counts = (video.left_tx_packets, video.right_tx_packets, video.dropped)
    for sock, port in ((source_video, video.left_port), (operator_video, video.right_port)):
        # A late RTP/JPEG packet from the retired video generation must
        # remain held and never become media for the audio-only phone.
        payload = b"\x00\x00\x00\x00\x00\x32\x01\x01\x00"
        await lab.hass.loop.sock_sendto(sock,
            rtp.build_packet(rtp.RtpPacket(26, 7, 90000, 0x5656, payload, marker=True)),
            ("127.0.0.1", port))
    await wait_for(lambda: video.dropped >= video_counts[2] + 2)
    assert (video.left_tx_packets, video.right_tx_packets) == video_counts[:2]
