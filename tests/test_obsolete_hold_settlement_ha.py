"""A retired REFER leg cannot publish or terminate through an old media commit."""

from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
from dataclasses import replace
import json
import logging

import pytest

from custom_components.voip_stack.pbx.call.phases import LegPhase
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.drivers.sip.sip_server_dialogs import SipServerDialogs
from custom_components.voip_stack.drivers.sip.sip_listener import SipUdpEndpoint
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_sip_phone_transfers_ha import registered_phones as registered_phones
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks
from tests.test_sip_video_pickup_intent_ha import (
    test_replacement_video_phone_does_not_inherit_old_card_camera_off as run_video_route,
)

pytestmark = pytest.mark.ha


def install_media_observer(monkeypatch, manager, callback):
    holders = [manager, *manager._dialog_endpoints()]
    if manager.tcp_server is not None:
        holders.append(manager.tcp_server)
    for owner in holders:
        native = owner.on_media_update

        async def update(previous, updated, method, native=native):
            result = await native(previous, updated, method)
            return await callback(previous, updated, result)

        monkeypatch.setattr(owner, 'on_media_update', update)


def commit_errors(caplog):
    return [record for record in caplog.records
        if record.name.endswith('.sip_server_dialogs') and record.levelno >= logging.ERROR
        and 'SIP in-dialog media commit failed' in record.getMessage()]


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('registered_phones', [{'video': ('transfer_a', 'transfer_b'),
    'h264_profile_level_id': '42c01f'}], indirect=True)
async def test_refer_retires_joined_uas_leg_while_its_accepted_hold_waits(
    registered_phones, trunks, monkeypatch, tmp_path, caplog, hass_admin_user,
):
    runtime = trunks
    calls = runtime.calls
    manager = runtime.runtime.services.get('udp_listener')
    entered, release, closing, release_bye, settled = (asyncio.Event() for _ in range(5))
    state = {}

    async def observe(previous, updated, result):
        session = calls.get_session(calls.resolve_session_id(updated.call_id))
        if (state or session is None or updated.call_id != calls.bridge_link_for(session.call_id)
                or updated.remote_audio_direction != 'sendonly' or result.commit is None):
            return result
        state.update(wire_id=updated.call_id, previous=previous, session=session, token=session.token,
            leg=session.legs[updated.call_id], key=manager.dialog_key(updated.call_id),
            relay=calls.resource_for(session.call_id, 'relay'))

        async def commit():
            entered.set()  # The UAS sent and armed its 200 before invoking commit.
            await release.wait()
            await result.commit()

        async def rollback():
            if result.rollback is not None:
                await result.rollback()
            state['rolled_back'] = True

        return replace(result, commit=commit, rollback=rollback)

    install_media_observer(monkeypatch, manager, observe)
    native_bye = manager.async_send_bye

    async def delay_retired_bye(call_id='', **kwargs):
        if call_id == state.get('wire_id'):
            closing.set()
            await release_bye.wait()
        return await native_bye(call_id, **kwargs)

    monkeypatch.setattr(manager, 'async_send_bye', delay_retired_bye)
    native_dispatch = SipUdpEndpoint._handle_parsed_message

    async def defer_peer_bye(endpoint, request, *args, **kwargs):
        if request.method == 'BYE' and request.header('Call-ID') == state.get('wire_id'):
            await release_bye.wait()
        return await native_dispatch(endpoint, request, *args, **kwargs)

    monkeypatch.setattr(SipUdpEndpoint, '_handle_parsed_message', defer_peer_bye)
    native_answer = SipServerDialogs._answer_dialog_offer

    async def answer(endpoint, request, *args, **kwargs):
        try:
            return await native_answer(endpoint, request, *args, **kwargs)
        finally:
            if request.header('Call-ID') == state.get('wire_id'):
                settled.set()

    monkeypatch.setattr(SipServerDialogs, '_answer_dialog_offer', answer)

    async def release_after_refer():
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(closing.wait(), 5)
            session, token, leg = state['session'], state['token'], state['leg']
            assert calls.get_session(token.call_id, generation=token.generation) is session
            assert session.live and session.owner == 'parking'
            assert session.legs.get(state['wire_id']) is None and leg.phase is LegPhase.CLOSING
            assert manager.dialog_key(state['wire_id']) == state['key']
            assert manager.invite_for_call(state['wire_id']) is state['previous']
            assert state['relay']._stop_requested
            release.set()
            await asyncio.wait_for(settled.wait(), 3)
            evidence = {'logical_call_id': session.call_id, 'generation': token.generation,
                'wire_id': state['wire_id'], 'phase': leg.phase.value,
                'same_dialog_key_after_settlement': manager.dialog_key(state['wire_id']) == state['key'],
                'old_contract_not_installed': manager.invite_for_call(state['wire_id']) is state['previous'],
                'rolled_back': state.get('rolled_back', False),
                'logical_owner': session.owner, 'logical_live': session.live,
                'commit_errors': [record.getMessage() for record in commit_errors(caplog)]}
            (tmp_path / 'obsolete-settlement.json').write_text(json.dumps(evidence, indent=2) + '\n')
            assert evidence['same_dialog_key_after_settlement']
            assert evidence['old_contract_not_installed']
            assert evidence['rolled_back']
        finally:
            release.set()
            release_bye.set()

    controller = asyncio.create_task(release_after_refer())
    try:
        await run_video_route(registered_phones, runtime, monkeypatch, tmp_path,
            source_intent='sendrecv', source_role='uas', hass_admin_user=hass_admin_user)
        await controller
        assert not commit_errors(caplog), 'The retired leg was misreported as an active media failure'
        assert not calls.sessions and not get_parking_lot(runtime.hass).calls
    finally:
        release.set()
        release_bye.set()
        if not controller.done():
            controller.cancel()
        await asyncio.gather(controller, return_exceptions=True)


@pytest.mark.parametrize('trunks', [True], indirect=True)
async def test_active_joined_uas_media_failure_still_reports_and_terminates(
    registered_phones, trunks, monkeypatch, caplog,
):
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        'parking': {**entry.data['parking'], 'enabled': True}})
    source, picker, _ = registered_phones
    calls = runtime.calls
    manager = runtime.runtime.services.get('udp_listener')
    failed = asyncio.Event()

    async def observe(previous, updated, result):
        session = calls.get_session(calls.resolve_session_id(updated.call_id))
        if (session is None or updated.call_id != calls.bridge_link_for(session.call_id)
                or updated.remote_audio_direction != 'sendonly' or result.commit is None):
            return result
        token, leg, key = session.token, session.legs[updated.call_id], manager.dialog_key(updated.call_id)

        async def fail():
            assert calls.get_session(token.call_id, generation=token.generation) is session
            assert session.live and session.legs.get(updated.call_id) is leg
            assert leg.phase is LegPhase.ANSWERED and manager.dialog_key(updated.call_id) == key
            obsolete = getattr(result, '_is_obsolete', None)
            assert obsolete is None or not obsolete()
            failed.set()
            # Irrecoverable media failures may start their own cleanup before
            # rollback returns. That closing state is not proof of supersession.
            calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, 'controlled_active_media_failure'),
                generation=token.generation)
            raise RuntimeError('controlled failure in an active accepted media commit')

        return replace(result, commit=fail)

    install_media_observer(monkeypatch, manager, observe)
    try:
        await asyncio.to_thread(source.dial, '700')
        await asyncio.to_thread(picker.dial, '701')
        await asyncio.to_thread(picker.command, '/hold')
        await asyncio.wait_for(failed.wait(), 3)
        async with asyncio.timeout(5):
            while calls.sessions:
                for peer in registered_phones:
                    peer.read()
                await asyncio.sleep(.01)
        assert len(commit_errors(caplog)) == 1
        assert not get_parking_lot(runtime.hass).calls
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        for session in list(calls.sessions.values()):
            await calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(calls.terminate_call_wait, 'test_done'))


@pytest.mark.parametrize('trunks', [True], indirect=True)
async def test_failure_rollback_closing_only_its_leg_is_not_supersession(
    registered_phones, trunks, monkeypatch, caplog, tmp_path,
):
    runtime = trunks
    calls = runtime.calls
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        'parking': {**entry.data['parking'], 'enabled': True}})
    source, picker, _ = registered_phones
    manager = runtime.runtime.services.get('udp_listener')
    settled = asyncio.Event()
    state = {}
    native_answer = SipServerDialogs._answer_dialog_offer

    async def answer(endpoint, request, *args, **kwargs):
        try:
            return await native_answer(endpoint, request, *args, **kwargs)
        finally:
            if request.header('Call-ID') == state.get('wire_id'):
                settled.set()

    monkeypatch.setattr(SipServerDialogs, '_answer_dialog_offer', answer)

    async def observe(previous, updated, result):
        session = calls.get_session(calls.resolve_session_id(updated.call_id))
        if (session is None or updated.call_id != calls.bridge_link_for(session.call_id)
                or updated.remote_audio_direction != 'sendonly' or result.commit is None):
            return result
        leg = session.legs[updated.call_id]
        state.update(wire_id=updated.call_id, session=session, token=session.token, leg=leg)

        async def fail():
            assert session.live and session.legs.get(updated.call_id) is leg
            assert leg.phase is LegPhase.ANSWERED
            raise RuntimeError('active media failure with partial rollback cleanup')

        async def rollback():
            if result.rollback is not None:
                await result.rollback()
            await leg.close('controlled_partial_media_failure')
            calls.remove_leg(session.call_id, updated.call_id)
            calls.forget_bridge_link(session.call_id)
            assert session.live and session.owner == 'bridge'

        return replace(result, commit=fail, rollback=rollback)

    install_media_observer(monkeypatch, manager, observe)
    try:
        await asyncio.to_thread(source.dial, '700')
        await asyncio.to_thread(picker.dial, '701')
        await asyncio.to_thread(picker.command, '/hold')
        await asyncio.wait_for(settled.wait(), 4)
        session, token = state['session'], state['token']
        assert calls.get_session(token.call_id, generation=token.generation) is session
        assert session.live and session.owner == 'bridge'
        assert state['leg'].phase is LegPhase.CLOSED and state['wire_id'] not in session.legs
        (tmp_path / 'partial-rollback.json').write_text(json.dumps({
            'logical_live': session.live, 'owner': session.owner, 'leg_phase': state['leg'].phase.value,
            'wire_dialog_retired': manager.dialog_key(state['wire_id']) is None,
            'errors': [record.getMessage() for record in commit_errors(caplog)]}, indent=2) + '\n')
        assert len(commit_errors(caplog)) == 1, 'Rollback retirement hid the genuine media failure'
    finally:
        for session in list(calls.sessions.values()):
            await calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(calls.terminate_call_wait, 'test_done'))
