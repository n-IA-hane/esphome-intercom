"""A retained video caller can resume audio on an ordinary SIP pickup phone."""

from custom_components.voip_stack.ha.directory.directory_runtime import routing_snapshot
from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import errno
import json
import re
import socket
import struct
from contextlib import ExitStack, contextmanager
from dataclasses import replace as replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_local_media import same_media_contract
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_automation_originate_ha import lab as lab, register_shared_phone
from .test_trunk_calls_ha import sip_test_account
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


def media_socket(host):
    result = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    result.bind((host, 0))
    result.setblocking(False)
    return result


@contextmanager
def _peer_media_pair(host):
    """Own both the advertised RTP port and the implicit RTCP port on this interface."""
    for _ in range(32):
        with media_socket(host) as rtp_socket, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rtcp_socket:
            port = rtp_socket.getsockname()[1]
            if port == 65535:
                continue
            try:
                rtcp_socket.bind((host, port + 1))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                continue
            yield rtp_socket
            return
    raise RuntimeError(f"No adjacent RTP/RTCP ports available on {host}")


@pytest.fixture
def parking_peer_media():
    with ExitStack() as sockets:
        yield tuple(sockets.enter_context(_peer_media_pair(host))
                    for host in ("127.0.0.2", "127.0.0.2", "127.0.0.1", "127.0.0.1"))


async def wait_for(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


async def invite(client, runtime, target):
    result = await client.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
    return await client.wait_for_final(timeout=3) if result == "ringing" else result


async def verify_browser_audio(lab, source, source_audio, browser):
    from aiohttp import WSMsgType
    from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame, decode_audio_frame
    while True:
        try:
            source_audio.recv(65535)
        except BlockingIOError:
            break
    while not browser.audio.empty():
        browser.audio.get_nowait()
    source_payload = struct.pack("!320h", *([1234] * 320))
    rate, width, channels, frame_ms = browser.json[-1]["tx_format"].split(":")
    assert width == "s16le"
    sample_count = round(int(rate) * float(frame_ms) / 1000 * int(channels))
    payload = encode_audio_frame(struct.pack(f"<{sample_count}h", *([-2345] * sample_count)))
    for index in range(8):
        await lab.hass.loop.sock_sendto(source_audio,
            rtp.build_packet(rtp.RtpPacket(source.dialog.send_format.payload_type,
                1000 + index, 320000 + 320 * index, 0x7878, source_payload)),
            (source.dialog.remote_rtp_host, source.dialog.remote_rtp_port))
        for _ in range(round(20 / float(frame_ms))):
            browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=payload))
        await asyncio.sleep(.02)
    async with asyncio.timeout(2):
        while True:
            pcm = decode_audio_frame(await browser.audio.get())
            values = struct.unpack(f"<{len(pcm)//2}h", pcm)
            if values and abs(sum(values) / len(values) - 1234) < 20:
                break
    async with asyncio.timeout(2):
        while True:
            packet = rtp.parse_packet(await lab.hass.loop.sock_recv(source_audio, 4096))
            values = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
            if values and abs(sum(values) / len(values) + 2345) < 20:
                break


async def verify_video_exchange(lab, video, left_socket, right_socket):
    from custom_components.voip_stack.core import video_rtp
    from custom_components.voip_stack.core.sip_stun import is_stun_message
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame

    frame = await _jpeg_frame((8, 8))
    sequence = getattr(lab, "parking_video_sequence", 500)
    lab.parking_video_sequence = sequence + 100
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
        packets = video_rtp.packetize_jpeg(frame, payload_type=26, sequence=sequence,
            timestamp=sequence * 900, ssrc=ssrc)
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
    parking_peer_media, lab, monkeypatch, tmp_path, pickup_method, pickup_failure, hass_admin_user, *, selected_destination=None,
):
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    # Configure the normal listener before accepting the first video offer.
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    lab.runtime.transport_config[CONF_SIP_VIDEO] = True
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    assert lab.calls is not None and lab.calls.active
    for index in range(2):
        await register_shared_phone(lab, index, network=True)
    registrar = _integration_services(lab.hass).get("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    source_audio, source_video, picker_audio, operator_video = parking_peer_media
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
    from custom_components.voip_stack.ha.runtime.entry import registration_data
    route_filters = registration_data(lab.hass).route_trigger_filters
    route_key = object()
    if pickup_method == "sip_route":
        route_filters[route_key] = {"destination": "701"}
    browser_state = SimpleNamespace(lab=lab, tasks=watchers)
    try:
        from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection, video_leg as video_leg
        assert await invite(source, lab, "bedroom0") == "in_call"
        watchers.append(asyncio.create_task(source.wait_for_dialog_termination()))
        source_id = source.dialog_ids.call_id
        browser_state.call_id = source_id
        await wait_for(lambda: lab.calls.resource_for(source_id, "relay") is not None)
        session = lab.calls.get_session(source_id)
        initial = lab.calls.resource_for(source_id, "relay")
        initial_video = initial.video_relay
        assert initial_video is not None and source.dialog.video_format is not None
        operator_leg = next(leg for leg in session.legs.values()
            if leg.media is not None and leg.media.audio is initial.right_media)
        assert operator_leg.media.video is initial_video.right_stream
        if selected_destination is not None:
            operator_leg.selection = selected_destination
            admission_before = session.routing_origin, session.routing_permissions
        audio_leg, video_stream = initial.left_media, initial_video.left_stream
        accepted_source = source.dialog
        def retained_identity():
            return (audio_leg, audio_leg.stream.lease, audio_leg.transport,
                audio_leg.stream.rtp_socket.fileno(), audio_leg.stream.rtcp_socket.fileno(),
                audio_leg.sender, video_stream, video_stream.lease,
                video_stream.rtp_socket.fileno(), video_stream.rtcp_socket.fileno(),
                video_stream.rtp_transport, video_stream.rtcp_transport)
        identity = retained_identity()
        if pickup_method == "sip_video" or pickup_method.startswith("repark_"):
            await verify_video_exchange(lab, initial_video, source_video, operator_video)
        def source_offers():
            return [item for item in wire if item["method"] == "INVITE"
                and item["call_id"] == source_id]
        offers_before = len(source_offers())
        result = await lab.hass.services.async_call("voip_stack", "park",
            {"device_id": "device-bedroom0"}, blocking=True, return_response=True)
        assert result["slot"] == "701" and result["call_id"] == source_id
        lot = get_parking_lot(lab.hass)
        await wait_for(lambda: "701" in lot.calls)
        parked = lot.calls["701"]
        assert parked.session is session and parked.application is session.control.application
        assert parked.application.commit_receipt.current
        parked_media = parked.application.media
        assert lab.calls.resource_for(source_id, "relay") is parked_media
        assert parked_media.audio_leg is audio_leg and parked_media.transport is identity[2]
        held = parked_media.video_hold
        assert isinstance(held, VideoHoldConnection) and held.current and held.stream is video_stream
        assert initial_video._stop_requested
        assert same_media_contract(source.dialog, accepted_source) and retained_identity() == identity
        assert len(source_offers()) == offers_before
        # MediaStream.closed marks the start of asynchronous cleanup. The
        # signaling leg becomes terminal only after both media owners drain.
        await wait_for(lambda: operator_leg.closed)
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == {audio_leg.local_port, video_stream.local_port}
        evidence.update(source_id=source_id, parked_ports=sorted(lab.runtime.rtp_port_pool.snapshot().used_ports))
        if pickup_failure == "reject":
            # This peer refuses any needless offer. A pure reconnection must
            # still succeed: retained capability needs no port-move exchange.
            reject_source_update = True
        if pickup_failure == "commit":
            native_attach = lab.calls.attach_relay
            injected = []
            def fail_after_publication(call_id, relay):
                native_attach(call_id, relay)
                if call_id == source_id and not injected:
                    assert relay.connected
                    injected.append(True)
                    raise RuntimeError("injected policy publication failure after media commit")
            with monkeypatch.context() as fault:
                fault.setattr(lab.calls, "attach_relay", fail_after_publication)
                await invite(picker, lab, "701")
                await wait_for(lambda: injected and lot.calls["701"].claim is None)
            assert injected == [True]
            assert session.live and session.owner == "parking"
            assert lab.calls.resource_for(source_id, "relay") is parked_media
            assert held.current and video_stream.attachment.owner is held
            assert parked_media._attachment.current and retained_identity() == identity
            assert sorted(lab.runtime.rtp_port_pool.snapshot().used_ports) == evidence["parked_ports"]
            assert same_media_contract(source.dialog, accepted_source)
            evidence["rollback_preserved"] = True
            await picker.close()
            picker = SipCallClient(local_ip="127.0.0.1", local_name="Audio pickup retry",
                username=picker_account.username, password=picker_account.password,
                local_rtp_port=picker_audio.getsockname()[1], **common)
        if pickup_method in {"browser", "browser_no_video", "browser_video"}:
            from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
            from .test_retained_browser_video_handoff_ha import attach_recipient_audio
            endpoint = PhoneEndpoint(endpoint_id="audio-browser", device_id="audio-browser-device",
                name="Audio browser", username="audio_browser", kind=EndpointKind.BROWSER, availability="available",
                capabilities=frozenset({"audio", "dtmf", "video"} if pickup_method != "browser_no_video"
                    else {"audio", "dtmf"}))
            from .test_parking_browser_rollback_ha import install_documents
            from .document_media_test_inputs import document_context
            document_id = "audio-browser-owner"
            install_documents(lab, endpoint, hass_admin_user, document_id)
            context = document_context(lab.runtime, endpoint.endpoint_id, document_id)
            if pickup_method == "browser_video":
                from custom_components.voip_stack.ha.configuration.const import CONF_VIDEO_CAMERA_SEND
                lab.runtime.transport_config[CONF_VIDEO_CAMERA_SEND] = True
            pickup = asyncio.create_task(lab.hass.services.async_call("voip_stack", "pickup", {
                "device_id": endpoint.device_id, "slot": "701", "media_client_id": document_id,
                "answer_timeout": 3,
                **({"accept_video": False, "send_video": False} if pickup_method == "browser" else
                   {"send_video": True} if pickup_method == "browser_video" else {}),
            }, blocking=True, context=context))
            watchers.append(pickup)
            await wait_for(lambda: pickup.done() or lab.calls.resource_for(source_id,
                f"softphone_media_endpoint:{endpoint.endpoint_id}") is not None)
            if pickup.done():
                await pickup
            _, boundary = await attach_recipient_audio(browser_state, endpoint, client_id="audio-browser-owner")
            await pickup
            assert not lot.calls and lab.calls.get_session(source_id) is session
            descriptor = lab.calls.resource_for(source_id, f"softphone_media_endpoint:{endpoint.endpoint_id}")
            connection = lab.calls.resource_for(source_id, "relay")
            assert connection.connected and connection.left_media is audio_leg
            assert connection.right_media is descriptor["frame_audio"]
            assert bool(descriptor.get("camera_send_authorized")) == (pickup_method == "browser_video")
            assert same_media_contract(source.dialog, accepted_source) and len(source_offers()) == offers_before
            assert retained_identity() == identity
            await verify_browser_audio(lab, source, source_audio, boundary)
            evidence["audio_bidirectional"] = True
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": endpoint.device_id}, blocking=True)
            await wait_for(lambda: not lab.calls.sessions)
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            evidence["cleanup"] = True
            return
        if pickup_method == "service":
            from .test_video_originate_unknown_ha import set_configured_video_policy
            set_configured_video_policy(lab, "bedroom0", False)
            monkeypatch.setattr(operator, "answer", answer_audio)
            await lab.hass.services.async_call("voip_stack", "pickup",
                {"device_id": "device-bedroom0", "slot": "701", "answer_timeout": 3}, blocking=True)
        else:
            assert await invite(picker, lab, "701") == "in_call"
            watchers.append(asyncio.create_task(picker.wait_for_dialog_termination()))
        await wait_for(lambda: not lot.calls)
        relay = lab.calls.resource_for(source_id, "relay")
        assert lab.calls.get_session(source_id) is session and relay.left_media is audio_leg
        assert retained_identity() == identity
        destination_client = picker if native_pickup else sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(source_id))
        if selected_destination is not None:
            picked_leg = next(leg for leg in session.legs.values()
                if leg.media is not None and leg.media.audio is relay.right_media)
            assert picked_leg.selection is not None, "Parking pickup lost the retired destination selection"
            assert picked_leg.selection.source is selected_destination.source
            assert picked_leg.selection.scope is selected_destination.scope
            picked_endpoint = lab.runtime.endpoints.require(picked_leg.endpoint_id)
            assert picked_leg.selection.destination == (picked_endpoint.username if pickup_method == "service"
                                                        else picked_leg.endpoint_id)
            assert session.routing_origin == admission_before[0]
            assert set(admission_before[1].endpoint_ids) <= set(session.routing_permissions.endpoint_ids)
            from custom_components.voip_stack.pbx.call.route_selection import DestinationScope
            if selected_destination.scope is DestinationScope.LOCAL_DESTINATIONS:
                from custom_components.voip_stack.ha.sip.transfer import async_transfer_target
                from custom_components.voip_stack.core.sip_transfer import SipReferTarget
                from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
                from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
                # The actual admitted picker must reject a later provider REFER
                # before changing its audio connection or inviting a new target.
                with monkeypatch.context() as routing:
                    routing.setattr(EndpointRouteResolver, "route", lambda *_args:
                        RouteDecision(RouteAction.TRUNK, target="12025550123"))
                    result = await async_transfer_target(lab.runtime, picked_leg.sip_call_id or picked_leg.leg_id,
                        SipReferTarget("sip:12025550123@provider.example"),
                        source_client=picked_leg.dialog, directory_reader=routing_snapshot)
                assert not result.accepted and result.status == 403
                assert result.state == "collected_external_destination_denied"
                assert lab.calls.resource_for(source_id, "relay") is relay and session.live
        assert (destination_client.dialog.video_format is not None) == (pickup_method == "sip_video")
        if pickup_method == "service":
            assert not destination_client.video_offer_formats
            destination_offers = [request for request in operator.invites
                if request.header("Call-ID") == destination_client.dialog.call_id]
            assert len(destination_offers) == 1, "Audio-only account policy must survive the optional recovery phase"
            assert sdp.parse_video_sdp(destination_offers[0].body) is None
            assert session.live and relay.video_relay is None
        assert same_media_contract(source.dialog, accepted_source) and len(source_offers()) == offers_before
        await wait_for(lambda: parked_media.closed.is_set())
        async def duplex(left_value, right_value, sequence):
            for sock in (source_audio, picker_audio):
                while True:
                    try:
                        sock.recv(65535)
                    except BlockingIOError:
                        break
            if native_pickup:
                target = (picker.dialog.remote_rtp_host, picker.dialog.remote_rtp_port)
                target_pt = picker.dialog.send_format.payload_type
                def receive_target():
                    return lab.hass.loop.sock_recv(picker_audio, 4096)
                send_target = picker_audio
            else:
                while not operator.audio.empty():
                    operator.audio.get_nowait()
                target = ("127.0.0.1", int(re.search(rb"m=audio (\d+)", operator.last_request.body)[1]))
                target_pt, send_target = operator.payload_type, operator.rtp_socket
                async def receive_target():
                    raw, _time = await operator.audio.get()
                    return raw
            left_payload = struct.pack("!320h", *([left_value] * 320))
            right_payload = struct.pack("!320h", *([right_value] * 320))
            for index in range(8):
                for sock, target_address, pt, payload, ssrc in (
                    (source_audio, (source.dialog.remote_rtp_host, source.dialog.remote_rtp_port),
                        source.dialog.send_format.payload_type, left_payload, 0x1212),
                    (send_target, target, target_pt, right_payload, 0x3434)):
                    await lab.hass.loop.sock_sendto(sock, rtp.build_packet(rtp.RtpPacket(pt,
                        sequence + index, (sequence + index) * 320, ssrc, payload)), target_address)
            from .support.rtp_samples import receive_l16_samples
            outgoing = await asyncio.wait_for(receive_l16_samples(receive_target,
                8 * len(left_payload), destination_client.dialog.recv_format.payload_type
                    if native_pickup else operator.payload_type), 2)
            incoming = await asyncio.wait_for(receive_l16_samples(lambda: lab.hass.loop.sock_recv(source_audio, 4096),
                8 * len(right_payload), source.dialog.recv_format.payload_type), 2)
            assert outgoing == left_payload * 8 and incoming == right_payload * 8
        await duplex(1234, -2345, 300)
        evidence["audio_bidirectional"] = True
        if pickup_method == "sip_video":
            assert relay.video_relay.left_stream is video_stream
            await verify_video_exchange(lab, relay.video_relay, source_video, operator_video)
            evidence["video_bidirectional"] = True
        else:
            assert relay.video_relay is None
            current_hold = video_stream.attachment.owner
            assert isinstance(current_hold, VideoHoldConnection) and current_hold.current
            received = current_hold.received
            await lab.hass.loop.sock_sendto(source_video,
                rtp.build_packet(rtp.RtpPacket(26, 700, 630000, 0x9191, b"held-JPEG")),
                ("127.0.0.1", video_stream.local_port))
            await wait_for(lambda: current_hold.received == received + 1)
            evidence["video_remains_held"] = True
        if pickup_method.startswith("repark_"):
            if pickup_method == "repark_other_wire":
                # Obsolete feature-local hints cannot replace the exact live
                # CallLeg contract. This is intentionally a foreign wire ID.
                lab.calls.own_resource(source_id, "parking_video_offer:" + source_id,
                    SimpleNamespace(wire_id="another-dialog", source=None), lambda _reason: None)
            await lab.hass.services.async_call("voip_stack", "park", {"device_id": "device-bedroom0"}, blocking=True)
            await wait_for(lambda: "701" in lot.calls)
            assert retained_identity() == identity and same_media_contract(source.dialog, accepted_source)
            await picker.close()
            picker = SipCallClient(local_ip="127.0.0.1", local_name="Video pickup after audio",
                username=picker_account.username, password=picker_account.password,
                local_rtp_port=picker_audio.getsockname()[1], local_video_rtp_port=operator_video.getsockname()[1],
                video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG"),), **common)
            if pickup_method == "repark_reject":
                reject_source_update = True
            assert await invite(picker, lab, "701") == "in_call"
            watchers.append(asyncio.create_task(picker.wait_for_dialog_termination()))
            await wait_for(lambda: not lot.calls)
            destination_client = picker
            resumed = lab.calls.resource_for(source_id, "relay")
            assert retained_identity() == identity and same_media_contract(source.dialog, accepted_source)
            assert len(source_offers()) == offers_before
            assert resumed.video_relay.left_stream is video_stream
            await verify_video_exchange(lab, resumed.video_relay, source_video, operator_video)
            await duplex(4567, -5678, 800)
            evidence["repark_video_bidirectional"] = evidence["repark_audio_bidirectional"] = True
        await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": "device-bedroom0"}, blocking=True)
        await wait_for(lambda: not lab.calls.sessions)
        assert not lot.calls and not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.calls.endpoint_claims_snapshot() and not lab.calls.relays_snapshot()
        evidence["cleanup"] = True
    finally:
        route_filters.pop(route_key, None)
        (tmp_path / "video-park-audio-pickup.json").write_text(json.dumps(evidence, indent=2) + "\n")
        for call in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(call.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        for client in (picker, source):
            await client.close()
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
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


@pytest.mark.parametrize(("pickup_method", "pickup_failure", "external_allowed"), [
    ("sip", None, False), ("service", None, False),
    ("sip", None, True), ("service", None, True), ("sip", "commit", False),
])
async def test_parking_pickup_inherits_the_retired_destination_selection(
        parking_peer_media, lab, monkeypatch, tmp_path, pickup_method, pickup_failure, external_allowed, hass_admin_user):
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
    selected = DestinationSelection.collected("bedroom0", allow_external_numbers=external_allowed)
    await test_video_park_audio_only_pickup_keeps_audio_and_releases_resources(
        parking_peer_media, lab, monkeypatch, tmp_path, pickup_method, pickup_failure, hass_admin_user, selected_destination=selected)
