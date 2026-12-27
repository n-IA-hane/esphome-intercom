"""Conversation capture taps real SIP audio without owning or ending the call."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import math
from pathlib import Path
import wave

import numpy as np
import pytest
from homeassistant.exceptions import ServiceValidationError


from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('ending', ['stop', 'remote', 'limit', 'disk_failure'])
async def test_sip_conversation_recording_keeps_audio_and_owns_one_file(
    registered_phones, trunks, tmp_path, monkeypatch, ending,
):
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    runtime = trunks
    media = tmp_path / 'media'
    media.mkdir()
    runtime.hass.config.media_dirs = {'local': str(media)}
    runtime.runtime.endpoints.update('transfer_a', device_id='caller-phone')
    runtime.runtime.endpoints.update('transfer_b', device_id='callee-phone')
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(0.01)
    events = asyncio.Queue()
    async def finished(event):
        await events.put(event.data)
    remove = runtime.hass.bus.async_listen('voip_stack.recording_finished', finished)
    await asyncio.to_thread(registered_phones[0].dial, 'transfer_b')
    await wait_for(lambda: any(s.state == 'in_call' for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    relay = runtime.calls.resource_for(session.call_id, 'relay')
    await wait_for(lambda: relay.left_rx_packets > 5 and relay.right_rx_packets > 5)
    previous_route = (relay.left_to_right_passthrough, relay.right_to_left_passthrough)
    first, second = await asyncio.gather(*(
        runtime.hass.services.async_call('voip_stack', 'start_recording',
            {'device_id': 'caller-phone', 'max_seconds': 1 if ending == 'limit' else 30},
            blocking=True, return_response=True) for _ in range(2)
    ), return_exceptions=True)
    successful = [item for item in (first, second) if isinstance(item, dict)]
    assert len(successful) == 1
    assert any(isinstance(item, ServiceValidationError) for item in (first, second))
    response = successful[0]
    recording = runtime.calls.resource_for(session.call_id, 'recording')
    archive = await get_archive(runtime.hass)
    assert len(archive._active) == 1 and archive.counts('transfer_a') == (0, 0)
    assert (relay.left_to_right_passthrough, relay.right_to_left_passthrough) == previous_route
    with pytest.raises(ServiceValidationError, match='no active recording'):
        await runtime.hass.services.async_call('voip_stack', 'stop_recording',
            {'device_id': 'callee-phone'}, blocking=True)
    if ending == 'disk_failure':
        def broken_write(_frames):
            raise OSError('injected disk failure')
        monkeypatch.setattr(recording.writer.disk, 'write', broken_write)
        result = await asyncio.wait_for(events.get(), 5)
        assert result['error'] == 'storage_error'
        assert session.live
        before = relay.left_tx_packets
        await wait_for(lambda: relay.left_tx_packets > before + 20)
        # Failure affects only this writer. A clean retry uses the same call.
        response = await runtime.hass.services.async_call('voip_stack', 'start_recording',
            {'device_id': 'caller-phone'}, blocking=True, return_response=True)
        recording = runtime.calls.resource_for(session.call_id, 'recording')
    before = relay.left_rx_packets
    await wait_for(lambda: relay.left_rx_packets > before + 25 and relay.right_rx_packets > 25)
    if ending == 'remote':
        await asyncio.to_thread(registered_phones[1].hangup)
    elif ending != 'limit':
        stopped = await runtime.hass.services.async_call('voip_stack', 'stop_recording',
            {'device_id': 'caller-phone'}, blocking=True, return_response=True)
        assert stopped['recording_id'] == response['recording_id']
        assert Path(stopped['file_path']).is_file()
    await asyncio.wait_for(asyncio.shield(recording.task), 5)
    event = await asyncio.wait_for(events.get(), 5)
    assert event['recording_id'] == response['recording_id'] and not event['error']
    if ending == 'remote':
        await wait_for(lambda: not runtime.calls.sessions)
    assert runtime.calls.resource_for(session.call_id, 'recording') is None
    with wave.open(event['file_path'], 'rb') as wav:
        rate = wav.getframerate()
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype(float)
    spectrum = np.abs(np.fft.rfft(pcm * np.hanning(len(pcm))))
    frequencies = np.fft.rfftfreq(len(pcm), 1 / rate)
    for tone in (450, 550):
        assert spectrum[np.abs(frequencies - tone) < 5].max() > 100_000
    assert len(archive.message(response['recording_id'], 'transfer_a')['segments']) == 1
    assert archive.counts('transfer_a') == (0, 0)
    result = await runtime.hass.services.async_call('voip_stack', 'get_recording',
        {'device_id': 'caller-phone', 'recording_id': response['recording_id']}, blocking=True, return_response=True)
    assert result['file_path'] == event['file_path']
    with pytest.raises(ServiceValidationError):
        await runtime.hass.services.async_call('voip_stack', 'get_recording',
            {'device_id': 'callee-phone', 'recording_id': response['recording_id']}, blocking=True, return_response=True)
    if ending != 'remote':
        assert session.live
        before = relay.right_tx_packets
        await wait_for(lambda: relay.right_tx_packets > before + 20)
        await asyncio.to_thread(registered_phones[0].hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports and not archive._active and archive._reserved == 0
    remove()
    deleted = await runtime.hass.services.async_call('voip_stack', 'delete_recording',
        {'device_id': 'caller-phone', 'recording_id': response['recording_id']}, blocking=True, return_response=True)
    assert deleted['deleted'] and not Path(event['file_path']).exists()
    assert not (archive.root / (response['recording_id'] + '.json')).exists()




@pytest.mark.parametrize('ending', ['stop', 'remote', 'capture_error'])
@pytest.mark.parametrize('maximum', ['default', 'configured_zero', 0])
async def test_local_browser_recording_reuses_frames_and_preserves_call(
    lab, tmp_path, monkeypatch, hass_admin_user, ending, maximum,
):
    import struct
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from .native_document_test_inputs import connect_pair, drain_tasks, register_documents

    runtime = lab
    phones = tuple(PhoneEndpoint(endpoint_id=name, name="Reception" if name == "browser" else name,
        extension="204" if name == "browser" else "", device_id="device-" + name,
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"}))
        for name in ("browser", "kitchen"))
    documents = ("browser-recording", "kitchen-recording")
    context = await register_documents(runtime, phones, hass_admin_user, documents)
    directory = tmp_path / 'media'
    directory.mkdir()
    runtime.hass.config.media_dirs = {'local': str(directory)}
    tasks = []
    session = None
    try:
        session, connected = await connect_pair(runtime, phones, documents, context, tasks)
        token = session.token
        first, second = connected['browser'].socket, connected['kitchen'].socket
        legs = tuple(find_document_participant(session, phone.endpoint_id) for phone in phones)
        media_identity = tuple((leg, leg.driver, document_audio_port(leg), document_audio_port(leg).attachment)
            for leg in legs)
        capture = parse_audio_format_token(first.contracts[-1]['tx_format'])
        playback = parse_audio_format_token(second.contracts[-1]['rx_format'])
        assert capture == parse_audio_format_token(second.contracts[-1]['tx_format'])
        assert playback == parse_audio_format_token(first.contracts[-1]['rx_format'])
        assert (capture.sample_rate, capture.channels, capture.frame_ms) == (48000, 1, 10)
        assert (playback.sample_rate, playback.channels, playback.frame_ms) == (48000, 1, 20)
        if maximum == 'configured_zero':
            from custom_components.voip_stack.ha.configuration.store import config_entry
            entry = config_entry(runtime.hass)
            runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
                'service_timeouts': {**entry.data['service_timeouts'], 'recording_timeout': 0}})
        response = await runtime.hass.services.async_call('voip_stack', 'start_recording',
            {'device_id': 'Reception', **({'max_seconds': maximum} if maximum == 0 else {})},
            blocking=True, return_response=True, context=context)
        recording = runtime.calls.resource_for(session.call_id, 'recording')
        assert recording.max_seconds == (3600 if maximum == 'default' else None)
        if ending == 'capture_error':
            def fail_capture(*_args, **_kwargs):
                raise ValueError('injected capture failure')
            monkeypatch.setattr(recording.writer, 'offer', fail_capture)
        left = struct.pack('<h', 1000) * (capture.nominal_frame_bytes // 2)
        right = struct.pack('<h', 2000) * (capture.nominal_frame_bytes // 2)

        async def receive_signal(document, *, first_complete=None):
            async with asyncio.timeout(2):
                while True:
                    pcm = audio_ws.decode_audio_frame(await document.frames.get())
                    if first_complete is not None:
                        if pcm == first_complete:
                            return pcm
                    elif any(pcm):
                        return pcm

        async def capture_documents():
            while True:
                first.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(left)))
                second.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(right)))
                await asyncio.sleep(capture.frame_ms / 1000)
        microphone = asyncio.create_task(capture_documents())
        tasks.append(microphone)
        # Capture and playback have independent clocks. Startup may straddle
        # one playback quantum; the following twelve complete frames stay exact.
        await receive_signal(second, first_complete=left * 2)
        await receive_signal(first, first_complete=right * 2)
        for _ in range(12):
            assert await receive_signal(second) == left * 2
            assert await receive_signal(first) == right * 2
        microphone.cancel()
        await asyncio.gather(microphone, return_exceptions=True)
        assert tuple((leg, leg.driver, document_audio_port(leg), document_audio_port(leg).attachment)
            for leg in legs) == media_identity
        if ending == 'capture_error':
            await asyncio.wait_for(recording.task, 2)
            assert recording.error == 'capture_error'
            assert runtime.calls.get_session(token.call_id, generation=token.generation) is session
            assert session.live and session.state == 'in_call'
        else:
            if ending == 'remote':
                await runtime.hass.services.async_call('voip_stack', 'hangup',
                    {'device_id': 'device-kitchen', 'call_id': token.call_id},
                    blocking=True, context=context)
                await asyncio.wait_for(recording.task, 2)
            else:
                stopped = await runtime.hass.services.async_call('voip_stack', 'stop_recording',
                    {'device_id': '204'}, blocking=True, return_response=True, context=context)
                assert stopped['recording_id'] == response['recording_id']
                assert runtime.calls.get_session(token.call_id, generation=token.generation) is session
                assert session.live and session.state == 'in_call'
            result = await runtime.hass.services.async_call('voip_stack', 'get_recording',
                {'device_id': 'device-browser', 'recording_id': response['recording_id']},
                blocking=True, return_response=True, context=context)
            with wave.open(result['file_path'], 'rb') as wav:
                # The document contract is native mono; generic stereo quality
                # is also witnessed by the real MediaArchive mixing test.
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (
                    capture.sample_rate, capture.channels, 2)
                pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2')
            assert np.count_nonzero(pcm == 3000) > 1000
            from custom_components.voip_stack.ha.media.mailbox import get_archive
            from custom_components.voip_stack.core.media_archive import MediaArchive
            archive = await get_archive(runtime.hass)
            restored = MediaArchive(archive.root, archive.run_io)
            await restored.load()
            assert restored.message(response['recording_id'], 'browser')['status'] == 'complete'
            assert not archive._active and archive._reserved == 0
    finally:
        if session is not None and session.live:
            await runtime.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.CANCELLED), generation=session.generation)
        await drain_tasks(tasks)


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('binding_failure', [False, True])
async def test_browser_to_sip_recording_captures_both_existing_media_paths(
    registered_phones, trunks, tmp_path, monkeypatch, hass_admin_user, binding_failure,
):
    import struct
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_owner_key
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.ha.web.websocket_owner import async_release_media_owner
    from .native_document_test_inputs import (
        begin_call, drain_tasks, ready_audio, register_documents,
    )

    runtime = trunks
    directory = tmp_path / "media"
    directory.mkdir()
    runtime.hass.config.media_dirs = {"local": str(directory)}
    endpoint = PhoneEndpoint(
        endpoint_id="recording-browser", name="Recording Browser", device_id="recording-device",
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"}),
    )
    document_id = "recording-owner"
    context = await register_documents(runtime, (endpoint,), hass_admin_user, (document_id,))
    tasks = []
    call_id = ""

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    try:
        session, first_document, command = await begin_call(
            runtime, endpoint, "transfer_b", document_id, context, tasks
        )
        call_id = session.call_id
        await command
        await wait_for(lambda: session.answer_committed)
        assert session.state == "in_call" and session.answer_committed
        source_leg = find_document_participant(session, endpoint.endpoint_id, media_client_id=document_id)
        sip_leg, = [leg for leg in session.legs.values() if leg.dialog is not None]
        audio_leg = sip_leg.media.audio
        assert audio_leg is sip_leg.dialog.audio_media
        identity = (audio_leg, audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket,
            audio_leg.stream.lease, audio_leg.receiver, audio_leg.encoder, audio_leg.sender)
        frame_audio = document_audio_port(source_leg)
        frame_identity = (source_leg, source_leg.driver, source_leg.media, frame_audio,
            frame_audio.attachment, session.controllers.document_grant_for(source_leg.leg_id))
        previous_lease = frame_audio.document
        assert previous_lease.current and previous_lease.owner is first_document.owner
        relay = runtime.calls.resource_for(call_id, "relay")

        # Acceptance already required actual READY. A later document detach
        # leaves the established Call and its recording-capable media intact.
        first_document.socket.force_close()
        await asyncio.wait_for(first_document.worker, 2)
        await asyncio.wait_for(first_document.owner.released.wait(), 2)
        assert frame_audio.document is None and not frame_audio.closed
        assert session.state == "in_call" and relay.connected
        archive = await get_archive(runtime.hass)
        if binding_failure:
            original_observe = relay.observe_audio

            def fail_bind(_capture, _on_error=None):
                raise ValueError("injected observer binding failure")

            monkeypatch.setattr(relay, "observe_audio", fail_bind)
            with pytest.raises(ValueError, match="injected observer binding failure"):
                await runtime.hass.services.async_call("voip_stack", "start_recording", {
                    "device_id": endpoint.device_id, "call_id": call_id,
                }, blocking=True, context=context)
            assert runtime.calls.resource_for(call_id, "recording") is None
            assert not archive._active and archive._reserved == 0
            assert archive.counts(endpoint.endpoint_id) == (0, 0)
            assert session.live and session.state == "in_call"
            assert (sip_leg.media.audio, audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket,
                audio_leg.stream.lease, audio_leg.receiver, audio_leg.encoder, audio_leg.sender) == identity
            assert not audio_leg.closed and not audio_leg.stream.lease.released
            assert frame_audio.attachment.current
            assert frame_audio.document is None
            monkeypatch.setattr(relay, "observe_audio", original_observe)

        # A connected-call automation can start its non-owning tap while the
        # exact admitted document has no socket; recovery does not replace it.
        await runtime.hass.services.async_call("voip_stack", "start_recording", {
            "device_id": endpoint.device_id, "call_id": call_id,
        }, blocking=True, context=context)
        recording = runtime.calls.resource_for(call_id, "recording")
        assert recording is not None and recording.detach is not None
        assert frame_audio.document is None
        document = await asyncio.wait_for(ready_audio(
            runtime, endpoint.endpoint_id, document_id, tasks, call_id=call_id
        ), 2)
        browser, worker = document.socket, document.worker
        current_lease = frame_audio.document
        assert current_lease is not previous_lease and current_lease.current
        assert current_lease.owner is document.owner
        assert (source_leg, source_leg.driver, source_leg.media, document_audio_port(source_leg),
            frame_audio.attachment, session.controllers.document_grant_for(source_leg.leg_id)) == frame_identity
        assert runtime.calls.resource_for(call_id, "recording") is recording
        assert not worker.done() and recording.error == ""

        # Repeat the exact predecessor release after recovery. Neither its
        # port lease nor its delayed socket finalizer may detach the successor.
        assert previous_lease.release() is False
        first_document.owner.revoke()
        owner_key = browser_media_owner_key(runtime.calls, call_id, endpoint.endpoint_id, document_id)
        await async_release_media_owner(
            runtime.runtime.media.owners_for("audio"), runtime.runtime.media.owner_lock_for("audio"),
            owner_key, first_document.owner,
        )
        assert frame_audio.document is current_lease and current_lease.current
        assert runtime.runtime.media.owners_for("audio")[owner_key] is document.owner
        assert not browser.closed and not worker.done()

        from custom_components.voip_stack.core.audio_format import parse_audio_format_token
        fmt = parse_audio_format_token(browser.contracts[0]["tx_format"])
        for index in range(round(800 / fmt.frame_ms)):
            frame = struct.pack(f"<{fmt.nominal_frame_samples}h",
                *(int(5000 * math.sin(2 * math.pi * 650 * (i + index * fmt.nominal_frame_samples) / fmt.sample_rate))
                  for i in range(fmt.nominal_frame_samples)))
            await browser.messages.put(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame)))
            await asyncio.sleep(fmt.frame_ms / 1000)
        result = await runtime.hass.services.async_call("voip_stack", "stop_recording", {
            "device_id": endpoint.device_id, "call_id": call_id,
        }, blocking=True, return_response=True, context=context)
        with wave.open(result["file_path"], "rb") as wav:
            rate = wav.getframerate()
            pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(float)
        spectrum = np.abs(np.fft.rfft(pcm * np.hanning(len(pcm))))
        frequencies = np.fft.rfftfreq(len(pcm), 1 / rate)
        for tone in (550, 650):
            assert spectrum[np.abs(frequencies - tone) < 5].max() > 100_000
        assert runtime.calls.get_session(call_id).state == "in_call"
        assert (sip_leg.media.audio, audio_leg.stream.rtp_socket, audio_leg.stream.rtcp_socket,
            audio_leg.stream.lease, audio_leg.receiver, audio_leg.encoder, audio_leg.sender) == identity
        assert (source_leg, source_leg.driver, source_leg.media, document_audio_port(source_leg),
            frame_audio.attachment, session.controllers.document_grant_for(source_leg.leg_id)) == frame_identity
        assert frame_audio.document is current_lease and current_lease.current
        await runtime.hass.services.async_call("voip_stack", "hangup", {
            "device_id": endpoint.device_id, "call_id": call_id,
        }, blocking=True, context=context)
        await asyncio.wait_for(worker, 2)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.calls.sessions and not runtime.runtime.rtp_port_pool.snapshot().used_ports
        assert frame_audio.closed and current_lease.released.is_set()
        assert not archive._active and archive._reserved == 0
    finally:
        if call_id and runtime.calls.get_session(call_id) is not None:
            await runtime.hass.services.async_call("voip_stack", "hangup", {
                "device_id": endpoint.device_id, "call_id": call_id,
            }, blocking=True, context=context)
        await drain_tasks(tasks)


@pytest.mark.parametrize('trunks', [True], indirect=True)
async def test_hangup_while_recording_storage_opens_leaves_no_capture(registered_phones, trunks, tmp_path, monkeypatch):
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    runtime = trunks
    directory = tmp_path / 'media'
    directory.mkdir()
    runtime.hass.config.media_dirs = {'local': str(directory)}
    runtime.runtime.endpoints.update('transfer_a', device_id='caller-phone')
    await asyncio.to_thread(registered_phones[0].dial, 'transfer_b')
    async with asyncio.timeout(3):
        while not any(s.state == 'in_call' for s in runtime.calls.sessions.values()):
            await asyncio.sleep(.01)
    archive = await get_archive(runtime.hass)
    opened, release = asyncio.Event(), asyncio.Event()
    original = archive.begin
    async def delayed(*args, **kwargs):
        writer = await original(*args, **kwargs)
        opened.set()
        await release.wait()
        return writer
    monkeypatch.setattr(archive, 'begin', delayed)
    starting = asyncio.create_task(runtime.hass.services.async_call('voip_stack', 'start_recording',
        {'device_id': 'caller-phone'}, blocking=True, return_response=True))
    try:
        await asyncio.wait_for(opened.wait(), 2)
        await asyncio.to_thread(registered_phones[0].hangup)
        async with asyncio.timeout(3):
            while runtime.calls.sessions:
                await asyncio.sleep(.01)
        release.set()
        with pytest.raises(ServiceValidationError, match='changed'):
            await starting
        assert not archive._active and archive._reserved == 0
        assert not [path for path in archive.root.rglob("*") if path.is_file()]
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release.set()
        await asyncio.gather(starting, return_exceptions=True)
