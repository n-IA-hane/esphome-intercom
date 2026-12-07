"""Camera intent uses real SIP exchanges and retains one call's media leases."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import json
import re
import socket
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.ha.directory import peer_snapshot
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_automation_originate_ha import lab as lab
from .native_document_test_inputs import begin_call, drain_tasks, register_documents, until
from tests.test_sip_capabilities_ha import CAPS as BASE_CAPS

# The independent receiver requests 10 ms without defining the HA receiver's quantum.
CAPS = BASE_CAPS + b"a=ptime:10\r\n"

pytestmark = pytest.mark.ha


async def bootstrap_camera_phone_configuration(lab):
    """Mirror canonical account/store setup before exercising persistent actions."""
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, phone_subentries, phone_subentry_data, sync_registry_from_entry
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _async_load_ha_softphone_store

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry,
        data={**entry.data, CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    identities = {endpoint.endpoint_id: endpoint.username or endpoint.name for endpoint in lab.runtime.endpoints.endpoints}
    saved = []
    for endpoint in tuple(lab.runtime.endpoints.endpoints):
        username = identities[endpoint.endpoint_id]
        data = {
            "endpoint_id": username, "kind": 'sip_account', "name": endpoint.name,
            "username": username, "password": "fixture-only", "extension": endpoint.extension,
            "send_video": endpoint.send_video, "video_enabled": True,
        }
        existing = next((row for row in phone_subentries(entry) if row.data.get("username") == username), None)
        if existing is None:
            subentry = _add_phone_subentry(lab.hass, entry, title=endpoint.name, data=data)
        else:
            data["password"] = existing.data["password"]
            lab.hass.config_entries.async_update_subentry(entry, existing, data={**existing.data, **data})
            subentry = entry.subentries[existing.subentry_id]
        saved.append((username, subentry))
    lab.runtime.endpoints.rekey_accounts(identities)
    sync_registry_from_entry(lab.hass, entry)
    for username, subentry in saved:
        async_ensure_endpoint_device(lab.hass, entry, lab.runtime.endpoints.require(username), lab.runtime.endpoints)
        await _async_load_ha_softphone_store(lab.hass, entry, endpoint_id=username,
                                            endpoint_data=phone_subentry_data(subentry))


def observe_camera_offers(monkeypatch, observations):
    """Record real admission and offer outcomes without replacing behavior."""
    from custom_components.voip_stack.ha.services import softphone_video_intent
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
    from custom_components.voip_stack.drivers.sip.sip_client_offers import SipLocalOffers

    prepare = SipLocalOffers.async_prepare_local_offer
    apply = softphone_video_intent.async_apply_send_video_intent

    async def observe_offer(client, **kwargs):
        outcome = await prepare(client, **kwargs)
        observations.append({"operation": "local_offer", "call_id": client.dialog_ids.call_id,
            "port": kwargs["local_video_rtp_port"], "direction": kwargs["video_direction"],
            "status": outcome.status, "blocked_by": outcome.blocked_by,
            "sip_status": outcome.sip_status, "sent": outcome.sent, "reason": outcome.reason})
        return outcome

    async def observe_intent(hass, endpoint_id, enabled, *, target):
        registry = require_runtime_data(hass).sip
        session = target.claim.session
        descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id)
        native = descriptor.get("native_video") if descriptor is not None else None
        record = {"operation": "camera_intent", "enabled": enabled,
            "call_id": session.call_id, "descriptor": descriptor is not None,
            "native": native is not None, "native_current": native.current if native is not None else None,
            "native_pending": descriptor.get("native_video_pending") if descriptor is not None else None}
        observations.append(record)
        result = await apply(hass, endpoint_id, enabled, target=target)
        record["accepted"] = result
        return result

    monkeypatch.setattr(SipLocalOffers, "async_prepare_local_offer", observe_offer)
    monkeypatch.setattr(softphone_video_intent, "async_apply_send_video_intent", observe_intent)


@pytest.mark.parametrize("initial_send", [False, True])
async def test_camera_intent_follows_connected_wire_dialog_and_releases_each_generation(lab, monkeypatch, tmp_path, hass_admin_user, initial_send):
    """Wire and ownership proof; no browser or synthetic RTP counter is used."""
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, socket.socket() as tcp:
        udp.bind(("127.0.0.1", 0))
        listener_port = udp.getsockname()[1]
        tcp.bind(("127.0.0.1", listener_port))
    lab.runtime.transport_config.update({
        "sip_port": listener_port, "sip_registrar_enabled": True,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True,
    })
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip

    source = PhoneEndpoint(endpoint_id="Camera caller", username='Camera caller', name="Camera caller", send_video=initial_send,
        kind=EndpointKind.SIP_ACCOUNT,
        capabilities=frozenset({"audio", "dtmf", "video"}))
    receiver = PhoneEndpoint(endpoint_id="camera-wire-receiver", name="Wire receiver",
        username="camera-wire-receiver", kind=EndpointKind.SIP_ACCOUNT)
    lab.runtime.endpoints.register(source)
    lab.runtime.endpoints.register(receiver)
    await bootstrap_camera_phone_configuration(lab)
    source = lab.runtime.endpoints.require('Camera caller')
    receiver = lab.runtime.endpoints.require('camera-wire-receiver')
    document_id = "camera-intent-source"
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    tasks = []
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    created_bindings = lab.runtime.ha_bindings is None
    if created_bindings:
        lab.runtime.ha_bindings = HaCardBindings(lab.hass, config_entry(lab.hass), lab.runtime,
            lambda identities: recompute_account_availability(lab.hass, identities))
    bindings = lab.runtime.ha_bindings
    assert not any(item.kind is EndpointKind.ESPHOME for item in lab.runtime.endpoints.endpoints)
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.enabled = True
    registrar.update_accounts([SipAccount(receiver.username, receiver.name, "fixture-only")])
    lab.hass.services.async_register("voip_stack", "set_send_video", voip_stack._handle_set_send_video_service)

    replies, acks = asyncio.Queue(), asyncio.Queue()
    options = asyncio.Event()
    requests = []
    peer_errors = []
    observations = []
    observe_camera_offers(monkeypatch, observations)

    class Receiver(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            try:
                message = sip.parse_message(raw)
                if message.is_response:
                    replies.put_nowait(message)
                    return
                via = re.sub(r";rport(?=;|$)", f";rport={address[1]}", message.header("Via"))
                via += f";received={address[0]}"
                headers = [("Via", via), *[(key, message.header(key)) for key in ("From", "Call-ID", "CSeq")]]
                to = message.header("To")
                headers.append(("To", to if ";tag=" in to else to + ";tag=wire-receiver"))
                body = b""
                if message.method == "OPTIONS":
                    body = CAPS
                    options.set()
                elif message.method in {"INVITE", "ACK", "BYE"}:
                    requests.append((message, address))
                    if message.method == "ACK":
                        acks.put_nowait(message)
                        return
                    if message.method == "INVITE":
                        receive = re.search(rb"a=rtpmap:(\d+) L16/48000(?:/1)?\r", message.body)[1].decode()
                        send = re.search(rb"a=rtpmap:(\d+) L16/16000(?:/1)?\r", message.body)[1].decode()
                        assert b"a=ptime:20\r\n" in message.body
                        video_offer = message.body.partition(b"m=video")[2]
                        video = (("m=video 35002 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=recvonly\r\n"
                            if b"a=sendrecv" in video_offer else
                            "m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=inactive\r\n")
                            if video_offer else "")
                        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Wire receiver\r\n"
                            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                            f"m=audio 35000 RTP/AVP {receive} {send}\r\n"
                            f"a=rtpmap:{receive} L16/48000/1\r\na=rtpmap:{send} L16/16000/1\r\n"
                            f"a=ptime:10\r\na=sendrecv\r\n{video}").encode()
                        port = self.transport.get_extra_info("sockname")[1]
                        headers.append(("Contact", f"<sip:{receiver.username}@127.0.0.1:{port};transport=udp>"))
                else:
                    return
                if body:
                    headers.append(("Content-Type", "application/sdp"))
                self.transport.sendto(sip.build_response(200, "OK", headers, body), address)
            except Exception as error:
                peer_errors.append(error)

    transport, _peer = await lab.hass.loop.create_datagram_endpoint(Receiver, local_addr=("127.0.0.1", 0))
    peer_port = transport.get_extra_info("sockname")[1]
    registration_uri = f"sip:127.0.0.1:{listener_port}"

    async def register(sequence, authorization=None):
        headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{peer_port};branch=z9hG4bK-camera-{sequence};rport"),
            ("From", f"<sip:{receiver.username}@127.0.0.1>;tag=camera-registration"),
            ("To", f"<sip:{receiver.username}@127.0.0.1>"), ("Call-ID", "camera-registration"),
            ("CSeq", f"{sequence} REGISTER"),
            ("Contact", f"<sip:{receiver.username}@127.0.0.1:{peer_port}>"),
            ("Expires", "60"), ("User-Agent", "Ordinary receiving phone")]
        if authorization:
            headers.append(("Authorization", authorization))
        transport.sendto(sip.build_request("REGISTER", registration_uri, headers), ("127.0.0.1", listener_port))
        async with asyncio.timeout(2):
            while True:
                reply = await replies.get()
                if reply.header("CSeq").endswith(" REGISTER"):
                    return reply

    async def action(name, **data):
        await lab.hass.services.async_call("voip_stack", name, {"device_id": source.device_id, **data},
            blocking=True, context=context)

    try:
        if created_bindings:
            await bindings.async_start()
        await bindings.async_set_popup_binding(hass_admin_user.id, 'camera-intent-source', source.endpoint_id, True)
        challenge = await register(1)
        assert challenge.status_code == 401
        authorization = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=receiver.username, password="fixture-only", method="REGISTER", uri=registration_uri)
        assert (await register(2, authorization)).status_code == 200
        await asyncio.wait_for(options.wait(), 2)
        async with asyncio.timeout(2):
            while registrar.registered_contacts(receiver.username)[0].capabilities is None:
                await asyncio.sleep(.01)
        from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
        await async_refresh_directory(lab.hass)
        lab.roster[:] = lab.runtime.directory.snapshot()
        call_ids = []
        for cycle in range(2):
            session, document, command = await begin_call(lab, source, receiver.username,
                document_id, context, tasks, send_video=initial_send)
            await command
            await until(lambda: session.answer_committed)
            initial_ack = await asyncio.wait_for(acks.get(), 2)
            call_id = initial_ack.header("Call-ID")
            call_ids.append(call_id)
            client = sip_calls.sip_client_for(lab.calls, call_id)
            assert client.dialog is not None and client.dialog.local_video_direction == ("sendonly" if initial_send else "inactive")
            assert document_audio_port(find_document_participant(session, source.endpoint_id)) is document.media.frame_audio
            from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
            from custom_components.voip_stack.ha.web.video_ws_view import _active_video_session
            effective = _active_video_session(lab.hass, source.endpoint_id,
                document_id=document_id, call_id=session.call_id)
            if initial_send:
                await until(lambda: _active_video_session(lab.hass, source.endpoint_id,
                    document_id=document_id, call_id=session.call_id) is not None)
                effective = _active_video_session(lab.hass, source.endpoint_id,
                    document_id=document_id, call_id=session.call_id)
                assert effective is not None
                assert effective.port.document_can_send and effective.descriptor["camera_send_authorized"]
            else:
                # This receive-only SIP peer has no video to send back, so two
                # receive-only offers yield no active video media session.
                assert effective is None
            # Generic account state has no client camera choice. The admitted
            # document retains the per-call intent proven by the real SIP offer.
            if cycle == 0:
                assert _ha_softphone_state(lab.hass, source.endpoint_id)["send_video"] is False
                document_video = document_video_port(find_document_participant(session, source.endpoint_id))
                assert bool(document_video and document_video.document_can_send) is initial_send
            assert client.dialog.send_format.sample_rate == 48000 and client.dialog.recv_format.sample_rate == 16000
            assert client.dialog.send_format.frame_ms == 10
            assert client.dialog.recv_format.frame_ms == 20
            audio_port = client.local_rtp_port
            audio_formats = (client.dialog.send_format, client.dialog.recv_format)
            owner = lab.calls.get_leg_media(session.call_id, client.dialog_ids.call_id)
            audio = owner.audio
            audio_identity = (audio, audio.stream, audio.stream.lease, audio.stream.rtp_socket,
                audio.stream.rtcp_socket, audio.sender)
            if cycle == 0:
                for step, (enabled, direction) in enumerate(((True, "sendonly"), (False, "inactive"), (True, "sendonly"))):
                    previous_dialog, before_requests = client.dialog, len(requests)
                    await action("set_send_video", send_video=enabled)
                    if step == 0 and not initial_send:
                        # The peer did not accept a sending direction on the
                        # initial call. Enabling it requires one real offer.
                        ack = await asyncio.wait_for(acks.get(), 2)
                        assert ack.header("Call-ID") == call_id
                        assert len(requests) == before_requests + 2
                    else:
                        # Consent changes keep the peer's accepted contract.
                        assert client.dialog is previous_dialog
                        assert len(requests) == before_requests and acks.empty()
                    assert client.dialog.call_id == call_id and client.dialog.local_video_direction == "sendonly"
                    frame_video = document_video_port(find_document_participant(session, source.endpoint_id))
                    assert frame_video is not None and frame_video.direction == direction
                    assert frame_video.document_can_send is enabled and not frame_video.document_can_receive
                    assert client.local_rtp_port == audio_port
                    assert (client.dialog.send_format, client.dialog.recv_format) == audio_formats
                    assert (owner.audio, audio.stream, audio.stream.lease, audio.stream.rtp_socket,
                        audio.stream.rtcp_socket, audio.sender) == audio_identity
                    assert owner.video is not None and owner.video.attachment.current
                    assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == {audio.local_port, owner.video.local_port}
            await action("hangup", call_id=session.call_id)
            assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
            assert not peer_errors
        assert call_ids[0] != call_ids[1]
        observed = [(request.method, request.header("Call-ID")) for request, _address in requests]
        assert [method for method, _call in observed] == ["INVITE", "ACK"] * (1 if initial_send else 2) + ["BYE", "INVITE", "ACK", "BYE"]
        trace = [{"method": request.method, "call_id": request.header("Call-ID"),
                  "cseq": request.header("CSeq"), "via": request.header("Via"), "source": list(address)}
                 for request, address in requests]
        (tmp_path / "udp-dialog-trace.json").write_text(json.dumps(trace, indent=2))
        for selected_call_id in call_ids:
            dialog_requests = [(request, address) for request, address in requests
                               if request.header("Call-ID") == selected_call_id]
            assert len({address for _request, address in dialog_requests}) == 1
            assert {request.method for request, _address in dialog_requests} == {"INVITE", "ACK", "BYE"}
            for request, address in dialog_requests:
                sent_by = request.header("Via").split(";", 1)[0].split()[-1]
                # Both are live owners in this fixture: the standard HA UDP
                # listener authenticated REGISTER; this call's socket received
                # its rport responses and retained the same tuple throughout.
                assert int(sent_by.rsplit(":", 1)[1]) in {listener_port, address[1]}
                assert ";rport" in request.header("Via")
        first = [request for request, _address in requests if request.method == "INVITE" and request.header("Call-ID") == call_ids[0]]
        assert [int(request.header("CSeq").split()[0]) for request in first] == sorted({int(request.header("CSeq").split()[0]) for request in first})
        assert len({re.search(rb"m=audio (\d+)", request.body)[1] for request in first}) == 1
    finally:
        (tmp_path / "camera-offer-outcomes.json").write_text(json.dumps({
            "operations": observations,
            "wire": [{"method": request.method, "call_id": request.header("Call-ID"),
                "cseq": request.header("CSeq"), "source": list(address),
                "body": request.body.decode(errors="replace")} for request, address in requests],
            "peer_errors": [repr(error) for error in peer_errors],
        }, indent=2))
        from custom_components.voip_stack.pbx.call.termination import TerminationIntent
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await drain_tasks(tasks)
        lab.runtime.browser_documents.close()
        if created_bindings:
            await bindings.async_close()
            lab.runtime.ha_bindings = None
        else:
            await bindings.async_set_popup_binding(hass_admin_user.id, 'camera-intent-source', source.endpoint_id, False)
        transport.close()
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
