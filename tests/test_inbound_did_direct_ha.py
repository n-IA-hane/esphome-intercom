"""Configured DID selection routes directly without a HA routing automation."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import replace
import re
import socket
import struct

import pytest

from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config

from .test_automation_originate_ha import lab as lab
from .test_trunk_calls_ha import trunks as trunks

pytestmark = pytest.mark.ha


def test_direct_inward_dialling_exact_exceptions_and_unassigned_numbers():
    from custom_components.voip_stack.pbx.plan.inbound_numbers import match_number, number_plan
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    data = number_plan({
        "trunk_did_blocks": [{"prefix": "009900", "digits": 2, "extension_prefix": "4"}],
        "trunk_did_exceptions": [{"number": "00990088", "destination": "Office hours"},
                                 {"number": "00990099", "destination": "Welcome"},
                                 {"number": "009900", "destination": "Reception"}],
        "trunk_did_unassigned": "Mailbox",
    })
    entries = [RosterEntry(f"user{x}", extension=f"4{x:02}", enabled=x != 55) for x in range(100) if x != 63]
    for x in range(100):
        mapped = match_number(data, f"009900{x:02}", entries)
        assert mapped.destination == {88: "Office hours", 99: "Welcome",
                                      55: "Mailbox", 63: "Mailbox"}.get(x, f"4{x:02}")
    assert match_number(data, "009900", entries).destination == "Reception"
    assert match_number(data, "0099003", entries) is None
    assert match_number(data, "009900003", entries) is None
    assert match_number(data, "009900A3", entries) is None
    assert match_number({}, "00990003", entries) is None


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_direct_number_block_fails_closed_instead_of_redialing_or_falling_back(trunks):
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol

    lab = trunks
    lab.runtime.endpoints.update("bedroom1", extension="403")
    lab.roster[:] = [replace(row, extension="403") if row.id == "bedroom1" else row for row in lab.roster]
    lab.runtime.directory.replace(lab.roster)
    bind_peer(lab)
    cfg = lab.runtime.trunk_configs["remote"]
    cfg.update(trunk_inbound_default_target="bedroom0",
               trunk_did_blocks=[{"prefix": "009900", "digits": 2, "extension_prefix": "4"}],
               trunk_did_exceptions=[{"number": "00990088", "destination": "bedroom0"}])
    for number, expected in (("00990003", 1), ("00990088", 0), ("00990077", None), ("00990078", 0)):
        if number == "00990078":
            cfg["trunk_did_unassigned"] = "bedroom0"
        peer = peer_client("UDP")
        peer.transport, peer.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(peer.queue), local_addr=("127.0.0.7", 0))
        peer.local_sip_port = peer.transport.get_extra_info("sockname")[1]
        before = [len(phone.invites) for phone in lab.phones]
        try:
            result = await peer.invite(target=number, remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
            if result == "ringing":
                result = await peer.wait_for_final(timeout=4)
            if expected is None:
                assert result == "sip_404"
            else:
                assert result == "in_call"
                call = lab.calls.get_session(peer.dialog_ids.call_id)
                assert call.metadata["called_number_raw"] == call.metadata["called_number"] == number
                await peer.terminate()
                await asyncio.wait_for(call.terminated.wait(), 4)
            assert [len(phone.invites) - count for phone, count in zip(lab.phones, before)] == [
                int(expected == 0), int(expected == 1)]
        finally:
            await peer.close()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.01)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_direct_did_policy_and_fallback_reach_real_registered_peers(trunks):
    lab = trunks
    registry = lab.calls
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    lab.runtime.endpoints.update("bedroom1", extension="401")
    lab.roster[:] = [replace(row, extension="401") if row.id == "bedroom1" else row for row in lab.roster]
    config = normalized_trunk_config({"trunk_options_interval": 0,
        "trunk_enabled": True, "trunk_register": False,
        "trunk_allowed_ips": ["127.0.0.2/32"], "trunk_server": "127.0.0.2",
        "trunk_did_source": "to", "trunk_inbound_default_target": "bedroom0",
        "trunk_did_prefix_rules": [{"prefix": "055051", "replacement": ""}],
        "automation_routing_enabled": False,
    })
    provider = SipTrunkClient(config=trunk_client_config(config), local_ip="127.0.0.1",
                              local_sip_port=listener[1], trunk_id="direct-did")
    lab.runtime.trunk_configs["direct-did"] = config
    _integration_services(lab.hass).adopt("trunk:direct-did", provider, closer=provider.stop)
    signal = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    for sock in (signal, media):
        sock.bind(("127.0.0.2", 0))
        sock.setblocking(False)
    source_uri = f"sip:outside@127.0.0.2:{signal.getsockname()[1]}"
    offer = ("v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Direct DID\r\n"
             "c=IN IP4 127.0.0.2\r\nt=0 0\r\n"
             f"m=audio {media.getsockname()[1]} RTP/AVP 96\r\n"
             "a=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n").encode()
    # An empty/invalid selected source must reach the configured fallback,
    # even when the unchanged Request-URI itself names a real phone.
    scenarios = [
        ("to", [("To", "<sip:055051401@provider.test>")], [], "registration", "bedroom1", "401", False),
        ("p_called_party_id", [("To", "<sip:registration@provider.test>"),
                              ("P-Called-Party-ID", "<sip:055051401@provider.test>")], [], "registration", "bedroom1", "401", False),
        ("p_called_party_id", [("To", "<sip:055051401@provider.test>")], ["to"], "registration", "bedroom1", "401", False),
        ("p_called_party_id", [("To", "<sip:055051401@provider.test>")], [], "bedroom1", "bedroom0", "", False),
        ("p_called_party_id", [("To", "<sip:055051401@provider.test>"),
                              ("P-Called-Party-ID", "not-a-uri")], [], "bedroom1", "bedroom0", "", False),
        ("p_called_party_id", [("To", "<sip:055051401@provider.test>"),
                              ("P-Called-Party-ID", "<sip:055051401@provider.test>"),
                              ("P-Called-Party-ID", "<sip:055051401@other.test>")], [], "bedroom1", "bedroom0", "", False),
        ("to", [("To", "<sip:055051999@provider.test>")], [], "registration", "bedroom0", "999", False),
        ("request_uri", [("To", "<sip:ignored@provider.test>")], [], "401", "bedroom1", "401", False),
        ("to", [("To", "<sip:055051401@provider.test>")], [], "registration", "bedroom1", "401", True),
    ]

    async def final_for(call_id, statuses):
        async with asyncio.timeout(3):
            while True:
                message = sip.parse_message(await lab.hass.loop.sock_recv(signal, 16384))
                if message.header("Call-ID") == call_id and message.status_code in statuses:
                    return message

    try:
        for index, (source, called_headers, fallbacks, request_user, expected, normalized, answered) in enumerate(scenarios):
            config.update(trunk_did_source=source, trunk_did_fallbacks=fallbacks)
            call_id = f"direct-did-{index}"
            for phone in lab.phones:
                phone.final_status = 200 if answered else 486
                phone.bye.clear()
            before = [len(phone.invites) for phone in lab.phones]
            from_header = f'"External caller" <sip:+3900123@provider.test>;tag=caller-{index}'
            branch = f"z9hG4bK-{call_id}"
            request_uri = f"sip:{request_user}@{listener[0]}:{listener[1]}"
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.2:{signal.getsockname()[1]};branch={branch};rport"),
                       ("From", from_header), *called_headers, ("Call-ID", call_id),
                       ("CSeq", "1 INVITE"), ("Contact", f"<{source_uri}>"),
                       ("Content-Type", "application/sdp")]
            await lab.hass.loop.sock_sendto(signal, sip.build_request("INVITE", request_uri, headers, offer), listener)
            final = await final_for(call_id, {200, 403, 404, 480, 486, 488, 500, 503})
            assert final.status_code == (200 if answered else 486)
            target = int(expected[-1])
            assert [len(phone.invites) - count for phone, count in zip(lab.phones, before)] == [int(target == 0), int(target == 1)]
            assert sip.parse_sip_uri(lab.phones[target].invites[-1].uri).user == expected
            ack_uri = sip.name_addr_uri(final.header("Contact")) if answered else request_uri
            dialog_headers = [("From", from_header), ("To", final.header("To")), ("Call-ID", call_id)]
            await lab.hass.loop.sock_sendto(signal, sip.build_request("ACK", ack_uri, [
                ("Via", f"SIP/2.0/UDP 127.0.0.2:{signal.getsockname()[1]};branch={branch}-ack;rport"),
                *dialog_headers, ("CSeq", "1 ACK")]), listener)
            if answered:
                assert registry.get_session(call_id).metadata["called_number"] == normalized
                target_port = int(re.search(rb"m=audio (\d+)", final.body)[1])
                payload = struct.pack("!320h", *([2500] * 320))
                for sequence in range(3):
                    await lab.hass.loop.sock_sendto(media, rtp.build_packet(
                        rtp.RtpPacket(96, sequence, sequence * 320, 2001, payload)), (listener[0], target_port))
                received = bytearray()
                async with asyncio.timeout(2):
                    while len(received) < len(payload) * 3:
                        raw, _ = await lab.phones[target].audio.get()
                        received.extend(rtp.parse_packet(raw).payload)
                assert bytes(received) == payload * 3
                await lab.hass.loop.sock_sendto(signal, sip.build_request("BYE", ack_uri, [
                    ("Via", f"SIP/2.0/UDP 127.0.0.2:{signal.getsockname()[1]};branch={branch}-bye;rport"),
                    *dialog_headers, ("CSeq", "2 BYE")]), listener)
                assert (await final_for(call_id, {200})).header("CSeq") == "2 BYE"
                await asyncio.wait_for(lab.phones[target].bye.wait(), 2)
            async with asyncio.timeout(3):
                while registry.sessions:
                    await asyncio.sleep(.001)
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        signal.close()
        media.close()
        for call_id in tuple(registry.sessions):
            await registry.terminate_call_wait(call_id, intent=legacy_intent_for(registry.terminate_call_wait, "local_hangup"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_exact_rejection_precedes_assigned_number_fallback_and_automation(trunks):
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT

    lab = trunks
    bind_peer(lab)
    lab.runtime.endpoints.update("bedroom1", extension="499")
    lab.roster[:] = [replace(row, extension="499") if row.id == "bedroom1" else row for row in lab.roster]
    lab.runtime.directory.replace(lab.roster)
    lab.runtime.trunk_configs["remote"].update(
        trunk_did_blocks=[{"prefix": "009900", "digits": 2, "extension_prefix": "4"}],
        trunk_did_exceptions=[{"number": "00990099", "reject": True}],
        trunk_did_prefix_rules=[{"prefix": "+123", "replacement": "009900"}],
        trunk_did_unassigned="bedroom0", trunk_inbound_default_target="bedroom0",
        automation_routing_enabled=True,
    )
    routes = []
    detach = lab.hass.bus.async_listen(CALL_EVENT, lambda event: routes.append(event.data.get("event_type")))
    try:
        for target in ("00990099", "+12399"):
            peer = peer_client("UDP")
            peer.transport, peer.protocol = await lab.hass.loop.create_datagram_endpoint(
                lambda: SipDatagramQueueProtocol(peer.queue), local_addr=("127.0.0.7", 0))
            peer.local_sip_port = peer.transport.get_extra_info("sockname")[1]
            try:
                assert await peer.invite(target=target, remote_host="127.0.0.1",
                    remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4) == "sip_403"
            finally:
                await peer.close()
        await lab.hass.async_block_till_done()
        assert "route_requested" not in routes
        assert not any(phone.invites for phone in lab.phones)
        assert not lab.calls.sessions
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        detach()
