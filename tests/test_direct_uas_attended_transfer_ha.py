"""Registered REFER reaches the retained HA receiver of a direct UAS call."""

import asyncio
import json
import math
import struct
from types import SimpleNamespace
from dataclasses import replace
from urllib.parse import quote

from homeassistant.config_entries import ConfigSubentry
import pytest

from custom_components.voip_stack.account_runtime import recompute_account_availability
from custom_components.voip_stack.phone_config import endpoint_from_subentry, migrate_browser_accounts
from custom_components.voip_stack.sip_account_identity import async_migrate_account_identities
from custom_components.voip_stack.store import config_entry
from .test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from .test_sip_phone_transfers_ha import observe_final_refer_reply

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


async def verify_cutover_pcm(state, call_id, endpoints, directory):
    from aiohttp import WSMsgType
    from custom_components.voip_stack import audio_ws_view
    from custom_components.voip_stack.audio_ws import encode_audio_frame, decode_audio_frame
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.local_softphone_runtime import local_softphone_bridge
    from .test_owned_video_hold_sequence_ha import BrowserBoundary
    from .support.shared_codec_peer import measure_tone

    bridge = local_softphone_bridge(state.hass)
    leases = [bridge.acquire_media(call_id, endpoint, endpoint + '-owner') for endpoint in endpoints]
    boundaries = [BrowserBoundary(), BrowserBoundary()]
    tasks = [asyncio.create_task(audio_ws_view._run_local_audio_session(state.hass, boundary, bridge, lease))
        for boundary, lease in zip(boundaries, leases, strict=True)]
    try:
        await asyncio.gather(*(boundary.ready.wait() for boundary in boundaries))
        formats = [parse_audio_format_token(boundary.json[0]['tx_format']) for boundary in boundaries]
        assert all(boundary.json[0]['audio_direction'] == 'sendrecv'
            and boundary.json[0]['selected_tx_rtp_format'] == 'local/websocket' for boundary in boundaries)
        for index in range(20):
            for boundary, fmt, frequency in zip(boundaries, formats, (650, 880), strict=True):
                values = [round(5000 * math.sin(2 * math.pi * frequency * sample / fmt.sample_rate))
                    for sample in range(index * fmt.nominal_frame_samples, (index + 1) * fmt.nominal_frame_samples)]
                pcm = b''.join(struct.pack('<h', value) * fmt.channels for value in values)
                boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=encode_audio_frame(pcm)))
        received = []
        for boundary in boundaries:
            packets = [await asyncio.wait_for(boundary.audio.get(), 2) for _ in range(20)]
            received.append(b''.join(decode_audio_frame(packet) for packet in packets))
        measurements = [measure_tone(pcm, fmt.sample_rate, expected, channels=fmt.channels)
            for pcm, fmt, expected in zip(received, formats, (880, 650), strict=True)]
        # An explicitly silent microphone stays silent after the referrer's
        # old recvonly leg is gone; the opposite participant remains audible.
        boundaries[0].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=encode_audio_frame(bytes(formats[0].nominal_frame_bytes))))
        fmt = formats[1]
        tone = b''.join(struct.pack('<h', round(5000 * math.sin(2 * math.pi * 880 * sample / fmt.sample_rate)))
            * fmt.channels for sample in range(fmt.nominal_frame_samples))
        boundaries[1].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=encode_audio_frame(tone)))
        silent = decode_audio_frame(await asyncio.wait_for(boundaries[1].audio.get(), 2))
        audible = decode_audio_frame(await asyncio.wait_for(boundaries[0].audio.get(), 2))
        assert set(silent) <= {0}
        samples = struct.unpack(f'<{len(audible)//2}h', audible)
        assert math.sqrt(sum(value * value for value in samples) / len(samples)) > 1000
        (directory / 'after-cutover-PCM.json').write_text(json.dumps({
            'hello': [boundary.json[0] for boundary in boundaries], 'directions': measurements,
            'explicit_silence_preserved': True, 'opposite_PCM_continues': True}, indent=2))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for lease in leases:
            bridge.release_media(lease.call_id, lease.endpoint_id, lease.token)


@pytest.mark.parametrize('registered_phones', [{'l16': ('transfer_a',),
    'audio_codecs': {'transfer_a': 'L16/16000/1'}}], indirect=True)
@pytest.mark.parametrize('operation', ['attended', 'blind', 'foreign', 'wrong-tags', 'early-bye', 'rollback'])
@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 30}], indirect=True)
async def test_direct_uas_refer_routes_and_authorizes_owned_dialog(canonical_browser, registered_phones, monkeypatch, tmp_path, operation):
    state = canonical_browser
    from custom_components.voip_stack.local_softphone_runtime import async_setup_local_softphone_bridge
    async_setup_local_softphone_bridge(state.hass)
    entry = config_entry(state.hass)
    second = ConfigSubentry(subentry_type='phone', title='Second receiver', unique_id='phone:second',
        data={'endpoint_id': 'second', 'name': 'Second receiver', 'kind': 'browser',
              'extension': '222', 'enabled': True})
    state.hass.config_entries.async_add_subentry(entry, second)
    migrate_browser_accounts(state.hass, entry)
    await async_migrate_account_identities(state.hass, entry)
    second = entry.subentries[second.subentry_id]
    endpoint = replace(endpoint_from_subentry(entry, second), device_id='browser-second')
    state.runtime.endpoints.register(endpoint)
    state.runtime.ha_bindings.refresh_config()
    recompute_account_availability(state.hass, {endpoint.endpoint_id})
    first_id = state.browser_endpoint_id
    second_id = endpoint.endpoint_id
    operator = registered_phones[0]
    completed, statuses = observe_final_refer_reply(monkeypatch, username='transfer_a')
    old_media_tasks = []
    edges = {}
    async def answer(identity, device):
        await until(lambda: state.runtime.softphones.get(identity, {}).get('state') == 'ringing')
        call_id = state.runtime.softphones[identity]['call_id']
        await state.hass.services.async_call('voip_stack', 'answer', {
            'device_id': device, 'call_id': call_id, 'media_client_id': identity + '-owner',
        }, blocking=True)
        await until(lambda: state.runtime.softphones[identity]['state'] == 'in_call')
        if operation in {'attended', 'blind'} and (identity == first_id or operation == 'attended'):
            from .test_retained_browser_video_handoff_ha import attach_recipient_audio
            worker_state = SimpleNamespace(lab=state, call_id=call_id, tasks=old_media_tasks)
            _active, boundary = await attach_recipient_audio(worker_state,
                state.runtime.endpoints.require(identity), client_id=identity + '-owner')
            edges[identity] = boundary
        return call_id

    await asyncio.to_thread(operator.command,
        f'/dial sip:221@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
    original_id = await answer(first_id, 'browser-casa')
    original = state.calls.get_session(original_id)
    assert original is not None and original.live
    original_media = state.calls.resource_for(original_id, 'softphone_media')
    assert state.calls.sip_client_for(original_id) is None
    assert state.calls.source_sip_client_for(original_id) is None
    manager = state.calls.component('udp_listener')
    source_invite = manager.invite_for_call(original_id)
    assert source_invite.send_format.encoding == source_invite.recv_format.encoding == 'L16'
    assert source_invite.send_format.sample_rate == source_invite.recv_format.sample_rate == 16000
    assert source_invite.send_format.frame_ms == source_invite.recv_format.frame_ms == 20
    if first_id in edges:
        hello = edges[first_id].json[0]
        assert hello['tx_format'] == '48000:s16le:1:10'
        assert hello['rx_format'] == '48000:s16le:1:20'
        (tmp_path / 'before-cutover-HELLO.json').write_text(json.dumps(hello, indent=2))
    if operation == 'early-bye':
        await asyncio.to_thread(operator.hangup)
        await until(lambda: state.calls.get_session(original_id) is None)
        return
    answer_task = None
    if operation == 'blind':
        answer_task = asyncio.create_task(answer(second_id, 'browser-second'))
        command = f'/transfer sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}'
    else:
        consultation_peer = registered_phones[1] if operation == 'foreign' else operator
        action = '/dial' if operation == 'foreign' else '/atransferstart'
        await asyncio.to_thread(consultation_peer.command,
            f'{action} sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
        consultation_id = await answer(second_id, 'browser-second')
        assert state.calls.get_session(consultation_id).live
        assert state.calls.sip_client_for(consultation_id) is None
        command = '/atransferexec'
        if operation in {'foreign', 'wrong-tags'}:
            manager = state.calls.component('udp_listener')
            identity = manager.dialog_key(consultation_id)
            replaces = quote(f'{consultation_id};to-tag={identity.local_tag};from-tag='
                + (identity.remote_tag if operation == 'foreign' else 'unrelated-tag'), safe='')
            await asyncio.to_thread(operator.command, '/callfind ' + original_id)
            command = (f'/transfer sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}'
                f'?Replaces={replaces}')
    (tmp_path / 'owners-before-REFER.json').write_text(json.dumps({session.call_id: {
        'owner': session.owner, 'caller_invite_present': session.artifacts.caller_invite is not None,
        'legs': [{'id': key, 'role': leg.role, 'endpoint_id': leg.endpoint_id,
                  'phase': str(leg.phase), 'has_sip_client': leg.dialog is not None,
                  'media_identity': str(leg.media.identity) if leg.media else None}
                 for key, leg in session.legs.items()]}
        for session in state.calls.sessions.values()}, indent=2))
    if operation == 'rollback':
        from custom_components.voip_stack.local_softphone_runtime import local_softphone_bridge
        def fail_publication(*_args, **_kwargs):
            raise RuntimeError('controlled local bridge publication failure')
        monkeypatch.setattr(local_softphone_bridge(state.hass), 'start_call', fail_publication)
    await asyncio.to_thread(operator.command, command)
    try:
        await asyncio.wait_for(completed.wait(), 5)
        expected = (403 if operation == 'foreign' else 481 if operation == 'wrong-tags'
            else 500 if operation == 'rollback' else 200)
        assert statuses[-1] == (expected, 200)
        if expected != 200:
            assert original.live and state.calls.get_session(consultation_id).live
            assert state.runtime.endpoints.require(first_id).active_call_id == original_id
            assert state.calls.resource_for(original_id, 'softphone_media') is original_media
            assert state.calls.resource_for(original_id, 'browser_source') is None
            return
        if answer_task is not None:
            await answer_task
        manager = state.calls.component('udp_listener')
        await until(lambda: len(state.calls.sessions) == 1
            and manager.dialog_key(original_id) is None
            and not state.runtime.rtp_port_pool.get('used'))
        active = next(iter(state.calls.sessions.values()))
        assert {first_id, second_id} <= set(active.endpoint_claims)
        assert 'transfer_a' not in active.endpoint_claims
        retirement = next(resource.value for resource in active.resources
            if resource.name == 'retired_destination:' + original_id)
        assert retirement.owns_retired_uas(active, original_id)
        assert retirement.retired_connection is retirement.retired_media_owner is None
        assert retirement.referrer_descriptor is None and retirement.original_media == {}
        await verify_cutover_pcm(state, active.call_id, (first_id, second_id), tmp_path)
        from custom_components.voip_stack.endpoint_termination import EndpointTerminationHandler
        await EndpointTerminationHandler(state.hass).handle(original_id, 'remote_hangup')
        assert active.live and {first_id, second_id} <= set(active.endpoint_claims)
    finally:
        for task in old_media_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*old_media_tasks, return_exceptions=True)
        if state.calls.get_session(original_id) is not None:
            await state.hass.services.async_call('voip_stack', 'hangup',
                {'device_id': 'browser-casa', 'call_id': original_id}, blocking=True)
        if answer_task is not None and not answer_task.done():
            answer_task.cancel()
            await asyncio.gather(answer_task, return_exceptions=True)
