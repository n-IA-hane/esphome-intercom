"""Public local video parking retains its browser source for ordinary pickup."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import json
import socket
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
from custom_components.voip_stack.pbx.bridge import pickup_connection as pickup_owner

import pytest

from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


from .native_document_test_inputs import DocumentBoundary as Browser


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
async def test_local_video_park_then_audio_sip_pickup(trunks, monkeypatch, tmp_path,
        hass_admin_user, pickup_kind, parker, preparation, retained_camera, parker_camera=True):
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from .native_document_test_inputs import (register_documents, connect_pair, connect_video,
        ready_audio, drain_tasks, exchange_pcm, exchange_incoming_sip_pcm)
    from .browser_document_test_inputs import connect_browser
    from tests.terminal_test_inputs import legacy_intent_from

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
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    phones = tuple(PhoneEndpoint(endpoint_id=name, username=name, name=name,
        device_id='device-' + name, kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'video', 'dtmf'})) for name in ('local-a', 'local-b', 'local-c'))
    from homeassistant.config_entries import ConfigSubentry
    for phone in phones:
        configured = ConfigSubentry(subentry_type='phone', title=phone.name,
            unique_id='phone:' + phone.endpoint_id, data={'endpoint_id': phone.endpoint_id,
                'kind': 'browser', 'name': phone.name, 'username': phone.username,
                'video_enabled': True, 'send_video': True})
        lab.hass.config_entries.async_add_subentry(entry, configured)
        lab.runtime.endpoints.subentry_ids[phone.endpoint_id] = configured.subentry_id
    documents = {'local-a': 'owner-a', 'local-b': 'owner-b', 'local-c': 'owner-c'}
    context = await register_documents(lab, phones, hass_admin_user, tuple(documents.values()))
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.services import service_handlers
    entity = er.async_get(lab.hass).async_get_or_create('event', 'voip_stack', 'bedroom0-native-pickup',
        config_entry=entry, suggested_object_id='bedroom0_native_pickup')
    lab.runtime.endpoints.update('bedroom0', entity_ids=(entity.entity_id,))
    lab.hass.services.async_register('voip_stack', 'set_send_video',
        service_handlers._handle_set_send_video_service)
    tasks, videos, peers = [], {}, {}
    audio_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio_socket.bind(('127.0.0.2', 0))
    audio_socket.setblocking(False)
    video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_socket.bind(('127.0.0.2', 0))
    video_socket.setblocking(False)
    account = sip_test_account(lab, 'bedroom0')
    picker = SipCallClient(local_ip='127.0.0.2', local_name=account.username, local_uri_user=account.username,
        username=account.username, password=account.password, local_sip_port=0,
        signaling_transport='TCP' if pickup_kind == 'video-sip' else 'UDP',
        local_rtp_port=audio_socket.getsockname()[1], supported_formats=[AudioFormat(16000, frame_ms=20)],
        local_video_rtp_port=video_socket.getsockname()[1] if pickup_kind == 'video-sip' else 0,
        video_formats=(sdp.RtpVideoFormat(payload_type=payload_type, encoding=codec,
            packetization_mode=1 if codec == 'H264' else 0),) if pickup_kind == 'video-sip' else ())
    picker.audio_rtp_socket = audio_socket
    peer_media_updates = []

    async def accept_peer_update(previous, candidate, method):
        # This independent test UA owns the raw UDP sockets above. Admit the
        # direction change on those exact sockets, as a real phone would; the
        # production PBX still performs and validates the SIP exchange.
        assert method == 'INVITE' and previous.call_id == candidate.call_id
        assert candidate.local_rtp_port == audio_socket.getsockname()[1]
        assert candidate.local_video_rtp_port == video_socket.getsockname()[1]
        assert candidate.video_format.encoding == codec
        async def commit():
            peer_media_updates.append(candidate)
            return True
        return commit

    picker.on_media_update = accept_peer_update
    if pickup_kind == 'video-sip':
        # A later full video offer exceeds one UDP datagram. The test UA uses
        # its real reusable TCP flow, including a distinct source interface.
        from custom_components.voip_stack.drivers.sip.sip_tcp_io import SipTcpWriter
        picker.reader, picker.writer = await asyncio.open_connection('127.0.0.1',
            lab.runtime.transport_config['sip_port'], local_addr=('127.0.0.2', 0))
        picker._tcp_writer = SipTcpWriter(picker.writer, label='native parked video peer')
        picker.local_sip_port = picker.writer.get_extra_info('sockname')[1]
    retained = 'local-b' if parker == 'local-a' else 'local-a'
    session = None

    async def command(service, data, **kwargs):
        return await lab.hass.services.async_call('voip_stack', service, data,
            blocking=True, context=context, **kwargs)

    async def browser_pickup(name, document):
        connect_browser(lab.runtime, name, document_id=document, user_id=hass_admin_user.id)
        pending = asyncio.create_task(command('pickup', {'device_id': 'device-' + name,
            'slot': '701', 'media_client_id': document, 'send_video': True, 'accept_video': True}))
        tasks.append(pending)
        audio = await ready_audio(lab, name, document, tasks, call_id=session.call_id, command=pending)
        await pending
        video, boundary = await connect_video(lab, session, name, document, tasks)
        peers[name], videos[name] = (audio.socket, boundary), video
        return find_document_participant(session, name)

    def native_identity(leg):
        return (leg, leg.driver, document_audio_port(leg), document_video_port(leg), leg.media,
            session.controllers.document_grant_for(leg.leg_id), leg.media_client_id)

    async def check_pair(left, right, frame):
        for source, destination, level in ((left, right, 6000), (right, left, 9000)):
            await exchange_pcm(peers[source][0], peers[destination][0], level)
            if videos[source].port.document_can_send:
                while not peers[destination][1].frames.empty():
                    peers[destination][1].frames.get_nowait()
                encoded = struct.pack('!BBI', 1, 1, 1000000) + frame
                peers[source][1].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=encoded))
                assert await asyncio.wait_for(peers[destination][1].frames.get(), 2) == encoded

    try:
        session, audios = await connect_pair(lab, phones[:2], ('owner-a', 'owner-b'), context, tasks,
            caller_send=retained_camera if retained == 'local-a' else parker_camera,
            callee_send=retained_camera if retained == 'local-b' else parker_camera)
        call_id = session.call_id
        for name in ('local-a', 'local-b'):
            video, boundary = await connect_video(lab, session, name, documents[name], tasks)
            videos[name], peers[name] = video, (audios[name].socket, boundary)
        retained_participant = find_document_participant(session, retained)
        retained_identity = native_identity(retained_participant)
        frame, ivf_header = await encoded_vp8()
        await check_pair('local-a', 'local-b', frame)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        (tmp_path / 'local-original.ivf').write_bytes(ivf_header + struct.pack('<IQ', len(frame), 0) + frame)
        supported = _ha_softphone_state(lab.hass, parker)['parking']['video_supported']
        if preparation != 'normal':
            from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
            prepare = LocalCallMedia.prepare
            entered, release = asyncio.Event(), asyncio.Event()
            control, connection = session.control, lab.calls.resource_for(call_id, 'relay')
            identities = tuple(native_identity(find_document_participant(session, name)) for name in ('local-a', 'local-b'))
            async def blocked(media):
                await prepare(media)
                entered.set()
                await release.wait()
                raise RuntimeError('injected application preparation failure')
            with monkeypatch.context() as fault:
                fault.setattr(LocalCallMedia, 'prepare', blocked)
                pending = asyncio.create_task(command('park', {'device_id': 'device-' + parker}))
                tasks.append(pending)
                await asyncio.wait_for(entered.wait(), 2)
                assert session.control is control and lab.calls.resource_for(call_id, 'relay') is connection
                await check_pair('local-a', 'local-b', frame)
                if preparation == 'cancel':
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    release.set()
                    with pytest.raises(Exception, match='injected application preparation failure'):
                        await pending
            assert not get_parking_lot(lab.hass).calls
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert session.control is control and lab.calls.resource_for(call_id, 'relay') is connection
            assert tuple(native_identity(find_document_participant(session, name)) for name in ('local-a', 'local-b')) == identities
            await check_pair('local-a', 'local-b', frame)
        response = await command('park', {'device_id': 'device-' + parker}, return_response=True)
        assert response['call_id'] == call_id
        application = lab.calls.resource_for(call_id, 'parking')
        assert supported and application.source_driver is retained_participant.driver
        assert application.media.audio_leg is document_audio_port(retained_participant)
        assert native_identity(retained_participant) == retained_identity
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert lab.runtime.endpoints.get(retained).active_call_id == call_id
        assert not lab.runtime.endpoints.get(parker).active_call_id

        if pickup_kind == 'browser':
            third = await browser_pickup('local-c', 'owner-c')
            assert native_identity(retained_participant) == retained_identity
            assert videos[retained].port.document_can_send is retained_camera
            assert videos[retained].port.document_can_receive
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            await check_pair(retained, 'local-c', frame)
            third_identity = native_identity(third)
            await command('park', {'device_id': 'device-' + retained})
            assert get_parking_lot(lab.hass).calls['701'].session is session
            assert application is not lab.calls.resource_for(call_id, 'parking')
            await until(lambda: retained_participant.closed)
            assert retained_participant.media.closed
            assert document_audio_port(retained_participant).closed
            assert native_identity(third) == third_identity
            await browser_pickup(parker, 'owner-repickup')
            assert native_identity(third) == third_identity
            assert session.participants.source_endpoint_id == 'local-c'
            assert session.participants.dest_endpoint_id == parker
            await check_pair('local-c', parker, frame)
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            return

        async def invite_picker():
            result = await picker.invite(target='701', remote_host='127.0.0.1',
                remote_sip_port=lab.runtime.transport_config['sip_port'], timeout=3)
            return await picker.wait_for_final(timeout=3) if result == 'ringing' else result

        if pickup_kind == 'video-sip':
            prepare = pickup_owner.prepare_participant_connection
            previous_control = session.control
            async def fail_pickup(*args, **kwargs):
                staged = await prepare(*args, **kwargs)
                await staged.rollback()
                raise RuntimeError('injected pickup preparation failure')
            with monkeypatch.context() as fault:
                fault.setattr(pickup_owner, 'prepare_participant_connection', fail_pickup)
                await invite_picker()
                assert picker.last_sip_status_code == 480
            assert session.control is previous_control
            assert native_identity(retained_participant) == retained_identity
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert get_parking_lot(lab.hass).calls['701'].claim is None
        outcome = await invite_picker()
        assert outcome == 'in_call', 'An ordinary SIP phone must retrieve the parked document call'
        tasks.append(asyncio.create_task(picker.wait_for_dialog_termination()))
        await until(lambda: session.participants.dest_endpoint_id == 'bedroom0' and session.state == 'in_call')
        assert session.control.application is None
        assert not get_parking_lot(lab.hass).calls
        assert native_identity(retained_participant) == retained_identity
        sip_leg = session.legs[picker.dialog_ids.call_id]
        audio_owner = sip_leg.media
        audio_identity = (audio_owner, audio_owner.audio, audio_owner.audio.stream,
            audio_owner.audio.stream.rtp_socket, audio_owner.audio.stream.lease)
        source_audio = peers[retained][0]
        audio_peer = SimpleNamespace(audio=asyncio.Queue(), rtp_socket=audio_socket)
        async def read_peer_audio():
            while True:
                packet = await lab.hass.loop.sock_recv(audio_socket, 8192)
                audio_peer.audio.put_nowait((packet, lab.hass.loop.time()))
        tasks.append(asyncio.create_task(read_peer_audio()))
        await exchange_incoming_sip_pcm(lab, source_audio, picker, audio_peer)
        (tmp_path / 'public-park-pickup.json').write_text(json.dumps({
            'original_video_active': True, 'original_pcm_bidirectional': True,
            'parking_video_supported': supported, 'park_response': response,
            'pickup_outcome': outcome, 'pickup_status': picker.last_sip_status_code,
            'source_state': _ha_softphone_state(lab.hass, retained)}, indent=2) + '\n')
        if pickup_kind == 'video-sip':
            assert picker.dialog.video_format is not None
            descriptor = browser_media_descriptor(lab.calls, call_id, retained,
                document_id=documents[retained])
            await until(lambda: descriptor.get('native_video') is not None
                and descriptor['native_video'].component is not None)
            relation = descriptor['native_video']
            video = videos[retained]
            browser_video = peers[retained][1]
            component = relation.component
            stream = component.stream
            video_identity = (stream, stream.rtp_socket, stream.rtcp_socket, stream.lease)
            assert video.port is document_video_port(retained_participant)
            peer_frame = frame
            browser_frame = frame
            if codec == 'H264':
                from .test_browser_video_lifecycle import encoded_picture
                browser_frame = await asyncio.to_thread(encoded_picture, 'H264', 'red')
                process = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error',
                    '-f', 'lavfi', '-i', 'color=green:size=160x120,noise=alls=16:allf=t:all_seed=7',
                    '-frames:v', '1', '-c:v', 'libx264', '-preset', 'ultrafast', '-tune', 'zerolatency',
                    '-profile:v', 'baseline', '-crf', '18', '-threads', '1', '-f', 'h264', 'pipe:1',
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                peer_frame, error = await asyncio.wait_for(process.communicate(), 5)
                assert process.returncode == 0, error.decode()
            assert video.port.input_format.encoding == video.port.output_format.encoding == codec
            packetizer = video_rtp.packetize_annex_b if codec == 'H264' else video_rtp.packetize_vp8
            parser_type = video_rtp.H264Depacketizer if codec == 'H264' else video_rtp.Vp8Depacketizer
            sequence, timestamp = 100, 90000
            history = []
            async def send_peer():
                nonlocal sequence, timestamp
                for _ in range(64 if codec == 'H264' else 1):
                    packets = packetizer(peer_frame,
                        payload_type=picker.dialog.send_video_format.payload_type, sequence=sequence,
                        timestamp=timestamp, ssrc=99171)
                    sequence += len(packets)
                    timestamp += 4500
                    for packet in packets:
                        await lab.hass.loop.sock_sendto(video_socket, rtp.build_packet(packet),
                            (picker.dialog.remote_video_rtp_host, picker.dialog.remote_video_rtp_port))
                    if codec == 'H264':
                        await asyncio.sleep(.05)
            async def send_browser(timestamp):
                for index in range(8 if codec == 'H264' else 1):
                    browser_video.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                        data=struct.pack('!BBI', 1, 1, timestamp + index * 50000) + browser_frame))
                    if codec == 'H264':
                        await asyncio.sleep(.05)
            async def receive_picture():
                parser = parser_type()
                while True:
                    raw = await lab.hass.loop.sock_recv(video_socket, 8192)
                    if raw[0] >> 6 == 2:
                        picture = parser.push(rtp.parse_packet(raw))
                        if picture is not None:
                            return picture
            # Consent changes are applied to the permanent document port. If
            # the accepted SIP peer lacks a receiving direction, ON performs
            # the real admitted re-INVITE before enabling the same port.
            for step, enabled in enumerate((False, True, retained_camera)):
                await command('set_send_video', {'device_id': 'device-' + retained, 'send_video': enabled})
                await until(lambda: video.port.document_can_send is enabled
                    and next((message['can_send'] for message in reversed(browser_video.contracts)
                        if 'can_send' in message), None) is enabled)
                assert video.port.document_can_receive
                assert native_identity(retained_participant) == retained_identity
                assert (component.stream, stream.rtp_socket, stream.rtcp_socket, stream.lease) == video_identity
                assert (sip_leg.media, sip_leg.media.audio, sip_leg.media.audio.stream,
                    sip_leg.media.audio.stream.rtp_socket, sip_leg.media.audio.stream.lease) == audio_identity
                while True:
                    try:
                        video_socket.recv(65535)
                    except BlockingIOError:
                        break
                await send_browser(3000000 + step * 1000000)
                if enabled:
                    picture = await asyncio.wait_for(receive_picture(), 3)
                    await assert_color(picture.data, ivf_header, encoding=codec)
                else:
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(receive_picture(), .08)
                await send_peer()
                delivered = [(await asyncio.wait_for(browser_video.frames.get(), 3))[6:]]
                while not browser_video.frames.empty():
                    delivered.append(browser_video.frames.get_nowait()[6:])
                await assert_color(delivered, ivf_header, encoding=codec,
                    channel=1 if codec == 'H264' else 0,
                    history=history)
                await exchange_incoming_sip_pcm(lab, source_audio, picker, audio_peer,
                    level=15000 + step * 1000, peer_level=9000 + step * 1000)
            assert len(peer_media_updates) == (0 if retained_camera else 1)
        else:
            assert picker.dialog.video_format is None
            assert audio_owner.video is None
            assert native_identity(retained_participant) == retained_identity
        role = retained_participant.role
        await command('park', {'device_id': 'device-bedroom0'})
        parked_again = lab.calls.resource_for(call_id, 'parking')
        assert parked_again is not None and parked_again.source_driver is retained_participant.driver
        assert retained_participant.role == role
        assert native_identity(retained_participant) == retained_identity
        await browser_pickup('local-c', 'owner-c')
        assert find_document_participant(session, retained) is retained_participant
        assert native_identity(retained_participant) == retained_identity
        assert videos[retained].port.document_can_send is retained_camera
        await check_pair(retained, 'local-c', frame)
        await until(lambda: audio_owner.closed and audio_identity[-1].released)
        assert audio_identity[-1].released
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await picker.terminate()
        await picker.close()
        for current in list(lab.calls.sessions.values()):
            await lab.calls.request_termination(current.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
        await drain_tasks(tasks)
        audio_socket.close()
        video_socket.close()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not get_parking_lot(lab.hass).calls
        assert not lab.calls.sessions


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('retained_camera', [True, False])
async def test_local_vp8_parking_reaches_h264_phone(trunks, monkeypatch, tmp_path, hass_admin_user, retained_camera):
    await test_local_video_park_then_audio_sip_pickup(trunks, monkeypatch, tmp_path, hass_admin_user,
        pickup_kind='video-sip-h264', parker='local-a', preparation='normal', retained_camera=retained_camera)


@pytest.mark.parametrize('trunks', [True], indirect=True)
async def test_local_parking_keeps_receive_intent_when_previous_peer_camera_was_off(trunks, monkeypatch, tmp_path, hass_admin_user):
    await test_local_video_park_then_audio_sip_pickup(trunks, monkeypatch, tmp_path, hass_admin_user,
        pickup_kind='video-sip', parker='local-a', preparation='normal', retained_camera=True, parker_camera=False)
