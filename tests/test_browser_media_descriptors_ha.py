"""Two browser video owners resolve and reattach only their own RTP sockets."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import socket
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.pbx.call.session import CleanupStage
from custom_components.voip_stack.ha.media.media_camera_authorization import request_camera_send
from custom_components.voip_stack.ha.media.media_ports import (
    acquire_media_stream, attach_leg_media, reserve_sip_video_media,
)
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_automation_originate_ha import lab as lab
from .test_bridge_video_framerate_wire_ha import _jpeg_frame

pytestmark = pytest.mark.ha


class VideoBrowser:
    def __init__(self):
        self.ready = asyncio.Event()
        self.finish = asyncio.Event()
        self.frames = asyncio.Queue()

    async def send_json(self, _message):
        self.ready.set()

    async def send_bytes(self, data):
        self.frames.put_nowait(data)

    def force_close(self):
        self.finish.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.finish.wait()
        raise StopAsyncIteration


async def test_two_browser_video_descriptors_keep_sockets_identity_and_consent(lab):
    call_id = "two-browser-media"
    call = lab.calls.upsert(call_id, owner='browser_phone', state="in_call",
        endpoint_id="target", source_endpoint_id="source", dest_endpoint_id="target",
        media_client_id="target-document", source_media_client_id="source-document")
    descriptors, peers, workers, browsers = {}, {}, {}, {}
    picture = await _jpeg_frame((160, 120))
    fmt = sdp.RtpVideoFormat(26, encoding="JPEG", direction="sendonly")
    for endpoint in ("source", "target"):
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=endpoint, name=endpoint,
            kind=EndpointKind.BROWSER, device_id=f"device-{endpoint}", availability="available"))
        lab.calls.claim_endpoint(call_id, endpoint, role="source" if endpoint == "source" else "destination")
        lab.calls.observe_leg(call_id, f"browser:{endpoint}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id=endpoint, state="in_call", generation=call.generation)
        assert find_document_participant(call, endpoint) is call.legs[f"browser:{endpoint}"]
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        peers[endpoint] = peer
        reservation, video_socket, control_socket = reserve_sip_video_media(lab.hass, video_only=True)
        stream = acquire_media_stream(lab.hass, video_socket.getsockname()[1],
            reservation=reservation, rtp_socket=video_socket, rtcp_socket=control_socket)
        attach_leg_media(lab.hass, call_id, f"browser:{endpoint}", "video", stream)
        reservation.release()
        invite = SimpleNamespace(video_format=fmt, recv_video_format=fmt,
            remote_video_rtp_host="127.0.0.1", remote_video_rtp_port=peer.getsockname()[1],
            remote_video_rtcp_host="127.0.0.1", remote_video_rtcp_port=peer.getsockname()[1],
            remote_video_rtcp_mux=True, remote_video_payload_types=(26,),
            remote_video_connection_held=False, source_host="127.0.0.1")
        descriptor = dict(endpoint_id=endpoint, media_client_id=f"{endpoint}-document",
            invite=invite, local_video_rtp_port=video_socket.getsockname()[1],
            video_direction="recvonly", camera_send_authorized=False,
            video_stream=stream, video_leg_id=f"browser:{endpoint}",
            video_rtp_socket=video_socket, video_rtcp_socket=control_socket)
        descriptors[endpoint] = descriptor
        if endpoint == "source":
            lab.calls.attach_media(call_id, descriptor)
        else:
            lab.calls.own_resource(call_id, f"softphone_media_endpoint:{endpoint}:{call_id}", descriptor,
                lambda _reason: None,
                stage=CleanupStage.RESERVATION, generation=call.generation)

    async def attach(endpoint):
        current = video_ws_view._active_video_session(lab.hass, endpoint)
        assert current is not None and current.endpoint_id == endpoint
        descriptor = descriptors[endpoint]
        assert current.rtp_socket is descriptor["video_rtp_socket"]
        assert current.local_rtp_port == descriptor["local_video_rtp_port"]
        video_ws_view._bind_video_stream(lab.hass, current)
        assert current.media_stream is descriptor["video_stream"]
        assert current.rtp_socket is descriptor["video_rtp_socket"]
        browser = VideoBrowser()
        worker = asyncio.create_task(video_ws_view._run_video_session(
            lab.hass, browser, current, endpoint_id=endpoint))
        workers[endpoint], browsers[endpoint] = worker, browser
        await asyncio.wait_for(browser.ready.wait(), 2)
        return current

    async def verify_picture(endpoint, sequence):
        for packet in video_rtp.packetize_jpeg(picture, payload_type=26, sequence=sequence,
                timestamp=(sequence + 1) * 9000, ssrc=111 if endpoint == "source" else 222):
            await lab.hass.loop.sock_sendto(peers[endpoint], rtp.build_packet(packet),
                ("127.0.0.1", descriptors[endpoint]["local_video_rtp_port"]))
        frame = await asyncio.wait_for(browsers[endpoint].frames.get(), 2)
        assert video_rtp.jpeg_dimensions(frame[video_ws_view._VIDEO_HEADER.size:]) == (160, 120)

    try:
        assert browser_media_descriptor(lab.calls, call_id, "unrelated") is None
        source, target = await attach("source"), await attach("target")
        assert source.local_rtp_port != target.local_rtp_port
        request_camera_send(lab.hass, call, "target", True).apply()
        assert descriptors["target"]["camera_send_authorized"]
        assert not descriptors["source"]["camera_send_authorized"]
        request_camera_send(lab.hass, call, "target", False).apply()
        for endpoint in ("source", "target"):
            await verify_picture(endpoint, 10)
        for endpoint in ("source", "target"):
            original = descriptors[endpoint]["video_rtp_socket"]
            sender = descriptors[endpoint]["video_rtp_source"]
            opposite = "target" if endpoint == "source" else "source"
            opposite_worker = workers[opposite]
            browsers[endpoint].force_close()
            await asyncio.wait_for(workers[endpoint], 2)
            assert original.fileno() >= 0 and not opposite_worker.done()
            assert not descriptors[endpoint]["video_stream"].lease.released
            replacement = await attach(endpoint)
            assert replacement.rtp_source is sender
            assert replacement.local_rtp_port == original.getsockname()[1]
            assert browser_media_descriptor(lab.calls, call_id, endpoint) is descriptors[endpoint]
            await verify_picture(endpoint, 30)
            await verify_picture(opposite, 50)
        for browser in browsers.values():
            browser.force_close()
        await asyncio.gather(*workers.values())
        await lab.calls.terminate_call_wait(call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup"))
        assert not lab.calls.sessions and not lab.runtime.media.sessions_for("video")
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        for browser in browsers.values():
            browser.force_close()
        for worker in workers.values():
            worker.cancel()
        await asyncio.gather(*workers.values(), return_exceptions=True)
        if call.live:
            await lab.calls.terminate_call_wait(call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        for peer in peers.values():
            peer.close()
