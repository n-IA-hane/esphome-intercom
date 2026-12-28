"""One initial UAC owner retains its flow through an OPTIONS-profile rejection."""

import asyncio
from dataclasses import replace
from hashlib import new as new_hash
import re
import socket

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.core.rtp_capabilities import PeerEvidence
from custom_components.voip_stack.core.sip_contacts import ContactOptionsEvidence
from custom_components.voip_stack.drivers.sip.peer_capabilities import SipAudioCapabilityProfile
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from .test_sip_capabilities_ha import CAPS

pytestmark = pytest.mark.ha


def profile(policy=None, *, known=True):
    baseline = negotiator.sip_offer_plan(codec_policy=policy, baseline=True)
    if not known:
        return SipAudioCapabilityProfile.from_plan(baseline, codec_policy=policy)
    evidence = replace(PeerEvidence.from_options(sdp.options_capabilities(CAPS + b'a=maxptime:20\r\n')),
        complete=True)
    plan = negotiator.sip_offer_plan(evidence, codec_policy=policy)
    now = asyncio.get_running_loop().time()
    proof = ContactOptionsEvidence('peer', 'sip:peer@127.0.0.1:5099', 'binding', (),
        'Fixture', now, now + 300, 'observation')
    return SipAudioCapabilityProfile.from_plan(plan, codec_policy=policy,
        fallback_plan=baseline, options=proof)


async def exchange(script, *, policy=None, known=True, observation_current=True):
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media.bind(('127.0.0.1', 0))
    client = SipCallClient(local_ip='127.0.0.1', local_name='HA', local_sip_port=5060,
        local_rtp_port=media.getsockname()[1], username='ha', password='fixture-only',
        codec_policy=policy, audio_profile=profile(policy, known=known))
    client.audio_rtp_socket = media
    raw, socket_ids, invalidated = [], [], []
    flags = {'binding': True, 'observation': observation_current}

    class Transport:
        closed = False

        def sendto(self, data, address):
            raw.append((bytes(data), address))
            if sip.parse_message(data).method == 'INVITE':
                socket_ids.append(id(client.audio_rtp_socket))

        def get_extra_info(self, name):
            return ('127.0.0.1', 5060) if name == 'sockname' else None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    transport = Transport()
    client.transport = transport
    client.options_binding_current = lambda: flags['binding']
    client.options_source_current = lambda: flags['observation']
    client.invalidate_contact_options = lambda: invalidated.append(True)
    steps = iter(script)

    async def read(_timeout):
        if transport.is_closing():
            raise ConnectionError("Fixture signaling transport is closed")
        step = next(steps, 'timeout')
        if step == 'timeout':
            # The socket boundary waits for its deadline before reporting no data.
            await asyncio.sleep(_timeout)
            return None
        requests = [sip.parse_message(data) for data, _address in raw
                    if sip.parse_message(data).method == 'INVITE']
        request = requests[0] if step in {'duplicate488', 'late200'} else requests[-1]
        if step == 'cancel':
            client.request_cancel()
        if step == 'epoch':
            flags['binding'] = False
        status = 200 if step == 'late200' else 407 if step == '407' else 486 if step == '486' else 488
        tag = 'old' if request is requests[0] or len(requests) == 1 else 'new'
        headers = [(key, request.header(key)) for key in ('Via', 'From', 'Call-ID', 'CSeq')]
        headers.append(('To', request.header('To') + ';tag=' + tag))
        if status == 407:
            headers.append(('Proxy-Authenticate', 'Digest realm="provider.example", nonce="fixture-nonce", '
                'algorithm=SHA-256, qop="auth-int"'))
        body = request.body if status == 200 else b''
        if body:
            headers.extend((('Content-Type', 'application/sdp'), ('Contact', '<sip:peer@127.0.0.1:5099>')))
        return sip.parse_message(sip.build_response(status, 'Fixture response', headers, body)), ('127.0.0.1', 5099)

    client._read_response = read
    try:
        result = await client.invite(target='peer', remote_host='127.0.0.1', remote_sip_port=5099,
            request_uri='sip:peer@127.0.0.1:5099;transport=udp', timeout=.2)
        return {'result': result, 'raw': raw, 'messages': [sip.parse_message(data) for data, _address in raw],
                'socket_ids': socket_ids, 'invalidated': invalidated, 'transport_same': client.transport is transport,
                'pending': client._pending_invite_body, 'local': client._local_sdp_body.encode(),
                'dialog': client.dialog, 'rtp_port': media.getsockname()[1]}
    finally:
        transport.close()
        await client.close()
        media.close()


@pytest.mark.parametrize('manual', [False, True])
async def test_initial_488_replaces_only_the_options_profile_once(socket_enabled, manual):
    value = await exchange(['488', '488'], policy=CodecPolicy(('L16',)) if manual else None)
    messages = value['messages']
    assert [message.method for message in messages] == ['INVITE', 'ACK', 'INVITE', 'ACK']
    first, ack, second, _last_ack = messages
    assert first.header('Call-ID') == second.header('Call-ID')
    assert first.header('From') == second.header('From') and first.header('To') == second.header('To')
    assert sip.parse_cseq(second.header('CSeq')).number == sip.parse_cseq(first.header('CSeq')).number + 1
    assert sip.parse_via(first.header('Via')).branch != sip.parse_via(second.header('Via')).branch
    assert ack.header('Via') == first.header('Via')
    assert ack.header('CSeq').split()[0] == first.header('CSeq').split()[0]
    assert len(set(value['socket_ids'])) == 1 and value['transport_same']
    assert len({address for _data, address in value['raw']}) == 1
    assert re.search(rb'm=audio (\d+)', first.body).group(1) == re.search(rb'm=audio (\d+)', second.body).group(1)
    origins = [re.search(rb'(?m)^o=\S+ (\S+) (\d+) ', message.body).groups() for message in (first, second)]
    assert origins[0][0] == origins[1][0] and int(origins[1][1]) == int(origins[0][1]) + 1
    assert second.body == value['pending'] == value['local']
    assert value['invalidated'] == [True] and value['dialog'] is None
    if manual:
        assert {fmt.encoding for fmt in sdp.offered_pcm_formats(second.body)} == {'L16'}


@pytest.mark.parametrize('step', ['486', 'timeout', 'cancel', 'epoch'])
async def test_final_busy_timeout_cancel_and_contact_replacement_never_trigger_profile_retry(socket_enabled, step):
    value = await exchange([step])
    assert sum(message.method == 'INVITE' for message in value['messages']) == 1
    assert not value['invalidated'] and value['dialog'] is None


@pytest.mark.parametrize('late_trying', [False, True])
async def test_lost_udp_transport_retires_the_silent_invite_reader(socket_enabled, late_trying):
    """A closed socket cannot deliver a late INVITE or CANCEL response."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(('127.0.0.1', 0))
        peer.setblocking(False)
        client = SipCallClient(local_ip='127.0.0.1', local_name='HA', local_sip_port=0,
            local_rtp_port=41000, audio_profile=profile(known=False))
        try:
            assert await client.invite(target='peer', remote_host='127.0.0.1',
                remote_sip_port=peer.getsockname()[1], timeout=.1) == 'timeout'
            reader = client.retiring_initial_invite
            assert reader is not None and not reader.done()
            if late_trying:
                loop = asyncio.get_running_loop()
                async with asyncio.timeout(1):
                    raw, address = await loop.sock_recvfrom(peer, 65535)
                    invite = sip.parse_message(raw)
                    assert invite.method == 'INVITE'
                    await loop.sock_sendto(peer, sip.build_uas_response(invite, 100, 'Trying'), address)
                    cancel = sip.parse_message(await loop.sock_recv(peer, 65535))
                assert cancel.method == 'CANCEL' and cancel.header('Via') == invite.header('Via')
                assert not reader.done()
            client.transport.close()
            await asyncio.wait_for(client.close(), 1)
            assert reader.done() and reader.result() == 'cancelled'
            assert client._closed and client.transport is None
        finally:
            await client.close()


@pytest.mark.parametrize('known,observation_current', [(False, True), (True, False)])
async def test_unknown_or_expired_observation_uses_only_the_baseline_without_a_profile_retry(
    socket_enabled, known, observation_current,
):
    value = await exchange(['488'], known=known, observation_current=observation_current)
    requests = [message for message in value['messages'] if message.method == 'INVITE']
    assert len(requests) == 1 and not value['invalidated']
    assert {fmt.encoding for fmt in sdp.offered_pcm_formats(requests[0].body)} <= {'OPUS', 'G722', 'PCMA', 'PCMU'}


async def test_duplicate_488_replays_its_original_ack_and_late_old_200_cannot_win(socket_enabled):
    value = await exchange(['488', 'duplicate488', 'late200', '488'])
    messages = value['messages']
    requests = [message for message in messages if message.method == 'INVITE']
    assert len(requests) == 2 and value['dialog'] is None
    acks = [data for data, _address in value['raw'] if sip.parse_message(data).method == 'ACK']
    assert len(acks) == 3 and acks[0] == acks[1]
    assert not any(message.method == 'BYE' for message in messages)


async def test_488_after_digest_refreshes_auth_int_against_the_baseline_body(socket_enabled):
    value = await exchange(['407', '488', '488'])
    requests = [message for message in value['messages'] if message.method == 'INVITE']
    assert len(requests) == 3
    for number, request in enumerate(requests[1:], 1):
        values = {key: field.strip('"') for key, field in re.findall(
            r'(\w+)=("[^"]*"|[^, ]+)', request.header('Proxy-Authorization'))}
        def digest(data):
            return new_hash('sha256', data if isinstance(data, bytes) else data.encode()).hexdigest()
        a1 = digest('ha:provider.example:fixture-only')
        a2 = digest('INVITE:' + request.uri + ':' + digest(request.body))
        expected = digest(f'{a1}:fixture-nonce:{values["nc"]}:{values["cnonce"]}:auth-int:{a2}')
        assert values['response'] == expected and values['nc'] == f'{number:08x}'
    assert requests[-1].body == value['pending'] == value['local']
