"""An authenticated account operates an external IVR through its real trunk.

Both peers send SIP/RTP on their own sockets. Telephone events are constructed
and decoded with struct, independently of the integration's DTMF implementation.
"""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from contextlib import asynccontextmanager
import re
import socket
import struct
from types import SimpleNamespace

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import sip_registrar, sip_trunks
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount

from .support.sip_invite_auth import send_authenticated_invite
from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_trunk_calls_ha import trunks as trunks
from .test_udp_outbound_flow_ha import PASSWORD, WirePhone, register_phone


pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [
    pytest.param({"audio_codecs": ["PCMA"]}, id="True"),
], indirect=True)]
DIGITS = "0123456789*#ABCD"


def description(port, event_payload):
    events = (f"a=rtpmap:{event_payload} telephone-event/8000\r\n"
              f"a=fmtp:{event_payload} 0-15\r\n") if event_payload else ""
    return ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Independent IVR peer\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP 8{f' {event_payload}' if event_payload else ''}\r\n"
            "a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n" + events).encode()


def media_address(body):
    return (re.search(rb"c=IN IP4 ([^\r\n]+)", body)[1].decode(),
            int(re.search(rb"m=audio (\d+)", body)[1]))


def event_payload(body):
    match = re.search(rb"a=rtpmap:(\d+) telephone-event/8000(?:\r|/)", body)
    return int(match[1]) if match else None


class CallingAccount(WirePhone):
    def __init__(self, audio, events):
        super().__init__()
        self.audio_socket, self.events = audio, events

    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        if message.method != "INVITE":
            return super().datagram_received(raw, address)
        self.messages.put_nowait((message, address))
        self.requests.append(message)
        self.respond(message, address, body=description(self.audio_socket.getsockname()[1], self.events),
                     headers=(("Contact", f"<sip:external-ivr-account@{self.address[0]}:{self.address[1]}>"),))


async def response_for(receive, call_id, method, cseq=None):
    async with asyncio.timeout(3):
        while True:
            response, _address = await receive()
            if (response.is_response and response.header("Call-ID") == call_id
                    and response.header("CSeq").endswith(" " + method)
                    and (cseq is None or response.header("CSeq") == f"{cseq} {method}")
                    and response.status_code >= 200):
                assert response.status_code == 200, response
                return response


def send_dialog_request(phone, message, destination, method, cseq, *, reverse=False, digit=None):
    address = phone.transport.get_extra_info("sockname")
    from_value, to_value = message.header("From"), message.header("To")
    if reverse:
        from_value, to_value = to_value + ";tag=bedroom", from_value
    headers = [("Via", f"SIP/2.0/UDP {address[0]}:{address[1]};branch={sip.make_branch()};rport"),
               ("From", from_value), ("To", to_value), ("Call-ID", message.header("Call-ID")),
               ("CSeq", f"{cseq} {method}"), ("Max-Forwards", "70")]
    body = b""
    if digit is not None:
        headers.append(("Content-Type", "application/dtmf-relay"))
        body = f"Signal={digit}\r\nDuration=80\r\n".encode()
    phone.transport.sendto(sip.build_request(method, sip.contact_target_uri(message), headers, body), destination)


async def send_events(loop, audio, destination, payload, digits, *, ssrc):
    assert payload is not None, "The sending peer must use the negotiated remote event payload"
    sequence = 700
    for index, digit in enumerate(digits):
        timestamp = 32000 + index * 1600
        for marker, end, duration in ((True, False, 160), (False, False, 320),
                                      (False, True, 640), (False, True, 640), (False, True, 640)):
            raw = struct.pack("!BBHIIBBH", 0x80, payload | (0x80 if marker else 0),
                              sequence, timestamp, ssrc, DIGITS.index(digit), 10 | (0x80 if end else 0), duration)
            await loop.sock_sendto(audio, raw, destination)
            sequence += 1
            await asyncio.sleep(.01)


async def collect_packets(receive, duration=.15):
    packets = []
    try:
        async with asyncio.timeout(duration):
            while True:
                packets.append(await receive())
    except TimeoutError:
        return packets


async def assert_received_digits(receive, requests, call_id, mode, payload, digits):
    def infos():
        return [message for message in requests if message.method == "INFO"]

    packets = []
    if mode == "info":
        async with asyncio.timeout(3):
            while len(infos()) < len(digits):
                await asyncio.sleep(.01)
    else:
        async with asyncio.timeout(3):
            while sum(len(raw) == 16 and raw[1] & 127 == payload and raw[13] & 128 != 0
                      for raw in packets) < 3 * len(digits):
                packets.append(await receive())
    packets.extend(await collect_packets(receive))
    if mode == "info":
        assert [message.body for message in infos()] == [f"Signal={digit}\r\nDuration=80\r\n".encode() for digit in digits]
        assert {message.header("Call-ID") for message in infos()} == {call_id}
        assert all(message.header("Content-Type") == "application/dtmf-relay" for message in infos())
        assert all(raw[1] & 127 == 8 for raw in packets), "INFO-only peer also received an unnegotiated RTP event"
        return
    assert not infos(), "A negotiated RFC4733 press must not also generate a SIP INFO press"
    events = {}
    for raw in packets:
        if raw[1] & 127 == 8:
            continue
        assert len(raw) == 16 and raw[0] == 0x80 and raw[1] & 127 == payload
        _version, _payload, sequence, timestamp, ssrc, digit, flags, duration = struct.unpack("!BBHIIBBH", raw)
        events.setdefault((ssrc, timestamp, digit), []).append((sequence, flags, duration))
    assert [DIGITS[key[2]] for key in events] == list(digits), "Repeated terminal packets must identify one press"
    for reports in events.values():
        assert [duration for _sequence, flags, duration in reports if flags & 128] == [640] * 3
        assert len({sequence for sequence, _flags, _duration in reports}) == len(reports)


@asynccontextmanager
async def external_call(lab, monkeypatch, caller_mode, provider_mode, *, explicit_forward=False):
    registrar = sip_registrar(lab.hass)
    username = "external-ivr-account"
    endpoint_id = "sip:" + username
    registrar.update_accounts([*registrar.accounts.values(), SipAccount(username, "External IVR account", PASSWORD)])
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=endpoint_id, name="External IVR account",
        username=username, kind=EndpointKind.SIP_ACCOUNT, availability="available"))
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.1", 0))
    audio.setblocking(False)
    caller_payload = 110 if caller_mode == "rfc4733" else None
    provider_payload = 121 if provider_mode == "rfc4733" else None
    transport, caller = await lab.hass.loop.create_datagram_endpoint(
        lambda: CallingAccount(audio, caller_payload), local_addr=("127.0.0.1", 0))
    caller.contact = caller
    provider = lab.phones[0]
    responses = asyncio.Queue()
    original = provider.datagram_received

    def provider_receive(raw, address):
        message = sip.parse_message(raw)
        if message.is_response:
            responses.put_nowait((message, address))
        if message.method == "INFO":
            provider.requests.append(message)
            provider.respond(message, address, 200)
        else:
            original(raw, address)

    def provider_answer():
        provider.respond(provider.last_request, provider.remote, 200,
                         description(provider.rtp_socket.getsockname()[1], provider_payload))
        provider.answered.set()

    monkeypatch.setattr(provider, "datagram_received", provider_receive)
    monkeypatch.setattr(provider, "answer", provider_answer)
    baseline_ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    call_id = sip.make_call_id("external-ivr")
    events = []

    @callback
    def observe_dtmf(event):
        # A plain callable runs in the executor and can reorder observations.
        # Keep the ordered witness on the same loop that publishes the events.
        if event.data.get("call_id") == call_id:
            events.append(event.data)

    unsubscribe = lab.hass.bus.async_listen(SIP_DTMF_EVENT, observe_dtmf)
    try:
        await register_phone(SimpleNamespace(lab=lab, registrar=registrar, listener=listener, a=caller),
                             username=username, outbound=False)
        target = str(sip.SipUri("Wakeup-Caller" if explicit_forward else "External", *listener))
        local = str(sip.SipUri(username, *caller.address))
        headers = [("Via", f"SIP/2.0/UDP {caller.address[0]}:{caller.address[1]};branch={sip.make_branch()};rport"),
                   ("From", f"<{local}>;tag=caller"), ("To", f"<{target}>"), ("Contact", f"<{local}>"),
                   ("Call-ID", call_id), ("CSeq", "1 INVITE"), ("Content-Type", "application/sdp")]
        signed = await send_authenticated_invite(transport, listener,
            sip.build_request("INVITE", target, headers, description(audio.getsockname()[1], caller_payload)),
            caller.receive, username, PASSWORD)
        assert signed.header("Authorization"), "The external call must cross the actual account authentication boundary"
        if explicit_forward:
            from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution

            async with asyncio.timeout(3):
                while True:
                    progress, _address = await caller.receive()
                    if progress.header("Call-ID") == call_id and progress.status_code == 180:
                        break
            assert not provider.invites
            session = lab.calls.get_session(call_id)
            token = current_execution.set(CallExecution(session.token, {"automation_control": "ha_anchored"}))
            try:
                await lab.hass.services.async_call("voip_stack", "forward", {
                    "destination": "External", "trunk_id": "home",
                }, blocking=True)
            finally:
                current_execution.reset(token)
        final = await response_for(caller.receive, call_id, "INVITE")
        send_dialog_request(caller, final, listener, "ACK", sip.parse_cseq(signed.header("CSeq")).number)
        session = lab.calls.get_session(call_id)
        assert session is not None and session.state == "in_call"
        assert session.metadata["outbound_trunk_id"] == "home"
        assert len(provider.invites) == 1 and not lab.phones[1].invites
        assert provider.invites[0].uri.startswith("sip:12345@")
        assert bool(event_payload(final.body)) == bool(caller_payload)
        yield SimpleNamespace(lab=lab, caller=caller, provider=provider, audio=audio, final=final,
            listener=listener, responses=responses, call_id=call_id, session=session, events=events,
            caller_payload=caller_payload, provider_payload=provider_payload)
    finally:
        unsubscribe()
        if lab.calls.get_session(call_id) is not None:
            await lab.calls.terminate_call_wait(call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        transport.close()
        audio.close()
        assert not lab.calls.sessions
        assert all(client.ready and not client._outbound_dialogs for client in sip_trunks(lab.hass).values())
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == baseline_ports
        assert_call_resources_released(lab)


async def operate_ivr(call, caller_mode, provider_mode):
    provider_invite = call.provider.invites[0]
    if caller_mode == "info":
        for cseq, digit in enumerate("5#", 3):
            send_dialog_request(call.caller, call.final, call.listener, "INFO", cseq, digit=digit)
            await response_for(call.caller.receive, call.call_id, "INFO", cseq)
    else:
        await send_events(call.lab.hass.loop, call.audio, media_address(call.final.body),
                          event_payload(call.final.body), "5#", ssrc=0x10203040)

    async def provider_audio():
        return (await call.provider.audio.get())[0]

    await assert_received_digits(provider_audio, call.provider.requests, provider_invite.header("Call-ID"),
                                 provider_mode, call.provider_payload, "5#")
    if provider_mode == "info":
        for cseq, digit in enumerate("8*", 11):
            send_dialog_request(call.provider, provider_invite, call.provider.remote, "INFO", cseq,
                                reverse=True, digit=digit)
            await response_for(call.responses.get, provider_invite.header("Call-ID"), "INFO", cseq)
    else:
        await send_events(call.lab.hass.loop, call.provider.rtp_socket, media_address(provider_invite.body),
                          event_payload(provider_invite.body), "8*", ssrc=0x50607080)

    async def caller_audio():
        return await call.lab.hass.loop.sock_recv(call.audio, 2048)

    await assert_received_digits(caller_audio, call.caller.requests, call.call_id,
                                 caller_mode, call.caller_payload, "8*")
    assert [(event["source_leg"], event["digit"]) for event in call.events] == [
        ("caller", "5"), ("caller", "#"), ("callee", "8"), ("callee", "*")]
    send_dialog_request(call.caller, call.final, call.listener, "BYE", 20)
    await response_for(call.caller.receive, call.call_id, "BYE", 20)
    await asyncio.wait_for(call.session.terminated.wait(), 3)
    await asyncio.wait_for(call.provider.bye.wait(), 3)


@pytest.mark.parametrize("caller_mode,provider_mode", [
    ("info", "info"), ("info", "rfc4733"), ("rfc4733", "info"), ("rfc4733", "rfc4733"),
])
async def test_authenticated_account_operates_external_ivr_on_negotiated_dialog(trunks, monkeypatch, caller_mode, provider_mode):
    async with external_call(trunks, monkeypatch, caller_mode, provider_mode) as call:
        await operate_ivr(call, caller_mode, provider_mode)


async def test_explicit_configured_forward_keeps_external_ivr_dtmf(trunks, monkeypatch):
    async with external_call(trunks, monkeypatch, "info", "rfc4733", explicit_forward=True) as call:
        await operate_ivr(call, "info", "rfc4733")
