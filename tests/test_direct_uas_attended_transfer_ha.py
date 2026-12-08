"""Registered REFER reaches permanent HA document legs of a direct UAS call."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import inspect
from contextlib import AsyncExitStack
from dataclasses import replace
import json
import math
import struct
from types import SimpleNamespace
from urllib.parse import quote

from aiohttp import WSMsgType
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor, browser_media_playback
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
from custom_components.voip_stack.pbx.call.activity import CallActivityKind
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry, migrate_browser_accounts
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.ha.configuration.sip_account_identity import async_migrate_account_identities
from custom_components.voip_stack.ha.configuration.store import config_entry

from .document_media_test_inputs import connected_document, document_context
from .support.shared_codec_peer import measure_tone
from .test_browser_logical_availability_ha import open_browser_ws, resources, ws_request
from .test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)
from .test_sip_phone_transfers_ha import observe_final_refer_reply

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


def document_identity(endpoint_id):
    """Keep a document token independent from an account's presentation alias."""
    return 'direct-uas-document-' + endpoint_id.encode('utf-8').hex()


def document_owners(state, session, endpoint_id):
    """Capture exact public participation/media authorities, not a bridge wrapper."""
    leg = find_document_participant(session, endpoint_id)
    assert leg is not None and leg.driver.current()
    descriptor = browser_media_descriptor(state.calls, session.call_id, endpoint_id,
        document_id=document_identity(endpoint_id))
    assert descriptor is not None
    grant = session.controllers.document_grant_for(leg.leg_id)
    assert grant is not None and grant.leg is leg
    return leg, leg.driver, leg.media, document_audio_port(leg), descriptor, grant


def assert_document_owners(state, session, endpoint_id, expected):
    """Moving a participation preserves its driver, frame port and exact grant."""
    actual = document_owners(state, session, endpoint_id)
    assert all(current is captured for current, captured in zip(actual, expected, strict=True))
    assert actual[1].session is session
    assert session.media_owner_for(endpoint_id) == document_identity(endpoint_id)


async def pcm_window(documents, frequencies, *, silence=False):
    """Feed real frame sockets at their capture clocks and collect actual playback."""
    capture = [parse_audio_format_token(document.socket.contracts[-1]['tx_format'])
        for document in documents]
    playback = [parse_audio_format_token(document.socket.contracts[-1]['rx_format'])
        for document in documents]
    for document in documents:
        while not document.socket.audio.empty():
            document.socket.audio.get_nowait()
    sent = [0, 0]
    schedules = [[], []]
    blocks = []
    for fmt, frequency in zip(capture, frequencies, strict=True):
        # Synthesis is outside the realtime feeder. Repeat only a complete
        # sample-phase cycle; no callback or wall-clock delay changes the PCM.
        cycle = (fmt.sample_rate // math.gcd(
            fmt.sample_rate, frequency * fmt.nominal_frame_samples)
            if frequency else 1)
        blocks.append([
            b''.join(struct.pack('<h', round(5000 * math.sin(
                2 * math.pi * frequency * sample / fmt.sample_rate))) * fmt.channels
                for sample in range(frame * fmt.nominal_frame_samples,
                    (frame + 1) * fmt.nominal_frame_samples))
            for frame in range(cycle)
        ])
    loop = asyncio.get_running_loop()
    started = loop.time()

    async def feed(index):
        document, fmt = documents[index], capture[index]
        while True:
            deadline = started + sent[index] * fmt.frame_ms / 1000
            await asyncio.sleep(max(0, deadline - loop.time()))
            pcm = blocks[index][sent[index] % len(blocks[index])]
            document.socket.incoming.put_nowait(SimpleNamespace(
                type=WSMsgType.BINARY, data=encode_audio_frame(pcm)))
            schedules[index].append({"frame": sent[index],
                "sample_offset": sent[index] * fmt.nominal_frame_samples,
                "deadline": deadline, "sent_at": loop.time()})
            sent[index] += 1

    async def receive(index):
        document = documents[index]
        if silence and index == 1:
            # Drain the preceding tone through the real consumer; do not clear
            # or rewrite the backend's input queue to manufacture silence.
            async with asyncio.timeout(2):
                while any(first := await document.socket.audio.get()):
                    pass
        else:
            first = await document.receive_signal()
        packets = [first]
        packets.extend([await asyncio.wait_for(document.socket.audio.get(), 2)
            for _ in range(19)])
        return b''.join(packets)

    senders = [asyncio.create_task(feed(index)) for index in range(2)]
    try:
        received = await asyncio.gather(*(receive(index) for index in range(2)))
        assert all(count > 0 for count in sent)
        return received, playback, sent, schedules
    finally:
        for task in senders:
            task.cancel()
        results = await asyncio.gather(*senders, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)


async def verify_cutover_pcm(documents, directory):
    """Retain the original tone/silence oracles over native document frame ports."""
    hello = [document.socket.contracts[-1] for document in documents]
    assert all(contract['audio_direction'] == 'sendrecv'
        and contract['media_transport'] == 'websocket'
        and contract['selected_tx_rtp_format'] == contract['selected_rx_rtp_format'] == ''
        for contract in hello)
    received, formats, sent, schedules = await pcm_window(documents, (650, 880))
    for index, pcm in enumerate(received):
        (directory / f'after-cutover-{index}-receive.pcm').write_bytes(pcm)
    (directory / 'after-cutover-capture-clock.json').write_text(json.dumps({
        'hello': hello, 'sent_frames': sent, 'capture_schedule': schedules,
    }, indent=2))
    measurements = [measure_tone(pcm, fmt.sample_rate, expected, channels=fmt.channels)
        for pcm, fmt, expected in zip(received, formats, (880, 650), strict=True)]

    # An explicit silent microphone remains silent while the opposite
    # participant continues its 880-Hz audio on the same permanent ports.
    (audible, silent), formats, silence_sent, silence_schedules = await pcm_window(
        documents, (0, 880), silence=True)
    (directory / 'after-cutover-explicit-silence.pcm').write_bytes(silent)
    (directory / 'after-cutover-opposite-audible.pcm').write_bytes(audible)
    (directory / 'after-cutover-silence-capture-clock.json').write_text(json.dumps({
        'hello': hello, 'sent_frames': silence_sent, 'capture_schedule': silence_schedules,
    }, indent=2))
    assert set(silent) <= {0}
    samples = struct.unpack(f'<{len(audible) // 2}h', audible)
    assert math.sqrt(sum(value * value for value in samples) / len(samples)) > 1000
    measure_tone(audible, formats[0].sample_rate, 880, channels=formats[0].channels)
    (directory / 'after-cutover-PCM.json').write_text(json.dumps({
        'hello': hello, 'directions': measurements, 'sent_frames': sent,
        'silence_sent_frames': silence_sent, 'explicit_silence_preserved': True,
        'opposite_PCM_continues': True,
    }, indent=2))


async def add_second_receiver(state):
    """Add the configured HA account and real entity used by native authorization."""
    entry = config_entry(state.hass)
    second = ConfigSubentry(subentry_type='phone', title='Second receiver', unique_id='phone:second',
        data={'endpoint_id': 'second', 'name': 'Second receiver', 'kind': 'browser',
              'extension': '222', 'enabled': True})
    state.hass.config_entries.async_add_subentry(entry, second)
    migrate_browser_accounts(state.hass, entry)
    await async_migrate_account_identities(state.hass, entry)
    second = entry.subentries[second.subentry_id]
    entity = er.async_get(state.hass).async_get_or_create('event', 'voip_stack',
        'browser-second-call', config_entry=entry, suggested_object_id='browser_second_call')
    endpoint = replace(endpoint_from_subentry(entry, second), device_id='browser-second',
        entity_ids=(entity.entity_id,))
    state.runtime.endpoints.register(endpoint)
    state.runtime.ha_bindings.refresh_config()
    recompute_account_availability(state.hass, {endpoint.endpoint_id})
    return endpoint.endpoint_id


@pytest.mark.parametrize('registered_phones', [{'l16': ('transfer_a',),
    'audio_codecs': {'transfer_a': 'L16/16000/1'}}], indirect=True)
@pytest.mark.parametrize("operation", ["attended", "blind", "foreign", "wrong-tags", "early-bye", "rollback"])
@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 30}], indirect=True)
async def test_direct_uas_refer_routes_and_authorizes_owned_dialog(
    canonical_browser, registered_phones, monkeypatch, tmp_path, operation,
    hass_ws_client, hass_admin_user,
):
    state = canonical_browser
    first_id = state.browser_endpoint_id
    second_id = await add_second_receiver(state)
    operator = registered_phones[0]
    completed, statuses = observe_final_refer_reply(monkeypatch, username='transfer_a')
    manager = integration_services(state.hass).get('udp_listener')
    tasks, workers, contacts, edges, retained = [], [], [], {}, {}
    stack = AsyncExitStack()
    records = []
    unsubscribe = state.calls.subscribe_committed(records.append)
    answer_task = None
    source_drain = asyncio.get_running_loop().create_future()
    release_drain = asyncio.Event()

    async def answer(identity, device):
        await until(lambda: state.runtime.browser_phone_states.get(identity, {}).get('state') == 'ringing')
        call_id = state.runtime.browser_phone_states[identity]['call_id']
        document_id = document_identity(identity)
        command = asyncio.create_task(state.hass.services.async_call('voip_stack', 'answer', {
            'device_id': device, 'call_id': call_id, 'media_client_id': document_id,
        }, blocking=True, context=document_context(state.runtime, identity, document_id)))
        tasks.append(command)
        document = await stack.enter_async_context(connected_document(state, identity, document_id,
            command=command, call_id=call_id, ready=False))
        workers.append(document.worker)
        await until(lambda: document.socket.contracts)
        # Initial Answer commits its selected document before media READY.
        # Observe the actual document readiness barrier independently of how
        # quickly that legitimate control-admission command finishes.
        playback = browser_media_playback(state.calls, call_id, identity,
            document_id=document_id)
        assert playback is not None
        ready_entered = asyncio.Event()

        async def wait_document_ready():
            ready_entered.set()
            await playback.wait_ready(fail_on_detach=True)

        readiness = asyncio.create_task(wait_document_ready())
        tasks.append(readiness)
        await ready_entered.wait()
        assert not readiness.done(), 'Document audio must remain unready before audio READY'
        document.socket.ready()
        await until(readiness.done)
        await readiness
        await command
        await until(lambda: state.runtime.browser_phone_states[identity]['state'] == 'in_call')
        session = state.calls.get_session(call_id)
        retained[identity] = document_owners(state, session, identity)
        edges[identity] = document
        return call_id

    try:
        for identity in (first_id, second_id):
            client = await open_browser_ws(state, hass_ws_client)
            contacts.append(client)
            await ws_request(client, 'voip_stack/subscribe_browser_terminal',
                endpoint_id=identity, document_id=document_identity(identity), connection_epoch=1)
            contact, = state.runtime.browser_documents.documents_for(identity)
            assert contact.user_id == hass_admin_user.id
            assert state.runtime.browser_documents.is_current(contact)
            assert state.runtime.endpoints.require(identity).availability.value == 'available'

        await asyncio.to_thread(operator.command,
            f'/dial sip:221@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
        original_id = await answer(first_id, 'browser-casa')
        original = state.calls.get_session(original_id)
        assert original is not None and original.live
        original_token = original.token
        original_media = state.calls.resource_for(original_id, 'softphone_media')
        original_source = state.calls.resource_for(original_id, 'browser_source')
        source_leg, = [leg for leg in original.legs.values()
            if original_id in {leg.sip_call_id, leg.leg_id}]
        source_driver = source_leg.driver
        if operation == 'blind':
            previous_closer = source_leg.closer

            async def close_source(reason):
                source_drain.set_result(asyncio.current_task())
                await release_drain.wait()
                if previous_closer is not None:
                    result = previous_closer(reason)
                    if inspect.isawaitable(result):
                        await result

            source_leg.closer = close_source
        assert source_driver.current()
        assert sip_calls.sip_client_for(state.calls, original_id) is None
        assert sip_calls.source_sip_client_for(state.calls, original_id) is None
        source_invite = manager.invite_for_call(original_id)
        assert source_invite.send_format.encoding == source_invite.recv_format.encoding == 'L16'
        assert source_invite.send_format.sample_rate == source_invite.recv_format.sample_rate == 16000
        assert source_invite.send_format.frame_ms == source_invite.recv_format.frame_ms == 20
        hello = edges[first_id].socket.contracts[0]
        assert hello['tx_format'] == '48000:s16le:1:10'
        assert hello['rx_format'] == '48000:s16le:1:20'
        (tmp_path / 'before-cutover-HELLO.json').write_text(json.dumps(hello, indent=2))
        if operation == 'early-bye':
            await asyncio.to_thread(operator.hangup)
            await until(lambda: state.calls.get_session(original_id) is None)
            assert source_leg.closed and not source_driver.current()
            return

        consultation = None
        if operation == 'blind':
            answer_task = asyncio.create_task(answer(second_id, 'browser-second'))
            tasks.append(answer_task)
            command = f'/transfer sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}'
        else:
            consultation_peer = registered_phones[1] if operation == 'foreign' else operator
            action = '/dial' if operation == 'foreign' else '/atransferstart'
            await asyncio.to_thread(consultation_peer.command,
                f'{action} sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
            consultation_id = await answer(second_id, 'browser-second')
            consultation = state.calls.get_session(consultation_id)
            assert consultation.live
            assert sip_calls.sip_client_for(state.calls, consultation_id) is None
            command = '/atransferexec'
            if operation in {'foreign', 'wrong-tags'}:
                identity = manager.dialog_key(consultation_id)
                replaces = quote(f'{consultation_id};to-tag={identity.local_tag};from-tag='
                    + (identity.remote_tag if operation == 'foreign' else 'unrelated-tag'), safe='')
                await asyncio.to_thread(operator.command, '/callfind ' + original_id)
                command = (f'/transfer sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}'
                    f'?Replaces={replaces}')

        conversations = tuple(session for session in (original, consultation) if session is not None)
        before = [(session, session.control, dict(session.legs), dict(session.endpoint_claims),
            state.calls.resource_for(session.call_id, 'relay')) for session in conversations]
        (tmp_path / 'owners-before-REFER.json').write_text(json.dumps({session.call_id: {
            'owner': session.owner, 'caller_invite_present': session.artifacts.caller_invite is not None,
            'legs': [{'id': key, 'role': leg.role, 'endpoint_id': leg.endpoint_id,
                      'phase': str(leg.phase), 'has_sip_client': leg.dialog is not None,
                      'media_identity': str(leg.media.identity) if leg.media else None}
                     for key, leg in session.legs.items()],
        } for session in state.calls.sessions.values()}, indent=2))
        failed_publication = []
        if operation == 'rollback':
            capture = state.calls.capture_view_facts
            assert capture is not None

            def fail_publication(session):
                facts = capture(session)
                if (session is original and second_id in session.endpoint_claims
                        and consultation.absorbed_into_call_id == original_id
                        and not failed_publication):
                    failed_publication.append(session)
                    raise RuntimeError('controlled document projection publication failure')
                return facts

            monkeypatch.setattr(state.calls, 'capture_view_facts', fail_publication)
        records.clear()
        await asyncio.to_thread(operator.command, command)
        await asyncio.wait_for(completed.wait(), 5)
        expected = (403 if operation == 'foreign' else 481 if operation == 'wrong-tags'
            else 500 if operation == 'rollback' else 200)
        assert statuses[-1] == (expected, 200)
        if expected != 200:
            assert original.live and state.calls.get_session(consultation_id).live
            assert state.runtime.endpoints.require(first_id).active_call_id == original_id
            assert state.calls.resource_for(original_id, 'softphone_media') is original_media
            assert state.calls.resource_for(original_id, 'browser_source') is original_source
            for session, control, legs, claims, connection in before:
                assert session.control is control and session.legs == legs
                assert all(session.legs[identity] is leg for identity, leg in legs.items())
                assert session.endpoint_claims == claims
                assert state.calls.resource_for(session.call_id, 'relay') is connection
            assert_document_owners(state, original, first_id, retained[first_id])
            assert_document_owners(state, consultation, second_id, retained[second_id])
            assert not original.absorbed_call_ids and not consultation.absorbed_into_call_id
            assert not any(activity.kind is CallActivityKind.TRANSFERRED
                for record in records for activity in record.activities)
            if operation == 'rollback':
                assert failed_publication == [original]
            return

        if answer_task is not None:
            await answer_task
        if operation == 'blind':
            # Final NOTIFY acknowledges the accepted transfer. The Call drains
            # this exact, detached UAS after the REFER transaction settles.
            drain = await asyncio.wait_for(asyncio.shield(source_drain), 5)
            assert not drain.done() and not source_driver.current()
            assert original.legs.get(source_leg.leg_id) is not source_leg
            # Both documents must be able to exchange media before the
            # departing SIP participant finishes closing.
            while_closing = tmp_path / "while-source-closing"
            while_closing.mkdir()
            await verify_cutover_pcm([edges[first_id], edges[second_id]], while_closing)
            release_drain.set()
            await asyncio.wait_for(asyncio.shield(drain), 5)
            assert source_leg.closed
        await until(lambda: len(state.calls.sessions) == 1
            and manager.dialog_key(original_id) is None
            and not state.runtime.rtp_port_pool.snapshot().used_ports)
        active = next(iter(state.calls.sessions.values()))
        assert active is original and active.owns(original_token)
        assert {first_id, second_id} <= set(active.endpoint_claims)
        assert 'transfer_a' not in active.endpoint_claims
        assert original_id in active.retired_signaling_ids
        assert not source_driver.current()
        assert active.legs.get(source_leg.leg_id) is not source_leg
        assert active.artifacts.caller_invite is None
        for identity in (first_id, second_id):
            assert_document_owners(state, active, identity, retained[identity])
        assert not edges[first_id].socket.closed
        if consultation is not None:
            assert state.calls.control_session(consultation_id) is None
            assert consultation.absorbed_into_call_id == original_id
            assert consultation_id in active.absorbed_call_ids
            await until(lambda: edges[second_id].worker.done())
            edges[second_id] = await stack.enter_async_context(connected_document(
                state, second_id, document_identity(second_id), call_id=active.call_id))
            workers.append(edges[second_id].worker)
            await until(lambda: edges[second_id].socket.contracts)
            assert len([activity for record in records for activity in record.activities
                if activity.kind is CallActivityKind.TRANSFERRED]) == 1
        await verify_cutover_pcm([edges[first_id], edges[second_id]], tmp_path)
        await EndpointTerminationHandler(state.hass).handle(original_id, 'remote_hangup')
        assert not await source_driver.report_termination(TerminationIntent(TerminalReason.REMOTE_HANGUP))
        assert active.live and {first_id, second_id} <= set(active.endpoint_claims)
        for identity in (first_id, second_id):
            assert_document_owners(state, active, identity, retained[identity])
        after_stale_cleanup = tmp_path / 'after-stale-cleanup'
        after_stale_cleanup.mkdir()
        await verify_cutover_pcm([edges[first_id], edges[second_id]], after_stale_cleanup)
    finally:
        release_drain.set()
        for session in tuple(state.calls.sessions.values()):
            if session.live and not session.absorbed_into_call_id:
                await EndpointTerminationHandler(state.hass).terminate_reason(
                    session.call_id, TerminalReason.LOCAL_HANGUP, generation=session.generation)
        await stack.aclose()
        for task in tasks:
            if not task.done():
                task.cancel()
        task_results = await asyncio.gather(*tasks, *workers, return_exceptions=True)
        for client in contacts:
            await client.close()
        await until(lambda: not state.calls.sessions
            and not state.runtime.browser_documents.count(first_id)
            and not state.runtime.browser_documents.count(second_id))
        await until(lambda: resources(state)['call_scoped_quiescent'])
        assert not state.runtime.rtp_port_pool.snapshot().used_ports
        assert not state.runtime.media.owners_for('audio')
        assert not state.runtime.media.owners_for('video')
        assert not state.runtime.media.sessions_for('audio')
        assert not state.runtime.media.sessions_for('video')
        unsubscribe()
        (tmp_path / 'REFER-and-cleanup.json').write_text(json.dumps({
            'statuses': statuses, 'cleanup': resources(state),
            'records': [{'call_id': record.call_id, 'generation': record.generation,
                'sequence': record.sequence, 'activities': [activity.kind.value
                    for activity in record.activities]} for record in records],
        }, indent=2))
        assert all(not isinstance(result, BaseException)
            or isinstance(result, asyncio.CancelledError) for result in task_results), task_results
