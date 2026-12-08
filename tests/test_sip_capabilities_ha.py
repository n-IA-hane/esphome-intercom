"""Advisory OPTIONS uses real signaling without owning a media session."""

from custom_components.voip_stack.pbx.plan.roster import RosterEntry as ContactEntry
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from .support.sip_policy import configured_registrar_policy

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.drivers.sip.sip_listener import SipTcpServer, SipUdpEndpoint
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount, SipRegistrar
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from .test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account


pytestmark = pytest.mark.ha


class WirePeer(asyncio.DatagramProtocol):
    def __init__(self):
        self.messages = asyncio.Queue()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, raw, address):
        self.messages.put_nowait((sip.parse_message(raw), address))


CAPS = ("v=0\r\no=- 3 3 IN IP4 127.0.0.1\r\ns=Independent capabilities\r\n"
    "c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 97 96\r\n"
    "a=rtpmap:97 L16/48000/1\r\na=rtpmap:96 L16/16000/1\r\na=sendrecv\r\n").encode()


def capability_body(receive_twenty=False, *, ptime=None):
    body = CAPS + f"a=maxptime:{20 if receive_twenty else 10}\r\n".encode()
    return body + (f"a=ptime:{ptime}\r\n".encode() if ptime is not None else b"")


class RegisteredPeer(WirePeer):
    def __init__(self, outcome, *, receive_twenty=False, allow_pcma=False):
        super().__init__()
        self.outcome = outcome
        self.receive_twenty = receive_twenty
        self.allow_pcma = allow_pcma
        self.options = asyncio.Queue()
        self.invites = asyncio.Queue()

    def answer(self, request, address, status=200, body=b"", content_type="application/sdp"):
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers.append(("To", request.header("To") if ";tag=" in request.header("To")
            else request.header("To") + ";tag=receive_twenty"))
        if body:
            headers.append(("Content-Type", content_type))
        self.transport.sendto(sip.build_response(status, "OK" if status == 200 else "Rejected",
            headers, body), address)

    def datagram_received(self, raw, address):
        request = sip.parse_message(raw)
        if request.is_response:
            self.messages.put_nowait((request, address))
        elif request.method == "OPTIONS":
            self.options.put_nowait((request, address))
            if self.outcome == "timeout":
                return
            if self.outcome in {401, 405}:
                self.answer(request, address, self.outcome)
            elif self.outcome == "empty":
                self.answer(request, address)
            else:
                self.answer(request, address, body=capability_body(self.receive_twenty,
                    ptime=10 if self.outcome == "known" else None),
                    content_type="text/plain" if self.outcome == "wrong-type" else "application/sdp")
        elif request.method == "INVITE":
            self.invites.put_nowait(request)
            # The final answer chooses an offered format independently of OPTIONS.
            import re
            match = re.search(rb"a=rtpmap:(\d+) L16/16000/1", request.body)
            mapping = "L16/16000/1"
            if match is None and self.allow_pcma:
                match = re.search(rb"a=rtpmap:(\d+) PCMA/8000(?:/1)?\r", request.body)
                mapping = "PCMA/8000/1"
            if match is None:
                self.answer(request, address, 488)
                return
            pt = match.group(1).decode()
            body = ("v=0\r\no=- 4 4 IN IP4 127.0.0.1\r\ns=Final answer\r\n"
                "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                f"m=audio 35000 RTP/AVP {pt}\r\na=rtpmap:{pt} {mapping}\r\n"
                "a=ptime:20\r\na=sendrecv\r\n").encode()
            self.answer(request, address, body=body)
        elif request.method != "ACK":
            self.answer(request, address)


async def register_peer(lab, peer, username="caps", *, call_id="registration", cseq=1,
                        contact=None, expires=60):
    uri = f"sip:127.0.0.1:{lab.runtime.transport_config['sip_port']}"
    port = peer.transport.get_extra_info("sockname")[1]
    contact = contact or f"sip:{username}@127.0.0.1:{port}"

    async def send(sequence, authorization=None):
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-{call_id}-{sequence};rport"),
            ("From", f"<sip:{username}@127.0.0.1>;tag=register"), ("To", f"<sip:{username}@127.0.0.1>"),
            ("Call-ID", call_id), ("CSeq", f"{sequence} REGISTER"), ("Contact", f"<{contact}>"),
            ("Expires", str(expires))]
        if authorization:
            headers.append(("Authorization", authorization))
        peer.transport.sendto(sip.build_request("REGISTER", uri, headers),
            ("127.0.0.1", lab.runtime.transport_config["sip_port"]))
        response, _ = await asyncio.wait_for(peer.messages.get(), 2)
        return response

    challenge = await send(cseq)
    assert challenge.status_code == 401
    authorization = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
        username=username, password="fixture-only", method="REGISTER", uri=uri)
    response = await send(cseq + 1, authorization)
    assert response.status_code == 200


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("source", ["managed-capabilities", "registered-contact"])
@pytest.mark.parametrize("receive_twenty", [False, True])
async def test_public_browser_originate_keeps_directional_pcm_and_receiver_ptime(
    trunks, monkeypatch, source, receive_twenty, record_property, hass_admin_user,
):
    """Real public origination and answer parsing cannot downgrade48/10 to16/10."""
    import re
    import struct

    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
    from custom_components.voip_stack.core import rtp
    from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver
    from .native_document_test_inputs import begin_call, drain_tasks, register_documents

    lab = trunks
    source_phone = PhoneEndpoint(endpoint_id="browser:pcm", name="Browser PCM",
        device_id="browser-pcm-device", kind=EndpointKind.BROWSER, availability="available")
    document_id = 'directional-pcm-document'
    context = await register_documents(
        lab, (source_phone,), hass_admin_user, (document_id,)
    )
    offers = []

    def independent_answer(request, media_port):
        offers.append(request.body.decode())
        # The peer reads the actual offer's payload identities, but independently
        # selects48k receive/10ms and16k transmit/20ms. No production SDP builder.
        mappings = {int(rate): int(pt) for pt, rate in re.findall(
            rb"a=rtpmap:(\d+) L16/(16000|48000)/1\r\n", request.body)}
        wide, narrow = mappings[48000], mappings[16000]
        return ("v=0\r\no=- 7 1 IN IP4 127.0.0.1\r\ns=Independent PCM answer\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {media_port} RTP/AVP {wide} {narrow}\r\n"
            f"a=rtpmap:{wide} L16/48000/1\r\na=rtpmap:{narrow} L16/16000/1\r\n"
            f"a=ptime:10\r\na=maxptime:{20 if receive_twenty else 10}\r\na=sendrecv\r\n").encode()

    transport = None
    if source == "registered-contact":
        registrar = _integration_services(lab.hass).get("registrar")
        registrar.enabled = True
        registrar.update_accounts([*registrar.accounts.values(), SipAccount("caps", "Caps", "fixture-only")])
        transport, peer = await lab.hass.loop.create_datagram_endpoint(
            lambda: RegisteredPeer("known", receive_twenty=receive_twenty), local_addr=("127.0.0.1", 0))
        receive = peer.datagram_received

        def datagram_received(raw, address):
            request = sip.parse_message(raw)
            if request.method == "INVITE":
                peer.answer(request, address, body=independent_answer(request, 35000))
            else:
                receive(raw, address)

        monkeypatch.setattr(peer, "datagram_received", datagram_received)
        await register_peer(lab, peer)
        await wait_until(lambda: registrar.registered_contacts("caps")[0].capabilities is not None)
        automation = [row for row in lab.roster if row.metadata.get("virtual_endpoint") == "automation"]
        lab.roster[:] = [*compose_directory_entries(lab.hass, [], registrar.registered_roster_entries()),
                         *automation]
        destination = "caps"
    else:
        phone = lab.phones[0]
        def answer():
            phone.respond(phone.last_request, phone.remote, 200,
                independent_answer(phone.last_request, phone.rtp_socket.getsockname()[1]))

        monkeypatch.setattr(phone, "answer", answer)
        host, port = phone.transport.get_extra_info("sockname")
        destination = "managed-pcm"
        lab.roster.append(RosterEntry(destination, sip_uri=f"sip:{destination}@{host}:{port}", metadata={
            "tx_formats": ["16000:s16le:1:20", "16000:s16le:1:10"],
            "rx_formats": ["48000:s16le:1:10", "16000:s16le:1:10"]
                + (["16000:s16le:1:20"] if receive_twenty else []),
        }))
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    def current_client():
        active = lab.runtime.endpoints.require(source_phone.endpoint_id).active_call_id
        session = lab.calls.get_session(active) if active else None
        clients = tuple(leg.dialog for leg in session.legs.values()
            if leg.dialog is not None) if session is not None else ()
        return clients[0] if len(clients) == 1 else None

    call_id = ""
    tasks = []
    try:
        session, document, command = await begin_call(
            lab, source_phone, destination, document_id, context, tasks
        )
        await command
        await wait_until(lambda: (client := current_client()) is not None and client.dialog is not None)
        await wait_until(lambda: session.answer_committed)
        call_id = lab.runtime.endpoints.require(source_phone.endpoint_id).active_call_id
        dialog = current_client().dialog
        assert session.committed_state.answer_committed
        assert document_audio_port(find_document_participant(session, source_phone.endpoint_id)) is document.media.frame_audio
        assert document.media.frame_audio.attachment.current
        record_property("wire_offer", offers[0])
        assert (dialog.send_format.sample_rate, dialog.send_format.frame_ms) == (48000, 10)
        assert (dialog.recv_format.sample_rate, dialog.recv_format.frame_ms) == (16000, 20)
        receiver = RtpAudioReceiver(dialog.recv_format, dialog.recv_formats)
        for count in (160, 320):
            samples = [1000, -2000] * (count // 2)
            assert b"".join(receiver.decode(dialog.recv_format.payload_type,
                struct.pack(f">{count}h", *samples))) == struct.pack(f"<{count}h", *samples)
        limit = rtp.audio_payload_size_limit(dialog.recv_format)
        with pytest.raises(rtp.RtpError, match="too large"):
            receiver.decode(dialog.recv_format.payload_type, b"\0" * (limit + 2))
        assert "a=ptime:20\r\n" in offers[0]
        assert "x-voip-stack" not in offers[0]
        mapping_order = re.findall(r"a=rtpmap:\d+ L16/(16000|48000)/1", offers[0])
        assert mapping_order.index("16000") < mapping_order.index("48000")
    finally:
        call_id = call_id or lab.runtime.endpoints.require(source_phone.endpoint_id).active_call_id
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source_phone.device_id, "call_id": call_id,
            }, blocking=True, context=context)
        await drain_tasks(tasks)
        if transport is not None:
            transport.close()
    assert not lab.calls.sessions


@pytest.mark.parametrize("receive_twenty", [False, True])
async def test_peer_origin_full_sdp_uses_ha_receiver_quantum_and_rejects_only_video(socket_enabled, receive_twenty):
    from custom_components.voip_stack.core.audio_format import (
        HA_SIP_PCM_FORMATS, HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS,
    )
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult

    accepted = []

    async def answer(invite):
        accepted.append(invite)
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", 35000,
            invite.send_format, invite.recv_format, remote_sdp=invite.remote_sdp, recv_formats=invite.recv_formats)
        return SipInviteResult(200, "OK", answer_sdp=body)

    endpoint = SipUdpEndpoint(local_ip="127.0.0.1", local_rtp_port=35000,
        supported_formats=list(HA_SIP_PCM_FORMATS),
        supported_send_formats=list(HA_SIP_PCM_TX_FORMATS),
        supported_recv_formats=list(HA_SIP_PCM_RX_FORMATS), on_invite=answer)
    loop = asyncio.get_running_loop()
    server, _ = await loop.create_datagram_endpoint(lambda: endpoint, local_addr=("127.0.0.1", 0))
    transport, peer = await loop.create_datagram_endpoint(WirePeer, local_addr=("127.0.0.1", 0))
    listener = server.get_extra_info("sockname")
    address = transport.get_extra_info("sockname")
    endpoint.local_sip_port = listener[1]
    uri = f"sip:ha@127.0.0.1:{listener[1]}"
    offer = ("v=0\r\no=- 7 1 IN IP4 127.0.0.1\r\ns=Independent ESP-shaped offer\r\n"
        "c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 36000 RTP/AVP 97 96\r\n"
        "a=rtpmap:96 L16/16000/1\r\na=rtpmap:97 L16/48000/1\r\n"
        f"a=ptime:10\r\na=maxptime:{20 if receive_twenty else 10}\r\na=sendrecv\r\n"
        "m=video 36002 RTP/AVP 102\r\na=rtpmap:102 H264/90000\r\na=sendrecv\r\n")

    async def response(status):
        async with asyncio.timeout(2):
            while True:
                message, _ = await peer.messages.get()
                if message.status_code == status:
                    return message

    headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{address[1]};branch=z9hG4bK-ptime;rport"),
        ("From", "<sip:receive_twenty@127.0.0.1>;tag=peer"), ("To", "<sip:ha@127.0.0.1>"),
        ("Call-ID", "receive_twenty-receiver-ptime"), ("CSeq", "1 INVITE"),
        ("Contact", f"<sip:receive_twenty@127.0.0.1:{address[1]}>"), ("Content-Type", "application/sdp")]
    try:
        transport.sendto(sip.build_request("INVITE", uri, headers, offer.encode()), listener)
        answered = await response(200)
        invite, = accepted
        assert (invite.send_format.sample_rate, invite.send_format.frame_ms) == (48000, 10)
        assert (invite.recv_format.sample_rate, invite.recv_format.frame_ms) == (16000, 20)
        assert "a=ptime:20\r\n" in answered.body.decode()
        assert b"x-voip-stack" not in answered.body
        assert "m=video 0 RTP/AVP 102\r\n" in answered.body.decode()
        dialog_headers = [(key, value) for key, value in headers if key not in {"To", "CSeq", "Content-Type"}]
        dialog_headers.append(("To", answered.header("To")))
        transport.sendto(sip.build_request("ACK", uri, [*dialog_headers, ("CSeq", "1 ACK")]), listener)
        transport.sendto(sip.build_request("BYE", uri, [*dialog_headers, ("CSeq", "2 BYE")]), listener)
        assert (await response(200)).header("CSeq") == "2 BYE"
        assert not endpoint.pending_invites and not endpoint.active_dialogs
    finally:
        transport.close()
        server.close()


async def wait_until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(.005)


def authorized_register(registrar, *, username="caps", call_id="registration", cseq=1,
                        contact="sip:caps@127.0.0.1:41000", transport="UDP"):
    uri = "sip:127.0.0.1:5060"
    authorization = build_digest_authorization(challenge_header=registrar._challenge()[1],
        username=username, password="fixture-only", method="REGISTER", uri=uri)
    return sip.parse_message(sip.build_request("REGISTER", uri, [
        ("Via", f"SIP/2.0/{transport} 127.0.0.1:41000;branch=z9hG4bK-{cseq};rport"),
        ("From", f"<sip:{username}@127.0.0.1>;tag=register"),
        ("To", f"<sip:{username}@127.0.0.1>"), ("Call-ID", call_id),
        ("CSeq", f"{cseq} REGISTER"), ("Contact", f"<{contact}>"), ("Expires", "60"),
        ("Authorization", authorization)]))


@pytest.mark.parametrize("change", ["same", "contact", "host", "port", "transport", "call-id"])
async def test_authenticated_renewal_preserves_only_identical_binding_cache(change):
    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[SipAccount("caps", "Caps", "fixture-only")],
        local_ip="127.0.0.1", local_sip_port=5060)
    first = authorized_register(registrar)
    assert (await registrar.handle_register(first, ("127.0.0.1", 41000), "UDP")).status == 200
    old = registrar.registered_contacts("caps")[0]
    old.capabilities = sdp.options_capabilities(CAPS + b"a=ptime:10\r\n")
    from custom_components.voip_stack.drivers.sip.sip_runtime import select_registered_outbound_flow
    catalog, = registrar.registered_roster_entries()
    selected, = catalog.sip_contacts.contacts()
    request = authorized_register(registrar, cseq=2,
        contact="sip:caps@127.0.0.1:42000" if change == "contact" else "sip:caps@127.0.0.1:41000",
        call_id="new-registration" if change == "call-id" else "registration",
        transport="TCP" if change == "transport" else "UDP")
    source = ("127.0.0.2" if change == "host" else "127.0.0.1", 42000 if change == "port" else 41000)
    assert (await registrar.handle_register(request, source, "TCP" if change == "transport" else "UDP")).status == 200
    updated = next(item for item in registrar.registered_contacts("caps") if item.cseq == 2)
    assert (updated.capabilities == old.capabilities) == (change == "same")
    assert (updated.capability_generation == old.capability_generation) == (change == "same")
    live = registrar.registered_contacts("caps")
    if any(row.capability_generation == selected.lease.generation for row in live):
        admitted = select_registered_outbound_flow(registrar, selected.uri, entry=catalog)
        assert admitted is not None and admitted.generation == selected.lease.generation
    else:
        with pytest.raises(ConnectionError, match="registration has changed"):
            select_registered_outbound_flow(registrar, selected.uri, entry=catalog)


@pytest.mark.parametrize("change", ["renewal", "contact", "flow", "call-id", "generation", "aba", "registrar", "manager"])
async def test_late_discovery_publishes_only_to_its_current_binding_lifetime(lab, monkeypatch, change):
    from custom_components.voip_stack.ha.sip import capabilities as module

    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[SipAccount("caps", "Caps", "fixture-only")],
        local_ip="127.0.0.1", local_sip_port=5060)
    assert (await registrar.handle_register(authorized_register(registrar), ("127.0.0.1", 41000), "UDP")).status == 200
    binding = registrar.registered_contacts("caps")[0]
    future = asyncio.get_running_loop().create_future()
    async def options(*_args):
        return await future
    manager = SimpleNamespace(async_options=options)
    current = {"registrar": registrar, "manager": manager}
    monkeypatch.setattr(module, "sip_registrar", lambda _hass: current["registrar"])
    monkeypatch.setattr(module, "sip_endpoint_manager", lambda _hass: current["manager"])
    refresh = AsyncMock()
    task = asyncio.create_task(module.async_probe(lab.hass, "caps", refresh=refresh))
    await asyncio.sleep(0)
    if change in {"renewal", "contact", "flow", "call-id"}:
        request = authorized_register(registrar, cseq=2,
            contact="sip:caps@127.0.0.1:42000" if change == "contact" else binding.advertised_contact_uri,
            call_id="new-call-id" if change == "call-id" else "registration")
        if change == "contact":
            registrar.registrations.clear()
        assert (await registrar.handle_register(request,
            ("127.0.0.1", 42000 if change == "flow" else 41000), "UDP")).status == 200
    elif change == "generation":
        registrar.registrations = {"caps": replace(binding, capability_generation="replacement-generation")}
    elif change == "aba":
        registrar.registrations.clear()
        assert (await registrar.handle_register(authorized_register(registrar, cseq=2),
            ("127.0.0.1", 41000), "UDP")).status == 200
    elif change == "registrar":
        current["registrar"] = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[], local_ip="127.0.0.1", local_sip_port=5060)
    elif change == "manager":
        current["manager"] = object()
    future.set_result(sip.parse_message(sip.build_response(200, "OK", [("Content-Type", "application/sdp")], CAPS)))
    await task
    if change == "renewal":
        assert "sdp_features" not in registrar.registered_contacts("caps")[0].capabilities
        refresh.assert_awaited_once()
    else:
        assert all(item.capabilities is None for item in registrar.registered_contacts("caps"))
        refresh.assert_not_awaited()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_accounts_on_same_udp_tuple_do_not_share_capabilities(trunks):
    lab = trunks
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([SipAccount(name, name, "fixture-only") for name in ("first", "second")])
    transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: RegisteredPeer("timeout"), local_addr=("127.0.0.1", 0))
    try:
        await register_peer(lab, peer, "first", call_id="first-register")
        first_request, first_address = await asyncio.wait_for(peer.options.get(), 1)
        await register_peer(lab, peer, "second", call_id="second-register")
        second_request, second_address = await asyncio.wait_for(peer.options.get(), 1)
        assert "first@" in first_request.uri and "second@" in second_request.uri
        peer.answer(first_request, first_address, body=CAPS + b"a=ptime:10\r\n")
        peer.answer(second_request, second_address, 405)
        await wait_until(lambda: not lab.runtime.capability_probes)
        assert "sdp_features" not in registrar.registered_contacts("first")[0].capabilities
        assert registrar.registered_contacts("second")[0].capabilities is None
        first = registrar.registered_contacts("first")[0]
        generation, cached = first.capability_generation, first.capabilities
        await register_peer(lab, peer, "first", call_id="first-register", cseq=3)
        current = registrar.registered_contacts("first")[0]
        assert current.capability_generation == generation and current.capabilities is cached
        assert peer.options.empty()
    finally:
        transport.close()


@pytest.mark.parametrize("ptime", [None, 0])
async def test_incomplete_options_never_invents_packet_quantum(ptime):
    body = CAPS + (f"a=ptime:{ptime}\r\n".encode() if ptime is not None else b"")
    capabilities = sdp.options_capabilities(body)
    assert capabilities["sip_audio_tx_formats"] == ["L16/48000/1", "L16/16000/1"]
    assert capabilities["sip_audio_rx_formats"] == ["L16/48000/1", "L16/16000/1"]
    assert capabilities["sip_audio_receiver_ptime"] == 0
    assert "sdp_features" not in capabilities
    with pytest.raises(sdp.SdpError):
        sdp.parse_sdp(body)


async def test_unknown_video_attributes_cannot_change_audio_capability_evidence():
    # Preserve an unknown-attribute interoperability witness without enabling it.
    body = CAPS + b"m=video 0 RTP/AVP 96 97\r\na=x-voip-stack-flow:96 send\r\na=x-voip-stack-flow:97 recv\r\n"
    assert sdp.options_capabilities(body) == sdp.options_capabilities(CAPS)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("outcome", ["timeout", 401, 405, "empty", "no-ptime", "known", "wrong-type"])
async def test_register_discovery_is_advisory_and_final_invite_remains_authoritative(trunks, outcome):
    lab = trunks
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("caps", "Caps", "fixture-only")])
    transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: RegisteredPeer(outcome, allow_pcma=True), local_addr=("127.0.0.1", 0))
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Independent caller", local_sip_port=0,
        username=account.username, password=account.password,
        local_rtp_port=36000, supported_formats=[AudioFormat(16000, frame_ms=20)])
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.2", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    try:
        await register_peer(lab, peer)
        request, _ = await asyncio.wait_for(peer.options.get(), 1)
        assert request.header("Accept") == "application/sdp"
        assert not lab.calls.sessions
        if outcome in {"known", "no-ptime"}:
            await wait_until(lambda: registrar.registered_contacts("caps")[0].capabilities is not None)
        elif outcome != "timeout":
            await wait_until(lambda: not lab.runtime.capability_probes)
        binding = registrar.registered_contacts("caps")[0]
        if outcome in {"known", "no-ptime"}:
            assert "sdp_features" not in binding.capabilities
            assert binding.capabilities["sip_audio_tx_formats"] == ["L16/48000/1", "L16/16000/1"]
            assert "sip_audio_tx_geometry_complete" not in binding.capabilities
        else:
            assert binding.capabilities is None
        # Use the real registrar export as routing input; no manual capability
        # injection or endpoint-brand classification participates.
        automation = [row for row in lab.roster if row.metadata.get("virtual_endpoint") == "automation"]
        lab.roster[:] = [*compose_directory_entries(lab.hass, [], registrar.registered_roster_entries()),
                         *automation]
        lab.runtime.directory.replace(lab.roster)
        result = await caller.invite(target="caps", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=2)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=2)
        assert result == "in_call"
        offer = await asyncio.wait_for(peer.invites.get(), 1)
        assert b"x-voip-stack" not in offer.body
        offered = {fmt.encoding for fmt in sdp.offered_pcm_formats(offer.body)}
        if binding.capabilities is None:
            assert "PCMA" in offered and "L16" not in offered
        else:
            assert offered == {"L16"}
        assert caller.dialog.send_format.sample_rate == 16000
        assert caller.dialog.send_format.frame_ms == 20
        assert caller.dialog.recv_format.frame_ms == 20
        caller.bye()
        await wait_until(lambda: not lab.calls.sessions)
        if outcome == "timeout":
            await asyncio.wait_for(asyncio.gather(*lab.runtime.capability_probes.values()), 4)
            assert binding.capabilities is None
            assert not lab.runtime.capability_probes
    finally:
        await caller.close()
        transport.close()


async def test_discovery_response_from_other_socket_cannot_establish_provenance(socket_enabled):
    async def unexpected_invite(_invite):
        pytest.fail("Probe entered call admission")
    loop = asyncio.get_running_loop()
    endpoint = SipUdpEndpoint(local_ip="127.0.0.1", local_rtp_port=34000,
        supported_formats=[AudioFormat(16000, frame_ms=10)], on_invite=unexpected_invite)
    server, _ = await loop.create_datagram_endpoint(lambda: endpoint, local_addr=("127.0.0.1", 0))
    transport, peer = await loop.create_datagram_endpoint(WirePeer, local_addr=("127.0.0.1", 0))
    foreign, _ = await loop.create_datagram_endpoint(WirePeer, local_addr=("127.0.0.1", 0))
    task = None
    try:
        address = transport.get_extra_info("sockname")
        task = asyncio.create_task(endpoint.async_options(f"sip:peer@127.0.0.1:{address[1]}", address, timeout=.3))
        request, received_at = await asyncio.wait_for(peer.messages.get(), 1)
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=peer"), ("Content-Type", "application/sdp")]
        foreign.sendto(sip.build_response(200, "OK", headers, CAPS), received_at)
        # The legitimate response arrives later with no usable capabilities.
        await asyncio.sleep(.01)
        assert not task.done()
        transport.sendto(sip.build_response(405, "Method Not Allowed", headers), received_at)
        assert (await task).status_code == 405
        assert not endpoint._client_transaction_responses and not endpoint.active_dialogs
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        foreign.close()
        transport.close()
        server.close()
        await asyncio.sleep(0)


async def read_stream_message(reader):
    header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)
    length = next((int(line.split(b":", 1)[1]) for line in header.split(b"\r\n")
        if line.lower().startswith(b"content-length:")), 0)
    return sip.parse_message(header + await reader.readexactly(length))


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_registered_tcp_discovery_reuses_authenticated_connection_and_has_no_media_owner(trunks):
    lab = trunks
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([SipAccount("caps", "Caps", "fixture-only")])
    reader, writer = await asyncio.open_connection("127.0.0.1", lab.runtime.transport_config["sip_port"])
    try:
        # Authenticate an actual REGISTER over the accepted TCP connection.
        request = authorized_register(registrar, transport="TCP")
        writer.write(sip.build_request(request.method, request.uri, request.headers, request.body))
        await writer.drain()
        messages = [await read_stream_message(reader), await read_stream_message(reader)]
        response = next(item for item in messages if item.is_response)
        assert response.status_code == 200 and response.header("CSeq").endswith(" REGISTER")
        probe = next(item for item in messages if item.is_request)
        assert probe.method == "OPTIONS" and probe.header("Accept") == "application/sdp"
        assert not lab.calls.sessions
        binding = registrar.registered_contacts("caps")[0]
        assert (binding.source_host, binding.source_port) == writer.get_extra_info("sockname")
        headers = [(key, probe.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", probe.header("To") + ";tag=tcp"), ("Content-Type", "application/sdp")]
        writer.write(sip.build_response(200, "OK", headers, CAPS))
        await writer.drain()
        await wait_until(lambda: binding.capabilities is not None)
        assert "sdp_features" not in binding.capabilities
        assert binding.capabilities["sip_audio_tx_formats"] == ["L16/48000/1", "L16/16000/1"]
        assert binding.capabilities["sip_audio_receiver_ptime"] == 0
        assert not lab.calls.sessions
        from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
        manager = sip_endpoint_manager(lab.hass)
        assert len(manager.tcp_server._tcp_writers) == 1
        assert not manager.tcp_server.endpoint._client_transaction_responses
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("signaling", ["UDP", "TCP"])
@pytest.mark.parametrize("accept,wants_sdp", [
    pytest.param(None, True, id="absent"),
    pytest.param("", False, id="empty"),
    pytest.param("text/plain", False, id="other-type"),
    pytest.param("application/sdp;q=0", False, id="excluded"),
    pytest.param("application/sdp", True, id="explicit"),
    pytest.param("application/sdp;q=0.5", True, id="weighted"),
])
async def test_options_wire_describes_audio_without_allocating_a_call(socket_enabled, tmp_path, signaling, accept, wants_sdp):
    async def unexpected_invite(_invite):
        pytest.fail("OPTIONS entered the call admission owner")

    loop = asyncio.get_running_loop()
    config = dict(local_ip="127.0.0.1", local_rtp_port=34000,
        supported_formats=[AudioFormat(16000, frame_ms=10)],
        supported_send_formats=[AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=10)],
        supported_recv_formats=[AudioFormat(48000, frame_ms=10), AudioFormat(16000, frame_ms=20)],
        on_invite=unexpected_invite)
    if signaling == "UDP":
        endpoint = SipUdpEndpoint(**config)
        server, _ = await loop.create_datagram_endpoint(lambda: endpoint, local_addr=("127.0.0.1", 0))
        transport, peer = await loop.create_datagram_endpoint(WirePeer, local_addr=("127.0.0.1", 0))
        address = server.get_extra_info("sockname")
        source = transport.get_extra_info("sockname")
    else:
        server = SipTcpServer(host="127.0.0.1", port=0, **config)
        assert await server.start()
        endpoint = server.endpoint
        address = server.server.sockets[0].getsockname()
        reader, writer = await asyncio.open_connection(*address)
        source = writer.get_extra_info("sockname")
    try:
        request_uri = f"sip:ha@127.0.0.1:{address[1]}"
        headers = [("Via", f"SIP/2.0/{signaling} 127.0.0.1:{source[1]};branch=z9hG4bK-caps;rport"),
            ("From", "<sip:peer@127.0.0.1>;tag=peer"), ("To", f"<{request_uri}>"),
            ("Call-ID", "capabilities-only"), ("CSeq", "1 OPTIONS")]
        if accept is not None:
            headers.append(("Accept", accept))
        request = sip.build_request("OPTIONS", request_uri, headers)
        (tmp_path / "request.sip").write_bytes(request)
        if signaling == "UDP":
            transport.sendto(request, address)
            response, _ = await asyncio.wait_for(peer.messages.get(), 1)
        else:
            writer.write(request)
            await writer.drain()
            response = await read_stream_message(reader)
        (tmp_path / "response.json").write_text(json.dumps({
            "status": response.status_code, "headers": response.headers,
            "body": response.body.decode(),
        }, indent=2))
        assert response.status_code == 200
        if wants_sdp:
            assert response.header("Content-Type") == "application/sdp"
            assert b"m=audio 0 RTP/AVP " in response.body
            assert b"L16/16000/1" in response.body and b"L16/48000/1" in response.body
            assert b"x-voip-stack" not in response.body
        else:
            assert not response.body and not response.header("Content-Type")
        assert b"m=video" not in response.body
        assert not endpoint.active_dialogs and not endpoint.pending_invites
        assert not endpoint._client_transaction_responses
    finally:
        if signaling == "UDP":
            transport.close()
            server.close()
        else:
            writer.close()
            await writer.wait_closed()
            await server.stop()
        await asyncio.sleep(0)


@pytest.mark.parametrize("receive_twenty", [False, True])
@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_capability_upgrade_replaces_previous_contact_generation(trunks, receive_twenty):
    lab = trunks
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("caps", "Caps", "fixture-only")])
    transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: RegisteredPeer("no-ptime", receive_twenty=not receive_twenty), local_addr=("127.0.0.1", 0))
    try:
        await register_peer(lab, peer, call_id="firmware-before")
        await wait_until(lambda: registrar.registered_contacts("caps")[0].capabilities is not None)
        old = registrar.registered_contacts("caps")[0]
        assert old.capabilities["sip_audio_receiver_maxptime"] == (10 if receive_twenty else 20)
        peer.receive_twenty = receive_twenty
        await register_peer(lab, peer, call_id="firmware-after")
        await wait_until(lambda: (current := registrar.registered_contacts("caps")[0]).capability_generation
            != old.capability_generation and current.capabilities is not None)
        current = registrar.registered_contacts("caps")[0]
        assert current.call_id == "firmware-after"
        assert current.capabilities["sip_audio_receiver_maxptime"] == (20 if receive_twenty else 10)
        assert "sdp_features" not in current.capabilities
        assert current.capabilities is not old.capabilities
    finally:
        await register_peer(lab, peer, call_id="firmware-after", cseq=3, expires=0)
        transport.close()


@pytest.mark.parametrize("receive_twenty", [False, True])
def test_options_receiver_envelope_does_not_invent_transmitter_quanta(receive_twenty):
    from custom_components.voip_stack.drivers.sip.peer_capabilities import sip_target_rtp_audio_profile

    # A Contact's receiver ceiling constrains our sender. Its ptime cannot
    # establish fixed quanta for its own transmitter.
    body = capability_body(receive_twenty, ptime=10)
    capabilities = sdp.options_capabilities(body)
    selected_contact = ContactEntry("contact", metadata={**capabilities, "sip_capabilities_known": True})
    profile = sip_target_rtp_audio_profile(selected_contact)
    assert profile is not None
    assert all(not item.times.fixed for item in profile.evidence.sends)
    assert (profile.send_rtp_formats[0].sample_rate, profile.send_rtp_formats[0].frame_ms) == (48000, 10)
    assert any((fmt.sample_rate, fmt.frame_ms) == (16000, 20) for fmt in profile.recv_rtp_formats)
    assert not profile.evidence.complete
    assert not profile.evidence.receive_geometry_complete and not profile.evidence.send_geometry_complete


def test_options_valid_packet_time_is_not_limited_by_offer_presets():
    result = sdp.options_capabilities(CAPS + b"a=ptime:30\r\n")
    assert result["sip_audio_tx_formats"] == ["L16/48000/1", "L16/16000/1"]
    assert result["sip_audio_rx_formats"] == ["L16/48000/1/30", "L16/16000/1/30"]
