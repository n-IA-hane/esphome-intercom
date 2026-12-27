"""Registered independent phones dial queue keys through the real HA listener."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
from xml.etree import ElementTree

import pytest

from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
from custom_components.voip_stack.apps.queue.policy import QueuePolicy
from custom_components.voip_stack.ha.configuration.queue_config import initial_queue_policy
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.drivers.sip.sip_registration_policy import TRUNK_OPTIONS_FIELD
from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config

from .test_automation_originate_ha import lab as lab
from .test_trunk_calls_ha import trunks as trunks

pytestmark = pytest.mark.ha
NS = {"d": "urn:ietf:params:xml:ns:dialog-info"}


class Peer(asyncio.DatagramProtocol):
    def __init__(self, username):
        self.username = username
        self.messages = asyncio.Queue()
        self.invite_statuses = {}
        self.notifies = asyncio.Queue()
        self.byes = asyncio.Queue()
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    @property
    def address(self):
        return self.transport.get_extra_info("sockname")

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        if message.status_code and message.header("CSeq").endswith(" INVITE"):
            self.invite_statuses.setdefault(message.header("Call-ID"), []).append(message.status_code)
        if message.method in {"BYE", "NOTIFY", "OPTIONS"}:
            headers = [(key, message.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
            self.transport.sendto(sip.build_response(200, "OK", headers), address)
            if message.method == "NOTIFY":
                self.notifies.put_nowait(message)
            elif message.method == "BYE":
                self.byes.put_nowait(message)
        else:
            self.messages.put_nowait(message)

    def request(self, method, target, call_id, cseq=1, *, from_user=None, body=b"", extra=(), tag=""):
        host, port = self.address
        headers = [("Via", f"SIP/2.0/UDP {host}:{port};branch=z9hG4bK-{call_id}-{cseq};rport"),
            ("From", f"<sip:{from_user or self.username}@127.0.0.1>;tag={call_id}"),
            ("To", f"<sip:{target}@127.0.0.1>" + (f";tag={tag}" if tag else "")),
            ("Contact", f"<sip:{self.username}@{host}:{port}>"),
            ("Call-ID", call_id), ("CSeq", f"{cseq} {method}"), *extra]
        if body:
            headers.append(("Content-Type", "application/sdp"))
        return sip.build_request(method, f"sip:{target}@127.0.0.1", headers, body)

    async def response(self, call_id, *, method, final=True):
        async with asyncio.timeout(3):
            while True:
                message = await self.messages.get()
                if (message.header("Call-ID") == call_id and message.header("CSeq").endswith(" " + method)
                        and (not final or message.status_code >= 200)):
                    return message


@pytest.fixture
async def agents(trunks):
    lab = trunks
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    names = ("queue_agent_a", "queue_agent_b")
    registrar.update_accounts([SipAccount(name, name, "queue-fixture-only") for name in names])
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    peers = []
    try:
        for index, name in enumerate(names):
            endpoint_id = "sip:" + name
            lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=endpoint_id, name=name,
                username=name, kind=EndpointKind.SIP_ACCOUNT))
            transport, peer = await lab.hass.loop.create_datagram_endpoint(lambda: Peer(name), local_addr=(f"127.0.0.{index + 3}", 0))
            peers.append(peer)
            uri = f"sip:{listener[0]}:{listener[1]}"
            raw = peer.request("REGISTER", name, f"register-{name}", extra=(("Expires", "300"),))
            message = sip.parse_message(raw)
            raw = sip.build_request("REGISTER", uri, message.headers)
            transport.sendto(raw, listener)
            challenge = await peer.response(f"register-{name}", method="REGISTER")
            assert challenge.status_code == 401
            auth = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
                username=name, password="queue-fixture-only", method="REGISTER", uri=uri)
            authenticated = peer.request("REGISTER", name, f"register-{name}", cseq=2,
                extra=(("Expires", "300"), ("Authorization", auth)))
            authenticated = sip.parse_message(authenticated)
            transport.sendto(sip.build_request("REGISTER", uri, authenticated.headers), listener)
            assert (await peer.response(f"register-{name}", method="REGISTER")).status_code == 200
            assert registrar.registration_matches_source(name, *peer.address, "UDP")
            lab.roster.append(RosterEntry(name, sip_uri=f"sip:{name}@{peer.address[0]}:{peer.address[1]}",
                metadata={"endpoint_id": endpoint_id, "endpoint_kind": "sip_account", "registered": True}))
        manager = QueueManager(lab.hass, config_entry(lab.hass))
        lab.runtime.queues = manager
        manager.policies['support'] = QueuePolicy.from_data(initial_queue_policy())
        manager.reconcile([("sip:" + name, ["Support"]) for name in names])
        manager.agent_states["support"] = {"sip:" + name: "logged_out" for name in names}
        yield lab, manager, peers, listener
        await manager.close()
    finally:
        for peer in peers:
            peer.transport.close()


async def _dial_key(lab, peer, listener, target, call_id, *, from_user=None, retransmit=False, expected=200,
                    credentials=True, media_port=35000):
    body = (f"v=0\r\no=- 1 1 IN IP4 {peer.address[0]}\r\ns=Queue key\r\nc=IN IP4 {peer.address[0]}\r\n"
            f"t=0 0\r\nm=audio {media_port} RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()
    raw = peer.request("INVITE", target, call_id, from_user=from_user, body=body)
    peer.transport.sendto(raw, listener)
    response = await peer.response(call_id, method="INVITE")
    if credentials:
        from .support.sip_invite_auth import authenticated_invite_retry
        ack, raw = authenticated_invite_retry(sip.parse_message(raw), response, peer.username, "queue-fixture-only")
        peer.transport.sendto(ack, listener)
        peer.transport.sendto(raw, listener)
        if retransmit:
            peer.transport.sendto(raw, listener)
        response = await peer.response(call_id, method="INVITE")
    assert response.status_code == expected
    request = sip.parse_message(raw)
    seq = sip.parse_cseq(request.header("CSeq")).number
    headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID")]
    if expected == 200:
        headers = [(key, value.replace(";rport", "-ack;rport") if key == "Via" else value)
                   for key, value in headers]
    headers += [("To", response.header("To")), ("CSeq", f"{seq} ACK")]
    ack_uri = sip.name_addr_uri(response.header("Contact")) if expected == 200 else request.uri
    peer.transport.sendto(sip.build_request("ACK", ack_uri, headers), listener)
    if expected == 200:
        async with asyncio.timeout(3):
            while (await peer.byes.get()).header("Call-ID") != call_id:
                pass
    async with asyncio.timeout(3):
        while lab.calls.sessions:
            await asyncio.sleep(.001)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("subscribe_prefix", "dial_prefix"), [
    ("queue-", "queue-"), ("queue", "queue"), ("queue-", "queue"), ("queue", "queue-"),
], ids=["installed", "compact", "dial-removes-hyphen", "mixed-subscription"])
async def test_login_pause_keys_retransmit_once_and_notify_only_the_registered_operator(agents, subscribe_prefix, dial_prefix):
    lab, manager, peers, listener = agents
    a, b = peers
    for control in ("login", "pause"):
        identity = f"watch-{control}"
        a.transport.sendto(a.request("SUBSCRIBE", f"{subscribe_prefix}{control}+support", identity,
            extra=(("Event", "dialog"), ("Expires", "300"), ("Accept", "application/dialog-info+xml"))), listener)
        assert (await a.response(identity, method="SUBSCRIBE")).status_code == 200
        await asyncio.wait_for(a.notifies.get(), 3)
    await _dial_key(lab, a, listener, f"{dial_prefix}login+support", "login-a", retransmit=True)
    assert manager.agent_states["support"] == {"sip:queue_agent_a": "available", "sip:queue_agent_b": "logged_out"}
    login = ElementTree.fromstring((await asyncio.wait_for(a.notifies.get(), 3)).body)
    assert f"{subscribe_prefix}login" in login.attrib["entity"]
    assert not login.findall("d:dialog", NS)
    await _dial_key(lab, a, listener, f"{dial_prefix}pause+support", "pause-a", retransmit=True)
    assert manager.agent_states["support"] == {"sip:queue_agent_a": "paused", "sip:queue_agent_b": "logged_out"}
    pause = ElementTree.fromstring((await asyncio.wait_for(a.notifies.get(), 3)).body)
    assert f"{subscribe_prefix}pause" in pause.attrib["entity"]
    assert pause.find("d:dialog/d:state", NS).text == "confirmed"
    await _dial_key(lab, b, listener, f"{dial_prefix}login+support", "login-b", retransmit=True)
    assert manager.agent_states["support"] == {"sip:queue_agent_a": "paused", "sip:queue_agent_b": "available"}
    assert a.notifies.empty()
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_numeric_aliases_and_names_control_the_same_queue_membership(agents):
    from dataclasses import replace

    lab, manager, peers, listener = agents
    caller = peers[0]
    manager.definitions["support"] = replace(manager.definitions["support"], extension="1002")
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "queue_login_code": "*45", "queue_pause_code": "*46"})
    for step, (target, expected) in enumerate((("queuelogin+1002", "available"), ("*451002", "logged_out"),
                                               ("*451002", "available"), ("*461002", "paused"),
                                               ("queuepause+1002", "available"), ("*451002", "logged_out"))):
        await _dial_key(lab, caller, listener, target, f"alias-{step}", retransmit=True)
        assert manager.agent_states["support"]["sip:queue_agent_a"] == expected
        # A duplicate authenticated INVITE may replay the current response.
        statuses = caller.invite_statuses[f"alias-{step}"]
        assert list(dict.fromkeys(statuses)) == [401, 100, 200]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("prefix", ["queue-", "queue"])
async def test_queue_control_rejects_spoofed_registered_identity_wrong_source_and_trunk(agents, prefix):
    lab, manager, peers, listener = agents
    a, b = peers
    original = dict(manager.agent_states["support"])
    await _dial_key(lab, a, listener, f"{prefix}login+support", "cross-agent", from_user=b.username, expected=403)
    transport, intruder = await lab.hass.loop.create_datagram_endpoint(lambda: Peer(a.username), local_addr=("127.0.0.5", 0))
    try:
        await _dial_key(lab, intruder, listener, f"{prefix}pause+support", "unregistered-spoof", credentials=False, expected=401)
        cfg = normalized_trunk_config({"trunk_enabled": True, "trunk_register": False,
            "trunk_options_interval": TRUNK_OPTIONS_FIELD.default,
            "trunk_server": "127.0.0.5", "trunk_allowed_ips": ["127.0.0.5/32"]})
        trunk = SipTrunkClient(config=trunk_client_config(cfg), local_ip="127.0.0.1", local_sip_port=listener[1], trunk_id="spoof-test")
        lab.runtime.trunk_configs["spoof-test"] = cfg
        _integration_services(lab.hass).adopt("trunk:spoof-test", trunk, closer=trunk.stop)
        await _dial_key(lab, intruder, listener, f"{prefix}login+support", "trusted-trunk-spoof", credentials=False, expected=403)
        assert manager.agent_states["support"] == original
        assert not any(phone.invites for phone in lab.phones)
    finally:
        transport.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_agent_hears_the_committed_state_once_per_authenticated_key(agents, monkeypatch):
    from dataclasses import replace
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt
    from custom_components.voip_stack.core import rtp
    from .sip_peer_sockets import bind_media_pair

    lab, manager, peers, listener = agents
    heard = []

    class Voice:
        def async_set_message(self, value):
            self.message = value

        async def async_stream_result(self):
            heard.append((self.message, manager.agent_states["support"]["sip:queue_agent_a"]))
            yield b"\x80\x01" * 1600

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    manager.policies["support"] = replace(manager.policy("support"), announcement_tts="tts.test",
        announcements=tuple(QueuePrompt(key, key) for key in ("login", "pause", "resume", "logout")))
    for index, key in enumerate(("login", "pause", "pause", "login")):
        media, rtcp = bind_media_pair()
        with media, rtcp:
            await _dial_key(lab, peers[0], listener, f"queue-{key}+support", f"prompt-{index}",
                media_port=media.getsockname()[1], retransmit=True)
            async with asyncio.timeout(1):
                while True:
                    packet = rtp.parse_packet(await lab.hass.loop.sock_recv(media, 4096))
                    if packet.payload_type == 0 and packet.payload.count(b"\xdf") >= 140:
                        break
    assert heard == [("login", "available"), ("pause", "paused"), ("resume", "available"), ("logout", "logged_out")]
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("route", ["translated", "silent", "direct", "receive_only"])
async def test_late_return_media_preserves_the_start_of_a_queue_prompt(agents, monkeypatch, route):
    """The phone advertises one address but sends audio through another socket."""
    from dataclasses import replace
    import socket
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt
    from custom_components.voip_stack.core import rtp
    from .sip_peer_sockets import bind_media_pair

    lab, manager, peers, listener = agents
    peer = peers[0]
    request = peer.request

    def offer(*args, **kwargs):
        if kwargs.get("body") and route != "direct":
            kwargs["body"] = kwargs["body"].replace(b"c=IN IP4 127.0.0.3", b"c=IN IP4 127.0.0.5")
            if route == "receive_only":
                kwargs["body"] = kwargs["body"].replace(b"a=sendrecv", b"a=recvonly")
        return request(*args, **kwargs)

    class Voice:
        def async_set_message(self, _value):
            pass

        async def async_stream_result(self):
            yield b"\x80\x01" * 1600

    monkeypatch.setattr(peer, "request", offer)
    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    manager.policies["support"] = replace(manager.policy("support"), announcement_tts="tts.test",
        announcements=(QueuePrompt("login", "login"),))
    media, rtcp = bind_media_pair()
    with media, rtcp, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as actual:
        actual.bind((peer.address[0], 0))
        actual.setblocking(False)
        loop = asyncio.get_running_loop()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_dial_key(lab, peer, listener, "queuelogin+support", "late-media",
                                        media_port=media.getsockname()[1]))
            async with asyncio.timeout(2):
                first, destination = await loop.sock_recvfrom(media, 4096)
                if route == "translated":
                    await asyncio.sleep(.18)
                for seq in range(3 if route == "translated" else 0):
                    packet = rtp.RtpPacket(payload_type=0, sequence=seq, timestamp=160*seq,
                                           ssrc=12345, payload=b"\xff"*160, marker=False)
                    actual.sendto(rtp.build_packet(packet), destination)
                    await asyncio.sleep(.02)
        def voiced(data):
            return rtp.parse_packet(data).payload.count(b"\xdf") >= 140

        def frames(sock):
            result = []
            with pytest.raises(BlockingIOError):
                while True:
                    result.append(voiced(sock.recv(4096)))
            return result

        initial = [voiced(first), *frames(media)]
        if route == "translated":
            assert not any(initial)
            assert sum(frames(actual)) == 5
        else:
            assert sum(initial) == 5
            if route == "silent":
                assert 35 <= initial.index(True) <= 55
            else:
                assert initial.index(True) < 15


@pytest.fixture
async def isolated_audio(agents):
    # This fixture constructs its runtime without HA's normal setup entry.
    from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
    from custom_components.voip_stack.ha.composition.integration import _audio_failed
    runtime = agents[0].runtime
    engine = runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(runtime, legs))
    try:
        await engine.start()
        yield engine
    finally:
        await engine.close()
        runtime.media_streams.engine = None


@pytest.mark.usefixtures("isolated_audio")
@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_buffered_queue_voice_reaches_phone_while_ha_loop_is_busy(agents, monkeypatch):
    """The phone must hear queued speech even before HA gets its next tick."""
    from dataclasses import replace
    import select
    import threading
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt
    from custom_components.voip_stack.core import rtp
    from .sip_peer_sockets import bind_media_pair

    lab, manager, peers, listener = agents

    class Voice:
        def async_set_message(self, value):
            self.message = value

        async def async_stream_result(self):
            yield b"\x80\x01" * 8000

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    manager.policies["support"] = replace(manager.policy("support"), announcement_tts="tts.test",
        announcements=(QueuePrompt("login", "login"),))
    before = set(threading.enumerate())
    media, rtcp = bind_media_pair()
    with media, rtcp:
        dial = asyncio.create_task(_dial_key(lab, peers[0], listener, "queue-login+support",
            "busy-loop", media_port=media.getsockname()[1]))
        try:
            async with asyncio.timeout(3):
                while True:
                    first = rtp.parse_packet(await lab.hass.loop.sock_recv(media, 4096))
                    if first.payload.count(b"\xdf") >= 140:
                        break
            # Deliberately keep this coroutine on the stack. Awaiting a sleep
            # here would let an event-loop sender pass the regression test.
            previous = first
            for _ in range(4):
                assert select.select([media], [], [], .25)[0], "RTP stopped with the HA event loop"
                packet = rtp.parse_packet(media.recv(4096))
                assert packet.ssrc == first.ssrc
                assert packet.sequence == (previous.sequence + 1) % 65536
                assert packet.timestamp == (previous.timestamp + 160) % 2**32
                assert packet.payload.count(b"\xdf") >= 140
                previous = packet
        finally:
            await dial
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    assert not [t for t in set(threading.enumerate()) - before if t.name == "voip-prompt"]
