"""Blind REFER adopts a mailbox or phone and retains the opposite wire leg."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
import math
import re
import socket
import struct

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_transfer import SipReferTarget
from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_RECEIVED
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDatagramQueueProtocol
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT

from .test_browser_logical_availability_ha import resources
from .test_native_blind_transfer_handoff_ha import until
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .test_udp_outbound_flow_ha import PASSWORD, register_caller
from .test_voicemail_ha import configured_tts_provider as configured_tts_provider

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("transferor", ["source", "destination"])
@pytest.mark.parametrize("destination,control", [
    ("voicemail", "refer"), ("phone", "refer"), ("busy", "refer"),
    ("parking", "refer"), ("parking", "service"),
])
async def test_accepted_refer_immediate_bye_keeps_opposite_audio_and_application(
    trunks, monkeypatch, tmp_path, transferor, destination, control, received_voice,
):
    lab, registry = trunks, trunks.calls
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    account = SipAccount("transfer-source", "Transfer source", PASSWORD)
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sync_registry_from_entry
    from custom_components.voip_stack.ha.configuration.store import sip_accounts
    entry = config_entry(lab.hass)
    _add_phone_subentry(lab.hass, entry, data={
        "kind": "sip_account", "name": account.display_name,
        "username": account.username, "password": account.password,
        "username_source": "user",
    }, title=account.display_name)
    sync_registry_from_entry(lab.hass, entry)
    source = lab.runtime.endpoints.by_username(account.username)
    assert source is not None and source.endpoint_id == account.username
    registrar.update_accounts(sip_accounts(lab.hass))
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    mailbox_id = "bedroom1"
    if destination == "voicemail":
        from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
        update_phone_subentry(lab.hass, entry, mailbox_id, {
            'voicemail': {'enabled': True, 'max_seconds': 5},
            'call_policy': {'always': {'kind': 'voicemail', 'target': mailbox_id}}})
    elif destination == "parking":
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
            "parking": {**entry.data["parking"], "enabled": True}})
    recording, accepted = asyncio.Event(), asyncio.Event()
    saved = asyncio.Queue()

    @callback
    def state(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def received(event):
        saved.put_nowait(event.data)

    remove_state = lab.hass.bus.async_listen(CALL_EVENT, state)
    remove_received = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, received)
    archive = await get_archive(lab.hass)
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media.bind(("127.0.0.2", 0))
    media.setblocking(False)
    caller = SipCallClient(local_ip="127.0.0.2", local_name=account.username,
        local_uri_user=account.username, local_sip_port=0, local_rtp_port=media.getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=20)],
        username=account.username, password=account.password)
    transfer = None
    delegated = []
    phone, target = lab.phones
    if destination == "busy":
        target.final_status = 486
    for peer in lab.phones:
        receive = peer.datagram_received

        def dispatch(raw, address, peer=peer, receive=receive):
            message = sip.parse_message(raw)
            if message.method == "REFER":
                delegated.append(message)
                headers = [(name, message.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
                peer.transport.sendto(sip.build_response(405, "Method Not Allowed", headers), address)
                return
            receive(raw, address)
            if message.method == "NOTIFY":
                peer.respond(message, address, 200)
            if peer is phone and message.status_code == 200 and message.header("CSeq") == "42 REFER":
                accepted.set()
                peer.remote_hangup(cseq=43)

        monkeypatch.setattr(peer, "datagram_received", dispatch)
    try:
        caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.2", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]

        listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
        from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
        await async_config_entry_updated(lab.hass, entry)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert registrar.accounts[account.username.casefold()].password == account.password
        await register_caller(lab, caller)
        assert registrar.registered_contacts(account.username)
        result = await caller.invite(target="bedroom0", remote_host=listener[0],
            remote_sip_port=listener[1], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        await until(lambda: bool(registry.sessions))
        original = registry.get_session(caller.dialog_ids.call_id)
        old_destination = registry.bridge_link_for(original.call_id)
        original_relay = registry.resource_for(original.call_id, "relay")
        assert original_relay is not None
        retained_media = (original_relay.right_media if transferor == "source" else original_relay.left_media)
        retained_identity = (retained_media, retained_media.stream.lease,
            retained_media.transport, retained_media.stream.rtp_socket.fileno(),
            retained_media.stream.rtcp_socket.fileno(), retained_media.sender)
        # These targets and PTs come from each peer's actual accepted SIP SDP,
        # independently of the registry's later ownership or side reversal.
        if transferor == "source":
            retained_socket = phone.rtp_socket
            retained_target = ("127.0.0.1", int(re.search(rb"m=audio (\d+)", phone.last_request.body)[1]))
            retained_pt = phone.payload_type
        else:
            retained_socket = media
            retained_target = (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port)
            retained_pt = caller.dialog.send_format.payload_type
        refer_to = f"sip:{'700' if destination == 'parking' else 'bedroom1'}@{listener[0]}:{listener[1]}"
        if control == "service":
            transferor_endpoint = source.endpoint_id if transferor == "source" else "bedroom0"
            lab.runtime.endpoints.update(transferor_endpoint, device_id="transferor-service")
            response = await lab.hass.services.async_call("voip_stack", "transfer", {
                "device_id": "transferor-service", "call_id": original.call_id,
                "destination": "700",
            }, blocking=True, return_response=True)
            assert response["success"] and response["call_id"] == original.call_id
        elif transferor == "source":
            send_request = caller._send_in_dialog_request

            async def send(method, **kwargs):
                response = await send_request(method, **kwargs)
                if method == "REFER" and response is not None and response.status_code == 200:
                    accepted.set()
                return response

            monkeypatch.setattr(caller, "_send_in_dialog_request", send)
            transfer = asyncio.create_task(caller.refer(SipReferTarget(refer_to)))
            await asyncio.wait_for(accepted.wait(), 3)
            await caller.terminate(timeout=2)
        else:
            invite = phone.last_request
            port = phone.transport.get_extra_info("sockname")[1]
            phone.transport.sendto(sip.build_request("REFER", str(sip.parse_sip_uri(invite.header("Contact"))), [
                ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-mailbox-transfer"),
                ("From", invite.header("To") + ";tag=bedroom"), ("To", invite.header("From")),
                ("Call-ID", invite.header("Call-ID")), ("CSeq", "42 REFER"),
                ("Refer-To", f"<{refer_to}>"), ("Contact", f"<sip:bedroom0@127.0.0.1:{port}>")]), phone.remote)
            await asyncio.wait_for(accepted.wait(), 3)
        if destination == "busy":
            # The operator already left. Check the three audible bursts on the
            # opposite phone, independently of the REFER notification.
            await until(lambda: not registry.sessions)
            bursts, quiet = [], True
            async with asyncio.timeout(3):
                while len(bursts) < 3 or bursts[-1] < 8:
                    raw = ((await phone.audio.get())[0] if transferor == "source"
                           else await lab.hass.loop.sock_recv(media, 2048))
                    packet = rtp.parse_packet(raw)
                    if packet.payload_type != retained_pt:
                        continue
                    if max(struct.unpack(">320h", packet.payload)) > 1000:
                        if not bursts or quiet:
                            bursts.append(0)
                        bursts[-1] += 1
                        quiet = False
                    else:
                        quiet = True
            assert len(bursts) == 3 and min(bursts) >= 8
            assert resources(lab)["call_scoped_quiescent"]
            return
        if destination == "parking":
            from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
            from custom_components.voip_stack.ha.composition.parking import get_parking_lot

            lot = get_parking_lot(lab.hass)
            await until(lambda: "701" in lot.calls)
            current = lot.calls["701"].session
            assert current is original and current.call_id == original.call_id
            parked = registry.resource_for(current.call_id, "parking")
            await until(lambda: parked.media is not None and parked.answered)
            assert parked.media.audio_leg is retained_media
            assert not target.invites
            retired_wire = original.call_id if transferor == "source" else old_destination
            assert retired_wire in current.retired_signaling_ids
            await EndpointTerminationHandler(lab.hass).handle(retired_wire, "remote_hangup")
            assert current.live and lot.calls["701"].session is current
            await lab.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
            }, blocking=True)
            assert not lot.calls
        if destination == "voicemail":
            await asyncio.wait_for(recording.wait(), 4)
            current = next(session for session in registry.sessions.values() if session.live and session.owner == "voicemail")
            assert not target.invites
        else:
            await asyncio.wait_for(target.answered.wait(), 4)
            await until(lambda: any(session.live and session.state == "in_call" and
                registry.bridge_link_for(session.call_id) not in {"", old_destination} for session in registry.sessions.values()))
            current = next(session for session in registry.sessions.values() if session.live and
                registry.bridge_link_for(session.call_id) not in {"", old_destination})
            replacement = registry.resource_for(current.call_id, "relay")
            assert retained_media in (replacement.left_media, replacement.right_media)
            assert (retained_media, retained_media.stream.lease,
                retained_media.transport, retained_media.stream.rtp_socket.fileno(),
                retained_media.stream.rtcp_socket.fileno(), retained_media.sender) == retained_identity
            await until(lambda: original_relay._stop_requested)
            assert original_relay._stop_requested
        if transfer is not None:
            assert (await asyncio.wait_for(transfer, 4)).accepted
        assert current is original
        assert current.call_id == original.call_id
        assert not delegated, "An internal destination must not depend on provider REFER support"
        samples = [round(8000 * math.sin(2 * math.pi * 450 * n / 16000)) for n in range(320)]
        network_pcm, local_pcm = struct.pack(">320h", *samples), struct.pack("<320h", *samples)
        for n in range(24):
            packet = rtp.RtpPacket(retained_pt, 100 + n, 32000 + 320 * n, 0x61626364, network_pcm)
            await lab.hass.loop.sock_sendto(retained_socket, rtp.build_packet(packet), retained_target)
            await asyncio.sleep(.02)
        if destination in {"phone", "parking"}:
            async with asyncio.timeout(3):
                while True:
                    raw, _ = await target.audio.get()
                    if rtp.parse_packet(raw).payload == network_pcm:
                        break
            # The control call must retain the reverse wire path too.
            reverse_target = ("127.0.0.1", int(re.search(rb"m=audio (\d+)", target.last_request.body)[1]))
            for n in range(4):
                packet = rtp.RtpPacket(target.payload_type, 200 + n, 64000 + 320 * n, 0x71727374, network_pcm)
                await lab.hass.loop.sock_sendto(target.rtp_socket, rtp.build_packet(packet), reverse_target)
                await asyncio.sleep(.02)
            async with asyncio.timeout(3):
                while True:
                    raw = ((await phone.audio.get())[0] if transferor == "source"
                           else await lab.hass.loop.sock_recv(media, 2048))
                    if rtp.parse_packet(raw).payload == network_pcm:
                        break
            target.remote_hangup(cseq=7)
        elif transferor == "source":
            phone.remote_hangup(cseq=7)
        else:
            await caller.terminate(timeout=2)
        if destination == "voicemail":
            deposited = await asyncio.wait_for(saved.get(), 4)
            assert deposited["mailbox_id"] == mailbox_id
            messages = archive.list(mailbox_id)
            assert len(messages) == 1 and messages[0]["id"] == deposited["message_id"]
            assert local_pcm * 8 in received_voice(archive, deposited["message_id"], mailbox_id)
        await until(lambda: not registry.sessions)
        assert resources(lab)["call_scoped_quiescent"]
        assert not registry.endpoint_claims_snapshot() and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        remove_state()
        remove_received()
        if transfer is not None:
            if not transfer.done():
                transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
        await caller.close()
        media.close()
