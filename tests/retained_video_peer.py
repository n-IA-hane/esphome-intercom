"""Independent registered UDP peers for retained browser video contracts."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

from .browser_document_test_inputs import connect_browser
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view
from custom_components.voip_stack.ha.services import softphone_originate
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.web.media_ws_session import async_media_websocket_session
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
from .test_owned_video_hold_sequence_ha import BrowserBoundary, HeldEndpointPeer, wait_until
from .test_video_originate_unknown_ha import set_configured_video_policy


def decline_picker_video(picker, monkeypatch):
    """Have the independent audio-only UA reject each offered video m-line on wire."""
    respond = picker.respond
    declined_video = []

    def answer_audio_only(request, address, status, body=b""):
        if status == 200 and body:
            # This independent picker declines each offered video m-line. A
            # 2xx that omits it is malformed and must terminate a re-INVITE,
            # so it cannot witness successful audio-only parking retrieval.
            for line in request.body.splitlines():
                if line.startswith(b"m=video "):
                    fields = line.split()
                    body += b" ".join((fields[0], b"0", *fields[2:])) + b"\r\na=inactive\r\n"
                    declined_video.append(request)
        return respond(request, address, status, body)

    monkeypatch.setattr(picker, "respond", answer_audio_only)
    return declined_video


async def remote_video_offer(state, monkeypatch, *, enabled, sequence, direction="sendrecv"):
    """The registered source authors its own standard in-dialog video reoffer."""
    previous = state.client.dialog if state.role == "UAC" else state.server.invite_for_call(state.call_id)
    peer_dialog = state.client.dialog if state.role == "UAC" else state.native_caller.dialog
    ids = state.client.dialog_ids if state.role == "UAC" else state.native_caller.dialog_ids
    local_uri = peer_dialog.local_uri if state.role == "UAC" else peer_dialog.remote_uri
    remote_uri = peer_dialog.remote_uri if state.role == "UAC" else peer_dialog.local_uri
    local_tag = ids.local_tag if state.role == "UAC" else ids.remote_tag
    remote_tag = ids.remote_tag if state.role == "UAC" else ids.local_tag
    destination = (state.peer.phone.remote if state.role == "UAC" else
        (peer_dialog.remote_host, peer_dialog.remote_sip_port))
    replies = asyncio.Queue()
    native_receive = state.peer.phone.datagram_received

    def receive(raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            replies.put_nowait(message)
        native_receive(raw, address)

    with monkeypatch.context() as patch:
        patch.setattr(state.peer.phone, "datagram_received", receive)
        port = state.peer.phone.transport.get_extra_info("sockname")[1]
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-gateway-{sequence};rport"),
            ("From", f"<{remote_uri}>;tag={remote_tag}"),
            ("To", f"<{local_uri}>;tag={local_tag}"),
            ("Call-ID", previous.call_id), ("CSeq", f"{sequence} INVITE"),
            ("Contact", f"<sip:bedroom@127.0.0.1:{port}>"), ("Content-Type", "application/sdp")]
        video_port = state.peer.video_socket.getsockname()[1] if enabled else 0
        body = (f"v=0\r\no=- 1 {sequence} IN IP4 127.0.0.1\r\ns=Source camera\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {state.peer.phone.rtp_socket.getsockname()[1]} RTP/AVP {state.peer.phone.payload_type}\r\n"
            f"a=rtpmap:{state.peer.phone.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
            f"m=video {video_port} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n"
            f"a={direction if enabled else 'inactive'}\r\n")
        state.peer.phone.transport.sendto(sip.build_request("INVITE", local_uri, headers, body.encode()),
            destination)
        async with asyncio.timeout(2):
            while True:
                reply = await replies.get()
                if reply.header("CSeq") == f"{sequence} INVITE" and reply.status_code >= 200:
                    break
        ack = [(name, value) for name, value in headers if name not in {"CSeq", "Content-Type"}]
        ack.append(("CSeq", f"{sequence} ACK"))
        state.peer.phone.transport.sendto(sip.build_request("ACK", local_uri, ack), destination)
        await wait_until(lambda: (state.client.dialog if state.role == "UAC" else
            state.server.invite_for_call(state.call_id)) is not previous or reply.status_code != 200)
        return reply


class VideoPeer(HeldEndpointPeer):
    def __init__(self, phone, encoding):
        super().__init__(phone)
        self.encoding = encoding
        self.initial_audio_only = False

    def finish(self, request, remote, port, direction, status):
        if status != 200:
            return super().finish(request, remote, port, direction, status)
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000 and fmt.channels == 1)
        video = next(fmt for fmt in sdp.offered_video_formats(request.body) if fmt.encoding == self.encoding)
        payload = video.payload_type
        parameters = sdp.video_fmtp_parameters(video)
        fmtp = (f"a=fmtp:{payload} " + ";".join(f"{key}={value}" if value else key
            for key, value in parameters.items()) + "\r\n") if parameters else ""
        video_port = 0 if self.initial_audio_only and len(self.events) == 1 else self.video_socket.getsockname()[1]
        answer_direction = sdp.local_direction_for_remote(direction) if video_port else "inactive"
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Independent video UA\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {self.phone.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n"
            f"m=video {video_port} RTP/AVP {payload}\r\n"
            f"a=rtpmap:{payload} {self.encoding}/90000\r\n{fmtp}"
            f"a={answer_direction}\r\n")
        self.phone.payload_type = audio.payload_type
        self.phone.respond(request, remote, 200, body.encode())
        self.phone.answered.set()
        self.video_port, self.direction = (port, direction) if video_port else (0, "inactive")


@asynccontextmanager
async def retained_document_call(lab, monkeypatch, user, *, role="UAC", encoding="JPEG",
                                 receive_video=True, send_video=True, expect_video=None):
    """Use actual document READY and permanent SIP ports for retained-call tests."""
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.pbx.bridge.participation import select_participant
    from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
    from custom_components.voip_stack.ha.web.websocket_owner import async_claim_call_media_owner, async_release_media_owner
    from .document_media_test_inputs import connected_document, document_context

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True,
        "parking": {**entry.data["parking"], "enabled": True}})
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    set_configured_video_policy(lab, "bedroom0", True)
    manager = sip_endpoint_manager(lab.hass)
    for listener in manager._dialog_endpoints():
        listener.enable_video = True
    endpoint = PhoneEndpoint(endpoint_id="sequence-browser", name="sequence_browser", username="sequence_browser",
        device_id="sequence-browser-device", kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}))
    lab.runtime.endpoints.register(endpoint)
    entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", "sequence-browser-call",
        config_entry=entry, suggested_object_id="sequence_browser_call")
    lab.runtime.endpoints.update(endpoint.endpoint_id, entity_ids=(entity.entity_id,))
    document_id = "sequence-browser-owner"
    connect_browser(lab.runtime, endpoint.endpoint_id, document_id=document_id, user_id=user.id)
    lab.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id}))
    lab.runtime.directory.replace(lab.roster)
    peer = VideoPeer(lab.phones[0], "JPEG" if encoding == "AUDIO" else encoding)
    peer.initial_audio_only = encoding == "AUDIO"
    monkeypatch.setattr(peer.phone, "answer", peer.answer)
    tasks = []
    caller = command = None
    video_boundary = BrowserBoundary()
    context = document_context(lab.runtime, endpoint.endpoint_id, document_id)
    try:
        async with AsyncExitStack() as stack:
            if role == "UAC":
                call_id = ""
                command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
                    "device_id": endpoint.device_id, "destination": "bedroom0", "media_client_id": document_id,
                    "send_video": send_video, "receive_video": receive_video}, blocking=True, context=context))
            else:
                from .test_automation_originate_ha import PHONE_PASSWORD
                caller = SipCallClient(local_ip="127.0.0.1", local_name="bedroom0", local_uri_user="bedroom0",
                    local_sip_port=peer.phone.transport.get_extra_info("sockname")[1],
                    local_rtp_port=peer.phone.rtp_socket.getsockname()[1], username="bedroom0", password=PHONE_PASSWORD,
                    supported_formats=[AudioFormat(16000, "s16le", 1, 20)],
                    local_video_rtp_port=peer.video_socket.getsockname()[1],
                    video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG") if encoding=="JPEG"
                        else sdp.CONSTRAINED_BASELINE_H264_FORMAT,), video_direction="sendrecv")
                caller.transport = peer.phone.transport
                binding = next(binding for binding in _integration_services(lab.hass).get("registrar").registered_contacts("bedroom0")
                    if binding.source_port == caller.local_sip_port and binding.transport == "UDP")
                assert binding.source_host == "127.0.0.1"
                destination = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
                caller.use_reused_signaling_flow(send=lambda raw: peer.phone.transport.sendto(raw, destination),
                    responses=caller.queue, close=lambda: None,
                    udp_send_to=lambda raw, address: peer.phone.transport.sendto(raw, address), registered_udp_transport=True)
                native_receive = peer.phone.datagram_received
                def receive(raw, address):
                    message = sip.parse_message(raw)
                    if message.is_response:
                        caller.queue.put_nowait((raw, address))
                    elif message.method in {"INFO", "UPDATE"} and not message.body:
                        peer.phone.requests.append(message)
                        peer.phone.respond(message, address, 200)
                    else:
                        native_receive(raw, address)
                monkeypatch.setattr(peer.phone, "datagram_received", receive)
                assert await caller.invite(target=endpoint.username, remote_host="127.0.0.1",
                    remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
                call_id = caller.dialog_ids.call_id
                command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                    "device_id": endpoint.device_id, "call_id": call_id, "media_client_id": document_id,
                    "send_video": send_video, "accept_video": receive_video}, blocking=True, context=context))
            boundary = BrowserBoundary()
            document = await stack.enter_async_context(connected_document(lab, endpoint.endpoint_id,
                document_id, call_id=call_id, command=command, boundary=boundary))
            tasks.append(document.worker)
            await asyncio.wait_for(command, 3)
            call_id = document.media.call_id
            if caller is not None:
                assert await caller.wait_for_final(timeout=3) == "in_call"
                assert caller.signaling_transport == "UDP"
                peer.phone.payload_type = caller.dialog.send_format.payload_type
                peer.direction = caller.dialog.remote_video_direction if hasattr(caller.dialog, "remote_video_direction") else "sendrecv"
            await wait_until(lambda: lab.calls.get_session(call_id).state == "in_call")
            session = lab.calls.get_session(call_id)
            operator = find_document_participant(session, endpoint.endpoint_id)
            retained = select_participant(session, peer_of=operator.leg_id)
            driver = retained.driver
            source = await driver.acquire_source()
            assert source.audio_leg is retained.media.audio
            if role == "UAC":
                client = driver.client
            else:
                class InboundDialog:
                    local_ip = "127.0.0.1"
                    @property
                    def dialog(self):
                        invite = manager.invite_for_call(call_id)
                        if invite is None:
                            return None
                        local = sdp.parse_video_sdp(manager.local_sdp_for_call(call_id))
                        values = {field.name: getattr(invite, field.name) for field in fields(invite)}
                        values.update(local_rtp_port=source.audio_leg.local_port,
                            local_video_rtp_port=int(local["media_port"]) if local else 0,
                            local_video_direction=local["direction"] if local else "inactive")
                        return SimpleNamespace(**values)
                client = InboundDialog()
            audio = document.media
            if expect_video is False or encoding == "AUDIO":
                assert client.dialog.video_format is None
                video = None
            else:
                await wait_until(lambda: video_ws_view._active_video_session(lab.hass, endpoint.endpoint_id,
                    document_id=document_id, call_id=call_id) is not None)
                video = video_ws_view._active_video_session(lab.hass, endpoint.endpoint_id,
                    document_id=document_id, call_id=call_id)
                owner = MediaWebSocketOwner(websocket=video_boundary, client_id=document_id, user_id=user.id)
                owner_map, owner_lock, owner_key = await async_claim_call_media_owner(lab.runtime.media,
                    lab.calls, call_id, endpoint.endpoint_id, owner, channel="video", timeout=2)
                async def run_video():
                    try:
                        await video_ws_view._run_frame_video_session(lab.hass, video_boundary, video, document_owner=owner)
                    finally:
                        await async_release_media_owner(owner_map, owner_lock, owner_key, owner)
                worker = asyncio.create_task(run_video())
                tasks.append(worker)
                await asyncio.wait_for(video_boundary.ready.wait(), 2)
                assert video.port is document_video_port(operator)
            yield SimpleNamespace(lab=lab, endpoint=endpoint, client=client, peer=peer,
                driver=driver, source=source, source_leg=retained, server=manager,
                audio=audio, boundary=boundary, video=video, video_boundary=video_boundary,
                call_id=call_id, document_id=document_id, document=document, context=context,
                tasks=tasks, media_sequence=100, encoding=encoding, role=role, native_caller=caller,
                audio_socket=source.audio_leg.stream.rtp_socket)
    finally:
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        video_boundary.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if command is not None and not command.done():
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)
        if caller is not None:
            caller.transport = None
            await caller.close()
        peer.video_socket.close()
        peer.video_rtcp_socket.close()
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.media.owners_for("audio") and not lab.runtime.media.owners_for("video")
        assert not lab.runtime.media.sessions_for("audio") and not lab.runtime.media.sessions_for("video")


@pytest.fixture
async def retained_source_call(lab, monkeypatch, request, hass_admin_user):
    role, encoding = request.param
    async with retained_document_call(lab, monkeypatch, hass_admin_user, role=role, encoding=encoding) as state:
        yield state
