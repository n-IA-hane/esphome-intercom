"""Two registered lines share one provider while retaining independent SIP sockets."""

import asyncio
from contextlib import asynccontextmanager
import errno
import socket

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context
import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.trunk_identity import LocalSipPortError, identify_inbound_trunk
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.configuration.trunk_client import create_trunk_client
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager, sip_trunks
from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks, async_start_sip_trunk, async_stop_sip_trunk

from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import Phone, dial
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .test_trunk_catalog_ha import Registrar

pytestmark = pytest.mark.ha
LOOPBACK = "127.0.0.1"


def _free_port(preferred):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind(("0.0.0.0", preferred))
        except OSError as err:
            if err.errno != errno.EADDRINUSE:
                raise
            probe.bind(("0.0.0.0", 0))
        return probe.getsockname()[1]


class Provider(Phone):
    """One loopback peer acts as registrar, caller and destination."""

    def __init__(self, audio):
        super().__init__(audio)
        self.registrar = Registrar()
        self.wire = []
        self.responses = asyncio.Queue()

    def connection_made(self, transport):
        super().connection_made(transport)
        self.registrar.connection_made(transport)

    def datagram_received(self, raw, address):
        msg = sip.parse_message(raw)
        self.wire.append((msg, address))
        if msg.method == "REGISTER":
            self.registrar.datagram_received(raw, address)
        elif msg.is_response:
            self.responses.put_nowait((raw, address))
        elif msg.method == "UPDATE" and not msg.body:
            self.respond(msg, address, 200)
        else:
            super().datagram_received(raw, address)

    @asynccontextmanager
    async def call(self, port, *, with_client=False, expected=200, video_port=0, delayed_offer=False):
        caller = SipCallClient(local_ip=LOOPBACK, local_name="Provider", local_uri_user="555",
            local_sip_port=self.transport.get_extra_info("sockname")[1],
            local_rtp_port=self.rtp_socket.getsockname()[1],
            local_video_rtp_port=video_port, video_formats=(sdp.DEFAULT_H264_FORMAT,) if video_port else (),
            supported_formats=[AudioFormat(16000, frame_ms=20)])
        caller.use_reused_signaling_flow(
            send=lambda raw: self.transport.sendto(raw, (LOOPBACK, port)),
            responses=self.responses, close=lambda: None,
        )
        try:
            state = await caller.invite(target="incoming", remote_host=LOOPBACK, remote_sip_port=port,
                                        timeout=3, delayed_offer=delayed_offer)
            if state == "ringing":
                state = await caller.wait_for_final(timeout=3)
            assert caller.last_sip_status_code == expected, (state, caller.last_sip_status_code)
            if expected == 200:
                assert state == "in_call"
            yield caller if with_client else caller.dialog_ids.call_id
        finally:
            await caller.terminate(timeout=1)
            await caller.close()


@pytest.fixture
async def provider(trunks):
    runtime = trunks.runtime
    await async_stop_sip_trunk(trunks.hass)
    audio, control = bind_media_pair()
    with audio, control:
        endpoint, peer = await trunks.hass.loop.create_datagram_endpoint(
            lambda: Provider(audio), local_addr=(LOOPBACK, _free_port(5060)))
        try:
            for index, name in enumerate(("home", "work")):
                runtime.trunk_configs[name].update(
                    trunk_port=endpoint.get_extra_info("sockname")[1], trunk_auth_username="ha",
                    trunk_local_port=_free_port(5070 + 2 * index), trunk_inbound_default_target=f"bedroom{index}",
                )
            await async_start_sip_trunk(trunks.hass, local_ip=LOOPBACK)
            clients = sip_trunks(trunks.hass)
            assert set(clients) == {"home", "work"}
            assert all(await asyncio.gather(*(client.wait_for_registration(timeout=2) for client in clients.values())))
            assert len(peer.registrar.contacts) == 2
            yield peer
        finally:
            try:
                await async_stop_sip_trunk(trunks.hass)
            finally:
                endpoint.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_failed_public_media_discovery_is_not_a_callee_or_protocol_failure(
    trunks, provider, monkeypatch, caplog,
):
    from custom_components.voip_stack.drivers.sip import trunk_media

    client = sip_trunks(trunks.hass)["home"]
    monkeypatch.setattr(trunk_media, "needs_media_discovery", lambda host: True)
    monkeypatch.setattr(client, "media_stun_urls", lambda: ())
    async with provider.call(client.config.fixed_sip_port, expected=503):
        assert "STUN failed for audio" in caplog.text
    async with asyncio.timeout(3):
        while trunks.calls.sessions:
            await asyncio.sleep(.005)
    assert not trunks.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("mode", ["auto", "manual", "direct", "private"])
async def test_incoming_line_advertises_the_permanent_socket_on_answer_and_refresh(
    trunks, provider, mode, monkeypatch,
):
    from dataclasses import replace

    from custom_components.voip_stack.drivers.sip import trunk_media
    from .test_media_stun import _Server, _response

    def reply(server, data, addr):
        mapped = 48137 if addr[1] % 2 == 0 else 49231
        server.transport.sendto(_response(data, ip="198.51.100.23", port=mapped), addr)

    stun = _Server(reply)
    transport, _ = await trunks.hass.loop.create_datagram_endpoint(lambda: stun, local_addr=(LOOPBACK, 0))
    client = sip_trunks(trunks.hass)["home"]
    port = client.config.fixed_sip_port
    monkeypatch.setattr(client, "config", replace(client.config, media_nat_mode="auto" if mode == "private" else mode,
                        outbound_media_address="198.51.100.25" if mode == "manual" else ""))
    monkeypatch.setattr(client, "media_stun_urls", lambda: (stun.uri,))
    if mode != "private":
        # Only the public/private classification is simulated. The SIP, STUN
        # and media sockets are real loopback sockets on the registered line.
        monkeypatch.setattr(trunk_media, "needs_media_discovery", lambda host: True)
    try:
        async with provider.call(port, with_client=True) as phone:
            call_id = phone.dialog_ids.call_id
            session = trunks.calls.get_session(call_id)
            source = session.legs[call_id].media.audio
            local = source.local_port
            advertised = {"manual": "198.51.100.25", "auto": "198.51.100.23"}.get(mode, LOOPBACK)
            media_port = 48137 if mode == "auto" else local
            for attempt in range(2):
                if attempt:
                    reply = await phone._send_session_refresh("INVITE")
                    assert reply is not None and reply.status_code == 200
                answers = [m for m, _ in provider.wire if m.header("Call-ID") == call_id and m.body and m.status_code == 200]
                assert len(answers) == attempt + 1
                answer = answers[-1]
                assert sip.parse_sip_uri(answer.header("Contact")).port == port
                assert f"c=IN IP4 {advertised}\r\n" in answer.body.decode()
                assert f"m=audio {media_port} " in answer.body.decode()
                assert session.legs[call_id].media.audio is source
                if mode == "auto":
                    assert sum(addr[1] == local for _, _, addr in stun.requests) == 1
                else:
                    assert not stun.requests
            assert not any(b"198.51.100." in inv.body for inv in trunks.phones[0].invites)
        async with asyncio.timeout(3):
            while trunks.calls.sessions:
                await asyncio.sleep(.005)
        assert not trunks.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        transport.close()
        await stun.closed


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_incoming_offerless_line_keeps_the_mapped_port_after_ack(trunks, provider, monkeypatch):
    from custom_components.voip_stack.drivers.sip import trunk_media
    from .test_media_stun import _Server, _response

    def reply(server, data, addr):
        server.transport.sendto(_response(data, ip="198.51.100.23", port=49500 + addr[1] % 2), addr)

    stun = _Server(reply)
    transport, _ = await trunks.hass.loop.create_datagram_endpoint(lambda: stun, local_addr=(LOOPBACK, 0))
    client = sip_trunks(trunks.hass)["work"]
    monkeypatch.setattr(trunk_media, "needs_media_discovery", lambda host: True)
    monkeypatch.setattr(client, "media_stun_urls", lambda: (stun.uri,))
    try:
        async with provider.call(client.config.fixed_sip_port, with_client=True, delayed_offer=True) as phone:
            call_id = phone.dialog_ids.call_id
            await asyncio.wait_for(trunks.phones[1].answered.wait(), 2)
            session = trunks.calls.get_session(call_id)
            async with asyncio.timeout(2):
                while not session.answer_committed:
                    await asyncio.sleep(.005)
            port = session.legs[call_id].media.audio.local_port

            async def accept_refresh(previous, candidate, method):
                assert method == "LOCAL_OFFER" and previous.call_id == candidate.call_id
                assert candidate.local_rtp_port == provider.rtp_socket.getsockname()[1]
                assert candidate.remote_rtp_host == previous.remote_rtp_host == "198.51.100.23"
                assert candidate.remote_rtp_port == previous.remote_rtp_port == 49500
                # The answer can reorder the other codecs and disable RTCP.
                assert candidate.send_format == previous.send_format
                assert candidate.recv_format == previous.recv_format
                assert not candidate.audio_rtcp_allowed
                return True

            phone.on_media_update = accept_refresh
            reply = await phone._send_session_refresh("INVITE")
            assert reply is not None and reply.status_code == 200
            answers = [m.body for m, _ in provider.wire if m.header("Call-ID") == call_id and m.body and m.status_code == 200]
            assert len(answers) == 2
            assert all(b"c=IN IP4 198.51.100.23" in body and b"m=audio 49500 " in body for body in answers)
            assert sum(addr[1] == port for _, _, addr in stun.requests) == 1
    finally:
        transport.close()
        await stun.closed


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
@pytest.mark.parametrize("upgrade", ["initial", "provider", "extension", "refused", "omitted", "disabled", "stun_failed"])
async def test_incoming_line_maps_video_on_its_own_sockets(trunks, provider, monkeypatch, upgrade, caplog):
    from custom_components.voip_stack.drivers.sip import trunk_media
    from dataclasses import replace
    from types import SimpleNamespace
    from .test_automation_originate_ha import PHONE_CAPABILITIES, refresh_shared_phone
    from .test_conference_media_transition_ha import duplex
    from .test_media_stun import _Server, _response

    client = sip_trunks(trunks.hass)["home"]
    if upgrade == "disabled":
        monkeypatch.setattr(client, "config", replace(client.config, video_codecs=()))
    phone = trunks.phones[0]
    await refresh_shared_phone(trunks, 0, capabilities=PHONE_CAPABILITIES + (
        b"m=video 0 RTP/AVP 105\r\na=rtpmap:105 H264/90000\r\n"
        b"a=fmtp:105 profile-level-id=42e01f;packetization-mode=1\r\na=sendrecv\r\n"))
    ports = {}

    def reply(server, data, addr):
        port = ports.setdefault(addr[1], 48000 + 7 * len(ports))
        server.transport.sendto(_response(data, ip="198.51.100.23", port=port), addr)

    def answer(peer, video_socket):
        request = peer.last_request
        if peer is provider and upgrade == "refused":
            peer.respond(request, peer.remote, 488)
            return
        audio = sdp.offered_pcm_formats(request.body)[0]
        peer.payload_type = audio.payload_type
        video = sdp.offered_video_formats(request.body)
        body = sdp.build_answer_directional(LOOPBACK, LOOPBACK, peer.rtp_socket.getsockname()[1],
            audio, audio, remote_sdp=request.body, video_format=video[0] if video else None,
            video_port=video_socket.getsockname()[1] if video else 0)
        if peer is provider and upgrade == "omitted":
            assert "m=video " in body
            body = body.partition("m=video ")[0]
        peer.respond(request, peer.remote, 200, body.encode())
        peer.answered.set()

    stun = _Server(reply)
    monkeypatch.setattr(trunk_media, "needs_media_discovery", lambda host: True)
    monkeypatch.setattr(phone, "answer", lambda: answer(phone, target))
    monkeypatch.setattr(provider, "answer", lambda: answer(provider, source))
    source, source_control = bind_media_pair()
    target, target_control = bind_media_pair()
    with source, source_control, target, target_control:
        transport, _ = await trunks.hass.loop.create_datagram_endpoint(lambda: stun, local_addr=(LOOPBACK, 0))
        try:
            servers = [stun.uri]
            monkeypatch.setattr(client, "media_stun_urls", lambda: tuple(servers))
            port = source.getsockname()[1]
            async with provider.call(client.config.fixed_sip_port, with_client=True, video_port=port if upgrade == "initial" else 0) as caller:
                call_id = caller.dialog_ids.call_id
                failed_upgrade = upgrade in {"refused", "omitted", "disabled", "stun_failed"}
                if upgrade == "stun_failed":
                    servers.clear()
                if upgrade == "provider":
                    previous = caller.dialog
                    candidate = await caller.async_prepare_video_reinvite(local_video_rtp_port=port,
                        video_formats=(sdp.DEFAULT_H264_FORMAT,), timeout=3)
                    assert candidate is not None and candidate.video_format is not None
                    assert caller.commit_prepared_reinvite(previous, candidate)
                elif upgrade != "initial":
                    from .test_p4_zoiper_video_upgrade_ha import video_upgrade

                    fmt = sdp.offered_pcm_formats(phone.last_request.body)[0]
                    offer = sdp.build_answer_directional(LOOPBACK, LOOPBACK, phone.rtp_socket.getsockname()[1],
                        fmt, fmt, remote_sdp=phone.last_request.body)
                    proposal = sdp.build_video_reoffer(offer, video_port=target.getsockname()[1],
                        video_formats=(sdp.DEFAULT_H264_FORMAT,), video_direction="sendrecv")
                    reply = await video_upgrade(phone, target.getsockname()[1], monkeypatch,
                        offer=sdp.rewrite_sdp_origin(proposal, 0, 1).encode())
                    if failed_upgrade:
                        assert reply.status_code == 488 or (reply.status_code == 200 and not sdp.offered_video_formats(reply.body))
                        assert bool(provider.invites) == (upgrade in {"refused", "omitted"})
                    else:
                        assert reply.status_code == 200 and sdp.offered_video_formats(reply.body)
                        before = len(stun.requests)
                        # A subsequent change of direction reuses both public bindings.
                        reply = await video_upgrade(phone, target.getsockname()[1], monkeypatch,
                            offer=sdp.rewrite_sdp_origin(proposal, 0, 2).encode(), cseq=3, direction="sendonly")
                        assert reply.status_code == 200 and sdp.offered_video_formats(reply.body)
                        assert len(stun.requests) == before
                        assert sdp.parse_video_sdp(reply.body)["direction"] == "recvonly"
                media = trunks.calls.get_session(call_id).legs[call_id].media
                # Emulate destination NAT at the peer socket, then verify the
                # unmodified RTP payload in each direction after negotiation.
                assert ports[media.audio.local_port] == caller.dialog.remote_rtp_port
                routed = SimpleNamespace(dialog=replace(caller.dialog, remote_rtp_port=media.audio.local_port))
                await duplex(trunks, routed, provider.rtp_socket, phone, phase=0)
                if failed_upgrade:
                    if upgrade == "stun_failed":
                        assert caplog.text.count("STUN failed for video") == 1
                        assert "SIP local video re-INVITE answer rejected" not in caplog.text
                    assert trunks.calls.resource_for(call_id, "relay").video_relay is None
                    return
                assert media.video is not None
                assert b"198.51.100." not in phone.last_request.body
                body = next(m.body.decode() for m, _ in reversed(provider.wire)
                            if m.header("Call-ID") == call_id and m.body and b"m=video " in m.body)
                assert f"m=audio {ports[media.audio.local_port]} " in body
                assert f"m=video {ports[media.video.local_port]} " in body
                assert f"a=rtcp:{ports[media.video.local_port + 1]} IN IP4 198.51.100.23" in body
                assert "127.0.0.1" not in body
        finally:
            transport.close()
            await stun.closed
            async with asyncio.timeout(3):
                while trunks.calls.sessions:
                    await asyncio.sleep(.005)
            assert not trunks.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_registrations_one_provider_both_call_directions(trunks, provider, record_property):
    clients = sip_trunks(trunks.hass)
    listener = trunks.runtime.transport_config["sip_port"]
    assert sip_endpoint_manager(trunks.hass).port == listener
    assert len({listener, clients["home"].config.fixed_sip_port, clients["work"].config.fixed_sip_port}) == 3
    record_property("provider_port", provider.transport.get_extra_info("sockname")[1])
    for index, name in enumerate(("home", "work")):
        client = clients[name]
        port = client.config.fixed_sip_port
        record_property(name + "_local_port", port)
        assert client.transport.get_extra_info("sockname")[1] == port
        assert client.inbound_endpoint.local_sip_port == port
        registration = [(msg, addr) for msg, addr in provider.wire if msg.header("Call-ID") == client.call_id]
        assert len(registration) == 2
        assert registration[-1][0].header("Authorization")
        for request, address in registration:
            contact = sip.parse_sip_uri(request.header("Contact"))
            assert dict(contact.params)["line"] == client.contact_line
            assert address[1] == contact.port == sip.parse_via(request.header("Via")).port == port

        context = Context()
        result = await dial(trunks, context, destination="External", trunk_id=name)
        session = trunks.calls.get_session(result["call_id"])
        assert session.metadata["outbound_trunk_id"] == name
        await trunks.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
        call_id = provider.invites[-1].header("Call-ID")
        dialog = [(msg, addr) for msg, addr in provider.wire if msg.header("Call-ID") == call_id]
        assert [msg.method for msg, _ in dialog] == ["INVITE", "ACK", "BYE"]
        assert sip.parse_sip_uri(dialog[0][0].header("Contact")).port == port
        assert all(address[1] == sip.parse_via(msg.header("Via")).port == port for msg, address in dialog)

        # Both requests share the same source, username and called number.
        # Only the actual registered flow distinguishes the two destinations.
        async with provider.call(port) as call_id:
            session = trunks.calls.get_session(call_id)
            assert session.routing_origin.inbound_trunk_id == name
            phone = trunks.phones[index]
            assert len(phone.invites) == 1
            assert sip.parse_sip_uri(phone.invites[0].header("Contact")).port == listener
            answer, source = next((msg, addr) for msg, addr in provider.wire
                if msg.header("Call-ID") == call_id and msg.status_code == 200 and msg.body)
            assert source[1] == sip.parse_sip_uri(answer.header("Contact")).port == port
        async with asyncio.timeout(3):
            while trunks.calls.sessions:
                await asyncio.sleep(.005)
        assert client.ready and not client._outbound_dialogs
        assert not trunks.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_lines_can_return_to_automatic_ports_on_the_same_provider(trunks, provider):
    """Omission and explicit zero keep the global Contact and distinct UDP flows."""
    listener = sip_endpoint_manager(trunks.hass)
    remote = provider.transport.get_extra_info("sockname")
    previous = sip_trunks(trunks.hass)
    await async_stop_sip_trunk(trunks.hass)
    assert not provider.registrar.contacts
    for client in previous.values():
        assert client.transport is None
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("0.0.0.0", client.config.fixed_sip_port))

    # Older saved entries omit the option. The editor stores zero when reset.
    trunks.runtime.trunk_configs["home"].pop("trunk_local_port")
    trunks.runtime.trunk_configs["work"]["trunk_local_port"] = 0
    assert await async_start_sip_trunk(trunks.hass, local_ip=LOOPBACK)
    clients = sip_trunks(trunks.hass)
    assert sip_endpoint_manager(trunks.hass) is listener
    assert set(clients) == {"home", "work"}
    assert all(await asyncio.gather(*(client.wait_for_registration(timeout=2) for client in clients.values())))
    assert len(provider.registrar.contacts) == 2
    with pytest.raises(ValueError, match="multiple trunks"):
        identify_inbound_trunk(clients, *remote, "UDP")
    ports = {listener.port}
    for index, name in enumerate(("home", "work")):
        client = clients[name]
        assert client.config.fixed_sip_port == 0 and client.config.port == remote[1]
        port = client.transport.get_extra_info("sockname")[1]
        assert port not in ports
        ports.add(port)
        register, source = next((msg, addr) for msg, addr in provider.wire
            if msg.header("Call-ID") == client.call_id and msg.header("Authorization"))
        contact = sip.parse_sip_uri(register.header("Contact"))
        assert source[1] == sip.parse_via(register.header("Via")).port == port
        assert contact.port == listener.port
        assert identify_inbound_trunk(clients, *remote, "UDP", contact_line=dict(contact.params)["line"]) == name

        context = Context()
        result = await dial(trunks, context, destination="External", trunk_id=name)
        assert trunks.calls.get_session(result["call_id"]).metadata["outbound_trunk_id"] == name
        await trunks.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
        outgoing = provider.invites[-1].header("Call-ID")
        assert [(msg.method, addr[1]) for msg, addr in provider.wire if msg.header("Call-ID") == outgoing] == [
            ("INVITE", port), ("ACK", port), ("BYE", port)]

        # A provider may send to the REGISTER source rather than its Contact.
        async with provider.call(port) as call_id:
            assert trunks.calls.get_session(call_id).routing_origin.inbound_trunk_id == name
            assert len(trunks.phones[index].invites) == 1
        async with asyncio.timeout(3):
            while trunks.calls.sessions:
                await asyncio.sleep(.005)
        assert client.ready and not client._outbound_dialogs
        assert not trunks.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_flow_rejects_another_contact_line_and_untrusted_source(trunks, provider):
    clients = sip_trunks(trunks.hass)
    remote = provider.transport.get_extra_info("sockname")
    with pytest.raises(ValueError, match="multiple trunks"):
        identify_inbound_trunk(clients, *remote, "UDP")
    with pytest.raises(ValueError):
        identify_inbound_trunk(clients, *remote, "UDP", flow_trunk_id="home",
                               contact_line=clients["work"].contact_line)
    with pytest.raises(ValueError):
        identify_inbound_trunk(clients, "192.0.2.55", remote[1], "UDP", flow_trunk_id="home")
    assert identify_inbound_trunk(clients, *remote, "UDP", flow_trunk_id="home") == "home"
    home, work = clients["home"], clients["work"]
    for port, params in (
        (home.config.fixed_sip_port, f";line={work.contact_line}"),
        (home.config.fixed_sip_port, f";line={work.contact_line};line={home.contact_line}"),
        (home.config.fixed_sip_port, ";line="),
        (trunks.runtime.transport_config["sip_port"], ""),
    ):
        # Neither an apparent destination in To nor a shared IP can overrule
        # a conflicting registration identifier or supply a missing identity.
        uri = f"sip:incoming@{LOOPBACK}:{port}{params}"
        local = str(sip.SipUri("555", *remote))
        dialog = sip.SipDialogIds(call_id=sip.make_call_id("conflict"), local_tag=sip.make_tag())
        headers = sip.dialog_headers(
            request_uri=uri, local_uri=local, remote_uri=f"sip:work@{LOOPBACK}",
            contact_uri=local, dialog=dialog, method="INVITE", content_type="application/sdp",
        )
        offer = provider.capabilities.replace(b"m=audio 0 ", f"m=audio {provider.rtp_socket.getsockname()[1]} ".encode())
        provider.transport.sendto(sip.build_request("INVITE", uri, headers, offer), (LOOPBACK, port))
        async with asyncio.timeout(2):
            while True:
                data, address = await provider.responses.get()
                response = sip.parse_message(data)
                if response.header("Call-ID") == dialog.call_id and response.status_code >= 200:
                    break
        assert address[1] == port and response.status_code == 403
        ack = [(key, response.header(key)) for key in ("Via", "From", "To", "Call-ID")]
        ack.append(("CSeq", f"{dialog.cseq} ACK"))
        provider.transport.sendto(sip.build_request("ACK", uri, ack), (LOOPBACK, port))
    assert not any(phone.invites for phone in trunks.phones)
    assert not trunks.calls.sessions and not trunks.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_fixed_socket_remains_live_during_reconfiguration(trunks, provider):
    current, other = (sip_trunks(trunks.hass)[name] for name in ("home", "work"))
    transport = current.transport
    config = dict(trunks.runtime.trunk_configs["home"], trunk_register_expires=180, trunk_registration_id=2)
    rejected = create_trunk_client(trunks.hass, dict(config, trunk_password="rejected-test-value"),
                                   local_ip=LOOPBACK, trunk_id="home")
    try:
        await rejected.start()
        assert not await rejected.wait_for_registration(timeout=2)
        assert rejected.transport is transport
        assert await current.register(timeout=2) == "registered"
    finally:
        await rejected.stop()
    assert current.ready and not transport.is_closing()
    assert len(provider.registrar.contacts) == 2

    candidate = create_trunk_client(trunks.hass, config, local_ip=LOOPBACK, trunk_id="home")
    try:
        await candidate.start()
        assert await candidate.wait_for_registration(timeout=2)
        assert candidate.transport is transport
        assert sip_trunks(trunks.hass)["home"] is current
        entry = config_entry(trunks.hass)
        for name, cfg in (("home", config), ("work", trunks.runtime.trunk_configs["work"])):
            trunks.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
                subentry_type="trunk", title=name, unique_id=f"trunk:{name}", data={**cfg, "trunk_id": name}))
        trunks.runtime.services.adopt("pending_trunk:home", candidate, closer=candidate.stop)
        await async_reconcile_trunks(trunks.hass, entry)
        assert sip_trunks(trunks.hass) == {"home": candidate, "work": other}
        assert current.transport is None and not transport.is_closing()
        assert len(provider.registrar.contacts) == 2
        assert await candidate.register(timeout=2) == "registered"
        async with provider.call(candidate.config.fixed_sip_port) as call_id:
            assert trunks.calls.get_session(call_id).routing_origin.inbound_trunk_id == "home"
        assert other.ready
    finally:
        if sip_trunks(trunks.hass).get("home") is not candidate:
            await candidate.stop()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_busy_port_never_falls_back_to_an_ephemeral_socket(trunks, provider):
    config = trunks.runtime.trunk_configs["home"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as occupied:
        occupied.bind((LOOPBACK, 0))
        candidate = create_trunk_client(trunks.hass,
            dict(config, trunk_local_port=occupied.getsockname()[1]), local_ip=LOOPBACK, trunk_id="home")
        try:
            with pytest.raises(LocalSipPortError):
                await candidate.start()
            assert candidate.transport is None and not candidate.ready
        finally:
            await candidate.stop()
    assert all(client.ready for client in sip_trunks(trunks.hass).values())


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_busy_port_at_startup_retries_only_the_affected_line(trunks, provider, monkeypatch):
    from custom_components.voip_stack.drivers.sip import sip_trunk

    await async_stop_sip_trunk(trunks.hass)
    assert not provider.registrar.contacts
    port = trunks.runtime.trunk_configs["home"]["trunk_local_port"]
    monkeypatch.setattr(sip_trunk, "_REGISTER_RETRY_INITIAL", 0.05)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind((LOOPBACK, port))
        assert await async_start_sip_trunk(trunks.hass, local_ip=LOOPBACK)
        clients = sip_trunks(trunks.hass)
        assert await clients["work"].wait_for_registration(timeout=2)
        assert not clients["home"].ready and clients["home"].transport is None
        assert len(provider.registrar.contacts) == 1
        work_transport = clients["work"].transport
    async with asyncio.timeout(2):
        while not clients["home"].ready:
            await asyncio.sleep(.005)
    assert clients["home"].transport.get_extra_info("sockname")[1] == port
    assert clients["work"].transport is work_transport
    assert len(provider.registrar.contacts) == 2
