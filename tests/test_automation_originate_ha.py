"""Ordinary HA scripts originate announcement calls over real SIP/RTP sockets."""

from custom_components.voip_stack.core.media import sockets as media_sockets

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
import re
import secrets
import socket
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers import config_validation as cv
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.core import rtp, sip

pytestmark = pytest.mark.ha


def assert_call_resources_released(lab):
    """Account snapshots may remain; live call and media ownership may not."""
    from custom_components.voip_stack.ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.presentation.phone_state import phone_states

    resources = runtime_resource_snapshot(lab.calls, rtp_port_pool=lab.runtime.rtp_port_pool,
        call_artifacts=lab.calls, browser_media=lab.runtime.media, runtime_tasks=lab.runtime.tasks)
    assert resources["call_scoped_quiescent"], resources
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
    for endpoint_id, cached in lab.runtime.browser_phone_states.items():
        endpoint = lab.runtime.endpoints.require(endpoint_id)
        assert endpoint.supports_ha_client
        state = _account_state(lab.hass, endpoint_id)
        assert state["state"] in {"idle", "unavailable"}, (
            f"{endpoint_id}: cache={cached.get('state')} public={state.get('state')} "
            f"call_id={state.get('call_id')} can_attach_media={state.get('can_attach_media')} "
            f"call_scoped_quiescent={resources['call_scoped_quiescent']}"
        )
        call_id = cached.get("call_id") or cached.get("last_terminal_call_id")
        if call_id:
            assert lab.calls.is_terminated(lab.calls.resolve_session_id(call_id))
        assert phone_states(lab.hass)[endpoint_id]["calls"] == []
        assert state["can_attach_media"] is False


class Phone(asyncio.DatagramProtocol):
    def __init__(self, rtp_socket):
        self.rtp_socket = rtp_socket
        self.capabilities = PHONE_CAPABILITIES
        self.transport = None
        self.invites = []
        self.requests = []
        self.invalid_datagrams = []
        self.invited = asyncio.Event()
        self.bye = asyncio.Event()
        self.answered = asyncio.Event()
        self.auto_answer = True
        self.final_status = 200
        self.answer_on_cancel = False
        self.direction = "sendrecv"
        self.last_request = None
        self.remote = None
        self.frames = []
        self.audio = asyncio.Queue()
        self.bye_at = None

    def connection_made(self, transport):
        self.transport = transport

    def respond(self, request, address, status, body=b""):
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        to = request.header("To")
        headers.append(("To", to if ";tag=" in to else to + ";tag=bedroom"))
        if body:
            host, port = self.transport.get_extra_info("sockname")
            headers += [("Content-Type", "application/sdp"), ("Contact", f"<sip:bedroom@{host}:{port}>")]
        reason = {180: "Ringing", 200: "OK", 486: "Busy Here", 487: "Request Terminated",
                  488: "Not Acceptable Here", 503: "Service Unavailable", 603: "Decline"}[status]
        self.transport.sendto(sip.build_response(status, reason, headers, body), address)

    async def static_entry(self, lab, identity, *, user=None, metadata=None):
        """Describe this static UDP peer using its actual standard OPTIONS reply."""
        from custom_components.voip_stack.core import sdp
        from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
        from custom_components.voip_stack.pbx.plan.roster import RosterEntry

        host, port = self.transport.get_extra_info("sockname")
        uri = f"sip:{user or identity}@{host}:{port}"
        response = await sip_endpoint_manager(lab.hass).async_options(uri, (host, port), "UDP")
        assert response is not None and response.status_code == 200
        assert response.header("Content-Type") == "application/sdp"
        assert response.body == self.capabilities
        entry = RosterEntry(identity, sip_uri=uri, metadata={**(metadata or {}),
            "sip_capabilities_known": True, **sdp.options_capabilities(response.body)})
        assert not entry.sip_contacts.registered
        return entry

    def answer(self):
        request = self.last_request
        if self.final_status != 200:
            self.respond(request, self.remote, self.final_status)
            return
        match = re.search(rb"a=rtpmap:(\d+) L16/16000(?:/1)?\r", request.body)
        assert match, request.body
        self.payload_type = int(match[1])
        # RFC 8866 makes ptime optional, including on a send-only offer.
        # This independent test phone uses 20 ms when no preference is sent.
        requested_ptime = re.search(rb"a=ptime:([0-9.]+)\r", request.body)
        ptime = requested_ptime[1].decode() if requested_ptime else "20"
        body = (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Phone\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {self.rtp_socket.getsockname()[1]} RTP/AVP {self.payload_type}\r\n"
            f"a=rtpmap:{self.payload_type} L16/16000\r\na=ptime:{ptime}\r\na={self.direction}\r\n"
        ).encode()
        self.respond(request, self.remote, 200, body)
        self.answered.set()

    def datagram_received(self, raw, address):
        try:
            request = sip.parse_message(raw)
        except sip.SipError:
            self.invalid_datagrams.append((address, len(raw), raw[:20].hex()))
            return
        self.requests.append(request)
        if request.method == "OPTIONS":
            self.respond(request, address, 200, self.capabilities)
        elif request.method == "INVITE":
            self.invites.append(request)
            self.last_request, self.remote = request, address
            self.respond(request, address, 180)
            self.invited.set()
            if self.auto_answer:
                self.answer()
        elif request.method == "CANCEL":
            self.respond(request, address, 200)
            if self.answer_on_cancel:
                self.answer()
            else:
                self.respond(self.last_request, address, 487)
        elif request.method == "BYE":
            self.bye_at = asyncio.get_running_loop().time()
            self.respond(request, address, 200)
            self.bye.set()

    def remote_hangup(self, *, cseq=2):
        request = self.last_request
        host, port = self.transport.get_extra_info("sockname")
        target = str(sip.parse_sip_uri(request.header("Contact")))
        headers = [
            ("Via", f"SIP/2.0/UDP {host}:{port};branch=z9hG4bK-remote-bye"),
            ("From", request.header("To") + ";tag=bedroom"),
            ("To", request.header("From")), ("Call-ID", request.header("Call-ID")),
            ("CSeq", f"{cseq} BYE"),
        ]
        self.transport.sendto(sip.build_request("BYE", target, headers), self.remote)


PHONE_PASSWORD = 'isolated-test-only'
PHONE_CAPABILITIES = (
    b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Linear PCM phone\r\n"
    b"c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
    b"m=audio 0 RTP/AVP 96\r\na=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n"
)


async def register_shared_phone(lab, index, *, network=False, peer=None, contact_user=None, expires=120,
                                contact_uri="", user_agent="", username=""):
    """Authenticate the existing peer Contact through the production registrar."""
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization
    registrar = _integration_services(lab.hass).get('registrar')
    if peer is None:
        peer = lab.phones[index]
    address = peer.transport.get_extra_info('sockname')[:2]
    listener = "::1" if ":" in address[0] else "127.0.0.1"
    authority = sip.format_host_port(listener)
    username = username or f'bedroom{index}'
    uri = f"sip:{authority}:{lab.runtime.transport_config['sip_port']}"
    identity = f'shared-bedroom-registration-{secrets.token_hex(8)}'
    contact = contact_uri or str(sip.SipUri(contact_user or username, *address))
    responses = asyncio.Queue()
    if network:
        previous = peer.datagram_received
        def receive(raw, remote):
            message = sip.parse_message(raw)
            if message.is_response and message.header('Call-ID') == identity and message.header('CSeq').endswith(' REGISTER'):
                responses.put_nowait(message)
            else:
                previous(raw, remote)
        peer.datagram_received = receive

    async def exchange(cseq, authorization=''):
        headers = [('Via', f'SIP/2.0/UDP {sip.format_host_port(*address)};branch=z9hG4bK-shared-{index}-{cseq};rport'),
            ('From', f'<sip:{username}@{authority}>;tag=shared-{index}'), ('To', f'<sip:{username}@{authority}>'),
            ('Call-ID', identity), ('CSeq', f'{cseq} REGISTER'),
            ('Contact', f'<{contact}>'), ('Expires', str(expires))]
        if user_agent:
            headers.append(("User-Agent", user_agent))
        if authorization:
            headers.append(('Authorization', authorization))
        raw = sip.build_request('REGISTER', uri, headers)
        if network:
            peer.transport.sendto(raw, (listener, lab.runtime.transport_config['sip_port']))
            result = await asyncio.wait_for(responses.get(), 2)
            return result.status_code, result.headers
        result = await registrar.handle_register(sip.parse_message(raw), address, 'UDP')
        return result.status, result.headers

    try:
        status, headers = await exchange(1)
        assert status == 401
        challenge = next(value for key, value in headers if key.casefold() == 'www-authenticate')
        authorization = build_digest_authorization(challenge_header=challenge, username=username,
            password=PHONE_PASSWORD, method='REGISTER', uri=uri)
        assert (await exchange(2, authorization))[0] == 200
    finally:
        if network:
            peer.datagram_received = previous
    matching = [b for b in registrar.registered_contacts(username) if b.contact_uri == contact]
    if expires == 0:
        assert not matching
        return
    assert len(matching) == 1
    if network:
        # A replacement Contact negotiates its own capabilities after REGISTER.
        async with asyncio.timeout(3):
            while not matching[0].capabilities_fresh:
                await asyncio.sleep(.01)


async def refresh_shared_phone(lab, index, *, capabilities=None):
    """Refresh this peer's real Contact and keep its authoritative OPTIONS row."""
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar

    phone = lab.phones[index]
    if capabilities is not None:
        phone.capabilities = capabilities
    await register_shared_phone(lab, index, network=True, expires=0)
    await register_shared_phone(lab, index, network=True)
    registrar = sip_registrar(lab.hass)
    username = f"bedroom{index}"
    row = next(item for item in registrar.registered_roster_entries() if item.id == username)
    assert row.sip_contacts.media.options is not None
    assert row.sip_contacts.media.options.fresh()
    assert row.sip_contacts.media.registered
    position = next(position for position, item in enumerate(lab.roster) if item.id == username)
    lab.roster[position] = row
    lab.runtime.directory.replace(lab.roster)
    return row


async def register_client_capabilities(lab, index, client, capabilities):
    """Publish the offerless client's capabilities on its authenticated UDP flow."""
    previous = client.protocol.datagram_received

    def receive(raw, address):
        request = sip.parse_message(raw)
        if request.method != "OPTIONS":
            previous(raw, address)
            return
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=capabilities"),
                    ("Content-Type", "application/sdp")]
        client.transport.sendto(sip.build_response(200, "OK", headers, capabilities), address)

    client.protocol.datagram_received = receive
    await register_shared_phone(lab, index, network=True, peer=client.protocol,
        contact_uri=client._initial_contact_uri())


async def test_sip_lab_reserves_both_transports_before_endpoint_setup(socket_enabled):
    import errno
    from .sip_peer_sockets import reserved_listener

    with reserved_listener(asyncio.get_running_loop()) as port:
        for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
            with socket.socket(socket.AF_INET, kind) as contender, pytest.raises(OSError) as exc:
                contender.bind(("0.0.0.0", port))
            assert exc.value.errno == errno.EADDRINUSE


@pytest.fixture
async def lab(hass, monkeypatch, socket_enabled, request):
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.services import services
    from custom_components.voip_stack.ha.automation import automation_call
    from custom_components.voip_stack.ha.composition import voicemail
    from custom_components.voip_stack.ha.services import mailbox_commands
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    from .sip_peer_sockets import bind_media_pair

    sockets, transports, phones, collectors = [], [], [], []
    for _ in range(2):
        sock, rtcp_socket = bind_media_pair()
        sockets.extend((sock, rtcp_socket))
        transport, phone = await hass.loop.create_datagram_endpoint(lambda: Phone(sock), local_addr=("127.0.0.1", 0))
        transports.append(transport)
        phones.append(phone)
        async def collect(receiver=phone):
            while True:
                raw = await hass.loop.sock_recv(receiver.rtp_socket, 2048)
                await receiver.audio.put((raw, hass.loop.time()))
        collectors.append(asyncio.create_task(collect()))
    endpoints = EndpointRegistry()
    roster = [RosterEntry("Wakeup-Caller", metadata={"virtual_endpoint": "automation", "automation_timeout": 30})]
    for index, transport in enumerate(transports):
        name = f"bedroom{index}"
        endpoints.register(PhoneEndpoint(
            endpoint_id=name, name=name, kind=EndpointKind.SIP_ACCOUNT,
            username=name, device_id=f"device-{name}",
        ))
        roster.append(RosterEntry(name, sip_uri=f"sip:{name}@127.0.0.1:{transport.get_extra_info('sockname')[1]}",
                                  metadata={"endpoint_id": name, "endpoint_kind": "sip_account"}))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        base_rtp_port = probe.getsockname()[1]
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
    options = getattr(getattr(request.node, "callspec", None), "params", {}).get("trunks")
    config = {"initial_phone_created": True, "sip_registrar_enabled": True}
    if options == "video":
        config[CONF_SIP_VIDEO] = True
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config(config))
    entry.add_to_hass(hass)
    from homeassistant.config_entries import ConfigSubentry
    for name in ('bedroom0', 'bedroom1'):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type='phone', title=name,
            unique_id='phone:' + name, data={'kind': 'sip_account', 'name': name, 'username': name,
                'password': PHONE_PASSWORD, 'username_source': 'user'}))
    from homeassistant.helpers import entity_registry as er
    er.async_get(hass).async_get_or_create(
        "sensor", "voip_stack", "voip_stack_phonebook", config_entry=entry,
        suggested_object_id="voip_phonebook",
    )
    er.async_get(hass).async_get_or_create(
        "event", "voip_stack", "voip_stack_call_event", config_entry=entry,
        suggested_object_id="voip_stack_call",
    )
    calls = CallRegistry(allow_dark_sessions=not options)
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams
    runtime = VoipStackRuntime(
        media_streams=PermanentMediaStreams(dual_stack=bool(entry_transport_config(entry).get("sip_ipv6_address"))),
        transport_config={**entry_transport_config(entry), "rtp_port": base_rtp_port,
            "advertise_host": "127.0.0.1", 'sip_registrar_enabled': True},
        assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints), sip=calls, directory=PhoneDirectory(roster),
    )
    entry.runtime_data = runtime
    from custom_components.voip_stack.ha.directory import application_targets
    monkeypatch.setattr(application_targets, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(application_targets, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(application_targets, "roster_from_peers", lambda *_args: roster)
    from custom_components.voip_stack.ha.services.parking import async_park_call
    from custom_components.voip_stack.ha.services.browser_hold import async_set_hold
    from custom_components.voip_stack.ha.composition.parking import park_call
    from custom_components.voip_stack.ha.services.call_recording import async_start_recording, async_stop_recording, async_get_recording, async_delete_recording
    from custom_components.voip_stack.ha.services.pickup import async_pickup_call
    from custom_components.voip_stack.ha.services.phone_state import async_get_phone_state
    from custom_components.voip_stack.ha.services.external_call_access import async_set_external_call_access
    from custom_components.voip_stack.ha.services.messaging import async_send_message
    await services.async_register_services(hass, {
        "send_message": async_send_message,
        "call": voip_stack._handle_sip_call_target_service,
        "answer": voip_stack._handle_sip_answer_service,
        "decline": voip_stack._handle_sip_decline_service,
        "forward": voip_stack._handle_sip_forward_service,
        "transfer": voip_stack._handle_sip_transfer_service,
        "park": partial(async_park_call, deposit=park_call),
        "hold": async_set_hold,
        "resume": async_set_hold,
        "pickup": async_pickup_call,
        "get_phone_state": async_get_phone_state,
        "set_external_call_access": async_set_external_call_access,
        "start_recording": async_start_recording,
        "stop_recording": async_stop_recording,
        "get_recording": async_get_recording,
        "delete_recording": async_delete_recording,
        "tts_say": automation_call.async_tts_say,
        "wait_for_dtmf": automation_call.async_wait_for_dtmf,
        "play_media": automation_call.async_play_media,
        "hangup": voip_stack._handle_sip_hangup_service,
        "send_to_voicemail": voicemail.async_send_to_voicemail,
        "set_voicemail_settings": mailbox_commands.async_set_voicemail_settings,
        "set_phone_settings": voip_stack._handle_set_phone_settings_service,
        "transcribe_voicemail": mailbox_commands.async_transcribe_voicemail,
        "get_voicemail": mailbox_commands.async_get_voicemail,
    })
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    sync_registry_from_entry(hass, entry)
    obj = SimpleNamespace(hass=hass, phones=phones, calls=calls, runtime=runtime, roster=roster)
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.sip import invite_router
    from custom_components.voip_stack.ha.directory import peer_snapshot
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: roster)
    from .sip_peer_sockets import reserved_listener
    with reserved_listener(hass.loop) as port:
        runtime.transport_config["sip_port"] = port
        assert await endpoint_runtime.async_start_sip_endpoint(hass)
    registrar = _integration_services(hass).get("registrar")
    for index in range(2):
        await register_shared_phone(obj, index, network=True)
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    recompute_account_availability(hass)
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    automation = [row for row in roster if row.metadata.get('virtual_endpoint') == 'automation']
    roster[:] = [*compose_directory_entries(hass, [], registrar.registered_roster_entries()), *automation]
    runtime.directory.replace(roster)
    yield obj
    # This manual runtime does not install the entry's normal shutdown hooks.
    # Withdraw contacts while their account and Call projection is still live.
    runtime.browser_documents.close()
    # Close its shielded directory work before cancelling the SIP wrappers.
    if runtime.phonebook is not None:
        await runtime.phonebook.async_close()
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    # A listener restart replaces both the Call registry and its SIP services.
    current = runtime.sip
    if current is not None:
        for session in list(current.sessions.values()):
            task = current.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if task is not None:
                await task
        await endpoint_runtime.async_stop_sip_endpoint(hass)
    if current is not calls:
        await calls.shutdown()
    for transport in transports:
        transport.close()
    for task in collectors:
        task.cancel()
    await asyncio.gather(*collectors, return_exceptions=True)
    for sock in sockets:
        sock.close()
    assert not [item for phone in phones for item in phone.invalid_datagrams]


def sequence(destination="bedroom0"):
    return [
        {"action": "voip_stack.call", "data": {"source_automation": "Wakeup-Caller", "destination": destination, "answer_timeout": 5}, "response_variable": "dialed"},
        {"action": "voip_stack.tts_say", "data": {"call_id": "{{ dialed.call_id }}", "expected_generation": "{{ dialed.generation }}", "tts_entity_id": "tts.test", "message": "Wake up"}},
        {"action": "voip_stack.hangup", "data": {"call_id": "{{ dialed.call_id }}", "expected_generation": "{{ dialed.generation }}"}},
    ]


def tts_fixture(monkeypatch, lab, *, block=False):
    from homeassistant.components import tts

    calls = []
    started = asyncio.Event()
    cancelled = asyncio.Event()
    pcm = b"\x80\x01" * 960

    class Stream:
        def async_set_message(self, message):
            assert message == "Wake up"

        def delete(self):
            """Public ResultStream token removal; native cache tests cover it."""

        async def async_stream_result(self):
            started.set()
            try:
                if block:
                    await asyncio.Event().wait()
                for chunk in (pcm[:13], pcm[13:777], pcm[777:]):
                    yield chunk
            finally:
                cancelled.set()

    def create(*args):
        calls.append(args)
        return Stream()

    monkeypatch.setattr(tts, "async_create_stream", create)
    return SimpleNamespace(calls=calls, started=started, cancelled=cancelled, pcm=pcm)


@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize("forwarded", [False, True])
async def test_ordinary_script_calls_then_speaks_and_hangs_up(lab, monkeypatch, delayed, forwarded):
    stream = tts_fixture(monkeypatch, lab)
    if forwarded:
        from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
        lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
            "always": {"kind": "contact", "target": "bedroom1"},
        }))
    phone = lab.phones[int(forwarded)]
    phone.auto_answer = not delayed
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    try:
        await asyncio.wait_for(phone.invited.wait(), 2)
        if delayed:
            assert stream.calls == []
            assert not task.done()
            phone.answer()
        await asyncio.wait_for(task, 5)
        await asyncio.wait_for(phone.bye.wait(), 2)
        received = bytearray()
        last_audio_at = 0
        async with asyncio.timeout(2):
            while len(received) < len(stream.pcm):
                raw, arrived_at = await phone.audio.get()
                packet = rtp.parse_packet(raw)
                assert packet.payload_type == phone.payload_type
                if any(packet.payload):
                    converted = bytearray(len(packet.payload))
                    converted[::2], converted[1::2] = packet.payload[1::2], packet.payload[::2]
                    received.extend(converted)
                    last_audio_at = arrived_at
        assert bytes(received) == stream.pcm
        assert phone.bye_at - last_audio_at >= 0.18
        assert len(stream.calls) == 1
        if forwarded:
            assert not lab.phones[0].invites
        assert not any(session.live for session in lab.calls.sessions.values())
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
        assert_call_resources_released(lab)
    finally:
        await script.async_stop()
        await asyncio.gather(task, return_exceptions=True)


async def test_stopping_script_while_ringing_cancels_call(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab)
    phone = lab.phones[0]
    phone.auto_answer = False
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    await asyncio.wait_for(phone.invited.wait(), 2)
    await script.async_stop()
    await asyncio.gather(task, return_exceptions=True)
    assert stream.calls == []
    assert any(request.method == "CANCEL" for request in phone.requests)
    assert not any(session.live for session in lab.calls.sessions.values())


async def test_phone_deadline_cancels_real_sip_invite_with_inherited_action_budget(lab, monkeypatch):
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "ringing_timeout": 1, "no_answer": {"kind": "hangup"},
    }))
    stream = tts_fixture(monkeypatch, lab)
    phone = lab.phones[0]
    phone.auto_answer = False
    actions = sequence()
    actions[0]["data"].pop("answer_timeout")
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions)), "Wakeup", "automation")
    async with asyncio.timeout(3):
        with pytest.raises(ServiceValidationError):
            await script.async_run(context=Context())
    assert stream.calls == []
    assert any(request.method == "CANCEL" for request in phone.requests)
    assert not any(session.live for session in lab.calls.sessions.values())
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.slow
@pytest.mark.timeout(75)
async def test_default_final_wait_accepts_real_answer_after_old_sixty_second_limit(lab):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    phone = lab.phones[0]
    phone.auto_answer = False
    client = SipCallClient(
        local_ip="127.0.0.1", local_name="Caller", local_sip_port=0, local_rtp_port=42000,
        supported_formats=[AudioFormat(16000, "s16le", 1, 20)],
    )
    answer = None
    try:
        result = await client.invite(
            target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=phone.transport.get_extra_info("sockname")[1], timeout=2,
        )
        assert result == "ringing"
        started = lab.hass.loop.time()
        answer = lab.hass.loop.call_later(61, phone.answer)
        async with asyncio.timeout(65):
            assert await client.wait_for_final() == "in_call"
        assert lab.hass.loop.time() - started >= 60
        await client.terminate()
        await asyncio.wait_for(phone.bye.wait(), 2)
    finally:
        if answer is not None:
            answer.cancel()
        await client.close()


@pytest.mark.parametrize("remote_hangup", [False, True])
async def test_final_sip_answer_wins_timeout_while_media_is_starting(lab, monkeypatch, remote_hangup):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT

    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "ringing_timeout": 1, "no_answer": {"kind": "hangup"},
    }))
    ringing, starting, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_start = LocalCallMedia.start

    async def gated_start(media):
        starting.set()
        try:
            await release.wait()
            await original_start(media)
        finally:
            stopped.set()

    monkeypatch.setattr(LocalCallMedia, "start", gated_start)
    @callback
    def observe_ringing(event):
        if event.data.get("state") == "remote_ringing":
            ringing.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe_ringing)
    stream = tts_fixture(monkeypatch, lab)
    phone = lab.phones[0]
    phone.auto_answer = False
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    try:
        await asyncio.wait_for(ringing.wait(), 2)
        call_id = phone.last_request.header("Call-ID")
        deadline = lab.calls.resource_for(call_id, "deadline:phone_policy")
        assert deadline is not None
        phone.answer()
        await asyncio.wait_for(starting.wait(), 2)
        if remote_hangup:
            phone.remote_hangup()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            assert stopped.is_set()
            assert not stream.calls
            assert not any(session.live for session in lab.calls.sessions.values())
            return
        call_id = phone.last_request.header("Call-ID")
        session = lab.calls.get_session(call_id)
        # A committed final answer may now cancel this owned deadline
        # automatically. Its already-queued callback must also remain harmless.
        deadline._expired()
        fallback = next((item for item in session.tasks if item.get_name() == "phone-policy-fallback"), None)
        if fallback is not None:
            await fallback
        assert session.live
        assert session.termination_intent is None
        release.set()
        await asyncio.wait_for(task, 3)
        await asyncio.wait_for(phone.bye.wait(), 2)
    finally:
        unsubscribe()
        release.set()
        await script.async_stop()
        await asyncio.gather(task, return_exceptions=True)


async def test_stopping_script_during_tts_terminates_call(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab, block=True)
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    await asyncio.wait_for(stream.started.wait(), 2)
    await script.async_stop()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(lab.phones[0].bye.wait(), 2)
    assert stream.cancelled.is_set()
    assert not any(session.live for session in lab.calls.sessions.values())


async def test_parallel_script_runs_keep_separate_calls(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab)
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence("{{ bedroom }}"))), "Wakeup", "automation", script_mode="parallel")
    await asyncio.wait_for(asyncio.gather(
        script.async_run({"bedroom": "bedroom0"}, Context()),
        script.async_run({"bedroom": "bedroom1"}, Context()),
    ), 5)
    assert len(stream.calls) == 2
    assert lab.phones[0].invites[0].header("Call-ID") != lab.phones[1].invites[0].header("Call-ID")
    assert all(phone.bye.is_set() for phone in lab.phones)
    assert not any(session.live for session in lab.calls.sessions.values())


async def dial(lab, context, **extra):
    return await lab.hass.services.async_call("voip_stack", "call", {
        "source_automation": "Wakeup-Caller", "destination": "bedroom0",
        "answer_timeout": 1, **extra,
    }, blocking=True, return_response=True, context=context)


@pytest.mark.parametrize("status", [486, None])
async def test_busy_or_unanswered_peer_releases_call_without_tts(lab, monkeypatch, status):
    stream = tts_fixture(monkeypatch, lab)
    phone = lab.phones[0]
    phone.auto_answer = status is not None
    phone.final_status = status
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context())
    assert stream.calls == []
    assert not any(session.live for session in lab.calls.sessions.values())
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("late_answer", [False, True])
async def test_no_answer_policy_retargets_outgoing_announcement_without_replacing_session(lab, monkeypatch, late_answer):
    from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "ringing_timeout": 1,
        "no_answer": {"kind": "contact", "target": "bedroom1"},
    }))
    lab.runtime.forwarding = bind_forward_admission(SimpleNamespace(
        hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
    ), lab.calls)
    first, second = lab.phones
    first.auto_answer = False
    first.answer_on_cancel = late_answer
    stream = tts_fixture(monkeypatch, lab)
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    result = await asyncio.wait_for(script.async_run(context=Context()), 8)
    assert result.variables["dialed"]["call_id"] == first.invites[0].header("Call-ID")
    assert second.invites[0].header("Call-ID") != result.variables["dialed"]["call_id"]
    assert len(first.invites) == len(second.invites) == 1
    assert any(request.method == "CANCEL" for request in first.requests)
    if late_answer:
        assert first.bye.is_set()
    assert second.bye.is_set()
    assert len(stream.calls) == 1
    voiced = []
    while not second.audio.empty():
        raw, _ = second.audio.get_nowait()
        payload = rtp.parse_packet(raw).payload
        if any(payload):
            voiced.append(payload)
    assert b"".join(voiced) == b"\x01\x80" * 960
    assert first.audio.empty()
    assert not lab.calls.sessions
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("outcome", ["busy", "timeout", "cancel"])
async def test_retarget_failure_or_cancellation_releases_both_attempts(lab, monkeypatch, outcome):
    from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy

    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "ringing_timeout": 1, "no_answer": {"kind": "contact", "target": "bedroom1"},
    }))
    lab.runtime.forwarding = bind_forward_admission(SimpleNamespace(
        hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
    ), lab.calls)
    first, second = lab.phones
    first.auto_answer = False
    second.auto_answer = outcome == "busy"
    second.final_status = 486 if outcome == "busy" else 200
    stream = tts_fixture(monkeypatch, lab)
    task = asyncio.create_task(dial(lab, Context(), answer_timeout=2))
    try:
        async with asyncio.timeout(4):
            await second.invited.wait()
            if outcome == "cancel":
                task.cancel()
            with pytest.raises((ServiceValidationError, asyncio.CancelledError)):
                await task
        assert not stream.calls
        assert not lab.calls.sessions
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
        assert any(request.method == "CANCEL" for request in first.requests)
        if outcome != "busy":
            assert any(request.method == "CANCEL" for request in second.requests)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("destination", ["bedroom1", "missing-phone"])
@pytest.mark.parametrize("failure_policy", ["resume", "busy", "terminate"])
async def test_announcement_forward_can_resume_original_destination(lab, monkeypatch, destination, failure_policy):
    from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission

    first, second = lab.phones
    first.auto_answer = False
    second.final_status = 486
    context = Context()
    stream = tts_fixture(monkeypatch, lab)
    task = asyncio.create_task(dial(lab, context, answer_timeout=5))
    try:
        await asyncio.wait_for(first.invited.wait(), 2)
        original_id = first.invites[0].header("Call-ID")
        original_session = lab.calls.get_session(original_id)
        original_control = original_session.control
        original_application = original_control.application
        first.auto_answer = True
        await bind_forward_admission(SimpleNamespace(
            hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
        ), lab.calls).forward(call_id=original_id, destination=destination, on_failure=failure_policy)
        assert original_session.control is original_control
        if failure_policy != "resume":
            with pytest.raises(ServiceValidationError):
                await asyncio.wait_for(task, 5)
            assert len(first.invites) == 1 and not stream.calls
            assert not lab.calls.sessions
            assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
            if failure_policy == "busy":
                assert original_session.termination_intent.reason.value == "busy"
                assert original_session.termination_intent.state == "busy"
            return
        result = await asyncio.wait_for(task, 5)
        assert result["call_id"] == original_id
        assert original_session.control is original_control
        assert original_session.control.application is original_application
        assert len(first.invites) == 2
        assert first.invites[1].header("Call-ID") != original_id
        assert len(second.invites) == (1 if destination == "bedroom1" else 0)
        assert any(request.method == "CANCEL" for request in first.requests)
        await lab.hass.services.async_call("voip_stack", "tts_say", {
            "tts_entity_id": "tts.test", "message": "Wake up",
        }, blocking=True, context=context)
        await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
        assert len(stream.calls) == 1 and first.bye.is_set()
        assert not lab.calls.sessions
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_stale_generation_and_different_controller_cannot_touch_call(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab)
    context = Context()
    result = await dial(lab, context)
    for controller, generation in ((Context(), result["generation"]), (context, result["generation"] + 1)):
        for action in ("tts_say", "hangup"):
            data = {"call_id": result["call_id"], "expected_generation": generation}
            if action == "tts_say":
                data.update(tts_entity_id="tts.test", message="Wake up")
            with pytest.raises(ServiceValidationError):
                await lab.hass.services.async_call("voip_stack", action, data,
                                                   blocking=True, context=controller)
            assert lab.calls.get_session(result["call_id"]).live
    assert stream.calls == []
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "call_id": result["call_id"], "expected_generation": result["generation"],
    }, blocking=True, context=context)
    assert lab.calls.get_session(result["call_id"]) is None


async def test_second_run_cannot_seize_busy_destination(lab):
    context = Context()
    result = await dial(lab, context)
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context())
    assert len(lab.phones[0].invites) == 1
    assert lab.calls.get_session(result["call_id"]).live


async def test_remote_bye_during_tts_cancels_stream_and_releases_call(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab, block=True)
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    try:
        await asyncio.wait_for(stream.started.wait(), 2)
        lab.phones[0].remote_hangup()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3)
        assert stream.cancelled.is_set()
        assert not any(session.live for session in lab.calls.sessions.values())
    finally:
        await script.async_stop()
        await asyncio.gather(task, return_exceptions=True)


async def test_normal_phone_name_cannot_be_used_as_automation_source(lab):
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), source_automation="bedroom0")
    assert not lab.phones[0].invites


@pytest.mark.parametrize("failure", ["synthesis", "timeout", "receive_only"])
async def test_tts_failure_ends_outgoing_application_call(lab, monkeypatch, failure):
    from homeassistant.components import tts

    if failure == "receive_only":
        lab.phones[0].direction = "sendonly"
    tts_fixture(monkeypatch, lab, block=failure == "timeout")
    if failure == "synthesis":
        def broken_tts(*_args):
            raise RuntimeError("synthetic TTS failure")
        monkeypatch.setattr(tts, "async_create_stream", broken_tts)
    actions = sequence()
    actions[1]["data"]["timeout"] = 1
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions)), "Wakeup", "automation")
    with pytest.raises(ServiceValidationError):
        await asyncio.wait_for(script.async_run(context=Context()), 4)
    await asyncio.wait_for(lab.phones[0].bye.wait(), 2)
    assert not any(session.live for session in lab.calls.sessions.values())


async def test_cancel_racing_with_final_answer_closes_accepted_dialog(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab)
    phone = lab.phones[0]
    phone.auto_answer = False
    phone.answer_on_cancel = True
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence())), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    await asyncio.wait_for(phone.invited.wait(), 2)
    await script.async_stop()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.wait_for(phone.bye.wait(), 2)
    assert any(request.method == "ACK" for request in phone.requests)
    assert stream.calls == []
    assert not any(session.live for session in lab.calls.sessions.values())


async def test_response_variable_is_optional(lab):
    context = Context()
    await lab.hass.services.async_call("voip_stack", "call", {
        "source_automation": "Wakeup-Caller", "destination": "bedroom0",
    }, blocking=True, context=context)
    assert len(lab.phones[0].invites) == 1
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
    assert not lab.calls.sessions


async def test_nested_voip_trigger_cannot_start_an_unbound_second_call(lab):
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution
    from custom_components.voip_stack.pbx.call.session import CallToken

    token = current_execution.set(CallExecution(CallToken("incoming-call", 1), {}))
    try:
        with pytest.raises(ServiceValidationError):
            await dial(lab, Context())
    finally:
        current_execution.reset(token)
    assert not lab.phones[0].invites


async def test_ordinary_browser_session_cannot_be_converted_by_tts(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab)
    session = lab.calls.upsert("browser-existing", state="in_call", owner="browser")
    with pytest.raises(ServiceValidationError):
        await lab.hass.services.async_call("voip_stack", "tts_say", {
            "call_id": session.call_id, "expected_generation": session.generation,
            "tts_entity_id": "tts.test", "message": "Wake up",
        }, blocking=True, context=Context())
    assert session.live
    assert stream.calls == []


async def test_script_stop_between_actions_is_bounded_by_application_deadline(lab):
    from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data

    position = next(i for i, row in enumerate(lab.roster) if row.id == "Wakeup-Caller")
    lab.roster[position] = contact_from_data({"type": "automation", "name": "Wakeup-Caller", "timeout": 1})
    lab.runtime.directory.replace(lab.roster)
    checkpoint = asyncio.Event()

    async def reached(_call):
        checkpoint.set()

    lab.hass.services.async_register("test", "checkpoint", reached)
    actions = [sequence()[0], {"action": "test.checkpoint"}, {"delay": 10}, sequence()[2]]
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions)), "Wakeup", "automation")
    task = asyncio.create_task(script.async_run(context=Context()))
    await asyncio.wait_for(checkpoint.wait(), 2)
    await script.async_stop()
    await asyncio.gather(task, return_exceptions=True)
    # HA cannot notify a completed service that a later Delay was stopped.
    # The call's documented idle deadline owns this remaining cleanup.
    assert any(session.live for session in lab.calls.sessions.values())
    await asyncio.wait_for(lab.phones[0].bye.wait(), 2)
    await lab.hass.async_block_till_done()
    assert not any(session.live for session in lab.calls.sessions.values())


def simple_sequence(destination="bedroom0"):
    actions = sequence(destination)
    actions[0].pop("response_variable")
    for action in actions[1:]:
        action["data"].pop("call_id")
        action["data"].pop("expected_generation")
    actions.insert(1, {"delay": {"milliseconds": 10}})
    return actions


async def test_two_scripts_speak_and_hang_up_their_own_call_without_ids(lab, monkeypatch):
    stream = tts_fixture(monkeypatch, lab)
    scripts = [Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(simple_sequence(f"bedroom{i}"))), f"Wakeup {i}", "automation") for i in range(2)]
    await asyncio.gather(*(script.async_run(context=Context()) for script in scripts))
    assert len(stream.calls) == 2
    for phone in lab.phones:
        assert phone.bye.is_set()
        assert len(phone.invites) == 1
        voiced = []
        while not phone.audio.empty():
            raw, _ = phone.audio.get_nowait()
            payload = rtp.parse_packet(raw).payload
            if any(payload):
                voiced.append(payload)
        assert b''.join(voiced) == b'\x01\x80' * 960
    assert not lab.calls.sessions
    assert_call_resources_released(lab)


async def test_implicit_action_never_falls_back_to_another_execution(lab, monkeypatch):
    tts_fixture(monkeypatch, lab)
    first, second = Context(), Context()
    one = await dial(lab, first)
    two = await dial(lab, second, destination="bedroom1")
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=first)
    for action, data in (("hangup", {}), ("tts_say", {"tts_entity_id":"tts.test", "message":"Wake up"})):
        with pytest.raises(ServiceValidationError, match="no outgoing Automation call"):
            await lab.hass.services.async_call("voip_stack", action, data, blocking=True, context=first)
    assert lab.calls.get_session(one["call_id"]) is None
    assert lab.calls.get_session(two["call_id"]).live
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=second)


@pytest.mark.parametrize("selection", ["implicit", "explicit", "during_cleanup"])
async def test_hangup_acknowledges_only_the_controllers_remotely_ended_call(lab, selection):
    first, second = Context(), Context()
    one = await dial(lab, first)
    two = await dial(lab, second, destination="bedroom1")
    session = lab.calls.get_session(one["call_id"])
    lab.phones[0].remote_hangup()
    await asyncio.wait_for(session.termination_started.wait(), 2)
    if selection != "during_cleanup":
        await asyncio.wait_for(session.terminated.wait(), 2)
    explicit = {"call_id": one["call_id"], "expected_generation": one["generation"]}
    await lab.hass.services.async_call("voip_stack", "hangup",
        explicit if selection == "explicit" else {}, blocking=True, context=first)
    assert session.terminated.is_set()
    for controller, data in (
        (first, {**explicit, "expected_generation": one["generation"] + 1}),
        (first, {**explicit, "call_id": "unknown-call"}), (second, explicit), (Context(), {}),
    ):
        with pytest.raises(ServiceValidationError):
            await lab.hass.services.async_call("voip_stack", "hangup", data, blocking=True, context=controller)
    assert lab.calls.get_session(two["call_id"]).live
    assert not any(phone.bye.is_set() for phone in lab.phones)
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=second)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("second_remote", [False, True])
async def test_implicit_hangup_tracks_the_latest_call_in_one_script(lab, second_remote):
    context = Context()

    async def hangup(**data):
        await lab.hass.services.async_call("voip_stack", "hangup", data, blocking=True, context=context)

    first = await dial(lab, context)
    original = lab.calls.get_session(first["call_id"])
    lab.phones[0].remote_hangup()
    await asyncio.wait_for(original.terminated.wait(), 2)
    second = await dial(lab, context, destination="bedroom1")
    current = lab.calls.get_session(second["call_id"])
    await hangup(expected_generation=first["generation"])
    assert current.live
    if second_remote:
        lab.phones[1].remote_hangup()
        await asyncio.wait_for(current.terminated.wait(), 2)
        await hangup()
    else:
        await hangup()
        with pytest.raises(ServiceValidationError, match="no outgoing Automation call"):
            await hangup()
    assert_call_resources_released(lab)


async def test_multiple_calls_in_same_execution_require_explicit_selection(lab):
    context = Context()
    one = await dial(lab, context)
    two = await dial(lab, context, destination="bedroom1")
    with pytest.raises(ServiceValidationError, match="multiple calls"):
        await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
    assert len(lab.calls.sessions) == 2
    for result in (one, two):
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "call_id":result["call_id"], "expected_generation":result["generation"],
        }, blocking=True, context=context)
    assert not lab.calls.sessions


async def test_outgoing_announcement_owns_rtp_port_before_invite_and_reuses_it(lab, monkeypatch):
    """An independent peer cannot take the advertised port during signaling."""
    phone = lab.phones[0]
    answer = phone.answer
    advertised = []
    exposed = []

    def observe_answer():
        port = int(re.search(rb"m=audio (\d+)", phone.last_request.body)[1])
        advertised.append(port)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as contender:
            try:
                contender.bind(("0.0.0.0", port))
            except OSError:
                pass
            else:
                exposed.append(port)
        answer()

    monkeypatch.setattr(phone, "answer", observe_answer)
    for _ in range(2):
        result = await dial(lab, Context())
        assert not exposed, "The INVITE advertised an RTP port not yet bound by its owner"
        media = lab.calls.resource_for(result["call_id"], "relay")
        assert media.transport.get_extra_info("sockname")[1] == advertised[-1]
        await lab.calls.terminate_call_wait(result["call_id"], intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        assert not lab.calls.sessions
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as released:
            released.bind(("0.0.0.0", advertised[-1]))


async def test_outgoing_rtp_bind_failure_releases_call_and_allows_retry(lab, monkeypatch):

    def unavailable(_port):
        raise OSError("RTP socket unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(media_sockets, "bind_sip_audio_socket", unavailable)
        with pytest.raises(ServiceValidationError):
            await dial(lab, Context())
    assert not lab.phones[0].invites
    assert not lab.calls.sessions
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    assert all(not phone.active_call_id for phone in lab.runtime.endpoints.endpoints)
    result = await dial(lab, Context())
    media = lab.calls.resource_for(result["call_id"], "relay")
    port = media.local_rtp_port
    await lab.calls.terminate_call_wait(result["call_id"], intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
    assert not lab.calls.sessions
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as released:
        released.bind(("0.0.0.0", port))


async def test_registered_phone_still_rejects_malformed_sip(lab):
    malformed = b"INVITE sip:bedroom0@127.0.0.1 SIP/2.0\r\nContent-Length: 0\r\n"
    with pytest.raises(sip.SipError, match="missing CRLF CRLF separator"):
        sip.parse_message(malformed)
    phone = lab.phones[0]
    address = ("127.0.0.1", 5060)
    received = len(phone.requests)
    phone.datagram_received(malformed, address)
    assert len(phone.requests) == received
    assert phone.invalid_datagrams.pop() == (address, len(malformed), malformed[:20].hex())
