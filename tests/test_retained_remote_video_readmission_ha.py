"""A peer may resume video after both cameras negotiated an audio-only call."""
import asyncio
import json
from io import BytesIO
import pytest
from PIL import Image

from custom_components.voip_stack import video_ws_view
from custom_components.voip_stack.core import sip, sdp, rtp, video_rtp
from custom_components.voip_stack.browser_phone_data import _ha_softphone_store
from custom_components.voip_stack.media_ws_session import async_media_websocket_session
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
from .test_parked_camera_resume_ha import configured_picker, verify_pcm_only
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call,
    lab as lab,
    custom_integrations as custom_integrations,
    wait_until,
    BrowserBoundary,
)
from .test_bridge_video_framerate_wire_ha import _jpeg_frame

pytestmark = pytest.mark.ha


async def remote_video_offer(state, monkeypatch, *, direction, sequence=57, image_attributes="", media_host="127.0.0.1", contact_user="bedroom"):
    previous = state.client.dialog
    replies = asyncio.Queue()
    native_receive = state.peer.phone.datagram_received
    def receive(raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            replies.put_nowait(message)
        native_receive(raw, address)
    monkeypatch.setattr(state.peer.phone, 'datagram_received', receive)
    port = state.peer.phone.transport.get_extra_info('sockname')[1]
    headers = [('Via', f'SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-readmit-{sequence};rport'),
        ('From', f'<{previous.remote_uri}>;tag={state.client.dialog_ids.remote_tag}'),
        ('To', f'<{previous.local_uri}>;tag={state.client.dialog_ids.local_tag}'),
        ('Call-ID', previous.call_id), ('CSeq', f'{sequence} INVITE'),
        ('Contact', f'<sip:{contact_user}@{media_host}:{port}>'), ('Content-Type', 'application/sdp')]
    image_line = f'a=imageattr:26 {image_attributes}\r\n' if image_attributes else ''
    body = (f'v=0\r\no=- 1 {sequence} IN IP4 127.0.0.1\r\ns=Independent peer camera resume\r\n'
        f'c=IN IP4 {media_host}\r\nt=0 0\r\n'
        f'm=audio {state.peer.phone.rtp_socket.getsockname()[1]} RTP/AVP {state.peer.phone.payload_type}\r\n'
        f'a=rtpmap:{state.peer.phone.payload_type} L16/16000/1\r\na=ptime:10\r\na=sendrecv\r\n'
        f'm=video {state.peer.video_socket.getsockname()[1]} RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\n{image_line}a={direction}\r\n')
    state.peer.phone.transport.sendto(sip.build_request('INVITE', previous.local_uri, headers, body.encode()),
        state.peer.phone.remote)
    async with asyncio.timeout(2):
        while True:
            reply = await replies.get()
            if reply.header('CSeq') == f'{sequence} INVITE' and reply.status_code >= 200:
                break
    ack = [(name, value) for name, value in headers if name not in {'CSeq', 'Content-Type'}]
    ack.append(('CSeq', f'{sequence} ACK'))
    state.peer.phone.transport.sendto(sip.build_request('ACK', previous.local_uri, ack), state.peer.phone.remote)
    await wait_until(lambda: state.client.dialog is not previous or reply.status_code != 200)
    return reply


@pytest.mark.parametrize('media_host', ['127.0.0.1', 'localhost'], ids=['numeric-peer', 'normalized-hostname-peer'])
async def test_remote_camera_resume_readmits_receive_only_video_after_both_off(source_call, monkeypatch, tmp_path, media_host):
    state = source_call
    picker = await retained_both_off(state, monkeypatch)
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    lease, clock = media['rtp_reservation'], media['audio_rtp_source']
    audio = state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)]
    await verify_pcm_only(state)
    used_before_add = set(state.lab.runtime.rtp_port_pool['used'])
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv', image_attributes=
        'send [x=800,y=800,sar=1.0] recv [x=[8:8:800],y=[8:8:800],sar=1.0,q=1.0]',
        media_host=media_host, contact_user='resumed-peer')
    (tmp_path / 'remote-camera-readmission-wire.json').write_text(json.dumps({
        'status': reply.status_code, 'cseq': reply.header('CSeq'), 'answer_sdp': reply.body.decode(),
        'client_formats': [repr(item) for item in state.client.video_formats],
        'client_local_video_port': state.client.local_video_rtp_port}, indent=2))
    assert reply.status_code == 200
    await verify_pcm_only(state)
    assert media['rtp_reservation'] is lease and not lease.released
    assert media['audio_rtp_source'] is clock
    assert state.lab.runtime.media.sessions_for('audio')[(state.call_id, picker.endpoint_id)] is audio
    answer_video = sdp.parse_video_sdp(reply.body)
    assert answer_video is not None and answer_video['media_port'] > 0, reply.body.decode()
    assert answer_video['direction'] == 'recvonly'
    answer_format = sdp.offered_video_formats(reply.body)[0]
    receiver = answer_format.image_attributes.recv.sets[0]
    assert receiver.x.minimum == receiver.x.maximum == receiver.y.minimum == receiver.y.maximum == 800
    assert set(state.lab.runtime.rtp_port_pool['used']) - used_before_add == {int(answer_video['media_port'])}
    assert media['video_rtp_reservation'].ports == (int(answer_video['media_port']),)
    assert state.client.dialog.local_video_direction == media['video_direction'] == 'recvonly'
    from custom_components.voip_stack.local_call_media import ApplicationCallSource
    accepted = state.client.dialog
    assert accepted.remote_rtp_host == accepted.remote_video_rtp_host == '127.0.0.1'
    assert accepted.remote_target_uri == f"sip:resumed-peer@{media_host}:{state.peer.phone.transport.get_extra_info('sockname')[1]}"
    source = media['invite']
    assert source == ApplicationCallSource.from_peer_dialog(accepted, call_id=state.call_id,
        caller=source.caller, target=source.target, trunk_id=source.trunk_id, allow_video=True,
        max_forwards=source.max_forwards, outbound_trunk_id=source.outbound_trunk_id)
    assert source.remote_rtp_host == source.remote_video_rtp_host == '127.0.0.1'
    assert int(sdp.parse_video_sdp(accepted.local_sdp_body)['media_port']) == media['local_video_rtp_port']
    assert media['camera_send_authorized'] is False
    assert _ha_softphone_store(state.lab.hass, picker.endpoint_id)['send_video'] is False
    active = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
    assert active is not None and active.local_rtp_port == int(answer_video['media_port'])
    assert active.can_receive and not active.can_send
    await wait_until(lambda: (state.call_id, picker.endpoint_id) not in state.lab.runtime.media.sessions_for('video'))
    boundary = BrowserBoundary()
    video_ws_view._detach_video_socket(state.lab.hass, active)
    async def run_video():
        owner = MediaWebSocketOwner(websocket=boundary, client_id='new-browser-owner')
        async with async_media_websocket_session(state.lab.runtime.media, state.lab.calls, state.call_id,
                picker.endpoint_id, owner, channel='video', timeout=2, shutdown_event=None,
                pin_client_identity=True, local_bridge=None, publish_state=lambda: None):
            await video_ws_view._run_video_session(state.lab.hass, boundary, active, endpoint_id=picker.endpoint_id)
    state.tasks.append(asyncio.create_task(run_video()))
    await asyncio.wait_for(boundary.ready.wait(), 2)
    jpeg = await _jpeg_frame((800, 800))
    for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=1000, timestamp=900000, ssrc=0x4567):
        await state.lab.hass.loop.sock_sendto(state.peer.video_socket, rtp.build_packet(packet),
            ('127.0.0.1', int(answer_video['media_port'])))
    received = await asyncio.wait_for(boundary.audio.get(), 2)
    assert Image.open(BytesIO(received[6:])).convert('RGB').tobytes() == Image.open(BytesIO(jpeg)).convert('RGB').tobytes()
    video_lease = media['video_rtp_reservation']
    video_sockets = (media['video_rtp_socket'], media['video_rtcp_socket'])
    await state.lab.hass.services.async_call('voip_stack', 'hangup', {
        'device_id': picker.device_id, 'call_id': state.call_id}, blocking=True)
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool['used']
    assert video_lease.released and all(sock.fileno() == -1 for sock in video_sockets)


async def retained_both_off(state, monkeypatch):
    picker = await configured_picker(state)
    native_respond = state.peer.phone.respond
    def reject_browser_video(request, remote, status, body=b''):
        native_respond(request, remote, status,
            body.replace(f'm=video {state.peer.video_socket.getsockname()[1]}'.encode(), b'm=video 0'))
    with monkeypatch.context() as off:
        off.setattr(state.peer.phone, 'respond', reject_browser_video)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': picker.device_id, 'send_video': False}, blocking=True)
    assert state.client.dialog.video_format is None
    assert state.client.local_video_rtp_port == 0 and not state.client.video_formats
    return picker


@pytest.mark.parametrize('failure', ['budget', 'owner', 'descriptor'])
async def test_remote_video_admission_failure_keeps_audio_and_releases_only_staged_video(source_call, monkeypatch, failure):
    from custom_components.voip_stack import browser_dialog_updates
    state = source_call
    await retained_both_off(state, monkeypatch)
    registry = state.lab.calls
    media = registry.resource_for(state.call_id, 'softphone_media')
    original_invite, lease, clock = media['invite'], media['rtp_reservation'], media['audio_rtp_source']
    previous = state.client.dialog
    used = set(state.lab.runtime.rtp_port_pool['used'])
    native = browser_dialog_updates.reserve_sip_video_media
    staged = []
    def reserve(hass, **kwargs):
        if failure == 'budget':
            raise OSError('video budget exhausted')
        result = native(hass, **kwargs)
        staged.append(result)
        # Deliberately bypass legal admission to test the preparation guard.
        # Public source adoption itself obeys this session's intent lock.
        if failure == 'owner':
            registry.transition(state.call_id, owner='successor', state='in_call')
        else:
            registry.take_media(state.call_id)
            registry.attach_media(state.call_id, dict(media))
        return result
    monkeypatch.setattr(browser_dialog_updates, 'reserve_sip_video_media', reserve)
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv')
    assert reply.status_code == 488
    assert state.client.dialog is previous
    assert media['invite'] is original_invite and media['rtp_reservation'] is lease and not lease.released
    assert media['audio_rtp_source'] is clock
    assert set(state.lab.runtime.rtp_port_pool['used']) == used
    assert not registry.get_session(state.call_id).video_intent_lock.locked()
    assert all(reservation.released and rtp_socket.fileno() == rtcp_socket.fileno() == -1
        for reservation, rtp_socket, rtcp_socket in staged)
    assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    await verify_pcm_only(state)


async def test_remote_video_glare_uses_491_without_waiting_for_inverse_lock(source_call, monkeypatch):
    state = source_call
    await retained_both_off(state, monkeypatch)
    session = state.lab.calls.get_session(state.call_id)
    used = set(state.lab.runtime.rtp_port_pool['used'])
    await session.video_intent_lock.acquire()
    try:
        reply = await asyncio.wait_for(remote_video_offer(state, monkeypatch, direction='sendrecv'), 1)
        assert reply.status_code == 491
        assert not state.client._local_offer_lock.locked()
        assert session.video_intent_lock.locked()
        assert set(state.lab.runtime.rtp_port_pool['used']) == used
        await verify_pcm_only(state)
    finally:
        session.video_intent_lock.release()
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv', sequence=58)
    assert reply.status_code == 200 and sdp.parse_video_sdp(reply.body)['direction'] == 'recvonly'


@pytest.mark.parametrize('source_call', [False, True], indirect=True,
    ids=['explicit-receive-disabled', 'direct-receive-enabled'])
async def test_direct_client_keeps_constructed_receive_permission_and_audio_lease(source_call, monkeypatch):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components import voip_stack
    from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.store import config_entry
    state = source_call
    receive = state.client.video_receive_allowed
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id, 'video_enabled': True}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    native_respond = state.peer.phone.respond
    def decline_video(request, remote, status, body=b''):
        native_respond(request, remote, status,
            body.replace(f'm=video {state.peer.video_socket.getsockname()[1]}'.encode(), b'm=video 0'))
    lease, audio = state.client.media_reservation, state.audio
    with monkeypatch.context() as off:
        off.setattr(state.peer.phone, 'respond', decline_video)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': state.endpoint.device_id, 'send_video': False}, blocking=True)
    assert not state.client.video_formats and state.client.video_offer_formats
    assert state.client.video_receive_allowed is receive
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv')
    assert reply.status_code == 200
    video = sdp.parse_video_sdp(reply.body)
    if receive:
        assert video is not None and video['direction'] == 'recvonly'
        active = video_ws_view._active_video_session(state.lab.hass, state.endpoint.endpoint_id)
        assert active.can_receive and not active.can_send
    else:
        assert video is None
    assert state.client.media_reservation is lease and not lease.released
    assert state.lab.runtime.media.sessions_for('audio')[(state.call_id, state.endpoint.endpoint_id)] is audio
    await verify_pcm_only(state)


@pytest.mark.parametrize('change', ['cancel', 'hangup', 'different_generation'])
async def test_staged_remote_video_cleanup_cannot_keep_intent_lock_or_audio_lease_hostage(source_call, monkeypatch, change):
    from custom_components.voip_stack import browser_dialog_updates
    from custom_components.voip_stack.core.media_address import MediaEndpoint
    state = source_call
    picker = await retained_both_off(state, monkeypatch)
    session = state.lab.calls.get_session(state.call_id)
    used = set(state.lab.runtime.rtp_port_pool['used'])
    ready, release = asyncio.Event(), asyncio.Event()
    staged, tasks = [], []
    native_reserve = browser_dialog_updates.reserve_sip_video_media
    def reserve(hass, **kwargs):
        result = native_reserve(hass, **kwargs)
        staged.append(result)
        return result
    async def discover(sockets):
        tasks.append(asyncio.current_task())
        ready.set()
        await release.wait()
        return {name: MediaEndpoint(sock.getsockname()[1], '127.0.0.1', sock.getsockname()[1])
            for name, sock in sockets.items()}
    state.client.media_endpoints = {'audio': MediaEndpoint(state.client.local_rtp_port, '127.0.0.1', state.client.local_rtp_port)}
    monkeypatch.setattr(browser_dialog_updates, 'reserve_sip_video_media', reserve)
    monkeypatch.setattr(state.client, 'discover_media_sockets', discover)
    request = asyncio.create_task(remote_video_offer(state, monkeypatch, direction='sendrecv'))
    try:
        await asyncio.wait_for(ready.wait(), 2)
        assert session.video_intent_lock.locked()
        if change == 'cancel':
            # Cancel the existing dispatcher-owned preparation task, before 200.
            tasks[0].cancel()
            await asyncio.gather(tasks[0], return_exceptions=True)
            assert state.lab.calls.get_session(state.call_id).live
            assert set(state.lab.runtime.rtp_port_pool['used']) == used
            await verify_pcm_only(state)
        else:
            await asyncio.wait_for(state.lab.hass.services.async_call('voip_stack', 'hangup', {
                'device_id': picker.device_id, 'call_id': state.call_id}, blocking=True), 2)
            await wait_until(lambda: not state.lab.calls.sessions)
            assert not state.lab.runtime.rtp_port_pool['used']
            if change == 'different_generation':
                state.peer.video_port, state.peer.direction = 0, 'inactive'
                await state.lab.hass.services.async_call('voip_stack', 'call', {
                    'device_id': picker.device_id, 'destination': 'bedroom0', 'media_client_id': 'new-browser-owner',
                    'send_video': False, 'receive_video': True}, blocking=True)
                await wait_until(lambda: (endpoint := state.lab.runtime.endpoints.get(picker.endpoint_id))
                    and endpoint.active_call_id and endpoint.active_call_id != state.call_id
                    and state.lab.calls.sip_client_for(endpoint.active_call_id).dialog is not None)
                successor_id = state.lab.runtime.endpoints.get(picker.endpoint_id).active_call_id
                successor = state.lab.calls.sip_client_for(successor_id)
                assert successor is not state.client and successor.dialog is not None
                assert _ha_softphone_store(state.lab.hass, picker.endpoint_id)['call_id'] == successor_id
                assert state.client.dialog is None
        assert not session.video_intent_lock.locked()
        assert all(reservation.released and rtp_socket.fileno() == rtcp_socket.fileno() == -1
            for reservation, rtp_socket, rtcp_socket in staged)
    finally:
        release.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize('direction,expected', [('sendonly', 'recvonly'), ('recvonly', 'inactive')])
async def test_remote_video_readmission_respects_direction_without_granting_local_camera(source_call, monkeypatch,
        direction, expected):
    state = source_call
    picker = await retained_both_off(state, monkeypatch)
    reply = await remote_video_offer(state, monkeypatch, direction=direction)
    assert reply.status_code == 200 and sdp.parse_video_sdp(reply.body)['direction'] == expected
    media = state.lab.calls.resource_for(state.call_id, 'softphone_media')
    assert media['video_direction'] == state.client.dialog.local_video_direction == expected
    assert media['camera_send_authorized'] is False
    active = video_ws_view._active_video_session(state.lab.hass, picker.endpoint_id)
    assert active.local_direction == expected and not active.can_send
    assert active.can_receive is (expected == 'recvonly')
    await verify_pcm_only(state)


@pytest.mark.parametrize('policy', ['no_formats', 'account_disabled', 'global_disabled'])
async def test_initial_audio_only_policy_never_gains_video_from_remote_offer(source_call, monkeypatch, policy):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components import voip_stack
    from custom_components.voip_stack import audio_ws_view, browser_dialog_updates
    from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.store import config_entry
    state = source_call
    await state.lab.hass.services.async_call('voip_stack', 'hangup', {
        'device_id': state.endpoint.device_id, 'call_id': state.call_id}, blocking=True)
    await wait_until(lambda: not state.lab.calls.sessions)
    entry = config_entry(state.lab.hass)
    global_video = policy != 'global_disabled'
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: global_video, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.runtime.transport_config.update({CONF_SIP_VIDEO: global_video, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id,
              'video_enabled': policy != 'account_disabled'}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': state.endpoint.device_id, 'send_video': False}, blocking=True)
    # A fresh UA dialog has no previous video endpoint to retarget.
    state.peer.video_port, state.peer.direction = 0, 'inactive'
    native_respond = state.peer.phone.respond
    def matching_sections(request, remote, status, body=b''):
        if sdp.parse_video_sdp(request.body) is None:
            body = body.split(b'm=video', 1)[0]
        native_respond(request, remote, status, body)
    monkeypatch.setattr(state.peer.phone, 'respond', matching_sections)
    await state.lab.hass.services.async_call('voip_stack', 'call', {
        'device_id': state.endpoint.device_id, 'destination': 'bedroom0', 'media_client_id': 'sequence-browser-owner',
        'send_video': False, 'receive_video': policy != 'no_formats'}, blocking=True)
    await wait_until(lambda: (endpoint := state.lab.runtime.endpoints.get(state.endpoint.endpoint_id))
        and endpoint.active_call_id and state.lab.calls.sip_client_for(endpoint.active_call_id).dialog is not None)
    state.call_id = state.lab.runtime.endpoints.get(state.endpoint.endpoint_id).active_call_id
    state.client = state.lab.calls.sip_client_for(state.call_id)
    assert not state.client.video_offer_formats and not state.client.video_receive_allowed
    await wait_until(lambda: audio_ws_view._active_softphone_media_session(state.lab.hass, state.endpoint.endpoint_id) is not None)
    state.audio = audio_ws_view._active_softphone_media_session(state.lab.hass, state.endpoint.endpoint_id)
    state.client.audio_rtp_socket = None
    state.boundary = BrowserBoundary()
    state.tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(state.lab.hass, state.boundary,
        state.audio, endpoint_id=state.endpoint.endpoint_id)))
    await asyncio.wait_for(state.boundary.ready.wait(), 2)
    used = set(state.lab.runtime.rtp_port_pool['used'])
    def forbidden(_hass):
        pytest.fail('Disabled initial media policy must not allocate video')
    monkeypatch.setattr(browser_dialog_updates, 'reserve_sip_video_media', forbidden)
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv')
    assert reply.status_code == 200 and sdp.parse_video_sdp(reply.body) is None
    assert state.client.dialog.video_format is None
    assert not state.client.video_offer_formats and not state.client.video_receive_allowed
    assert set(state.lab.runtime.rtp_port_pool['used']) == used
    await verify_pcm_only(state)
    if policy in {'account_disabled', 'global_disabled'}:
        offers_before = len(state.peer.events)
        await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
            'device_id': state.endpoint.device_id, 'send_video': True}, blocking=True)
        assert len(state.peer.events) == offers_before
        assert state.client.dialog.video_format is None
        assert not state.client.video_offer_formats and not state.client.video_receive_allowed
        await verify_pcm_only(state)


@pytest.mark.parametrize('apply_before_offer', [True, False], ids=['constructed-trunk-policy', 'resolved-leg-policy'])
async def test_explicit_empty_video_codec_policy_never_creates_admission_defaults(apply_before_offer):
    from custom_components.voip_stack.sip_client import SipCallClient
    from custom_components.voip_stack.core.codec_policy import CodecPolicy
    from custom_components.voip_stack.core.audio_format import AudioFormat
    client = SipCallClient(local_ip='127.0.0.1', local_name='policy-controlled-peer', local_sip_port=0,
        local_rtp_port=41000, supported_formats=[AudioFormat(16000, 's16le', 1, 20)],
        local_video_rtp_port=43000, video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding='JPEG'),), video_direction='sendrecv',
        codec_policy=CodecPolicy(video=()) if apply_before_offer else None)
    try:
        if not apply_before_offer:
            client.set_codec_policy(CodecPolicy(video=()))
        assert not client.video_formats and not client.video_offer_formats
        assert client.video_receive_allowed is False
    finally:
        await client.close()


@pytest.mark.parametrize('reject_off', [False, True], ids=['keep-inactive-stream', 'decline-stream-port-zero'])
async def test_public_local_camera_cycle_never_grants_initially_disabled_receive(source_call, monkeypatch, reject_off):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components import voip_stack
    from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.store import config_entry
    state = source_call
    assert state.client.video_receive_allowed is False
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id, 'video_enabled': True}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    original_clock, original_transport = state.audio.rtp_source, state.audio.handoff_transport
    native_respond = state.peer.phone.respond
    def respond(request, remote, status, body=b''):
        if reject_off:
            body = body.replace(f'm=video {state.peer.video_socket.getsockname()[1]}'.encode(), b'm=video 0')
        native_respond(request, remote, status, body)
    observations = []
    for enabled in (False, True):
        with monkeypatch.context() as choice:
            if not enabled:
                choice.setattr(state.peer.phone, 'respond', respond)
            await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
                'device_id': state.endpoint.device_id, 'send_video': enabled}, blocking=True)
        active = video_ws_view._active_video_session(state.lab.hass, state.endpoint.endpoint_id)
        observations.append((state.peer.events[-1]['direction'], state.client.dialog.local_video_direction,
            active.can_receive if active is not None else False))
        assert state.client.video_receive_allowed is False
        assert state.audio.rtp_source is original_clock and state.audio.handoff_transport is original_transport
        await verify_pcm_only(state)
        if reject_off and not enabled:
            # Port-zero removed the UA stream; its old endpoint is no longer
            # a live retarget constraint for the later explicit camera offer.
            state.peer.video_port, state.peer.direction = 0, 'inactive'
    assert observations == [('inactive', 'inactive', False), ('sendonly', 'sendonly', False)]
    reply = await remote_video_offer(state, monkeypatch, direction='sendonly')
    assert reply.status_code == 200
    answer = sdp.parse_video_sdp(reply.body)
    assert answer is None or answer['direction'] == 'inactive'
    assert state.client.video_receive_allowed is False
    active = video_ws_view._active_video_session(state.lab.hass, state.endpoint.endpoint_id)
    assert active is None or not active.can_receive
    await verify_pcm_only(state)
