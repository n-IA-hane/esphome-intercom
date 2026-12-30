"""Transfer a registered trunk caller after a queue agent puts the call on hold."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import re
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.core.sip_transfer import SipReferTarget, SipReplaces, parse_sipfrag_status
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.directory.entries import merge_registered_entries
from custom_components.voip_stack.ha.presentation.phone_state import phone_state
from custom_components.voip_stack.ha.runtime.entry import sip_trunks
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

from .sip_peer_sockets import bind_media_pair
from .support.sip_invite_auth import send_authenticated_invite
from .test_automation_originate_ha import assert_call_resources_released
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until
from .test_trunk_local_port_wire_ha import provider as provider
from .test_udp_outbound_flow_ha import PASSWORD, register_caller, register_phone, wire_lab as wire_lab

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [{"audio_codecs": ["PCMA"]}], indirect=True)]


async def _register(lab, wire, monkeypatch):
    """Keep both authenticated Contacts active on their own signaling sockets."""
    phones = {"400": wire.a, "418": wire.b}
    ringing = {}
    wire.registrar.update_accounts([*wire.registrar.accounts.values(),
                                    *(SipAccount(user, user, PASSWORD) for user in phones)])
    for user, peer in phones.items():
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=user, name=user, extension=user, username=user,
            kind=EndpointKind.SIP_ACCOUNT, availability="available", queues=("Reception",)))
        peer.contact = peer
        peer.audio_codecs = ("PCMA",)

        def receive(raw, address, phone=peer, dispatch=peer.datagram_received):
            message = sip.parse_message(raw)
            if message.method == "INVITE" and phone not in ringing:
                # Both agents report ringing before 400 accepts. Reuse the
                # regular wire peer for the winning answer and all later calls.
                ringing[phone] = (dispatch, raw, address)
                phone.transport.sendto(sip.build_uas_response(
                    message, 180, "Ringing", to_tag="wire-phone"), address)
                if phone is wire.b:
                    phone.requests.append(message)
                if len(ringing) == 2:
                    accept, initial, remote = ringing[wire.a]
                    accept(initial, remote)
                return
            dispatch(raw, address)
            if message.method == "CANCEL":
                phone.respond(message, address)
                _, initial, remote = ringing[phone]
                phone.transport.sendto(sip.build_uas_response(
                    sip.parse_message(initial), 487, "Request Terminated", to_tag="wire-phone"), remote)
            elif message.method in {"NOTIFY", "UPDATE"}:
                phone.respond(message, address)

        monkeypatch.setattr(peer, "datagram_received", receive)
        await register_phone(wire, username=user, phone=peer, outbound=False)
    lab.roster[:] = merge_registered_entries(
        [item for item in lab.roster if item.id not in phones],
        wire.registrar.registered_roster_entries(), lab.runtime.endpoints)
    lab.runtime.directory.replace(lab.roster)
    lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity], members=tuple(phones))
    lab.manager.agent_states[lab.identity] = dict.fromkeys(phones, "available")
    lab.runtime.trunk_configs["home"]["trunk_inbound_default_target"] = "401"


@asynccontextmanager
async def _incoming_call(provider, port):
    """The provider fixture normally calls with L16. Use a PCMA trunk instead."""
    host = "127.0.0.1"
    caller = SipCallClient(local_ip=host, local_name="Provider", local_uri_user="555",
        local_sip_port=provider.transport.get_extra_info("sockname")[1],
        local_rtp_port=provider.rtp_socket.getsockname()[1], include_common_codecs=True,
        codec_policy=CodecPolicy(("PCMA",), ()))
    caller.use_reused_signaling_flow(send=lambda raw: provider.transport.sendto(raw, (host, port)),
        responses=provider.responses, close=lambda: None)
    try:
        result = await caller.invite(target="incoming", remote_host=host, remote_sip_port=port, timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        yield caller
    finally:
        await caller.terminate(timeout=1)
        await caller.close()


async def _response(phone, call_id, cseq):
    async with asyncio.timeout(4):
        while True:
            msg, _ = await phone.messages.get()
            if (msg.is_response and msg.header("Call-ID") == call_id and msg.header("CSeq") == cseq
                    and msg.status_code >= 200):
                return msg


async def _watch_agent(state, wire, monkeypatch, hold_as_busy):
    """Only override the managed phone's profile, keeping SIP subscriptions on UDP."""
    def profile(username, address, transport):
        if hold_as_busy and username == "418" and address == wire.b.address and transport == "UDP":
            return {"hold_as_busy"}
        return set()

    monkeypatch.setattr(state.runtime, "physical_phones", SimpleNamespace(
        contact_presentation=lambda lease: (), dialog_presentation=profile, dialog_presentation_batch=lambda: profile))
    ids = sip.SipDialogIds(call_id="watch-agent", local_tag="desk")
    target = str(sip.SipUri("400", *wire.listener))
    headers = sip.dialog_headers(request_uri=target, local_uri="sip:418@127.0.0.1",
        remote_uri=target, contact_uri=str(sip.SipUri("418", *wire.b.address)), dialog=ids, method="SUBSCRIBE")
    headers.extend([("Event", "dialog"), ("Accept", "application/dialog-info+xml"), ("Expires", "60")])
    wire.b.transport.sendto(sip.build_request("SUBSCRIBE", target, headers), wire.listener)
    reply = await _response(wire.b, ids.call_id, "1 SUBSCRIBE")
    assert reply.status_code == 200

    def documents():
        return [ElementTree.fromstring(r.body) for r in wire.b.requests
                if r.method == "NOTIFY" and r.header("Call-ID") == ids.call_id]

    await wait_until(documents)
    return documents


def _send(phone, remote, answer, method, seq, *, body=b"", extra=()):
    """Send from the answering agent on the original PBX dialog."""
    host, port = phone.address
    headers = [
        ("Via", f"SIP/2.0/UDP {host}:{port};branch={sip.make_branch()};rport"),
        ("From", answer.header("To")), ("To", answer.header("From")),
        ("Call-ID", answer.header("Call-ID")), ("CSeq", f"{seq} {method}"),
        ("Contact", answer.header("Contact")), *extra,
    ]
    if body:
        headers.append(("Content-Type", "application/sdp"))
    uri = sip.name_addr_uri(phone.last_invite.header("Contact"))
    phone.transport.sendto(sip.build_request(method, uri, headers, body), remote)


async def _consult(wire, destination, media):
    """Place a second authenticated call from the same registered agent."""
    source = str(sip.SipUri("400", *wire.a.address))
    ids = sip.SipDialogIds(call_id=sip.make_call_id("consultation"), local_tag=sip.make_tag())
    headers = sip.dialog_headers(request_uri=destination, local_uri=source, remote_uri=destination,
        contact_uri=source, dialog=ids, method="INVITE", content_type="application/sdp")
    offer = ("v=0\r\no=- 2 1 IN IP4 127.0.0.1\r\ns=Consultation\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
             f"m=audio {media.getsockname()[1]} RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\n"
             "a=ptime:20\r\na=sendrecv\r\n").encode()
    request = await send_authenticated_invite(wire.a.transport, wire.listener,
        sip.build_request("INVITE", destination, headers, offer), wire.a.receive, "400", PASSWORD)
    reply = await _response(wire.a, ids.call_id, request.header("CSeq"))
    assert reply.status_code == 200
    ids.remote_tag = sip.extract_tag(reply.header("To"))
    ids.cseq = sip.parse_cseq(request.header("CSeq")).number
    ids.branch = sip.make_branch()
    target = sip.name_addr_uri(reply.header("Contact"))
    ack = sip.dialog_headers(request_uri=target, local_uri=source, remote_uri=destination,
        contact_uri=source, dialog=ids, method="ACK")
    wire.a.transport.sendto(sip.build_request("ACK", target, ack), wire.listener)
    return SipReplaces(ids.call_id, ids.remote_tag, ids.local_tag)


async def _audio(provider, caller, recipient):
    """Check actual post-transfer PCMA in both directions on the negotiated ports."""
    loop = asyncio.get_running_loop()
    receiver = recipient.media_pair[0]
    receiver.setblocking(False)
    port = int(re.search(rb"m=audio (\d+)", recipient.last_invite.body)[1])
    fmt, = sdp.offered_pcm_formats(sip.parse_message(recipient.last_invite_response).body)
    assert fmt.encoding == caller.dialog.send_format.encoding == "PCMA"
    paths = ((provider.rtp_socket, caller.dialog.remote_rtp_port, caller.dialog.send_format.payload_type),
             (receiver, port, fmt.payload_type))
    payloads = (b"\xa3" * 160, b"\x23" * 160)
    for index in range(10):
        for side, (sock, target, pt) in enumerate(paths):
            packet = rtp.RtpPacket(pt, 100 + index, 16000 + 160 * index, 411 + side, payloads[side])
            await loop.sock_sendto(sock, rtp.build_packet(packet), ("127.0.0.1", target))
        await asyncio.sleep(.02)
    for side, (sock, _, _) in enumerate(paths):
        async with asyncio.timeout(2):
            while True:
                raw = await loop.sock_recv(sock, 4096)
                if len(raw) >= 12 and raw[0] >> 6 == 2 and rtp.parse_packet(raw).payload == payloads[1 - side]:
                    break


@pytest.mark.parametrize("attended", [False, True], ids=["blind", "replaces"])
@pytest.mark.parametrize("hold_as_busy", [False, True], ids=["standard", "hold-as-busy"])
async def test_registered_queue_agent_holds_then_refers_trunk_caller_to_418(
    queue_lab, wire_lab, provider, monkeypatch, attended, hold_as_busy,
):
    state, wire = queue_lab, wire_lab
    await _register(state, wire, monkeypatch)
    documents = await _watch_agent(state, wire, monkeypatch, hold_as_busy)

    def rendering():
        return [param.get("pval") for doc in documents()
                for param in doc.findall(".//{*}param[@pname='+sip.rendering']")]

    before = state.runtime.directory.snapshot()
    trunk = sip_trunks(state.hass)["home"]
    media, control = bind_media_pair()
    with media, control:
        async with _incoming_call(provider, trunk.config.fixed_sip_port) as caller:
            call_id = caller.dialog_ids.call_id
            original = await wait_for_bridge(state, call_id)
            assert original.routing_origin.inbound_trunk_id == "home"
            assert original.metadata["dest_endpoint_id"] == "400"
            assert state.queue_events and not state.manager.waiting
            await wait_until(lambda: any(doc.findtext(".//{*}state") == "confirmed" for doc in documents()))
            await wait_until(lambda: any(r.method == "ACK" for r in wire.b.requests))
            missed, cancel, ack = [r for r in wire.b.requests if r.method in {"INVITE", "CANCEL", "ACK"}]
            assert [r.method for r in (missed, cancel, ack)] == ["INVITE", "CANCEL", "ACK"]
            assert missed.header("Call-ID") == cancel.header("Call-ID") == ack.header("Call-ID")
            assert missed.header("Via") == cancel.header("Via") == ack.header("Via")
            invite, remote = await wire.a.receive("INVITE")
            answer = sip.parse_message(wire.a.last_invite_response)
            leg_id = invite.header("Call-ID")
            hold = sdp.rewrite_sdp_origin(answer.body, 0, 1).replace("a=sendrecv", "a=sendonly")
            _send(wire.a, remote, answer, "INVITE", 42, body=hold.encode())
            reply = await _response(wire.a, leg_id, "42 INVITE")
            assert reply.status_code == 200 and b"a=recvonly" in reply.body
            _send(wire.a, remote, answer, "ACK", 42)
            await wait_until(lambda: phone_state(state.hass, "400")["state"] == "held")
            if not hold_as_busy:
                await wait_until(lambda: "no" in rendering())
            assert wire.registrar.registration_matches_source("418", *wire.b.address, "UDP")
            target = str(sip.SipUri("418", *wire.listener))
            replaces = None
            if attended:
                replaces = await _consult(wire, target, media)
                consultation = await wait_for_bridge(state, replaces.call_id)
                assert original.live and len(state.calls.sessions) == 2
                assert consultation.metadata["dest_endpoint_id"] == "418"
            _send(wire.a, remote, answer, "REFER", 43,
                  extra=(("Refer-To", SipReferTarget(target, replaces).as_header()),))
            accepted = await _response(wire.a, leg_id, "43 REFER")
            assert accepted.status_code in {200, 202}
            async with asyncio.timeout(4):
                while True:
                    msg, _ = await wire.a.receive("NOTIFY")
                    if msg.header("Event").split(";")[0] == "refer" and msg.header("Subscription-State").startswith("terminated"):
                        assert parse_sipfrag_status(msg.body) == 200
                        break
            await wait_until(lambda: len(state.calls.sessions) == 1 and "400" not in original.endpoint_claims)
            assert await wait_for_bridge(state, call_id) is original
            assert "418" in original.endpoint_claims
            assert sum(req.method == "INVITE" and not sip.extract_tag(req.header("To"))
                       and req.header("Call-ID") != missed.header("Call-ID") for req in wire.b.requests) == 1
            if attended:
                assert consultation.absorbed_into_call_id == call_id
            await _audio(provider, caller, wire.b)

    await wait_until(lambda: not state.calls.sessions)
    assert_call_resources_released(state)
    if hold_as_busy:
        assert not rendering()
    assert state.runtime.directory.snapshot() == before
    assert all(wire.registrar.registration_matches_source(user, *peer.address, "UDP")
               for user, peer in (("400", wire.a), ("418", wire.b)))
    assert not state.manager.waiting and not state.manager.reservations
    assert not state.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("via_automation", [False, True])
async def test_live_caller_transferred_back_to_queue(queue_lab, wire_lab, provider, monkeypatch, via_automation):
    """The original line survives immediate BYE or an automation's immediate next hop."""
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from .test_native_route_precedence_ha import attach

    state, wire = queue_lab, wire_lab
    await _register(state, wire, monkeypatch)
    if via_automation:
        state.roster.append(RosterEntry("On call", extension="2000", metadata={
            "virtual_endpoint": "automation", "automation_timeout": 5}))
        state.runtime.directory.replace(state.roster)
        run = await attach(state, {"destination": "On call"}, [
            {"action": "voip_stack.forward", "data": {"destination": "401"}}],
            trigger_name="voip_stack.call_received")
    before = state.runtime.directory.snapshot()
    trunk = sip_trunks(state.hass)["home"]
    async with _incoming_call(provider, trunk.config.fixed_sip_port) as caller:
        original = await wait_for_bridge(state, caller.dialog_ids.call_id)
        assert original.metadata["dest_endpoint_id"] == "400"
        await wait_until(lambda: any(r.method == "ACK" for r in wire.b.requests))
        invite, remote = await wire.a.receive("INVITE")
        answer = sip.parse_message(wire.a.last_invite_response)
        leg_id = invite.header("Call-ID")
        state.manager.agent_states[state.identity]["400"] = "logged_out"
        target = str(sip.SipUri("2000" if via_automation else "401", *wire.listener))
        _send(wire.a, remote, answer, "REFER", 43, extra=(("Refer-To", f"<{target}>"),))
        assert (await _response(wire.a, leg_id, "43 REFER")).status_code in {200, 202}
        if via_automation:
            while True:
                notification, _ = await wire.a.receive("NOTIFY")
                if notification.header("Subscription-State").startswith("terminated"):
                    assert parse_sipfrag_status(notification.body) == 200
                    break
        else:
            _send(wire.a, remote, answer, "BYE", 44)
            assert (await _response(wire.a, leg_id, "44 BYE")).status_code == 200
        await wait_until(lambda: original.metadata.get("dest_endpoint_id") == "418")
        assert await wait_for_bridge(state, original.call_id) is original
        await _audio(provider, caller, wire.b)
    if via_automation:
        run.detach()
        await asyncio.gather(*run.tasks)
    await wait_until(lambda: not state.calls.sessions)
    assert_call_resources_released(state)
    assert not state.manager.waiting and not state.manager.reservations
    assert state.runtime.directory.snapshot() == before


async def _dial_as_registered_caller(lab, target):
    caller, _ = await lab.caller()
    await register_caller(lab, caller)
    port = lab.runtime.transport_config["sip_port"]
    status = await caller.invite(target=target, remote_host="127.0.0.1", remote_sip_port=port, timeout=3)
    if status == "ringing":
        status = await caller.wait_for_final(timeout=3)
    assert status == "in_call"
    return caller, port, lab.calls.get_session(caller.dialog_ids.call_id)


@pytest.mark.parametrize("destination", ["401", "402"], ids=["queue", "paging"])
async def test_caller_transfers_the_answering_phone_to_a_service(queue_lab, destination):
    """The retained phone has its own wire Call-ID, distinct from the PBX call."""
    from .test_queue_call_ha import declare_reception_queue
    from .test_paging_authorization_ha import prepare_paging

    lab = queue_lab
    if destination == "402":
        owner = await prepare_paging(lab)
        next(iter(owner.entry.subentries.values())).data["members"] = ["bedroom1"]
        lab.phones[0].direction = "sendrecv"
        lab.runtime.directory.replace(lab.roster)
    else:
        declare_reception_queue(lab)
        lab.manager.agent_states[lab.identity]["bedroom0"] = "logged_out"
    first, second = lab.phones
    caller, port, session = await _dial_as_registered_caller(lab, "bedroom0")
    result = await caller.refer(SipReferTarget(f"sip:{destination}@127.0.0.1:{port}"), timeout=4)
    assert result.accepted
    await asyncio.wait_for(second.answered.wait(), 4)
    assert session.live
    first.remote_hangup(cseq=7)
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


async def test_caller_cannot_transfer_a_ringing_queue_agent(queue_lab):
    agent, other = queue_lab.phones
    agent.auto_answer = other.auto_answer = False
    caller, port, session = await _dial_as_registered_caller(queue_lab, "401")
    try:
        await wait_until(agent.invited.is_set)
        result = await caller.refer(SipReferTarget(f"sip:bedroom1@127.0.0.1:{port}"), timeout=4)
        assert not result.accepted and result.status == 403
        agent.answer()
        await wait_until(lambda: session.metadata.get("dest_endpoint_id") == "bedroom0")
    finally:
        await caller.terminate(timeout=1)
    await wait_until(lambda: not queue_lab.calls.sessions)
    assert_call_resources_released(queue_lab)
