"""A configured large-INVITE permission can leave an ordinary UDP lease before send."""

from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.media import negotiator
from custom_components.voip_stack.drivers.sip.peer_capabilities import SipAudioCapabilityProfile
from custom_components.voip_stack.core.sip_invite_size import InviteSizePolicy
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_listener import SipTcpServer, SipInviteResult
from custom_components.voip_stack.drivers.sip.trunk_signaling import reuse_registered_trunk_flow
from custom_components.voip_stack.ha.runtime.entry import sip_trunk
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = pytest.mark.ha


async def test_registered_udp_can_opt_into_tcp_before_its_first_large_invite(trunks, socket_enabled):
    lab = trunks
    trunk = sip_trunk(lab.hass, 'home')
    assert trunk.registered and trunk.transport_name == 'UDP'
    registered_socket = trunk.transport
    trunk.config = replace(trunk.config, allow_large_invite_tcp=True)
    observed = []

    async def receive(invite):
        observed.append(invite)
        return SipInviteResult(486, 'Busy Here')

    peer_port = lab.phones[0].transport.get_extra_info('sockname')[1]
    policy = CodecPolicy(('PCMU',), ())
    peer = SipTcpServer(host='127.0.0.1', port=peer_port, local_ip='127.0.0.1',
        local_rtp_port=35010, supported_formats=[AudioFormat(8000)], codec_policy=policy,
        on_invite=receive)
    client = None
    try:
        assert await peer.start()
        plan = negotiator.sip_offer_plan(codec_policy=policy, baseline=True)
        profile = SipAudioCapabilityProfile.from_plan(plan, codec_policy=policy)
        display = ('Configured caller ' * 64).strip()
        client = SipCallClient(local_ip='127.0.0.1', local_name=display,
            local_sip_port=0, local_rtp_port=35002, username='home', codec_policy=policy,
            audio_profile=profile)
        assert reuse_registered_trunk_flow(trunk, client)
        assert client._registered_udp_transport is True and client._reused_udp_next_hop is None
        assert client.invite_size_policy == InviteSizePolicy(allow_large_tcp=True)
        # No conversation is established. Keep this regression about the SIP
        # transaction, its registered lease and the explicit transport choice.
        client.prepare_media = None
        sent = []
        send = client._send_raw

        async def record(raw, host, port):
            sent.append((sip.parse_message(raw), client.signaling_transport, len(raw)))
            await send(raw, host, port)

        client._send_raw = record
        result = await client.invite(target='peer', remote_host='127.0.0.1',
            remote_sip_port=peer_port, timeout=1)
        assert result != 'in_call' and observed
        invites = [(message, transport, count) for message, transport, count in sent if message.method == 'INVITE']
        assert len(invites) == 1 and invites[0][1] == 'TCP' and invites[0][2] >= 1300
        assert observed[0].signaling_transport == 'TCP' and observed[0].caller == display
        assert client.signaling_transport == 'TCP' and client.writer is not None
        assert trunk.registered and trunk.transport is registered_socket and not registered_socket.is_closing()
        assert client._reused_flow_send is None and not trunk._outbound_dialogs
    finally:
        if client is not None:
            await client.close()
        await peer.stop()
