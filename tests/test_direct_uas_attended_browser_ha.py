"""Two answered Cards retain their authenticated media through UAS REFER."""

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import json
from dataclasses import replace
from pathlib import Path
import math
import struct

from homeassistant.config_entries import ConfigSubentry
import pytest

from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry, migrate_browser_accounts
from custom_components.voip_stack.ha.configuration.sip_account_identity import async_migrate_account_identities
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from tests.test_sip_phone_transfers_ha import observe_final_refer_reply
from tests.support.shared_codec_browser import Card
from tests.support.shared_codec_peer import measure_tone

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


async def current(card, predicate, seconds=8):
    async with asyncio.timeout(seconds):
        while True:
            stats = await card.command('stats')
            if predicate(stats):
                return stats
            await asyncio.sleep(.03)


def measured(stats, direction, frequency=None):
    streams = [stream for stream in stats['streams'] if stream['direction'] == direction
        and stream['request_id'] in stats['active_media']]
    assert len(streams) == 1, stats
    stream = streams[0]
    fmt = stats['formats'][stream['request_id']][direction == 'rx']
    rate, encoding, channels, _frame = fmt.split(':')
    pcm = Path(stream['file']).read_bytes()
    if frequency is not None:
        return measure_tone(pcm, int(rate), frequency, pcm_format=encoding, channels=int(channels))
    values = struct.unpack('<' + 'h' * (len(pcm) // 2), pcm)
    assert len(values) > int(rate) * .3
    rms = math.sqrt(sum(value * value for value in values) / len(values))
    assert rms == 0
    return {'rms': rms, 'bytes': len(pcm), 'format': fmt}


@pytest.mark.parametrize('registered_phones', [{'l16': ('transfer_a',),
    'audio_codecs': {'transfer_a': 'L16/16000/1'}, 'video': ('transfer_a',)}], indirect=True)
@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('logical_browser', [{'ringing_timeout': 30}], indirect=True)
async def test_two_real_cards_follow_direct_uas_attended_handoff(
    canonical_browser, registered_phones, hass_ws_client, hass_admin_user, tmp_path, monkeypatch,
):
    state = canonical_browser
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    entry = config_entry(state.hass)
    second = ConfigSubentry(subentry_type='phone', title='Second receiver', unique_id='phone:second',
        data={'endpoint_id': 'second', 'name': 'Second receiver', 'kind': 'browser',
              'extension': '222', 'enabled': True})
    state.hass.config_entries.async_add_subentry(entry, second)
    migrate_browser_accounts(state.hass, entry)
    await async_migrate_account_identities(state.hass, entry)
    second = entry.subentries[second.subentry_id]
    from homeassistant.helpers import entity_registry as er
    entity = er.async_get(state.hass).async_get_or_create('event', 'voip_stack',
        'browser-second-call', config_entry=entry, suggested_object_id='browser_second_call')
    endpoint = replace(endpoint_from_subentry(entry, second), device_id='browser-second',
        entity_ids=(entity.entity_id,))
    state.runtime.endpoints.register(endpoint)
    state.runtime.ha_bindings.refresh_config()
    recompute_account_availability(state.hass, {endpoint.endpoint_id})
    identities = (state.browser_endpoint_id, endpoint.endpoint_id)
    cards = (Card(), Card())
    spectator = Card()
    operator = registered_phones[0]
    completed, statuses = observe_final_refer_reply(monkeypatch, username='transfer_a')
    evidence = {}
    original_id = ''
    try:
        for card, device, tone in zip(cards, ('browser-casa', 'browser-second'), (650, 880), strict=True):
            await card.start(state, hass_ws_client, tmp_path / device, hass_admin_user,
                device_id=device, microphone_hz=tone)
        await spectator.start(state, hass_ws_client, tmp_path / 'spectator', hass_admin_user,
            device_id='browser-second')
        await asyncio.to_thread(operator.command,
            f'/dial sip:221@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
        await cards[0].command('wait-answer')
        original_id = state.runtime.softphones[identities[0]]['call_id']
        await cards[0].command('answer')
        evidence['A_before'] = await current(cards[0], lambda s: s['card']['audioReady'] and s['card']['stats'].get('received', 0) > 20)
        await asyncio.to_thread(operator.command, '/hold')
        await asyncio.to_thread(operator.command, '/resume')
        await current(cards[0], lambda s: s['card']['audioReady'])
        await asyncio.to_thread(operator.command,
            f'/atransferstart sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
        await cards[1].command('wait-answer')
        await cards[1].command('answer')
        await current(cards[1], lambda s: s['card']['audioReady'] and s['card']['stats'].get('received', 0) > 20)
        await cards[1].command('hangup')
        await asyncio.to_thread(operator.command, '/atransferabort')
        await asyncio.to_thread(operator.command, '/callfind ' + original_id)
        await asyncio.to_thread(operator.command, '/resume')
        await current(cards[0], lambda s: s['card']['audioReady'] and s['card']['stats'].get('received', 0) > 20)
        evidence['original_HELLO'] = evidence['A_before']['messages'][0]
        assert evidence['original_HELLO']['tx_format'] == '48000:s16le:1:10'
        assert evidence['original_HELLO']['rx_format'] == '48000:s16le:1:20'
        await cards[0].command('microphone', muted=True)
        await current(cards[0], lambda s: s['card']['microphoneMuted'])
        await asyncio.to_thread(operator.command,
            f'/atransferstart sip:222@127.0.0.1:{state.runtime.transport_config["sip_port"]}')
        await cards[1].command('wait-answer')
        await cards[1].command('answer')
        evidence['B_before'] = await current(cards[1], lambda s: s['card']['audioReady'] and s['card']['stats'].get('received', 0) > 20)
        await asyncio.to_thread(operator.command, '/atransferexec')
        await asyncio.wait_for(completed.wait(), 5)
        assert statuses[-1] == (200, 200)
        evidence['refer_statuses'] = statuses
        for card in cards:
            await current(card, lambda s: s['card']['active'] and s['card']['audioReady']
                and s['card']['callId'] == original_id and s['card']['stats'].get('received', 0) > 40)
        assert (await cards[0].command('stats'))['card']['microphoneMuted']
        for card in cards:
            await card.command('reset-audio')
        await asyncio.sleep(.8)
        muted = [await card.command('stats') for card in cards]
        evidence['muted_PCM'] = {'A_tx': measured(muted[0], 'tx'), 'B_rx': measured(muted[1], 'rx'),
            'B_tx': measured(muted[1], 'tx', 880), 'A_rx': measured(muted[0], 'rx', 880)}
        await cards[0].command('microphone', muted=False)
        for card in cards:
            await card.command('reset-audio')
        await asyncio.sleep(.8)
        restored = [await card.command('stats') for card in cards]
        evidence['duplex_PCM'] = {'A_tx': measured(restored[0], 'tx', 650), 'B_rx': measured(restored[1], 'rx', 650),
            'B_tx': measured(restored[1], 'tx', 880), 'A_rx': measured(restored[0], 'rx', 880)}
        assert all(not stats['errors'] for stats in restored)
        evidence['local_HELLO'] = [stats['messages'][-1] for stats in restored]
        assert all(hello['media_transport'] == 'websocket'
            and hello['selected_tx_rtp_format'] == hello['selected_rx_rtp_format'] == ''
            and hello['audio_direction'] == 'sendrecv' for hello in evidence['local_HELLO'])
        watching = await spectator.command('stats')
        assert watching['media_connections'] == 0 and not watching['card']['localMediaCallId']
        evidence['spectator_media_connections'] = watching['media_connections']
        assert watching['card']['mediaHandoff'] == {
            'previous_call_id': evidence['B_before']['card']['callId'], 'endpoint_id': identities[1]}
        evidence['public_marker'] = watching['card']['mediaHandoff']
        spectator_query = await spectator.command('snapshot')
        assert spectator_query['media_handoff'] == watching['card']['mediaHandoff']
        assert spectator_query['media_owner'] == 'other'
        await cards[0].command('hangup')
        from tests.test_browser_logical_availability_ha import resources
        async with asyncio.timeout(5):
            while state.calls.sessions or not resources(state)['call_scoped_quiescent']:
                await asyncio.sleep(.02)
        evidence['cleanup'] = resources(state)
        for card in cards:
            ended = await current(card, lambda s: not s['card']['localMediaCallId'] and not s['active_media'])
            assert not ended['card']['active'] and ended['card']['contextState'] is None
            assert ended['card']['tracks'] == []
    finally:
        evidence['after'] = [await card.command('stats') for card in cards if card.process is not None and card.process.returncode is None]
        evidence['snapshots'] = [_ha_softphone_state(state.hass, endpoint) for endpoint in identities]
        (tmp_path / 'DIRECT-UAS-TWO-CARDS.json').write_text(json.dumps(evidence, indent=2))
        from custom_components.voip_stack.pbx.call.termination import TerminationIntent
        for session in list(state.calls.sessions.values()):
            barrier = state.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, 'test_cleanup'), generation=session.generation)
            if barrier is not None:
                await barrier
        for peer in registered_phones:
            if peer.proc.poll() is None:
                await asyncio.to_thread(peer.command, '/hangupall')
        for card in (*cards, spectator):
            await card.close()
