"""A replacement SIP phone owns its video intent independently of an old card."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from collections import defaultdict
import json
from dataclasses import replace

import pytest

from custom_components.voip_stack import audio_ws_view, video_ws_view
from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.sip_listener import SipInviteResult
from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
from custom_components.voip_stack.store import config_entry
from tests.test_local_video_parking_ha import Browser
from tests.test_sip_phone_transfers_ha import (
    assert_h264_color_bars, assert_peer_audio_tones, registered_phones as registered_phones,
)
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks
from tests.test_source_video_updates_ha import source_uac as source_uac

pytestmark = pytest.mark.ha


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('registered_phones', [{'video': ('transfer_a', 'transfer_b'),
    'h264_profile_level_id': '42c01f'}], indirect=True)
@pytest.mark.parametrize('source_intent', ['sendrecv', 'sendonly', 'accepted-then-rejected'])
@pytest.mark.parametrize('source_role', ['uas', 'uac'])
async def test_replacement_video_phone_does_not_inherit_old_card_camera_off(
    registered_phones, trunks, monkeypatch, tmp_path, source_intent, source_role,
):
    from custom_components.voip_stack import softphone_originate
    from custom_components.voip_stack.sip_leg_control import inbound_server as _inbound_server
    from custom_components.voip_stack.roster import RosterEntry, dump_roster_json
    from unittest.mock import AsyncMock

    runtime = trunks
    source, video_picker, audio_picker = registered_phones
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        'parking': {**entry.data['parking'], 'enabled': True}})
    runtime.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    browser = PhoneEndpoint(endpoint_id='video-intent-browser', username='video_intent_browser',
        name='Video intent browser', device_id='video-intent-browser-device',
        kind=EndpointKind.BROWSER, availability='available', capabilities=frozenset({'audio', 'video', 'dtmf'}))
    runtime.runtime.endpoints.register(browser)
    runtime.roster.append(RosterEntry(browser.name,
        metadata={'local_ha': True, 'endpoint_id': browser.endpoint_id}))
    runtime.hass.states.async_set('sensor.voip_phonebook', 'ready', {'roster_json': dump_roster_json(runtime.roster)})
    monkeypatch.setattr(softphone_originate, '_ha_advertise_host', AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr(softphone_originate, '_resolve_target_device', AsyncMock(return_value=None))
    captured = defaultdict(list)
    native_activate = SipVideoRtpRelay.activate

    class CaptureTransport:
        def __init__(self, transport, key):
            self.transport, self.key = transport, key
        def sendto(self, raw, address):
            if len(captured[self.key]) < 1024:
                captured[self.key].append(bytes(raw))
            self.transport.sendto(raw, address)
        def __getattr__(self, name):
            return getattr(self.transport, name)

    def capture_activate(relay):
        native_activate(relay)
        for key, transport in tuple(relay._transports.items()):
            if not key[1] and not isinstance(transport, CaptureTransport):
                relay._transports[key] = CaptureTransport(transport, key[0])

    monkeypatch.setattr(SipVideoRtpRelay, 'activate', capture_activate)
    tasks, writers, evidence = [], [], {}
    call_id = ''

    async def wait_for(predicate, timeout=6):
        async with asyncio.timeout(timeout):
            while not predicate():
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)

    try:
        if source_role == 'uas':
            initial = 'sendonly' if source_intent == 'sendonly' else 'sendrecv'
            await asyncio.to_thread(source.command,
                f'/dialdir sip:video_intent_browser@127.0.0.1:{runtime.runtime.transport_config["sip_port"]} audio=sendrecv video={initial}')
            await wait_for(lambda: runtime.runtime.endpoints.get(browser.endpoint_id).active_call_id)
            await runtime.hass.services.async_call('voip_stack', 'answer', {'device_id': browser.device_id,
                'media_client_id': 'video-intent-card', 'send_video': False}, blocking=True)
        else:
            await runtime.hass.services.async_call('voip_stack', 'call', {'device_id': browser.device_id,
                'destination': 'transfer_a', 'media_client_id': 'video-intent-card', 'send_video': False}, blocking=True)
        call_id = runtime.runtime.endpoints.get(browser.endpoint_id).active_call_id
        await wait_for(lambda: runtime.calls.get_session(call_id).state == 'in_call')
        session = runtime.calls.get_session(call_id)
        original_generation = session.generation
        source_client = runtime.calls.sip_client_for(call_id)
        source_server, _ = _inbound_server(runtime.runtime, call_id)
        source_endpoint = (next(endpoint for endpoint in source_server._dialog_endpoints()
            if call_id in endpoint.active_dialogs) if source_client is None else None)
        def source_dialog():
            return source_client.dialog if source_client is not None else source_server.invite_for_call(call_id)
        def peer_offer():
            return source_client.dialog.peer_offer_sdp if source_client is not None else source_server.peer_offer_for_call(call_id)
        if source_role == 'uas':
            active = source_endpoint.active_dialogs[call_id]
            evidence['source_initial_offer'] = active.request.body.decode()
            evidence['browser_initial_answer'] = active.answer_sdp
            assert sdp.parse_video_sdp(active.request.body)['direction'] == initial
            assert sdp.parse_video_sdp(active.answer_sdp)['direction'] == 'recvonly'
            assert peer_offer() == active.request.body
        else:
            assert peer_offer() is None
        if source_intent == 'accepted-then-rejected' or (source_role == 'uac' and source_intent == 'sendonly'):
            previous = source_dialog()
            await asyncio.to_thread(source.command, '/videodir sendonly')
            await wait_for(lambda: source_dialog() is not previous and source_dialog().video_format.direction == 'sendonly')
            accepted_offer = peer_offer()
            assert sdp.parse_video_sdp(accepted_offer)['direction'] == 'sendonly'
            if source_intent == 'accepted-then-rejected':
                owner = source_endpoint if source_endpoint is not None else source_client
                rejected = []
                async def reject_offer(previous, updated, method):
                    rejected.append(updated)
                    return SipInviteResult(488, 'Not Acceptable Here') if source_role == 'uas' else None
                with monkeypatch.context() as fault:
                    fault.setattr(owner, 'on_media_update', reject_offer)
                    await asyncio.to_thread(source.command, '/videodir sendrecv')
                    await wait_for(lambda: rejected)
                assert peer_offer() is accepted_offer
                evidence['rejected_remote_offer'] = True
        accepted_offer = peer_offer()
        evidence['accepted_peer_offer_before_hold'] = accepted_offer.decode() if accepted_offer is not None else None
        audio = audio_ws_view._active_softphone_media_session(runtime.hass, browser.endpoint_id)
        video = video_ws_view._active_video_session(runtime.hass, browser.endpoint_id)
        assert video is not None and not video.can_send and video.can_receive
        if source_client is not None:
            source_client.audio_rtp_socket = None
        video_ws_view._bind_video_stream(runtime.hass, video)
        audio_writer, video_writer = Browser(), Browser()
        writers.extend((audio_writer, video_writer))
        tasks.append(asyncio.create_task(audio_ws_view._run_audio_session(runtime.hass, audio_writer, audio,
            endpoint_id=browser.endpoint_id)))
        tasks.append(asyncio.create_task(video_ws_view._run_video_session(runtime.hass, video_writer, video,
            endpoint_id=browser.endpoint_id)))
        await asyncio.wait_for(audio_writer.frames.get(), 2)
        assert len(await asyncio.wait_for(video_writer.frames.get(), 6)) > 6
        await runtime.hass.services.async_call('voip_stack', 'park', {'device_id': browser.device_id}, blocking=True)
        await asyncio.wait_for(asyncio.gather(*tasks), 3)
        lot = get_parking_lot(runtime.hass)
        await asyncio.to_thread(audio_picker.dial, '701')
        await wait_for(lambda: not lot.calls)
        relay = runtime.calls.resource_for(call_id, 'relay')
        await wait_for(lambda: relay.left_tx_packets > 30 and relay.right_tx_packets > 30)
        await asyncio.to_thread(audio_picker.command,
            f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
        await wait_for(lambda: '701' in lot.calls and not runtime.runtime.endpoints.get('transfer_c').active_call_id)
        application = runtime.calls.resource_for(call_id, 'parking')
        held = application.media.video_hold
        assert held is not None and held.current
        retained_stream = held.stream
        retained_fds = (retained_stream.rtp_socket.fileno(), retained_stream.rtcp_socket.fileno())
        assert peer_offer() is accepted_offer
        before = {side: len(captured[side]) for side in ('left', 'right')}
        await asyncio.to_thread(video_picker.dial, '701')
        await wait_for(lambda: not lot.calls)
        relay = runtime.calls.resource_for(call_id, 'relay')
        expected = 'sendrecv' if source_intent == 'sendrecv' else 'sendonly'
        picker_wire = runtime.calls.bridge_link_for(call_id)
        picker_server, _ = _inbound_server(runtime.runtime, picker_wire)
        picker_active = next(endpoint.active_dialogs[picker_wire] for endpoint in picker_server._dialog_endpoints()
            if picker_wire in endpoint.active_dialogs)
        picker_answer = picker_active.answer_sdp
        evidence.update(call_id=call_id, generation=session.generation, source_role=source_role,
            source_intent=source_intent, final_source_direction=source_dialog().video_format.direction,
            final_source_offer=(source_client.dialog.local_sdp_body if source_client is not None
                else source_endpoint.active_dialogs[call_id].local_sdp_body),
            picker_answer=picker_answer, video_source=repr(held.leg.peer))
        (tmp_path / 'intent-wire.json').write_text(json.dumps(evidence, indent=2) + '\n')
        assert source_dialog().video_format.direction == expected
        assert sdp.parse_video_sdp(picker_answer)['direction'] == expected
        assert peer_offer() is accepted_offer
        await wait_for(lambda: len(captured['right']) >= before['right'] + 30
            and (source_intent != 'sendrecv' or len(captured['left']) >= before['left'] + 30), timeout=7)
        for side in ('left', 'right') if source_intent == 'sendrecv' else ('right',):
            await asyncio.to_thread(assert_h264_color_bars, captured[side][before[side]:], tmp_path / f'new-picker-{side}.h264')
        if source_intent != 'sendrecv':
            assert relay.video_relay.left_tx_packets == 0
        assert relay.video_relay.left_stream is retained_stream
        assert (retained_stream.rtp_socket.fileno(), retained_stream.rtcp_socket.fileno()) == retained_fds
        assert session.generation == original_generation and source.read().count('Call established') == 1
        await asyncio.to_thread(video_picker.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not lot.calls and not runtime.runtime.rtp_port_pool['used']
        for peer in registered_phones:
            await asyncio.to_thread(peer.close)
        assert_peer_audio_tones(tmp_path, (('transfer_a', 550), ('transfer_b', 450)))
    finally:
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, 'test_done'))
        for writer in writers:
            writer.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert not runtime.runtime.rtp_port_pool.get('used')


async def test_accepted_peer_offer_ends_with_its_uac_dialog(lab, source_uac, monkeypatch):
    from custom_components.voip_stack.bridge_media_updates import BridgeMediaUpdateBinder
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.audio_media_leg import acquire_audio_leg, acquire_client_audio
    from custom_components.voip_stack.media_ports import RtpPortReservation, attach_leg_media
    from custom_components.voip_stack.sip_bridge import acquire_leg_video, dialog_video_rtp_peer
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay

    client, peer = source_uac
    hass, calls = lab.hass, lab.calls
    previous = client.dialog
    original_id = previous.call_id
    assert previous.peer_offer_sdp is None
    calls.upsert(original_id, state='in_call', owner='bridge', source_endpoint_id='bedroom0', dest_endpoint_id='bedroom1')
    calls.attach_sip_client(original_id, original_id, client, role='caller', state='in_call')
    left = acquire_client_audio(hass, client, call_id=original_id)
    other_id = "independent-media-destination"
    calls.add_leg(original_id, other_id, role='destination', state='in_call')
    reservation = RtpPortReservation.allocate(hass)
    try:
        right = acquire_audio_leg(hass, previous, reservation.ports[0], reservation=reservation)
        attach_leg_media(hass, original_id, other_id, 'audio', right)
    finally:
        reservation.release()
    relay = SipRtpRelay(left_media=left, right_media=right)
    child = SipVideoRtpRelay(left=dialog_video_rtp_peer(previous), right=dialog_video_rtp_peer(previous),
        left_stream=acquire_leg_video(hass, original_id, original_id),
        right_stream=acquire_leg_video(hass, original_id, other_id))
    relay.attach_video_relay(child)
    calls.attach_relay(original_id, relay)
    await relay.start()
    from .permanent_media_support import publish_relay_strategies
    from custom_components.voip_stack.media_signaling import incoming_media_strategy
    await publish_relay_strategies(hass, relay, {
        "left": (client, BridgeMediaUpdateBinder(hass).prepare_side(client, relay,
            source_call_id=original_id, side="left")),
        "right": (None, incoming_media_strategy("bridge")),
    })
    responses = asyncio.Queue()
    receive = peer.datagram_received
    def observe(raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            responses.put_nowait(message)
        receive(raw, address)
    monkeypatch.setattr(peer, 'datagram_received', observe)
    peer_port = peer.transport.get_extra_info('sockname')[1]
    body = sdp.build_offer_directional('127.0.0.1', '127.0.0.1', previous.remote_rtp_port,
        [previous.recv_format.audio_format], [previous.send_format.audio_format],
        send_rtp_formats=(previous.recv_format,), recv_rtp_formats=(previous.send_format,),
        video_port=previous.remote_video_rtp_port, video_formats=(replace(previous.video_format, direction='sendonly'),),
        video_direction='sendonly')
    headers = [('Via', f'SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-independent-offer;rport'),
        ('From', f'<{previous.remote_uri}>;tag={client.dialog_ids.remote_tag}'),
        ('To', f'<{previous.local_uri}>;tag={client.dialog_ids.local_tag}'),
        ('Call-ID', original_id), ('CSeq', '1 INVITE'),
        ('Contact', f'<sip:peer@127.0.0.1:{peer_port}>'), ('Content-Type', 'application/sdp')]
    peer.transport.sendto(sip.build_request('INVITE', previous.local_uri, headers, body.encode()),
        client.transport.get_extra_info('sockname'))
    async with asyncio.timeout(2):
        while True:
            response = await responses.get()
            if response.status_code >= 200:
                break
    assert response.status_code == 200
    ack = [(name, value) for name, value in headers if name not in {'CSeq', 'Content-Type'}]
    ack.append(('CSeq', '1 ACK'))
    peer.transport.sendto(sip.build_request('ACK', previous.local_uri, ack), client.transport.get_extra_info('sockname'))
    async with asyncio.timeout(2):
        while client.dialog.peer_offer_sdp != body.encode():
            await asyncio.sleep(0)
    first = client.dialog
    await client.terminate(timeout=.5)
    await calls.terminate_call_wait(original_id, intent=legacy_intent_for(calls.terminate_call_wait, 'test_done'))
    assert client.dialog is None and 'peer_offer_sdp' not in vars(client)
    assert first.peer_offer_sdp == body.encode()
    from custom_components.voip_stack.sip_client import SipCallClient
    fresh = SipCallClient(local_ip='127.0.0.1', local_name='next-call', local_sip_port=0,
        local_rtp_port=42000, local_video_rtp_port=44000, video_formats=(previous.video_format,),
        supported_formats=(previous.send_format.audio_format,))
    try:
        assert await fresh.invite(target='peer', remote_host='127.0.0.1', remote_sip_port=peer_port, timeout=1) == 'in_call'
        assert fresh.dialog.call_id != original_id and fresh.dialog.peer_offer_sdp is None
        assert first.peer_offer_sdp == body.encode()
    finally:
        await fresh.terminate(timeout=.5)
        await fresh.close()
