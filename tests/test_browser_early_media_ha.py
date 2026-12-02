"""A real 183/SDP opens browser media while final answer is withheld."""
import asyncio
import time
from unittest.mock import AsyncMock
from homeassistant.core import callback

import pytest

from custom_components.voip_stack.core import sip
from tests.test_automation_originate_ha import lab as lab, assert_call_resources_released
from tests.test_trunk_calls_ha import trunks as trunks
from tests.test_sip_phone_transfers_ha import registered_phones as registered_phones

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("final_answer", [False, True])
async def test_browser_183_keeps_media_owner_and_releases(lab, monkeypatch, final_answer):
    from custom_components.voip_stack import softphone_originate, audio_ws_view
    from custom_components.voip_stack.const import CALL_EVENT
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.roster import dump_roster_json
    from custom_components.voip_stack.websocket_api import _ha_softphone_state
    source = PhoneEndpoint(endpoint_id='browser-early',name='Early',username='Early',
        device_id='browser-early-device',kind='browser',availability='available')
    lab.runtime.endpoints.register(source)
    lab.hass.states.async_set('sensor.voip_phonebook','ready',{'roster_json':dump_roster_json(lab.roster)})
    monkeypatch.setattr(softphone_originate,'_ha_advertise_host',AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr(softphone_originate,'_resolve_target_device',AsyncMock(return_value=None))
    phone=lab.phones[0]
    original=phone.respond
    def provisional(request,address,status,body=b''):
        if status==200 and body:
            headers=[(name,request.header(name)) for name in ('Via','From','Call-ID','CSeq')]
            headers += [('To',request.header('To')+';tag=bedroom'),('Content-Type','application/sdp'),
                ('Contact',f'<sip:bedroom@127.0.0.1:{phone.transport.get_extra_info("sockname")[1]}>')]
            phone.transport.sendto(sip.build_response(183,'Session Progress',headers,body),address)
        else:
            original(request,address,status,body)
    monkeypatch.setattr(phone,'respond',provisional)
    call_id=''
    remove_listener = None
    ended = None
    active_key = None
    worker = boundary = None
    try:
        await lab.hass.services.async_call('voip_stack','call',{
            'device_id':source.device_id,'destination':'bedroom0'},blocking=True)
        call_id=lab.runtime.endpoints.get(source.endpoint_id).active_call_id
        client=lab.calls.sip_client_for(call_id)
        # The parsed early dialog precedes async RTCP/media preparation. Wait
        # for the owner's committed branch binding, not the public early flag.
        committed = asyncio.Event()
        @callback
        def observe_provisional_owner(_snapshot):
            current = lab.calls.get_session(call_id)
            selected = current.metadata.get('browser_early_media_tag') if current else None
            if selected and client.early_dialogs.get(selected) is not None:
                committed.set()
        detach_commit = lab.hass.bus.async_listen(CALL_EVENT, observe_provisional_owner)
        try:
            observe_provisional_owner(None)
            await asyncio.wait_for(committed.wait(), 2)
        finally:
            detach_commit()
        assert client.dialog is None, '183 must remain an early SIP dialog'
        state=_ha_softphone_state(lab.hass,source.endpoint_id)
        assert state['state']=='remote_ringing' and not lab.calls.get_session(call_id).answer_committed
        assert state.get('early_media') is True, state
        assert state['can_attach_media'] is True
        assert state['connected_elapsed'] == 0.0
        # A delayed/replayed HA view must not revoke the actual selected 183
        # participant or alter the first audio negotiation sent over the WS.
        lab.runtime.softphones[source.endpoint_id].update(
            call_id='stale-rendered-call', state='idle', early_media=False)
        media=audio_ws_view._active_softphone_media_session(lab.hass,source.endpoint_id)
        assert media is not None, 'Actual provisional SDP must resolve the same browser RTP owner'
        assert media.remote_rtp_port==phone.rtp_socket.getsockname()[1]
        assert media.audio_leg is client.audio_media
        transport = media.audio_leg.stream
        identity = (transport.rtp_socket.fileno(), transport.rtcp_socket.fileno(),
            transport.rtp_transport, transport.rtcp_transport, media.audio_leg.sender)
        from custom_components.voip_stack.media_call_lifetime import listen_for_media_call_end
        ended, remove_listener = listen_for_media_call_end(lab.hass, call_id, source.endpoint_id)
        assert not ended.is_set(), 'Ringing with negotiated SDP must preserve the media lifecycle'
        from dataclasses import replace
        candidate = next(dialog for dialog in client.early_dialogs.values() if dialog is not None)
        other = replace(candidate, remote_tag='other-fork', remote_rtp_port=9)
        client.early_dialogs[other.remote_tag] = other
        assert await client.on_provisional_media(other) is None
        assert audio_ws_view._active_softphone_media_session(lab.hass,source.endpoint_id).remote_rtp_port == media.remote_rtp_port
        assert client.dialog is None
        if final_answer:
            # Run the production WS worker on the permanent early-media leg.
            from tests.test_owned_video_hold_sequence_ha import BrowserBoundary
            boundary = BrowserBoundary()
            worker = asyncio.create_task(audio_ws_view._run_audio_session(
                lab.hass, boundary, media, endpoint_id=source.endpoint_id))
            await asyncio.wait_for(boundary.ready.wait(), 2)
            active_key = (call_id, source.endpoint_id)
            assert lab.runtime.media.sessions_for('audio')[active_key] is media
            assert media.audio_leg.attachment.current
            assert boundary.json[0]['state'] == 'remote_ringing'
            prior_generation = media.audio_leg.media_generation
            monkeypatch.setattr(phone, 'respond', original)
            phone.direction = 'sendonly'
            phone.answer()
            async with asyncio.timeout(2):
                while _ha_softphone_state(lab.hass,source.endpoint_id)['state'] != 'in_call':
                    await asyncio.sleep(.01)
            assert client.dialog is not None and not ended.is_set()
            assert _ha_softphone_state(lab.hass,source.endpoint_id)['early_media'] is False
            answered_state = _ha_softphone_state(lab.hass,source.endpoint_id)
            context = lab.calls.event_context(call_id)
            assert answered_state['connected_elapsed'] == pytest.approx(
                time.monotonic() - context.connected_at, abs=0.1)
            assert lab.runtime.media.sessions_for('audio')[active_key] is media
            assert media.audio_leg is client.audio_media
            assert (transport.rtp_socket.fileno(), transport.rtcp_socket.fileno(),
                transport.rtp_transport, transport.rtcp_transport, media.audio_leg.sender) == identity
            assert media.local_audio_direction == 'recvonly'
            assert media.audio_leg.media_generation == prior_generation + 1
            async with asyncio.timeout(2):
                while not any(item.get('type') == 'media_update' and item['state'] == 'in_call'
                              for item in boundary.json):
                    await asyncio.sleep(.01)
            updates = [item for item in boundary.json if item.get('type') == 'media_update']
            assert updates[-1]['state'] == 'in_call'
            assert updates[-1]['audio_direction'] == 'recvonly'
            assert not any(item['state'] == 'remote_ringing' and item['audio_direction'] == 'recvonly'
                           for item in updates)
    finally:
        if call_id:
            await lab.hass.services.async_call('voip_stack','hangup',{
                'device_id':source.device_id,'call_id':call_id},blocking=True)
            await lab.hass.async_block_till_done()
        if worker is not None:
            boundary.messages.put_nowait(None)
            await asyncio.wait_for(worker, 2)
        if active_key is not None:
            assert active_key not in lab.runtime.media.sessions_for('audio')
        if remove_listener is not None:
            remove_listener()
    assert ended is not None and ended.is_set()
    assert any(request.method=='CANCEL' for request in phone.requests) is (not final_answer)
    assert sum(request.method=='BYE' for request in phone.requests) == int(final_answer)
    assert len({request.header('Call-ID') for request in phone.requests if request.method=='INVITE'}) == 1
    assert_call_resources_released(lab)
