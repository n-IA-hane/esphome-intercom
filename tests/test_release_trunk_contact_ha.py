"""A remote PBX can reach a trunk call through HA's advertised TCP Contact."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.phases import LegPhase
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.sip.signaling import configure_local_contact
from custom_components.voip_stack.drivers.sip.sip_tcp_io import read_sip_stream_message
from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient, SipTrunkConfig
from custom_components.voip_stack.drivers.sip.trunk_signaling import reuse_registered_trunk_flow
from . import test_trunk_calls_ha as trunk_fixtures

trunks, lab = trunk_fixtures.trunks, trunk_fixtures.lab

pytestmark = [pytest.mark.ha, pytest.mark.integration]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("retired_owner", [False, True], ids=("active", "retired_after_event_release"))
async def test_static_tcp_trunk_bye_arrives_on_a_new_connection_to_stable_contact(trunks, retired_owner):
    lab = trunks
    requests, writers, tasks = [], [], set()
    async def remote_pbx(reader, writer):
        writers.append(writer)
        tasks.add(asyncio.current_task())
        try:
            while raw := await read_sip_stream_message(reader):
                request = sip.parse_message(raw)
                requests.append(request)
                if request.method == "ACK":
                    continue
                writer.write(sip.build_uas_response(request, 200, "OK", to_tag="remote-pbx",
                    contact_uri=f"sip:remote@127.0.0.1:{writer.get_extra_info('sockname')[1]};transport=tcp",
                    body=request.body if request.method == "INVITE" else b""))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            tasks.discard(asyncio.current_task())
    server = await asyncio.start_server(remote_pbx, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    manager = _integration_services(lab.hass).get("udp_listener")
    trunk = SipTrunkClient(config=SipTrunkConfig(options_interval=30, enabled=True, register=False, transport="tcp",
        server="127.0.0.1", port=port, domain="test", username="line", auth_username="", password="",
        expires=300, allowed_ips=("127.0.0.1",)), local_ip="127.0.0.1", local_sip_port=manager.port)
    client = SipCallClient(local_ip="127.0.0.1", local_name="line", local_sip_port=manager.port,
        local_rtp_port=41000, signaling_transport="TCP")
    configure_local_contact(lab.hass, client)
    reuse_registered_trunk_flow(trunk, client)
    ending = session = None
    try:
        assert await client.invite(target="remote", remote_host="127.0.0.1", remote_sip_port=port, timeout=2) == "in_call"
        invite = next(request for request in requests if request.method == "INVITE")
        contact = sip.parse_sip_uri(invite.header("Contact"))
        methods = _integration_services(lab.hass).get("sip_application")
        if retired_owner:
            session = lab.calls.upsert(client.dialog_ids.call_id, state="in_call")
            sip_calls.attach_sip_client(lab.calls, session.call_id, client.dialog_ids.call_id,
                client, state="in_call")
            leg = sip_calls.client_leg_for(lab.calls, client)
            assert leg is not None and sip_calls.sip_client_for(lab.calls, leg.sip_call_id) is client
            # Finishing the last REFER event usage removes that auxiliary
            # routing owner while the INVITE dialog remains alive.
            usage = client._event_dialog(client.dialog)
            assert id(client) in methods.event_clients
            client._release_event_dialog(usage.key.call_id)
            assert id(client) not in methods.event_clients
            assert not client._event_dialogs and not client._outside_refer
            lab.calls.retire_leg(session.call_id, leg,
                endpoint_id=leg.endpoint_id, generation=session.generation)
            assert leg.phase is LegPhase.CLOSING
            assert sip_calls.sip_client_for(lab.calls, leg.sip_call_id) is None
            assert sip_calls.client_leg_for(lab.calls, client) is leg
        ending = asyncio.create_task(client.wait_for_dialog_termination(timeout=2))
        # This connection belongs to the peer, not to SipCallClient's outgoing
        # stream. HA's normal listener must find the existing dialog owner.
        reader, writer = await asyncio.open_connection(contact.host, contact.port)
        writers.append(writer)
        def bye(sequence, *, remote_tag="remote-pbx", local_tag=None):
            destination = invite.header("From")
            if local_tag is not None:
                destination = destination.replace(";tag=" + client.dialog_ids.local_tag,
                    ";tag=" + local_tag)
            return sip.build_request("BYE", str(contact), [
                ("Via", f"SIP/2.0/TCP 127.0.0.1:{port};branch=z9hG4bK-new-flow-{sequence}"),
                ("From", invite.header("To") + ";tag=" + remote_tag), ("To", destination),
                ("Call-ID", invite.header("Call-ID")), ("CSeq", f"{sequence} BYE")])

        if retired_owner:
            dialog = client.dialog
            peer = writer.get_extra_info("sockname")
            for sequence, tags in ((3, {"remote_tag": "foreign-remote"}),
                                   (4, {"local_tag": "foreign-local"})):
                forged = bye(sequence, **tags)
                assert not methods.known_control(sip.parse_message(forged), peer, "TCP")
                writer.write(forged)
                await writer.drain()
                rejected = sip.parse_message(await asyncio.wait_for(read_sip_stream_message(reader), 2))
                assert rejected.status_code == 481 and rejected.header("CSeq") == f"{sequence} BYE"
                assert client.dialog is dialog and not ending.done()
                assert sip_calls.client_leg_for(lab.calls, client) is leg
            assert methods.known_control(sip.parse_message(bye(5)), peer, "TCP")
        writer.write(bye(5))
        await writer.drain()
        response = sip.parse_message(await asyncio.wait_for(read_sip_stream_message(reader), 2))
        assert response.status_code == 200 and response.header("CSeq") == "5 BYE"
        assert await ending == "remote_hangup"
        assert contact.port == manager.port
        if retired_owner:
            assert session.legs[leg.leg_id] is leg and leg.phase is LegPhase.CLOSING
            assert sip_calls.sip_client_for(lab.calls, leg.sip_call_id) is None
            assert sip_calls.client_leg_for(lab.calls, client) is leg
    finally:
        if session is not None:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
        await client.close()
        if ending is not None:
            ending.cancel()
            await asyncio.gather(ending, return_exceptions=True)
        for writer in writers:
            writer.close()
            await writer.wait_closed()
        if tasks:
            await asyncio.gather(*tuple(tasks))
        server.close()
        await server.wait_closed()
