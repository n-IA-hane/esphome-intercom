"""A real incoming REFER retains the existing browser call and media owner."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
from collections import defaultdict
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .test_automation_originate_ha import assert_call_resources_released
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha


@pytest.fixture
async def call_events(hass):
    events = []
    account_offers = defaultdict(asyncio.Event)

    @callback
    def capture(event):
        data = event.data
        events.append(data)
        if data.get("event_type") == "account_offered":
            account_offers[data["call_id"], data["dest_account_username"]].set()

    unsubscribe = hass.bus.async_listen(CALL_EVENT, capture)
    try:
        yield events, account_offers
    finally:
        unsubscribe()


async def wait_for(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


async def browser_call_setup(lab, monkeypatch):
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from .native_document_test_inputs import register_documents

    if not hasattr(lab, "browser_context"):
        user = await lab.hass.auth.async_create_user("Retained document owner",
            group_ids=[GROUP_ID_ADMIN])
        phones = tuple(PhoneEndpoint(name, name, EndpointKind.BROWSER, username=name,
            device_id="device-" + name, availability="available",
            capabilities=frozenset({"audio", "dtmf"})) for name in ("retained", "destination"))
        lab.browser_context = await register_documents(lab, phones, user,
            ("retained-owner", "destination-owner"))
        lab.browser_tasks, lab.browser_audio = [], {}
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    for phone in ("bedroom0", "bedroom1"):
        lab.runtime.endpoints.update(phone, availability="available")
    return lab


async def browser_call(lab, monkeypatch, *, destination="bedroom0"):
    from .native_document_test_inputs import begin_call

    await browser_call_setup(lab, monkeypatch)
    session, audio, command = await begin_call(lab,
        lab.runtime.endpoints.require("retained"), destination, "retained-owner",
        lab.browser_context, lab.browser_tasks)
    lab.browser_audio["retained"] = audio
    await command
    await wait_for(lambda: session.state == "in_call")
    return session



async def answer_browser(lab, session, endpoint_id, *, document_id=None):
    from .native_document_test_inputs import answer_call
    document_id = document_id or endpoint_id + "-owner"
    audio = await answer_call(lab, session, lab.runtime.endpoints.require(endpoint_id),
        document_id, lab.browser_context, lab.browser_tasks)
    lab.browser_audio[endpoint_id] = audio
    return audio


def send_refer(lab, target, *, sequence=42, peer_index=0):
    peer = lab.phones[peer_index]
    invite = peer.last_request
    port = peer.transport.get_extra_info("sockname")[1]
    peer.transport.sendto(sip.build_request("REFER", sip.parse_sip_uri(invite.header("Contact")), [
        ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-retained-refer-{sequence}"),
        ("From", invite.header("To") + ";tag=bedroom"), ("To", invite.header("From")),
        ("Call-ID", invite.header("Call-ID")), ("CSeq", f"{sequence} REFER"),
        ("Refer-To", f"<{target}>"), ("Contact", f"<sip:bedroom0@127.0.0.1:{port}>"),
    ]), peer.remote)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("target_kind", ["browser", "sip"])
@pytest.mark.parametrize("outcome", ["answer", "decline", "cancel"])
async def test_blind_refer_keeps_browser_and_waits_for_native_destination_answer(trunks, monkeypatch, call_events, target_kind, outcome):
    lab = trunks
    events, account_offers = call_events
    session = await browser_call(lab, monkeypatch)
    source = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id))
    original = lab.phones[0].datagram_received

    def receive(raw, address):
        message = sip.parse_message(raw)
        original(raw, address)
        if message.method == "NOTIFY":
            lab.phones[0].respond(message, address, 200)

    monkeypatch.setattr(lab.phones[0], "datagram_received", receive)
    lab.phones[1].auto_answer = False
    target = "destination" if target_kind == "browser" else "bedroom1"
    send_refer(lab, f"sip:{target}@127.0.0.1:{lab.runtime.transport_config['sip_port']}")
    await wait_for(lambda: any(m.method == "NOTIFY" and b"SIP/2.0 100" in m.body for m in lab.phones[0].requests))
    await wait_for(lambda: lab.runtime.endpoints.require("destination").active_call_id
                   if target_kind == "browser" else lab.phones[1].invited.is_set())
    assert session.live and not lab.phones[0].bye.is_set()
    assert sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id)) is source
    if target_kind == "browser":
        await asyncio.wait_for(account_offers[session.call_id, target].wait(), 5)
        offered = [event for event in events if event.get("endpoint_id") == "destination"
            and event.get("call_id") == session.call_id]
        assert sorted((event["event_type"], event["state"]) for event in offered) == [
            ("account_offered", "ringing"), ("ringing", "ringing"),
        ]
        assert all(event["generation"] == session.generation for event in offered)
        account_offer = next(event for event in offered if event["event_type"] == "account_offered")
        assert account_offer["dest_account_username"] == target
        assert account_offer["direction"] == "incoming"
    if outcome == "cancel":
        transaction = source._incoming_refer_task
        transaction.cancel()
        await asyncio.gather(transaction, return_exceptions=True)
    elif target_kind == "browser":
        if outcome == "answer":
            await answer_browser(lab, session, "destination")
        else:
            await lab.hass.services.async_call("voip_stack", "decline", {
                "device_id": "device-destination", "call_id": session.call_id,
            }, blocking=True, context=lab.browser_context)
    else:
        lab.phones[1].final_status = 200 if outcome == "answer" else 486
        lab.phones[1].answer()
    if outcome != "answer":
        await wait_for(lambda: source._incoming_refer_task is None)
        assert session.live and session.state == "in_call" and session.control.application is None
        assert source.dialog is not None and not lab.phones[0].bye.is_set()
        assert sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id)) is source
        assert not lab.runtime.endpoints.require("destination").active_call_id
        if target_kind == "browser" and outcome == "cancel":
            await asyncio.sleep(0)
            terminal = [event for event in events if event.get("endpoint_id") == "destination"
                and event.get("call_id") == session.call_id and event.get("terminal_reason")]
            assert len(terminal) == 1
            assert terminal[0]["reason"] == terminal[0]["terminal_reason"] == "cancelled"
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-retained", "call_id": session.call_id,
        }, blocking=True)
        await wait_for(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
        return
    await wait_for(lambda: any(m.method == "NOTIFY" and b"SIP/2.0 200" in m.body for m in lab.phones[0].requests))
    await wait_for(lab.phones[0].bye.is_set)
    assert lab.calls.get_session(session.call_id) is session and session.live
    assert lab.runtime.endpoints.require("retained").active_call_id == session.call_id
    assert lab.runtime.endpoints.require("destination" if target_kind == "browser" else "bedroom1").active_call_id == session.call_id
    assert source._incoming_refer_task is None
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-retained", "call_id": session.call_id,
    }, blocking=True)
    await wait_for(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
    reused = await browser_call(lab, monkeypatch)
    reused_id = reused.call_id
    assert reused_id != session.call_id
    await wait_for(lambda: lab.calls.get_session(reused_id).state == "in_call")
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-retained", "call_id": reused_id,
    }, blocking=True)
    await wait_for(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.fixture
async def retained_browser_worker(trunks, monkeypatch):
    from types import SimpleNamespace
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio
    lab = trunks
    session = await browser_call(lab, monkeypatch)
    state = SimpleNamespace(lab=lab, call_id=session.call_id, session=session, tasks=[])
    try:
        state.active, state.browser = await attach_recipient_audio(state,
            lab.runtime.endpoints.require("retained"), client_id="retained-owner")
        yield state
    finally:
        for task in state.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*state.tasks, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("target_kind", ["browser", "sip"])
async def test_initial_uas_browser_answer_retires_only_its_actual_sip_participant(
    trunks, monkeypatch, target_kind,
):
    from custom_components.voip_stack.core.sip_transfer import SipReferTarget
    from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
    from types import SimpleNamespace
    from .test_local_redirect_ha import _source
    from . import test_udp_outbound_flow_ha as udp_wire

    lab = await browser_call_setup(trunks, monkeypatch)
    caller, audio = await _source(lab)
    transfer = None
    try:
        port = lab.runtime.transport_config["sip_port"]
        # This source is a SIP phone exercising authenticated REFER. The
        # browser participants use only the HA answer service and document ID.
        async def receive_registration(_method=None, *, status=None):
            async with asyncio.timeout(2):
                while True:
                    raw, address = await caller.queue.get()
                    message = sip.parse_message(raw)
                    if message.method == "OPTIONS":
                        caller._send_response_to_request(message, *address, 200, "OK")
                    elif message.is_response and (status is None or message.status_code == status):
                        return message, address

        peer = SimpleNamespace(address=("127.0.0.2", caller.local_sip_port),
            transport=caller.transport, receive=receive_registration)
        monkeypatch.setattr(udp_wire, "PASSWORD", caller.password)
        await udp_wire.register_phone(SimpleNamespace(a=peer, lab=lab,
            registrar=_integration_services(lab.hass).get("registrar"), listener=("127.0.0.1", port)),
            username=caller.username, outbound=False, discover=False)
        assert await caller.invite(target="retained", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        await answer_browser(lab, session, "retained")
        assert await caller.wait_for_final(timeout=3) == "in_call"
        source = session.legs[call_id]
        browser = session.legs["browser:retained"]
        source_media = lab.calls.get_leg_media(call_id, call_id)
        assert source.dialog is None and source.media is source_media
        assert source.role == "caller" and source_media.audio is not None
        token = session.token
        destination = "destination" if target_kind == "browser" else "bedroom1"
        lab.phones[1].auto_answer = False
        transfer = asyncio.create_task(caller.refer(
            SipReferTarget(f"sip:{destination}@127.0.0.1:{port}"), timeout=5))
        await wait_for(lambda: transfer.done() or (
            lab.runtime.endpoints.require(destination).active_call_id == call_id
            if target_kind == "browser" else lab.phones[1].invited.is_set()))
        assert not transfer.done(), transfer.result()
        assert not source.closed and caller.dialog is not None
        assert session.legs[source.leg_id] is source and session.legs[browser.leg_id] is browser
        target_participant = None
        if target_kind == "browser":
            await answer_browser(lab, session, "destination")
            target_participant = find_document_participant(session, "destination")
        else:
            lab.phones[1].answer()
        result = await transfer
        assert result.accepted and result.status == 200, result
        await wait_for(lambda: source.closed and caller.dialog is None)
        assert lab.calls.get_session(call_id) is session and session.owns(token)
        assert session.call_id in session.retired_signaling_ids
        assert source.leg_id not in session.legs and source_media.closed
        assert session.legs[browser.leg_id] is browser and not browser.closed
        assert browser.media_client_id == "retained-owner"
        if target_participant is not None:
            assert session.legs[target_participant.leg_id] is target_participant
            assert not target_participant.closed and target_participant.media_client_id == "destination-owner"
        assert lab.runtime.endpoints.require("retained").active_call_id == call_id
        assert lab.runtime.endpoints.require(destination).active_call_id == call_id
        await EndpointTerminationHandler(lab.hass).handle(call_id, "remote_hangup")
        assert session.live
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-retained", "call_id": call_id,
        }, blocking=True)
        await wait_for(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        if transfer is not None and not transfer.done():
            transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
        await caller.close()
        audio.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_blind_refer_browser_publication_failure_restores_source_and_document_ports(retained_browser_worker, monkeypatch):
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from homeassistant.exceptions import ServiceValidationError

    state = retained_browser_worker
    lab, session = state.lab, state.session
    source = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id))
    original_dialog = source.dialog
    original_leg = session.legs[source.dialog_ids.call_id]
    owner = lab.calls.get_leg_media(session.call_id, source.dialog_ids.call_id)
    audio = owner.audio
    identity = (audio, audio.sender, audio.stream.rtp_socket.fileno(),
        audio.stream.rtcp_socket.fileno(), audio.stream.lease, audio.attachment)
    descriptor = browser_media_descriptor(lab.calls, session.call_id, "retained",
        document_id="retained-owner")
    retained = find_document_participant(session, "retained", media_client_id="retained-owner")
    frames, document = state.active.frame_audio, state.active.frame_audio.document
    grant = session.controllers.document_grant_for(retained.leg_id)
    previous_connection = lab.calls.resource_for(session.call_id, "relay")
    ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    previous_session = lab.calls.get_session(session.call_id)
    receive = lab.phones[0].datagram_received

    def acknowledge(raw, address):
        message = sip.parse_message(raw)
        receive(raw, address)
        if message.method == "NOTIFY":
            lab.phones[0].respond(message, address, 200)

    monkeypatch.setattr(lab.phones[0], "datagram_received", acknowledge)
    snapshot = lab.calls._state_snapshot
    failed = []

    def fail_publication(candidate):
        connection = lab.calls.resource_for(session.call_id, "relay")
        if candidate is session and connection is not previous_connection and not failed:
            assert connection is not None
            failed.append(connection)
            raise RuntimeError("injected local browser publication failure")
        return snapshot(candidate)

    target = f"sip:destination@127.0.0.1:{lab.runtime.transport_config['sip_port']}"
    with monkeypatch.context() as fault:
        fault.setattr(lab.calls, "_state_snapshot", fail_publication)
        send_refer(lab, target)
        await wait_for(lambda: lab.runtime.endpoints.require("destination").active_call_id == session.call_id)
        with pytest.raises(ServiceValidationError, match="offer was not adopted"):
            await answer_browser(lab, session, "destination")
        await wait_for(lambda: source._incoming_refer_task is None)
        notifications = [message.body for message in lab.phones[0].requests if message.method == "NOTIFY"]
        assert notifications[-1].startswith(b"SIP/2.0 503"), notifications
    assert failed and lab.calls.get_session(session.call_id) is previous_session
    assert session.live and session.control.application is None and session.state == "in_call"
    assert source.dialog is original_dialog and not lab.phones[0].bye.is_set()
    assert session.legs[source.dialog_ids.call_id] is original_leg and not original_leg.closed
    assert browser_media_descriptor(lab.calls, session.call_id, "retained",
        document_id="retained-owner") is descriptor
    assert state.active.frame_audio is frames and frames.document is document and document.current
    assert session.controllers.document_grant_for(retained.leg_id) is grant
    assert lab.calls.resource_for(session.call_id, "relay") is previous_connection
    assert not lab.runtime.endpoints.require("destination").active_call_id
    assert lab.runtime.rtp_port_pool.snapshot().used_ports == ports
    assert (audio, audio.sender, audio.stream.rtp_socket.fileno(),
        audio.stream.rtcp_socket.fileno(), audio.stream.lease, audio.attachment) == identity
    assert identity[-1].current and not identity[-2].released
    assert not state.tasks[-1].done() and not state.browser.closed
    import struct
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.core import rtp
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    browser_format = parse_audio_format_token(state.browser.json[0]["tx_format"])
    wire = audio.contract.recv_format
    samples = wire.audio_format.nominal_frame_samples
    assert wire.encoding == "L16"
    for index in range(12):
        state.browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=audio_ws.encode_audio_frame(struct.pack(f"<{browser_format.nominal_frame_samples}h",
                *([3911] * browser_format.nominal_frame_samples)))))
        packet = rtp.build_packet(rtp.RtpPacket(wire.payload_type, 100 + index,
            index * samples, 517, struct.pack(f">{samples}h", *([7711] * samples))))
        await lab.hass.loop.sock_sendto(lab.phones[0].rtp_socket, packet,
            ("127.0.0.1", audio.local_port))
        await asyncio.sleep(browser_format.frame_ms / 1000)
    received, sent = [], []
    while not state.browser.audio.empty():
        frame = audio_ws.decode_audio_frame(state.browser.audio.get_nowait())
        received.extend(struct.unpack(f"<{len(frame) // 2}h", frame))
    while not lab.phones[0].audio.empty():
        packet = rtp.parse_packet(lab.phones[0].audio.get_nowait()[0])
        sent.extend(struct.unpack(f">{len(packet.payload) // 2}h", packet.payload))
    assert any(abs(value - 7711) <= 2 for value in received)
    assert any(abs(value - 3911) <= 2 for value in sent)
    send_refer(lab, target, sequence=43)
    await wait_for(lambda: lab.runtime.endpoints.require("destination").active_call_id == session.call_id)
    await answer_browser(lab, session, "destination")
    await wait_for(lambda: any(message.method == "NOTIFY" and b"SIP/2.0 200" in message.body
        for message in lab.phones[0].requests) and lab.phones[0].bye.is_set())
    assert session.live and session.control.application is None
    assert find_document_participant(session, "retained", media_client_id="retained-owner") is retained
    destination = find_document_participant(session, "destination", media_client_id="destination-owner")
    assert destination is not None and destination.driver.current()
    assert state.active.frame_audio is frames and frames.document is document and document.current
    assert session.controllers.document_grant_for(retained.leg_id) is grant
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-retained", "call_id": session.call_id,
    }, blocking=True)
    await wait_for(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("origin,target_kind", [("browser", "browser"), ("browser", "sip"), ("sip", "browser")])
async def test_attended_refer_reuses_answered_consultation(registered_phones, trunks, monkeypatch, origin, target_kind):
    lab = trunks
    operator = registered_phones[0]
    if origin == "browser":
        # The independent registered operator receives the retained browser call.
        session = await browser_call(lab, monkeypatch, destination="transfer_a")
    else:
        await browser_call_setup(lab, monkeypatch)
        await asyncio.to_thread(registered_phones[1].dial, "transfer_a")
        await wait_for(lambda: lab.runtime.endpoints.require("transfer_a").active_call_id)
        session = lab.calls.get_session(lab.runtime.endpoints.require("transfer_a").active_call_id)
        await wait_for(lambda: session.state == "in_call")
    await asyncio.to_thread(operator.wait_for, "Call established", 5)
    from custom_components.voip_stack.ha.sip import transfer as call_transfer
    results = []
    execute = call_transfer.async_transfer_target
    async def observe(runtime, call_id, request, **kwargs):
        result = await execute(runtime, call_id, request, **kwargs)
        consult = runtime.sip.get_session(request.replaces.call_id) if request.replaces else None
        results.append((request, result, None if consult is None else (dict(consult.metadata),
            runtime.sip.bridge_link_for(consult.call_id),
            type(runtime.sip.resource_for(consult.call_id, "relay")).__name__)))
        return result
    monkeypatch.setattr(call_transfer, "async_transfer_target", observe)
    original_id = session.call_id
    target = "destination" if target_kind == "browser" else "transfer_c"
    before = len(operator.read())
    await asyncio.to_thread(operator.command, f"/atransferstart sip:{target}@127.0.0.1:{lab.runtime.transport_config['sip_port']}")
    if target_kind == "browser":
        await wait_for(lambda: lab.runtime.endpoints.require("destination").active_call_id)
        consult_id = lab.runtime.endpoints.require("destination").active_call_id
        await answer_browser(lab, lab.calls.get_session(consult_id), "destination")
    else:
        await wait_for(lambda: lab.runtime.endpoints.require("transfer_c").active_call_id)
        consult_id = lab.runtime.endpoints.require("transfer_c").active_call_id
    await wait_for(lambda: "Call established" in operator.read()[before:])
    consultation = lab.calls.get_session(consult_id)
    destination_wire_id = lab.calls.bridge_link_for(consult_id)
    destination_client = sip_calls.sip_client_for(lab.calls, destination_wire_id)
    destination_relay = lab.calls.resource_for(consult_id, "relay")
    if target_kind == "sip":
        destination_owner = lab.calls.get_leg_media(consult_id, destination_wire_id)
        destination_audio = destination_owner.audio
        destination_identity = (destination_owner, destination_audio, destination_audio.sender,
            destination_audio.stream.rtp_socket, destination_audio.stream.rtcp_socket,
            destination_audio.stream.lease)
    if origin == "sip":
        from dataclasses import replace
        from custom_components.voip_stack.ha.sip.replaces import prepare_replacement
        from custom_components.voip_stack.ha.sip.replaces import prepare_replacement_grant
        from custom_components.voip_stack.core.sip_transfer import SipReferTarget, SipReplaces
        manager = _integration_services(lab.hass).get("udp_listener")
        dialog = next(endpoint.active_dialogs[consult_id] for endpoint in manager._dialog_endpoints()
                      if consult_id in endpoint.active_dialogs)
        key = SipReplaces(consult_id, dialog.to_tag, sip.extract_tag(dialog.request.header("From")))
        referrer = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(original_id))
        grant = prepare_replacement_grant(lab.runtime, original_id, SipReferTarget("sip:destination@127.0.0.1", key), referrer)
        from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
        original_media = browser_media_descriptor(lab.calls, consult_id, "destination",
            document_id="destination-owner")
        prepared = await prepare_replacement(lab.hass, replace(dialog.invite,
            call_id="aborted-browser-replacement", replaces=key, caller="transfer_b",
            identified_source_endpoint_id="transfer_b"), "127.0.0.1")
        assert prepared.status == 200
        await prepared.rollback()
        await prepared.rollback()
        assert session.live and consultation.live
        assert browser_media_descriptor(lab.calls, consult_id, "destination",
            document_id="destination-owner") is original_media
        assert lab.runtime.endpoints.require("destination").active_call_id == consult_id
        assert lab.runtime.endpoints.require("transfer_b").active_call_id == original_id
        assert not grant.current() and not lab.calls.get_session("aborted-browser-replacement")
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    events = []
    remove = lab.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(dict(event.data)))
    try:
        await asyncio.to_thread(operator.command, "/atransferexec")
        try:
            await wait_for(lambda: len(lab.calls.sessions) == 1
                           and not lab.runtime.endpoints.require("transfer_a").active_call_id)
        except TimeoutError:
            pytest.fail(f"REFER results={results}; operator={operator.read()[-2200:]}")
        remaining = next(iter(lab.calls.sessions.values()))
        assert remaining.live and remaining.state == "in_call"
        assert lab.runtime.endpoints.require(target).active_call_id == remaining.call_id
        if origin == "browser":
            assert remaining is session and remaining.call_id == original_id
            assert lab.runtime.endpoints.require("retained").active_call_id == original_id
        else:
            assert remaining is session and remaining.call_id == original_id
            assert lab.runtime.endpoints.require("transfer_b").active_call_id == remaining.call_id
        assert consultation.absorbed_into_call_id == original_id
        assert consult_id in remaining.absorbed_call_ids
        if target_kind == "sip":
            assert sip_calls.sip_client_for(lab.calls, destination_wire_id) is destination_client
            current_connection = lab.calls.resource_for(remaining.call_id, "relay")
            assert current_connection is not destination_relay
            current_owner = lab.calls.get_leg_media(remaining.call_id, destination_wire_id)
            current_audio = current_owner.audio
            assert (current_owner, current_audio, current_audio.sender,
                current_audio.stream.rtp_socket, current_audio.stream.rtcp_socket,
                current_audio.stream.lease) == destination_identity
            assert current_connection.audio_leg is current_audio
            assert not current_audio.closed and not current_audio.stream.lease.released
            assert registered_phones[2].read().count("Call established") == 1
        else:
            assert not [event for event in events if event.get("endpoint_id") == "destination"
                        and event.get("state") in {"ringing", "remote_ringing"}]
        assert not list(lab.calls.resource_items("replacement_grant"))
        if origin == "browser":
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "device-retained", "call_id": remaining.call_id,
            }, blocking=True)
        else:
            await asyncio.to_thread(registered_phones[1].hangup)
        await wait_for(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        remove()
        for item in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(item.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_blind_refer_preserves_active_browser_worker_and_destination_duplex_pcm(trunks, monkeypatch):
    import struct
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.core import rtp
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio

    lab = trunks
    session = await browser_call(lab, monkeypatch)
    source = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id))
    state = SimpleNamespace(lab=lab, call_id=session.call_id, tasks=[])
    active, browser = await attach_recipient_audio(state, lab.runtime.endpoints.require("retained"),
        client_id="retained-owner")
    worker = state.tasks[-1]
    original_call_leg = sip_calls.client_leg_for(lab.calls, source, call_id=session.call_id)
    original_leg = original_call_leg.media.audio
    assert original_call_leg is not None and original_call_leg.media.audio is original_leg
    retained = find_document_participant(session, "retained", media_client_id="retained-owner")
    frames, document = active.frame_audio, active.frame_audio.document
    grant = session.controllers.document_grant_for(retained.leg_id)
    original_sockets = (original_leg.stream.rtp_socket, original_leg.stream.rtcp_socket)
    original_lease = original_leg.stream.lease
    original_token = active.call_token
    close_entered, release_close = asyncio.Event(), asyncio.Event()
    close_stream = original_leg.stream._close

    async def delayed_close():
        close_entered.set()
        await release_close.wait()
        await close_stream()

    monkeypatch.setattr(original_leg.stream, "_close", delayed_close)
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    events = []
    detach = lab.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(dict(event.data)))
    receive = lab.phones[0].datagram_received
    def acknowledge(raw, address):
        message = sip.parse_message(raw)
        receive(raw, address)
        if message.method == "NOTIFY":
            lab.phones[0].respond(message, address, 200)
    monkeypatch.setattr(lab.phones[0], "datagram_received", acknowledge)
    try:
        send_refer(lab, f"sip:bedroom1@127.0.0.1:{lab.runtime.transport_config['sip_port']}")
        await wait_for(lab.phones[0].bye.is_set)
        await asyncio.wait_for(close_entered.wait(), 2)
        # MediaStream.closed prevents new media before its asynchronous
        # closer drains sockets and leases. The signaling leg owns that
        # complete cleanup barrier, so its terminal phase is the oracle.
        assert original_leg.closed and not original_call_leg.closed
        assert all(sock.fileno() >= 0 for sock in original_sockets) and not original_lease.released
        release_close.set()
        await wait_for(lambda: original_call_leg.closed)
        assert not worker.done(), [(e.get("endpoint_id"), e.get("state"), e.get("last_sip_event")) for e in events]
        assert active.frame_audio is frames and frames.document is document and document.current
        assert session.controllers.document_grant_for(retained.leg_id) is grant
        assert active.call_token == original_token == session.token
        connection = lab.calls.resource_for(session.call_id, "relay")
        destination_leg = connection.audio_leg
        assert connection.left_media is frames and destination_leg is not original_leg
        assert frames.attachment.current and destination_leg.attachment.current
        assert retained.media.audio is frames
        assert lab.runtime.rtp_port_pool.snapshot().used_ports == {destination_leg.local_port}
        assert all(sock.fileno() == -1 for sock in original_sockets) and original_lease.released
        destination_client = next(leg.dialog for leg in session.legs.values()
            if getattr(leg.dialog, "audio_media", None) is destination_leg)
        assert lab.calls.get_leg_media(session.call_id, destination_client.dialog_ids.call_id).audio is destination_leg
        target_identity = (destination_leg.stream.rtp_socket, destination_leg.stream.rtcp_socket,
            destination_leg.stream.lease, destination_leg.receiver, destination_leg.encoder, destination_leg.sender)
        fmt = parse_audio_format_token(browser.json[0]["tx_format"])
        for index in range(20):
            browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(struct.pack(f"<{fmt.nominal_frame_samples}h",
                    *([3911] * fmt.nominal_frame_samples)))))
            wire = destination_leg.contract.recv_format
            samples = wire.audio_format.nominal_frame_samples
            packet = rtp.build_packet(rtp.RtpPacket(wire.payload_type, 100 + index,
                index * samples, 517, struct.pack(f">{samples}h", *([7711] * samples))))
            await lab.hass.loop.sock_sendto(lab.phones[1].rtp_socket, packet,
                ("127.0.0.1", destination_leg.local_port))
            await asyncio.sleep(fmt.frame_ms / 1000)
        await wait_for(lambda: browser.audio.qsize() >= 2 and lab.phones[1].audio.qsize() >= 2)
        received = []
        while not browser.audio.empty():
            frame = audio_ws.decode_audio_frame(browser.audio.get_nowait())
            received.extend(struct.unpack(f"<{len(frame) // 2}h", frame))
        assert any(abs(value - 7711) <= 2 for value in received), "Actual SIP PCM must reach the retained browser"
        packets = []
        while not lab.phones[1].audio.empty():
            packets.append(rtp.parse_packet(lab.phones[1].audio.get_nowait()[0]))
        decoded = [value for packet in packets for value in struct.unpack(f">{len(packet.payload) // 2}h", packet.payload)]
        assert any(abs(value - 3911) <= 2 for value in decoded), "Actual browser PCM must reach the selected SIP peer"
        assert (destination_leg.stream.rtp_socket, destination_leg.stream.rtcp_socket,
            destination_leg.stream.lease, destination_leg.receiver, destination_leg.encoder,
            destination_leg.sender) == target_identity
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-retained", "call_id": session.call_id,
        }, blocking=True)
        await asyncio.wait_for(worker, 2)
        assert_call_resources_released(lab)
    finally:
        release_close.set()
        detach()
        browser.force_close()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_overlapping_route_publication_coalesces_without_cancelling_browser_media(trunks, monkeypatch):
    from custom_components.voip_stack.ha.diagnostics import media_route
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection

    lab = trunks
    session = await browser_call(lab, monkeypatch)
    client = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id))
    document = lab.browser_audio["retained"]
    active, browser, media = document.media, document.socket, document.worker
    frames, lease = active.frame_audio, active.frame_audio.document
    try:
        await wait_for(lambda: bool(browser.contracts))
        dialog = client.dialog
        # Route telemetry is local PBX state. Consecutive publications retain
        # the existing RTP owner and the latest committed diagnostic value.
        media_route.publish_media_route(lab.hass, session.call_id, "direct")
        media_route.publish_media_route(lab.hass, session.call_id, "ha_transcoding")
        assert session.metadata["committed_media_route"] == "ha_transcoding"
        assert not media.done() and client.dialog is dialog
        assert lab.calls.task_for(session.call_id, f"voip-media-route-{session.call_id}") is None
        with pytest.raises(ValueError, match="invalid committed media route"):
            media_route.publish_media_route(lab.hass, session.call_id, "invalid-route")
        assert session.metadata["committed_media_route"] == "ha_transcoding" and not media.done()
        assert active.frame_audio is frames and frames.document is lease and lease.current
        assert not document.owner.released.is_set()
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-retained", "call_id": session.call_id,
        }, blocking=True)
        await asyncio.wait_for(media, 2)
        assert_call_resources_released(lab)
    finally:
        browser.force_close()
        media.cancel()
        await asyncio.gather(media, return_exceptions=True)


@pytest.fixture
async def browser_replacement_owner(trunks, monkeypatch, hass_admin_user, request):
    import socket
    from dataclasses import replace
    from types import SimpleNamespace
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.core.sip_transfer import SipReplaces
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from .native_document_test_inputs import register_documents, answer_call, drain_tasks
    from .test_local_redirect_ha import _source

    lab = trunks
    params = request.node.callspec.params if hasattr(request.node, "callspec") else {}
    video_case, camera = "camera" in params, params.get("camera", False)
    tasks, video_socket = [], None
    kitchen = PhoneEndpoint("kitchen", "Kitchen", EndpointKind.BROWSER,
        username="kitchen", device_id="device-kitchen", availability="available",
        capabilities=frozenset({"audio", "video", "dtmf"}))
    context = await register_documents(lab, (kitchen,), hass_admin_user, ("kitchen-owner",))
    source, peer_audio = await _source(lab, username="office")
    if video_case:
        entry = lab.hass.config_entries.async_entries("voip_stack")[0]
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
            CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: camera})
        lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: camera})
        lab.runtime.endpoints.update("office", capabilities=frozenset({"audio", "video", "dtmf"}))
        for endpoint in _integration_services(lab.hass).get("udp_listener")._dialog_endpoints():
            endpoint.enable_video = True
        video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        video_socket.bind(("127.0.0.2", 0))
        video_socket.setblocking(False)
        source.local_video_rtp_port = video_socket.getsockname()[1]
        source.video_formats = (sdp.RtpVideoFormat(payload_type=103, encoding="VP8"),)
        source.video_format = source.video_formats[0]
        source.video_direction = "sendrecv"
    try:
        assert await source.invite(target="kitchen", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
        old = lab.calls.get_session(source.dialog_ids.call_id)
        document = await answer_call(lab, old, kitchen, "kitchen-owner", context, tasks,
            send_video=camera, accept_video=video_case)
        assert await source.wait_for_final(timeout=3) == "in_call"
        manager = _integration_services(lab.hass).get("udp_listener")
        dialog = next(endpoint.active_dialogs[old.call_id] for endpoint in manager._dialog_endpoints()
            if old.call_id in endpoint.active_dialogs)
        previous = dialog.invite
        invite = replace(previous, call_id="browser-successor", initial_response_sent=False,
            replaces=SipReplaces(old.call_id, dialog.to_tag, sip.extract_tag(dialog.request.header("From"))))
        media = browser_media_descriptor(lab.calls, old.call_id, "kitchen", document_id="kitchen-owner")
        assert media is not None and document.media.frame_audio is document_audio_port(find_document_participant(old, "kitchen"))
        yield SimpleNamespace(hass=lab.hass, calls=lab.calls, runtime=lab.runtime, old=old,
            previous=previous, invite=invite, media=media, source=source, document=document,
            tasks=tasks, context=context, lab=lab)
    finally:
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        await drain_tasks(tasks)
        await source.close()
        peer_audio.close()
        if video_socket is not None:
            video_socket.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("failure", ["owner", "claim", "answer", "stage", "publish"])
async def test_rejected_browser_replacement_releases_automatic_grant_and_allows_retry(browser_replacement_owner, monkeypatch, failure):
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.drivers.sip import replaces as call_replaces
    from custom_components.voip_stack.core.sip_transfer import SipReferTarget
    from custom_components.voip_stack.pbx.call.phases import LegPhase
    from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver

    lab = browser_replacement_owner
    candidate = lab.invite
    participant = find_document_participant(lab.old, "kitchen")
    ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    previous_connection = lab.calls.resource_for(lab.old.call_id, "relay")
    source_leg = lab.old.legs[lab.previous.call_id]
    source_media = source_leg.media
    grant = lab.old.controllers.document_grant_for(participant.leg_id)
    assert participant is not None and participant.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
    if failure == "claim":
        lab.calls.release_endpoint_claim(lab.old.call_id, "kitchen", retain_participant=True)
        assert "kitchen" not in lab.old.endpoint_claims
        assert find_document_participant(lab.old, "kitchen") is participant
    with monkeypatch.context() as inject:
        if failure == "owner":
            inject.setattr(lab.old.control, "application", object())
        if failure in {"answer", "stage", "publish"}:
            def fail(*_args, **_kwargs):
                raise ValueError("injected preparation failure")
            if failure == "publish":
                snapshot = lab.calls._state_snapshot
                fired = False
                def fail_publication(session):
                    nonlocal fired
                    if (session is lab.old and lab.old.legs.get(lab.invite.call_id) is not None
                            and lab.old.legs[lab.invite.call_id].role == "caller" and not fired):
                        fired = True
                        raise ValueError("injected preparation failure")
                    return snapshot(session)
                inject.setattr(lab.calls, "_state_snapshot", fail_publication)
            else:
                inject.setattr(SipLegDriver if failure == "answer" else lab.old,
                               "source_answer_sdp" if failure == "answer" else "add_leg", fail)
            if failure == "publish":
                result = await call_replaces._prepare_replacement_locked(lab.calls, candidate, "127.0.0.1", lab.previous)
                assert result.status == 200
                with pytest.raises(ValueError, match="injected preparation failure"):
                    try:
                        await result.commit()
                    finally:
                        await result.rollback()
            else:
                result = await call_replaces._prepare_replacement_locked(lab.calls, candidate, "127.0.0.1", lab.previous)
                assert result.status == 488
        elif failure in {"owner", "claim"}:
            with pytest.raises(RuntimeError, match=("application still owns" if failure == "owner"
                    else "browser application source changed")):
                await call_replaces._prepare_replacement_locked(lab.calls, candidate, "127.0.0.1", lab.previous)
    assert lab.calls.resource_for(lab.old.call_id, "replacement_grant") is None
    assert lab.old.live and list(lab.calls.sessions.values()) == [lab.old]
    assert lab.invite.call_id not in lab.old.legs
    assert lab.calls.resolve_session_id(lab.invite.call_id) == lab.invite.call_id
    assert not lab.old.retired_signaling_ids and not lab.old.absorbed_call_ids
    assert find_document_participant(lab.old, "kitchen") is participant
    assert participant.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
    assert lab.old.legs[lab.previous.call_id] is source_leg and source_leg.media is source_media
    assert source_media.audio.attachment.current and not source_media.audio.closed
    assert lab.calls.resource_for(lab.old.call_id, "relay") is previous_connection
    assert lab.old.controllers.document_grant_for(participant.leg_id) is grant
    assert lab.runtime.rtp_port_pool.snapshot().used_ports == ports
    lab.calls.claim_endpoint(lab.old.call_id, "kitchen", role="destination")
    assert browser_media_descriptor(lab.calls, lab.old.call_id, "kitchen",
        document_id="kitchen-owner") is lab.media
    monkeypatch.setattr(call_replaces, "matching_invite", lambda _calls, _servers, key:
                        lab.previous if key == lab.invite.replaces else None)
    retry = call_replaces.prepare_replacement_grant(lab.calls, (), lab.old.call_id,
        SipReferTarget("sip:kitchen@127.0.0.1", lab.invite.replaces), None)
    assert retry.current(), "The rejected attempt must not block a new legitimate REFER with 491"
    retry.release()
    result = await call_replaces._prepare_replacement_locked(lab.calls, lab.invite, "127.0.0.1", lab.previous)
    assert result.status == 200
    await result.rollback()
    assert lab.old.live and list(lab.calls.sessions.values()) == [lab.old]
    assert find_document_participant(lab.old, "kitchen") is participant
    assert participant.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_browser_replacement_rollback_cancellation_never_cancels_owned_cleanup(browser_replacement_owner):
    from custom_components.voip_stack.drivers.sip.replaces import _prepare_replacement_locked
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor

    lab = browser_replacement_owner
    result = await _prepare_replacement_locked(lab.calls, lab.invite, "127.0.0.1", lab.previous)
    assert result.status == 200
    new = lab.old.legs[lab.invite.call_id]
    assert lab.calls.get_session(lab.invite.call_id) is None
    entered, release = asyncio.Event(), asyncio.Event()
    closed = []
    async def close(reason):
        closed.append(reason)
        entered.set()
        await release.wait()
    new.closer = close
    rollback = asyncio.create_task(result.rollback())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        barrier = new._close_task
        rollback.cancel()
        await asyncio.sleep(0)
        rollback.cancel()
        await asyncio.sleep(0)
        assert not rollback.done() and barrier.cancelling() == 0
        release.set()
        completed = (await asyncio.gather(rollback, return_exceptions=True))[0]
        assert isinstance(completed, asyncio.CancelledError)
        assert new.closed and closed == ["replacement_failed"]
        assert lab.invite.call_id not in lab.old.legs
        await result.rollback()
        assert lab.old.live and list(lab.calls.sessions.values()) == [lab.old]
        assert browser_media_descriptor(lab.calls, lab.old.call_id, "kitchen",
            document_id="kitchen-owner") is lab.media
        assert lab.calls.resource_for(lab.old.call_id, "replacement_grant") is None
    finally:
        release.set()
        await asyncio.gather(rollback, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_consecutive_browser_transfer_retirements_keep_distinct_owned_tasks(trunks, monkeypatch):
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    lab = trunks
    session = await browser_call(lab, monkeypatch)
    calls = lab.calls
    gates = [asyncio.Event(), asyncio.Event()]
    entered = [asyncio.Event(), asyncio.Event()]
    closed, legs = [], []
    for phone in lab.phones:
        original = phone.datagram_received
        def acknowledge(raw, address, phone=phone, original=original):
            message = sip.parse_message(raw)
            original(raw, address)
            if message.method == "NOTIFY":
                phone.respond(message, address, 200)
        monkeypatch.setattr(phone, "datagram_received", acknowledge)
    try:
        for index in range(2):
            wire = calls.bridge_link_for(session.call_id)
            leg = session.legs[wire]
            legs.append(leg)
            close_stream = leg.media.audio.stream._close
            async def close(index=index, close_stream=close_stream):
                closed.append(index)
                entered[index].set()
                await gates[index].wait()
                await close_stream()
            monkeypatch.setattr(leg.media.audio.stream, "_close", close)
            target = f"sip:bedroom{1 - index}@127.0.0.1:{lab.runtime.transport_config['sip_port']}"
            send_refer(lab, target, peer_index=index)
            await asyncio.wait_for(entered[index].wait(), 2)
            assert wire in session.retired_signaling_ids and wire not in session.legs
            assert not leg.closed and session.live
        tasks = tuple(task for task in session.cleanup_tasks
                      if task.get_name().startswith("sip-leg-retirement:"))
        assert len(tasks) == 2 and len({task.get_name() for task in tasks}) == 2
        teardown = calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await asyncio.sleep(0)
        assert not teardown.done() and sorted(closed) == [0, 1]
        for gate in gates:
            gate.set()
        await asyncio.wait_for(teardown, 2)
        assert all(task.done() for task in tasks) and sorted(closed) == [0, 1]
        assert all(leg.closed for leg in legs)
        assert not calls.sessions and not calls.endpoint_claims_snapshot()
        assert_call_resources_released(lab)
    finally:
        for gate in gates:
            gate.set()
        leftovers = [task for task in asyncio.all_tasks() if task.get_name().startswith("sip-leg-retirement:")]
        if leftovers:
            await asyncio.gather(*leftovers, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("camera", [False, True])
@pytest.mark.parametrize("settle", ["rollback", "commit"])
async def test_browser_replaces_video_uses_standard_contract_and_owned_reservation(
    browser_replacement_owner, camera, settle,
):
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.drivers.sip.replaces import _prepare_replacement_locked
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    lab = browser_replacement_owner
    old_leg = lab.old.legs[lab.previous.call_id]
    old_video = old_leg.media.video
    assert lab.previous.video_format is not None and old_video is not None
    old_rtp, old_rtcp, old_lease = old_video.rtp_socket, old_video.rtcp_socket, old_video.lease
    ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    retained = find_document_participant(lab.old, "kitchen", media_client_id="kitchen-owner")
    frames, document = document_audio_port(retained), document_audio_port(retained).document
    grant = lab.old.controllers.document_grant_for(retained.leg_id)
    previous_connection = lab.calls.resource_for(lab.old.call_id, "relay")
    token = lab.old.token
    incoming = lab.invite
    result = await _prepare_replacement_locked(lab.calls, incoming, "127.0.0.1", lab.previous)
    assert result.status == 200
    assert "a=x-" not in result.answer_sdp
    assert "a=rtpmap:103 VP8/90000" in result.answer_sdp
    assert ("a=sendrecv" if camera else "a=recvonly") in result.answer_sdp.split("m=video", 1)[1]
    replacement = lab.old.legs[incoming.call_id]
    replacement_video = replacement.media.video
    assert replacement_video is not None and replacement_video is not old_video
    candidate_lease = replacement_video.lease
    candidate_sockets = replacement_video.rtp_socket, replacement_video.rtcp_socket
    assert not candidate_lease.released and lab.runtime.rtp_port_pool.snapshot().used_ports > ports
    assert frames.document is document and document.current
    assert lab.old.controllers.document_grant_for(retained.leg_id) is grant
    if settle == "rollback":
        await result.rollback()
        assert lab.old.live and browser_media_descriptor(lab.calls, lab.old.call_id,
            "kitchen", document_id="kitchen-owner") is lab.media
        assert lab.calls.resource_for(lab.old.call_id, "relay") is previous_connection
        assert old_rtp.fileno() >= 0 and old_rtcp.fileno() >= 0
        assert not old_lease.released and old_video.attachment.current
        assert candidate_lease.released and all(sock.fileno() == -1 for sock in candidate_sockets)
        assert lab.runtime.rtp_port_pool.snapshot().used_ports == ports
    else:
        await result.commit()
        current = lab.calls.get_session(lab.old.call_id)
        descriptor = browser_media_descriptor(lab.calls, current.call_id,
            "kitchen", document_id="kitchen-owner")
        assert current is lab.old and current.live and current.token == token
        assert lab.runtime.endpoints.require("kitchen").active_call_id == current.call_id
        assert lab.calls.get_session(incoming.call_id) is None
        assert lab.calls.resolve_session_id(incoming.call_id) == current.call_id
        assert not current.absorbed_call_ids
        await wait_for(lambda: descriptor.get("video_direction") == ("sendrecv" if camera else "recvonly"))
        assert current.legs[replacement.leg_id] is replacement and replacement.media.video is replacement_video
        assert replacement_video.attachment.current and not candidate_lease.released
        assert find_document_participant(current, "kitchen", media_client_id="kitchen-owner") is retained
        assert document_audio_port(retained) is frames and frames.document is document and document.current
        assert current.controllers.document_grant_for(retained.leg_id) is grant
        assert current.call_id in current.retired_signaling_ids
        await wait_for(lambda: old_leg.closed)
        assert old_lease.released and old_rtp.fileno() == old_rtcp.fileno() == -1
        await lab.calls.terminate_call_wait(current.call_id, intent=legacy_intent_from(TerminationIntent, "test_complete"))
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    if lab.old.live:
        await lab.calls.terminate_call_wait(lab.old.call_id, intent=legacy_intent_from(TerminationIntent, "test_complete"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.timeout(90)
async def test_browser_refer_uses_destination_no_answer_policy_beyond_thirty_seconds(trunks, monkeypatch):
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy, PhoneDestination

    lab = trunks
    session = await browser_call(lab, monkeypatch)
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy(
        ringing_timeout=45, no_answer=PhoneDestination("contact", "bedroom0")))
    phone, target = lab.phones
    target.auto_answer = False
    receive = phone.datagram_received
    def dispatch(raw, address):
        message = sip.parse_message(raw)
        receive(raw, address)
        if message.method == "NOTIFY":
            phone.respond(message, address, 200)
    monkeypatch.setattr(phone, "datagram_received", dispatch)
    send_refer(lab, f'sip:bedroom1@127.0.0.1:{lab.runtime.transport_config["sip_port"]}')
    await asyncio.wait_for(target.invited.wait(), 4)
    source = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(session.call_id))
    await asyncio.sleep(30.2)
    assert session.live and source._incoming_refer_task is not None
    assert not source._incoming_refer_task.done() and source.dialog is not None
    target.answer()
    await wait_for(lambda: session.state == "in_call" and "bedroom1" in session.endpoint_claims)
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-retained", "call_id": session.call_id,
    }, blocking=True)
    await wait_for(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
