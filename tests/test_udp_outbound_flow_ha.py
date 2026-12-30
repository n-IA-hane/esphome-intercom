"""Authenticated outbound routing and ordinary UDP dialog routing stay distinct."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

from .sip_peer_sockets import reserve_udp_tcp_sockets as reserve_udp_tcp_sockets
from .support.sip_policy import configured_registrar_policy

import asyncio
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import replace
import errno
import socket
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount, SipRegistrar
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.sip import signaling as sip_runtime
from tests.test_automation_originate_ha import lab as lab, dial
from tests.test_trunk_calls_ha import trunks as trunks, sip_test_account


pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]
PASSWORD = "fixture-only-password"


def sip_listener_port():
    """Probe the wildcard address used by the lab SIP endpoint on both transports."""
    udp, tcp = reserve_udp_tcp_sockets(host="0.0.0.0")
    with udp, tcp:
        return udp.getsockname()[1]


def _reserve_media_pair():
    """Hold an even RTP port and the adjacent RTCP port for this wire peer."""
    for _ in range(128):
        with ExitStack() as pending:
            first, second = (pending.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                             for _ in range(2))
            first.bind(("127.0.0.1", 0))
            port = first.getsockname()[1]
            try:
                second.bind(("127.0.0.1", port ^ 1))
            except OSError as err:
                if err.errno == errno.EADDRINUSE:
                    continue
                raise
            pending.pop_all()
            return (second, first) if port % 2 else (first, second)
    raise RuntimeError("No free RTP/RTCP pair for the SIP fixture")


class WirePhone(asyncio.DatagramProtocol):
    """A wire peer can advertise another Contact while keeping its flow alive."""

    def __init__(self):
        self.messages = asyncio.Queue()
        self.requests = []
        self.contact = None
        self.answer_contact = ""
        self.media_pair = None
        self.audio_codecs = ("L16", "PCMA", "PCMU")

    def connection_made(self, transport):
        self.transport = transport
        self.address = transport.get_extra_info("sockname")[:2]

    def connection_lost(self, exc):
        if self.media_pair is not None:
            for sock in self.media_pair:
                sock.close()

    def respond(self, request, address, *, body=b"", headers=()):
        values = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        to = request.header("To")
        values.append(("To", to if ";tag=" in to else to + ";tag=wire-phone"))
        if body:
            values.append(("Content-Type", "application/sdp"))
        values.extend(headers)
        response = sip.build_response(200, "OK", values, body)
        self.transport.sendto(response, address)
        return response

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        self.messages.put_nowait((message, address))
        if not message.is_request:
            return
        self.requests.append(message)
        if message.method == "INVITE":
            fmt = next((item for codec in self.audio_codecs
                for item in sdp.offered_pcm_formats(message.body)
                if item.encoding == codec and item.sample_rate == (16000 if codec == "L16" else 8000)), None)
            if fmt is None:
                self.last_invite = message
                self.last_invite_response = sip.build_uas_response(
                    message, 488, "Not Acceptable Here", to_tag="wire-phone")
                self.transport.sendto(self.last_invite_response, address)
                return
            # A fixed SDP port can be another peer's ephemeral SIP socket.
            if self.media_pair is None:
                self.media_pair = _reserve_media_pair()
            audio_port = self.media_pair[0].getsockname()[1]
            answer = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", audio_port,
                fmt, fmt, remote_sdp=message.body).encode()
            self.last_invite = message
            self.last_invite_size = len(raw)
            contact = self.answer_contact or str(sip.SipUri("wire", *self.contact.address))
            self.last_invite_response = self.respond(message, address, body=answer,
                headers=(("Contact", f"<{contact}>"),))
        elif message.method == "OPTIONS":
            mappings = {"L16": (96, "L16/16000/1"), "PCMA": (8, "PCMA/8000"), "PCMU": (0, "PCMU/8000")}
            rows = [mappings[codec] for codec in self.audio_codecs]
            body = ("v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=Wire capabilities\r\n"
                "c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP "
                + " ".join(str(payload) for payload, _mapping in rows) + "\r\n"
                + "".join(f"a=rtpmap:{payload} {mapping}\r\n" for payload, mapping in rows)
                + "a=ptime:20\r\na=sendrecv\r\n").encode()
            self.respond(message, address, body=body)
        elif message.method in {"BYE", "INFO"}:
            self.respond(message, address)

    async def receive(self, method=None, *, status=None):
        async with asyncio.timeout(2):
            while True:
                message, address = await self.messages.get()
                if (method is None or message.method == method) and (
                    status is None or message.status_code == status
                ):
                    return message, address


@pytest.fixture
async def wire_lab(trunks, request):
    from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager, sip_registrar

    lab = trunks
    registrar = sip_registrar(lab.hass)
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("outbound-phone", "Wire phone", PASSWORD)])
    manager = sip_endpoint_manager(lab.hass)
    listener_port = manager.udp_server.transport.get_extra_info("sockname")[1]
    lab.runtime.transport_config["sip_port"] = listener_port
    phones = []
    tcp_socket = None
    for index in range(2):
        if index == 0 and getattr(request, "param", False):
            udp_socket, tcp_socket = reserve_udp_tcp_sockets()
            try:
                _transport, phone = await lab.hass.loop.create_datagram_endpoint(WirePhone, sock=udp_socket)
            except BaseException:
                udp_socket.close()
                tcp_socket.close()
                raise
        else:
            _transport, phone = await lab.hass.loop.create_datagram_endpoint(WirePhone,
                local_addr=("127.0.0.1", 0))
        phones.append(phone)
    phones[0].contact = phones[1]
    phones[1].contact = phones[1]
    try:
        yield SimpleNamespace(lab=lab, registrar=registrar, manager=manager,
            listener=("127.0.0.1", listener_port), a=phones[0], b=phones[1], tcp_socket=tcp_socket,
            idle_ports=set(lab.runtime.rtp_port_pool.snapshot().used_ports))
    finally:
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        for phone in phones:
            phone.transport.close()
        if tcp_socket is not None:
            tcp_socket.close()


@asynccontextmanager
async def document_contact(lab, endpoint, user, document_id):
    """Admit a real account contact without rebuilding a routing snapshot."""
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .browser_document_test_inputs import connect_browser

    entity = er.async_get(lab.hass).async_get_or_create(
        "event", "voip_stack", endpoint.endpoint_id + "_wire_call",
        config_entry=config_entry(lab.hass),
        suggested_object_id=endpoint.endpoint_id + "_wire_call",
    )
    lab.runtime.endpoints.update(endpoint.endpoint_id,
        entity_ids=tuple(endpoint.entity_ids) + (entity.entity_id,))
    documents = bind_entry_documents(lab.hass, lab.runtime)
    contact = connect_browser(lab.runtime, endpoint.endpoint_id,
        document_id=document_id, user_id=user.id)
    try:
        yield Context(user_id=user.id)
    finally:
        documents.withdraw(contact)


async def call_from_document(lab, endpoint, document_id, context, resources, data):
    """Run the service against its actual descriptor, frame owner and READY."""
    from .document_media_test_inputs import connected_document

    command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call",
        {**data, "media_client_id": document_id}, blocking=True, context=context))
    try:
        document = await resources.enter_async_context(connected_document(
            lab, endpoint.endpoint_id, document_id, command=command))
        await command
        return document
    finally:
        if not command.done():
            command.cancel()
        await asyncio.gather(command, return_exceptions=True)


async def register_phone(wire, *, username="outbound-phone", outbound=True, phone=None, discover=True, cseq=1,
                         contact_uri="", expires=120, expected_contacts=1, gruu=False, password=PASSWORD):
    phone = phone or wire.a
    uri = f"sip:127.0.0.1:{wire.listener[1]}"
    contact = f"<{contact_uri or sip.SipUri(username, *phone.address)}>"
    if outbound or gruu:
        contact += ';+sip.instance="<urn:uuid:11111111-2222-3333-4444-555555555555>"'
    if outbound:
        contact += ";reg-id=1"

    def request(cseq, authorization=""):
        headers = [("Via", f"SIP/2.0/UDP {phone.address[0]}:{phone.address[1]};branch=z9hG4bK-register-{username}-{cseq};rport"),
            ("From", f"<sip:{username}@127.0.0.1>;tag=registration"),
            ("To", f"<sip:{username}@127.0.0.1>"), ("Call-ID", f"register-{username}"),
            ("CSeq", f"{cseq} REGISTER"), ("Contact", contact), ("Expires", str(expires))]
        if outbound:
            headers.append(("Supported", "outbound"))
        if gruu:
            headers.append(("Supported", "gruu"))
        if authorization:
            headers.append(("Authorization", authorization))
        phone.transport.sendto(sip.build_request("REGISTER", uri, headers), wire.listener)

    request(cseq)
    challenge, _ = await phone.receive(status=401)
    authorization = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
        username=username, password=password, method="REGISTER", uri=uri)
    request(cseq + 1, authorization)
    accepted, _ = await phone.receive(status=200)
    if expires == 0:
        assert not wire.registrar.registered_contacts(username)
        return None
    contacts = wire.registrar.registered_contacts(username)
    assert len(contacts) == expected_contacts
    binding, = (item for item in contacts if (item.source_host, item.source_port) == phone.address)
    if discover:
        async with asyncio.timeout(2):
            while binding.capabilities is None:
                await asyncio.sleep(.01)
    assert binding.outbound is outbound
    if outbound:
        assert accepted.header("Require") == "outbound"
    # Publish the registrar's actual selected Contact, not a synthetic flag.
    wire.lab.roster.append(next(entry for entry in wire.registrar.roster_entries() if entry.id == username))
    return binding


async def register_caller(lab, caller):
    """Use the same authenticated UDP flow for REGISTER, INVITE and REFER."""
    async def receive(_method=None, *, status=None):
        async with asyncio.timeout(2):
            while True:
                raw, address = await caller.queue.get()
                message = sip.parse_message(raw)
                if message.method == "OPTIONS":
                    caller._send_response_to_request(message, *address, 200, "OK")
                elif message.is_response and (status is None or message.status_code == status):
                    return message, address

    peer = SimpleNamespace(address=caller.transport.get_extra_info("sockname"),
        transport=caller.transport, receive=receive)
    wire = SimpleNamespace(a=peer, registrar=_integration_services(lab.hass).get("registrar"), lab=lab,
        listener=("127.0.0.1", lab.runtime.transport_config["sip_port"]))
    return await register_phone(wire, username=caller.username, password=caller.password,
                                outbound=False, discover=False)


async def test_large_ordinary_registered_contact_stays_udp_without_tcp_probe(wire_lab, monkeypatch):
    """A selected authenticated Contact carries an explicit UDP transport policy."""
    wire = wire_lab
    binding = await register_phone(wire, outbound=False, discover=False)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri, allow_ordinary=True)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Registered caller " * 100,
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    connect = AsyncMock(side_effect=TimeoutError())
    try:
        assert sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
            target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        assert await client.invite(target=binding.username, remote_host=uri.host,
            remote_sip_port=uri.port, request_uri=str(uri), timeout=1) == "in_call"
        invite, address = await wire.a.receive("INVITE")
        ack, ack_address = await wire.b.receive("ACK")
        assert wire.a.last_invite_size > 1300
        connect.assert_not_awaited()
        assert invite.body == client._pending_invite_body
        assert invite.uri == str(uri)
        assert invite.header("Call-ID") == client.dialog_ids.call_id
        assert "SIP/2.0/UDP" in invite.header("Via")
        assert address == ack_address == wire.listener
        assert ack.uri == str(sip.SipUri("wire", *wire.b.address))
        assert client._reused_udp_next_hop is None
        assert client._reused_udp_send_to is not None
        await client.terminate(timeout=1)
        await wire.b.receive("BYE")
    finally:
        await client.close()
    assert not wire.manager.udp_server.endpoint._dialog_queues
    assert not wire.manager.udp_server.endpoint._reused_dialog_keys
    assert wire.manager.udp_server.transport is not None
    assert wire.registrar.registered_contacts(binding.username)


async def test_registered_udp_transport_preserves_ordinary_route_next_hop(wire_lab, monkeypatch):
    wire = wire_lab
    binding = await register_phone(wire, outbound=False, discover=False)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri, allow_ordinary=True)
    proxy = str(sip.SipUri("", *wire.b.address, params=(("lr", None),)))
    client = SipCallClient(local_ip="127.0.0.1", local_name="Routed caller " * 100,
        local_sip_port=wire.listener[1], local_rtp_port=40000, outbound_proxy=proxy,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    connect = AsyncMock(side_effect=TimeoutError())
    try:
        assert sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
            target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        assert await client.invite(target=binding.username, remote_host=uri.host,
            remote_sip_port=uri.port, request_uri=str(uri), timeout=1) == "in_call"
        invite, address = await wire.b.receive("INVITE")
        ack, ack_address = await wire.b.receive("ACK")
        connect.assert_not_awaited()
        assert wire.b.last_invite_size > 1300
        assert invite.uri == str(uri)
        assert sip.name_addr_uri(invite.header("Route")) == proxy
        assert ack.uri == str(sip.SipUri("wire", *wire.b.address))
        assert sip.name_addr_uri(ack.header("Route")) == proxy
        assert address == ack_address == wire.listener
        assert not any(request.method in {"INVITE", "ACK"} for request in wire.a.requests)
        assert client._reused_udp_next_hop is None
        await client.terminate(timeout=1)
        await wire.b.receive("BYE")
    finally:
        await client.close()
    assert not wire.manager.udp_server.endpoint._dialog_queues
    assert not wire.manager.udp_server.endpoint._reused_dialog_keys


async def test_generic_borrowed_udp_socket_still_tries_tcp_for_large_request(wire_lab, monkeypatch):
    """Borrowing a socket alone supplies no authenticated binding policy."""
    wire = wire_lab
    uri = sip.SipUri("unregistered", *wire.a.address)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Generic caller " * 100,
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    endpoint = wire.manager.udp_server.endpoint
    reuse = endpoint.open_reused_dialog(wire.a.address, client.dialog_ids.call_id,
        flow_active=lambda: endpoint.transport is not None, routed=True)
    assert reuse is not None
    send, responses = reuse
    client.use_reused_signaling_flow(send=send, responses=responses,
        close=lambda: endpoint.close_reused_dialog(wire.a.address, client.dialog_ids.call_id, queue=responses),
        udp_send_to=send)
    connect = AsyncMock(side_effect=TimeoutError())
    try:
        monkeypatch.setattr(asyncio, "open_connection", connect)
        assert await client.invite(target="unregistered", remote_host=uri.host,
            remote_sip_port=uri.port, request_uri=str(uri), timeout=1) == "in_call"
        await wire.a.receive("INVITE")
        await wire.b.receive("ACK")
        assert wire.a.last_invite_size > 1300
        connect.assert_awaited_once_with(uri.host, uri.port)
        await client.terminate(timeout=1)
        await wire.b.receive("BYE")
    finally:
        await client.close()
    assert not endpoint._dialog_queues
    assert not endpoint._reused_dialog_keys


@pytest.mark.parametrize("reset", ["close", "tcp-replacement"])
async def test_registered_udp_transport_policy_resets_with_its_flow_owner(wire_lab, reset):
    wire = wire_lab
    binding = await register_phone(wire, outbound=False, discover=False)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri, allow_ordinary=True)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Policy lifetime",
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    try:
        assert sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
            target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        assert client._registered_udp_transport
        if reset == "close":
            await client.close()
        else:
            # Release the old external lease before installing a different owner.
            client._reused_flow_close()
            client.use_reused_tcp_connection(send=lambda _raw: True,
                responses=asyncio.Queue(), close=lambda: None)
        assert not client._registered_udp_transport
    finally:
        await client.close()
    assert not wire.manager.udp_server.endpoint._dialog_queues
    assert not wire.manager.udp_server.endpoint._reused_dialog_keys


async def test_public_register_ack_never_exposes_stale_routing_snapshot(wire_lab, monkeypatch):
    """Observe REGISTER200 while an explicitly older refresh is still pending."""
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.ha.sip import capabilities as sip_capabilities
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory, routing_snapshot

    wire = wire_lab
    first_started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def held_snapshots(_hass):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            await release.wait()
        return []

    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", held_snapshots)
    monkeypatch.setattr(sip_capabilities, "schedule_capability_probe", lambda *_args: None)
    earlier = asyncio.create_task(async_refresh_directory(wire.lab.hass))
    await asyncio.wait_for(first_started.wait(), 2)
    registering = asyncio.create_task(register_phone(wire, outbound=False, discover=False))

    def assert_current_binding():
        rows = routing_snapshot(wire.lab.runtime)
        row = next((row for row in rows if row.id == "outbound-phone"), None)
        assert row is not None, "REGISTER200 was observable before its authoritative binding could be routed"
        assert str(sip.SipUri("outbound-phone", *wire.a.address)) in str(row.metadata.get("sip_contacts") or row.sip_uri)

    try:
        done, _ = await asyncio.wait((registering,), timeout=.1)
        if registering in done:
            await registering  # An observed public200 must already be routable.
            assert_current_binding()
        await asyncio.wait_for(registering, 2)
        assert_current_binding()
        await async_refresh_directory(wire.lab.hass)
        release.set()
        assert await asyncio.wait_for(earlier, 2) is None
        assert_current_binding()
    finally:
        release.set()
        await asyncio.gather(registering, earlier, return_exceptions=True)


@pytest.mark.parametrize("ha_binding", [False, True])
async def test_immediate_browser_call_and_unregister_use_current_binding_owner(
    wire_lab, monkeypatch, hass_admin_user, ha_binding,
):
    from .test_ha_bindings_ha import dashboard
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.directory.directory_runtime import routing_snapshot
    from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind

    wire, lab = wire_lab, wire_lab.lab
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", roster_from_peers)
    endpoint = PhoneEndpoint(endpoint_id="wire-account", username="outbound-phone", name="Wire account",
        kind=EndpointKind.SIP_ACCOUNT, device_id="wire-account-device")
    source = PhoneEndpoint(endpoint_id="wire-browser", username="wire-browser", name="Browser source",
        kind=EndpointKind.BROWSER, device_id="wire-browser-device")
    lab.runtime.endpoints.register(endpoint)
    lab.runtime.endpoints.register(source)
    bindings = None
    if ha_binding:
        entry = lab.hass.config_entries.async_entries("voip_stack")[0]
        bindings = HaCardBindings(lab.hass, entry, lab.runtime,
            lambda ids: recompute_account_availability(lab.hass, ids))
        lab.runtime.ha_bindings = bindings
        await bindings.async_start()
        # A saved dashboard declares the account; only a live document receives calls.
        dashboard(lab.hass, {"views": [{"cards": [{
            "type": "custom:voip-stack-dashboard-card", "endpoint_id": endpoint.endpoint_id,
        }]}]})
        await bindings.async_reload()
        assert bindings.has_binding(endpoint.endpoint_id)
        assert not bindings.has_popup_binding(endpoint.endpoint_id)
    recompute_account_availability(lab.hass, endpoint.endpoint_id)
    assert not lab.runtime.browser_documents.count(endpoint.endpoint_id)
    assert lab.runtime.endpoints.require(endpoint.endpoint_id).availability.value == "offline"
    assert lab.runtime.transport_config["advertise_host"] == "127.0.0.1"
    monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))

    async with AsyncExitStack() as resources:
        context = await resources.enter_async_context(document_contact(
            lab, source, hass_admin_user, "binding-owner-test"))
        if ha_binding:
            await resources.enter_async_context(document_contact(
                lab, endpoint, hass_admin_user, "binding-destination-test"))

        async def call():
            return await call_from_document(lab, source, "binding-owner-test", context, resources,
                {"device_id": source.device_id, "destination": endpoint.name})

        async def hangup():
            identity = lab.runtime.endpoints.require(source.endpoint_id).active_call_id
            if identity and (session := lab.calls.get_session(identity)) is not None:
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": source.device_id, "call_id": identity,
                }, blocking=True, context=context)
                await asyncio.wait_for(session.terminated.wait(), 2)
                assert not session.task_failures

        try:
            await register_phone(wire, outbound=False, discover=False)
            await call()
            _invite, _address = await wire.a.receive("INVITE")
            await wire.b.receive("ACK")
            await hangup()
            await wire.b.receive("BYE")
            # Keep the old public projection deliberately unchanged. The actual
            # REGISTER owner authenticates and commits removal normally.
            lab.runtime.directory.replace(routing_snapshot(lab.runtime))
            monkeypatch.setattr(endpoint_runtime, "_refresh_directory", AsyncMock())
            await register_phone(wire, outbound=False, discover=False, cseq=3, expires=0)
            row = next(row for row in routing_snapshot(lab.runtime)
                if row.metadata.get("endpoint_id") == endpoint.endpoint_id)
            assert not row.metadata.get("sip_contacts") and not row.sip_uri
            assert bool(row.metadata.get("local_ha")) is ha_binding
            assert lab.runtime.endpoints.require(endpoint.endpoint_id).availability.value == (
                "available" if ha_binding else "offline")
            if ha_binding:
                assert lab.runtime.browser_documents.count(endpoint.endpoint_id) == 1
                await call()
                identity = lab.runtime.endpoints.require(source.endpoint_id).active_call_id
                # RouteLaunch acknowledges admission before the candidate's
                # actual ringing publication. Observe that commit explicitly.
                async with asyncio.timeout(2):
                    while lab.runtime.browser_phone_states.get(endpoint.endpoint_id, {}).get("state") != "ringing":
                        await asyncio.sleep(0)
                assert lab.runtime.endpoints.require(endpoint.endpoint_id).active_call_id == identity
                assert lab.runtime.browser_phone_states[endpoint.endpoint_id]["state"] == "ringing"
            else:
                with pytest.raises(ServiceValidationError):
                    await call()
            assert sum(request.method == "INVITE" for request in wire.a.requests) == 1
        finally:
            await hangup()
            if bindings is not None:
                await bindings.async_close()
                lab.runtime.ha_bindings = None
            assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()
            assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports


@pytest.mark.parametrize(("source_selector", "name", "dialed", "update_name"), [
    ("Banco@Hotel", "Casa", "Casa", None),
    ("browser-account-user", "Reception@Hotel", "Reception@Hotel", "Mario Rossi"),
    ("205", "Telefono ufficio", "204", ""),
    ("5b8d0533e81d442e9c46e40b043406ad", "Casa", "Casa", None),
    ("browser-account", "Casa", "Casa", None),
])
async def test_browser_call_displays_the_party_on_the_sip_dialog(
    wire_lab, monkeypatch, hass_admin_user, source_selector, name, dialed, update_name
):
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from .test_sip_capabilities_ha import wait_until

    wire, lab = wire_lab, wire_lab.lab
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", roster_from_peers)
    monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))
    phone = PhoneEndpoint(endpoint_id="sip:outbound-phone", device_id="cb3c03b0289b4348aa939d83c9324dfd",
        kind=EndpointKind.SIP_ACCOUNT, username="outbound-phone", name=name, extension="204")
    source = PhoneEndpoint(endpoint_id="browser-account", device_id="5b8d0533e81d442e9c46e40b043406ad",
        kind=EndpointKind.SIP_ACCOUNT, username="browser-account-user", name="Banco@Hotel",
        extension="205")
    lab.runtime.endpoints.register(phone)
    lab.runtime.endpoints.register(source)
    async with AsyncExitStack() as resources:
        context = await resources.enter_async_context(document_contact(
            lab, source, hass_admin_user, "card-test"))
        await register_phone(wire, outbound=False, discover=False)
        respond = wire.a.respond
        pending = asyncio.Queue()

        def ring(request, address, *, body=b"", headers=()):
            if request.method != "INVITE":
                return respond(request, address, body=body, headers=headers)
            pending.put_nowait((request, address, body, headers))
            provisional = sip.build_uas_response(request, 180, "Ringing", to_tag="wire-phone")
            wire.a.transport.sendto(provisional, address)
            return provisional

        def snapshot():
            return _account_state(lab.hass, source.endpoint_id)

        monkeypatch.setattr(wire.a, "respond", ring)
        document = await call_from_document(lab, source, "card-test", context, resources,
            {"device_id": source_selector, "destination": dialed})
        invite, address, body, headers = await asyncio.wait_for(pending.get(), 2)
        identity = invite.header("Call-ID")
        call_id = document.media.call_id
        assert lab.calls.resolve_session_id(identity) == call_id
        assert sip.name_addr_display_name(invite.header("To")) == dialed
        assert lab.calls.get_session(call_id).callee == dialed
        assert snapshot()["call_id"] == call_id
        # The configured label is presentation; the typed SIP target stays intact.
        assert snapshot()["peer_name"] == name
        assert snapshot()["dialed_target"] == dialed
        target_uri = sip.name_addr_uri(invite.header("To"))
        response_headers = tuple((key, f'"Reception" <{target_uri}>' if key == "To" else value)
            for key, value in invite.headers)
        respond(replace(invite, headers=response_headers), address, body=body,
            headers=(*headers, ("Supported", "from-change")))
        ack, listener = await wire.b.receive("ACK")
        await wait_until(lambda: snapshot()["peer_name"] == "Reception")
        expected = "Reception"
        if update_name is not None:
            from_tag = sip.extract_tag(ack.header("To"))
            from_value = f'{update_name} <sip:207@127.0.0.1>;tag={from_tag}'
            update = sip.build_request("UPDATE", sip.name_addr_uri(invite.header("Contact")), [
                ("Via", f"SIP/2.0/UDP 127.0.0.1:{wire.b.address[1]};branch=z9hG4bK-identity"),
                ("From", from_value), ("To", invite.header("From")), ("Call-ID", identity), ("CSeq", "5 UPDATE"),
            ])
            wire.b.transport.sendto(update, listener)
            response, _ = await wire.b.receive(status=200)
            assert response.header("CSeq") == "5 UPDATE"
            expected = update_name or "207"
            assert snapshot()["peer_name"] == expected
        await lab.hass.services.async_call("voip_stack", "hangup",
            {"device_id": source_selector, "call_id": call_id}, blocking=True, context=context)
        await wire.b.receive("BYE")
        terminal = snapshot()
        assert (terminal["state"], terminal["peer_name"]) == ("idle", expected)


@pytest.mark.parametrize("translation", [
    "host", "port", "both", "new-contact", "re-register", "loose-route", "strict-route",
])
async def test_registered_udp_repeated_contact_follows_its_observed_socket(wire_lab, monkeypatch, translation):
    """A plain REGISTER and a 200 OK can advertise the same unreachable socket."""
    wire = wire_lab
    proxy = translation.endswith("-route")
    advertised = wire.b.address
    if translation in {"host", "both", "new-contact", "re-register"}:
        advertised = ("127.0.0.2", wire.a.address[1] if translation == "host" else wire.b.address[1])
    wire.a.contact = SimpleNamespace(address=advertised)
    if proxy:
        # The proxy has the same address as the advertised Contact on purpose.
        original = wire.a.respond
        route = sip.SipUri("proxy", *wire.b.address,
                           params=(("lr", None),) if translation == "loose-route" else ())

        def route_response(request, address, *, body=b"", headers=()):
            if request.method == "INVITE":
                headers = (*headers, ("Record-Route", f"<{route}>"))
            return original(request, address, body=body, headers=headers)

        monkeypatch.setattr(wire.a, "respond", route_response)
    declared = str(sip.SipUri("outbound-phone", *advertised))
    binding = await register_phone(wire, outbound=False, contact_uri=declared)
    assert binding.contact_uri == str(sip.SipUri("outbound-phone", *wire.a.address))
    context = Context()
    token = await dial(wire.lab, context, destination="outbound-phone", answer_timeout=2)
    client = sip_calls.sip_client_for(wire.lab.calls, token["call_id"])
    destination = wire.b if proxy else wire.a
    ack, addr = await destination.receive("ACK")
    assert addr == wire.listener
    target = str(sip.SipUri("wire", *advertised))
    assert client.dialog.remote_target_uri == target
    assert ack.uri == (str(route) if translation == "strict-route" else target)
    if translation == "re-register":
        # A new binding governs the next call, never the existing dialog.
        refreshed = await register_phone(wire, phone=wire.b, cseq=3, outbound=False, contact_uri=declared)
        assert refreshed.contact_uri == str(sip.SipUri("outbound-phone", *wire.b.address))
    wire.a.transport.sendto(wire.a.last_invite_response, wire.listener)
    duplicate, _ = await destination.receive("ACK")
    assert duplicate.uri == ack.uri
    assert await client.send_dtmf_info("7", timeout=1)
    info, _ = await destination.receive("INFO")
    assert info.uri == ack.uri
    if not proxy:
        if translation == "new-contact":
            wire.a.contact = wire.b
        response = await client._send_session_refresh("INVITE")
        assert response is not None and response.status_code == 200
        assert len([r for r in wire.a.requests if r.method == "INVITE"]) == 2
        if translation == "new-contact":
            destination = wire.b
        ack, _ = await destination.receive("ACK")
        assert ack.uri == str(sip.SipUri("wire", *wire.a.contact.address))
    await wire.lab.hass.services.async_call("voip_stack", "hangup", {
        "call_id": token["call_id"], "expected_generation": token["generation"],
    }, blocking=True, context=context)
    bye, _ = await destination.receive("BYE")
    assert bye.uri == ack.uri
    assert not wire.lab.calls.sessions
    assert not wire.manager.udp_server.endpoint._dialog_queues
    assert not wire.manager.udp_server.endpoint._reused_dialog_keys
    if not proxy and translation != "new-contact":
        assert all(request.method == "OPTIONS" for request in wire.b.requests)


@pytest.mark.parametrize("gruu", ["public_gruu", "temporary_gruu"])
async def test_registered_udp_group_winner_receives_bye_at_its_gruu_on_each_call(wire_lab, gruu):
    """Issue 206. The caller hangs up after a registered phone answers with a local GRUU."""
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    wire = wire_lab
    binding = await register_phone(wire, outbound=False, gruu=True)
    wire.a.answer_contact = getattr(binding, gruu)
    assert wire.a.answer_contact
    wire.lab.phones[0].auto_answer = False
    wire.lab.roster.append(RosterEntry("DoorGroup", metadata={
        "group_type": "ring", "members": ["bedroom0", binding.username], "step_timeout": 15,
    }))
    wire.lab.runtime.directory.replace(wire.lab.roster)
    account = sip_test_account(wire.lab, "bedroom1")
    audio, control = _reserve_media_pair()
    with audio, control:
        for _ in range(2):
            caller = SipCallClient(local_ip="127.0.0.1", local_name="Door",
                username=account.username, password=account.password,
                local_sip_port=0, local_rtp_port=audio.getsockname()[1],
                supported_formats=[AudioFormat(16000, frame_ms=20)])
            try:
                result = await caller.invite(target="DoorGroup", remote_host=wire.listener[0],
                    remote_sip_port=wire.listener[1], timeout=3)
                if result == "ringing":
                    result = await caller.wait_for_final(timeout=3)
                assert result == "in_call"
                invite, address = await wire.a.receive("INVITE")
                ack, ack_address = await wire.a.receive("ACK")
                assert address == ack_address == wire.listener
                assert ack.uri == wire.a.answer_contact
                await caller.terminate(timeout=2)
                bye, bye_address = await wire.a.receive("BYE")
                assert bye_address == wire.listener and bye.uri == ack.uri
                assert bye.header("Call-ID") == invite.header("Call-ID")
                async with asyncio.timeout(2):
                    while wire.lab.calls.sessions:
                        await asyncio.sleep(.01)
                assert not wire.manager.udp_server.endpoint._dialog_queues
                assert not wire.manager.udp_server.endpoint._reused_dialog_keys
                assert set(wire.lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
            finally:
                await caller.close()


@pytest.mark.parametrize("outbound", [False, True], ids=["ordinary-contact-moves", "authenticated-outbound-flow"])
async def test_public_call_service_keeps_selected_outbound_flow_but_ordinary_contact_moves(wire_lab, outbound):
    wire = wire_lab
    await register_phone(wire, outbound=outbound)
    context = Context()
    token = await dial(wire.lab, context, destination="outbound-phone", answer_timeout=2)
    destination = wire.a if outbound else wire.b
    ack, address = await destination.receive("ACK")
    assert ack.uri == str(sip.SipUri("wire", *wire.b.address))
    assert address == wire.listener
    assert not [request for request in (wire.b if outbound else wire.a).requests if request.method == "ACK"]
    client = sip_calls.sip_client_for(wire.lab.calls, token["call_id"])
    assert await client.send_dtmf_info("5", timeout=1)
    info, info_address = await destination.receive("INFO")
    assert info.uri == ack.uri and info_address == wire.listener
    usage_id = "usage-" + client.dialog_ids.call_id
    close_usage = client.bind_signaling_usage(usage_id)
    request = sip.build_request("OPTIONS", ack.uri, [
        (name, usage_id if name == "Call-ID" else "1 OPTIONS" if name == "CSeq" else ack.header(name))
        for name in ("Via", "From", "To", "Call-ID", "CSeq")])
    assert client._send_dialog_request(request, *destination.address)
    await destination.receive("OPTIONS")
    listener = wire.manager.udp_server.endpoint
    assert (destination.address, usage_id) in listener._dialog_queues
    close_usage()
    assert not any(key[1] == usage_id for key in listener._dialog_queues)
    await wire.lab.hass.services.async_call("voip_stack", "hangup", {
        "call_id": token["call_id"], "expected_generation": token["generation"],
    }, blocking=True, context=context)
    bye, _ = await destination.receive("BYE")
    assert bye.uri == ack.uri
    listener = wire.manager.udp_server.endpoint
    assert not listener._dialog_queues and not listener._reused_dialog_keys
    assert not wire.lab.calls.sessions
    assert wire.registrar.registered_contacts("outbound-phone")
    assert wire.manager.udp_server.transport is not None


async def test_ordinary_registered_phone_uses_listener_for_provisional_and_cancel(wire_lab, monkeypatch, hass_admin_user):
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from .document_media_test_inputs import connected_document

    wire = wire_lab
    await register_phone(wire, outbound=False)
    browser = PhoneEndpoint(endpoint_id="browser", name="Browser",
        device_id="device-browser", kind=EndpointKind.BROWSER)
    wire.lab.runtime.endpoints.register(browser)
    wire.lab.hass.states.async_set("sensor.voip_phonebook", "4", {"roster_json": dump_roster_json(wire.lab.roster)})
    monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))
    original = wire.a.datagram_received
    pending = None

    def respond(request, status, reason, *, sender=None, tag="fixed-registrar-peer", wrong_branch=False):
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        if wrong_branch:
            headers[0] = ("Via", headers[0][1].replace(sip.parse_via(headers[0][1]).branch, "z9hG4bK-foreign"))
        headers.append(("To", request.header("To") + ";tag=" + tag))
        # Independent peer routes all responses to its configured registrar.
        (sender or wire.a).transport.sendto(sip.build_response(status, reason, headers), wire.listener)

    def receive(raw, address):
        nonlocal pending
        request = sip.parse_message(raw)
        if request.method not in {"INVITE", "CANCEL", "ACK"}:
            return original(raw, address)
        wire.a.messages.put_nowait((request, address))
        wire.a.requests.append(request)
        if request.method == "INVITE":
            pending = request
            respond(request, 180, "Ringing", tag="wrong-branch", wrong_branch=True)
            respond(request, 180, "Ringing", sender=wire.b, tag="foreign-source")
            respond(request, 100, "Trying")
            respond(request, 180, "Ringing")
        elif request.method == "CANCEL":
            respond(request, 200, "OK")
            respond(pending, 487, "Request Terminated")

    monkeypatch.setattr(wire.a, "datagram_received", receive)
    async with AsyncExitStack() as resources:
        context = await resources.enter_async_context(document_contact(
            wire.lab, browser, hass_admin_user, "provisional-document"))
        calling = asyncio.create_task(wire.lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "device-browser", "destination": "outbound-phone",
            "media_client_id": "provisional-document",
        }, blocking=True, context=context))
        try:
            document = await resources.enter_async_context(connected_document(wire.lab, browser.endpoint_id,
                "provisional-document", command=calling))
            invite, address = await wire.a.receive("INVITE")
            assert wire.lab.calls.resolve_session_id(invite.header("Call-ID")) == document.media.call_id
            client = sip_calls.sip_client_for(wire.lab.calls, invite.header("Call-ID"))
            # Service admission is not reception of 180. Keep the original
            # two-second budget and wait for the real accepted transaction.
            async with asyncio.timeout(2):
                await asyncio.shield(calling)
                while not client._received_provisional or client.last_sip_status_code != 180:
                    await asyncio.sleep(0)
            assert client._received_provisional and client.last_sip_status_code == 180
            assert set(client.early_dialogs) == {"fixed-registrar-peer"}
            assert address == wire.listener
            assert sip.parse_via(invite.header("Via")).port == wire.listener[1]
            assert not wire.registrar.registered_contacts("outbound-phone")[0].outbound
            await wire.lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "device-browser", "call_id": document.media.call_id,
            }, blocking=True, context=context)
            cancel, _ = await wire.a.receive("CANCEL")
            await wire.a.receive("ACK")
            assert cancel.header("Via") == invite.header("Via")
            assert not wire.lab.calls.sessions
            assert not wire.manager.udp_server.endpoint._dialog_queues
            assert set(wire.lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
            assert wire.manager.udp_server.transport is not None
        finally:
            for session in tuple(wire.lab.calls.sessions.values()):
                await wire.lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if not calling.done():
                calling.cancel()
            await asyncio.gather(calling, return_exceptions=True)


@pytest.mark.parametrize("ingress", ["browser", "inbound-bridge"])
async def test_selected_outbound_binding_reaches_browser_and_inbound_factories(wire_lab, monkeypatch, hass_admin_user, ingress):
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    wire = wire_lab
    await register_phone(wire)
    context = Context()
    caller = None
    async with AsyncExitStack() as resources:
        try:
            if ingress == "browser":
                browser = PhoneEndpoint(endpoint_id="browser", name="Browser", device_id="device-browser",
                    kind=EndpointKind.BROWSER)
                wire.lab.runtime.endpoints.register(browser)
                wire.lab.hass.states.async_set("sensor.voip_phonebook", "4", {"roster_json": dump_roster_json(wire.lab.roster)})
                monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))
                context = await resources.enter_async_context(document_contact(
                    wire.lab, browser, hass_admin_user, "outbound-flow-document"))
                document = await call_from_document(wire.lab, browser, "outbound-flow-document", context, resources,
                    {"device_id": browser.device_id, "destination": "outbound-phone"})
            else:
                account = sip_test_account(wire.lab, "bedroom1")
                caller = SipCallClient(local_ip="127.0.0.2", local_name="Direct incoming caller",
                    username=account.username, password=account.password,
                    local_sip_port=5060, local_rtp_port=40010,
                    supported_formats=[AudioFormat(16000, frame_ms=20)])
                caller.transport, caller.protocol = await wire.lab.hass.loop.create_datagram_endpoint(
                    lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.2", 0))
                caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
                result = await caller.invite(target="outbound-phone", remote_host=wire.listener[0],
                    remote_sip_port=wire.listener[1], timeout=3)
                if result == "ringing":
                    result = await caller.wait_for_final(timeout=3)
                assert result == "in_call"
            request, _ = await wire.a.receive("INVITE")
            ack, _ = await wire.a.receive("ACK")
            assert ack.uri == str(sip.SipUri("wire", *wire.b.address))
            assert wire.b.requests == []
            call_id = request.header("Call-ID")
            if caller is not None:
                await caller.terminate(timeout=2)
            else:
                assert wire.lab.calls.resolve_session_id(call_id) == document.media.call_id
                await wire.lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": "device-browser", "call_id": document.media.call_id,
                }, blocking=True, context=context)
            await wire.a.receive("BYE")
            async with asyncio.timeout(2):
                while wire.lab.calls.sessions:
                    await asyncio.sleep(.01)
            assert not wire.manager.udp_server.endpoint._dialog_queues
            assert set(wire.lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
        finally:
            if caller is not None:
                await caller.close()


@pytest.mark.parametrize("invalid", ["binding-removed", "registrar-replaced", "wrong-contact", "wrong-account", "account-revoked",
    "binding-expired", "binding-aba", "binding-rebound"])
@pytest.mark.parametrize("outbound", [False, True])
async def test_stale_or_mismatched_outbound_selection_cannot_borrow_listener(wire_lab, invalid, outbound):
    wire = wire_lab
    binding = await register_phone(wire, outbound=outbound)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri, allow_ordinary=not outbound)
    assert selected is not None
    if invalid == "binding-removed":
        wire.registrar.remove_registration(binding.username)
    elif invalid == "binding-expired":
        binding.expires_at = time.time() - 1
    elif invalid == "binding-aba":
        wire.registrar.remove_registration(binding.username)
        await register_phone(wire, cseq=3, outbound=outbound)
    elif invalid == "binding-rebound":
        # Ordinary Contacts are independent bindings; rebind the same URI.
        await register_phone(wire, phone=wire.b, cseq=3, outbound=outbound,
            contact_uri=binding.contact_uri if not outbound else "")
    elif invalid == "account-revoked":
        wire.registrar.update_accounts([replace(account, enabled=False)
            for account in wire.registrar.accounts.values()])
    elif invalid == "registrar-replaced":
        assert _integration_services(wire.lab.hass).release("registrar", wire.registrar)
        replacement = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[], local_ip="127.0.0.1", local_sip_port=5060)
        _integration_services(wire.lab.hass).adopt("registrar", replacement)
    elif invalid == "wrong-contact":
        uri = sip.SipUri(uri.user, *wire.b.address)
    else:
        uri = sip.SipUri("another-account", uri.host, uri.port)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Rejected selection",
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    try:
        with pytest.raises(ConnectionError, match="binding"):
            sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
                target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        assert not wire.manager.udp_server.endpoint._dialog_queues
        assert not [request for request in wire.a.requests if request.method != "OPTIONS"]
        assert not [request for request in wire.b.requests if request.method != "OPTIONS"]
    finally:
        await client.close()


@pytest.mark.parametrize("owner", ["registrar", "udp_listener"])
async def test_replaced_owner_cannot_send_through_an_existing_outbound_lease(wire_lab, owner):
    wire = wire_lab
    binding = await register_phone(wire)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Replaced owner",
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    try:
        assert sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
            target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        previous = wire.registrar if owner == "registrar" else wire.manager
        assert _integration_services(wire.lab.hass).release(owner, previous)
        _integration_services(wire.lab.hass).adopt(owner, object())
        raw = sip.build_request("OPTIONS", str(uri), [("Call-ID", client.dialog_ids.call_id)])
        with pytest.raises(ConnectionError, match="not writable"):
            await client._send_raw(raw, *wire.a.address)
        assert not [request for request in wire.a.requests if request.method != "OPTIONS"]
        assert not wire.b.requests
        assert (wire.b.address, client.dialog_ids.call_id) not in wire.manager.udp_server.endpoint._dialog_queues
    finally:
        await client.close()
        replacement = _integration_services(wire.lab.hass).get(owner)
        _integration_services(wire.lab.hass).release(owner, replacement)
        _integration_services(wire.lab.hass).adopt(owner, previous,
            closer=wire.manager.stop if owner == "udp_listener" else None)
    assert not wire.manager.udp_server.endpoint._dialog_queues


async def test_selected_outbound_flow_never_falls_back_after_its_udp_socket_disappears(wire_lab):
    wire = wire_lab
    binding = await register_phone(wire)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Missing UDP socket",
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    listener = wire.manager.udp_server.endpoint
    transport = listener.transport
    listener.transport = None
    try:
        with pytest.raises(ConnectionError, match="socket is unavailable"):
            sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
                target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        assert client.transport is None
        assert not listener._dialog_queues
    finally:
        listener.transport = transport
        await client.close()


async def test_two_authenticated_accounts_on_one_udp_flow_keep_independent_leases(wire_lab):
    wire = wire_lab
    first = await register_phone(wire)
    wire.registrar.update_accounts([*wire.registrar.accounts.values(),
        SipAccount("second-phone", "Second phone", PASSWORD)])
    second = await register_phone(wire, username="second-phone")
    assert (first.source_host, first.source_port) == (second.source_host, second.source_port)
    clients = []
    try:
        for binding in (first, second):
            uri = sip.parse_sip_uri(binding.contact_uri)
            selected = wire.registrar.select_outbound_flow(binding.username, uri)
            assert selected.username == binding.username
            assert wire.registrar.select_outbound_flow(
                "second-phone" if binding is first else "outbound-phone", uri) is None
            client = SipCallClient(local_ip="127.0.0.1", local_name=binding.username,
                local_sip_port=wire.listener[1], local_rtp_port=40000,
                supported_formats=[AudioFormat(16000, frame_ms=20)])
            clients.append(client)
            assert sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
                target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        listener = wire.manager.udp_server.endpoint
        before = dict(listener._dialog_queues)
        with pytest.raises(RuntimeError, match="already has a reader"):
            clients[0].bind_signaling_usage(clients[1].dialog_ids.call_id)
        assert listener._dialog_queues == before
        await clients[0].close()
        assert (wire.a.address, clients[1].dialog_ids.call_id) in listener._dialog_queues
        assert wire.registrar.registered_contacts("outbound-phone")
        assert wire.registrar.registered_contacts("second-phone")
    finally:
        await asyncio.gather(*(client.close() for client in clients))
    assert not wire.manager.udp_server.endpoint._dialog_queues


async def test_outbound_flow_keeps_fork_and_retransmission_targets_without_redirecting_transport(wire_lab, monkeypatch):
    wire = wire_lab
    await register_phone(wire)
    context = Context()
    token = await dial(wire.lab, context, destination="outbound-phone", answer_timeout=2)
    await wire.a.receive("ACK")
    client = sip_calls.sip_client_for(wire.lab.calls, token["call_id"])
    winner = client.dialog
    resolve = AsyncMock(side_effect=AssertionError("Selected outbound flow must not resolve the Contact"))
    monkeypatch.setattr(client.target_resolver, "resolve", resolve)
    request = wire.a.last_invite
    headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
    headers.extend([("To", request.header("To") + ";tag=losing-fork"),
        ("Contact", "<sip:fork@unresolved.invalid:5070>"), ("Content-Type", "application/sdp")])
    fork = sip.build_response(200, "OK", headers, sip.parse_message(wire.a.last_invite_response).body)
    wire.a.transport.sendto(fork, wire.listener)
    ack, _ = await wire.a.receive("ACK")
    bye, _ = await wire.a.receive("BYE")
    assert ack.uri == bye.uri == "sip:fork@unresolved.invalid:5070"
    await asyncio.wait_for(asyncio.gather(*tuple(client._exceptional_bye_tasks)), 2)
    wire.a.transport.sendto(fork, wire.listener)
    await wire.a.receive("ACK")
    wire.a.transport.sendto(wire.a.last_invite_response, wire.listener)
    ack, _ = await wire.a.receive("ACK")
    assert ack.uri == str(sip.SipUri("wire", *wire.b.address))
    assert client.dialog is winner
    assert not wire.b.requests
    resolve.assert_not_called()
    await wire.lab.hass.services.async_call("voip_stack", "hangup", {
        "call_id": token["call_id"], "expected_generation": token["generation"],
    }, blocking=True, context=context)
    await wire.a.receive("BYE")
    assert not wire.manager.udp_server.endpoint._dialog_queues
    assert not wire.lab.calls.sessions








# Independently encode/decode STUN here, without using the production builder.
# RFC 5769 section 2.1 verifies the CRC before it is used on our wire requests.
_STUN_COOKIE = bytes.fromhex("2112a442")
_STUN_TRANSACTION = bytes.fromhex("0102030405060708090a0b0c")


def _stun_crc(raw):
    crc = 0xFFFFFFFF
    for byte in raw:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 if crc & 1 else 0)
    return (crc ^ 0xFFFFFFFF) ^ 0x5354554E


def _stun_attribute(kind, value):
    return struct.pack("!HH", kind, len(value)) + value + b"\0" * (-len(value) % 4)


def _stun_request(*, attributes=b"", fingerprint=True, kind=1):
    raw = struct.pack("!HH", kind, len(attributes) + (8 if fingerprint else 0)) + _STUN_COOKIE + _STUN_TRANSACTION + attributes
    return raw + _stun_attribute(0x8028, struct.pack("!I", _stun_crc(raw))) if fingerprint else raw


def _stun_response(raw):
    kind, size = struct.unpack("!HH", raw[:4])
    assert size + 20 == len(raw) and raw[4:8] == _STUN_COOKIE
    assert raw[8:20] == _STUN_TRANSACTION
    attrs, offset = {}, 20
    while offset < len(raw):
        attr, length = struct.unpack("!HH", raw[offset:offset+4])
        attrs[attr] = raw[offset+4:offset+4+length]
        if attr == 0x8028:
            assert length == 4 and offset + 8 == len(raw)
            assert struct.unpack("!I", attrs[attr])[0] == _stun_crc(raw[:offset])
        offset += 4 + ((length + 3) & ~3)
    assert offset == len(raw) and 0x8028 in attrs
    return kind, attrs


async def test_authenticated_udp_outbound_stun_uses_same_socket_without_mutating_sip(wire_lab, monkeypatch):
    wire = wire_lab
    replies = asyncio.Queue()
    register_responses = []
    original = wire.a.datagram_received

    def receive(raw, address):
        if raw[:1] in (b"\0", b"\1"):
            replies.put_nowait((raw, address))
        else:
            message = sip.parse_message(raw)
            if message.status_code == 200 and message.header("CSeq").endswith("REGISTER"):
                register_responses.append(message)
            original(raw, address)

    monkeypatch.setattr(wire.a, "datagram_received", receive)
    binding = await register_phone(wire)
    assert register_responses[-1].header("Require") == "outbound"
    assert register_responses[-1].header("Flow-Timer") == "25"
    before = wire.registrar.registered_contacts("outbound-phone")
    binding_before = replace(binding)
    endpoint = wire.manager.udp_server.endpoint
    dropped_before = endpoint.dropped_datagrams
    pending_before = set(endpoint._request_tasks)
    # Same real peer socket and listener: no replacement STUN listener exists.
    for attrs, fingerprint in ((b"", True), (b"", False),
                              (_stun_attribute(0x8022, b"baresip/re 4.6") + _stun_attribute(0x9999, b"x"), True)):
        wire.a.transport.sendto(_stun_request(attributes=attrs, fingerprint=fingerprint), wire.listener)
        raw, source = await asyncio.wait_for(replies.get(), 1)
        kind, values = _stun_response(raw)
        assert kind == 0x0101 and source == wire.listener
        mapped = values[0x0020]
        assert mapped[:2] == b"\0\1" and len(mapped) == 8
        port = int.from_bytes(mapped[2:4], "big") ^ 0x2112
        host = ".".join(str(a ^ b) for a, b in zip(mapped[4:], _STUN_COOKIE))
        assert (host, port) == wire.a.address
    assert wire.registrar.registered_contacts("outbound-phone") == before
    assert binding == binding_before
    assert wire.registrar.registered_contacts("outbound-phone")[0] is binding
    assert endpoint.dropped_datagrams == dropped_before
    assert set(endpoint._request_tasks) == pending_before
    assert not endpoint._dialog_queues and not wire.lab.calls.sessions
    assert set(wire.lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
    # Ordinary SIP remains parseable/routable after binary keep-alives.
    uri = f"sip:127.0.0.1:{wire.listener[1]}"
    headers = [("Via", f"SIP/2.0/UDP {wire.a.address[0]}:{wire.a.address[1]};branch=z9hG4bK-stun-options;rport"),
               ("From", "<sip:outbound-phone@127.0.0.1>;tag=control"),
               ("To", "<sip:outbound-phone@127.0.0.1>"),
               ("Call-ID", "after-stun"), ("CSeq", "1 OPTIONS")]
    wire.a.transport.sendto(sip.build_request("OPTIONS", uri, headers), wire.listener)
    answer, source = await wire.a.receive(status=200)
    assert answer.header("CSeq") == "1 OPTIONS" and source == wire.listener
    assert wire.registrar.registered_contacts("outbound-phone") == before
    assert binding == binding_before


async def test_udp_stun_unknown_required_attribute_gets_420_on_observed_flow(wire_lab, monkeypatch):
    wire = wire_lab
    replies = asyncio.Queue()
    original = wire.a.datagram_received

    def receive(raw, address):
        if raw[:1] in (b"\0", b"\1"):
            replies.put_nowait((raw, address))
        else:
            original(raw, address)

    monkeypatch.setattr(wire.a, "datagram_received", receive)
    # RFC 5626 section 8 does not require REGISTER or STUN credentials first.
    attrs = _stun_attribute(0x7777, b"a") + _stun_attribute(0x7776, b"") + _stun_attribute(0x7777, b"")
    wire.a.transport.sendto(_stun_request(attributes=attrs), wire.listener)
    raw, source = await asyncio.wait_for(replies.get(), 1)
    kind, values = _stun_response(raw)
    assert kind == 0x0111 and source == wire.listener
    assert values[0x0009] == b"\0\0\x04\x14Unknown Attribute"
    assert values[0x000A] == bytes.fromhex("77767777")
    assert 0x0020 not in values and not wire.registrar.registered_contacts("outbound-phone")


@pytest.mark.parametrize("invalid", ["fingerprint", "truncated", "short-header", "trailing", "cookie", "unaligned",
                                     "attribute-overrun", "fingerprint-size", "fingerprint-not-last",
                                     "indication", "success", "error", "other-method", "mi-empty", "mi-short", "mi-long"])
async def test_udp_stun_invalid_or_non_request_packets_receive_no_response(wire_lab, monkeypatch, invalid):
    wire = wire_lab
    replies = asyncio.Queue()
    original = wire.a.datagram_received

    def receive(raw, address):
        if raw[:1] in (b"\0", b"\1"):
            replies.put_nowait((raw, address))
        else:
            original(raw, address)

    monkeypatch.setattr(wire.a, "datagram_received", receive)
    valid = _stun_request()
    packets = {
        "fingerprint": valid[:-1] + bytes((valid[-1] ^ 1,)),
        "truncated": valid[:-1], "trailing": valid + b"\0",
        "short-header": valid[:19],
        "cookie": valid[:4] + b"\0" * 4 + valid[8:],
        "unaligned": valid[:2] + b"\0\x07" + valid[4:-1],
        "attribute-overrun": _stun_request(attributes=bytes.fromhex("80220010"), fingerprint=False),
        "fingerprint-size": _stun_request(attributes=_stun_attribute(0x8028, b""), fingerprint=False),
        "fingerprint-not-last": _stun_request(attributes=_stun_attribute(0x8028, b"\0" * 4) + _stun_attribute(0x8022, b"x")),
        "indication": _stun_request(kind=0x0011), "success": _stun_request(kind=0x0101),
        "error": _stun_request(kind=0x0111), "other-method": _stun_request(kind=0x0002),
        **{f"mi-{name}": _stun_request(attributes=_stun_attribute(0x0008, b"x" * size) + _stun_attribute(0x7777, b""))
           for name, size in (("empty", 0), ("short", 19), ("long", 21))},
    }
    endpoint = wire.manager.udp_server.endpoint
    before = endpoint.dropped_datagrams
    wire.a.transport.sendto(packets[invalid], wire.listener)
    async with asyncio.timeout(1):
        while endpoint.dropped_datagrams == before:
            await asyncio.sleep(0)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(replies.get(), .03)
    assert endpoint.dropped_datagrams == before + 1
    assert not endpoint._request_tasks and not endpoint._dialog_queues
    assert not wire.registrar.registered_contacts("outbound-phone")


def test_stun_crc_known_vector_ipv6_and_payload_address_cannot_override_source(trunks):
    from custom_components.voip_stack.core.sip_stun import binding_keepalive_response

    vector = bytes.fromhex("000100582112a442b7e7a701bc34d686fa87dfae802200105354554e207465737420636c69656e74002400046e0001ff80290008932ff9b151263b36000600096576746a3a68367659202020000800149aeaa70cbfd8cb56781ef2b5b2d3f249c1b571a280280004e57a3bcf")
    assert _stun_crc(vector[:-8]) == int.from_bytes(vector[-4:], "big")
    # A caller-supplied address attribute is unexpected and cannot redirect us.
    spoof = _stun_attribute(0x0001, bytes.fromhex("0001270fc0000201"))
    raw = binding_keepalive_response(_stun_request(attributes=spoof), ("2001:db8::9", 5069, 0, 0))
    kind, values = _stun_response(raw)
    assert kind == 0x0101 and values[0x0020][:2] == b"\0\2"
    assert int.from_bytes(values[0x0020][2:4], "big") ^ 0x2112 == 5069
    mask = _STUN_COOKIE + _STUN_TRANSACTION
    host = bytes(a ^ b for a, b in zip(values[0x0020][4:], mask))
    assert host.hex() == "20010db8000000000000000000000009"
    # RFC 5389 section 15.4: ignore everything after MI except FINGERPRINT.
    attrs = _stun_attribute(0x0008, b"x" * 20) + _stun_attribute(0x7777, b"ignored")
    assert _stun_response(binding_keepalive_response(_stun_request(attributes=attrs), ("127.0.0.1", 9)))[0] == 0x0101


async def test_retired_dialog_callback_cannot_close_or_send_on_a_replacement_lease(wire_lab):
    wire = wire_lab
    binding = await register_phone(wire)
    uri = sip.parse_sip_uri(binding.contact_uri)
    selected = wire.registrar.select_outbound_flow(binding.username, uri)
    client = SipCallClient(local_ip="127.0.0.1", local_name="Retired lease",
        local_sip_port=wire.listener[1], local_rtp_port=40000,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    listener = wire.manager.udp_server.endpoint
    try:
        assert sip_runtime.enable_reused_signaling_flow(wire.lab.hass, client, uri,
            target=binding.username, default_sip_port=wire.listener[1], selected_flow=selected)
        retired_close = client._reused_flow_close
        retired_close()
        replacement = listener.open_reused_dialog(wire.a.address, client.dialog_ids.call_id, flow_active=lambda: True)
        assert replacement is not None
        _send, queue = replacement
        retired_close()
        assert listener._dialog_queues[(wire.a.address, client.dialog_ids.call_id)] is queue
        with pytest.raises(ConnectionError, match="not writable"):
            await client._send_raw(sip.build_request("OPTIONS", str(uri), [
                ("Call-ID", client.dialog_ids.call_id)]), *wire.a.address)
        listener.close_reused_dialog(wire.a.address, client.dialog_ids.call_id, queue=queue)
    finally:
        await client.close()
    assert not listener._dialog_queues and not listener._reused_dialog_keys


async def test_unknown_pcm_only_contact_refuses_the_initial_baseline_and_releases_media(wire_lab, monkeypatch):
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    wire = wire_lab
    wire.lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id='unknown-pcm-peer',
        username='outbound-phone', name='Unknown PCM-only peer', kind=EndpointKind.SIP_ACCOUNT))
    wire.a.audio_codecs = ('L16',)
    monkeypatch.setattr('custom_components.voip_stack.ha.sip.capabilities.schedule_capability_probe', lambda *_args: None)
    binding = await register_phone(wire, outbound=False, discover=False)
    assert binding.capabilities is None
    with pytest.raises(ServiceValidationError) as rejected:
        await dial(wire.lab, Context(), destination='Unknown PCM-only peer', answer_timeout=2)
    assert any(request.method == 'INVITE' for request in wire.a.requests), str(rejected.value)
    invite, _address = await wire.a.receive('INVITE')
    assert {fmt.encoding for fmt in sdp.offered_pcm_formats(invite.body)} == {'OPUS', 'G722', 'PCMA', 'PCMU'}
    assert sip.parse_message(wire.a.last_invite_response).status_code == 488
    await wire.a.receive('ACK')
    async with asyncio.timeout(2):
        while wire.lab.calls.sessions:
            await asyncio.sleep(0)
    assert not wire.lab.calls.endpoint_claims_snapshot()
    assert not sip_calls.sip_clients_snapshot(wire.lab.calls)
    assert not wire.lab.calls.relays_snapshot()
    assert not any(wire.lab.runtime.media.owners.values())
    assert set(wire.lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
    assert not wire.manager.udp_server.endpoint._dialog_queues
    assert not wire.manager.udp_server.endpoint._reused_dialog_keys


@pytest.mark.parametrize(("outbound", "late_status", "bye_mode", "pcm_only"), [
    (False, 480, "normal", False), (True, 480, "normal", False), (True, 200, "normal", False),
    pytest.param(False, 480, "normal", True, id="late-pcm-only"),
    pytest.param(True, 480, "start_failure", False, id="failed-bye"),
    pytest.param(True, 480, "write_failure", False, id="failed-bye-write"),
    pytest.param(True, 200, "delayed", False, id="blocked-bye-writer"),
])
async def test_new_udp_port_answers_existing_browser_call_without_receiver_document(
    wire_lab, monkeypatch, hass_admin_user, outbound, late_status, bye_mode, pcm_only,
):
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind

    wire, lab = wire_lab, wire_lab.lab
    target = PhoneEndpoint(endpoint_id="wire-account", username="outbound-phone", name="Wire account",
                           kind=EndpointKind.SIP_ACCOUNT, device_id="wire-account-device", availability="available")
    source = PhoneEndpoint(endpoint_id="wire-browser", username="wire-browser", name="Browser source",
                           kind=EndpointKind.BROWSER, device_id="wire-browser-device", availability="available")
    lab.runtime.endpoints.register(target)
    lab.runtime.endpoints.register(source)
    monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))
    await register_phone(wire, outbound=outbound, discover=False)
    receive = wire.a.datagram_received
    first_invite = asyncio.get_running_loop().create_future()

    def sleeping(raw, address):
        msg = sip.parse_message(raw)
        if msg.method == "INVITE":
            if not first_invite.done():
                first_invite.set_result((msg, raw, address))
            elif msg.header("Call-ID") != first_invite.result()[0].header("Call-ID"):
                # Ordinary registration still includes this port on redial.
                # Reject only the new attempt and keep the original silent.
                wire.a.transport.sendto(sip.build_uas_response(
                    msg, 480, "Temporarily Unavailable", to_tag="second-attempt"), address)
            return
        receive(raw, address)

    from custom_components.voip_stack.ha.presentation.phone_state import phone_state_observer

    transitions = []

    def observe(payload, context):
        if ((payload["previous"] or {}).get("state") == "in_call"
                and (payload["phone"] or {}).get("state") == "idle"):
            transitions.append((payload, context))

    def assert_idle(session, original_context):
        assert sorted(data["endpoint_id"] for data, _ in transitions) == sorted((source.endpoint_id, target.endpoint_id))
        for data, event_context in transitions:
            assert data["call"]["call_id"] == session.call_id
            assert data["call"]["generation"] == session.generation
            assert event_context == original_context
        transitions.clear()

    monkeypatch.setattr(wire.a, "datagram_received", sleeping)
    async with AsyncExitStack() as resources:
        observer = phone_state_observer(lab.hass)
        resources.callback(observer.subscribe(observe))
        context = await resources.enter_async_context(document_contact(
            lab, source, hass_admin_user, "mobile-origin"))
        document = await call_from_document(lab, source, "mobile-origin", context, resources,
            {"device_id": source.device_id, "destination": target.name})
        first, raw, address = await asyncio.wait_for(first_invite, 8)
        call_id = document.media.call_id
        assert lab.calls.resolve_session_id(first.header("Call-ID")) == call_id
        assert not lab.runtime.browser_documents.count(target.endpoint_id)
        if pcm_only:
            wire.b.audio_codecs = ("L16",)
        await register_phone(wire, phone=wire.b, outbound=outbound, cseq=3, discover=False,
                             expected_contacts=1 if outbound else 2)
        second, _ = await wire.b.receive("INVITE")
        if pcm_only:
            assert any(fmt.encoding == "L16" for fmt in sdp.offered_pcm_formats(second.body))
        assert second.header("Call-ID") != first.header("Call-ID")
        assert lab.calls.resolve_session_id(second.header("Call-ID")) == call_id
        ack, _ = await wire.b.receive("ACK")
        assert ack.header("Call-ID") == second.header("Call-ID")
        rtp_port, rtcp_port = (sock.getsockname()[1] for sock in wire.b.media_pair)
        assert rtp_port % 2 == 0 and rtcp_port == rtp_port + 1
        assert {rtp_port, rtcp_port}.isdisjoint({wire.a.address[1], wire.b.address[1], wire.listener[1]})
        assert f"m=audio {rtp_port} ".encode() in sip.parse_message(wire.b.last_invite_response).body
        session = lab.calls.get_session(call_id)
        async with asyncio.timeout(3):
            while not session.answer_committed or any(
                observer.previous[endpoint.endpoint_id]["state"] != "in_call" for endpoint in (source, target)
            ):
                await asyncio.sleep(0)
        original_context = lab.calls.ha_context(call_id)
        assert original_context is not None
        client = session.artifacts.dial_attempt.selected_payload.client
        failed = asyncio.Event()
        if bye_mode == "start_failure":
            def refuse_bye(**_kwargs):
                failed.set()
                return False

            monkeypatch.setattr(client, "bye", refuse_bye)
        elif bye_mode == "write_failure":
            send = client._send_dialog_request

            def refuse_write(raw, *args, **kwargs):
                if sip.parse_message(raw).method == "BYE":
                    failed.set()
                    return False
                return send(raw, *args, **kwargs)

            monkeypatch.setattr(client, "_send_dialog_request", refuse_write)
        elif bye_mode == "delayed":
            await client._dialog_request_lock.acquire()
            respond = wire.b.respond

            def withhold_bye_response(request, address, **kwargs):
                if request.method != "BYE" or request.header("Call-ID") != second.header("Call-ID"):
                    return respond(request, address, **kwargs)

            monkeypatch.setattr(wire.b, "respond", withhold_bye_response)

        def assert_claims_retained():
            assert not hangup.done()
            assert lab.runtime.endpoints.require(source.endpoint_id).active_call_id == call_id
            assert lab.runtime.endpoints.require(target.endpoint_id).active_call_id == call_id

        hangup = asyncio.create_task(lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": call_id,
        }, blocking=True, context=context))
        try:
            await asyncio.wait_for(session.termination_started.wait(), 3)
            if bye_mode in {"start_failure", "write_failure"}:
                await asyncio.wait_for(failed.wait(), 2)
                # The silent INVITE still owns the cleanup barrier.
                await asyncio.wait((hangup,), timeout=0.1)
                assert_claims_retained()
                return
            if bye_mode == "delayed":
                try:
                    async with asyncio.timeout(2):
                        while client._dialog_termination_task is None:
                            await asyncio.sleep(0)
                    await asyncio.wait((hangup,), timeout=0.1)
                    assert_claims_retained()
                finally:
                    client._dialog_request_lock.release()
            bye, bye_address = await wire.b.receive("BYE")
            assert bye.header("Call-ID") == second.header("Call-ID")
            states = observer.previous
            assert states[source.endpoint_id]["state"] != "in_call"
            assert states[target.endpoint_id]["state"] != "in_call"
            try:
                await asyncio.wait_for(asyncio.shield(hangup), 2)
            finally:
                if bye_mode == "delayed":
                    respond(bye, bye_address)
            assert not session.terminated.is_set()
            assert not lab.runtime.endpoints.require(source.endpoint_id).active_call_id
            assert not lab.runtime.endpoints.require(target.endpoint_id).active_call_id
            redial = await call_from_document(lab, source, "mobile-origin", context, resources,
                {"device_id": source.device_id, "destination": target.name})
            retry, _ = await wire.b.receive("INVITE")
            assert retry.header("Call-ID") != second.header("Call-ID")
            retry_ack, _ = await wire.b.receive("ACK")
            assert retry_ack.header("Call-ID") == retry.header("Call-ID")
            next_id = redial.media.call_id
            assert next_id != call_id
            assert lab.calls.resolve_session_id(retry.header("Call-ID")) == next_id
        finally:
            if late_status == 200:
                wire.a.contact = wire.a
                receive(raw, address)
            else:
                wire.a.transport.sendto(sip.build_uas_response(
                    first, 480, "Temporarily Unavailable", to_tag="retired"), address)
            await asyncio.wait_for(hangup, 6)
        if late_status == 200:
            late_ack, _ = await wire.a.receive("ACK")
            late_bye, _ = await wire.a.receive("BYE")
            assert late_ack.header("Call-ID") == late_bye.header("Call-ID") == first.header("Call-ID")
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_idle(session, original_context)
        assert lab.runtime.endpoints.require(source.endpoint_id).active_call_id == next_id
        assert lab.runtime.endpoints.require(target.endpoint_id).active_call_id == next_id
        successor = lab.calls.get_session(next_id)
        async with asyncio.timeout(3):
            while not successor.answer_committed:
                await asyncio.sleep(0)
        retry_context = lab.calls.ha_context(next_id)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": next_id,
        }, blocking=True, context=context)
        assert_idle(successor, retry_context)
        assert not lab.calls.sessions
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
