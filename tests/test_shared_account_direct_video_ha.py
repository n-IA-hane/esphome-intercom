"""Direct trunk video retains its explicit media contract when the HA fork wins."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services

import asyncio
import secrets
import socket
import struct
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core import sip, sdp
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_shared_account_fork_ha import (
    shared_account as shared_account, canonical_browser as canonical_browser,
    logical_browser as logical_browser, registered_phones as registered_phones,
    trunks as trunks, lab as lab, assert_no_active_calls, open_shared_document, document_snapshot, wait_for,
)
from tests.test_browser_logical_availability_ha import browser_snapshot, resources
from .document_media_test_inputs import document_context

pytestmark = pytest.mark.ha


def owned_media_snapshot(runtime):
    pool = runtime.runtime.rtp_port_pool.snapshot()
    return {"counts": resources(runtime), "ports": sorted(pool.used_ports),
        "leases": dict(pool.lease_counts),
        "streams": {port: {"closed": stream.closed,
            "rtp_fd": stream.rtp_socket.fileno() if stream.rtp_socket is not None else None,
            "rtcp_fd": stream.rtcp_socket.fileno() if stream.rtcp_socket is not None else None,
            "consumer": type(stream.attachment.owner).__name__ if stream.attachment is not None else None}
            for port, stream in runtime.runtime.media_streams.snapshot().items()},
        "owners": {str(key): {"closed": owner.closed,
            "audio": owner.audio.local_port if owner.audio is not None else None,
            "video": owner.video.local_port if owner.video is not None else None}
            for key, owner in runtime.calls.media_legs.items()}}


class Provider(asyncio.DatagramProtocol):
    def __init__(self):
        self.responses = asyncio.Queue()
        self.requests = []
    def connection_made(self, transport):
        self.transport = transport
    def datagram_received(self, data, address):
        message = sip.parse_message(data)
        if message.is_response:
            self.responses.put_nowait(message)
        else:
            self.requests.append(message)
            headers = [(name,message.header(name)) for name in ('Via','From','To','Call-ID','CSeq')]
            self.transport.sendto(sip.build_response(200,'OK',headers),address)


@pytest.mark.parametrize('trunks',[True],indirect=True)
@pytest.mark.parametrize('logical_browser',[{'ringing_timeout':8}],indirect=True)
@pytest.mark.parametrize(('send_video','failure'),[(False,None),(True,None),(True,'build'),(True,'contract')])
async def test_direct_trunk_browser_fork_answer_video(shared_account,hass_ws_client,monkeypatch,send_video,failure):
    runtime, _, peers = shared_account
    endpoint_id = runtime.browser_endpoint_id
    entry=config_entry(runtime.hass)
    settings={'experimental_sip_video':True,'video_camera_send_enabled':True}
    runtime.hass.config_entries.async_update_entry(entry,data={**entry.data,**settings})
    runtime.runtime.transport_config.update(settings)
    account = entry.subentries[runtime.browser_subentry.subentry_id]
    runtime.hass.config_entries.async_update_subentry(entry, account,
        data={**account.data, "video_enabled": True})
    # This fixture starts audio-only; expose the enabled capability as a real
    # config refresh does before testing an offered video contract.
    endpoint = runtime.runtime.endpoints.require(endpoint_id)
    runtime.runtime.endpoints.update(endpoint_id, capabilities=endpoint.capabilities | {'video'})
    for endpoint in _integration_services(runtime.hass).get("udp_listener")._dialog_endpoints():
        endpoint.enable_video = True
    cfg=normalized_trunk_config({"trunk_options_interval": 0, 'trunk_enabled':True,'trunk_register':False,
        'trunk_server':'127.0.0.2','trunk_allowed_ips':['127.0.0.2/32'],
        'trunk_inbound_mode':'direct','trunk_inbound_default_target':'Casa'})
    runtime.runtime.trunk_configs['provider-video']=cfg
    port=runtime.runtime.transport_config['sip_port']
    trunk=SipTrunkClient(config=trunk_client_config(cfg),local_ip='127.0.0.1',local_sip_port=port,trunk_id='provider-video')
    _integration_services(runtime.hass).adopt('trunk:provider-video',trunk,closer=trunk.stop)
    prepared = []
    original_attach = runtime.calls.attach_leg_media
    def attach_media(call_id, leg_id, kind, stream):
        owned = original_attach(call_id, leg_id, kind, stream)
        if kind == "video" and leg_id == call_id and stream not in prepared:
            prepared.append(stream)
        return owned
    monkeypatch.setattr(runtime.calls, "attach_leg_media", attach_media)
    observer=await open_shared_document(runtime,hass_ws_client)
    transport,provider=await runtime.hass.loop.create_datagram_endpoint(Provider,local_addr=('127.0.0.2',0))
    provider_port=transport.get_extra_info('sockname')[1]
    identity='direct-video-'+secrets.token_hex(6)
    target=f'sip:450@127.0.0.1:{port}'
    headers=[('Via',f'SIP/2.0/UDP 127.0.0.2:{provider_port};branch=z9hG4bK-{identity};rport'),
        ('From','<sip:427@127.0.0.2>;tag=provider'),('To','<sip:450@127.0.0.1>'),
        ('Contact',f'<sip:427@127.0.0.2:{provider_port}>'),('Call-ID',identity),('CSeq','1 INVITE'),('Content-Type','application/sdp')]
    provider_audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    provider_audio.bind(("127.0.0.2", 0))
    provider_audio.setblocking(False)
    provider_audio_port = provider_audio.getsockname()[1]
    body=('v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Provider\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n'
        f'm=audio {provider_audio_port} RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=sendrecv\r\n'
        'm=video 24002 RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\na=fmtp:103 profile-level-id=42801f;packetization-mode=1\r\na=sendrecv\r\n').encode()
    transport.sendto(sip.build_request('INVITE',target,headers,body),('127.0.0.1',port))
    browser_tasks = []
    try:
        async with asyncio.timeout(4):
            while (await browser_snapshot(observer))['state']!='ringing':
                await asyncio.sleep(.01)
        for peer in peers:
            await asyncio.to_thread(peer.wait_for,'Incoming call',3)
        source_owner = runtime.calls.get_leg_media(identity, identity)
        assert source_owner is not None and source_owner.video is None
        from custom_components.voip_stack.ha.media import document_sip_video
        from custom_components.voip_stack.drivers.sip import sip_server_state
        from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
        from custom_components.voip_stack.ha.web.video_ws_view import _active_video_session
        from .test_retained_browser_video_handoff_ha import attach_recipient_audio, attach_recipient_video
        if failure == "build":
            original = document_sip_video.PreparedInitialDocumentSipAnswer.answer_sdp
            def reject_video(preparation, local_ip):
                if preparation.stream is not None:
                    raise ValueError("injected video answer build failure")
                return original(preparation, local_ip)
            monkeypatch.setattr(document_sip_video.PreparedInitialDocumentSipAnswer, "answer_sdp", reject_video)
        elif failure == "contract":
            original = sip_server_state.answered_media_contract
            def reject_video(invite, answer):
                if any(section["media"] == "video" and section["port"]
                        for section in sdp.parse_media_sections(answer)[2]):
                    raise ValueError("injected accepted video contract failure")
                return original(invite, answer)
            monkeypatch.setattr(sip_server_state, "answered_media_contract", reject_video)
        document_id = "shared-account-card"
        state = SimpleNamespace(lab=runtime, call_id=identity, tasks=browser_tasks)
        recipient = runtime.runtime.endpoints.require(endpoint_id)
        answer = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "answer", {
            "device_id": recipient.device_id, "call_id": identity, "media_client_id": document_id,
            "send_video": send_video, "accept_video": True,
        }, blocking=True, context=document_context(runtime.runtime, endpoint_id, document_id)))
        browser_tasks.append(answer)
        browser_audio, audio_boundary = await attach_recipient_audio(state, recipient,
            client_id=document_id, command=answer)
        await answer
        async with asyncio.timeout(4):
            while True:
                response=await provider.responses.get()
                if response.status_code>=200:
                    break
        assert response.status_code == 200, response
        sections = sdp.parse_media_sections(response.body)[2]
        audio_section = next(section for section in sections if section["media"] == "audio")
        video = next(section for section in sections if section["media"] == "video")
        assert audio_section["port"] == source_owner.audio.local_port
        ack=[(name,response.header(name)) for name in ('From','To','Call-ID')]
        ack += [('Via',f'SIP/2.0/UDP 127.0.0.2:{provider_port};branch=z9hG4bK-ack-{identity}'),('CSeq','1 ACK')]
        transport.sendto(sip.build_request('ACK',target,ack),('127.0.0.1',port))
        session = runtime.calls.get_session(identity)
        await wait_for(lambda: session.answer_committed)
        descriptor = browser_media_descriptor(runtime.calls, identity, endpoint_id, document_id=document_id)
        relay = runtime.calls.resource_for(identity, "relay")
        assert set((relay.left_media, relay.right_media)) == {source_owner.audio, browser_audio.frame_audio}
        assert source_owner.audio.attachment.current and browser_audio.frame_audio.attachment.current
        assert runtime.calls.get_leg_media(identity, identity) is source_owner
        # The camera may fail before answer. The original PCM call must still
        # carry independent signals in both directions on the advertised UDP port.
        from aiohttp import WSMsgType
        from custom_components.voip_stack.core.media import audio_ws
        from custom_components.voip_stack.core import g711, rtp
        capture = browser_audio.frame_audio.input_format
        upstream = audio_ws.encode_audio_frame(struct.pack("<h", -4000) * (capture.nominal_frame_bytes // 2))
        remote = g711.s16le_to_alaw(struct.pack("<h", 6000) * 160)
        for sequence in range(10):
            raw = rtp.build_packet(rtp.RtpPacket(8, sequence, sequence * 160, 0x9030, remote))
            await runtime.hass.loop.sock_sendto(provider_audio, raw, ("127.0.0.1", audio_section["port"]))
            audio_boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=upstream))
            await asyncio.sleep(.01)
        async with asyncio.timeout(2):
            while True:
                played = memoryview(audio_ws.decode_audio_frame(await audio_boundary.audio.get())).cast("h")
                if max(played) > 5000:
                    break
            while True:
                encoded = rtp.parse_packet(await runtime.hass.loop.sock_recv(provider_audio, 8192))
                assert encoded.payload_type == 8
                if min(memoryview(g711.alaw_to_s16le(encoded.payload)).cast("h")) < -3000:
                    break
        assert prepared, "The independent offer must allocate its native SIP video before negotiation"
        if failure:
            assert video["port"] == 0 and source_owner.video is None
            assert all(stream.closed and stream.lease.released for stream in prepared)
            for stream in prepared:
                assert all(sock is None or sock.fileno() < 0 for sock in (stream.rtp_socket, stream.rtcp_socket))
                assert stream.local_port not in runtime.runtime.rtp_port_pool.snapshot().used_ports
            projected = await document_snapshot(runtime, observer)
            assert projected["state"] == "in_call" and not projected["video_active"]
        else:
            assert video["port"] > 0 and video["direction"] == ("sendrecv" if send_video else "recvonly")
            relation = descriptor["native_video"]
            await wait_for(lambda: relation.component is not None and relation.component.connected)
            component = relation.component
            stream = source_owner.video
            assert prepared == [stream] and video["port"] == stream.local_port
            sockets = stream.rtp_socket, stream.rtcp_socket
            assert all(sock.fileno() >= 0 for sock in sockets) and not stream.lease.released
            assert component.codec.camera_send_enabled is send_video
            resolved = _active_video_session(runtime.hass, endpoint_id, document_id=document_id)
            assert resolved is not None and resolved.port.document_can_receive
            assert resolved.port.document_can_send is send_video
            await attach_recipient_video(state, recipient, resolved)
            assert source_owner.video is stream and (stream.rtp_socket, stream.rtcp_socket) == sockets
            assert component.codec.video_format.encoding == "H264"
        await assert_no_active_calls(peers)
    finally:
        session = runtime.calls.get_session(identity)
        if session is not None and session.live:
            await runtime.hass.services.async_call('voip_stack','hangup',{
                'device_id':'browser-casa','call_id':identity},blocking=True)
        await observer.close()
        transport.close()
        provider_audio.close()
        for task in browser_tasks:
            task.cancel()
        await asyncio.gather(*browser_tasks, return_exceptions=True)
    assert resources(runtime)['call_scoped_quiescent'], owned_media_snapshot(runtime)
