"""Camera intent uses real SIP exchanges and retains one call's media leases."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import json
import errno
import re
import socket
import struct
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.ha.directory import peer_snapshot
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from tests.test_automation_originate_ha import lab as lab
from tests.test_camera_intent_wire_ha import bootstrap_camera_phone_configuration, observe_camera_offers
from .native_document_test_inputs import begin_call, drain_tasks, register_documents, until
CAPS = (b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Standard PCM peer\r\n"
        b"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 96\r\n"
        b"a=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n")

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("initial_video_capable", [False, True])
async def test_standard_pcm_camera_intent_preserves_existing_audio_and_leases(
    lab, monkeypatch, tmp_path, hass_admin_user, initial_video_capable,
):
    """Wire and ownership proof; no browser or synthetic RTP counter is used."""
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.socket() as tcp:
        udp.bind(("127.0.0.1", 0))
        listener_port = udp.getsockname()[1]
        tcp.bind(("127.0.0.1", listener_port))
    lab.runtime.transport_config.update({
        "sip_port": listener_port, "sip_registrar_enabled": True,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True,
    })
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip

    source = PhoneEndpoint(endpoint_id="Camera caller", username="Camera caller", name="Camera caller",
        device_id="camera-wire-source", kind=EndpointKind.SIP_ACCOUNT,
        capabilities=frozenset({"audio", "dtmf", "video"}))
    receiver = PhoneEndpoint(endpoint_id="camera-wire-receiver", name="Wire receiver",
        username="camera-wire-receiver", kind=EndpointKind.SIP_ACCOUNT)
    lab.runtime.endpoints.register(source)
    lab.runtime.endpoints.register(receiver)
    await bootstrap_camera_phone_configuration(lab)
    source = lab.runtime.endpoints.require("Camera caller")
    receiver = lab.runtime.endpoints.require("camera-wire-receiver")
    document_id = "standard-camera-document"
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    tasks = []
    remove_observer = None
    assert not any(item.kind is EndpointKind.ESPHOME for item in lab.runtime.endpoints.endpoints)
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([SipAccount(receiver.username, receiver.name, "fixture-only")])
    lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)

    replies, acks = asyncio.Queue(), asyncio.Queue()
    options = asyncio.Event()
    requests = []
    peer_errors = []
    observations = []
    observe_camera_offers(monkeypatch, observations)
    flags = {"reject_next_video": False}
    peer_media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer_media.bind(("127.0.0.1", 0))
    peer_media.setblocking(False)

    class Receiver(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            try:
                message = sip.parse_message(raw)
                if message.is_response:
                    replies.put_nowait(message)
                    return
                via = re.sub(r";rport(?=;|$)", f";rport={address[1]}", message.header("Via"))
                via += f";received={address[0]}"
                headers = [("Via", via), *[(key, message.header(key)) for key in ("From", "Call-ID", "CSeq")]]
                to = message.header("To")
                headers.append(("To", to if ";tag=" in to else to + ";tag=wire-receiver"))
                body = b""
                if message.method == "OPTIONS":
                    body = CAPS
                    options.set()
                elif message.method in {"INVITE", "ACK", "BYE"}:
                    requests.append((message, address))
                    if message.method == "ACK":
                        acks.put_nowait(message)
                        return
                    if message.method == "INVITE":
                        if flags["reject_next_video"]:
                            flags["reject_next_video"] = False
                            self.transport.sendto(sip.build_response(488, "Not Acceptable Here", headers), address)
                            return
                        receive = re.search(rb"a=rtpmap:(\d+) L16/16000(?:/1)?\r", message.body)[1].decode()
                        _send = re.search(rb"a=rtpmap:(\d+) L16/16000(?:/1)?\r", message.body)[1].decode()
                        offered_audio = sdp.parse_sdp(message.body)
                        assert offered_audio["ptime"] > 0 and offered_audio["maxptime"] >= 20
                        assert b"a=x-voip-stack-flow:" not in message.body
                        video_offer = message.body.partition(b"m=video")[2]
                        video = (("m=video 35002 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=recvonly\r\n"
                            if b"a=sendrecv" in video_offer or b"a=sendonly" in video_offer else
                            "m=video 35002 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=inactive\r\n")
                            if video_offer else "")
                        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Wire receiver\r\n"
                            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                            f"m=audio {peer_media.getsockname()[1]} RTP/AVP {receive}\r\n"
                            f"a=rtpmap:{receive} L16/16000/1\r\n"
                            f"a=ptime:20\r\na=sendrecv\r\n{video}").encode()
                        port = self.transport.get_extra_info("sockname")[1]
                        headers.append(("Contact", f"<sip:{receiver.username}@127.0.0.1:{port};transport=udp>"))
                else:
                    return
                if body:
                    headers.append(("Content-Type", "application/sdp"))
                self.transport.sendto(sip.build_response(200, "OK", headers, body), address)
            except Exception as error:
                peer_errors.append(error)

    transport, _peer = await lab.hass.loop.create_datagram_endpoint(Receiver, local_addr=("127.0.0.1", 0))
    peer_port = transport.get_extra_info("sockname")[1]
    registration_uri = f"sip:127.0.0.1:{listener_port}"

    async def register(sequence, authorization=None):
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-camera-{sequence};rport"),
            ("From", f"<sip:{receiver.username}@127.0.0.1>;tag=camera-registration"),
            ("To", f"<sip:{receiver.username}@127.0.0.1>"), ("Call-ID", "camera-registration"),
            ("CSeq", f"{sequence} REGISTER"),
            ("Contact", f"<sip:{receiver.username}@127.0.0.1:{peer_port}>"),
            ("Expires", "60"), ("User-Agent", "Ordinary receiving phone")]
        if authorization:
            headers.append(("Authorization", authorization))
        transport.sendto(sip.build_request("REGISTER", registration_uri, headers), ("127.0.0.1", listener_port))
        async with asyncio.timeout(2):
            while True:
                reply = await replies.get()
                if reply.header("CSeq").endswith(" REGISTER"):
                    return reply

    async def action(name, **data):
        await lab.hass.services.async_call("voip_stack", name, {"device_id": source.device_id, **data},
            blocking=True, context=context)

    try:
        challenge = await register(1)
        assert challenge.status_code == 401
        authorization = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=receiver.username, password="fixture-only", method="REGISTER", uri=registration_uri)
        assert (await register(2, authorization)).status_code == 200
        await asyncio.wait_for(options.wait(), 2)
        async with asyncio.timeout(2):
            while registrar.registered_contacts(receiver.username)[0].capabilities is None:
                await asyncio.sleep(.01)
        from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
        from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
        directory = await async_refresh_directory(lab.hass)
        # Publish the entity platform's canonical directory result in this socket fixture.
        lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(directory)})
        call_ids = []
        for cycle in range(2):
            # Exercise both actual initial contracts: an audio-only browser
            # later enables video, or a video-capable browser negotiates recvonly.
            lab.runtime.endpoints.update(source.endpoint_id, capabilities=frozenset(
                {"audio", "dtmf", "video"} if initial_video_capable else {"audio", "dtmf"}))
            session, document, command = await begin_call(lab, source, receiver.name,
                document_id, context, tasks, receive_video=initial_video_capable)
            await command
            await until(lambda: session.answer_committed)
            initial_ack = await asyncio.wait_for(acks.get(), 2)
            call_id = initial_ack.header("Call-ID")
            call_ids.append(call_id)
            client = sip_calls.sip_client_for(lab.calls, call_id)
            assert client.dialog is not None and client.dialog.local_video_direction == "inactive"
            assert document_audio_port(find_document_participant(session, source.endpoint_id)) is document.media.frame_audio
            assert client.dialog.send_format.sample_rate == 16000 and client.dialog.recv_format.sample_rate == 16000
            assert client.dialog.send_format.frame_ms == 20
            initial_offer = next(request for request, _address in requests
                                 if request.method == "INVITE" and request.header("Call-ID") == call_id)
            assert client.dialog.recv_format.frame_ms == sdp.parse_sdp(initial_offer.body)["ptime"]
            audio_port = client.local_rtp_port
            audio_formats = (client.dialog.send_format, client.dialog.recv_format)
            if cycle == 0:
                audio = client.audio_media
                assert audio is lab.calls.get_leg_media(call_id, client.dialog_ids.call_id).audio
                fixed = (audio, audio.stream.lease, audio.stream.rtp_socket,
                    audio.stream.rtcp_socket, audio.sender,
                    audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
                bound_transport = audio.transport
                decoded = asyncio.Queue()
                pcm_format = AudioFormat(16000, frame_ms=20)
                # Observe the actual decoder while the admitted native
                # document connection retains its consumer and SIP strategy.
                original_attachment = audio.attachment
                remove_observer = audio.observe_pcm(lambda pcm, fmt: decoded.put_nowait((pcm, fmt)))
                assert audio.attachment is original_attachment and original_attachment.current
                lab.runtime.endpoints.update(source.endpoint_id, capabilities=frozenset({"audio", "dtmf", "video"}))
                sequence = 0

                def queue_audio(marker):
                    nonlocal sequence
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                        with pytest.raises(OSError) as error:
                            probe.bind(("0.0.0.0", audio_port))
                        assert error.value.errno == errno.EADDRINUSE
                    sequence += 1
                    payload = struct.pack("!320h", *([sum(marker)] * 320))
                    peer_media.sendto(rtp.build_packet(rtp.RtpPacket(
                        client.dialog.recv_format.payload_type, sequence, sequence * 320,
                        0xACED1234, payload)), ("127.0.0.1", audio_port))

                async def retained_audio(marker):
                    nonlocal bound_transport
                    assert (audio, audio.stream.lease, audio.stream.rtp_socket,
                        audio.stream.rtcp_socket, audio.sender,
                        audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()) == fixed
                    pcm, fmt = await asyncio.wait_for(decoded.get(), 2)
                    assert pcm == struct.pack("<320h", *([sum(marker)] * 320))
                    assert fmt == pcm_format and decoded.empty()
                    if bound_transport is None:
                        bound_transport = audio.transport
                    assert audio.transport is bound_transport and not bound_transport.is_closing()

                previous = client.dialog
                previous_ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
                flags["reject_next_video"] = True
                queue_audio(b"queued-before-rejected-video")
                await action("set_send_video", send_video=True)
                await asyncio.wait_for(acks.get(), 2)
                assert client.dialog is previous
                # The stream advertised in the rejected offer remains owned
                # by this exact live leg for its next offer; it is not leaked
                # or returned to the allocator while the dialog can reuse it.
                rejected_video = lab.calls.get_leg_media(call_id, client.dialog_ids.call_id).video
                assert rejected_video is not None and not rejected_video.closed
                rejected_video.validate_binding(require_bound=True)
                assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == previous_ports | {rejected_video.local_port}
                await retained_audio(b"queued-before-rejected-video")
                video_stream = rejected_video
                for step, enabled in enumerate((True, False, True)):
                    marker = b"queued-before-video-toggle:" + str(enabled).encode()
                    queue_audio(marker)
                    previous_dialog, before_requests = client.dialog, len(requests)
                    await action("set_send_video", send_video=enabled)
                    await retained_audio(marker)
                    if step == 0:
                        ack = await asyncio.wait_for(acks.get(), 2)
                        assert ack.header("Call-ID") == call_id
                        assert len(requests) == before_requests + 2
                    else:
                        assert client.dialog is previous_dialog
                        assert len(requests) == before_requests and acks.empty()
                    assert client.dialog.call_id == call_id
                    assert client.dialog.local_video_direction == "sendonly"
                    from custom_components.voip_stack.ha.web.video_ws_view import _active_video_session
                    effective = _active_video_session(lab.hass, source.endpoint_id,
                        document_id=document_id, call_id=session.call_id)
                    frame_video = document_video_port(find_document_participant(session, source.endpoint_id))
                    assert frame_video is not None and frame_video.document_can_send is enabled
                    assert not frame_video.document_can_receive
                    if enabled:
                        assert effective is not None and effective.port is frame_video
                    else:
                        assert effective is None and frame_video.direction == "inactive"
                    assert client.local_rtp_port == audio_port
                    assert (client.dialog.send_format, client.dialog.recv_format) == audio_formats
                    media = lab.calls.get_leg_media(call_id, client.dialog_ids.call_id)
                    assert media.audio is audio and media.video is not None
                    if video_stream is not None:
                        assert media.video is video_stream
                    video_stream = media.video
                    assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == {audio.local_port, media.video.local_port}
            if remove_observer is not None:
                remove_observer()
                remove_observer = None
            await action("hangup", call_id=session.call_id)
            assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert not peer_errors
        assert call_ids[0] != call_ids[1]
        observed = [(request.method, request.header("Call-ID")) for request, _address in requests]
        assert [method for method, _call in observed] == ["INVITE", "ACK"] * 3 + ["BYE", "INVITE", "ACK", "BYE"]
        trace = [{"method": request.method, "call_id": request.header("Call-ID"),
                  "cseq": request.header("CSeq"), "via": request.header("Via"), "source": list(address)}
                 for request, address in requests]
        (tmp_path / "udp-dialog-trace.json").write_text(json.dumps(trace, indent=2))
        for selected_call_id in call_ids:
            dialog_requests = [(request, address) for request, address in requests
                               if request.header("Call-ID") == selected_call_id]
            assert len({address for _request, address in dialog_requests}) == 1
            assert {request.method for request, _address in dialog_requests} == {"INVITE", "ACK", "BYE"}
            for request, address in dialog_requests:
                sent_by = request.header("Via").split(";", 1)[0].split()[-1]
                # Both are live owners in this fixture: the standard HA UDP
                # listener authenticated REGISTER; this call's socket received
                # its rport responses and retained the same tuple throughout.
                assert int(sent_by.rsplit(":", 1)[1]) in {listener_port, address[1]}
                assert ";rport" in request.header("Via")
        first = [request for request, _address in requests if request.method == "INVITE" and request.header("Call-ID") == call_ids[0]]
        assert [int(request.header("CSeq").split()[0]) for request in first] == sorted({int(request.header("CSeq").split()[0]) for request in first})
        assert len({re.search(rb"m=audio (\d+)", request.body)[1] for request in first}) == 1
    finally:
        (tmp_path / "camera-offer-outcomes.json").write_text(json.dumps({
            "operations": observations,
            "wire": [{"method": request.method, "call_id": request.header("Call-ID"),
                "cseq": request.header("CSeq"), "source": list(address),
                "body": request.body.decode(errors="replace")} for request, address in requests],
            "peer_errors": [repr(error) for error in peer_errors],
        }, indent=2))
        if remove_observer is not None:
            remove_observer()
        from custom_components.voip_stack.pbx.call.termination import TerminationIntent
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await drain_tasks(tasks)
        lab.runtime.browser_documents.close()
        transport.close()
        peer_media.close()
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
