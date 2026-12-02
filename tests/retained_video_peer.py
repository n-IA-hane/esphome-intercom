"""Independent registered UDP peers for retained browser video contracts."""

import asyncio
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack import audio_ws_view, video_ws_view, softphone_originate
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.media_ws_session import async_media_websocket_session
from custom_components.voip_stack.owned_sip_source import OwnedSipSource
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.sip_client import SipCallClient
from custom_components.voip_stack.store import config_entry
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
from .test_owned_video_hold_sequence_ha import BrowserBoundary, HeldEndpointPeer, wait_until
from .test_video_originate_unknown_ha import set_configured_video_policy


async def remote_video_offer(state, monkeypatch, *, enabled, sequence, direction="sendrecv"):
    """The registered source authors its own standard in-dialog video reoffer."""
    previous = state.client.dialog if state.role == "UAC" else state.owned.server.invite_for_call(state.call_id)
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
            state.owned.server.invite_for_call(state.call_id)) is not previous or reply.status_code != 200)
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


@pytest.fixture
async def retained_source_call(lab, monkeypatch, request):
    role, encoding = request.param
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    set_configured_video_policy(lab, "bedroom0", True)
    for endpoint in lab.calls.component("udp_listener")._dialog_endpoints():
        endpoint.enable_video = True
    endpoint = PhoneEndpoint(endpoint_id="sequence-browser", name="sequence_browser", username="sequence_browser",
        device_id="sequence-browser-device", kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}))
    lab.runtime.endpoints.register(endpoint)
    lab.runtime.softphone_presence[endpoint.endpoint_id] = 1
    lab.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id}))
    lab.runtime.directory.replace(lab.roster)
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
    peer = VideoPeer(lab.phones[0], "JPEG" if encoding == "AUDIO" else encoding)
    peer.initial_audio_only = encoding == "AUDIO"
    monkeypatch.setattr(peer.phone, "answer", peer.answer)
    tasks = []
    caller = None
    try:
        if role == "UAC":
            await lab.hass.services.async_call("voip_stack", "call", {"device_id": endpoint.device_id,
                "destination": "bedroom0", "media_client_id": "sequence-browser-owner",
                "send_video": True, "receive_video": True}, blocking=True)
            await wait_until(lambda: lab.runtime.endpoints.require(endpoint.endpoint_id).active_call_id)
            call_id = lab.runtime.endpoints.require(endpoint.endpoint_id).active_call_id
            client = lab.calls.sip_client_for(call_id)
            await wait_until(lambda: client.dialog is not None)
        else:
            from .test_automation_originate_ha import PHONE_PASSWORD
            caller = SipCallClient(local_ip="127.0.0.1", local_name="bedroom0", local_uri_user="bedroom0",
                local_sip_port=peer.phone.transport.get_extra_info("sockname")[1],
                local_rtp_port=peer.phone.rtp_socket.getsockname()[1],
                username="bedroom0", password=PHONE_PASSWORD,
                supported_formats=[AudioFormat(16000, "s16le", 1, 20)],
                local_video_rtp_port=peer.video_socket.getsockname()[1],
                video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG") if encoding == "JPEG"
                    else sdp.CONSTRAINED_BASELINE_H264_FORMAT,), video_direction="sendrecv")
            caller.transport = peer.phone.transport
            binding = next(binding for binding in lab.calls.component("registrar").registered_contacts("bedroom0")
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
            await lab.hass.services.async_call("voip_stack", "answer", {"device_id": endpoint.device_id,
                "call_id": call_id, "media_client_id": "sequence-browser-owner",
                "send_video": True, "accept_video": True}, blocking=True)
            assert await caller.wait_for_final(timeout=3) == "in_call"
            assert caller.signaling_transport == "UDP"
            peer.phone.payload_type = caller.dialog.send_format.payload_type
            peer.direction = caller.dialog.remote_video_direction if hasattr(caller.dialog, "remote_video_direction") else "sendrecv"
            from custom_components.voip_stack.runtime_data import sip_endpoint_manager
            manager = sip_endpoint_manager(lab.hass)
            initial = lab.calls.resource_for(call_id, "softphone_media")
            source_audio_port = initial["local_rtp_port"]

            class InboundDialog:
                local_ip = "127.0.0.1"

                @property
                def dialog(self):
                    invite = manager.invite_for_call(call_id)
                    if invite is None:
                        return None
                    local = sdp.parse_video_sdp(manager.local_sdp_for_call(call_id))
                    values = {field.name: getattr(invite, field.name) for field in fields(invite)}
                    values.update(local_rtp_port=source_audio_port,
                        local_video_rtp_port=int(local["media_port"]) if local else 0,
                        local_video_direction=local["direction"] if local else "inactive")
                    return SimpleNamespace(**values)

            client = InboundDialog()
        await wait_until(lambda: lab.calls.get_session(call_id).state == "in_call")
        audio = audio_ws_view._active_softphone_media_session(lab.hass, endpoint.endpoint_id)
        if role == "UAC":
            client.audio_rtp_socket = None
        boundary = BrowserBoundary()
        tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, boundary, audio,
            endpoint_id=endpoint.endpoint_id)))
        await asyncio.wait_for(boundary.ready.wait(), 2)
        await wait_until(lambda: audio.audio_leg.stream.rtp_transport is not None)
        video = video_ws_view._active_video_session(lab.hass, endpoint.endpoint_id)
        video_boundary = BrowserBoundary()

        async def run_video():
            owner = MediaWebSocketOwner(websocket=video_boundary, client_id="sequence-browser-owner")
            async with async_media_websocket_session(lab.runtime.media, lab.calls, call_id,
                    endpoint.endpoint_id, owner, channel="video", timeout=2, shutdown_event=None,
                    pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
                await video_ws_view._run_video_session(lab.hass, video_boundary, video, endpoint_id=endpoint.endpoint_id)

        if encoding == "AUDIO":
            assert video is None and client.dialog.video_format is None
        else:
            assert video is not None and video.video_format.encoding == encoding
            video_ws_view._bind_video_stream(lab.hass, video)
            tasks.append(asyncio.create_task(run_video()))
            await asyncio.wait_for(video_boundary.ready.wait(), 2)
        owned = OwnedSipSource.capture(lab.hass, lab.calls.get_session(call_id), endpoint.endpoint_id)
        yield SimpleNamespace(lab=lab, endpoint=endpoint, client=client, peer=peer, owned=owned,
            audio=audio, boundary=boundary, video_boundary=video_boundary, call_id=call_id,
            tasks=tasks, media_sequence=100, encoding=encoding, role=role, native_caller=caller)
    finally:
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, TerminationIntent.from_external("test_cleanup"))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if caller is not None:
            caller.transport = None
            await caller.close()
        peer.video_socket.close()
        peer.video_rtcp_socket.close()
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool["used"]
        assert not lab.runtime.media.owners_for("audio") and not lab.runtime.media.owners_for("video")
        assert not lab.runtime.media.sessions_for("audio") and not lab.runtime.media.sessions_for("video")
