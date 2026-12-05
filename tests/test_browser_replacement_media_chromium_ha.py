"""An answered Chromium participation moves to C1 after a local attended REFER."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


import asyncio
import base64
import json
import wave

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_stun import is_stun_message
from custom_components.voip_stack.pbx.bridge.participation import select_participant
from custom_components.voip_stack.drivers.sip.sip_capture import SipCapture
from tests.terminal_test_inputs import legacy_intent_for
from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from tests.test_browser_logical_availability_ha import resources
from tests.support.shared_codec_browser import Card
from tests.support.shared_codec_peer import measure_tone
from tests.test_shared_account_codec_media_ha import measure_browser

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


async def until(predicate, seconds=7):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 30}], indirect=True)
@pytest.mark.parametrize('registered_phones', [
    {'audio_codecs': {'transfer_a': 'opus/48000/2', 'transfer_b': 'G722/16000/1'}},
    {'audio_codecs': {'transfer_a': 'opus/48000/2', 'transfer_b': 'G722/16000/1'},
     'video': ('transfer_a', 'transfer_b')},
], ids=['audio', 'receive-video-camera-off'], indirect=True)
async def test_real_card_adopts_replaces_successor_with_duplex_pcm_and_reuse(
    canonical_browser, registered_phones, hass_ws_client, hass_admin_user, tmp_path, monkeypatch,
):
    runtime = canonical_browser
    endpoint_id = runtime.browser_endpoint_id
    receive_video = bool(runtime.runtime.transport_config.get('experimental_sip_video'))
    caller, operator = registered_phones[1], registered_phones[0]
    card, spectator = Card(), Card()
    protocol = []
    evidence = {'route': 'SIP G722 caller -> SIP Opus operator -> answered Chromium browser', 'media': {}}
    capture = SipCapture()
    native_record = capture.record

    def record(data, local, remote, tcp, outgoing):
        if len(data) <= 4 or (not tcp and is_stun_message(data)):
            native_record(data, local, remote, tcp, outgoing)
            return
        message = sip.parse_message(data)
        cseq = sip.parse_cseq(message.header('CSeq'))
        protocol.append({'ordinal': len(protocol), 'outgoing': outgoing,
            'source': local if outgoing else remote, 'destination': remote if outgoing else local,
            'tcp': tcp, 'method': message.method, 'status': message.status_code,
            'call_id': message.header('Call-ID'), 'cseq': cseq.number, 'cseq_method': cseq.method,
            'branch': sip.parse_via(message.header('Via')).branch,
            'final_notify': message.method == 'NOTIFY' and b'SIP/2.0 200' in message.body,
            'original_message_base64': base64.b64encode(data).decode('ascii')})
        native_record(data, local, remote, tcp, outgoing)

    monkeypatch.setattr(capture, 'record', record)
    native_optional_video = runtime.calls.optional_connection_video
    optional_video = evidence['optional_video_operations'] = []

    async def observe_optional_video(session, left, right, connection, receipt):
        row = {'call_id': session.call_id, 'receipt_current_before': receipt.current,
            'sides': []}
        optional_video.append(row)
        for driver in (left, right):
            source = driver.media_source()
            row['sides'].append({'endpoint_id': driver.endpoint_id,
                'native_frames': document_audio_port(driver.leg) is not None,
                'video_stream': driver.leg.media.video is not None,
                'video_contract': str(source.invite.video_format),
                'current_driver': driver.current()})
        result = await native_optional_video(session, left, right, connection, receipt)
        row['receipt_current_after'] = receipt.current
        row['relation'] = type(result).__name__
        if result is not None:
            row.update(current=result.current,
                component_connected=result.component is not None and result.component.connected,
                descriptor={key: result.descriptor.get(key) for key in (
                    'native_video_pending', 'video_active', 'video_negotiated',
                    'video_direction', 'video_failure_reason')})
        return result

    monkeypatch.setattr(runtime.calls, 'optional_connection_video', observe_optional_video)

    def transaction(row):
        return row['call_id'], row['cseq'], row['cseq_method'], row['branch']

    def audio_identity(leg):
        audio = leg.media.audio
        return (audio, audio.sender, audio.receiver, audio.encoder,
            audio.stream.rtp_transport, audio.stream.rtcp_transport,
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())

    try:
        await card.start(runtime, hass_ws_client, tmp_path / 'owner', hass_admin_user)
        await spectator.start(runtime, hass_ws_client, tmp_path / 'spectator', hass_admin_user)
        capture.start()
        await asyncio.to_thread(caller.dial, 'transfer_a')
        await asyncio.to_thread(operator.wait_for, 'Call established', 5)
        original = runtime.calls.get_session(runtime.runtime.endpoints.require('transfer_a').active_call_id)
        assert original is not None and original.live
        original_relay = runtime.calls.resource_for(original.call_id, 'relay')
        assert original_relay.left.inbound_rtp_format.encoding == 'G722'
        assert original_relay.right.inbound_rtp_format.encoding == 'OPUS'
        source_leg = select_participant(original, endpoint_id='transfer_b')
        source_driver = source_leg.driver
        source_wire_id = source_leg.sip_call_id
        source_audio = audio_identity(source_leg)
        operator_leg = select_participant(original, endpoint_id='transfer_a')
        original_token = original.token
        offset = len(operator.read())
        await asyncio.to_thread(operator.command, f'/atransferstart sip:221@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
        await card.command('wait-answer')
        old_id = runtime.runtime.endpoints.require(endpoint_id).active_call_id
        await card.command('answer')
        await until(lambda: 'Call established' in operator.read()[offset:])
        async with asyncio.timeout(8):
            while True:
                before = await card.command('stats')
                if before['card']['callId'] == old_id and before['card']['stats'].get('received', 0) >= 20:
                    break
                await asyncio.sleep(.03)
        if receive_video:
            async with asyncio.timeout(8):
                while not before['card'].get('video', {}).get('rendered', 0):
                    before = await card.command('stats')
                    await asyncio.sleep(.03)
        evidence['before_card'] = before['card']
        assert before['card']['localMediaCallId'] == old_id
        expected_client = before['card']['mediaClientId']
        consultation = runtime.calls.get_session(old_id)
        browser_leg = select_participant(consultation, endpoint_id=endpoint_id)
        browser_identity = (browser_leg.driver, browser_leg.media, document_audio_port(browser_leg),
            document_video_port(browser_leg))
        document_grant = consultation.controllers.document_grant_for(browser_leg.leg_id)
        assert document_grant is not None and document_grant.document_id == expected_client
        consultation_operator = select_participant(consultation, endpoint_id='transfer_a')
        transfer_start = len(protocol)
        await asyncio.to_thread(operator.command, '/atransferexec')
        await until(lambda: len(runtime.calls.sessions) == 1
                    and not runtime.runtime.endpoints.require('transfer_a').active_call_id)
        successor = next(iter(runtime.calls.sessions.values()))
        assert successor is original and successor.call_id != old_id
        assert old_id in successor.absorbed_call_ids
        assert runtime.calls.absorbed_into_call_id(old_id) == successor.call_id
        assert runtime.calls.control_session(old_id) is None
        assert successor.owns(original_token)
        assert select_participant(successor, endpoint_id='transfer_b') is source_leg
        assert source_leg.driver is source_driver and source_driver.current()
        assert source_leg.sip_call_id == source_wire_id
        assert audio_identity(source_leg) == source_audio
        assert successor.legs[browser_leg.leg_id] is browser_leg
        assert (browser_leg.driver, browser_leg.media, document_audio_port(browser_leg),
            document_video_port(browser_leg)) == browser_identity
        assert browser_leg.driver.session is successor and browser_leg.driver.current()
        assert successor.controllers.document_grant_for(browser_leg.leg_id) is document_grant
        evidence.update(consultation_call_id=old_id, retained_call_id=successor.call_id,
                        retained_wire_call_id=source_wire_id,
                        transfer_mechanism='local REFER/Replaces, existing permanent participants')
        async with asyncio.timeout(8):
            while True:
                after = await card.command('stats')
                evidence['after_card'] = after['card']
                if after['card']['callId'] == successor.call_id and after['card']['stats'].get('received', 0) >= 40 and after['card']['stats'].get('sent', 0) >= 40:
                    break
                await asyncio.sleep(.03)
        consultation_ack = next(row['ordinal'] for row in protocol
            if not row['outgoing'] and row['method'] == 'ACK' and row['call_id'] == old_id)
        notify = next(row for row in protocol[transfer_start:]
            if row['outgoing'] and row['final_notify'] and row['call_id'] == operator_leg.sip_call_id)
        notify_reply = next(row for row in protocol if not row['outgoing']
            and row['status'] == 200 and transaction(row) == transaction(notify))
        departed_ids = {operator_leg.sip_call_id, consultation_operator.sip_call_id}
        await until(lambda: all(any(row['method'] == 'BYE' and row['call_id'] == wire_id
            for row in protocol[transfer_start:]) for wire_id in departed_ids))
        for wire_id in departed_ids:
            bye = next(row for row in protocol[transfer_start:]
                if row['method'] == 'BYE' and row['call_id'] == wire_id)
            assert consultation_ack < bye['ordinal'] and notify_reply['ordinal'] < bye['ordinal']
            await until(lambda: any(row['status'] == 200 and row['outgoing'] != bye['outgoing']
                and transaction(row) == transaction(bye) for row in protocol))
        assert not any(row['call_id'] == source_wire_id and row['method'] == 'BYE'
            for row in protocol[transfer_start:])
        assert not any(row['method'] == 'INVITE' and row['call_id'] not in {source_wire_id, old_id,
            operator_leg.sip_call_id} for row in protocol[transfer_start:])
        assert capture.dropped == 0
        evidence['protocol'] = protocol
        from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
        assert _ha_softphone_state(runtime.hass, 'transfer_b').get('media_handoff') is None
        assert after['card']['localMediaCallId'] == successor.call_id
        assert after['card']['mediaClientId'] == expected_client
        assert after['media_connections'] == 2 and not after['errors']
        evidence['media']['browser_rx'] = measure_browser(after, successor.call_id, 'rx', 550)
        evidence['media']['browser_tx'] = measure_browser(after, successor.call_id, 'tx', 650)
        if receive_video:
            async with asyncio.timeout(8):
                while not (after['card']['videoActive']
                    and after['card']['videoCallId'] == successor.call_id
                    and after['card']['videoEndpointId'] == endpoint_id
                    and after['card'].get('video', {}).get('rendered', 0)):
                    after = await card.command('stats')
                    evidence['after_video_card'] = after['card']
                    await asyncio.sleep(.03)
            assert after['card']['videoActive']
            assert after['card']['videoCallId'] == successor.call_id
            assert after['card']['videoEndpointId'] == endpoint_id
            assert after['card']['video'].get('sent', 0) == 0
            assert f'{endpoint_id}|{old_id}' not in runtime.runtime.media.owners_for('video')
            assert f'{endpoint_id}|{successor.call_id}' in runtime.runtime.media.owners_for('video')
            evidence['media']['video'] = after['card']['video']
        watching = await spectator.command('stats')
        assert watching['media_connections'] == 0 and not watching['card']['localMediaCallId']
        assert f'{endpoint_id}|{old_id}' not in runtime.runtime.media.owners_for('audio')
        assert f'{endpoint_id}|{successor.call_id}' in runtime.runtime.media.owners_for('audio')
        await card.command('hangup')
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)['call_scoped_quiescent'])
        await asyncio.to_thread(caller.close)
        decoded = []
        for path in (tmp_path / 'transfer_b').glob('*-dec.wav'):
            with wave.open(str(path), 'rb') as audio:
                pcm, rate = audio.readframes(audio.getnframes()), audio.getframerate()
            try:
                decoded.append(measure_tone(pcm, rate, 650))
            except AssertionError:
                pass
        assert decoded, 'Transferred browser tone must reach the independent G722 caller'
        evidence['media']['independent_caller_rx'] = decoded
        await asyncio.to_thread(registered_phones[2].command, '/dial 221')
        await card.command('wait-answer')
        await card.command('answer')
        await until(lambda: runtime.runtime.endpoints.require(endpoint_id).active_call_id)
        await card.command('hangup')
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)['call_scoped_quiescent'])
        evidence['quiescent_and_reuse'] = True
    finally:
        capture.clear()
        evidence['protocol'] = protocol
        evidence['observation_scope'] = 'Original messages at production SIP transport I/O; not a kernel packet capture'
        evidence['http_errors'] = getattr(card, 'http_errors', [])
        from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
        from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
        evidence['native_snapshot'] = _ha_softphone_state(runtime.hass, endpoint_id)
        evidence['raw_store'] = dict(_ha_softphone_store(runtime.hass, endpoint_id))
        evidence['remaining_call_tasks'] = {session.call_id: [task.get_name()
            for task in session.tasks if not task.done()] for session in runtime.calls.sessions.values()}
        (tmp_path / 'REPLACES_CHROMIUM.json').write_text(json.dumps(evidence, indent=2))
        for peer in registered_phones:
            if peer.proc.poll() is None:
                await asyncio.to_thread(peer.command, '/hangupall')
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, 'test_done'))
        await card.close()
        await spectator.close()
