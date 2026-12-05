"""Casa -> ringing browser -> JPEG receive-only native pickup, real HA/SIP owners."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_from
import asyncio
import socket
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.voip_stack.pbx.bridge import pickup_connection as pickup_owner

import pytest

from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.ha.directory import peer_snapshot
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core import rtp, video_rtp
from custom_components.voip_stack.core.sip_stun import is_stun_message
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_automation_originate_ha import lab as lab
from .native_document_test_inputs import (register_documents, begin_call, answer_call, connect_pair,
    connect_video, drain_tasks, exchange_pcm, until)
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor

pytestmark = pytest.mark.ha


@pytest.mark.parametrize('advertised_host', ['127.0.0.1', '127.0.0.3'])
@pytest.mark.parametrize('caller_video,picker_video,answer_race', [
    (True, True, False), (False, True, False), (True, False, False), (True, True, True)])
async def test_ringing_local_browser_camera_reaches_jpeg_picker(
    lab, monkeypatch, tmp_path, caplog, hass_admin_user, caller_video, picker_video, answer_race, advertised_host,
):
    from aiohttp import WSMsgType
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
    from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.ha.web.media_ws_session import async_media_websocket_session
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner

    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, 'parking': {**entry.data['parking'], 'enabled': True}})
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(('127.0.0.1', 0))
        sip_port = probe.getsockname()[1]
    lab.runtime.transport_config.update(sip_port=sip_port, **{
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True, CONF_VIDEO_TRANSCODING: True})
    casa = PhoneEndpoint(endpoint_id='browser:casa-pickup', name='Casa pickup camera', device_id='casa-pickup-device',
        kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'dtmf'} | ({'video'} if caller_video else set())))
    target = PhoneEndpoint(endpoint_id='browser:test-ringing', name='Test ringing', device_id='test-ringing-device',
        kind=EndpointKind.BROWSER, availability='available', capabilities=frozenset({'audio', 'video', 'dtmf'}))
    picker_endpoint = PhoneEndpoint(endpoint_id='ws3-jpeg-picker', name='ws3-jpeg-picker', username='ws3-jpeg-picker', device_id='ws3-picker-device',
        kind=EndpointKind.ESPHOME, availability='available', capabilities=frozenset({'audio', 'video', 'dtmf'}))
    for endpoint in (casa, target, picker_endpoint):
        lab.runtime.endpoints.register(endpoint)
    context = await register_documents(lab, (casa, target), hass_admin_user,
        ("casa-camera-owner", "original-test-answer-owner"))
    directory = await async_refresh_directory(lab.hass)
    lab.roster[:] = [item for item in directory if item.metadata.get('endpoint_id') != picker_endpoint.endpoint_id]
    lab.roster.append(RosterEntry('ws3-jpeg-picker', name='ws3-jpeg-picker', address='127.0.0.1',
        metadata={'endpoint_id': picker_endpoint.endpoint_id, 'endpoint_kind': 'esphome', 'sip_video_codec': 'JPEG'}))
    lab.hass.states.async_set('sensor.voip_phonebook', 'ready', {'roster_json': dump_roster_json(lab.roster)})
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value=advertised_host))
    monkeypatch.setattr(peer_snapshot, 'async_build_peer_snapshot', AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, '_roster_from_peers', lambda *_args: lab.roster)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass), caplog.text
    lab.calls = lab.runtime.sip
    video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_socket.bind(('127.0.0.2', 0))
    video_socket.setblocking(False)
    audio_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio_socket.bind(('127.0.0.2', 0))
    audio_socket.setblocking(False)
    from tests.test_trunk_calls_ha import sip_test_account
    account = sip_test_account(lab, picker_endpoint.endpoint_id)
    picker = SipCallClient(local_ip='127.0.0.2', local_name='ws3-jpeg-picker', local_uri_user=account.username,
        username=account.username, password=account.password,
        signaling_transport='TCP', local_sip_port=0,
        local_rtp_port=audio_socket.getsockname()[1], supported_formats=[AudioFormat(16000, frame_ms=20)],
        local_video_rtp_port=video_socket.getsockname()[1] if picker_video else 0,
        # Archived WS3 normal03: JPEG receive-only,320x240,10fps; no H264 offer.
        video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding='JPEG', max_framerate=10,
            image_attributes=sdp.parse_imageattr('26 recv [x=[8:8:320],y=[8:8:240],sar=1.0,q=1.0]')[1]),) if picker_video else (),
        video_direction='recvonly')
    picker.audio_rtp_socket = audio_socket
    # Bind the actual peer socket as well as its SDP address. A wildcard TCP
    # socket to loopback otherwise originates on the server's 127.0.0.1 and
    # cannot prove rejection of that distinct address by the video contract.
    from custom_components.voip_stack.drivers.sip.sip_tcp_io import SipTcpWriter
    picker.reader, picker.writer = await asyncio.open_connection('127.0.0.1', sip_port,
        local_addr=('127.0.0.2', 0))
    picker._tcp_writer = SipTcpWriter(picker.writer, label='native JPEG pickup peer')
    picker.local_sip_port = picker.writer.get_extra_info('sockname')[1]
    call_id = ''
    tasks = []

    try:
        session, caller_audio, command = await begin_call(lab, casa, target.name,
            'casa-camera-owner', context, tasks, send_video=True)
        call_id = session.call_id
        await command
        await until(lambda: _ha_softphone_store(lab.hass, target.endpoint_id)['state'] == 'ringing')
        caller_leg = find_document_participant(session, casa.endpoint_id)
        source_identity = (caller_leg, caller_leg.driver, document_audio_port(caller_leg), caller_leg.media)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        winning_audio = None
        if answer_race:
            prepare = pickup_owner.prepare_participant_connection
            answered = False
            losing_connections = []
            async def original_phone_answers(*args, **kwargs):
                nonlocal answered, winning_audio
                prepared = await prepare(*args, **kwargs)
                losing_connections.append(prepared.destination_driver.leg.media)
                if not answered:
                    answered = True
                    winning_audio = await answer_call(lab, session, target,
                        'original-test-answer-owner', context, tasks, send_video=False)
                return prepared
            monkeypatch.setattr(pickup_owner, 'prepare_participant_connection', original_phone_answers)
        outcome = await picker.invite(target='pickup.Test ringing', remote_host='127.0.0.1', remote_sip_port=sip_port, timeout=3)
        if outcome == 'ringing':
            outcome = await picker.wait_for_final(timeout=3)
        if answer_race:
            assert outcome != 'in_call'
            session = lab.calls.get_session(call_id)
            assert session.live and session.control.application is None and session.state == 'in_call'
            assert _ha_softphone_store(lab.hass, target.endpoint_id)['state'] == 'in_call'
            assert lab.runtime.endpoints.get(casa.endpoint_id).active_call_id == call_id
            assert lab.runtime.endpoints.get(target.endpoint_id).active_call_id == call_id
            assert not lab.runtime.endpoints.get(picker_endpoint.endpoint_id).active_call_id
            assert session.endpoint_claims == {casa.endpoint_id: 'source', target.endpoint_id: 'destination'}
            losing = losing_connections[0]
            assert losing.closed
            assert losing.audio.stream.closed
            assert (find_document_participant(session, casa.endpoint_id), caller_leg.driver,
                document_audio_port(caller_leg), caller_leg.media) == source_identity
            assert not document_audio_port(caller_leg).closed
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert winning_audio is not None
            for sender, receiver, level in ((caller_audio.socket, winning_audio.socket, 6000),
                    (winning_audio.socket, caller_audio.socket, 9000)):
                await exchange_pcm(sender, receiver, level)
            return
        assert outcome == 'in_call'
        session = lab.calls.get_session(call_id)
        assert session.state == 'in_call' and session.control.application is None
        assert session.route_kind == 'pickup'
        assert lab.runtime.endpoints.get(casa.endpoint_id).active_call_id == call_id
        assert lab.runtime.endpoints.get(picker_endpoint.endpoint_id).active_call_id == call_id
        released_target_at_answer = not lab.runtime.endpoints.get(target.endpoint_id).active_call_id
        assert (find_document_participant(session, casa.endpoint_id), caller_leg.driver,
            document_audio_port(caller_leg), caller_leg.media) == source_identity
        audio = audio_ws_view._active_softphone_media_session(lab.hass, casa.endpoint_id,
            document_id='casa-camera-owner', call_id=call_id)
        assert audio is not None and audio.frame_audio is document_audio_port(caller_leg)
        audio_browser = caller_audio.socket
        from custom_components.voip_stack.core.audio_format import parse_audio_format_token
        capture = parse_audio_format_token(audio_browser.contracts[-1]['tx_format'])
        pcm = struct.pack('<h', 7000) * capture.nominal_frame_samples
        async def feed_browser_audio():
            for _ in range(20):
                audio_browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(pcm)))
                await asyncio.sleep(capture.frame_ms / 1000)
        tasks.append(asyncio.create_task(feed_browser_audio()))
        # Startup playout may emit silence; the oracle requires the new nonzero
        # source, not the first packet or a mere counter increase.
        async with asyncio.timeout(3):
            while True:
                received = rtp.parse_packet(await lab.hass.loop.sock_recv(audio_socket, 4096))
                if any(received.payload):
                    break
        for sequence in range(1, 5):
            outgoing = rtp.RtpPacket(payload_type=picker.dialog.send_format.payload_type, sequence=sequence,
                timestamp=sequence * picker.dialog.send_format.audio_format.nominal_frame_samples,
                ssrc=1234, marker=False, payload=struct.pack('>h', 5000) * picker.dialog.send_format.audio_format.nominal_frame_samples)
            await lab.hass.loop.sock_sendto(audio_socket, rtp.build_packet(outgoing),
                (picker.dialog.remote_rtp_host, picker.dialog.remote_rtp_port))
            await asyncio.sleep(.02)
        async with asyncio.timeout(3):
            while not any(audio_ws.decode_audio_frame(await audio_browser.frames.get())):
                pass
        if not (caller_video and picker_video):
            assert picker.dialog.video_format is None
            assert video_ws_view._active_video_session(lab.hass, casa.endpoint_id) is None
            assert released_target_at_answer, 'The winning answer must release the original target'
            return
        assert picker.dialog.video_format is not None, 'Pickup lost the browser camera before SDP/JPEG admission'
        assert picker.dialog.recv_video_format.encoding == 'JPEG'
        assert picker.dialog.local_video_direction == 'recvonly'
        await until(lambda: video_ws_view._active_video_session(lab.hass, casa.endpoint_id,
            document_id='casa-camera-owner', call_id=call_id) is not None)
        video = video_ws_view._active_video_session(lab.hass, casa.endpoint_id,
            document_id='casa-camera-owner', call_id=call_id)
        assert video.port.document_can_send and not video.port.document_can_receive
        descriptor = browser_media_descriptor(lab.calls, call_id, casa.endpoint_id, document_id='casa-camera-owner')
        component = descriptor['native_video'].component
        # Only the actual SIP participant has addresses or RTP sockets. Its
        # accepted peer must not trust the server's advertised address as input.
        assert component.peer.host == component.peer.signaling_host == '127.0.0.2'
        assert component.peer.accepts_rtp_source_host('127.0.0.2')
        assert not component.peer.accepts_rtp_source_host('127.0.0.1')
        assert not component.peer.accepts_rtp_source_host('127.0.0.3')
        assert component.codec.send_video_format.max_framerate == 10
        limits = component.codec.send_video_format.image_attributes.recv.sets[0]
        assert limits.x.maximum == 320 and limits.y.maximum == 240
        _video, video_browser = await connect_video(lab, session, casa.endpoint_id,
            'casa-camera-owner', tasks)
        assert video_browser.contracts[0]['send']['encoding'] == 'JPEG'
        assert video_browser.contracts[0]['can_send'] is True
        encoder = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
            'color=red:size=160x120', '-frames:v', '1', '-c:v', 'mjpeg', '-huffman', 'default',
            '-force_duplicated_matrix', '1', '-pix_fmt', 'yuvj420p', '-threads', '1', '-f', 'image2pipe', 'pipe:1',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        jpeg, error = await asyncio.wait_for(encoder.communicate(), 5)
        assert encoder.returncode == 0, error.decode()
        video_browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=struct.pack('!BBI', 1, 1, 1000000) + jpeg))
        depacketizer = video_rtp.JpegDepacketizer()
        picture = None
        async with asyncio.timeout(4):
            while picture is None:
                raw = await lab.hass.loop.sock_recv(video_socket, 4096)
                if is_stun_message(raw):
                    continue
                packet = rtp.parse_packet(raw)
                if not packet.payload:
                    continue
                assert packet.payload_type == 26
                picture = depacketizer.push(packet)
        assert video_rtp.jpeg_dimensions(picture.data) == (160, 120)
        decoder = await asyncio.create_subprocess_exec('ffmpeg', '-nostdin', '-v', 'error', '-f', 'image2pipe', '-i',
            'pipe:0', '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        rgb, error = await asyncio.wait_for(decoder.communicate(picture.data), 5)
        assert decoder.returncode == 0 and len(rgb) == 160 * 120 * 3, error.decode()
        assert sum(rgb[0::3]) > 10 * max(1, sum(rgb[2::3])), 'Decoded picker JPEG must contain the newly sent red image'
        assert video.port.rx_frames > 0 and component.counters['video_access_units_tx'] > 0
        assert component.counters['video_drop_addr'] == 0
        assert released_target_at_answer, 'The winning answer must release the original target'
        (tmp_path / 'picker-new-frame.jpg').write_bytes(picture.data)
    finally:
        await picker.close()
        video_socket.close()
        audio_socket.close()
        if call_id and lab.calls.get_session(call_id):
            await lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, 'test_done'))
        await drain_tasks(tasks)
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.media.sessions_for('video')
        assert all(not lab.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
                   for endpoint in (casa, target, picker_endpoint))


@pytest.mark.parametrize('invalid_owner', ['stale_generation', 'ended', 'different_owner'])
async def test_losing_pickup_does_not_adopt_stale_or_changed_owner(lab, hass_admin_user, monkeypatch, invalid_owner):
    from unittest.mock import Mock
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection

    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, username=name, device_id='device-' + name,
        kind=EndpointKind.BROWSER, availability='available', capabilities=frozenset({'audio', 'dtmf'}))
        for name in ('source', 'receiver'))
    documents = ('source-document', 'receiver-document')
    context = await register_documents(lab, phones, hass_admin_user, documents)
    tasks, prepared = [], None
    try:
        session, _audio = await connect_pair(lab, phones, documents, context, tasks)
        token = session.token
        drivers = tuple(find_document_participant(session, phone.endpoint_id).driver for phone in phones)
        prepared = await prepare_participant_connection(session, *drivers)
        if invalid_owner in {'stale_generation', 'ended'}:
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
            if invalid_owner == 'stale_generation':
                successor = lab.calls.upsert(session.call_id, state='connecting', owner='test-successor')
                assert successor.generation != token.generation
                for phone, document in zip(phones, documents, strict=True):
                    endpoint = prepare_document_endpoint(lab.hass, successor, phone.endpoint_id, document)
                    endpoint.adopt()
        else:
            previous = session.control
            session.install_conversation_control('successor')
            assert session.control is not previous
        claims = lab.calls.endpoint_claims_snapshot()
        endpoint_calls = {item.endpoint_id: item.active_call_id for item in lab.runtime.endpoints.endpoints}
        adopt = Mock(wraps=lab.calls.claim_endpoint)
        monkeypatch.setattr(lab.calls, 'claim_endpoint', adopt)
        with pytest.raises(RuntimeError):
            prepared.commit()
        await prepared.rollback()
        adopt.assert_not_called()
        assert lab.calls.endpoint_claims_snapshot() == claims
        assert {item.endpoint_id: item.active_call_id for item in lab.runtime.endpoints.endpoints} == endpoint_calls
    finally:
        if prepared is not None:
            await prepared.rollback()
        for active in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(active.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
        await drain_tasks(tasks)
