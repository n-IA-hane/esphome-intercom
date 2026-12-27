"""A rendered Fanvil Casa key picks up the real P4-to-browser SIP route."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from contextlib import suppress
import json
import logging
import math
import os
from pathlib import Path
import socket
import struct
import wave
from xml.etree import ElementTree

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from homeassistant.config_entries import ConfigSubentry
from custom_components.voip_stack.ha.device.phone_profile import render_phone_bundle
from custom_components.voip_stack.ha.configuration.profile_keys import resolve_phone_keys
from custom_components.voip_stack.ha.runtime.phone_profile_catalog import decode_profile_bundle
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase, SessionPhase
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_browser_logical_availability_ha import open_browser_ws, ws_request
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account

pytestmark = pytest.mark.ha


def _catalog():
    configured = os.environ.get('VOIP_PHONE_PROFILE_CATALOG_PATH')
    if not configured:
        pytest.skip('The separate, explicit phone-profile catalog is required')
    root = Path(configured)
    manifest = json.loads((root / 'manifest.json').read_text())
    metadata = next(item for item in manifest['profiles'] if item['id'] == 'fanvil/x3u-pro')
    return decode_profile_bundle((root / metadata['bundle']['path']).read_bytes(), metadata)


def _power(samples, rate, frequency):
    return abs(sum(value * complex(math.cos(2 * math.pi * frequency * index / rate),
                                  math.sin(2 * math.pi * frequency * index / rate))
                   for index, value in enumerate(samples)))


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('registered_phones', [{'manual': 'transfer_b'}], indirect=True)
@pytest.mark.parametrize('hangup_side', ['p4', 'fanvil'])
async def test_rendered_casa_blf_pickup_retains_p4_caller_duplex_voice_and_cleanup(
    trunks, registered_phones, tmp_path, caplog, hangup_side, hass_admin_user, hass_ws_client,
):
    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents

    profile, templates = _catalog()
    caplog.set_level(logging.DEBUG, logger="custom_components.voip_stack.drivers.sip.sip_listener")
    lab = trunks
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, 'parking': {**entry.data['parking'], 'enabled': True},
        'sip_registrar_enabled': True})
    lab.runtime.transport_config['sip_registrar_enabled'] = True
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    for username in ('transfer_a', 'transfer_b', 'transfer_c', 'Casa', 'P4'):
        name = {'P4': 'Waveshare P4 Touch'}.get(username, username)
        existing = next((row for row in entry.subentries.values()
            if row.subentry_type == 'phone' and row.data.get('username') == username), None)
        if existing is None:
            lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type='phone', title=name,
                unique_id='phone:' + username, data={'kind': 'sip_account', 'name': name, 'username': username,
                    'password': 'isolated-test-only', 'username_source': 'user'}))
        else:
            assert existing.data['password'] == 'isolated-test-only'
    sync_registry_from_entry(lab.hass, entry)
    casa, p4 = lab.runtime.endpoints.require('Casa'), lab.runtime.endpoints.require('P4')
    registrar = _integration_services(lab.hass).get('registrar')
    registrar.update_accounts([SipAccount(row.data['username'], row.data['name'], row.data['password'])
        for row in entry.subentries.values() if row.subentry_type == 'phone'])
    registrar.enabled = True
    created_bindings = lab.runtime.ha_bindings is None
    if created_bindings:
        lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime,
            lambda identities: recompute_account_availability(lab.hass, identities))
    bindings = lab.runtime.ha_bindings
    physical = {'lines': [{'slot': '1', 'endpoint_id': 'transfer_c'}], 'keys': [
        {'slot': '3', 'line': '1', 'function': 'blf', 'target': casa.endpoint_id, 'label': 'Casa'}]}
    context = {'physical': {'name': 'Fanvil fixture', 'mac': '020000000003'},
        'lines': [{'slot': 1, 'username': 'transfer_c', 'password': 'isolated-test-only',
                   'server': '127.0.0.1', 'port': lab.runtime.transport_config['sip_port'], 'transport': 'udp'}],
        'keys': resolve_phone_keys(lab.runtime, physical, profile)}
    files, _ = render_phone_bundle(profile, templates, context)
    value = ElementTree.fromstring(next(iter(files.values()))).findtext('./dsskey/dssSide/Fkey/Value')
    assert value == 'Casa@1/bcpickup+Casa'
    pickup_uri = value.split('/bc', 1)[1]

    account = sip_test_account(lab, p4.endpoint_id)
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    caller = SipCallClient(local_ip='127.0.0.2', local_name=p4.name, local_uri_user=p4.username,
        username=account.username, password=account.password, local_sip_port=0,
        local_rtp_port=audio.getsockname()[1], supported_send_formats=[AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=10)],
        supported_recv_formats=[AudioFormat(48000, frame_ms=10), AudioFormat(16000, frame_ms=20)],
        supported_send_rtp_formats=(sdp.RtpPcmFormat(96, "L16", 48000, 1, 10), sdp.RtpPcmFormat(97, "L16", 16000, 1, 20)),
        supported_recv_rtp_formats=(sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=20), sdp.RtpPcmFormat(97, "L16", 16000, 1, 20, max_frame_ms=20)))
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=('127.0.0.2', 0))
    caller.local_sip_port = caller.transport.get_extra_info('sockname')[1]
    picker = registered_phones[2]
    media_task = final = dialog_reader = None
    original = document = None
    presence = bind_entry_documents(lab.hass, lab.runtime)
    try:
        if created_bindings:
            await bindings.async_start()
        await bindings.async_set_popup_binding(hass_admin_user.id, 'fanvil-casa-fixture', casa.endpoint_id, True)
        document = await open_browser_ws(lab, hass_ws_client)
        await ws_request(document, 'voip_stack/subscribe_browser_terminal',
            endpoint_id=casa.endpoint_id, document_id='fanvil-casa-fixture', connection_epoch=1)
        assert lab.runtime.browser_documents.count(casa.endpoint_id) == 1
        from custom_components.voip_stack.core.sip_auth import build_digest_authorization
        registrar_uri = f"sip:127.0.0.1:{lab.runtime.transport_config['sip_port']}"
        async def register(cseq, authorization=''):
            headers = [('Via', f'SIP/2.0/UDP 127.0.0.2:{caller.local_sip_port};branch=z9hG4bK-p4-register-{cseq};rport'),
                ('From', '<sip:P4@127.0.0.1>;tag=p4-register'), ('To', '<sip:P4@127.0.0.1>'),
                ('Call-ID', 'fanvil-p4-registration'), ('CSeq', f'{cseq} REGISTER'),
                ('Contact', f'<sip:P4@127.0.0.2:{caller.local_sip_port}>'), ('Expires', '120')]
            if authorization:
                headers.append(('Authorization', authorization))
            caller.transport.sendto(sip.build_request('REGISTER', registrar_uri, headers),
                ('127.0.0.1', lab.runtime.transport_config['sip_port']))
            raw, _address = await asyncio.wait_for(caller.queue.get(), 2)
            return sip.parse_message(raw)
        challenge = await register(1)
        assert challenge.status_code == 401
        authorization = build_digest_authorization(challenge_header=challenge.header('WWW-Authenticate'),
            username='P4', password=account.password, method='REGISTER', uri=registrar_uri)
        assert (await register(2, authorization)).status_code == 200
        assert registrar.registered_contacts('P4')
        lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
        lab.runtime.directory.replace(lab.roster)
        assert bindings.has_binding('Casa')
        assert await caller.invite(target='Casa', remote_host='127.0.0.1',
            remote_sip_port=lab.runtime.transport_config['sip_port'], timeout=3) == 'ringing'
        original = lab.calls.get_session(caller.dialog_ids.call_id)
        assert original is not None
        async with asyncio.timeout(3):
            while not any(leg.kind is LegKind.BROWSER and leg.endpoint_id == casa.endpoint_id
                          and leg.phase is LegPhase.RINGING for leg in original.legs.values()):
                await asyncio.sleep(.01)
        assert original.phase is SessionPhase.RINGING
        assert casa.endpoint_id in original.endpoint_claims
        assert original.participants.source_endpoint_id == p4.endpoint_id
        original_call_id = original.call_id
        final = asyncio.create_task(caller.wait_for_final(timeout=4))
        await asyncio.to_thread(picker.dial, pickup_uri)
        assert await final == 'in_call'
        # The real P4 keeps processing connected identity and terminal SIP
        # requests after its initial INVITE transaction has completed.
        dialog_reader = asyncio.create_task(caller.wait_for_dialog_termination())
        assert original.call_id == original_call_id and len(lab.calls.sessions) == 1
        assert not lab.runtime.endpoints.require(casa.endpoint_id).active_call_id
        assert lab.runtime.endpoints.require('transfer_c').active_call_id == original_call_id
        assert (caller.dialog.send_format.sample_rate, caller.dialog.send_format.frame_ms) == (16000, 20)
        assert (caller.dialog.recv_format.sample_rate, caller.dialog.recv_format.frame_ms) == (48000, 10)
        assert any('SIP RX INVITE sip:pickup+Casa@' in record.getMessage() for record in caplog.records)
        async def send_p4_voice():
            sequence = timestamp = 0
            while True:
                samples = [round(8000 * math.sin(2 * math.pi * 880 * (timestamp + index) / 16000)) for index in range(320)]
                packet = rtp.build_packet(rtp.RtpPacket(caller.dialog.send_format.payload_type,
                    sequence, timestamp, 0x50440001, struct.pack('!320h', *samples)))
                await lab.hass.loop.sock_sendto(audio, packet, (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port))
                sequence = (sequence + 1) & 65535
                timestamp += 320
                await asyncio.sleep(.02)
        media_task = asyncio.create_task(send_p4_voice())
        received = []
        async with asyncio.timeout(4):
            while len(received) < 4800:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                assert packet.payload_type == caller.dialog.recv_format.payload_type
                received.extend(struct.unpack('!'+str(len(packet.payload)//2)+'h', packet.payload))
        assert _power(received[-4800:], 48000, 650) > _power(received[-4800:], 48000, 880) * 5
        relay = lab.calls.resource_for(original.call_id, 'relay')
        async with asyncio.timeout(4):
            while relay.left_tx_packets < 50 or relay.right_tx_packets < 50:
                await asyncio.sleep(.02)
        media_task.cancel()
        await asyncio.gather(media_task, return_exceptions=True)
        if hangup_side == 'p4':
            await caller.terminate(timeout=1)
        else:
            await asyncio.to_thread(picker.hangup)
        async with asyncio.timeout(4):
            while lab.calls.sessions:
                await asyncio.sleep(.01)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert all(not item.active_call_id for item in lab.runtime.endpoints.endpoints)
        await asyncio.to_thread(picker.close)
        heard = False
        for path in (tmp_path / 'transfer_c').glob('*-dec.wav'):
            with wave.open(str(path), 'rb') as wav:
                rate = wav.getframerate()
                samples = struct.unpack('<'+str(wav.getnframes())+'h', wav.readframes(wav.getnframes()))[-1600:]
            heard |= bool(len(samples) >= 800 and _power(samples, rate, 880) > _power(samples, rate, 650) * 5)
        assert heard, 'Independent Fanvil peer did not decode the P4 microphone tone'
    finally:
        for task in (media_task, final, dialog_reader):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (media_task, final, dialog_reader) if task is not None), return_exceptions=True)
        with suppress(Exception):
            await caller.terminate(timeout=1)
        await caller.close()
        audio.close()
        if document is not None:
            await document.close()
        presence.close()
        if created_bindings:
            await bindings.async_close()
            lab.runtime.ha_bindings = None
        else:
            await bindings.async_set_popup_binding(hass_admin_user.id, 'fanvil-casa-fixture', casa.endpoint_id, False)
        if original is not None and original.live:
            from custom_components.voip_stack.pbx.call.termination import TerminationIntent
            await lab.calls.request_termination(original.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
