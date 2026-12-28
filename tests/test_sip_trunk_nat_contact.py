"""Public UDP registrar observations belong to one registration socket only."""

import asyncio
from dataclasses import replace
import socket
from types import SimpleNamespace

import pytest

from .voip_phase1_support import audio_format, sip, sip_client, sip_trunk, _load_intercom_module

trunk_signaling = _load_intercom_module("drivers.sip.trunk_signaling")
pytestmark = pytest.mark.asyncio

# Public address classification is real. Only in-memory datagrams cross this
# boundary: documentation ranges are non-global in Python's ipaddress module.
EDGE = ("93.184.216.34", 5060)
MAPPED = ("45.50.60.70", 41023)
LOCAL = "10.20.30.40"


class Provider:
    """Observe production transaction bytes and maintain the registrar's bindings."""

    def __init__(self, *, registrar=EDGE, mapping=MAPPED, line="alpha", port=33100, **options):
        self.address, self.mapping = registrar, mapping
        self.port = port
        self.requests = []
        self.bindings = {}
        self.closed = False
        self.challenge = 0
        self.rewrite = False
        self.before = None
        self.response = None
        config = sip_trunk.SipTrunkConfig(
            enabled=True, transport="udp", server=registrar[0], port=registrar[1], domain="example.invalid",
            username="line", auth_username="line", password="isolated-test-only", expires=300,
            options_interval=30, **options)
        self.client = sip_trunk.SipTrunkClient(config=config, local_ip=LOCAL,
            local_sip_port=5060, trunk_id=line)
        self.client.transport = self
        self.client._udp_local_port = port
        self.client._trusted_udp_hosts = frozenset({registrar[0]})
        self.client._ensure_receive_task()

    def get_extra_info(self, name):
        return SimpleNamespace(family=socket.AF_INET) if name == "socket" else (LOCAL, self.port)

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True

    def sendto(self, raw, address):
        assert address == self.address
        request = sip.parse_message(raw)
        self.requests.append(request)
        if request.is_response or request.method == "ACK":
            return
        if request.method in ("INVITE", "UPDATE", "BYE"):
            raw = sip.build_uas_response(request, 200, "OK", to_tag="answer",
                contact_uri=f"sip:remote@{self.address[0]}:{self.address[1]}",
                body=request.body if request.method == "INVITE" else b"")
            self.client.queue.put_nowait((raw, self.address))
            return
        assert request.method in ("REGISTER", "OPTIONS")
        if self.before:
            self.before(request)
        auth = self.challenge and not request.header("Proxy-Authorization" if self.challenge == 407 else "Authorization")
        status = self.challenge if auth else 200
        params = []
        if auth:
            params.append(("Proxy-Authenticate" if self.challenge == 407 else "WWW-Authenticate",
                'Digest realm="example.invalid", nonce="challenge", algorithm=SHA-256, qop="auth"'))
        elif request.method == "REGISTER":
            for value in request.header_values("Contact"):
                uri, attrs = sip._split_semicolon_params(value)
                expires = int(dict(attrs).get("expires", request.header("Expires")))
                parsed = sip.parse_sip_uri(uri)
                if self.rewrite and self.mapping:
                    parsed = replace(parsed, host=self.mapping[0], port=self.mapping[1])
                target = str(parsed)
                if expires:
                    self.bindings[target] = min(72, expires)
                else:
                    self.bindings.pop(target, None)
            params.extend(("Contact", f"<{key}>;expires={value}") for key, value in self.bindings.items())
        self.reply(request, status, params)

    def reply(self, request, status, params=(), *, source=None, mapping=None, alter=None):
        headers = [(key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
        observed = mapping or self.mapping
        if observed:
            host, port = observed
            headers[0] = ("Via", headers[0][1].replace(";rport", f";rport={port};received={host}"))
        headers.extend(params)
        if alter or self.response:
            (alter or self.response)(headers)
        raw = sip.build_response(status, {200: "OK", 401: "Unauthorized", 407: "Proxy Authentication Required"}[status], headers)
        self.client.queue.put_nowait((raw, source or self.address))


def contact_address(request):
    uri = sip.parse_sip_uri(request.header("Contact"))
    return uri.host, uri.port


@pytest.mark.parametrize("challenge", [401, 407])
async def test_digest_challenge_selects_the_public_contact_before_first_binding(challenge):
    provider = Provider()
    client = provider.client
    provider.challenge = challenge
    try:
        assert await client.register(timeout=.4) == "registered"
        initial, signed = provider.requests
        assert contact_address(initial) == (LOCAL, 5060)
        assert contact_address(signed) == MAPPED
        assert client.public_signaling_address == MAPPED
        assert set(provider.bindings) == {client.contact_uri}
        assert f";line={client.contact_line}" in client.contact_uri
        assert sip.parse_via(signed.header("Via")).port == provider.port
        assert signed.header("Proxy-Authorization" if challenge == 407 else "Authorization")
        assert client._flow_timer > 0
    finally:
        await client.stop()
    assert not provider.bindings and provider.closed
    assert contact_address(provider.requests[-1]) == MAPPED
    assert client.public_signaling_address is None


def released_contact(request):
    values = request.header_values("Contact")
    assert len(values) == 2
    old, active = values
    head, attrs = sip._split_semicolon_params(old)
    assert dict(attrs)["expires"] == "0"
    assert request.header("Expires") == "300" and "expires=0" not in active
    return str(sip.parse_sip_uri(head))


async def test_successful_registration_replaces_then_refreshes_only_the_same_line():
    import time

    provider = Provider()
    client = provider.client
    provider.bindings["sip:other@10.0.0.29:5600"] = 33
    original = client.contact_uri
    ready = []
    provider.before = lambda request: ready.append(client.ready)
    try:
        assert await client.register(timeout=.4) == "registered"
        initial, correction = provider.requests
        assert ready == [False, False]
        assert initial.header("Call-ID") == correction.header("Call-ID")
        assert sip.parse_cseq(correction.header("CSeq")).number == sip.parse_cseq(initial.header("CSeq")).number + 1
        assert sip.parse_via(correction.header("Via")).branch != sip.parse_via(initial.header("Via")).branch
        assert released_contact(correction) == original
        assert contact_address(correction) == MAPPED
        assert set(provider.bindings) == {"sip:other@10.0.0.29:5600", client.contact_uri}
        assert 70 < client.expires_at - time.time() <= 72
        assert await client.register(timeout=.4) == "registered"
        assert len(provider.requests) == 3 and len(provider.requests[-1].header_values("Contact")) == 1
        assert contact_address(provider.requests[-1]) == MAPPED
        old = client.contact_uri
        provider.mapping = (MAPPED[0], MAPPED[1] + 8)
        assert await client.register(timeout=.4) == "registered"
        assert len(provider.requests) == 5
        assert released_contact(provider.requests[-1]) == old
        assert client.public_signaling_address == provider.mapping
        assert old not in provider.bindings
        assert set(provider.bindings) == {"sip:other@10.0.0.29:5600", client.contact_uri}
    finally:
        await client.stop()
    assert provider.bindings == {"sip:other@10.0.0.29:5600": 33}


async def test_registrar_already_rewrote_binding_does_not_trigger_redundant_update():
    provider = Provider()
    provider.rewrite = True
    client = provider.client
    try:
        assert await client.register(timeout=.4) == "registered"
        assert len(provider.requests) == 1
        assert client.public_signaling_address == MAPPED
        assert set(provider.bindings) == {client.contact_uri}
        assert await client.register(timeout=.4) == "registered"
        assert len(provider.requests) == 2 and contact_address(provider.requests[-1]) == MAPPED
    finally:
        await client.stop()
    assert not provider.bindings


async def test_authenticated_correction_advances_digest_when_the_final_response_reports_a_new_port():
    provider = Provider()
    provider.challenge = 401
    client = provider.client

    def move_binding(request):
        if request.header("Authorization"):
            provider.mapping = (MAPPED[0], MAPPED[1] + 30)

    provider.before = move_binding
    try:
        assert await client.register(timeout=.4) == "registered"
        initial, signed, correction = provider.requests
        assert contact_address(initial) == (LOCAL, 5060) and contact_address(signed) == MAPPED
        assert "nc=00000001" in signed.header("Authorization")
        assert "nc=00000002" in correction.header("Authorization")
        assert released_contact(correction) == str(sip.parse_sip_uri(signed.header("Contact")))
        assert contact_address(correction) == client.public_signaling_address == provider.mapping
        assert set(provider.bindings) == {client.contact_uri}
    finally:
        await client.stop()
    assert not provider.bindings


async def test_incomplete_replacement_never_marks_a_double_binding_ready():
    provider = Provider()
    client = provider.client
    old = client.contact_uri

    def keep_obsolete_contact(headers):
        if old not in provider.bindings and provider.bindings:
            provider.bindings[old] = 60
            headers.append(("Contact", f"<{old}>;expires=60"))

    provider.response = keep_obsolete_contact
    try:
        assert await client.register(timeout=.4) == "protocol_error"
        assert not client.ready and not client.snapshot()["trunk_registered"]
        assert client.public_signaling_address is None
        assert len(provider.bindings) == 2
    finally:
        await client.stop()
    assert not provider.bindings


@pytest.mark.parametrize("registrar,mapping,mode", [
    (("127.0.0.1", 5060), MAPPED, "auto"),
    (("192.168.10.1", 5060), MAPPED, "auto"),
    (EDGE, MAPPED, "direct"),
    (EDGE, ("192.168.7.26", 51000), "auto"),
    (EDGE, ("127.0.0.1", 51000), "auto"),
    (EDGE, ("169.254.4.4", 51000), "auto"),
    (EDGE, ("100.64.1.1", 51000), "auto"),
    (EDGE, ("224.0.0.1", 51000), "auto"),
    (EDGE, ("::1", 51000), "auto"),
    (EDGE, ("not.an.ip", 51000), "auto"),
])
async def test_unusable_or_local_observation_never_replaces_the_listener(registrar, mapping, mode):
    provider = Provider(registrar=registrar, mapping=mapping, media_nat_mode=mode)
    client = provider.client
    original = client.contact_uri
    try:
        assert await client.register(timeout=.4) == "registered"
        assert len(provider.requests) == 1
        assert client.contact_uri == original
        assert client.public_signaling_address is None
    finally:
        await client.stop()


async def test_stale_branch_wrong_port_and_other_trusted_ip_cannot_redirect_registration():
    provider = Provider()
    client = provider.client
    provider.challenge = 401
    client._trusted_udp_hosts |= {"45.51.61.77"}
    def inject(request):
        forged = ("45.51.61.88", 60992)
        provider.reply(request, 200, source=(EDGE[0], 5099), mapping=forged)
        provider.reply(request, 200, source=("45.51.61.77", EDGE[1]), mapping=forged)
        provider.reply(request, 200, mapping=forged,
                       alter=lambda headers: headers.__setitem__(0, ("Via", headers[0][1].replace("branch=", "branch=bad-"))))
        provider.reply(request, 200, mapping=forged,
                       alter=lambda headers: headers.__setitem__(0, ("Via", headers[0][1].replace(LOCAL, "10.1.1.1"))))
        provider.reply(request, 200, mapping=forged,
                       alter=lambda headers: headers.__setitem__(0, ("Via", headers[0][1] + ";rport=34567")))
        provider.reply(request, 200, mapping=forged,
                       alter=lambda headers: headers.__setitem__(1, ("From", "<sip:line@example.invalid>;tag=foreign")))
    provider.before = inject
    try:
        assert await client.register(timeout=.4) == "registered"
        assert client.public_signaling_address == MAPPED
        assert len(provider.requests) == 2 and provider.requests[1].header("Authorization")
    finally:
        await client.stop()
    assert not provider.bindings


async def test_two_public_lines_do_not_replace_or_unregister_each_other():
    first = Provider(port=32220)
    second = Provider(line="beta", port=32221, mapping=(MAPPED[0], 43331))
    second.bindings = first.bindings
    try:
        assert await asyncio.gather(*(p.client.register(timeout=.4) for p in (first, second))) == ["registered"] * 2
        assert first.client.contact_line != second.client.contact_line
        assert set(first.bindings) == {first.client.contact_uri, second.client.contact_uri}
        await first.client.stop()
        assert set(second.bindings) == {second.client.contact_uri}
        assert second.client.public_signaling_address == second.mapping
        second.challenge = 401
        old = second.client.contact_uri
        second.mapping = (MAPPED[0], 44222)
        assert await second.client.register(timeout=.4) == "registered"
        assert released_contact(second.requests[-1]) == old
        assert set(second.bindings) == {second.client.contact_uri}
    finally:
        await asyncio.gather(first.client.stop(), second.client.stop())
    assert not second.bindings


async def test_contact_and_gruu_are_scoped_to_the_live_registration():
    provider = Provider()
    client = provider.client
    provider.challenge = 401
    def add_gruu(headers):
        for index, (name, value) in enumerate(headers):
            if name == "Contact":
                headers[index] = (name, value + f';+sip.instance="<{client._instance_id}>"'
                                  ';pub-gruu="sip:account@example.invalid;gr=real"')
    provider.response = add_gruu
    call = sip_client.SipCallClient(local_ip=LOCAL, local_sip_port=5060, local_rtp_port=41000,
                                   local_name="caller")
    try:
        assert await client.register(timeout=.4) == "registered"
        assert client.public_gruu == "sip:account@example.invalid;gr=real"
        assert trunk_signaling.reuse_registered_trunk_flow(client, call)
        assert call.local_contact_uri == client.public_gruu
        provider.response = None
        assert await client.register(timeout=.4) == "registered"
        assert not client.public_gruu
    finally:
        await call.close()
        await client.stop()
    assert not client.public_gruu


@pytest.mark.parametrize("fixed_port", [0, 5070])
async def test_inbound_and_outbound_dialog_use_registered_contact_but_keep_their_local_socket(fixed_port):
    provider = Provider(port=fixed_port or 33100, fixed_sip_port=fixed_port)
    client = provider.client
    call = sip_client.SipCallClient(local_ip=LOCAL, local_sip_port=5060, local_rtp_port=41000,
                                   local_name="caller")
    manager = SimpleNamespace(local_ip=LOCAL, port=5060, local_rtp_port=40100, supported_formats=[],
        supported_send_formats=[], supported_recv_formats=[], on_invite=None, on_terminated=None)
    client.attach_endpoint_manager(manager)
    try:
        assert await client.register(timeout=.4) == "registered"
        assert trunk_signaling.reuse_registered_trunk_flow(client, call)
        assert call.local_contact_uri == client.contact_uri
        assert call.local_sip_port == provider.port and client.signaling_ip == LOCAL
        def invite(cseq):
            return sip.parse_message(sip.build_request("INVITE", client.contact_uri, [
                ("Via", f"SIP/2.0/UDP provider.invalid;branch=z9hG4bK-private-{cseq}"),
                ("Call-ID", "other-leg"), ("CSeq", f"{cseq} INVITE"),
                ("From", "<sip:remote@example.invalid>;tag=source"),
                ("To", "<sip:line@example.invalid>" + (";tag=answer" if cseq > 1 else ""))]))

        assert client.inbound_endpoint._send_response(invite(1), EDGE, 200, "OK", to_tag="answer")
        response = provider.requests[-1]
        assert response.status_code == 200 and contact_address(response) == MAPPED
        assert client.inbound_endpoint.local_sip_port == (fixed_port or 5060)
        provider.mapping = (MAPPED[0], MAPPED[1] + 8)
        assert await client.register(timeout=.4) == "registered"
        assert client.inbound_endpoint._send_response(invite(2), EDGE, 200, "OK", to_tag="answer")
        assert contact_address(provider.requests[-1]) == provider.mapping
        assert call.local_contact_uri == client.contact_uri
        call.signaling_transport = "TCP"
        assert not call.local_contact_uri
    finally:
        await call.close()
        await client.stop()


async def test_live_target_refresh_uses_rebound_contact_but_not_a_different_socket():
    media_address = "45.50.60.80"
    provider = Provider(media_nat_mode="manual", outbound_media_address=media_address)
    trunk = provider.client
    call = sip_client.SipCallClient(local_ip=LOCAL, local_sip_port=5060, local_rtp_port=41000,
        local_name="caller", supported_formats=[audio_format.AudioFormat(16000)])
    try:
        assert await trunk.register(timeout=.4) == "registered"
        assert trunk_signaling.reuse_registered_trunk_flow(trunk, call)
        assert await call.invite(target="remote", remote_host=EDGE[0], remote_sip_port=EDGE[1],
                                 timeout=1) == "in_call"
        initial, = [item for item in provider.requests if item.method == "INVITE"]
        assert contact_address(initial) == MAPPED
        assert f"c=IN IP4 {media_address}".encode() in initial.body and b"m=audio 41000 " in initial.body
        provider.mapping = (MAPPED[0], MAPPED[1] + 1)
        assert await trunk.register(timeout=.4) == "registered"
        result = await call._send_session_refresh("INVITE")
        assert result is not None and result.status_code == 200
        refresh = [item for item in provider.requests if item.method == "INVITE"][-1]
        assert refresh.header("Call-ID") == initial.header("Call-ID")
        assert refresh.header("CSeq") != initial.header("CSeq")
        assert contact_address(refresh) == provider.mapping
        assert sip.parse_via(refresh.header("Via")).port == provider.port
        assert f"c=IN IP4 {media_address}".encode() in refresh.body and b"m=audio 41000 " in refresh.body
        assert call._pending_contact_uri == str(sip.parse_sip_uri(initial.header("Contact")))
        binding = trunk._udp_binding
        try:
            # A new valid registration on a replacement socket is not this lease.
            trunk.transport = SimpleNamespace(is_closing=lambda: False)
            trunk._udp_binding = replace(binding, transport=trunk.transport, mapping=(MAPPED[0], 45556))
            assert trunk.public_signaling_address == (MAPPED[0], 45556)
            assert call._dialog_contact_uri() == call._pending_contact_uri
        finally:
            trunk.transport = provider
            trunk._udp_binding = binding
        assert await call.terminate(timeout=1) == "remote_hangup"
    finally:
        await call.close()
        await trunk.stop()
    assert not trunk._outbound_dialogs
    assert not provider.bindings


async def test_stop_with_unacknowledged_corrective_register_withdraws_both_possible_contacts():
    provider = Provider()
    client = provider.client
    sent = asyncio.Event()
    reply = provider.reply

    def drop_correction(request, status, params):
        if request.header("Expires") != "0" and len(request.header_values("Contact")) == 2:
            sent.set()
            return
        reply(request, status, params)

    provider.reply = drop_correction
    client._refresh_task = asyncio.create_task(client.register())
    try:
        await asyncio.wait_for(sent.wait(), 1)
        assert not client.ready
        assert len(provider.bindings) == 1
    finally:
        await client.stop()
    assert not provider.bindings and provider.closed
