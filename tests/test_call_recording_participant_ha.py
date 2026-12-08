"""A registered SIP participant records its call through the other HA owner."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import math
import socket
import struct
from types import SimpleNamespace
import wave

import numpy as np
import pytest
from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError

from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_browser_logical_availability_ha import logical_browser as logical_browser
from .test_retained_browser_video_handoff_ha import attach_recipient_audio

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 30}], indirect=True)
@pytest.mark.parametrize("attach_first", [False, True])
async def test_registered_caller_records_ha_owned_call_before_and_after_media(
    registered_phones, logical_browser, tmp_path, attach_first, hass_admin_user,
):
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from .native_document_test_inputs import register_documents

    runtime = logical_browser
    directory = tmp_path / "media"
    directory.mkdir()
    runtime.hass.config.media_dirs = {"local": str(directory)}
    runtime.runtime.endpoints.update("transfer_a", device_id="caller-phone")
    endpoint = runtime.runtime.endpoints.require("casa")
    document_id = "test-media-owner"
    context = await register_documents(runtime, (endpoint,), hass_admin_user, (document_id,))
    contact, = runtime.runtime.browser_documents.documents_for(endpoint.endpoint_id)
    assert contact.document_id == document_id and contact.user_id == hass_admin_user.id
    assert runtime.runtime.endpoints.require(endpoint.endpoint_id).availability.value == "available"

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    await asyncio.to_thread(registered_phones[0].command,
        f'/dial sip:221@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
    await wait_for(lambda: runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id)
    call_id = runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
    session = runtime.calls.get_session(runtime.calls.resolve_session_id(call_id))
    state = SimpleNamespace(lab=runtime, call_id=call_id, tasks=[])
    answer = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "answer",
        {"device_id": endpoint.device_id, "call_id": call_id, "media_client_id": document_id},
        blocking=True, context=context))
    state.tasks.append(answer)
    # The real answer first requires READY. After that handshake this Call
    # remains established even with no open surface, as on a page reload.
    prepared, boundary = await attach_recipient_audio(state, endpoint, client_id=document_id, command=answer)
    await asyncio.wait_for(answer, 3)
    await asyncio.to_thread(registered_phones[0].wait_for, "Call established", 3)
    frame = prepared.frame_audio
    assert prepared.call_token == session.token and frame.document.current
    boundary.force_close()
    await asyncio.wait_for(state.tasks[-1], 2)
    assert frame.document is None and session.live
    connection = runtime.calls.resource_for(call_id, "relay")
    audio_leg = connection.left_media
    assert connection.right_media is frame and connection.connected
    identity = (audio_leg, audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket,
        audio_leg.stream.lease, audio_leg.receiver, audio_leg.encoder, audio_leg.sender)
    selector = {"device_id": "caller-phone", "call_id": call_id, "expected_generation": session.generation}
    browser = worker = None

    async def attach():
        nonlocal browser
        media, browser = await attach_recipient_audio(state, endpoint, client_id=document_id)
        assert media.call_token == session.token and media.frame_audio is frame
        return state.tasks[-1]

    try:
        if attach_first:
            worker = await attach()
        response = await runtime.hass.services.async_call("voip_stack", "start_recording",
            {**selector, "max_seconds": 30}, blocking=True, return_response=True)
        if not attach_first:
            worker = await attach()
        recording = runtime.calls.resource_for(call_id, "recording")
        assert recording.endpoint.endpoint_id == "transfer_a" and recording.detach is not None
        detach = recording.detach
        # Wrong Call, stale generation, and unrelated account must all reject
        # recording commands without changing the already registered tap.
        for data in (dict(selector, call_id="unrelated-call"),
                     dict(selector, expected_generation=session.generation + 1),
                     dict(selector, device_id="transfer_c")):
            with pytest.raises(ServiceValidationError):
                await runtime.hass.services.async_call("voip_stack", "start_recording",
                    data, blocking=True, return_response=True)
        for _ in range(2):
            with pytest.raises(ServiceValidationError, match="already being recorded"):
                await runtime.hass.services.async_call("voip_stack", "start_recording",
                    selector, blocking=True, return_response=True)
        assert recording.detach is detach and runtime.calls.resource_for(call_id, "recording") is recording
        assert runtime.calls.resource_for(call_id, "relay") is connection and frame.document.current
        fmt = parse_audio_format_token(browser.json[0]["tx_format"])
        for index in range(round(800 / fmt.frame_ms)):
            frame = struct.pack(f"<{fmt.nominal_frame_samples}h", *(
                int(5000 * math.sin(2 * math.pi * 650 *
                    (i + index * fmt.nominal_frame_samples) / fmt.sample_rate))
                for i in range(fmt.nominal_frame_samples)))
            await browser.messages.put(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(frame)))
            await asyncio.sleep(fmt.frame_ms / 1000)
        stopped = await runtime.hass.services.async_call("voip_stack", "stop_recording",
            selector, blocking=True, return_response=True)
        assert "file_path" in stopped, "Accepted SIP-member recording captured no PCM"
        result = await runtime.hass.services.async_call("voip_stack", "get_recording",
            {"device_id": "caller-phone", "recording_id": response["recording_id"]},
            blocking=True, return_response=True)
        assert recording.detach is None and runtime.calls.resource_for(call_id, "recording") is None
        assert await runtime.hass.services.async_call("voip_stack", "stop_recording",
            selector, blocking=True, return_response=True) == {"call_id": call_id, "status": "not_recording"}
        with wave.open(result["file_path"], "rb") as wav:
            rate = wav.getframerate()
            pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(float)
        spectrum = np.abs(np.fft.rfft(pcm * np.hanning(len(pcm))))
        frequencies = np.fft.rfftfreq(len(pcm), 1 / rate)
        for tone in (450, 650):
            assert spectrum[np.abs(frequencies - tone) < 5].max() > 100_000
        with pytest.raises(ServiceValidationError):
            await runtime.hass.services.async_call("voip_stack", "get_recording",
                {"device_id": endpoint.device_id, "recording_id": response["recording_id"]},
                blocking=True, return_response=True)
        assert session.live
        assert (connection.left_media, audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket,
            audio_leg.stream.lease, audio_leg.receiver, audio_leg.encoder, audio_leg.sender) == identity
        assert not audio_leg.closed and not audio_leg.stream.lease.released
        await asyncio.to_thread(registered_phones[0].hangup)
        await asyncio.wait_for(worker, 2)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.calls.sessions and not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session.live:
            await runtime.hass.services.async_call("voip_stack", "hangup",
                {"device_id": endpoint.device_id}, blocking=True)
        for task in state.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*state.tasks, return_exceptions=True)
        runtime.runtime.browser_documents.withdraw(contact)


async def test_browser_descriptor_retains_generation_across_prepare_await(lab, monkeypatch, hass_admin_user):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.core.sdp import RtpPcmFormat
    from custom_components.voip_stack.ha.media.document import create_browser_application_source
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
    from .native_document_test_inputs import DocumentBoundary
    from .native_pcm_peer_test_inputs import connected_pcm_peer

    class RejectedSocket(DocumentBoundary):
        async def close(self, *, code, message):
            self.rejected = (code, message)
            self.force_close()

    fmt = RtpPcmFormat(96, "L16", 48000, 1, 10)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        async with connected_pcm_peer(lab, hass_admin_user, peer,
                call_id="reused-recording-id", send=fmt, receive=fmt) as graph:
            media, previous = graph.document.media, graph.session
            old_audio = graph.sip.audio
            rtp_socket, rtcp_socket = old_audio.stream.rtp_socket, old_audio.stream.rtcp_socket
            assert media.call_token == previous.token and graph.receipt.current
        assert not graph.receipt.current and old_audio.closed
        assert rtp_socket.fileno() == rtcp_socket.fileno() == -1

    endpoint = lab.runtime.endpoints.require(graph.source.endpoint_id)
    replacement = lab.calls.upsert(previous.call_id, state="connecting",
        owner='browser_phone', source_endpoint_id=endpoint.endpoint_id)
    try:
        assert lab.calls.claim_endpoint(replacement.call_id, endpoint.endpoint_id, role="source")
        current = create_browser_application_source(lab.hass, replacement, endpoint, media.document_id)
        assert replacement.token != media.call_token and current.audio_leg is not media.frame_audio
        open_audio = AsyncMock(side_effect=AssertionError("Stale descriptor opened RTP"))
        with monkeypatch.context() as stage:
            stage.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", open_audio)
            boundary = RejectedSocket()
            owner = MediaWebSocketOwner(websocket=boundary, client_id=media.document_id, user_id=hass_admin_user.id)
            await audio_ws_view._run_audio_session(lab.hass, boundary, media,
                endpoint_id=endpoint.endpoint_id, document_owner=owner)
            assert boundary.rejected == (1011, b"Browser audio participation unavailable")
            assert media.call_token == previous.token and current.audio_leg.document is None
        open_audio.assert_not_called()
        assert not lab.runtime.media.sessions_for("audio") and not lab.runtime.media.owners_for("audio")
    finally:
        await lab.calls.terminate_call_wait(replacement.call_id,
            intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup"))
