"""Real document admission and READY, with only the socket boundary simulated."""

import asyncio
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.web.websocket_owner import (
    MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
)
from .browser_document_test_inputs import connect_browser
from .document_media_test_inputs import connected_document, document_context


class DocumentBoundary:
    def __init__(self):
        self.messages, self.frames = asyncio.Queue(), asyncio.Queue()
        self.contracts = []
        self.closed = False

    def force_close(self):
        if not self.closed:
            self.closed = True
            self.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE))

    async def close(self, **_kwargs):
        self.force_close()

    def send_ready(self):
        self.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT,
            data='{"type":"audio_ready"}'))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        return await self.messages.get()

    async def send_json(self, value):
        self.contracts.append(value)

    async def send_bytes(self, value):
        self.frames.put_nowait(value)


async def until(predicate, *, command=None, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            if command is not None and command.done():
                await command
            await asyncio.sleep(.005)


async def register_documents(lab, phones, user, document_ids):
    """Use actual HA entities, user identity and account presence for commands."""
    entry = config_entry(lab.hass)
    entities = er.async_get(lab.hass)
    # The fixture that owns this runtime closes its contacts before stopping
    # SIP. A late HA-stop listener would publish through a retired registry.
    bind_entry_documents(lab.hass, lab.runtime)
    for phone, document_id in zip(phones, document_ids, strict=True):
        if lab.runtime.endpoints.get(phone.endpoint_id) is None:
            lab.runtime.endpoints.register(phone)
        ids = list(lab.runtime.endpoints.require(phone.endpoint_id).entity_ids)
        for domain, suffix in (("event", ""), ("switch", "_camera")):
            entity = entities.async_get_or_create(domain, "voip_stack", phone.endpoint_id + suffix,
                config_entry=entry, suggested_object_id=(phone.username or phone.name) + suffix)
            if entity.entity_id not in ids:
                ids.append(entity.entity_id)
        lab.runtime.endpoints.update(phone.endpoint_id, entity_ids=tuple(ids))
        connect_browser(lab.runtime, phone.endpoint_id, document_id=document_id, user_id=user.id)
    directory = await async_refresh_directory(lab.hass)
    lab.roster[:] = directory
    lab.runtime.directory.replace(directory)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(directory)})
    return Context(user_id=user.id)


async def ready_audio(lab, endpoint_id, document_id, tasks, *, call_id="", command=None,
                      boundary=None, ready=True):
    boundary = boundary if boundary is not None else DocumentBoundary()
    admitted = asyncio.get_running_loop().create_future()

    async def serve():
        try:
            async with connected_document(lab, endpoint_id, document_id, call_id=call_id,
                    command=command, boundary=boundary, ready=ready) as document:
                admitted.set_result(document)
                await document.worker
        except asyncio.CancelledError:
            if not admitted.done():
                admitted.cancel()
            raise
        except BaseException as error:
            if not admitted.done():
                admitted.set_exception(error)
            raise

    task = asyncio.create_task(serve())
    tasks.append(task)
    try:
        document = await asyncio.wait_for(asyncio.shield(admitted), 3)
        await until(lambda: boundary.contracts, command=task)
        return document
    except BaseException as failure:
        if not admitted.done():
            admitted.cancel()
        task.cancel()
        outcome, = await asyncio.gather(task, return_exceptions=True)
        if admitted.done() and not admitted.cancelled():
            admitted.exception()
        if (isinstance(outcome, BaseException)
                and not isinstance(outcome, asyncio.CancelledError)
                and outcome is not failure):
            raise outcome from failure
        raise


async def begin_call(lab, caller, destination, document_id, context, tasks, *,
                     send_video=False, receive_video=True, boundary=None, **choice):
    command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
        "device_id": caller.device_id, "destination": destination, "media_client_id": document_id,
        "send_video": send_video, "receive_video": receive_video, **choice}, blocking=True, context=context))
    tasks.append(command)
    audio = await ready_audio(lab, caller.endpoint_id, document_id, tasks,
        command=command, boundary=boundary)
    session = lab.calls.get_session(audio.media.call_id)
    assert session is not None
    return session, audio, command


async def answer_call(lab, session, callee, document_id, context, tasks, *,
                      send_video=False, accept_video=True, boundary=None):
    command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
        "device_id": callee.device_id, "call_id": session.call_id, "media_client_id": document_id,
        "send_video": send_video, "accept_video": accept_video}, blocking=True, context=context))
    tasks.append(command)
    audio = await ready_audio(lab, callee.endpoint_id, document_id, tasks,
        call_id=session.call_id, command=command, boundary=boundary)
    await command
    await until(lambda: session.state == "in_call")
    return audio


async def connect_pair(lab, phones, document_ids, context, tasks, *, caller_send=False,
                       caller_receive=True, callee_send=False, callee_accept=True):
    session, caller_audio, command = await begin_call(lab, phones[0], phones[1].name,
        document_ids[0], context, tasks, send_video=caller_send, receive_video=caller_receive)
    await until(lambda: lab.runtime.browser_phone_states.get(phones[1].endpoint_id, {}).get("state") == "ringing",
        command=command)
    callee_audio = await answer_call(lab, session, phones[1], document_ids[1], context, tasks,
        send_video=callee_send, accept_video=callee_accept)
    await command
    return session, {phones[0].endpoint_id: caller_audio, phones[1].endpoint_id: callee_audio}


async def exchange_pcm(source, destination, level):
    """Feed the negotiated capture clock and assert an exact rendered PCM quantum."""
    capture = parse_audio_format_token(source.contracts[-1]["tx_format"])
    playback = parse_audio_format_token(destination.contracts[-1]["rx_format"])
    pcm = struct.pack("<h", level) * (capture.nominal_frame_bytes // 2)
    expected = struct.pack("<h", level) * (playback.nominal_frame_bytes // 2)
    while not destination.frames.empty():
        destination.frames.get_nowait()

    async def send():
        while True:
            source.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(pcm)))
            await asyncio.sleep(capture.frame_ms / 1000)

    task = asyncio.create_task(send())
    try:
        async with asyncio.timeout(2):
            while True:
                delivered = audio_ws.decode_audio_frame(await destination.frames.get())
                if delivered == expected:
                    return delivered
    finally:
        task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result


async def exchange_sip_pcm(lab, document, client, peer, *, level=7000, peer_level=5000):
    """Probe a PBX UAC against the laboratory Phone's existing UDP reader."""
    await _exchange_peer_pcm(lab, document, peer,
        client.dialog.recv_format, client.dialog.send_format,
        (client.local_ip, client.local_rtp_port), level=level, peer_level=peer_level)


async def exchange_incoming_sip_pcm(lab, document, client, peer, *, level=7000, peer_level=5000):
    """Probe an independent incoming UA through its explicitly owned reader."""
    await _exchange_peer_pcm(lab, document, peer,
        client.dialog.send_format, client.dialog.recv_format,
        (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port),
        level=level, peer_level=peer_level,
        receive_formats=client.dialog.recv_formats)


async def _exchange_peer_pcm(lab, document, peer, send_format, receive_format, target, *,
                             level, peer_level, receive_formats=()):
    """Clock the selected peer's negotiated PCM without creating a UDP reader."""
    from custom_components.voip_stack.core import rtp

    # Validate both directions before spawning either sender. A malformed
    # fixture must not leave a background microphone running after setup fails.
    peer_audio, peer_socket = peer.audio, peer.rtp_socket
    assert isinstance(peer_audio, asyncio.Queue) and peer_socket.fileno() >= 0
    assert send_format.encoding == receive_format.encoding == "L16"
    accepted_receive = {item.payload_type: item for item in receive_formats}
    accepted_receive.setdefault(receive_format.payload_type, receive_format)
    assert target[0] and 0 < target[1] < 65536
    capture = parse_audio_format_token(document.contracts[-1]["tx_format"])
    pcm = struct.pack("<h", level) * (capture.nominal_frame_bytes // 2)
    format = send_format.audio_format
    payload = struct.pack(">h", peer_level) * (format.nominal_frame_bytes // 2)
    while not peer_audio.empty():
        peer_audio.get_nowait()

    async def send_document():
        while True:
            document.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(pcm)))
            await asyncio.sleep(capture.frame_ms / 1000)

    task = asyncio.create_task(send_document())
    received_levels = []
    try:
        async with asyncio.timeout(3):
            while True:
                # The laboratory already owns one UDP reader per peer. A
                # second sock_recv would steal its event-loop read callback.
                raw, _received_at = await peer_audio.get()
                packet = rtp.parse_packet(raw)
                if not receive_formats and packet.payload_type != receive_format.payload_type:
                    continue
                received_format = accepted_receive.get(packet.payload_type)
                assert received_format is not None, (
                    "Unnegotiated RTP payload", packet.payload_type)
                assert received_format.encoding == "L16"
                samples = struct.unpack(">" + "h" * (len(packet.payload) // 2), packet.payload)
                if samples and len(received_levels) < 8:
                    received_levels.append((
                        packet.payload_type, len(samples), min(samples), max(samples)))
                # The native capture clock may be resampled (48 kHz to the
                # peer's 16 kHz here); signed PCM rounding is at most 2 LSB.
                if samples and max(abs(sample - level) for sample in samples) <= 2:
                    break
    except TimeoutError:
        raise AssertionError(("No exact document PCM at SIP", document.closed,
            document.contracts[-1], received_levels)) from None
    finally:
        task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result
    while not document.frames.empty():
        document.frames.get_nowait()

    async def send_peer():
        sequence = 1
        while True:
            packet = rtp.RtpPacket(payload_type=send_format.payload_type,
                sequence=sequence, timestamp=sequence * format.nominal_frame_samples,
                ssrc=87312, marker=False, payload=payload)
            await lab.hass.loop.sock_sendto(peer_socket, rtp.build_packet(packet), target)
            sequence += 1
            await asyncio.sleep(format.frame_ms / 1000)

    task = asyncio.create_task(send_peer())
    try:
        async with asyncio.timeout(3):
            while True:
                data = audio_ws.decode_audio_frame(await document.frames.get())
                samples = struct.unpack("<" + "h" * (len(data) // 2), data)
                if samples and max(abs(sample - peer_level) for sample in samples) <= 2:
                    break
    finally:
        task.cancel()
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result


async def connect_video(lab, session, endpoint_id, document_id, tasks, *, boundary=None):
    boundary = boundary if boundary is not None else DocumentBoundary()
    await until(lambda: video_ws_view._active_video_session(lab.hass, endpoint_id,
        document_id=document_id, call_id=session.call_id) is not None)
    media = video_ws_view._active_video_session(lab.hass, endpoint_id,
        document_id=document_id, call_id=session.call_id)
    context = document_context(lab.runtime, endpoint_id, document_id)
    owner = MediaWebSocketOwner(websocket=boundary, client_id=document_id, user_id=context.user_id)
    owner_map, owner_lock, owner_key = await async_claim_call_media_owner(lab.runtime.media,
        lab.calls, session.call_id, endpoint_id, owner, channel="video", timeout=2)

    async def serve():
        try:
            await video_ws_view._run_frame_video_session(lab.hass, boundary, media,
                document_owner=owner)
        finally:
            await async_release_media_owner(owner_map, owner_lock, owner_key, owner)

    task = asyncio.create_task(serve())
    tasks.append(task)
    await until(lambda: boundary.contracts, command=task)
    return media, boundary


async def drain_tasks(tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
