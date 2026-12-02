"""Public local video parking retains its browser source for ordinary pickup."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import json
import socket
import struct
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType
import pytest

from custom_components.voip_stack import audio_ws, audio_ws_view, video_ws_view
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.core.audio_format import AudioFormat, HA_SIP_PCM_FORMATS
from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.local_softphone_runtime import async_setup_local_softphone_bridge, async_shutdown_local_softphone_bridge
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.sip_client import SipCallClient
from custom_components.voip_stack.store import config_entry
from custom_components.voip_stack.websocket_api import _ha_softphone_state
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


class Browser:
    def __init__(self):
        self.messages, self.frames = asyncio.Queue(), asyncio.Queue()
        self.contracts = []
        self.closed = False

    def force_close(self):
        if not self.closed:
            self.closed = True
            self.messages.put_nowait(SimpleNamespace(type=WSMsgType.CLOSE))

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


async def encoded_vp8():
    process = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error',
        '-f', 'lavfi', '-i', 'color=red:size=160x120,noise=alls=16:allf=t:all_seed=7',
        '-frames:v', '1', '-c:v', 'libvpx', '-b:v', '1M', '-crf', '10',
        '-threads', '1', '-f', 'ivf', 'pipe:1', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    ivf, error = await asyncio.wait_for(process.communicate(), 5)
    assert process.returncode == 0, error.decode()
    return ivf[44:], ivf[:32]


async def assert_color(data, ivf_header, *, encoding='VP8', channel=0, history=None):
    frames = history if history is not None else []
    frames.extend(data if isinstance(data, list) else [data])
    wire = (ivf_header + b''.join(struct.pack('<IQ', len(frame), index) + frame for index, frame in enumerate(frames))
            if encoding == 'VP8' else b''.join(frames))
    process = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error',
        '-f', 'ivf' if encoding == 'VP8' else 'h264', '-i', 'pipe:0', '-frames:v', str(len(frames)),
        '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1', stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    rgb, error = await asyncio.wait_for(process.communicate(wire), 5)
    assert process.returncode == 0 and len(rgb) >= 160 * 120 * 3, error.decode()
    rgb = rgb[-160 * 120 * 3:]
    assert sum(rgb[channel::3]) > 5 * max(1, sum(rgb[(channel + 2) % 3::3]))


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('pickup_kind', ['audio-sip', 'video-sip', 'browser'])
@pytest.mark.parametrize('parker', ['local-a', 'local-b'])
@pytest.mark.parametrize('preparation', ['normal', 'failure', 'cancel'])
@pytest.mark.parametrize('retained_camera', [True, False])
async def test_local_video_park_then_audio_sip_pickup(trunks, monkeypatch, tmp_path, pickup_kind, parker, preparation, retained_camera, parker_camera=True):
    from custom_components.voip_stack import softphone_originate
    from custom_components.voip_stack.directory_runtime import async_refresh_directory

    lab = trunks
    codec = 'H264' if pickup_kind == 'video-sip-h264' else 'VP8'
    if codec == 'H264':
        pickup_kind = 'video-sip'
    payload_type = 102 if codec == 'H264' else 103
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True, CONF_VIDEO_TRANSCODING: True,
        'parking': {**entry.data['parking'], 'enabled': True}})
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True,
        CONF_VIDEO_TRANSCODING: True})
    from custom_components.voip_stack import endpoint_runtime
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    for name in ('local-a', 'local-b', 'local-c'):
        from homeassistant.config_entries import ConfigSubentry
        configured = ConfigSubentry(subentry_type='phone', title=name, unique_id='phone:' + name,
            data={'endpoint_id': name, 'kind': 'browser', 'name': name, 'username': name,
                'video_enabled': True, 'send_video': True})
        lab.hass.config_entries.async_add_subentry(entry, configured)
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=name, username=name, name=name,
            device_id='device-' + name, kind=EndpointKind.BROWSER, availability='available',
            capabilities=frozenset({'audio', 'video', 'dtmf'})))
        lab.runtime.endpoints.subentry_ids[name] = configured.subentry_id
    lab.roster[:] = await async_refresh_directory(lab.hass)
    lab.runtime.directory.replace(lab.roster)
    monkeypatch.setattr(softphone_originate, '_ha_advertise_host', AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr(softphone_originate, '_resolve_target_device', AsyncMock(return_value=None))
    bridge = async_setup_local_softphone_bridge(lab.hass)
    browsers, tasks = [], []
    audio_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio_socket.bind(('127.0.0.2', 0))
    audio_socket.setblocking(False)
    video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_socket.bind(('127.0.0.2', 0))
    video_socket.setblocking(False)
    account = sip_test_account(lab, 'bedroom0')
    picker = SipCallClient(local_ip='127.0.0.2', local_name=account.username, local_uri_user=account.username,
        username=account.username, password=account.password, local_sip_port=0,
        local_rtp_port=audio_socket.getsockname()[1], supported_formats=[AudioFormat(16000, frame_ms=20)],
        local_video_rtp_port=video_socket.getsockname()[1] if pickup_kind == 'video-sip' else 0,
        video_formats=(sdp.RtpVideoFormat(payload_type=payload_type, encoding=codec,
            packetization_mode=1 if codec == 'H264' else 0),) if pickup_kind == 'video-sip' else ())
    picker.audio_rtp_socket = audio_socket
    call_id = ''
    retained = 'local-b' if parker == 'local-a' else 'local-a'
    try:
        await lab.hass.services.async_call('voip_stack', 'call', {'device_id': 'device-local-a',
            'destination': 'local-b', 'media_client_id': 'owner-a',
            'send_video': retained_camera if retained == 'local-a' else parker_camera}, blocking=True)
        call_id = lab.runtime.endpoints.get('local-a').active_call_id
        await lab.hass.services.async_call('voip_stack', 'answer', {'device_id': 'device-local-b',
            'call_id': call_id, 'media_client_id': 'owner-b',
            'send_video': retained_camera if retained == 'local-b' else parker_camera, 'accept_video': True}, blocking=True)
        assert bridge.require_call(call_id).video_active
        retained_participant = lab.calls.get_session(call_id).browser_participant(retained)
        assert retained_participant is not None
        peers = {}
        for name, owner in (('local-a', 'owner-a'), ('local-b', 'owner-b')):
            lease = bridge.acquire_media(call_id, name, owner)
            audio, video = Browser(), Browser()
            browsers.extend((audio, video))
            peers[name] = (audio, video)
            tasks.append(asyncio.create_task(audio_ws_view._run_local_audio_session(lab.hass, audio, bridge, lease)))
            tasks.append(asyncio.create_task(video_ws_view._run_local_video_session(lab.hass, video, bridge, lease)))
        await until(lambda: all(browser.contracts for browser in browsers))
        frame, ivf_header = await encoded_vp8()
        peer_frame = frame
        if codec == 'H264':
            process = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error',
                '-f', 'lavfi', '-i', 'color=green:size=160x120,noise=alls=16:allf=t:all_seed=7', '-frames:v', '1', '-c:v', 'libx264',
                '-preset', 'ultrafast', '-tune', 'zerolatency', '-profile:v', 'baseline', '-crf', '18', '-threads', '1',
                '-f', 'h264', 'pipe:1', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            peer_frame, error = await asyncio.wait_for(process.communicate(), 5)
            assert process.returncode == 0, error.decode()
        peer_packetizer = video_rtp.packetize_annex_b if codec == 'H264' else video_rtp.packetize_vp8
        peer_parser = video_rtp.H264Depacketizer if codec == 'H264' else video_rtp.Vp8Depacketizer
        peer_sequence, peer_timestamp = 100, 90000

        async def send_peer_video():
            nonlocal peer_sequence, peer_timestamp
            # The existing VP8 converter emits a keyframe at most every 60
            # frames. Keep a real stream through each descriptor generation.
            for _ in range(64 if codec == 'H264' else 1):
                packets = peer_packetizer(peer_frame, payload_type=payload_type, sequence=peer_sequence,
                    timestamp=peer_timestamp, ssrc=99171)
                peer_sequence += len(packets)
                peer_timestamp += 4500
                for packet in packets:
                    await lab.hass.loop.sock_sendto(video_socket, rtp.build_packet(packet),
                        (picker.dialog.remote_video_rtp_host, picker.dialog.remote_video_rtp_port))
                if codec == 'H264':
                    await asyncio.sleep(.05)

        async def send_browser_video(browser, timestamp):
            for index in range(8 if codec == 'H264' else 1):
                browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=struct.pack('!BBI', 1, 1, timestamp + index * 50000) + frame))
                if codec == 'H264':
                    await asyncio.sleep(.05)
        for source, destination, level in (('local-a', 'local-b', 6000), ('local-b', 'local-a', 9000)):
            pcm = struct.pack('<h', level) * (HA_SIP_PCM_FORMATS[0].nominal_frame_samples * HA_SIP_PCM_FORMATS[0].channels)
            peers[source][0].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(pcm)))
            assert audio_ws.decode_audio_frame(await asyncio.wait_for(peers[destination][0].frames.get(), 2)) == pcm
            encoded = struct.pack('!BBI', 1, 1, 1000000) + frame
            if bridge.require_call(call_id).video_direction_for(source) in {'sendonly', 'sendrecv'}:
                peers[source][1].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=encoded))
                assert await asyncio.wait_for(peers[destination][1].frames.get(), 2) == encoded
        (tmp_path / 'local-original.ivf').write_bytes(ivf_header + struct.pack('<IQ', len(frame), 0) + frame)
        supported = _ha_softphone_state(lab.hass, parker)['parking']['video_supported']
        if preparation != 'normal':
            from custom_components.voip_stack.local_call_media import LocalCallMedia
            original_start = LocalCallMedia.prepare
            entered, release = asyncio.Event(), asyncio.Event()
            snapshot = bridge.require_call(call_id)
            async def blocked(media):
                await original_start(media)
                entered.set()
                await release.wait()
                raise RuntimeError('injected application preparation failure')
            with monkeypatch.context() as fault:
                fault.setattr(LocalCallMedia, 'prepare', blocked)
                pending = asyncio.create_task(lab.hass.services.async_call('voip_stack', 'park',
                    {'device_id': 'device-' + parker}, blocking=True))
                await asyncio.wait_for(entered.wait(), 2)
                assert bridge.require_call(call_id).video_active
                assert lab.calls.get_session(call_id).owner == 'local_bridge'
                pcm = b'\x40\x1f' * (HA_SIP_PCM_FORMATS[0].nominal_frame_bytes // 2)
                peers['local-a'][0].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=audio_ws.encode_audio_frame(pcm)))
                assert audio_ws.decode_audio_frame(await asyncio.wait_for(peers['local-b'][0].frames.get(), 2)) == pcm
                peers[parker][1].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=encoded))
                assert await asyncio.wait_for(peers[retained][1].frames.get(), 2) == encoded
                if preparation == 'cancel':
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    release.set()
                    with pytest.raises(Exception, match='injected application preparation failure'):
                        await pending
            assert not get_parking_lot(lab.hass).calls
            assert not lab.runtime.rtp_port_pool['used']
            current = bridge.require_call(call_id)
            assert current.caller_endpoint_id == snapshot.caller_endpoint_id
            assert current.callee_endpoint_id == snapshot.callee_endpoint_id
            assert current.caller_media_owner_id == snapshot.caller_media_owner_id
            assert current.callee_media_owner_id == snapshot.callee_media_owner_id
            assert current.video_active
        response = await lab.hass.services.async_call('voip_stack', 'park',
            {'device_id': 'device-' + parker}, blocking=True, return_response=True)
        assert response['call_id'] == call_id
        application = lab.calls.resource_for(call_id, 'parking')
        hold = application.media.video_hold
        held_video_owner = hold is not None
        assert supported and hold is not None and hold.current
        retained_owner = lab.calls.get_leg_media(call_id, f'local:{retained}')
        retained_browser_owner = lab.calls.get_leg_media(call_id, f'browser:{retained}')
        assert retained_owner is not None and retained_owner.video is hold.stream
        retained_video_identity = (hold.stream, hold.stream.rtp_transport, hold.stream.rtcp_transport,
            hold.stream.rtp_socket.fileno(), hold.stream.rtcp_socket.fileno(), hold.stream.lease)
        assert hold.peer.video_format.encoding == 'VP8'
        assert lab.runtime.endpoints.get(retained).active_call_id == call_id
        assert not lab.runtime.endpoints.get(parker).active_call_id
        if pickup_kind == 'browser':
            await lab.hass.services.async_call('voip_stack', 'pickup', {'device_id': 'device-local-c',
                'slot': '701', 'media_client_id': 'owner-c', 'send_video': True, 'accept_video': True}, blocking=True)
            resumed = bridge.require_call(call_id)
            assert resumed.caller_endpoint_id == retained and resumed.callee_endpoint_id == 'local-c'
            assert resumed.video_active and resumed.video_direction_for(retained) == ('sendrecv' if retained_camera else 'recvonly')
            assert lab.calls.get_leg_media(call_id, f'local:{retained}') is retained_owner
            assert lab.calls.get_leg_media(call_id, f'browser:{retained}') is retained_browser_owner
            assert not retained_owner.closed and not retained_browser_owner.closed
            assert (hold.stream, hold.stream.rtp_transport, hold.stream.rtcp_transport,
                hold.stream.rtp_socket.fileno(), hold.stream.rtcp_socket.fileno(), hold.stream.lease) == retained_video_identity
            left = bridge.acquire_media(call_id, retained, 'owner-a' if retained == 'local-a' else 'owner-b')
            right = bridge.acquire_media(call_id, 'local-c', 'owner-c')
            for sender, receiver in ((left, right), (right, left)):
                pcm = b'\x40\x1f' * (HA_SIP_PCM_FORMATS[0].nominal_frame_bytes // 2)
                bridge.send_audio(call_id, sender.endpoint_id, sender.token, pcm)
                assert bridge.receive_audio_nowait(call_id, receiver.endpoint_id, receiver.token) == pcm
                if resumed.video_direction_for(sender.endpoint_id) in {'sendonly', 'sendrecv'}:
                    bridge.send_video(call_id, sender.endpoint_id, sender.token, encoded)
                    assert bridge.receive_video_nowait(call_id, receiver.endpoint_id, receiver.token) == encoded
            retained_call_leg = lab.calls.get_session(call_id).legs[f'local:{retained}']
            assert retained_call_leg.media is retained_owner
            await lab.hass.services.async_call('voip_stack', 'park',
                {'device_id': 'device-' + retained}, blocking=True)
            assert get_parking_lot(lab.hass).calls['701'].session.call_id == call_id
            second_hold = lab.calls.resource_for(call_id, 'parking').media.video_hold
            assert second_hold is not None and second_hold.current
            # The detached CallLeg drains its local media first; its retirement
            # then closes the separate browser adapter. Join that existing
            # cleanup task without starting or cancelling product cleanup.
            await until(lambda: retained_call_leg.closed
                and retained_browser_owner._close_task is not None)
            await asyncio.wait_for(asyncio.shield(retained_browser_owner._close_task), 3)
            assert retained_owner.closed and retained_browser_owner.closed
            assert retained_video_identity[-1].released
            next_owner = lab.calls.get_leg_media(call_id, 'local:local-c')
            next_browser_owner = lab.calls.get_leg_media(call_id, 'browser:local-c')
            assert next_owner is not None and next_owner.video is second_hold.stream
            await lab.hass.services.async_call('voip_stack', 'pickup', {'device_id': 'device-' + parker,
                'slot': '701', 'media_client_id': 'owner-repickup', 'send_video': True, 'accept_video': True}, blocking=True)
            assert bridge.require_call(call_id).caller_endpoint_id == 'local-c'
            assert bridge.require_call(call_id).callee_endpoint_id == parker
            assert bridge.require_call(call_id).video_active
            assert lab.calls.get_leg_media(call_id, 'local:local-c') is next_owner
            assert lab.calls.get_leg_media(call_id, 'browser:local-c') is next_browser_owner
            assert not next_owner.closed and not next_browser_owner.closed
            return
        if pickup_kind == 'video-sip':
            from custom_components.voip_stack.media_connections import PreparedMediaConnection
            original_prepare = PreparedMediaConnection.prepare
            source = lab.calls.resource_for(call_id, 'browser_source')
            previous_invite, previous_descriptor = source.invite, source.media['invite']
            ports = set(lab.runtime.rtp_port_pool['used'])

            async def fail_pickup(cls, *args, **kwargs):
                staged = await original_prepare(*args, **kwargs)
                await staged.rollback()
                raise RuntimeError('injected pickup preparation failure')

            with monkeypatch.context() as fault:
                fault.setattr(PreparedMediaConnection, 'prepare', classmethod(fail_pickup))
                outcome = await picker.invite(target='701', remote_host='127.0.0.1',
                    remote_sip_port=lab.runtime.transport_config['sip_port'], timeout=3)
                if outcome == 'ringing':
                    outcome = await picker.wait_for_final(timeout=3)
                assert picker.last_sip_status_code == 480
            assert source.invite is previous_invite and source.media['invite'] is previous_descriptor
            assert lab.runtime.rtp_port_pool['used'] == ports
            assert get_parking_lot(lab.hass).calls['701'].claim is None
        outcome = await picker.invite(target='701', remote_host='127.0.0.1',
            remote_sip_port=lab.runtime.transport_config['sip_port'], timeout=3)
        if outcome == 'ringing':
            outcome = await picker.wait_for_final(timeout=3)
        await until(lambda: lab.calls.get_session(call_id).metadata.get('dest_endpoint_id') == 'bedroom0'
                    and lab.calls.get_session(call_id).owner == 'bridge')
        (tmp_path / 'public-park-pickup.json').write_text(json.dumps({'original_video_active': True,
            'original_pcm_bidirectional': True, 'original_encoded_vp8_bidirectional': retained_camera and parker_camera,
            'parking_video_supported': supported, 'park_response': response,
            'held_video_owner': held_video_owner,
            'pickup_outcome': outcome, 'pickup_status': picker.last_sip_status_code,
            'source_state': _ha_softphone_state(lab.hass, retained)}, indent=2) + '\n')
        assert outcome == 'in_call', 'A normal audio phone must retrieve a parked local video conversation'
        media = audio_ws_view._active_softphone_media_session(lab.hass, retained)
        descriptor = lab.calls.resource_for(call_id, 'softphone_media')
        assert media.audio_leg is descriptor['audio_leg']
        assert media.local_rtp_port == descriptor['audio_leg'].local_port
        source_audio = Browser()
        browsers.append(source_audio)
        tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, source_audio, media,
            endpoint_id=retained)))
        await until(lambda: source_audio.contracts)
        source_audio.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
        frame_pcm = struct.pack('<h', 7000) * (media.send_format.audio_format.nominal_frame_bytes // 2)
        for _ in range(10):
            source_audio.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame_pcm)))
        async with asyncio.timeout(3):
            while True:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio_socket, 8192))
                if packet.payload and max(abs(x) for x in struct.unpack('>' + 'h' * (len(packet.payload) // 2), packet.payload)) > 1000:
                    break
        for sequence in range(1, 8):
            packet = rtp.RtpPacket(payload_type=picker.dialog.send_format.payload_type, sequence=sequence,
                timestamp=sequence * picker.dialog.send_format.audio_format.nominal_frame_samples,
                ssrc=87312, marker=False, payload=b'\x13\x88' * (picker.dialog.send_format.audio_format.nominal_frame_bytes // 2))
            await lab.hass.loop.sock_sendto(audio_socket, rtp.build_packet(packet),
                (picker.dialog.remote_rtp_host, picker.dialog.remote_rtp_port))
        async with asyncio.timeout(3):
            while True:
                received = audio_ws.decode_audio_frame(await source_audio.frames.get())
                if max(abs(x) for x in struct.unpack('<' + 'h' * (len(received) // 2), received)) > 1000:
                    break
        if pickup_kind == 'video-sip':
            from custom_components import voip_stack
            lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
            if preparation == 'cancel':
                from custom_components.voip_stack import bridge_media_updates
                prepare = bridge_media_updates.prepare_retained_video_handoff
                committed, rolling_back, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
                wrapped = False
                source = lab.calls.resource_for(call_id, 'browser_source')
                _previous_direction = source.invite.video_format.direction
                owner = lab.calls.resource_for(call_id, 'relay')

                async def held_commit(*args, **kwargs):
                    nonlocal wrapped
                    update = await prepare(*args, **kwargs)
                    if wrapped:
                        return update
                    wrapped = True
                    async def commit():
                        await update.commit()
                        committed.set()
                        await asyncio.Event().wait()
                    async def rollback():
                        rolling_back.set()
                        await release.wait()
                        await update.rollback()
                    return replace(update, commit=commit, rollback=rollback)

                with monkeypatch.context() as fault:
                    fault.setattr(bridge_media_updates, 'prepare_retained_video_handoff', held_commit)
                    pending = asyncio.create_task(lab.hass.services.async_call('voip_stack', 'set_send_video',
                        {'device_id': 'device-' + retained, 'send_video': not retained_camera}, blocking=True))
                    try:
                        await asyncio.wait_for(committed.wait(), 2)
                        pending.cancel()
                        await asyncio.wait_for(rolling_back.wait(), 2)
                        pending.cancel()
                        await asyncio.sleep(0)
                        assert not pending.done(), 'Repeated cancellation overtook committed video rollback'
                        release.set()
                        with pytest.raises(asyncio.CancelledError):
                            await pending
                    finally:
                        release.set()
                        if not pending.done():
                            pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                assert lab.calls.resource_for(call_id, 'relay') is owner
                # Cancellation restores the media route, while the latest OFF
                # still revokes permission. A compensating update cannot grant
                # the camera again; a later explicit ON below can do so.
                assert source.invite.video_format.direction == 'recvonly'
                assert source.caller_video_send is False
                assert not owner.video_relay._staged_peers
            for enabled in (False, True, retained_camera):
                await lab.hass.services.async_call('voip_stack', 'set_send_video',
                    {'device_id': 'device-' + retained, 'send_video': enabled}, blocking=True)
                effective = video_ws_view._active_video_session(lab.hass, retained)
                (tmp_path / 'public-camera-intent.json').write_text(json.dumps({
                    'send_video_requested': enabled, 'effective_can_send': effective.can_send,
                    'effective_can_receive': effective.can_receive,
                    'descriptor_direction': descriptor.get('video_direction'),
                    'source_direction': source.invite.video_format.direction,
                    'source_receive': source.caller_video_receive,
                    'relay_peer_directions': [lab.calls.resource_for(call_id, 'relay').video_relay.left.video_format.direction,
                        lab.calls.resource_for(call_id, 'relay').video_relay.right.video_format.direction],
                    'source_state': _ha_softphone_state(lab.hass, retained)}, indent=2) + '\n')
                assert effective.can_send is enabled
                assert effective.can_receive, (descriptor.get('video_direction'), source.invite.video_format.direction,
                    source.caller_video_receive, lab.calls.resource_for(call_id, 'relay').video_relay.left.video_format.direction,
                    lab.calls.resource_for(call_id, 'relay').video_relay.right.video_format.direction)
            video = video_ws_view._active_video_session(lab.hass, retained)
            assert video is not None and video.can_send is retained_camera and video.can_receive
            video_ws_view._bind_video_stream(lab.hass, video)
            browser_video = Browser()
            browsers.append(browser_video)
            tasks.append(asyncio.create_task(video_ws_view._run_video_session(lab.hass, browser_video, video,
                endpoint_id=retained)))
            await until(lambda: browser_video.contracts)
            received_history = []
            if preparation == 'normal':
                async def receive_picture():
                    parser = peer_parser()
                    while True:
                        raw = await lab.hass.loop.sock_recv(video_socket, 8192)
                        if raw[0] >> 6 == 2:
                            picture = parser.push(rtp.parse_packet(raw))
                            if picture is not None:
                                return picture

                for step, enabled in enumerate((False, True) if retained_camera else (False, True, False)):
                    await lab.hass.services.async_call('voip_stack', 'set_send_video',
                        {'device_id': 'device-' + retained, 'send_video': enabled}, blocking=True)
                    await until(lambda: video.can_send is enabled
                        and browser_video.contracts[-1].get('can_send') is enabled)
                    assert video.can_receive
                    while True:
                        try:
                            video_socket.recv(65535)
                        except BlockingIOError:
                            break
                    await send_browser_video(browser_video, 3000000 + step * 1000000)
                    if enabled:
                        picture = await asyncio.wait_for(receive_picture(), 3)
                        await assert_color(picture.data, ivf_header, encoding=codec)
                    else:
                        with pytest.raises(TimeoutError):
                            await asyncio.wait_for(receive_picture(), .08)
                    await send_peer_video()
                    delivered = [(await asyncio.wait_for(browser_video.frames.get(), 3))[6:]]
                    while not browser_video.frames.empty():
                        delivered.append(browser_video.frames.get_nowait()[6:])
                    await assert_color(delivered, ivf_header, channel=1 if codec == 'H264' else 0,
                                       history=received_history)
                    fresh_pcm = b'\x98\x3a' * (media.send_format.audio_format.nominal_frame_bytes // 2)
                    for _ in range(4):
                        source_audio.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                            data=audio_ws.encode_audio_frame(fresh_pcm)))
                    async with asyncio.timeout(3):
                        while True:
                            packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio_socket, 8192))
                            if max(abs(x) for x in struct.unpack('>' + 'h' * (len(packet.payload) // 2), packet.payload)) > 14000:
                                break
            if retained_camera and codec == 'VP8':
                await send_browser_video(browser_video, 9000000)
                parser = peer_parser()
                picture = None
                async with asyncio.timeout(3):
                    while picture is None:
                        raw = await lab.hass.loop.sock_recv(video_socket, 8192)
                        if raw[0] >> 6 != 2:
                            continue
                        picture = parser.push(rtp.parse_packet(raw))
                await assert_color(picture.data, ivf_header, encoding=codec)
                if codec == 'VP8':
                    (tmp_path / 'pickup-new-frame.ivf').write_bytes(ivf_header + struct.pack('<IQ', len(picture.data), 0) + picture.data)
                else:
                    (tmp_path / 'pickup-new-frame.h264').write_bytes(picture.data)
            await send_peer_video()
            delivered = [(await asyncio.wait_for(browser_video.frames.get(), 3))[6:]]
            while not browser_video.frames.empty():
                delivered.append(browser_video.frames.get_nowait()[6:])
            await assert_color(delivered, ivf_header, channel=1 if codec == 'H264' else 0,
                               history=received_history)
        else:
            relay = lab.calls.resource_for(call_id, 'relay')
            assert relay.video_relay is None
            assert lab.calls.get_leg_media(call_id, f'local:{retained}') is retained_owner
            assert (hold.stream, hold.stream.rtp_transport, hold.stream.rtcp_transport,
                hold.stream.rtp_socket.fileno(), hold.stream.rtcp_socket.fileno(), hold.stream.lease) == retained_video_identity
        retained_role = retained_participant.role
        await lab.hass.services.async_call('voip_stack', 'park', {'device_id': 'device-bedroom0'}, blocking=True)
        parked_again = lab.calls.resource_for(call_id, 'parking')
        assert parked_again is not None and parked_again.media.video_hold is not None
        assert lab.calls.get_session(call_id).browser_participant(retained) is retained_participant
        assert retained_participant.role == retained_role
        assert parked_again.media.video_hold.current
        assert parked_again.media.video_hold.stream is retained_owner.video
        await lab.hass.services.async_call('voip_stack', 'pickup', {'device_id': 'device-local-c',
            'slot': '701', 'media_client_id': 'owner-c', 'send_video': True, 'accept_video': True}, blocking=True)
        resumed = bridge.require_call(call_id)
        assert resumed.caller_endpoint_id == retained and resumed.callee_endpoint_id == 'local-c'
        assert resumed.video_direction_for(retained) == ('sendrecv' if retained_camera else 'recvonly')
        assert lab.calls.get_session(call_id).browser_participant(retained) is retained_participant
        assert lab.calls.get_leg_media(call_id, f'local:{retained}') is retained_owner
        assert not retained_owner.closed and not retained_browser_owner.closed
    finally:
        owner = lab.calls.resource_for(call_id, 'relay') if call_id else None
        video = getattr(owner, 'video_relay', None)
        if video is not None:
            (tmp_path / 'final-video-diagnostics.json').write_text(json.dumps({
                'relay': video.snapshot(),
                'workers': {side: {'ready': worker.ready, 'stderr': worker.stderr_tail,
                    'returncode': worker.process.returncode if worker.process else None}
                    for side, worker in video._transcode.transcoders.items()}}, indent=2) + '\n')
        await picker.terminate()
        await picker.close()
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, 'test_done'))
        for browser in browsers:
            browser.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        audio_socket.close()
        video_socket.close()
        async_shutdown_local_softphone_bridge(lab.hass)
        assert not lab.runtime.rtp_port_pool.get('used')
        assert not get_parking_lot(lab.hass).calls
        assert not lab.calls.sessions


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('retained_camera', [True, False])
async def test_local_vp8_parking_reaches_h264_phone(trunks, monkeypatch, tmp_path, retained_camera):
    await test_local_video_park_then_audio_sip_pickup(trunks, monkeypatch, tmp_path,
        pickup_kind='video-sip-h264', parker='local-a', preparation='normal', retained_camera=retained_camera)


@pytest.mark.parametrize('trunks', [True], indirect=True)
async def test_local_parking_keeps_receive_intent_when_previous_peer_camera_was_off(trunks, monkeypatch, tmp_path):
    await test_local_video_park_then_audio_sip_pickup(trunks, monkeypatch, tmp_path,
        pickup_kind='video-sip', parker='local-a', preparation='normal', retained_camera=True, parker_camera=False)
