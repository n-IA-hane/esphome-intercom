"""Named line selection sends real SIP and announcement RTP to the chosen peer."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from
from custom_components.voip_stack.ha.presentation.call_occurrence import event_fields

import asyncio
import re
import socket
import secrets
import struct

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.ha.runtime.entry import sip_trunk, sip_trunks
from custom_components.voip_stack.ha.sip.trunk_runtime import async_start_sip_trunk, async_stop_sip_trunk

from .test_automation_originate_ha import lab as lab, dial, tts_fixture, register_shared_phone
from .support.sip_invite_auth import send_authenticated_invite

pytestmark = pytest.mark.ha


def sip_test_account(lab, endpoint_id, *, audio_codecs=None):
    """Give this specific fixture phone credentials for the ordinary INVITE challenge."""
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount

    phone = lab.runtime.endpoints.require(endpoint_id)
    if audio_codecs is not None:
        from custom_components.voip_stack.ha.configuration.entry import config_entry
        from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id

        entry = config_entry(lab.hass)
        subentry = phone_subentry_by_endpoint_id(entry, endpoint_id)
        lab.hass.config_entries.async_update_subentry(
            entry, subentry, data={**subentry.data, "audio_codecs": list(audio_codecs)}
        )
    registrar = _integration_services(lab.hass).get("registrar")
    account = SipAccount(phone.username, phone.name, "isolated-test-only")
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), account])
    return account


@pytest.fixture
async def trunks(lab, monkeypatch, request):
    options = getattr(request, "param", False)
    full_runtime = bool(options)
    audio_codecs = options.get("audio_codecs", ["L16"]) if isinstance(options, dict) else ["L16"]
    if full_runtime:
        from unittest.mock import AsyncMock
        from custom_components.voip_stack.ha.composition import endpoint_runtime
        from custom_components.voip_stack.ha.sip import invite_router
        from custom_components.voip_stack.ha.directory import peer_snapshot

        if request.param == "video":
            from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
            from custom_components.voip_stack.ha.configuration.store import config_entry

            entry = config_entry(lab.hass)
            lab.hass.config_entries.async_update_entry(entry,
                data={**entry.data, CONF_SIP_VIDEO: True})
            lab.runtime.transport_config[CONF_SIP_VIDEO] = True

        # A listener reload replaces both its Calls and the composed services.
        # Stop the existing endpoint before publishing a replacement; assigning
        # only runtime.sip leaves the old manager alive and lets its shutdown
        # clear the newly assigned registry while this fixture retains it.
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        # The listener needs the same port on UDP and TCP. Keep it outside
        # peer media and OS ephemeral ranges to avoid cross-transport collisions.
        for _ in range(128):
            selected_port = 10000 + secrets.randbelow(2000)
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp_probe, socket.socket() as tcp_probe:
                    udp_probe.bind(("0.0.0.0", selected_port))
                    tcp_probe.bind(("0.0.0.0", selected_port))
            except OSError:
                continue
            lab.runtime.transport_config["sip_port"] = selected_port
            break
        else:
            raise RuntimeError("No free UDP/TCP port in the SIP laboratory range")
        # Import before patching, then restore both lookup namespaces on teardown.
        snapshot = AsyncMock(return_value=[])
        monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", snapshot)
        monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
        monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
        assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
        lab.calls = lab.runtime.sip
    configs = {}
    for index, identity in enumerate(("home", "work")):
        phone = lab.phones[index]
        original = phone.datagram_received

        def receive(raw, address, phone=phone, original=original):
            request = sip.parse_message(raw)
            if request.method != "REGISTER":
                original(raw, address)
                return
            headers = [(key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq", "Contact", "Expires")]
            phone.transport.sendto(sip.build_response(200, "OK", headers), address)

        monkeypatch.setattr(phone, "datagram_received", receive)
        configs[identity] = normalized_trunk_config({
            "trunk_enabled": True, "trunk_register": True, "trunk_server": "127.0.0.1",
            "trunk_port": phone.transport.get_extra_info("sockname")[1],
            "trunk_username": identity, "trunk_password": "test-only",
            # Reference providers use L16; explicit witnesses declare their own policy.
            "trunk_audio_codecs": audio_codecs,
            "trunk_options_interval": 30,
        })
    lab.runtime.trunk_configs = configs
    lab.runtime.default_trunk_id = "home"
    lab.runtime.trunk_config = configs["home"]
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    replace_contacts(lab.hass, entry, [
        *(row for row in contact_dicts(entry) if row.get("id") != "External"),
        {"id": "External", "name": "External", "number": "12345"},
    ])
    lab.roster.append(RosterEntry("External", number="12345"))
    lab.runtime.directory.replace(lab.roster)
    await async_start_sip_trunk(lab.hass, local_ip="127.0.0.1")
    try:
        assert all(await asyncio.gather(*(client.wait_for_registration(timeout=2) for client in sip_trunks(lab.hass).values())))
        if full_runtime:
            for index in range(2):
                await register_shared_phone(lab, index, network=True)
            from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
            automation = [row for row in lab.roster if row.metadata.get('virtual_endpoint') == 'automation']
            lab.roster[:] = [*compose_directory_entries(lab.hass, [], _integration_services(lab.hass).get('registrar').registered_roster_entries()), *automation]
            lab.runtime.directory.replace(lab.roster)
        yield lab
    finally:
        lab.runtime.browser_documents.close()
        await async_stop_sip_trunk(lab.hass)
        if full_runtime:
            await endpoint_runtime.async_stop_sip_endpoint(lab.hass)


@pytest.mark.parametrize("identity,index", [("home", 0), ("work", 1)])
async def test_automation_announcement_uses_selected_trunk_and_preserves_registration(trunks, monkeypatch, identity, index):
    lab = trunks
    stream = tts_fixture(monkeypatch, lab)
    context = Context()
    result = await dial(lab, context, destination="External", trunk_id=identity)
    session = lab.calls.get_session(result["call_id"])
    assert session.metadata["outbound_trunk_id"] == identity
    assert event_fields(lab.calls, session.call_id, "in_call")["outbound_trunk_id"] == identity
    assert len(lab.phones[index].invites) == 1
    assert not lab.phones[1 - index].invites
    assert lab.phones[index].invites[0].uri.startswith("sip:12345@")
    await lab.hass.services.async_call("voip_stack", "tts_say", {
        "tts_entity_id": "tts.test", "message": "Wake up",
    }, blocking=True, context=context)
    await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
    assert len(stream.calls) == 1
    voiced = []
    while not lab.phones[index].audio.empty():
        raw, _ = lab.phones[index].audio.get_nowait()
        packet = rtp.parse_packet(raw)
        if any(packet.payload):
            voiced.append(packet.payload)
    assert b"".join(voiced) == b"\x01\x80" * 960
    assert lab.phones[index].bye.is_set()
    assert event_fields(lab.calls, session.call_id, "ended")["outbound_trunk_id"] == identity
    assert not lab.calls.sessions
    assert all(client.ready and not client._outbound_dialogs for client in sip_trunks(lab.hass).values())


async def test_pending_announcement_forward_uses_explicit_trunk(trunks, monkeypatch):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission

    lab = trunks
    first, second = lab.phones
    first.auto_answer = False
    context = Context()
    stream = tts_fixture(monkeypatch, lab)
    task = asyncio.create_task(dial(lab, context, destination="External", trunk_id="home", answer_timeout=5))
    try:
        await asyncio.wait_for(first.invited.wait(), 2)
        call_id = first.invites[0].header("Call-ID")
        await bind_forward_admission(SimpleNamespace(
            hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
        ), lab.calls).forward(call_id=call_id, destination="External", trunk_id="work", on_failure="terminate")
        result = await asyncio.wait_for(task, 5)
        assert result["call_id"] == call_id
        assert len(first.invites) == len(second.invites) == 1
        assert lab.calls.get_session(call_id).metadata["outbound_trunk_id"] == "work"
        assert event_fields(lab.calls, call_id, "in_call")["outbound_trunk_id"] == "work"
        await lab.hass.services.async_call("voip_stack", "tts_say", {
            "tts_entity_id": "tts.test", "message": "Wake up",
        }, blocking=True, context=context)
        await lab.hass.services.async_call("voip_stack", "hangup", {}, blocking=True, context=context)
        assert event_fields(lab.calls, call_id, "ended")["outbound_trunk_id"] == "work"
        voiced = []
        while not second.audio.empty():
            packet = rtp.parse_packet(second.audio.get_nowait()[0])
            if any(packet.payload):
                voiced.append(packet.payload)
        assert b"".join(voiced) == b"\x01\x80" * 960
        assert len(stream.calls) == 1 and first.audio.empty()
        assert not lab.calls.sessions
        assert all(client.ready and not client._outbound_dialogs for client in sip_trunks(lab.hass).values())

    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("requested", ["missing", "work"])
async def test_explicit_missing_or_disabled_trunk_keeps_the_healthy_default_idle(trunks, requested):
    lab = trunks
    lab.runtime.trunk_configs["work"]["trunk_enabled"] = False
    assert sip_trunk(lab.hass, "home").ready
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), destination="External", trunk_id=requested)
    assert not any(phone.invites for phone in lab.phones)
    assert not lab.calls.sessions


async def test_unavailable_selected_trunk_never_dials_the_healthy_default(trunks):
    lab = trunks
    await sip_trunk(lab.hass, "work").stop()
    assert sip_trunk(lab.hass, "home").ready
    with pytest.raises(ServiceValidationError, match="unavailable"):
        await dial(lab, Context(), destination="External", trunk_id="work")
    assert not any(phone.invites for phone in lab.phones)
    assert not lab.calls.sessions


@pytest.mark.parametrize("override,index", [("", 1), ("home", 0)])
async def test_browser_phone_preference_and_explicit_override_dial_the_selected_line(
    trunks, hass_admin_user, override, index,
):
    await dial_browser_trunk(trunks, hass_admin_user, override, index, preferred="work")


async def dial_browser_trunk(lab, hass_admin_user, override, index, *, preferred, check_media=None):
    """Use the card's native call service with a registered browser document."""
    from homeassistant.core import ServiceCall, callback
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
    from custom_components.voip_stack.ha.runtime.phone_commands import CallControlRequest, PhoneOperation
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    from .native_document_test_inputs import register_documents, ready_audio, drain_tasks

    phone = PhoneEndpoint(endpoint_id="browser", name="Browser", kind=EndpointKind.BROWSER,
                          device_id="browser-device", availability="available",
                          policy=PhonePolicy(outbound_trunk_id=preferred))
    lab.runtime.endpoints.register(phone)
    lab.hass.states.async_set("sensor.voip_phonebook", "3", {"roster_json": dump_roster_json(lab.roster)})
    context = await register_documents(lab, (phone,), hass_admin_user, ("trunk-owner",))
    tasks = []
    outcome = lab.hass.loop.create_future()

    @callback
    def observe(event):
        if event.data.get("endpoint_id") == "browser" and event.data.get("state") == "in_call" and not outcome.done():
            outcome.set_result(event.data["call_id"])

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "browser-device", "destination": "External", "trunk_id": override,
            "media_client_id": "trunk-owner",
        }, blocking=True, context=context))
        tasks.append(command)
        document = await ready_audio(lab, phone.endpoint_id, "trunk-owner", tasks, command=command)
        await command
        assert await asyncio.wait_for(outcome, 2) == document.media.call_id
        assert len(lab.phones[index].invites) == 1
        assert not lab.phones[1 - index].invites
        wire_id = lab.phones[index].invites[0].header("Call-ID")
        call_id = document.media.call_id
        session = lab.calls.get_session(call_id)
        assert session is not None
        assert any(leg.dialog is not None and leg.dialog.dialog_ids.call_id == wire_id
            for leg in session.legs.values())
        selected = "home" if index == 0 else "work"
        assert session.metadata["outbound_trunk_id"] == selected
        assert event_fields(lab.calls, call_id, "in_call")["outbound_trunk_id"] == selected
        assert document_audio_port(find_document_participant(session, phone.endpoint_id)) is document.media.frame_audio
        assert document.media.frame_audio.attachment.current
        if check_media is not None:
            await check_media(document)
        await lab.runtime.phones.control(
            ServiceCall(lab.hass, "voip_stack", "hangup", {
                "device_id": "browser-device", "call_id": call_id}, context=context),
            PhoneOperation.HANGUP, CallControlRequest(call_id=call_id),
        )
        assert not lab.calls.sessions
        assert event_fields(lab.calls, call_id, "ended")["outbound_trunk_id"] == selected
        assert all(client.ready for client in sip_trunks(lab.hass).values())
    finally:
        unsubscribe()
        await drain_tasks(tasks)


@pytest.mark.parametrize(("initially_large", "challenge_invite"), [
    (False, True), (True, False), (True, True),
], ids=["407-growth", "large-initial", "large-initial-large-retry"])
async def test_browser_default_trunk_keeps_registered_udp_on_large_invite(
    trunks, hass_admin_user, monkeypatch, initially_large, challenge_invite, record_property,
):
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.core.sip_auth import verify_digest_authorization

    lab = trunks
    provider = lab.phones[0]
    await async_stop_sip_trunk(lab.hass)
    config = lab.runtime.trunk_configs["home"]
    config.update(trunk_audio_codecs=["G722", "PCMU", "PCMA"], trunk_video_codecs=[])
    if initially_large:
        # Both registered domains fit DNS limits. The longer one puts the
        # first INVITE above 1470 even without a Digest challenge.
        label = "provider" * 7 if challenge_invite else "provider" * 7 + "office"
        config["trunk_domain"] = ".".join([label] * 4)
    lab.runtime.trunk_config = config
    previous_receive = provider.datagram_received
    registered_sources, requests, dialog_requests = [], [], []
    nonce = "n" * 420

    def receive(raw, address):
        msg = sip.parse_message(raw)
        if msg.method in {"ACK", "BYE"}:
            dialog_requests.append((msg, address))
        if msg.method in {"REGISTER", "INVITE"}:
            registering = msg.method == "REGISTER"
            header = "Authorization" if registering else "Proxy-Authorization"
            if msg.method == "INVITE":
                requests.append((msg, address, len(raw)))
            if (registering or challenge_invite) and not msg.header(header):
                status, reason = (401, "Unauthorized") if registering else (407, "Proxy Authentication Required")
                challenge = "WWW-Authenticate" if registering else "Proxy-Authenticate"
                provider.transport.sendto(sip.build_uas_response(msg, status, reason, to_tag="provider",
                    extra_headers=((challenge, f'Digest realm="provider", nonce="{nonce}", qop="auth"'),)), address)
                return
            if registering or challenge_invite:
                verify_digest_authorization(authorization_header=msg.header(header), username="home",
                    password="test-only", method=msg.method, uri=msg.uri, realm="provider", nonce=nonce,
                    body=msg.body)
            if registering:
                registered_sources.append(address)
        previous_receive(raw, address)

    def answer():
        request = provider.last_request
        selected = next(fmt for fmt in sdp.offered_pcm_formats(request.body) if fmt.encoding == "PCMU")
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", provider.rtp_socket.getsockname()[1],
            selected, selected, remote_sdp=request.body)
        provider.respond(request, provider.remote, 200, body.encode())
        provider.answered.set()

    async def check_pcmu(document):
        from aiohttp import WSMsgType
        from types import SimpleNamespace
        from custom_components.voip_stack.core.media import audio_ws

        capture = document.media.frame_audio.input_format
        mic = audio_ws.encode_audio_frame(struct.pack("<h", 7932) * (capture.nominal_frame_bytes // 2))
        offer = sdp.parse_sdp(provider.last_request.body)
        audio_target = (offer["connection_ip"], offer["media_port"])
        # G.711 mu-law represents +7932 with 0xa0 and -7932 with 0x20.
        for sequence in range(10):
            packet = rtp.RtpPacket(0, sequence, sequence * 160, 87312, b"\x20" * 160)
            await lab.hass.loop.sock_sendto(provider.rtp_socket, rtp.build_packet(packet), audio_target)
            for _ in range(2):
                document.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=mic))
            await asyncio.sleep(.02)
        async with asyncio.timeout(2):
            while True:
                decoded = audio_ws.decode_audio_frame(await document.socket.frames.get())
                if max(abs(sample + 7932) for sample in memoryview(decoded).cast("h")) <= 2:
                    break
            while True:
                packet = rtp.parse_packet((await provider.audio.get())[0])
                assert packet.payload_type == 0
                if packet.payload and packet.payload == b"\xa0" * len(packet.payload):
                    break

    monkeypatch.setattr(provider, "datagram_received", receive)
    monkeypatch.setattr(provider, "answer", answer)
    # A provider may expose TCP but reject calls arriving outside the registered flow.
    tcp_connections = []
    def reject_tcp(_reader, writer):
        tcp_connections.append(writer)
        writer.close()

    port = provider.transport.get_extra_info("sockname")[1]
    async with await asyncio.start_server(reject_tcp, "127.0.0.1", port):
        await async_start_sip_trunk(lab.hass, local_ip="127.0.0.1")
        trunk = sip_trunks(lab.hass)["home"]
        assert await trunk.wait_for_registration(timeout=2)
        registration = trunk.transport
        await dial_browser_trunk(lab, hass_admin_user, "", 0, preferred="", check_media=check_pcmu)
        assert not tcp_connections
        assert registered_sources and len(requests) == (2 if challenge_invite else 1)
        initial = requests[0]
        assert (initial[2] > 1300) is initially_large
        assert (initial[2] > 1470) is (initially_large and not challenge_invite)
        assert all(address == registered_sources[-1] for _, address, _ in requests)
        record_property("initial_invite_bytes", initial[2])
        assert not initial[0].header("Proxy-Authorization")
        if challenge_invite:
            retry = requests[1]
            assert retry[2] > 1300 and retry[0].header("Proxy-Authorization")
            assert (retry[2] > 1470) is initially_large
            record_property("authenticated_invite_bytes", retry[2])
            assert initial[0].header("Call-ID") == retry[0].header("Call-ID")
            assert sip.parse_cseq(retry[0].header("CSeq")).number == sip.parse_cseq(initial[0].header("CSeq")).number + 1
            assert sip.parse_via(retry[0].header("Via")).branch != sip.parse_via(initial[0].header("Via")).branch
        assert provider.bye.is_set()
        assert [msg.method for msg, _ in dialog_requests] == (["ACK", "ACK", "BYE"] if challenge_invite else ["ACK", "BYE"])
        assert all(address == registered_sources[-1] and msg.header("Call-ID") == initial[0].header("Call-ID")
                   for msg, address in dialog_requests)
        assert not trunk._outbound_dialogs
        assert trunk.ready and trunk.transport is registration
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_registrar_only_phone_keeps_local_call_and_cannot_dial_or_forward_to_trunk(trunks):
    import pytest_socket
    from types import SimpleNamespace
    from .test_automation_originate_ha import Phone
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from .test_udp_outbound_flow_ha import PASSWORD, WirePhone, register_phone
    from custom_components.voip_stack.drivers.sip.sip_tcp_io import read_sip_stream_message

    pytest_socket.socket_allow_hosts(["127.0.0.1", "127.0.0.7", "127.0.0.8"], allow_unix_socket=True)
    lab = trunks
    origin = "registered-legacy"
    assert lab.runtime.endpoints.by_username(origin) is None
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount(origin, "Legacy", PASSWORD)])
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    contact_transport, phone = await lab.hass.loop.create_datagram_endpoint(WirePhone, local_addr=("127.0.0.7", 0))
    phone.contact = phone
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.8", 0))
    local_transport, local_phone = await lab.hass.loop.create_datagram_endpoint(lambda: Phone(audio),
        local_addr=("127.0.0.8", 0))
    local_phone.auto_answer = False
    local_port = local_transport.get_extra_info("sockname")[1]
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    replace_contacts(lab.hass, entry, [*contact_dicts(entry),
        {"id": "Local phone", "name": "Local phone", "sip_uri": f"sip:desk@127.0.0.8:{local_port}"}])
    lab.roster.append(RosterEntry("Local phone", sip_uri=f"sip:desk@127.0.0.8:{local_port}"))
    handlers, writers = set(), set()

    async def tcp_phone(reader, writer):
        handlers.add(asyncio.current_task())
        writers.add(writer)
        try:
            while raw := await read_sip_stream_message(reader):
                if raw == b"\r\n":
                    continue
                # One independent phone model serves both transport profiles.
                # Its synchronous response goes back on the requesting stream.
                local_phone.transport = SimpleNamespace(
                    sendto=lambda data, _address: writer.write(data),
                    get_extra_info=local_transport.get_extra_info,
                )
                try:
                    local_phone.datagram_received(raw, writer.get_extra_info("peername"))
                finally:
                    local_phone.transport = local_transport
                await writer.drain()
        finally:
            writers.discard(writer)
            handlers.discard(asyncio.current_task())
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(tcp_phone, "127.0.0.8", local_port)
    def calling_phone():
        return SipCallClient(local_ip="127.0.0.7", local_name="Legacy", local_uri_user=origin,
            local_sip_port=0, local_rtp_port=35462, supported_formats=[AudioFormat(16000, frame_ms=20)],
            username=origin, password=PASSWORD)

    active = None
    try:
        active = calling_phone()
        await active.invite(target="Local phone", remote_host=listener[0], remote_sip_port=listener[1], timeout=3)
        assert active.last_sip_status_code == 403 and not local_phone.invites and not lab.calls.sessions
        await active.close()
        active = None
        await register_phone(SimpleNamespace(lab=lab, registrar=registrar, listener=listener, a=phone),
                             username=origin, outbound=False)
        for destination in ("External", "Local phone"):
            active = calling_phone()
            result = await active.invite(target=destination, remote_host=listener[0], remote_sip_port=listener[1], timeout=3)
            if destination == "External":
                assert active.last_sip_status_code == 403
                assert not any(target.invites for target in lab.phones)
                await active.close()
                active = None
                continue
            assert result == "ringing"
            session = lab.calls.get_session(active.dialog_ids.call_id)
            assert session.metadata["registration_only_caller"] == origin
            assert not session.metadata.get("source_endpoint_id") and not session.metadata.get("inbound_trunk_id")
            with pytest.raises(PlanAdmissionError, match="External calls are disabled") as refused:
                await lab.runtime.forwarding.forward(call_id=session.call_id, destination="+12025550123", on_failure="resume")
            assert refused.value.cause is TerminalReason.FORBIDDEN
            assert refused.value.code == "external_calls_disabled"
            assert session.live and len(local_phone.invites) == 1 and not any(trunk.invites for trunk in lab.phones)
        await active.terminate()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert lab.runtime.endpoints.by_username(origin) is None
    finally:
        if active is not None:
            await active.close()
        server.close()
        await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        await asyncio.gather(*tuple(handlers), return_exceptions=True)
        contact_transport.close()
        local_transport.close()
        audio.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("rename", "preference"), [(False, "work"), (True, "work"), (False, "removed")])
async def test_sip_phone_uses_its_line_preference_through_real_ha_listener_and_duplex_rtp(trunks, rename, preference):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol

    lab = trunks
    lab.runtime.endpoints.register(PhoneEndpoint(
        endpoint_id="source", name="Source", username="source", kind=EndpointKind.SIP_ACCOUNT,
        availability="available", policy=PhonePolicy(outbound_trunk_id=preference),
    ))
    lab.roster.append(RosterEntry("source", address="127.0.0.2", metadata={"endpoint_id": "source"}))
    account = sip_test_account(lab, "source")
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    client = SipCallClient(local_ip="127.0.0.2", local_name="Source", local_uri_user="source",
                           local_sip_port=5060, local_rtp_port=audio.getsockname()[1],
                           username=account.username, password=account.password,
                           supported_formats=[AudioFormat(sample_rate=16000, frame_ms=20)])
    # Bind the independent phone to another loopback IP, outside the providers'
    # trusted source address. Signaling and all call state use the real client.
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0),
    )
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    platform = None
    try:
        result = await client.invite(target="External", remote_host="127.0.0.1",
                                     remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await client.wait_for_final(timeout=3)
        if preference == "removed":
            assert client.last_sip_status_code == 503
            assert not any(phone.invites for phone in lab.phones)
            return
        assert result == "in_call"
        assert not lab.phones[0].invites and len(lab.phones[1].invites) == 1
        session = lab.calls.get_session(client.dialog_ids.call_id)
        assert session.metadata["outbound_trunk_id"] == "work"
        assert event_fields(lab.calls, session.call_id, "in_call")["outbound_trunk_id"] == "work"
        platform = None
        if rename:
            from datetime import timedelta
            import logging
            from homeassistant.helpers import entity_registry as er
            from homeassistant.helpers.entity_platform import EntityPlatform
            from custom_components.voip_stack.sensor import PhoneEndpointCallStateSensor

            entity = PhoneEndpointCallStateSensor(lab.hass, lab.runtime.endpoints.require("source"), lab.runtime.endpoints)
            platform = EntityPlatform(hass=lab.hass, logger=logging.getLogger(__name__), domain="sensor",
                platform_name="voip_stack", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None)
            platform.config_entry = lab.hass.config_entries.async_entries("voip_stack")[0]
            await platform.async_add_entities([entity])
            old_id = entity.entity_id
            renamed = asyncio.Event()
            unsubscribe_rename = lab.runtime.endpoints.subscribe(
                lambda event: renamed.set() if "sensor.source_renamed_during_call" in event.endpoint.entity_ids else None
            )
            try:
                er.async_get(lab.hass).async_update_entity(old_id, new_entity_id="sensor.source_renamed_during_call")
                await asyncio.wait_for(renamed.wait(), 3)
            finally:
                unsubscribe_rename()
            assert lab.runtime.endpoints.by_entity_id(old_id) is None
            assert lab.runtime.endpoints.by_entity_id(entity.entity_id).active_call_id == session.call_id
            assert lab.calls.get_session(session.call_id) is session
        dialog = client.dialog
        async with asyncio.timeout(3):
            for index in range(3):
                packet = rtp.build_packet(rtp.RtpPacket(dialog.send_format.payload_type, index, index * 320,
                    901, struct.pack("!320h", *([2000] * 320))))
                await lab.hass.loop.sock_sendto(audio, packet, (dialog.remote_rtp_host, dialog.remote_rtp_port))
            received, _ = await lab.phones[1].audio.get()
            assert set(struct.unpack("!320h", rtp.parse_packet(received).payload)) == {2000}
            peer_port = int(re.search(rb"m=audio (\d+)", lab.phones[1].invites[0].body)[1])
            response = rtp.build_packet(rtp.RtpPacket(lab.phones[1].payload_type, 0, 0, 902,
                                                      struct.pack("!320h", *([3000] * 320))))
            await lab.hass.loop.sock_sendto(lab.phones[1].rtp_socket, response, ("127.0.0.1", peer_port))
            returned = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
            assert set(struct.unpack("!320h", returned.payload)) == {3000}
        assert client.bye()
        await asyncio.wait_for(session.termination_started.wait(), 3)
        barrier = lab.calls.request_termination(session.call_id, session.termination_intent)
        if barrier is not None:
            await barrier
        assert not lab.calls.sessions
        assert event_fields(lab.calls, session.call_id, "ended")["outbound_trunk_id"] == "work"
        assert all(trunk.ready for trunk in sip_trunks(lab.hass).values())
        if rename:
            await client.close()
            client = SipCallClient(local_ip="127.0.0.2", local_name="Source", local_uri_user="source",
                local_sip_port=5060, local_rtp_port=audio.getsockname()[1],
                username=account.username, password=account.password,
                supported_formats=[AudioFormat(sample_rate=16000, frame_ms=20)])
            client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
                lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0),
            )
            client.local_sip_port = client.transport.get_extra_info("sockname")[1]
            result = await client.invite(target="External", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if result == "ringing":
                result = await client.wait_for_final(timeout=3)
            assert result == "in_call"
            second = lab.calls.get_session(client.dialog_ids.call_id)
            assert second is not session
            assert client.bye()
            await asyncio.wait_for(second.termination_started.wait(), 3)
            barrier = lab.calls.request_termination(second.call_id, second.termination_intent)
            if barrier is not None:
                await barrier
            assert not lab.calls.sessions
    finally:
        if platform is not None:
            await platform.async_reset()
        await client.close()
        audio.close()


@pytest.mark.parametrize('source', ['browser', 'automation'])
@pytest.mark.parametrize('missing', [True, False])
async def test_external_call_distinguishes_no_line_selection_from_unavailable_line(trunks,monkeypatch,source,missing,hass_ws_client):
    from unittest.mock import AsyncMock
    from homeassistant.core import ServiceCall
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from .document_media_test_inputs import document_context
    from .test_browser_logical_availability_ha import open_browser_ws, ws_request
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint,EndpointKind
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    lab=trunks
    if missing:
        lab.runtime.default_trunk_id=''
    else:
        await sip_trunk(lab.hass,'home').stop()
    expected='outgoing_trunk_not_selected' if missing else 'outgoing_trunk_unavailable'
    with pytest.raises(ServiceValidationError) as caught:
        if source=='automation':
            await dial(lab,Context(),destination='External')
        else:
            entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", "trunk-test-browser-call",
                config_entry=config_entry(lab.hass))
            phone=PhoneEndpoint(endpoint_id='browser',name='Browser',kind=EndpointKind.BROWSER,
                device_id='browser-device',availability='available',entity_ids=(entity.entity_id,))
            lab.runtime.endpoints.register(phone)
            lab.hass.states.async_set('sensor.voip_phonebook','ready',{'roster_json':dump_roster_json(lab.roster)})
            monkeypatch.setattr(browser_originate,'_resolve_target_device',AsyncMock(return_value=None))
            client = await open_browser_ws(lab, hass_ws_client)
            document_id = "trunk-selection-document"
            try:
                await ws_request(client, "voip_stack/subscribe_browser_terminal",
                    endpoint_id=phone.endpoint_id, document_id=document_id, connection_epoch=1)
                call = ServiceCall(lab.hass, "voip_stack", "call", {
                    "device_id": phone.device_id, "destination": "External", "media_client_id": document_id,
                }, context=document_context(lab.runtime, phone.endpoint_id, document_id))
                await browser_originate.async_originate_browser_call(call, endpoint_id=phone.endpoint_id, browser_endpoint=phone)
            finally:
                await client.close()
    assert caught.value.translation_key==expected
    assert not any(phone.invites for phone in lab.phones)
    assert not lab.calls.sessions


@pytest.mark.parametrize(("trunks", "with_sdp"), [(True, False), (True, True), ("video", True)],
    indirect=["trunks"], ids=["bare-183", "183-with-early-pcma", "183-with-optional-video"])
async def test_registered_sip_caller_receives_default_trunk_early_media(trunks, monkeypatch, with_sdp):
    from types import SimpleNamespace
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from .test_udp_outbound_flow_ha import PASSWORD, WirePhone, register_phone

    lab = trunks
    # This provider answers with PCMA from the ordinary automatic trunk offer.
    lab.runtime.trunk_configs["home"].pop("trunk_audio_codecs")
    with_video = bool(lab.runtime.transport_config.get(CONF_SIP_VIDEO))
    registrar = sip_registrar(lab.hass)
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("early-source", "Early source", PASSWORD)])
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:early-source", name="Early source",
        username="early-source", kind=EndpointKind.SIP_ACCOUNT, availability="available",
        capabilities=frozenset({"audio", "video", "dtmf"}) if with_video else frozenset({"audio", "dtmf"}),
        send_video=with_video))
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    transport, caller = await lab.hass.loop.create_datagram_endpoint(WirePhone, local_addr=("127.0.0.2", 0))
    caller.contact = caller
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    videos = []
    if with_video:
        for host in ("127.0.0.2", "127.0.0.1"):
            video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            video.bind((host, 0))
            video.setblocking(False)
            videos.append(video)
    provider = lab.phones[0]
    original = provider.datagram_received
    emitted = asyncio.Event()
    media_tasks = []
    ids = sip.SipDialogIds(call_id=sip.make_call_id("early-test"), local_tag=sip.make_tag())
    payload = b"\xaa" * 160

    async def send_early_pcm(port):
        for index in range(8):
            raw = rtp.build_packet(rtp.RtpPacket(8, index, index * 160, 0x12345678, payload))
            await lab.hass.loop.sock_sendto(provider.rtp_socket, raw, ("127.0.0.1", port))
            emitted.set()
            await asyncio.sleep(.02)

    def receive(raw, address):
        request = sip.parse_message(raw)
        if request.method != "INVITE":
            return original(raw, address)
        provider.requests.append(request)
        provider.invites.append(request)
        provider.last_request, provider.remote = request, address
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers.append(("To", request.header("To") + ";tag=bedroom"))
        body = b""
        if with_sdp:
            headers.extend((("Content-Type", "application/sdp"),
                ("Contact", f"<sip:provider@127.0.0.1:{provider.transport.get_extra_info('sockname')[1]}>")))
            body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Early announcement\r\n"
                "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                f"m=audio {provider.rtp_socket.getsockname()[1]} RTP/AVP 8\r\n"
                "a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()
            if with_video:
                body += (f"m=video {videos[1].getsockname()[1]} RTP/AVP 26\r\n"
                    "a=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n").encode()
        provider.transport.sendto(sip.build_response(183, "Session Progress", headers, body), address)
        provider.invited.set()
        if with_sdp:
            media_tasks.append(asyncio.create_task(send_early_pcm(int(re.search(rb"m=audio (\d+)", request.body)[1]))))

    monkeypatch.setattr(provider, "datagram_received", receive)
    try:
        await register_phone(SimpleNamespace(lab=lab, registrar=registrar, listener=listener, a=caller),
            username="early-source", outbound=False)
        target = str(sip.SipUri("External", *listener))
        local = str(sip.SipUri("early-source", *caller.address))
        offer = ("v=0\r\no=- 2 1 IN IP4 127.0.0.2\r\ns=Caller\r\n"
            "c=IN IP4 127.0.0.2\r\nt=0 0\r\n"
            f"m=audio {audio.getsockname()[1]} RTP/AVP 8\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        if with_video:
            offer += (f"m=video {videos[0].getsockname()[1]} RTP/AVP 26\r\n"
                "a=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n").encode()
        headers = sip.dialog_headers(request_uri=target, local_uri=local, remote_uri=target,
            contact_uri=local, dialog=ids, method="INVITE", content_type="application/sdp")
        await send_authenticated_invite(transport, listener, sip.build_request("INVITE", target, headers, offer),
                                        caller.receive, "early-source", PASSWORD)
        async with asyncio.timeout(2):
            while True:
                progress, _ = await caller.receive()
                if progress.header("Call-ID") == ids.call_id and progress.status_code != 100:
                    break
        assert len(provider.invites) == 1 and not lab.phones[1].invites
        assert any(fmt.encoding == "PCMA" and fmt.payload_type == 8
                   for fmt in sdp.offered_pcm_formats(provider.invites[0].body))
        session = lab.calls.get_session(ids.call_id)
        assert session.metadata["outbound_trunk_id"] == "home"
        assert not provider.answered.is_set() and not session.answer_committed
        if with_sdp:
            await asyncio.wait_for(emitted.wait(), 1)
            assert progress.status_code == 183 and progress.body, "Trunk early SDP was replaced by local ringback"
            packet = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), 1))
            assert packet.payload_type == 8 and packet.payload == payload
            if with_video:
                from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg

                assert int(re.search(rb"m=video (\d+)", provider.invites[0].body)[1]) > 0
                client = sip_calls.sip_client_for(lab.calls, provider.invites[0].header("Call-ID"))
                assert client.early_dialogs["bedroom"].video_format.encoding == "JPEG"
                relay = lab.calls.resource_for(ids.call_id, "relay")
                assert relay.connected and relay.video_relay is None
                for leg in session.legs.values():
                    owner = lab.calls.get_leg_media(session.call_id, leg.leg_id)
                    if owner is not None and owner.video is not None:
                        assert video_leg(owner.video).peer is None and owner.video.attachment is None
                assert not re.search(rb"m=video [1-9]\d*", progress.body)
        else:
            assert progress.status_code == 183 and not progress.body
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), .1)
    finally:
        barrier = lab.calls.request_termination(ids.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier
        for task in media_tasks:
            task.cancel()
        await asyncio.gather(*media_tasks, return_exceptions=True)
        transport.close()
        audio.close()
        for video in videos:
            video.close()
        assert not lab.calls.sessions
        assert all(client.ready and not client._outbound_dialogs for client in sip_trunks(lab.hass).values())


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("mode", ["cancel", "final", "bodyless", "changed", "late-reliable", "late-queued-final", "forward", "forward-bare", "forward-group", "forward-late", "forward-cancel", "forward-resume", "forward-denied", "forward-stage-failure", "forward-queue", "forward-browser", "guard-stale"])
async def test_registered_trunk_early_media_primes_nat_and_retains_one_relay(trunks, monkeypatch, mode, hass_admin_user):
    """A provider behind symmetric RTP withholds its announcement until HA sends."""
    from dataclasses import replace
    from types import SimpleNamespace
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from .test_udp_outbound_flow_ha import PASSWORD, WirePhone, register_phone

    lab = trunks
    lab.runtime.trunk_configs["home"].pop("trunk_audio_codecs")
    registrar = sip_registrar(lab.hass)
    registrar.enabled = True
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("early-nat", "Early NAT", PASSWORD)])
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:early-nat", name="Early NAT",
        username="early-nat", kind=EndpointKind.SIP_ACCOUNT, availability="available"))
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    transport, caller = await lab.hass.loop.create_datagram_endpoint(WirePhone, local_addr=("127.0.0.2", 0))
    caller.contact = caller
    caller_receive = caller.datagram_received

    def receive_caller(raw, address):
        request = sip.parse_message(raw)
        if request.method == "UPDATE":
            caller.respond(request, address)
        else:
            caller_receive(raw, address)

    monkeypatch.setattr(caller, "datagram_received", receive_caller)
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    changed_audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    changed_audio.bind(("127.0.0.1", 0))
    changed_audio.setblocking(False)
    provider = lab.phones[0]
    original = provider.datagram_received
    provider.auto_answer = False
    ids = sip.SipDialogIds(call_id=sip.make_call_id("early-nat"), local_tag=sip.make_tag())
    tone = b"\xaa" * 160
    next_tone = b"\x2a" * 160
    target = str(sip.SipUri("External", *listener))
    local = str(sip.SipUri("early-nat", *caller.address))
    current_request = None
    media_task = None
    browser_tasks = []
    nat_opened = asyncio.Event()
    final_ack = asyncio.Event()
    priming = []
    baseline_ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)

    def answer_sdp(port):
        return ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Provider\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP 8\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()

    def respond(status, *, body=b""):
        request = current_request
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", request.header("To") + ";tag=bedroom"),
            ("Contact", f"<sip:provider@127.0.0.1:{provider.transport.get_extra_info('sockname')[1]}>")]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        provider.transport.sendto(sip.build_response(status, {180: "Ringing", 183: "Session Progress", 200: "OK"}[status],
            headers, body), provider.remote)

    async def gated_announcement(port):
        # The independent provider deliberately does not send until a valid RTP
        # packet arrives on its negotiated socket. The caller sends no RTP yet.
        raw, _ = await provider.audio.get()
        prime = rtp.parse_packet(raw)
        assert prime.payload_type == 8 and prime.payload == b"\xd5" * 160
        priming.append(prime)
        nat_opened.set()
        await lab.hass.loop.sock_sendto(provider.rtp_socket,
            rtp.build_packet(rtp.RtpPacket(8, 10, 1600, 0x12345678, tone)), ("127.0.0.1", port))

    def receive(raw, address):
        nonlocal current_request, media_task
        request = sip.parse_message(raw)
        if request.method != "INVITE":
            if request.method == "ACK":
                final_ack.set()
            if mode == "forward-late" and request.method == "CANCEL":
                provider.requests.append(request)
                provider.respond(request, address, 200)
                respond(183, body=answer_sdp(changed_audio.getsockname()[1]))
                respond(200, body=answer_sdp(changed_audio.getsockname()[1]))
                return
            return original(raw, address)
        provider.requests.append(request)
        provider.invites.append(request)
        provider.last_request, provider.remote = request, address
        current_request = request
        if mode == "forward-resume" and len(provider.invites) > 1:
            respond(200, body=answer_sdp(provider.rtp_socket.getsockname()[1]))
            provider.invited.set()
            return
        if mode == "forward-bare":
            respond(183)
            provider.invited.set()
            return
        if mode.startswith("late-"):
            respond(180)
        else:
            respond(183, body=answer_sdp(provider.rtp_socket.getsockname()[1]))
        port = int(re.search(rb"m=audio (\d+)", request.body)[1])
        media_task = asyncio.create_task(gated_announcement(port))
        provider.invited.set()

    monkeypatch.setattr(provider, "datagram_received", receive)
    invite_headers = None
    cseq = 1

    def acknowledge_progress(response):
        nonlocal cseq
        cseq += 1
        remote_tag = sip.extract_tag(response.header("To"))
        request_uri = str(sip.parse_sip_uri(response.header("Contact"))) if response.header("Contact") else target
        prack = sip.dialog_headers(request_uri=request_uri, local_uri=local, remote_uri=target,
            contact_uri=local, dialog=replace(ids, remote_tag=remote_tag, cseq=cseq, branch="z9hG4bK-prack-" + str(cseq)),
            method="PRACK")
        prack.append(("RAck", f"{response.header('RSeq')} {ids.cseq} INVITE"))
        transport.sendto(sip.build_request("PRACK", request_uri, prack), listener)

    async def source_response(status, *, acknowledge=True):
        async with asyncio.timeout(3):
            while True:
                response, _ = await caller.receive()
                if response.header("Call-ID") != ids.call_id or not response.header("CSeq").endswith("INVITE"):
                    continue
                if response.header("RSeq") and acknowledge:
                    acknowledge_progress(response)
                if response.status_code == status:
                    return response

    try:
        await register_phone(SimpleNamespace(lab=lab, registrar=registrar, listener=listener, a=caller),
            username="early-nat", outbound=False)
        if mode.startswith("forward"):
            from custom_components.voip_stack.ha.composition.routing import call_forwarder
            from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers

            replacement = lab.phones[1]
            previous_receive = replacement.datagram_received
            def replacement_options(raw, address):
                request = sip.parse_message(raw)
                if request.method == "OPTIONS":
                    replacement.respond(request, address, 200, answer_sdp(0))
                else:
                    previous_receive(raw, address)

            monkeypatch.setattr(replacement, "datagram_received", replacement_options)
            await register_shared_phone(lab, 1, network=True)
            binding, = registrar.registered_contacts("bedroom1")
            assert binding.capabilities["sip_audio_rx_formats"] == ["PCMA/8000/1/20"]
            projected = roster_from_peers(lab.hass, [], registrar.registered_roster_entries())
            updated = {row.reference.endpoint_id: row for row in projected
                       if row.reference.endpoint_id in {"sip:early-nat", "bedroom1"}}
            assert set(updated) == {"sip:early-nat", "bedroom1"}
            lab.roster[:] = [row for row in lab.roster if row.reference.endpoint_id not in updated] + list(updated.values())
            monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: lab.roster)
        offer = ("v=0\r\no=- 2 1 IN IP4 127.0.0.2\r\ns=Caller\r\n"
            "c=IN IP4 127.0.0.2\r\nt=0 0\r\n"
            f"m=audio {audio.getsockname()[1]} RTP/AVP 8\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        invite_headers = sip.dialog_headers(request_uri=target, local_uri=local, remote_uri=target,
            contact_uri=local, dialog=ids, method="INVITE", content_type="application/sdp")
        signed = await send_authenticated_invite(transport, listener, sip.build_request("INVITE", target, invite_headers, offer),
                                                 caller.receive, "early-nat", PASSWORD)
        invite_headers = signed.headers
        ids = replace(ids, cseq=sip.parse_cseq(signed.header("CSeq")).number, branch=sip.parse_via(signed.header("Via")).branch)
        cseq = ids.cseq
        if mode.startswith("late-"):
            first = await source_response(180, acknowledge=mode != "late-queued-final")
            assert not first.body
            respond(183, body=answer_sdp(provider.rtp_socket.getsockname()[1]))
            if mode == "late-queued-final":
                await asyncio.wait_for(nat_opened.wait(), 2)
                session = lab.calls.get_session(ids.call_id)
                assert not session.answer_committed
                respond(200, body=answer_sdp(provider.rtp_socket.getsockname()[1]))
                await asyncio.wait_for(final_ack.wait(), 2)
                # Do not deliver a final answer ahead of the queued reliable
                # SDP answer. The outstanding 180 has deliberately no PRACK.
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(.05):
                        while True:
                            queued, _ = await caller.receive()
                            assert not (queued.status_code == 200 and queued.header("CSeq") == f"{ids.cseq} INVITE")
                acknowledge_progress(first)
        early = await source_response(183)
        packet = None
        if mode == "forward-bare":
            assert not early.body
        else:
            if mode.startswith("late-"):
                assert int(early.header("RSeq")) == int(first.header("RSeq")) + 1
            assert early.body and early.header("RSeq")
            await asyncio.wait_for(nat_opened.wait(), 2)
            await media_task
            packet = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), 2))
            assert packet.payload_type == 8 and packet.payload == tone
            assert struct.unpack("<160h", __import__("audioop").alaw2lin(packet.payload, 2)) == (32256,) * 160
        session = lab.calls.get_session(ids.call_id)
        client = sip_calls.sip_client_for(lab.calls, current_request.header("Call-ID"))
        relay = lab.calls.resource_for(ids.call_id, "relay")
        assert (relay is not None) == (mode != "forward-bare")
        if mode != "late-queued-final":
            assert client.dialog is None and not session.answer_committed
        assert len(provider.invites) == 1 and not lab.phones[1].invites
        ports = (relay.left_port, relay.right_port) if relay is not None else None
        source_media = relay.left_media if relay is not None else None
        source_identity = (source_media.sender, source_media.encoder, source_media.receiver,
            source_media.stream.lease, source_media.stream.rtp_socket.fileno(),
            source_media.stream.rtcp_socket.fileno()) if source_media is not None else None
        generation = session.generation
        if mode == "guard-stale":
            from custom_components.voip_stack.ha.media.connection_negotiation import retained_signaling_guard
            from custom_components.voip_stack.pbx.call.phases import LegPhase

            # Capture the actual 183 candidate and permanent leg admitted by
            # the native SIP path. Each race invalidates the captured guard;
            # none may change the existing relay, contract or transport.
            leg = sip_calls.client_leg_for(lab.calls, client)
            candidate = client.early_dialogs["bedroom"]
            validate = retained_signaling_guard(lab.hass, leg.leg_id,
                client=client, provisional_candidate=candidate)
            validate()
            with pytest.raises(RuntimeError, match="closing or changed"):
                retained_signaling_guard(lab.hass, leg.leg_id, client=client)
            changes = (
                lambda edit: edit.setitem(client.early_dialogs, candidate.remote_tag, replace(candidate)),
                lambda edit: edit.delitem(client.early_dialogs, candidate.remote_tag),
                lambda edit: edit.setattr(client, "dialog", candidate),
                lambda edit: edit.setitem(session.legs, leg.leg_id, replace(leg)),
                lambda edit: edit.setattr(leg, "dialog", None),
                lambda edit: edit.setattr(leg, "phase", LegPhase.CLOSING),
                lambda edit: edit.setattr(client, "_closing", True),
                lambda edit: edit.setattr(client, "_dialog_termination_task", object()),
            )
            for change in changes:
                with monkeypatch.context() as race:
                    change(race)
                    with pytest.raises(RuntimeError, match="closing or changed"):
                        validate()
                validate()
                assert lab.calls.resource_for(ids.call_id, "relay") is relay
                assert source_identity == (source_media.sender, source_media.encoder, source_media.receiver,
                    source_media.stream.lease, source_media.stream.rtp_socket.fileno(),
                    source_media.stream.rtcp_socket.fileno())
        if mode == "cancel":
            cancel = [(name, value if name != "CSeq" else f"{ids.cseq} CANCEL") for name, value in invite_headers
                if name in {"Via", "From", "To", "Call-ID", "CSeq", "Max-Forwards"}]
            transport.sendto(sip.build_request("CANCEL", target, cancel), listener)
            cancelled = await source_response(487)
            ack_headers = [(name, value if name != "CSeq" else f"{ids.cseq} ACK") for name, value in cancel]
            ack_headers = [(name, cancelled.header("To") if name == "To" else value) for name, value in ack_headers]
            transport.sendto(sip.build_request("ACK", target, ack_headers), listener)
            await asyncio.wait_for(session.terminated.wait(), 3)
            assert any(request.method == "CANCEL" for request in provider.requests)
            assert any(request.method == "ACK" for request in provider.requests)
        elif mode.startswith("forward"):
            replacement = lab.phones[1]
            replacement_receive = replacement.datagram_received

            def replacement_answer(request, address, status=200):
                headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
                headers.extend((("To", request.header("To") + ";tag=replacement"),
                    ("Contact", f"<sip:bedroom1@127.0.0.1:{replacement.transport.get_extra_info('sockname')[1]}>")))
                body = answer_sdp(replacement.rtp_socket.getsockname()[1]) if status == 200 else b""
                if body:
                    headers.append(("Content-Type", "application/sdp"))
                replacement.transport.sendto(sip.build_response(status, "OK" if status == 200 else "Busy Here", headers, body), address)

            def receive_replacement(raw, address):
                request = sip.parse_message(raw)
                if mode == "forward-cancel" and request.method == "CANCEL":
                    replacement.requests.append(request)
                    replacement.respond(request, address, 200)
                    replacement_answer(replacement.last_request, address)
                    return
                if request.method != "INVITE":
                    return replacement_receive(raw, address)
                replacement.requests.append(request)
                replacement.invites.append(request)
                replacement.last_request, replacement.remote = request, address
                replacement.invited.set()
                if mode == "forward-cancel":
                    replacement.respond(request, address, 180)
                else:
                    replacement_answer(request, address, 486 if mode == "forward-resume" else 200)

            monkeypatch.setattr(replacement, "datagram_received", receive_replacement)
            destination = "bedroom1"
            if mode == "forward-queue":
                from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
                from custom_components.voip_stack.apps.queue.coordinator import QueueDefinition
                from custom_components.voip_stack.apps.queue.policy import QueuePolicy
                from custom_components.voip_stack.ha.configuration.queue_config import initial_queue_policy
                from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
                from homeassistant.config_entries import ConfigSubentry
                entry = lab.hass.config_entries.async_entries("voip_stack")[0]
                queue_id = "fd8aba0b247840e898892f90ff83be4b"
                manager = QueueManager(lab.hass, entry)
                policy = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5, "no_agent_wait": 5}))
                manager.definitions[queue_id] = QueueDefinition(queue_id, "Media queue", ("bedroom1",), "405")
                manager.policies[queue_id] = policy
                manager.agent_states[queue_id] = {"bedroom1": "paused"}
                lab.runtime.queues = manager
                lab.runtime.endpoints.update("bedroom1", queues=("Media queue",))
                data = normalize_group_data({"kind": "queue", "name": "Media queue", "extension": "405",
                    "origin": "manual", "policy": {"max_wait": 5, "no_agent_wait": 5}}, identity=queue_id)
                lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="group",
                    title="Media queue", unique_id="group:" + queue_id, data=data))
                lab.roster.extend(manager.roster_entries())
                destination = "Media queue"
            if mode == "forward-browser":
                from .native_document_test_inputs import register_documents
                endpoint = PhoneEndpoint(endpoint_id="early-browser", name="Early browser", username="early_browser",
                    device_id="early-browser-device",
                    kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"}))
                browser_context = await register_documents(lab, (endpoint,), hass_admin_user,
                    ("early-browser-owner",))
                destination = endpoint.name
            if mode == "forward-group":
                from custom_components.voip_stack.ha.configuration.group_config import materialize_ring_step
                lab.roster.append(RosterEntry("Replacement group", ha_bridge=True,
                    metadata={"group_type": "ring", "members": ["bedroom1"],
                              "ring_policy": materialize_ring_step({})}))
                destination = "Replacement group"
            if mode == "forward-stage-failure":
                from custom_components.voip_stack.pbx.call.activity import CallActivityKind
                original_snapshot = lab.calls._prepare_state
                previous_link = lab.calls.bridge_link_for(ids.call_id)
                previous_leg = sip_calls.client_leg_for(lab.calls, client)
                previous_audio = lab.calls.get_leg_media(ids.call_id, previous_leg.leg_id).audio
                previous_state = session.owner, session.state, session.route_kind, session.control
                previous_claim = session.artifacts.forward_claim
                previous_activities = session.call_activities
                previous_route = session.event_context.route_history, session.event_context.route_hops
                previous_dial = session.artifacts.dial_attempt
                previous_decision = session.artifacts.pending_route.future
                previous_transport = (previous_audio.stream.rtp_transport, previous_audio.stream.rtcp_transport,
                    previous_audio.stream.rtp_socket.fileno(), previous_audio.stream.rtcp_socket.fileno(),
                    previous_audio.sender, previous_audio.encoder)
                previous_ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
                failed = []
                def fail_retirement(changed):
                    snapshot = original_snapshot(changed)
                    if (changed is session and not failed and any(activity.kind is CallActivityKind.FORWARDING
                            and activity.destination == destination for activity in changed.call_activities)):
                        failed.append(snapshot)
                        raise RuntimeError("injected retirement failure")
                    return snapshot
                monkeypatch.setattr(lab.calls, "_prepare_state", fail_retirement)
                with pytest.raises(RuntimeError, match="injected retirement failure"):
                    await lab.hass.services.async_call("voip_stack", "forward", {
                        "device_id": "sip:early-nat", "call_id": ids.call_id,
                        "destination": destination, "on_failure": "resume",
                    }, blocking=True)
                assert failed and session.live
                assert (session.owner, session.state, session.route_kind, session.control) == previous_state
                assert session.artifacts.forward_claim is previous_claim
                assert session.call_activities == previous_activities
                assert (session.event_context.route_history, session.event_context.route_hops) == previous_route
                assert session.artifacts.dial_attempt is previous_dial and previous_dial.accepting
                assert session.artifacts.pending_route.future is previous_decision and not previous_decision.done()
                assert lab.calls.bridge_link_for(ids.call_id) == previous_link
                assert sip_calls.client_leg_for(lab.calls, client) is previous_leg
                assert lab.calls.get_leg_media(ids.call_id, previous_leg.leg_id).audio is previous_audio
                assert client.audio_media is previous_audio and not previous_audio.closed
                assert previous_transport == (previous_audio.stream.rtp_transport, previous_audio.stream.rtcp_transport,
                    previous_audio.stream.rtp_socket.fileno(), previous_audio.stream.rtcp_socket.fileno(),
                    previous_audio.sender, previous_audio.encoder)
                assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == previous_ports
                assert lab.calls.resource_for(ids.call_id, "relay") is relay
                assert lab.calls.resource_for(ids.call_id, "preanswered") is None
                assert not any(request.method == "CANCEL" for request in provider.requests)
                await lab.hass.loop.sock_sendto(provider.rtp_socket,
                    rtp.build_packet(rtp.RtpPacket(8, 12, 1920, 0x12345678, next_tone)), ("127.0.0.1", relay.right_port))
                after = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), 2))
                assert after.payload == next_tone and after.ssrc == packet.ssrc
                return
            if mode == "forward-denied":
                from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
                lab.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["sip:early-nat"]
                with pytest.raises(ServiceValidationError):
                    await lab.hass.services.async_call("voip_stack", "forward", {
                        "device_id": "sip:early-nat", "call_id": ids.call_id,
                        "destination": "External", "on_failure": "terminate",
                    }, blocking=True)
                assert session.live and session.generation == generation
                assert lab.calls.resource_for(ids.call_id, "relay") is relay
                assert not any(request.method == "CANCEL" for request in provider.requests)
                await lab.hass.loop.sock_sendto(provider.rtp_socket,
                    rtp.build_packet(rtp.RtpPacket(8, 12, 1920, 0x12345678, next_tone)), ("127.0.0.1", relay.right_port))
                after = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), 2))
                assert after.payload == next_tone and after.ssrc == packet.ssrc
                return
            await lab.hass.services.async_call("voip_stack", "forward", {
                "device_id": "sip:early-nat", "call_id": ids.call_id,
                "destination": destination, "on_failure": "resume" if mode == "forward-resume" else "terminate",
            }, blocking=True)
            if mode == "forward-browser":
                ports_before_answer = lab.runtime.rtp_port_pool.snapshot().used_ports
                from aiohttp import WSMsgType
                from custom_components.voip_stack.core.media import audio_ws
                from custom_components.voip_stack.core.audio_format import parse_audio_format_token
                from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
                from .native_document_test_inputs import answer_call
                async with asyncio.timeout(2):
                    while lab.runtime.browser_phone_states.get(endpoint.endpoint_id, {}).get("state") != "ringing":
                        await asyncio.sleep(0)
                document = await answer_call(lab, session, endpoint, "early-browser-owner",
                    browser_context, browser_tasks)
                final = await source_response(200)
                assert final.body == early.body
                transport.sendto(sip.build_request("ACK", target, sip.dialog_headers(
                    request_uri=target, local_uri=local, remote_uri=target, contact_uri=local,
                    dialog=replace(ids, remote_tag=sip.extract_tag(final.header("To"))), method="ACK")), listener)
                active, browser = document.media, document.socket
                assert active.frame_audio is document_audio_port(find_document_participant(session, endpoint.endpoint_id))
                assert lab.runtime.rtp_port_pool.snapshot().used_ports <= ports_before_answer
                assert active.frame_audio.document.owner is document.owner
                assert active.frame_audio.document.current and not document.worker.done()
                assert source_media.local_port == ports[0] and source_media.sender.ssrc == packet.ssrc
                connected = lab.calls.resource_for(ids.call_id, "relay")
                assert isinstance(connected, PcmDuplexConnection) and connected.connected
                assert connected.left_media is source_media and connected.right_media is active.frame_audio
                assert relay._stop_requested and not source_media.closed
                assert source_identity == (source_media.sender, source_media.encoder, source_media.receiver,
                    source_media.stream.lease, source_media.stream.rtp_socket.fileno(),
                    source_media.stream.rtcp_socket.fileno())
                assert session.generation == generation and session.owner == 'browser_phone' and not replacement.invites
                assert find_document_participant(session, endpoint.endpoint_id).driver.current()
                capture = parse_audio_format_token(browser.contracts[-1]["tx_format"])
                speaker = parse_audio_format_token(browser.contracts[-1]["rx_format"])
                assert (capture.sample_rate, capture.channels, capture.frame_ms) == (48000, 1, 10)
                assert (speaker.sample_rate, speaker.channels, speaker.frame_ms) == (48000, 1, 20)
                frame = struct.pack(f"<{capture.nominal_frame_samples}h", *([4096] * capture.nominal_frame_samples))
                async def capture_document():
                    while True:
                        browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                            data=audio_ws.encode_audio_frame(frame)))
                        await asyncio.sleep(capture.frame_ms / 1000)
                capture_task = asyncio.create_task(capture_document())
                try:
                    async with asyncio.timeout(2):
                        while True:
                            after = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 2048))
                            pcm = struct.unpack("<160h", __import__("audioop").alaw2lin(after.payload, 2))
                            if set(pcm) == {4224}:
                                break
                finally:
                    capture_task.cancel()
                    await asyncio.gather(capture_task, return_exceptions=True)
                assert after.ssrc == packet.ssrc
                # Both directions still use the caller's original SDP contract.
                while not browser.frames.empty():
                    browser.frames.get_nowait()
                async def capture_sip():
                    offset = 0
                    while True:
                        await lab.hass.loop.sock_sendto(audio,
                            rtp.build_packet(rtp.RtpPacket(8, 30 + offset,
                                4800 + offset * source_media.contract.recv_format.rtp_timestamp_step,
                                0xABCDEF99, tone)), ("127.0.0.1", ports[0]))
                        offset += 1
                        await asyncio.sleep(.02)
                capture_task = asyncio.create_task(capture_sip())
                try:
                    async with asyncio.timeout(2):
                        while True:
                            received = audio_ws.decode_audio_frame(await browser.frames.get())
                            assert len(received) == speaker.nominal_frame_bytes
                            samples = struct.unpack(f"<{speaker.nominal_frame_samples}h", received)
                            # The first half includes the 8-to-48 kHz filter
                            # startup; the PCMA plateau retains its 1% bound.
                            if max(abs(value - 32256) for value in samples[len(samples) // 2:]) <= 32256 * .01:
                                break
                finally:
                    capture_task.cancel()
                    await asyncio.gather(capture_task, return_exceptions=True)
            elif mode == "forward-queue":
                final = await source_response(200)
                assert final.body == early.body
                transport.sendto(sip.build_request("ACK", target, sip.dialog_headers(
                    request_uri=target, local_uri=local, remote_uri=target, contact_uri=local,
                    dialog=replace(ids, remote_tag=sip.extract_tag(final.header("To"))), method="ACK")), listener)
                media = lab.calls.resource_for(ids.call_id, "relay")
                assert session.owner == "queue" and media is not relay
                assert media.local_rtp_port == ports[0] and media.rtp_source.ssrc == packet.ssrc
                assert sum(resource.name == f"relay:{ids.call_id}" for resource in session.resources) == 1
                assert not replacement.invites
                async def application_tone():
                    for _ in range(5):
                        yield struct.pack("<160h", *([4096] * 160))
                await media.play_pcm_stream(application_tone(), source_format=media.invite.send_format.audio_format)
                async with asyncio.timeout(2):
                    while True:
                        after = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 2048))
                        pcm = struct.unpack("<160h", __import__("audioop").alaw2lin(after.payload, 2))
                        if set(pcm) == {4224}:
                            break
                assert after.ssrc == packet.ssrc and set(pcm) == {4224}
            elif mode == "forward-cancel":
                await asyncio.wait_for(replacement.invited.wait(), 2)
                cancel = [(name, value if name != "CSeq" else f"{ids.cseq} CANCEL") for name, value in invite_headers
                    if name in {"Via", "From", "To", "Call-ID", "CSeq", "Max-Forwards"}]
                transport.sendto(sip.build_request("CANCEL", target, cancel), listener)
                cancelled = await source_response(487)
                ack = [(name, cancelled.header("To") if name == "To" else f"{ids.cseq} ACK" if name == "CSeq" else value)
                       for name, value in cancel]
                transport.sendto(sip.build_request("ACK", target, ack), listener)
                await asyncio.wait_for(session.terminated.wait(), 3)
                assert not session.answer_committed
                assert any(request.method == "CANCEL" for request in replacement.requests)
                assert any(request.method == "ACK" for request in replacement.requests)
                assert any(request.method == "BYE" for request in replacement.requests)
            else:
                final = await source_response(200)
                if mode != "forward-bare":
                    assert final.body == early.body
                transport.sendto(sip.build_request("ACK", target, sip.dialog_headers(
                    request_uri=target, local_uri=local, remote_uri=target, contact_uri=local,
                    dialog=replace(ids, remote_tag=sip.extract_tag(final.header("To"))), method="ACK")), listener)
                assert session.generation == generation and session.answer_committed
                active_relay = lab.calls.resource_for(ids.call_id, "relay")
                if relay is not None:
                    assert active_relay.left_media is source_media and active_relay.left_port == ports[0]
                    assert source_identity == (source_media.sender, source_media.encoder, source_media.receiver,
                        source_media.stream.lease, source_media.stream.rtp_socket.fileno(),
                        source_media.stream.rtcp_socket.fileno())
                    if active_relay is not relay:
                        assert relay._stop_requested
                        assert active_relay.right_media is not relay.right_media
                relay = active_relay
                assert sum(resource.name == f"relay:{ids.call_id}" for resource in session.resources) == 1
                source_socket = provider.rtp_socket if mode == "forward-resume" else replacement.rtp_socket
                assert relay.right.port == source_socket.getsockname()[1]
                # A changed source completes the receiver's two-packet probation.
                step = relay.right.inbound_rtp_format.rtp_timestamp_step
                for offset in range(2):
                    await lab.hass.loop.sock_sendto(source_socket,
                        rtp.build_packet(rtp.RtpPacket(8, 21 + offset, 3360 + offset * step,
                            0xDEADBEEF, next_tone)), ("127.0.0.1", relay.right_port))
                after = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), 2))
                assert after.payload == next_tone
                assert struct.unpack("<160h", __import__("audioop").alaw2lin(after.payload, 2)) == (-32256,) * 160
                if packet is not None:
                    assert after.ssrc == packet.ssrc
                if mode == "forward-late":
                    await asyncio.wait_for(provider.bye.wait(), 2)
                    assert any(request.method == "ACK" for request in provider.requests)
                if mode == "forward-resume":
                    assert len(provider.invites) == 2
        else:
            final_port = changed_audio.getsockname()[1] if mode == "changed" else provider.rtp_socket.getsockname()[1]
            if mode != "late-queued-final":
                respond(200, body=b"" if mode == "bodyless" else answer_sdp(final_port))
            final = await source_response(200)
            assert final.body == early.body
            ack = sip.dialog_headers(request_uri=target, local_uri=local, remote_uri=target, contact_uri=local,
                dialog=replace(ids, remote_tag=sip.extract_tag(final.header("To"))), method="ACK")
            transport.sendto(sip.build_request("ACK", target, ack), listener)
            assert session.answer_committed and session.generation == generation
            assert lab.calls.resource_for(ids.call_id, "relay") is relay
            assert ports == (relay.left_port, relay.right_port)
            assert relay.right.port == final_port
            outbound = rtp.build_packet(rtp.RtpPacket(8, 1, 0, 0x55556666, tone))
            await lab.hass.loop.sock_sendto(audio, outbound, ("127.0.0.1", relay.left_port))
            if mode == "changed":
                forwarded = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(changed_audio, 2048), 2))
                source_socket = changed_audio
            else:
                forwarded = rtp.parse_packet((await asyncio.wait_for(provider.audio.get(), 2))[0])
                source_socket = provider.rtp_socket
            assert forwarded.payload == tone and forwarded.payload_type == 8
            assert forwarded.ssrc == priming[0].ssrc
            assert forwarded.sequence == rtp.next_sequence(priming[0].sequence)
            assert forwarded.timestamp == rtp.next_timestamp(priming[0].timestamp, 160)
            step = relay.right.inbound_rtp_format.rtp_timestamp_step
            for offset in range(2):
                await lab.hass.loop.sock_sendto(source_socket,
                    rtp.build_packet(rtp.RtpPacket(8, 20 + offset, 3200 + offset * step,
                        0xABCDEF12, next_tone)), ("127.0.0.1", relay.right_port))
            after = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 2048), 2))
            assert after.payload == next_tone and after.payload_type == 8
            assert after.ssrc == packet.ssrc and after.sequence == rtp.next_sequence(packet.sequence)
            assert any(request.method == "ACK" for request in provider.requests)
            if mode == "guard-stale":
                # The lifetime generation is immutable. Revoke its captured
                # authority through real termination instead of assigning it.
                token = session.token
                with pytest.raises(RuntimeError, match="closing or changed"):
                    validate()
                current = retained_signaling_guard(lab.hass, leg.leg_id, client=client)
                current()
                barrier = lab.calls.request_termination(ids.call_id,
                    legacy_intent_from(TerminationIntent, "test_done"))
                if barrier is not None:
                    await barrier
                assert not session.owns(token)
                with pytest.raises(RuntimeError, match="closing or changed"):
                    current()
    finally:
        barrier = lab.calls.request_termination(ids.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier
        for task in browser_tasks:
            task.cancel()
        await asyncio.gather(*browser_tasks, return_exceptions=True)
        if media_task is not None:
            media_task.cancel()
            await asyncio.gather(media_task, return_exceptions=True)
        transport.close()
        audio.close()
        changed_audio.close()
        if mode == "forward-queue" and lab.runtime.queues is not None:
            await lab.runtime.queues.close()
        assert not lab.calls.sessions
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == baseline_ports
        assert all(client.ready and not client._outbound_dialogs for client in sip_trunks(lab.hass).values())


@pytest.mark.parametrize("encoding,rate,channels,pt", [("PCMA", 8000, 1, 8), ("G722", 8000, 1, 9), ("OPUS", 48000, 2, 111)])
async def test_early_media_prime_uses_negotiated_codec_and_owned_rtp_clock(encoding, rate, channels, pt):
    from dataclasses import replace
    from custom_components.voip_stack.core.sdp import RtpPcmFormat
    from custom_components.voip_stack.drivers.sip.sip_client import RtpPayloadDecoder
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer
    from .permanent_media_support import make_memory_relay, close_relay

    fmt = RtpPcmFormat(pt, encoding, rate, channels, 20)
    left = RtpPeer("127.0.0.1", 30000, pt, fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt)
    right = RtpPeer("127.0.0.1", 30002, pt, fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt,
        sequence=100, timestamp=1000, ssrc=0x12345678)
    relay = make_memory_relay(left, right, left_port=30004, right_port=30006)
    sent = relay.right_media.stream.rtp_transport.sent
    decoder = RtpPayloadDecoder(fmt)
    try:
        assert relay.prime_silence("right")
        raw, address = sent.pop()
        packet = rtp.parse_packet(raw)
        assert address == (right.host, right.port)
        assert (packet.payload_type, packet.sequence, packet.timestamp, packet.ssrc) == (pt, 100, 1000, 0x12345678)
        decoded = decoder.decode(packet.payload)
        samples = struct.unpack("<" + "h" * (len(decoded) // 2), decoded)
        assert len(decoded) == fmt.audio_format.nominal_frame_bytes
        assert max(abs(value) for value in samples) <= 32
        sender = relay.right_media.sender
        assert sender.sequence == 101 and sender.timestamp == 1000 + fmt.rtp_timestamp_step
        relay.right_media.prepare_media_update(replace(relay.right_media.contract,
            local_audio_direction="recvonly")).commit()
        assert not relay.prime_silence("right") and not sent
        assert sender.sequence == 101 and sender.timestamp == 1000 + fmt.rtp_timestamp_step
    finally:
        decoder.close()
        await close_relay(relay)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("external_wins", [True, False])
async def test_mixed_group_reports_only_the_connected_outgoing_line(trunks, external_wins):
    """The losing branch can still be closing when HA receives the answer."""
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.core import callback

    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client
    from .test_queue_call_ha import wait_until

    lab = trunks
    bind_peer(lab)
    entry = config_entry(lab.hass)
    group = normalize_group_data({"kind": "ring", "name": "Team", "members": ["bedroom1", "External"],
                                  "fallback": "", "extension": "450"})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title="Team", unique_id="group:" + group["group_id"], data=group))
    lab.roster.extend(group_roster_entries(lab.hass, entry))
    lab.runtime.directory.replace(lab.roster)
    lab.phones[1].auto_answer = not external_wins
    lab.phones[0].auto_answer = external_wins
    events = []

    @callback
    def observe(event):
        if event.data.get("state") == "in_call":
            events.append(dict(event.data))

    caller = peer_client("UDP", caller="+12025550123")
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    remove = lab.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        result = await caller.invite(target="450", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=5)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=5)
        assert result == "in_call"
        call_id = caller.dialog_ids.call_id
        await wait_until(lambda: bool(events) and all(phone.invites for phone in lab.phones))
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        await lab.hass.async_block_till_done()
        expected = "home" if external_wins else None
        assert {event.get("outbound_trunk_id") for event in events} == {expected}
        assert event_fields(lab.calls, call_id, "ended").get("outbound_trunk_id") == expected
        assert {event.get("inbound_trunk_id") for event in events} == {"remote"}
    finally:
        remove()
        await caller.close()
