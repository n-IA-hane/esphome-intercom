"""HA announces an address per registered SIP contact without moving local sockets."""

import asyncio
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import sip, sdp
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.drivers.sip.sip_tcp_io import read_sip_stream_message
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_automation_originate_ha import PHONE_CAPABILITIES
from .test_udp_outbound_flow_ha import (
    PASSWORD, call_from_document, document_contact, lab as lab, register_phone,
    trunks as trunks, wire_lab as wire_lab,
)


pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]
PUBLIC = "198.51.100.27"
ACCOUNT = "outbound-phone"


def assert_wire_address(message, host, port):
    via = sip.parse_via(message.header("Via"))
    assert (via.host, via.port) == (host, port)
    if message.method == "INVITE":
        contact = sip.parse_sip_uri(message.header("Contact"))
        assert (contact.host, contact.port) == (host, port)
        assert dict(contact.params)["transport"] == via.transport.lower()
        addresses = [line.split()[-1] for line in message.body.decode().splitlines()
                     if line.startswith(("c=", "o="))]
        assert len(addresses) >= 2 and set(addresses) == {host}


@pytest.mark.parametrize("outbound", [False, True])
async def test_dashboard_to_registered_remote_udp_preserves_listener_and_gruu(
    wire_lab, monkeypatch, hass_admin_user, outbound,
):
    from custom_components.voip_stack.ha.services import browser_originate
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    wire = wire_lab
    runtime = wire.lab
    await register_phone(wire, outbound=outbound)
    selected = []
    services = integration_services(runtime.hass)
    dialer = services.get("endpoint_dialer")
    dialer.advertised_ip = lambda local, remote: selected.append((local, remote)) or PUBLIC
    browser = PhoneEndpoint(endpoint_id="browser", name="Browser", device_id="device-browser",
                            kind=EndpointKind.BROWSER)
    runtime.runtime.endpoints.register(browser)
    runtime.hass.states.async_set("sensor.voip_phonebook", "4", {"roster_json": dump_roster_json(runtime.roster)})
    monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))
    async with AsyncExitStack() as resources:
        context = await resources.enter_async_context(document_contact(
            runtime, browser, hass_admin_user, "advertised-udp"))
        document = await call_from_document(runtime, browser, "advertised-udp", context, resources,
            {"device_id": browser.device_id, "destination": ACCOUNT})
        invite, source = await wire.a.receive("INVITE")
        destination = wire.a if outbound else wire.b
        ack, ack_source = await destination.receive("ACK")
        assert selected == [(dialer.local_ip, wire.a.address[0])]
        assert source == ack_source == wire.listener
        client = sip_calls.sip_client_for(runtime.calls, invite.header("Call-ID"))
        assert client.local_ip == dialer.local_ip != PUBLIC
        assert_wire_address(invite, PUBLIC, wire.listener[1])
        assert_wire_address(ack, PUBLIC, wire.listener[1])
        if gruu := services.get("sip_application").gruu_id:
            assert dict(sip.parse_sip_uri(invite.header("Contact")).params)["gr"] == gruu
        assert await client.send_dtmf_info("1", timeout=1)
        info, _ = await destination.receive("INFO")
        assert_wire_address(info, PUBLIC, wire.listener[1])
        await runtime.hass.services.async_call("voip_stack", "hangup", {
            "device_id": browser.device_id, "call_id": document.media.call_id,
        }, blocking=True, context=context)
        bye, _ = await destination.receive("BYE")
        assert_wire_address(bye, PUBLIC, wire.listener[1])
    assert not runtime.calls.sessions
    assert not wire.manager.udp_server.endpoint._dialog_queues


async def test_tcp_remote_and_udp_local_contacts_share_account_but_not_announcement(wire_lab):
    wire = wire_lab
    udp = await register_phone(wire, outbound=False)
    reader, writer = await asyncio.open_connection(*wire.listener, local_addr=("127.0.0.2", 0))
    remote, port = writer.get_extra_info("sockname")[:2]
    uri = f"sip:{wire.listener[0]}:{wire.listener[1]}"
    dialer = integration_services(wire.lab.hass).get("endpoint_dialer")
    dialer.advertised_ip = lambda local, peer: PUBLIC if peer == remote else local
    legs = []

    async def read():
        raw = await asyncio.wait_for(read_sip_stream_message(reader), timeout=3)
        return sip.parse_message(raw)

    async def register(seq, authorization=""):
        headers = [("Via", f"SIP/2.0/TCP {remote}:{port};branch=z9hG4bK-remote-{seq};rport"),
                   ("From", f"<sip:{ACCOUNT}@localhost>;tag=remote"), ("To", f"<sip:{ACCOUNT}@localhost>"),
                   ("Call-ID", "remote-register"), ("CSeq", f"{seq} REGISTER"),
                   ("Contact", f"<sip:{ACCOUNT}@10.11.12.13:5060;transport=tcp>"), ("Expires", "120")]
        if authorization:
            headers.append(("Authorization", authorization))
        writer.write(sip.build_request("REGISTER", uri, headers))
        await writer.drain()

    try:
        await register(1)
        challenge = await read()
        assert challenge.status_code == 401
        auth = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=ACCOUNT, password=PASSWORD, method="REGISTER", uri=uri)
        await register(2, auth)
        replies = [await read(), await read()]
        assert any(item.status_code == 200 for item in replies)
        options = next(item for item in replies if item.method == "OPTIONS")
        writer.write(sip.build_uas_response(options, 200, "OK", to_tag="probe", body=PHONE_CAPABILITIES))
        await writer.drain()
        tcp, = (b for b in wire.registrar.registered_contacts(ACCOUNT) if b.transport == "TCP")
        async with asyncio.timeout(3):
            while tcp.capabilities is None:
                await asyncio.sleep(.01)
        entry = next(row for row in wire.registrar.roster_entries() if row.id == ACCOUNT)
        for binding in (tcp, udp):
            leg = dialer.prepare_outbound_leg(member=ACCOUNT, peers=[], roster_entries=[entry],
                local_name="Desk", uri_override=binding.contact_uri)
            assert leg is not None
            legs.append(leg)
        external, local = (leg.client for leg in legs)
        assert external.local_ip == local.local_ip == dialer.local_ip
        assert local.media_ip == dialer.local_ip
        assert external.media_ip == PUBLIC
        # The registered TCP flow remains authoritative even if DNS later changes.
        dialer.advertised_ip = lambda *_: "198.51.100.30"
        task = asyncio.create_task(external.invite(target=ACCOUNT, remote_host=remote,
            remote_sip_port=port, request_uri=tcp.contact_uri, timeout=3))
        invite = await read()
        assert_wire_address(invite, PUBLIC, wire.listener[1])
        audio = next(f for f in sdp.offered_pcm_formats(invite.body) if f.encoding == "L16")
        answer = sdp.build_answer_directional(remote, remote, 42000, audio, audio, remote_sdp=invite.body)
        writer.write(sip.build_uas_response(invite, 200, "OK", to_tag="phone",
            contact_uri=tcp.contact_uri, body=answer.encode()))
        await writer.drain()
        assert await task == "in_call"
        assert_wire_address(await read(), PUBLIC, wire.listener[1])
        current = external.dialog
        task = asyncio.create_task(external.async_prepare_video_reinvite(
            local_video_rtp_port=0, video_formats=(), session_refresh=True, timeout=2))
        reinvite = await read()
        assert reinvite.method == "INVITE"
        assert_wire_address(reinvite, PUBLIC, wire.listener[1])
        writer.write(sip.build_uas_response(reinvite, 200, "OK", to_tag="phone",
            contact_uri=tcp.contact_uri, body=answer.encode()))
        await writer.drain()
        updated = await task
        assert updated is not None and external.commit_prepared_reinvite(current, updated)
        assert_wire_address(await read(), PUBLIC, wire.listener[1])
        task = asyncio.create_task(external.terminate(timeout=2))
        bye = await read()
        assert bye.method == "BYE"
        assert_wire_address(bye, PUBLIC, wire.listener[1])
        writer.write(sip.build_uas_response(bye, 200, "OK", to_tag="phone"))
        await writer.drain()
        await task
    finally:
        for leg in legs:
            await leg.client.close()
            leg.ports.release()
        writer.close()
        await writer.wait_closed()
