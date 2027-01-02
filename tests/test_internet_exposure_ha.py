"""What a stranger on the Internet, or the far end of a line, cannot make the PBX do."""
from __future__ import annotations

import asyncio
import logging
import socket

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_transfer import SipReferTarget, SipReplaces
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager, sip_trunks
from custom_components.voip_stack.ha.services.transfer import CallTransferRequest, async_transfer_call

from .test_automation_originate_ha import lab as lab
from .test_queue_call_ha import wait_for_bridge
from .test_trunk_calls_ha import trunks as trunks
from .test_trunk_local_port_wire_ha import provider as provider
from .test_trunk_nat_audio_start_ha import _incoming_call

pytestmark = pytest.mark.ha
on_trunk = pytest.mark.parametrize("trunks", [True], indirect=True)


def request(method, sequence, port, extra=(), via=None):
    return sip.build_request(method, "sip:ha@127.0.0.1", [
        ("Via", via or f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-{method}-{sequence};rport"),
        ("From", f"<sip:peer@127.0.0.1>;tag=f{sequence}"), ("To", "<sip:ha@127.0.0.1>"),
        ("Call-ID", f"{method}-{sequence}"), ("CSeq", f"1 {method}"),
        ("Contact", f"<sip:peer@127.0.0.1:{port}>"), ("Max-Forwards", "70"), *extra])


def deliver_transfer_reports(provider, monkeypatch):
    """The provider's caller needs the NOTIFY that ends its own REFER."""
    receive = provider.datagram_received

    def routed(raw, address):
        if sip.parse_message(raw).method == "NOTIFY":
            provider.responses.put_nowait((raw, address))
        else:
            receive(raw, address)

    monkeypatch.setattr(provider, "datagram_received", routed)


@on_trunk
@pytest.mark.parametrize("target", ["pbx", "provider", "other_address", "contact"])
async def test_outside_caller_cannot_transfer_to_a_paid_number(trunks, provider, target, monkeypatch):
    deliver_transfer_reports(provider, monkeypatch)
    line = sip_trunks(trunks.hass)["home"]
    async with _incoming_call(provider, line.config.fixed_sip_port) as (caller, _audio):
        session = await wait_for_bridge(trunks, caller.dialog_ids.call_id)
        pbx, line_port = trunks.runtime.transport_config["sip_port"], provider.transport.get_extra_info("sockname")[1]
        uri = {"pbx": f"sip:0099123456789@127.0.0.1:{pbx}", "provider": f"sip:0099123456789@127.0.0.1:{line_port}",
               "other_address": "sip:0099123456789@127.0.0.9:5060", "contact": f"sip:External@127.0.0.1:{pbx}"}[target]
        outcome = await asyncio.wait_for(caller.refer(SipReferTarget(uri)), 8)
        await asyncio.sleep(.2)
        assert not outcome.accepted and outcome.status == 403
        assert not [message for message, _ in provider.wire if message.is_request and message.method == "INVITE"]
        assert session.live


@on_trunk
async def test_outside_caller_can_still_be_moved_to_another_phone(trunks, provider, monkeypatch):
    deliver_transfer_reports(provider, monkeypatch)
    line = sip_trunks(trunks.hass)["home"]
    async with _incoming_call(provider, line.config.fixed_sip_port) as (caller, _audio):
        await wait_for_bridge(trunks, caller.dialog_ids.call_id)
        port = trunks.runtime.transport_config["sip_port"]
        outcome = await asyncio.wait_for(caller.refer(SipReferTarget(f"sip:bedroom1@127.0.0.1:{port}")), 8)
        assert outcome.accepted and trunks.phones[1].invites
        # The phone that answered keeps its own right to call outside.
        session = next(session for session in trunks.calls.sessions.values() if session.live)
        moved = await asyncio.wait_for(async_transfer_call(
            trunks.runtime, CallTransferRequest(session.call_id, "0099123456789", endpoint_id="bedroom1")), 8)
        assert moved["accepted"] if isinstance(moved, dict) else moved.accepted
        assert [message.uri for message, _ in provider.wire if message.is_request and message.method == "INVITE"]


@on_trunk
async def test_outside_caller_cannot_make_the_other_line_call(trunks, provider, monkeypatch):
    deliver_transfer_reports(provider, monkeypatch)
    line = sip_trunks(trunks.hass)["home"]
    for config in trunks.runtime.trunk_configs.values():
        config["trunk_inbound_default_target"] = "External"
    async with _incoming_call(provider, line.config.fixed_sip_port) as (caller, _audio):
        await wait_for_bridge(trunks, caller.dialog_ids.call_id)
        port = provider.transport.get_extra_info("sockname")[1]
        outcome = await asyncio.wait_for(caller.refer(
            SipReferTarget(f"sip:0099123456789@127.0.0.1:{port}", SipReplaces("unknown", "a", "b"))), 8)
        assert not outcome.accepted and outcome.status == 403
        assert not [message for message, _ in provider.wire if message.is_request and message.method == "REFER"]


@on_trunk
async def test_notify_without_a_dialog_never_becomes_a_call(trunks, provider):
    line = sip_trunks(trunks.hass)["home"]
    port = provider.transport.get_extra_info("sockname")[1]
    pool = trunks.runtime.rtp_port_pool
    before = len(pool.snapshot().used_ports)
    for sequence in range(5):
        provider.transport.sendto(request("NOTIFY", sequence, port, [("Event", "keep-alive")]),
                                  ("127.0.0.1", line.config.fixed_sip_port))
        async with asyncio.timeout(2):
            raw, _ = await provider.responses.get()
        assert sip.parse_message(raw).status_code == 481
    assert not trunks.calls.sessions and not line.inbound_endpoint.active_dialogs
    assert len(pool.snapshot().used_ports) == before


@on_trunk
async def test_scanner_on_the_trunk_port_writes_one_line(trunks, provider, caplog):
    line = sip_trunks(trunks.hass)["home"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as scanner:
        scanner.bind(("127.0.0.3", 0))
        for sequence in range(30):
            scanner.sendto(request("INVITE", sequence, 5060), ("127.0.0.1", line.config.fixed_sip_port))
            await asyncio.sleep(0)
        await asyncio.sleep(.2)
    records = [record for record in caplog.records if "untrusted source" in record.msg]
    assert len([record for record in records if record.levelno >= logging.INFO]) == 1


async def test_public_source_meets_the_internet_block_policy_without_the_setting(lab):
    registrar = lab.runtime.services.get("registrar")
    assert not lab.runtime.transport_config.get("sip_remote_phones")
    assert registrar.is_remote("8.8.8.8")
    for local in ("192.168.1.20", "10.0.0.5", "100.64.1.1", "127.0.0.1", "2001:4860:4860::8888", "not-an-address"):
        assert not registrar.is_remote(local)


async def test_configured_network_stays_local_without_the_setting(lab, monkeypatch):
    registrar = lab.runtime.services.get("registrar")
    monkeypatch.setitem(lab.runtime.transport_config, "sip_local_networks", ["8.8.8.0/24"])
    assert not registrar.is_remote("8.8.8.8") and registrar.is_remote("8.8.4.4")


async def test_public_registration_keeps_its_lease_without_the_setting(lab, monkeypatch):
    registrar, seen = lab.runtime.services.get("registrar"), []

    async def handle(message, addr, transport, **options):
        seen.append(options["remote"])
        return registrar._result(401, "Unauthorized")

    monkeypatch.setattr(registrar, "handle_register", handle)
    message = sip.parse_message(request("REGISTER", 1, 5060))
    await sip_endpoint_manager(lab.hass).on_register(message, ("8.8.8.8", 5060), "UDP")
    assert seen == [False]


@pytest.mark.parametrize("via", [",", '"', "<x"])
async def test_broken_header_leaves_no_traceback_and_the_pbx_still_answers(lab, caplog, via):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
        peer.sendto(request("OPTIONS", 1, 5060, via=via), listener)
        peer.sendto(request("OPTIONS", 2, peer.getsockname()[1]), listener)
        async with asyncio.timeout(3):
            answer = sip.parse_message(await lab.hass.loop.sock_recv(peer, 65535))
    assert answer.status_code == 200 and answer.header("Call-ID") == "OPTIONS-2"
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING and "SIP UDP" in record.msg]


async def test_capability_replies_build_the_offer_once(lab, monkeypatch):
    from custom_components.voip_stack.drivers.sip import sip_listener

    built, original = [], sip_listener.media_negotiator.build_offer_directional
    monkeypatch.setattr(sip_listener.media_negotiator, "build_offer_directional",
                        lambda *args, **kwargs: built.append(1) or original(*args, **kwargs))
    bodies = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        for sequence in range(4):
            peer.sendto(request("OPTIONS", sequence, peer.getsockname()[1]),
                        ("127.0.0.1", lab.runtime.transport_config["sip_port"]))
            async with asyncio.timeout(3):
                bodies.append(sip.parse_message(await lab.hass.loop.sock_recv(peer, 65535)).body)
    assert len(built) <= 1
    # Each reply still describes its own session.
    assert all(b"m=audio" in bytes(body) for body in bodies) and len(set(map(bytes, bodies))) == 4
