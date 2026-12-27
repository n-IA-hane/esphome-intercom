"""Contact-scoped OPTIONS optimization and one bounded initial-INVITE fallback."""

import asyncio
import re

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import available_audio_codecs
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.composition.routing import endpoint_dialing
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.runtime.entry import integration_services
from .test_sip_capabilities_ha import RegisteredPeer, register_peer, wait_until
from .test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account

pytestmark = pytest.mark.ha


class CapabilityFallbackPeer(RegisteredPeer):
    """Use the maintained independent peer; script only the final response."""

    def __init__(self, lab, reject):
        super().__init__('known', receive_twenty=True)
        self.lab = lab
        self.reject = reject
        self.observed = []
        self.owners = []

    def datagram_received(self, raw, address):
        request = sip.parse_message(raw)
        if request.is_request and request.method in {'INVITE', 'ACK'}:
            self.observed.append((request, address))
        if request.method == 'INVITE':
            self.owners.append(tuple(sorted((session.call_id, tuple(session.legs))
                for session in self.lab.calls.sessions.values())))
            if self.reject:
                self.invites.put_nowait(request)
                self.answer(request, address, 488)
                return
        super().datagram_received(raw, address)


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('phase', ['fresh_contact_restricts', 'one_488_fallback'])
async def test_registered_options_profile_and_488_fallback_keep_one_driver(trunks, monkeypatch, phase, caplog):
    lab = trunks
    registrar = integration_services(lab.hass).get('registrar')
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount('caps', 'Caps', 'fixture-only')])
    transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: CapabilityFallbackPeer(lab, reject=phase == 'one_488_fallback'), local_addr=('127.0.0.1', 0))
    account = sip_test_account(lab, 'bedroom1')
    caller = SipCallClient(local_ip='127.0.0.2', local_name='Independent caller', local_sip_port=0,
        username=account.username, password=account.password, local_rtp_port=36000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=('127.0.0.2', 0))
    caller.local_sip_port = caller.transport.get_extra_info('sockname')[1]
    native_client = endpoint_dialing.SipCallClient
    created = []

    def create_client(**kwargs):
        client = native_client(**kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(endpoint_dialing, 'SipCallClient', create_client)
    try:
        await register_peer(lab, peer)
        probe, _ = await asyncio.wait_for(peer.options.get(), 1)
        assert probe.header('Accept') == 'application/sdp'
        await wait_until(lambda: registrar.registered_contacts('caps')[0].capabilities is not None)
        binding = registrar.registered_contacts('caps')[0]
        first_observation = binding.capability_observation_id
        assert binding.capability_generation and binding.source_port == transport.get_extra_info('sockname')[1]
        assert not lab.calls.sessions
        automation = [row for row in lab.roster if row.metadata.get('virtual_endpoint') == 'automation']
        lab.roster[:] = [*compose_directory_entries(lab.hass, [], registrar.registered_roster_entries()), *automation]
        lab.runtime.directory.replace(lab.roster)
        result = await caller.invite(target='caps', remote_host='127.0.0.1',
            remote_sip_port=lab.runtime.transport_config['sip_port'], timeout=2)
        if result == 'ringing':
            result = await caller.wait_for_final(timeout=2)
        requests = [message for message, _ in peer.observed if message.method == 'INVITE']
        if phase == 'fresh_contact_restricts':
            assert result == 'in_call'
            assert len(requests) == 1
            formats = sdp.offered_pcm_formats(requests[0].body)
            assert {fmt.encoding for fmt in formats} == {'L16'}, 'Fresh Contact OPTIONS must restrict the complete offer'
            assert {(fmt.encoding, fmt.sample_rate, fmt.channels) for fmt in formats} == {
                ('L16', 48000, 1), ('L16', 16000, 1)}, 'The exact Contact catalog must bound mappings too'
            assert [fmt.sample_rate for fmt in formats] == [16000, 48000]
            assert sdp.parse_sdp(requests[0].body)['ptime'] == 20
            # The final answer selects L16/16000 even though OPTIONS listed 48000 first.
            dialog = created[0].dialog
            assert (dialog.send_format.sample_rate, dialog.recv_format.sample_rate) == (16000, 16000)
            caller.bye()
        else:
            assert len(requests) == 2, 'The same initial driver must retry one rejected OPTIONS restriction'
            first, second = requests
            ack = [message for message, _ in peer.observed if message.method == 'ACK']
            assert len(ack) == 2
            assert [message.method for message, _ in peer.observed] == ['INVITE', 'ACK', 'INVITE', 'ACK']
            assert first.header('Call-ID') == second.header('Call-ID') and first.header('From') == second.header('From')
            assert sip.parse_cseq(second.header('CSeq')).number == sip.parse_cseq(first.header('CSeq')).number + 1
            assert sip.parse_via(first.header('Via')).branch != sip.parse_via(second.header('Via')).branch
            assert ack[0].header('Via') == first.header('Via') and ack[0].header('CSeq').split()[0] == first.header('CSeq').split()[0]
            assert len({address for message, address in peer.observed if message.method == 'INVITE'}) == 1
            assert re.search(rb'm=audio (\d+)', first.body).group(1) == re.search(rb'm=audio (\d+)', second.body).group(1)
            expected = {'OPUS', 'G722', 'PCMA', 'PCMU'} & set(available_audio_codecs())
            assert {fmt.encoding for fmt in sdp.offered_pcm_formats(second.body)} == expected
            assert peer.owners[0] and peer.owners[0] == peer.owners[1]
            await wait_until(lambda: binding.capabilities_fresh and binding.capability_observation_id != first_observation)
            failures = [r.getMessage() for r in caplog.records if "Peer rejected initial INVITE" in r.getMessage()
                        and first.header("Call-ID") in r.getMessage()]
            assert len(failures) == 1
            assert "SIP 488" in failures[0] and "PCMA/8000" in failures[0]
            assert "Authorization" not in failures[0] and "sip:" not in failures[0]
        assert len(created) == 1, 'Capability fallback must retain its original SipCallClient'
        await wait_until(lambda: not lab.calls.sessions)
    finally:
        if caller.dialog is not None:
            caller.bye()
        await caller.close()
        transport.close()
