"""A single SIP listener advertises each authenticated leg's reachable address."""

import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media_address import advertise_local_sdp
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.ha.sip.ingress import SipIngressPolicy
from .test_automation_originate_ha import PHONE_PASSWORD, lab as lab
from .test_sip_capabilities_ha import WirePeer, read_stream_message
from .test_udp_outbound_flow_ha import sip_listener_port

pytestmark = pytest.mark.ha
LAN = "192.168.10.2"
PUBLIC = "203.0.113.80"


@pytest.mark.parametrize("transport", ["UDP","TCP"])
@pytest.mark.parametrize("remote,trunk",[(True,False),(False,False),(True,True)],
    ids=["wan","lan","trunk"])
async def test_registered_source_controls_local_contact_and_media(lab, transport, remote, trunk):
    # Both sockets stay in the loopback lab. The resolver classifies the
    # actual source, never its deliberately different Via or SDP host.
    source = "127.0.0.2" if remote else "127.0.0.1"
    public = PUBLIC
    expected = PUBLIC if remote and not trunk else LAN
    port = sip_listener_port()
    registrar = sip_registrar(lab.hass)
    ingress = SipIngressPolicy(lab.hass, lab.runtime.transport_config, LAN, registrar)
    admitted = []

    def authorize(request, invite, addr, transport):
        result = ingress.authorize_initial_invite(request,invite,addr,transport)
        if trunk and getattr(result,"authenticated_username",""):
            return replace(result,received_via_trunk=True,trunk_id="provider")
        return result

    async def answer(invite):
        admitted.append(invite)
        body = sdp.build_answer_directional(LAN,LAN,32000,invite.send_format,invite.recv_format,
            remote_sdp=invite.remote_sdp, recv_formats=invite.recv_formats)
        return SipInviteResult(200,"OK",answer_sdp=body)

    async def update(previous,invite,method):
        return await answer(invite)

    manager = SipEndpointManager(host="127.0.0.1",port=port,local_ip=LAN,local_rtp_port=32000,
        supported_formats=[AudioFormat(16000,frame_ms=20)],on_invite=answer,on_media_update=update,
        on_register=registrar.handle_register,invite_authorizer=authorize,
        advertised_ip=lambda local,host:public if host=="127.0.0.2" else local)
    assert await manager.start()
    tcp = transport=="TCP"
    connection = None
    target=("127.0.0.1",port)
    try:
        if tcp:
            reader,connection=await asyncio.open_connection(*target,local_addr=(source,0))
        else:
            connection,peer=await lab.hass.loop.create_datagram_endpoint(WirePeer,local_addr=(source,0))
        client_port=connection.get_extra_info("sockname")[1]
        contact=f"sip:bedroom0@{source}:{client_port};transport={transport.lower()}"
        account="sip:bedroom0@pbx.invalid"
        registrar_uri="sip:pbx.invalid"
        callee="sip:desk@pbx.invalid"
        call_id="remote-phone"
        offer=(f"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Phone\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            "m=audio 35000 RTP/AVP 96\r\na=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n").encode()

        async def exchange(method,seq,*,challenge=None,to=None):
            message_id=method if method in {"REGISTER","OPTIONS"} else call_id
            uri=registrar_uri if method=="REGISTER" else callee
            headers=[("Via",f"SIP/2.0/{transport} 10.1.1.2:5060;branch=z9hG4bK-{method}-{seq};rport"),
                ("From",f"<{account}>;tag=phone"),("To",to or f"<{account if method=='REGISTER' else callee}>"),
                ("Call-ID",message_id),("CSeq",f"{seq} {method}"),("Contact",f"<{contact}>")]
            if challenge:
                headers.append(("Authorization",build_digest_authorization(
                    challenge_header=challenge.header("WWW-Authenticate"),username="bedroom0",
                    password=PHONE_PASSWORD,method=method,uri=uri)))
            if method=="INVITE":
                headers.append(("Content-Type","application/sdp"))
            raw=sip.build_request(method,uri,headers,offer if method=="INVITE" else b"")
            if tcp:
                connection.write(raw)
                await connection.drain()
            else:
                connection.sendto(raw,target)
            if method=="ACK":
                return
            async with asyncio.timeout(3):
                while True:
                    message=await read_stream_message(reader) if tcp else (await peer.messages.get())[0]
                    if message.status_code>=200:
                        return message

        options=await exchange("OPTIONS",1)
        assert options.status_code==200
        assert f"c=IN IP4 {PUBLIC if remote else LAN}\r\n".encode() in options.body
        for method in ("REGISTER","INVITE"):
            challenge=await exchange(method,1)
            assert challenge.status_code==401 and not challenge.body
            assert not admitted
            response=await exchange(method,2,challenge=challenge)
            assert response.status_code==200
            if method=="REGISTER":
                assert any(row.source_host==source and row.source_port==client_port
                    for row in registrar.registered_contacts("bedroom0"))
        public="203.0.113.81"
        for seq in (2,3):
            if seq==3:
                response=await exchange("INVITE",seq,to=response.header("To"))
                assert response.status_code==200
            assert sip.parse_sip_uri(response.header("Contact")).host==expected
            assert f"c=IN IP4 {expected}\r\n".encode() in response.body
            assert f" IN IP4 {expected}\r\n".encode() in response.body.split(b"s=",1)[0]
            assert manager.local_sdp_for_call(call_id).encode()==response.body
            via=sip.parse_via(response.header("Via"))
            assert via.received==source and via.rport==client_port
            await exchange("ACK",seq,to=response.header("To"))
        assert manager.local_ip==LAN
        assert (await exchange("BYE",4,to=response.header("To"))).status_code==200
    finally:
        if connection:
            connection.close()
            if tcp:
                await connection.wait_closed()
        await manager.stop()


def test_advertisement_preserves_hold_remote_media_and_codecs():
    body=(f"v=0\r\no=- 1 2 IN IP4 {LAN}\r\ns={LAN}\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
          f"m=audio 32000 RTP/AVP 8\r\na=rtcp:32001 IN IP4 {LAN}\r\n"
          f"m=video 32002 RTP/AVP 104\r\nc=IN IP4 {LAN}\r\na=rtcp:32003 IN IP4 198.51.100.9\r\n")
    assert advertise_local_sdp(body, LAN, PUBLIC)==body.replace(f"IN IP4 {LAN}",f"IN IP4 {PUBLIC}")
