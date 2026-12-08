"""A peer may resume video after both cameras negotiated an audio-only call."""

import asyncio
import json
from io import BytesIO
import pytest
from PIL import Image
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import sip, sdp, rtp, video_rtp
from custom_components.voip_stack.ha.presentation.browser_phone_data import _browser_phone_store
from custom_components.voip_stack.ha.web.media_ws_session import async_media_websocket_session as async_media_websocket_session
from custom_components.voip_stack.ha.web.websocket_owner import MediaWebSocketOwner as MediaWebSocketOwner
from .test_parked_camera_resume_ha import configured_picker, verify_pcm_only, audio_identity, remote_video_contract
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call,
    lab as lab,
    custom_integrations as custom_integrations,
    wait_until,
)
from .test_bridge_video_framerate_wire_ha import _jpeg_frame
from .native_video_test_inputs import document_media, native_relation, current_audio, current_video, replace_document_media, originate_document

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
    media = document_media(state)
    identity = audio_identity(state)
    source_video = native_relation(state).remote_owner.video
    video_fds = (source_video.rtp_socket.fileno(), source_video.rtcp_socket.fileno())
    audio = current_audio(state)
    await verify_pcm_only(state)
    used_before_add = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv', image_attributes=
        'send [x=800,y=800,sar=1.0] recv [x=[8:8:800],y=[8:8:800],sar=1.0,q=1.0]',
        media_host=media_host, contact_user='resumed-peer')
    (tmp_path / 'remote-camera-readmission-wire.json').write_text(json.dumps({
        'status': reply.status_code, 'cseq': reply.header('CSeq'), 'answer_sdp': reply.body.decode(),
        'client_formats': [repr(item) for item in state.client.video_formats],
        'client_local_video_port': state.client.local_video_rtp_port}, indent=2))
    assert reply.status_code == 200
    await verify_pcm_only(state)
    assert audio_identity(state) == identity and not identity[-1].released
    assert current_audio(state).frame_audio is audio.frame_audio
    answer_video = sdp.parse_video_sdp(reply.body)
    assert answer_video is not None and answer_video['media_port'] > 0, reply.body.decode()
    assert answer_video['direction'] == 'recvonly'
    answer_format = sdp.offered_video_formats(reply.body)[0]
    receiver = answer_format.image_attributes.recv.sets[0]
    assert receiver.x.minimum == receiver.x.maximum == receiver.y.minimum == receiver.y.maximum == 800
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == used_before_add
    assert int(answer_video['media_port']) == source_video.local_port
    assert (source_video.rtp_socket.fileno(), source_video.rtcp_socket.fileno()) == video_fds
    assert not source_video.lease.released
    assert state.client.dialog.local_video_direction == media['video_direction'] == 'recvonly'
    accepted = state.client.dialog
    assert accepted.remote_rtp_host == accepted.remote_video_rtp_host == '127.0.0.1'
    assert accepted.remote_target_uri == f"sip:resumed-peer@{media_host}:{state.peer.phone.transport.get_extra_info('sockname')[1]}"
    assert identity[0].contract.remote_rtp_port == accepted.remote_rtp_port
    assert media['camera_send_authorized'] is False
    assert 'send_video' not in _browser_phone_store(state.lab.hass, picker.endpoint_id)
    active = native_relation(state).component.codec
    assert active.media_stream is source_video
    assert active.can_receive and not active.can_send
    assert active.generation_updates.state.applied_media_generation == active.media_generation
    boundary = state.video_boundary
    jpeg = await _jpeg_frame((800, 800))
    for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=1000, timestamp=900000, ssrc=0x4567):
        await state.lab.hass.loop.sock_sendto(state.peer.video_socket, rtp.build_packet(packet),
            ('127.0.0.1', int(answer_video['media_port'])))
    received = await asyncio.wait_for(boundary.audio.get(), 2)
    assert Image.open(BytesIO(received[6:])).convert('RGB').tobytes() == Image.open(BytesIO(jpeg)).convert('RGB').tobytes()
    video_lease = source_video.lease
    video_sockets = (source_video.rtp_socket, source_video.rtcp_socket)
    await state.lab.hass.services.async_call('voip_stack', 'hangup', {
        'device_id': picker.device_id, 'call_id': state.call_id}, blocking=True)
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    assert video_lease.released and all(sock.fileno() == -1 for sock in video_sockets)


async def retained_both_off(state, monkeypatch):
    picker = await configured_picker(state)
    before = len(state.peer.events)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': picker.device_id, 'send_video': False}, blocking=True)
    assert len(state.peer.events) == before
    # The independent peer withdraws its own stream. Local camera consent
    # alone does not erase the already accepted SIP capability.
    await remote_video_contract(state, monkeypatch, video=False)
    assert state.client.dialog.video_format is None
    stream = state.lab.calls.get_leg_media(state.call_id, state.client.dialog.call_id).video
    assert state.client.local_video_rtp_port == stream.local_port
    assert stream.rtp_socket.fileno() >= 0 and stream.rtcp_socket.fileno() >= 0
    assert not stream.lease.released
    assert "m=video 0 " in state.client.dialog.local_sdp_body
    return picker


@pytest.mark.parametrize('failure', ['budget', 'owner', 'descriptor'])
async def test_remote_video_admission_failure_keeps_audio_and_releases_only_staged_video(source_call, monkeypatch, failure):
    from custom_components.voip_stack.drivers.ws.frame_sip_video import _FrameGeneration
    state = source_call
    await retained_both_off(state, monkeypatch)
    registry = state.lab.calls
    media = document_media(state)
    original_invite, identity = state.client.dialog, audio_identity(state)
    previous = state.client.dialog
    used = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    relation = native_relation(state)
    component = relation.component
    native = _FrameGeneration.prepare
    staged = []

    async def prepare(self, *args, **kwargs):
        if failure == 'budget':
            raise ValueError('video processing budget exhausted')
        result = await native(self, *args, **kwargs)
        staged.append(result)
        if failure == 'owner':
            registry.get_session(state.call_id).install_conversation_control('successor')
        else:
            replace_document_media(state, media, dict(media))
        return result

    monkeypatch.setattr(_FrameGeneration, 'prepare', prepare)
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv')
    assert reply.status_code == 488
    assert state.client.dialog is previous
    assert state.client.dialog is original_invite
    assert audio_identity(state) == identity and not identity[-1].released
    assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == used
    assert not registry.get_session(state.call_id).video_intent_lock.locked()
    assert all(plan.released for plan in staged)
    assert not relation.remote_owner.video.closed
    assert relation.remote_owner.video.attachment.owner is component.codec
    assert not any(request.method == 'BYE' for request in state.peer.phone.requests)
    await verify_pcm_only(state)


async def test_remote_video_glare_uses_491_without_waiting_for_inverse_lock(source_call, monkeypatch):
    state = source_call
    await retained_both_off(state, monkeypatch)
    session = state.lab.calls.get_session(state.call_id)
    used = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    await session.video_intent_lock.acquire()
    try:
        reply = await asyncio.wait_for(remote_video_offer(state, monkeypatch, direction='sendrecv'), 1)
        assert reply.status_code == 491
        assert not state.client._local_offer_lock.locked()
        assert session.video_intent_lock.locked()
        assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == used
        await verify_pcm_only(state)
    finally:
        session.video_intent_lock.release()
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv', sequence=58)
    assert reply.status_code == 200 and sdp.parse_video_sdp(reply.body)['direction'] == 'recvonly'


@pytest.mark.parametrize('source_call', [False, True], indirect=True,
    ids=['explicit-receive-disabled', 'direct-receive-enabled'])
async def test_direct_client_keeps_constructed_receive_permission_and_audio_lease(source_call, monkeypatch):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.ha.configuration.store import config_entry
    state = source_call
    receive = state.client.video_receive_allowed
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id, 'video_enabled': True}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    identity, audio = audio_identity(state), state.audio
    initial_audio = identity[0].contract
    offers = len(state.peer.events)
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': state.endpoint.device_id, 'send_video': False}, blocking=True)
    assert len(state.peer.events) == offers
    await remote_video_contract(state, monkeypatch, video=False)
    assert audio_identity(state)[0] is identity[0]
    identity = audio_identity(state)
    initial_audio = identity[0].contract
    assert state.client.dialog.video_format is None and state.client.video_offer_formats
    assert state.client.video_receive_allowed is receive
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv')
    assert reply.status_code == 200
    video = sdp.parse_video_sdp(reply.body)
    if receive:
        assert video is not None and video['direction'] == 'recvonly'
        active = current_video(state)
        assert active.port.document_can_receive and not active.port.document_can_send
    else:
        assert video is None
    # The independent offer changes the maximum receive packet duration.
    # Its decoder must adopt that contract while retaining the leg, encoder,
    # sender, transport pair and lease. A camera-only update above retained
    # the receiver too because its complete audio contract was unchanged.
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    accepted_audio = audio_contract_from_negotiated(state.client.dialog)
    current = audio_identity(state)
    assert current[0] is identity[0] and current[2:] == identity[2:]
    assert current[1] is identity[1] and not identity[-1].released
    assert current[0].contract == accepted_audio
    assert current[1].selected_format == accepted_audio.recv_format
    assert current[1].accepted_formats == accepted_audio.recv_formats
    assert accepted_audio.recv_format.max_frame_ms == 384
    assert initial_audio.recv_format.max_frame_ms == 384
    assert current_audio(state).frame_audio is audio.frame_audio
    await verify_pcm_only(state)


@pytest.mark.parametrize('change', ['cancel', 'hangup', 'different_generation'])
async def test_staged_remote_video_cleanup_cannot_keep_intent_lock_or_audio_lease_hostage(source_call, monkeypatch, change):
    from custom_components.voip_stack.drivers.ws.frame_sip_video import _FrameGeneration
    state = source_call
    picker = await retained_both_off(state, monkeypatch)
    session = state.lab.calls.get_session(state.call_id)
    used = set(state.lab.runtime.rtp_port_pool.snapshot().used_ports)
    identity = audio_identity(state)
    ready, release = asyncio.Event(), asyncio.Event()
    tasks = []
    native_prepare = _FrameGeneration.prepare

    async def prepare(self, *args, **kwargs):
        tasks.append(asyncio.current_task())
        ready.set()
        await release.wait()
        return await native_prepare(self, *args, **kwargs)

    monkeypatch.setattr(_FrameGeneration, 'prepare', prepare)
    request = asyncio.create_task(remote_video_offer(state, monkeypatch, direction='sendrecv'))
    try:
        await asyncio.wait_for(ready.wait(), 2)
        assert session.video_intent_lock.locked()
        if change == 'cancel':
            # Cancel the existing dispatcher-owned preparation task, before 200.
            tasks[0].cancel()
            await asyncio.gather(tasks[0], return_exceptions=True)
            assert state.lab.calls.get_session(state.call_id).live
            assert set(state.lab.runtime.rtp_port_pool.snapshot().used_ports) == used
            await verify_pcm_only(state)
        else:
            await asyncio.wait_for(state.lab.hass.services.async_call('voip_stack', 'hangup', {
                'device_id': picker.device_id, 'call_id': state.call_id}, blocking=True), 2)
            await wait_until(lambda: not state.lab.calls.sessions)
            assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
            if change == 'different_generation':
                state.peer.video_port, state.peer.direction = 0, 'inactive'
                old_client = state.client
                successor = await originate_document(state, picker, "new-browser-owner",
                    send_video=False, receive_video=True)
                assert successor is not old_client and successor.dialog is not None
                assert _browser_phone_store(state.lab.hass, picker.endpoint_id)['call_id'] == state.call_id
                assert old_client.dialog is None
        assert not session.video_intent_lock.locked()
        if change == 'cancel':
            assert audio_identity(state) == identity
        else:
            assert identity[0].closed and identity[-1].released
    finally:
        release.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize('direction,expected', [('sendonly', 'recvonly'), ('recvonly', 'inactive')])
async def test_remote_video_readmission_respects_direction_without_granting_local_camera(source_call, monkeypatch,
        direction, expected):
    state = source_call
    _retained_picker = await retained_both_off(state, monkeypatch)
    reply = await remote_video_offer(state, monkeypatch, direction=direction)
    assert reply.status_code == 200 and sdp.parse_video_sdp(reply.body)['direction'] == expected
    media = document_media(state)
    assert media['video_direction'] == state.client.dialog.local_video_direction == expected
    assert media['camera_send_authorized'] is False
    port = native_relation(state).component.frames
    assert port.direction == expected and not port.document_can_send
    assert port.document_can_receive is (expected == 'recvonly')
    await verify_pcm_only(state)


@pytest.mark.parametrize('policy', ['no_formats', 'account_disabled', 'global_disabled'])
async def test_initial_audio_only_policy_never_gains_video_from_remote_offer(source_call, monkeypatch, policy):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.ha.configuration.store import config_entry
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
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    sync_registry_from_entry(state.lab.hass, entry)
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    with pytest.raises(ServiceValidationError, match='active browser client'):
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
    from .test_owned_video_hold_sequence_ha import HeldEndpointPeer
    native_finish = state.peer.finish
    def finish(request, remote, port, direction, status):
        if not sdp.offered_video_formats(request.body):
            return HeldEndpointPeer.finish(state.peer, request, remote, port, direction, status)
        return native_finish(request, remote, port, direction, status)
    monkeypatch.setattr(state.peer, "finish", finish)

    await originate_document(state, state.endpoint, "sequence-browser-owner",
        send_video=False, receive_video=policy != "no_formats")
    assert not state.client.video_offer_formats and not state.client.video_receive_allowed
    pool = state.lab.runtime.rtp_port_pool
    allocation_before = pool.snapshot()
    dialog_id = state.client.dialog_ids.call_id
    owner = state.lab.calls.get_leg_media(state.call_id, dialog_id)
    stream = owner.audio.stream
    rtp, rtcp, lease = stream.rtp_transport, stream.rtcp_transport, stream.lease
    reply = await remote_video_offer(state, monkeypatch, direction='sendrecv')
    assert reply.status_code == 200 and sdp.parse_video_sdp(reply.body) is None
    assert state.client.dialog.video_format is None
    assert not state.client.video_offer_formats and not state.client.video_receive_allowed
    allocation_after = pool.snapshot()
    assert allocation_after.next_port == allocation_before.next_port
    assert allocation_after.used_ports == allocation_before.used_ports
    assert state.lab.calls.get_leg_media(state.call_id, dialog_id).audio.stream is stream
    assert stream.rtp_transport is rtp
    assert stream.rtcp_transport is rtcp
    assert stream.lease is lease and not lease.released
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
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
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
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.ha.configuration.store import config_entry
    state = source_call
    assert state.client.video_receive_allowed is False
    entry = config_entry(state.lab.hass)
    state.lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    state.lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type='phone', title=state.endpoint.name, unique_id='phone:' + state.endpoint.endpoint_id,
        data={'kind': 'browser', 'name': state.endpoint.name, 'username': state.endpoint.endpoint_id, 'video_enabled': True}))
    state.lab.hass.services.async_register('voip_stack', 'set_send_video', voip_stack._handle_set_send_video_service)
    original_clock, original_transport = state.audio.frame_audio, state.source_leg.media.audio.stream.rtp_transport
    before = len(state.peer.events)
    previous_dialog = state.client.dialog
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': state.endpoint.device_id, 'send_video': False}, blocking=True)
    assert len(state.peer.events) == before and state.client.dialog is previous_dialog
    assert current_video(state) is None
    assert state.client.video_receive_allowed is False
    await verify_pcm_only(state)
    if reject_off:
        await remote_video_contract(state, monkeypatch, video=False)
        assert state.client.dialog.video_format is None
    await state.lab.hass.services.async_call('voip_stack', 'set_send_video', {
        'device_id': state.endpoint.device_id, 'send_video': True}, blocking=True)
    assert state.client.video_receive_allowed is False
    assert len(state.peer.events) == before + int(reject_off)
    active = current_video(state)
    assert active is not None and active.port.direction == 'sendonly'
    assert not active.port.document_can_receive
    assert state.audio.frame_audio is original_clock
    assert state.source_leg.media.audio.stream.rtp_transport is original_transport
    await verify_pcm_only(state)
    reply = await remote_video_offer(state, monkeypatch, direction='sendonly')
    assert reply.status_code == 200
    answer = sdp.parse_video_sdp(reply.body)
    assert answer is None or answer['direction'] == 'inactive'
    assert state.client.video_receive_allowed is False
    active = current_video(state)
    assert active is None or not active.port.document_can_receive
    await verify_pcm_only(state)
