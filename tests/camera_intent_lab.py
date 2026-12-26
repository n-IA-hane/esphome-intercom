"""Independent UDP peer and real browser media owners for camera intentions."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests import media_negotiation_inputs as media_inputs

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
import struct
from types import SimpleNamespace
from unittest.mock import Mock

from aiohttp import WSMsgType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from .sip_peer_sockets import bind_media_pair
from .test_owned_video_hold_sequence_ha import BrowserBoundary


class CameraPeer(asyncio.DatagramProtocol):
    def __init__(self):
        self.audio, self.audio_control = bind_media_pair()
        self.video, self.video_control = bind_media_pair()
        self.sockets = [self.audio, self.audio_control, self.video, self.video_control]
        self.messages, self.invites, self.answers = [], [], []
        self.responses = asyncio.Queue()
        self.initial_video = True
        self.originated = False
        self.hold_next = False
        self.pending = None
        self.waiting = asyncio.Event()
        self.codec = "JPEG"
        self.payload_type = 96
        self.cseq = 100

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        self.messages.append(message)
        if message.is_response:
            self.responses.put_nowait(message)
            return
        if message.method not in {"INVITE", "BYE"}:
            return
        if message.method == "INVITE":
            self.client_address = address
            self.invites.append(message)
            options = self.answers.pop(0) if self.answers and (self.originated or len(self.invites) > 1) else {}
            if (self.hold_next or options.get("hold")) and (self.originated or len(self.invites) > 1):
                self.hold_next = False
                self.pending = lambda: self.answer(message, address, options)
                self.waiting.set()
                return
        else:
            options = {}
        self.answer(message, address, options)

    def answer(self, message, address, options):
        headers = [(key, message.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        to = message.header("To")
        headers.append(("To", to if ";tag=" in to else to + ";tag=camera-peer"))
        headers.append(("Contact", f"<sip:peer@127.0.0.1:{self.transport.get_extra_info('sockname')[1]}>"))
        status, body = options.get("status", 200), ""
        if message.method == "INVITE" and status == 200:
            audio = next(fmt for fmt in sdp.offered_pcm_formats(message.body)
                         if fmt.encoding == "L16" and fmt.sample_rate == 16000)
            audio = replace(audio, frame_ms=options.get("frame_ms", 10))
            self.payload_type = audio.payload_type
            if options.get("new_audio"):
                self.audio, self.audio_control = bind_media_pair()
                self.sockets.extend((self.audio, self.audio_control))
            offered = sdp.parse_video_sdp(message.body)
            video = None
            if offered and offered["media_port"] and options.get("video", self.initial_video):
                video = next(fmt for fmt in sdp.offered_video_formats(message.body)
                             if fmt.encoding == options.get("codec", self.codec))
                if options.get("profile_level_id"):
                    video = replace(video, profile_level_id=options["profile_level_id"])
                if "video_framerate" in options:
                    video = replace(video, max_framerate=options["video_framerate"])
            body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1",
                self.audio.getsockname()[1], audio, audio, remote_sdp=message.body,
                video_port=self.video.getsockname()[1] if video else 0,
                video_format=video, video_direction=options.get("video_direction", sdp.local_direction_for_remote(video.direction))
                if video else "inactive")
            headers.append(("Content-Type", "application/sdp"))
        self.transport.sendto(sip.build_response(status, "OK" if status == 200
            else "Not Acceptable Here", headers, body.encode()), address)

    def release(self):
        reply, self.pending = self.pending, None
        if reply is not None:
            reply()

    async def offer(self, lab, *, codec="JPEG", direction="sendrecv", video=True, framerate=None):
        """An independent in-dialog offer, using the peer's own SIP identity."""
        self.cseq += 1
        formats = tuple(replace(fmt, max_framerate=framerate) for fmt in sdp.DEFAULT_VIDEO_FORMATS if fmt.encoding == codec)
        body = media_inputs.build_offer_directional("127.0.0.1", "127.0.0.1", self.audio.getsockname()[1],
            [AudioFormat(16000, frame_ms=10)], [AudioFormat(16000, frame_ms=10)],
            video_port=self.video.getsockname()[1] if video else 0,
            video_formats=formats if video else (),
            video_direction=direction)
        port = self.transport.get_extra_info("sockname")[1]
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-camera-{self.cseq};rport"),
            ("From", f"<sip:peer@127.0.0.1:{port}>;tag=camera-peer"),
            ("To", self.initial_response.header("To") if self.originated else self.invites[0].header("From")), ("Call-ID", lab.call_id),
            ("CSeq", f"{self.cseq} INVITE"), ("Content-Type", "application/sdp"),
            ("Contact", f"<sip:peer@127.0.0.1:{port}>")]
        uri = str(lab.current.request_uri) if self.originated else lab.current.local_uri
        self.transport.sendto(sip.build_request("INVITE", uri, headers, body.encode()), self.client_address)
        async with asyncio.timeout(2):
            while True:
                response = await self.responses.get()
                if response.header("CSeq") == f"{self.cseq} INVITE" and response.status_code >= 200:
                    break
        ack = [(key, response.header(key)) for key in ("Via", "From", "To", "Call-ID")]
        self.transport.sendto(sip.build_request("ACK", uri, [*ack, ("CSeq", f"{self.cseq} ACK")]),
                              self.client_address)
        return response

    def close(self):
        self.transport.close()
        for sock in self.sockets:
            sock.close()


async def ready(worker, event):
    waiter = asyncio.create_task(event.wait())
    try:
        done, _ = await asyncio.wait((worker, waiter), timeout=3, return_when=asyncio.FIRST_COMPLETED)
        if worker in done:
            worker.result()
        assert waiter in done, "The real browser media worker did not become ready"
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


def local_description(lab):
    if lab.client is not None:
        return lab.current.local_sdp_body
    dialog = lab.server.active_dialogs[lab.call_id]
    return dialog.local_sdp_body or dialog.answer_sdp


class CameraContext(SimpleNamespace):
    @property
    def current(self):
        return self.client.dialog if self.client is not None else self.server.active_dialogs[self.call_id].invite

    async def choose(self, enabled):
        from custom_components.voip_stack.ha.services.browser_video_intent import async_apply_send_video_intent
        self.store["send_video"] = enabled
        result = await async_apply_send_video_intent(self.hass, "phone", enabled)
        if (self.video is not None and not self.video.removed
                and find_document_participant(self.session, "phone", media_client_id=self.document_id) is not None
                and "phone" in self.session.endpoint_claims and not self.tasks[-1].done()):
            await self.wait_video_applied()
        return result

    @property
    def video_contracts(self):
        return [message for message in self.video_ws.json if "media_generation" in message]

    async def wait_video_applied(self):
        async with asyncio.timeout(3):
            while (not self.video_contracts or
                    self.video_contracts[-1].get("media_generation") != self.video_port.media_generation):
                await asyncio.sleep(0)

    async def attach_video(self):
        from custom_components.voip_stack.ha.web.websocket_owner import (
            MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
        )

        async with asyncio.timeout(3):
            while (session := video_ws_view._active_video_session(
                self.hass, "phone", document_id=self.document_id, call_id=self.call_id
            )) is None:
                await asyncio.sleep(0)
        self.video = session.relation.component.codec
        self.video_port = session.port
        self.video_ws = BrowserBoundary()
        owner = MediaWebSocketOwner(websocket=self.video_ws, client_id=self.document_id,
                                    user_id=self.user_id)
        owners, lock, key = await async_claim_call_media_owner(
            self.runtime.media, self.registry, self.call_id, "phone", owner, channel="video", timeout=2)

        async def serve():
            try:
                await video_ws_view._run_frame_video_session(
                    self.hass, owner.websocket, session, document_owner=owner)
            finally:
                await async_release_media_owner(owners, lock, key, owner)

        worker = asyncio.create_task(serve())
        self.tasks.append(worker)
        await ready(worker, self.video_ws.ready)
        await self.wait_video_applied()

    async def duplex_audio(self):
        """Distinct signed samples cross the actual WebSocket/RTP workers."""
        while not self.audio_ws.audio.empty():
            self.audio_ws.audio.get_nowait()
        while True:
            try:
                self.peer.audio.recvfrom(8192)
            except BlockingIOError:
                break
        count = self.current.recv_format.audio_format.nominal_frame_samples
        for _ in range(8):
            self.sequence += 1
            payload = struct.pack(f"!{count}h", *([1234] * count))
            packet = rtp.RtpPacket(self.current.recv_format.payload_type, self.sequence,
                self.sequence * count, 0x1234567, payload)
            await self.hass.loop.sock_sendto(self.peer.audio, rtp.build_packet(packet),
                ("127.0.0.1", self.sip_audio.local_port))
            self.audio_ws.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=encode_audio_frame(struct.pack("<480h", *([-2345] * 480)))))
        async with asyncio.timeout(2):
            while True:
                data = decode_audio_frame(await self.audio_ws.audio.get())
                samples = struct.unpack(f"<{len(data)//2}h", data)
                if samples and abs(sum(samples) / len(samples) - 1234) < 20:
                    break
        async with asyncio.timeout(2):
            while True:
                raw, _ = await self.hass.loop.sock_recvfrom(self.peer.audio, 8192)
                packet = rtp.parse_packet(raw)
                samples = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
                if samples and abs(sum(samples) / len(samples) + 2345) < 20:
                    break

    async def jpeg_video(self, *, camera_enabled):
        """Real JPEG crosses both workers; camera OFF retains only reception."""
        from custom_components.voip_stack.core import video_rtp
        from .test_bridge_video_framerate_wire_ha import _jpeg_frame

        jpeg = await _jpeg_frame((8, 8))
        while not self.video_ws.audio.empty():
            self.video_ws.audio.get_nowait()
        while True:
            try:
                self.peer.video.recvfrom(65535)
            except BlockingIOError:
                break
        for _ in range(3):
            self.video_sequence += 1
            for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26,
                    sequence=self.video_sequence, timestamp=self.video_sequence * 9000, ssrc=0x556677):
                await self.hass.loop.sock_sendto(self.peer.video, rtp.build_packet(packet),
                    ("127.0.0.1", self.video.local_rtp_port))
        async with asyncio.timeout(2):
            frame = await self.video_ws.audio.get()
            assert video_rtp.jpeg_dimensions(frame[6:]) == (8, 8)
        self.video_ws.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=struct.pack("!BBI", 1, 1, self.video_sequence * 9000) + jpeg))
        if camera_enabled:
            decoder = video_rtp.JpegDepacketizer()
            async with asyncio.timeout(2):
                while True:
                    packet = rtp.parse_packet(await self.hass.loop.sock_recv(self.peer.video, 65535))
                    picture = decoder.push(packet)
                    if picture is not None:
                        assert video_rtp.jpeg_dimensions(picture.data) == (8, 8)
                        break
        else:
            import pytest
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(self.hass.loop.sock_recv(self.peer.video, 65535), 0.05)


@asynccontextmanager
async def camera_context(hass, monkeypatch, *, outgoing=True, initial_video=True, attach_video=True,
                         initial_video_formats=None, peer_codec=None, initial_camera_enabled=None,
                         peer_video_formats=None, before_completion=None):
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    from custom_components.voip_stack.ha.media.document import create_browser_application_source
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from .browser_document_test_inputs import connect_browser
    from .document_media_test_inputs import connected_document
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, DOMAIN
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult, SipUdpEndpoint

    if peer_video_formats is not None:
        if initial_video_formats is not None:
            raise ValueError("Choose one initial video format parameter")
        initial_video_formats = peer_video_formats
        if peer_codec is None:
            peer_codec = peer_video_formats[0].encoding
    camera_enabled = initial_video if initial_camera_enabled is None else bool(initial_camera_enabled)
    initial_direction = ("sendrecv" if camera_enabled else "recvonly") if initial_video else "inactive"
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        pool_base = probe.getsockname()[1]
    runtime = VoipStackRuntime(transport_config={"rtp_port": pool_base,
        "experimental_sip_video": True, "video_camera_send_enabled": True,
        "video_transcoding_enabled": False}, assist_config={}, trunk_config={},
        endpoints=EndpointRegistry(), phones=None)
    entries = hass.config_entries.async_entries(DOMAIN)
    entry = entries[0] if entries else MockConfigEntry(domain=DOMAIN, data={})
    if not entries:
        entry.add_to_hass(hass)
    entry.runtime_data = runtime
    runtime.endpoints.register(PhoneEndpoint(endpoint_id="phone", name="Phone", kind="browser",
        device_id="phone-device", capabilities=frozenset({"audio", "video", "dtmf"})))
    registry = runtime.sip = CallRegistry(allow_dark_sessions=True)
    compose_call_runtime(hass, runtime)
    document_id, user_id = "camera-intent-owner", "camera-test-user"
    connect_browser(runtime, "phone", document_id=document_id, user_id=user_id)
    documents = AsyncExitStack()
    peer = CameraPeer()
    peer.initial_video = initial_video
    if peer_codec is not None:
        peer.codec = peer_codec
    await hass.loop.create_datagram_endpoint(lambda: peer, local_addr=("127.0.0.1", 0))
    audio, audio_control = bind_media_pair()
    video, video_control = bind_media_pair()
    ports = (audio.getsockname()[1], video.getsockname()[1])
    allocated_ports = ports if initial_video else ports[:1]
    original = runtime.rtp_port_pool.admit(allocated_ports)
    client = server = transport = None
    tasks = []
    media = None
    events = Mock()
    unsub_events = hass.bus.async_listen(CALL_EVENT,
        lambda event: events(event.data) if event.data.get("endpoint_id") == "phone" else None)
    try:
        if outgoing:
            client = SipCallClient(local_ip="127.0.0.1", local_name="Phone", local_sip_port=0,
                local_rtp_port=ports[0], local_video_rtp_port=ports[1] if initial_video else 0,
                supported_formats=[AudioFormat(16000, frame_ms=10)],
                video_formats=(sdp.DEFAULT_VIDEO_FORMATS if initial_video_formats is None
                    else tuple(initial_video_formats)),
                video_direction=initial_direction if initial_video else "recvonly",
                media_reservation=original, video_rtp_socket=video if initial_video else None,
                video_rtcp_socket=video_control if initial_video else None)
            client.audio_rtp_socket, client.audio_rtcp_socket = audio, audio_control
            result = await client.invite(target="peer", remote_host="127.0.0.1",
                remote_sip_port=peer.transport.get_extra_info("sockname")[1], timeout=2)
            assert result == "in_call"
            call_id = client.dialog.call_id
            tasks.append(asyncio.create_task(client.wait_for_dialog_termination()))
        else:
            peer.originated = True
            call_id = "direct-camera-uas"

            async def initial(invite):
                answer = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", ports[0],
                    invite.send_format, invite.recv_format, remote_sdp=invite.remote_sdp,
                    recv_formats=invite.recv_formats, send_formats=invite.send_formats,
                    dtmf_direction=invite.dtmf_direction,
                    video_port=ports[1] if initial_video else 0,
                    video_format=invite.answer_video_format if initial_video else None,
                    video_direction=initial_direction)
                return SipInviteResult(200, "OK", answer_sdp=answer, media_contract=invite)

            from custom_components.voip_stack.ha.media.media_renegotiation import async_prepare_media_update
            async def remote_update(previous, updated, method):
                return await async_prepare_media_update(hass, "127.0.0.1", previous, updated, method)

            server = SipUdpEndpoint(local_ip="127.0.0.1", local_sip_port=0,
                local_rtp_port=ports[0], supported_formats=[AudioFormat(16000, frame_ms=10)],
                enable_video=True, on_invite=initial, on_media_update=remote_update)
            transport, _ = await hass.loop.create_datagram_endpoint(lambda: server, local_addr=("127.0.0.1", 0))
            remote = transport.get_extra_info("sockname")
            body = media_inputs.build_offer_directional("127.0.0.1", "127.0.0.1", peer.audio.getsockname()[1],
                [AudioFormat(16000, frame_ms=10)], [AudioFormat(16000, frame_ms=10)],
                video_port=peer.video.getsockname()[1] if initial_video else 0,
                video_formats=((sdp.DEFAULT_VIDEO_FORMATS[3],) if initial_video_formats is None
                    else tuple(initial_video_formats)), video_direction="sendrecv")
            peer_port = peer.transport.get_extra_info("sockname")[1]
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-camera-initial;rport"),
                ("From", "<sip:peer@127.0.0.1>;tag=camera-peer"), ("To", "<sip:phone@127.0.0.1>"),
                ("Call-ID", call_id), ("CSeq", "1 INVITE"), ("Content-Type", "application/sdp"),
                ("Contact", f"<sip:peer@127.0.0.1:{peer_port}>")]
            peer.transport.sendto(sip.build_request("INVITE", "sip:phone@127.0.0.1", headers, body.encode()), remote)
            async with asyncio.timeout(2):
                while (response := await peer.responses.get()).status_code < 200:
                    pass
            assert response.status_code == 200, response
            peer.initial_response = response
            peer.client_address = remote
            ack = [(name, response.header(name)) for name in ("Via", "From", "To", "Call-ID")]
            peer.transport.sendto(sip.build_request("ACK", "sip:phone@127.0.0.1", [*ack, ("CSeq", "1 ACK")]), remote)
            manager = SipEndpointManager.__new__(SipEndpointManager)
            manager.udp_server = manager.tcp_server = None
            manager._attached_dialog_endpoints = {server}
            _integration_services(hass).adopt("udp_listener", manager)
        session = registry.upsert(call_id, owner='browser_phone', state="in_call", endpoint_id="phone")
        assert registry.claim_endpoint(call_id, "phone", role="source")
        if server is not None:
            # This fixture adopts a dialog after the independent UAC has
            # received and acknowledged its 200. Import that wire fact once.
            assert session.claim_answer(session.token, lambda: response.status_code == 200)
        source = create_browser_application_source(
            hass, session, runtime.endpoints.require("phone"), document_id,
            send_video=camera_enabled, accept_video=True,
        )
        if client is not None:
            sip_calls.attach_sip_client(registry, call_id, call_id, client, role="caller", state="in_call")
            current = client.dialog
        else:
            current = server.active_dialogs[call_id].invite
            media = {"invite": current, "endpoint_id": "phone", "local_rtp_port": ports[0],
                "local_video_rtp_port": ports[1] if initial_video else 0,
                "rtp_reservation": original, "video_rtp_socket": video if initial_video else None,
                "video_rtcp_socket": video_control if initial_video else None,
                "video_direction": initial_direction,
                "camera_send_authorized": camera_enabled, "video_receive_allowed": True}
            registry.attach_media(call_id, media, provisional=True)
        store = runtime.browser_phone_states["phone"]
        store["send_video"] = camera_enabled
        from custom_components.voip_stack.ha.media.media_ports import acquire_audio_leg, acquire_client_audio
        from custom_components.voip_stack.ha.media.media_ports import attach_leg_media
        from custom_components.voip_stack.ha.media.sip_bridge import acquire_leg_video
        if client is not None:
            audio_leg = acquire_client_audio(hass, client, call_id=call_id)
        else:
            registry.observe_leg(call_id, call_id, kind=LegKind.SIP, role="caller", state="in_call", sip_call_id=call_id)
            audio_leg = acquire_audio_leg(hass, current, ports[0], reservation=original,
                rtp_socket=audio, rtcp_socket=audio_control)
            attach_leg_media(hass, call_id, call_id, "audio", audio_leg)
            media["audio_leg"] = audio_leg
            session.legs[call_id].driver.bind_incoming_contract(current)
        if initial_video:
            acquire_leg_video(hass, call_id, call_id)
        original.release()
        sip_driver = session.legs[call_id].driver
        left, right = (source.leg.driver, sip_driver) if outgoing else (sip_driver, source.leg.driver)
        candidate = asyncio.create_task(prepare_participant_connection(session, left, right))
        tasks.append(candidate)
        audio_ws = BrowserBoundary()
        document = await documents.enter_async_context(connected_document(
            SimpleNamespace(hass=hass, runtime=runtime, calls=registry), "phone", document_id,
            call_id=call_id, boundary=audio_ws, command=candidate))
        prepared = await asyncio.wait_for(candidate, 2)
        connection = prepared.commit()
        if before_completion is not None:
            await before_completion(session, connection, peer)
        await prepared.complete()
        assert prepared.receipt.current
        assert document_audio_port(source.leg) is document.media.frame_audio
        assert session.legs[call_id].media.audio is audio_leg
        if connection.video_upgrade.task is not None:
            await asyncio.wait_for(asyncio.shield(connection.video_upgrade.task), 2)
        context = CameraContext(hass=hass, runtime=runtime, registry=registry, session=session,
            client=client, server=server, call_id=call_id, peer=peer, store=store, media=media,
            original_reservation=original, original_sockets=(audio, audio_control, video, video_control),
            sip_audio=audio_leg, document_id=document_id, user_id=user_id, audio_ws=audio_ws, video=None, video_ws=None, tasks=tasks, events=events,
            sequence=100, video_sequence=100)
        if initial_video and attach_video:
            await context.attach_video()
        session.state_changed()
        await hass.async_block_till_done(wait_background_tasks=False)
        events.reset_mock()
        yield context
    finally:
        unsub_events()
        peer.release()
        await documents.aclose()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for active in tuple(registry.sessions.values()):
            await registry.request_termination(active.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        if client is not None:
            await client.close()
        if transport is not None:
            transport.close()
            await server.wait_closed()
        peer.close()
        for sock in (audio, audio_control, video, video_control):
            sock.close()
        original.release()
        assert not runtime.rtp_port_pool.snapshot().used_ports, "The completed camera call leaked an RTP reservation"
