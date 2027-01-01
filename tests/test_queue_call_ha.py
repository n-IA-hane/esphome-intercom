"""Queue admission reaches the existing SIP ring-all bridge and teardown."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services




from .browser_document_test_inputs import connect_browser
from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
import logging
from dataclasses import replace
import socket
import struct
from types import SimpleNamespace

import pytest
from homeassistant.core import Context, callback

from custom_components.voip_stack.apps.queue.coordinator import QueueDefinition
from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
from custom_components.voip_stack.apps.queue.policy import QueuePolicy, QueuePrompt
from custom_components.voip_stack.ha.configuration.queue_config import initial_queue_policy
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from .test_trunk_calls_ha import lab as lab, trunks as trunks, sip_test_account
from .test_sip_capabilities_ha import wait_until
from .test_udp_outbound_flow_ha import wire_lab as wire_lab, register_phone
from .native_document_test_inputs import ready_audio, drain_tasks, exchange_sip_pcm

pytestmark = pytest.mark.ha


@pytest.fixture
async def queue_lab(trunks, monkeypatch, hass_admin_user):
    lab = trunks
    from custom_components.voip_stack.ha.composition.routing import call_forwarder
    from custom_components.voip_stack.ha.configuration.store import config_entry
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: lab.roster)
    lab.calls.bind_endpoint_registry(lab.runtime.endpoints)
    assert all(lab.runtime.endpoints.require(name).availability.value == "available"
               for name in ("bedroom0", "bedroom1"))
    entry = config_entry(lab.hass)
    assert entry is not None and entry.runtime_data is lab.runtime
    manager = QueueManager(lab.hass, entry)
    identity = "d5cf849db68449f49f03552eeab34511"
    manager.definitions[identity] = QueueDefinition(identity, "Reception", ("bedroom0", "bedroom1"), "401")
    manager.policies[identity] = QueuePolicy(max_wait=5, ring_timeout=1, retry_delay=0.1, no_agent_wait=1, wrap_up=1)
    manager.agent_states[identity] = {member: "available" for member in manager.definitions[identity].members}
    lab.runtime.queues = manager
    contact = manager.roster_entries()[0]
    lab.roster.append(contact)
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="source", name="Source", username="source", kind=EndpointKind.SIP_ACCOUNT,
                                                availability="available"))
    lab.roster.append(RosterEntry("source", address="127.0.0.2", metadata={"endpoint_id": "source"}))
    lab.runtime.directory.replace(lab.roster)
    clients, sockets = [], []

    async def caller(name="Source", address="127.0.0.2", *, authenticate=True, account_endpoint_id=None, **media):
        account = None
        if authenticate:
            endpoint = lab.runtime.endpoints.by_username(name.lower())
            identity = account_endpoint_id or (endpoint.endpoint_id if endpoint is not None else "")
            assert identity, "A legitimate fixture caller needs its own configured SIP endpoint"
            account = sip_test_account(lab, identity)
        audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        audio.bind((address, 0))
        audio.setblocking(False)
        sockets.append(audio)
        client = SipCallClient(local_ip=address, local_name=name, local_uri_user=name.lower(), local_sip_port=5060,
                               username=account.username if account is not None else "",
                               password=account.password if account is not None else "",
                               local_rtp_port=audio.getsockname()[1], supported_formats=[AudioFormat(16000, "s16le", 1, 20)], **media)
        client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(client.queue), local_addr=(address, 0))
        client.local_sip_port = client.transport.get_extra_info("sockname")[1]
        clients.append(client)
        return client, audio

    from custom_components.voip_stack.ha.configuration.const import QUEUE_EVENT
    events = []

    @callback
    def record_event(event):
        events.append(dict(event.data))

    unsubscribe = lab.hass.bus.async_listen(QUEUE_EVENT, record_event)
    tasks = []
    yield SimpleNamespace(**vars(lab), manager=manager, identity=identity, contact=contact,
        caller=caller, queue_events=events, context=Context(user_id=hass_admin_user.id),
        document_tasks=tasks)
    unsubscribe()
    for client in clients:
        await client.terminate()
        await client.close()
    for audio in sockets:
        audio.close()
    await manager.close()
    await drain_tasks(tasks)


def declare_reception_queue(lab, **policy):
    """Keep the simulated office queue in the HA catalog across directory refreshes."""
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data

    data = normalize_group_data({
        "kind": "queue", "name": lab.contact.name, "extension": lab.contact.extension,
        "members": ["bedroom0", "bedroom1"],
        "policy": {"max_wait": 5, "ring_timeout": 1, "retry_delay": .1,
                   "no_agent_wait": 1, "wrap_up": 1, **policy},
    }, identity=lab.identity)
    lab.hass.config_entries.async_add_subentry(lab.manager.entry, ConfigSubentry(
        subentry_type="group", title=data["name"], unique_id="group:" + lab.identity, data=data))
    lab.manager.refresh()


def queue_document(lab, endpoint, document_id=""):
    """Admit an actual HA document without rebuilding this queue's test directory."""
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry
    document_id = document_id or f"queue-document-{endpoint.endpoint_id}"
    entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack",
        f"queue-document-{endpoint.endpoint_id}", config_entry=config_entry(lab.hass),
        suggested_object_id=f"queue_{endpoint.username or endpoint.endpoint_id}")
    lab.runtime.endpoints.update(endpoint.endpoint_id,
        entity_ids=tuple(dict.fromkeys((*endpoint.entity_ids, entity.entity_id))))
    connect_browser(lab.runtime, endpoint.endpoint_id,
        document_id=document_id, user_id=lab.context.user_id)
    return document_id


async def originate_queue_browser(lab, source):
    document_id = queue_document(lab, source)
    command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
        "device_id": source.device_id, "destination": "Reception", "media_client_id": document_id,
    }, blocking=True, context=lab.context))
    lab.document_tasks.append(command)
    document = await ready_audio(lab, source.endpoint_id, document_id, lab.document_tasks, command=command)
    await command
    session = lab.calls.get_session(document.media.call_id)
    assert session is not None
    assert document_audio_port(find_document_participant(session, source.endpoint_id)) is document.media.frame_audio
    return session, document


async def dial_queue(lab):
    client, audio = await lab.caller()
    result = await client.invite(target="401", remote_host="127.0.0.1", remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    return client, audio


async def wait_for_bridge(lab, call_id):
    def connected():
        session = lab.calls.get_session(call_id)
        relay = lab.calls.resource_for(call_id, "relay")
        return (session is not None and session.control.application is None
            and session.state == "in_call" and relay is not None and relay.connected)
    await wait_until(connected)
    # Conversation publication precedes its asynchronous answer completion.
    # Assertions about the final peer need the forward barrier.
    task = lab.calls.task_for(call_id, "forward")
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), 3)
    session = lab.calls.get_session(call_id)
    assert session is not None and connected()
    return session


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("inject_unmatched", [False, True], ids=["ordinary-registrar", "ignore-foreign-branch-and-source"])
async def test_public_browser_queue_call_uses_main_udp_for_provisional_and_complete_cancel(queue_lab, wire_lab, monkeypatch, inject_unmatched):
    from dataclasses import asdict
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.presentation.phone_state import phone_states, phone_state_dto
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from .test_gnr_forward_ha import add_ringtone
    lab, wire = queue_lab, wire_lab
    assert wire.lab is not None and wire.lab.runtime is lab.runtime
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    lab.manager.entry = entry
    group = normalize_group_data({"kind": "queue", "name": "Reception", "extension": "401",
        "caller_label": "Desk", "ringtone_id": add_ringtone(lab, "desk"),
        "policy": asdict(lab.manager.policies[lab.identity])}, identity=lab.identity)
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="group",
        title=group["name"], unique_id=f"group:{lab.identity}", data=group))
    peer = PhoneEndpoint(endpoint_id="outbound-phone", name="Wire phone", username="outbound-phone",
        kind=EndpointKind.SIP_ACCOUNT, availability="available", queues=("Reception",))
    lab.runtime.endpoints.register(peer)
    lab.manager.refresh()
    await register_phone(wire, outbound=False)
    # queue_lab supplies its own directory snapshot. Apply the same account
    # association as the live directory to this newly registered Contact.
    from custom_components.voip_stack.ha.directory.entries import merge_registered_entries
    lab.roster[:] = merge_registered_entries(
        [row for row in lab.roster if row.id != peer.username],
        wire.registrar.registered_roster_entries(), lab.runtime.endpoints)
    lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity], members=(peer.endpoint_id,))
    lab.manager.agent_states[lab.identity] = {peer.endpoint_id: "available"}
    source = PhoneEndpoint(endpoint_id="browser-queue-wire", name="Test", username="Test",
        device_id="browser-queue-wire-device", kind=EndpointKind.BROWSER, availability="available")
    lab.runtime.endpoints.register(source)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    original_receive = wire.a.datagram_received
    main_transport = wire.manager.udp_server.transport
    requests = []
    pending = None

    def respond(request, status, reason, *, sender=None, tag="queue-wire-peer", wrong_branch=False):
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        if wrong_branch:
            branch = sip.parse_via(headers[0][1]).branch
            headers[0] = ("Via", headers[0][1].replace(branch, "z9hG4bK-unrelated"))
        headers.append(("To", request.header("To") + ";tag=" + tag))
        # An ordinary independent phone sends responses to its configured PBX,
        # regardless of the source port on the received INVITE.
        (sender or wire.a).transport.sendto(sip.build_response(status, reason, headers), wire.listener)

    def receive(raw, address):
        nonlocal pending
        request = sip.parse_message(raw)
        if request.method not in {"INVITE", "CANCEL", "ACK"}:
            return original_receive(raw, address)
        requests.append(request)
        wire.a.requests.append(request)
        wire.a.messages.put_nowait((request, address))
        if request.method == "INVITE":
            pending = request
            if inject_unmatched:
                respond(request, 180, "Ringing", tag="wrong-branch", wrong_branch=True)
                respond(request, 180, "Ringing", sender=wire.b, tag="foreign-source")
            respond(request, 100, "Trying")
            respond(request, 180, "Ringing")
        elif request.method == "CANCEL":
            respond(request, 200, "OK")
            respond(pending, 487, "Request Terminated")

    monkeypatch.setattr(wire.a, "datagram_received", receive)
    session = None
    try:
        session, document = await originate_queue_browser(lab, source)
        call_id = session.call_id
        invite, address = await wire.a.receive("INVITE")
        await wait_until(lambda: any(leg.endpoint_id == peer.endpoint_id and leg.state == "remote_ringing"
            for leg in session.legs.values()))
        leg = next(leg for leg in session.legs.values() if leg.endpoint_id == peer.endpoint_id)
        client = leg.dialog
        assert session.answer_committed and client.dialog is None
        assert client._received_provisional and client.last_sip_status_code == 180
        assert set(client.early_dialogs) == {"queue-wire-peer"}
        via = sip.parse_via(invite.header("Via"))
        assert address == wire.listener and (via.host, via.port) == wire.listener
        assert not wire.registrar.registered_contacts("outbound-phone")[0].outbound
        source_leg = find_document_participant(session, source.endpoint_id)
        assert source_leg is not None and source_leg.driver.answered
        assert document_audio_port(source_leg) is document.media.frame_audio
        assert document_audio_port(source_leg).attachment.current
        assert source_leg.dialog is None
        snapshot = phone_states(lab.hass)
        caller = phone_state_dto(snapshot[source.endpoint_id], peer_readable=lambda _identity: True)
        recipient = phone_state_dto(snapshot[peer.endpoint_id], peer_readable=lambda _identity: True)
        assert any(row["state"] == "confirmed" for row in caller["calls"])
        assert sip.name_addr_display_name(invite.header("From")) == "Desk - Test"
        assert invite.header("Alert-Info") == "<http://127.0.0.1>;info=desk"
        assert recipient["calls"][0]["incoming_display_name"] == "Desk - Test"
        assert recipient["calls"][0]["ringtone_source"] == "media-source://media_source/local/desk.wav"
        assert "incoming_display_name" not in caller["calls"][0]
        assert recipient["calls"][0]["state"] == "early"
        assert recipient["calls"][0]["id"] == call_id
        assert recipient["calls"][0]["leg_id"] == invite.header("Call-ID")
        assert recipient["calls"][0]["pickup_available"] is True
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": call_id,
        }, blocking=True, context=lab.context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        cancel, cancel_address = await wire.a.receive("CANCEL")
        ack, ack_address = await wire.a.receive("ACK")
        assert cancel_address == ack_address == wire.listener
        assert cancel.header("Call-ID") == ack.header("Call-ID") == invite.header("Call-ID")
        assert cancel.header("Via") == ack.header("Via") == invite.header("Via")
        assert cancel.header("From") == ack.header("From") == invite.header("From")
        assert cancel.header("CSeq").split()[0] == ack.header("CSeq").split()[0] == invite.header("CSeq").split()[0]
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(lab.manager.policies[lab.identity].ring_timeout + 0.1):
                await wire.a.receive("INVITE")
        assert sum(request.method == "INVITE" for request in requests) == 1
        assert not lab.calls.sessions and not session.tasks
        assert not lab.manager.waiting and not lab.manager.reservations
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
        assert not wire.manager.udp_server.endpoint._dialog_queues
        assert not wire.manager.udp_server.endpoint._reused_dialog_keys
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
        assert wire.manager.udp_server.transport is main_transport and not main_transport.is_closing()
        assert wire.registrar.registered_contacts("outbound-phone")
    finally:
        if session is not None and session.live:
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("source_kind", ["sip", "browser"])
async def test_answered_queue_caller_never_confirms_an_unanswered_sip_candidate(queue_lab, monkeypatch, source_kind):
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.ha.composition.routing import forward_group
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.ha.presentation.phone_state import phone_states, phone_state_dto, phone_state_observer
    from aiohttp import WSMsgType

    lab = queue_lab
    for phone in lab.phones:
        phone.auto_answer = False
    prepared, release = asyncio.Event(), asyncio.Event()
    original_prepare = forward_group.async_prepare_group_candidates

    async def hold_after_real_candidate_claims(*args, **kwargs):
        await original_prepare(*args, **kwargs)
        prepared.set()
        await release.wait()

    monkeypatch.setattr(forward_group, "async_prepare_group_candidates", hold_after_real_candidate_claims)
    caller = source = session = native_leg = None
    updates = []
    unsubscribe = phone_state_observer(lab.hass).subscribe(updates.append, kind="projection")
    try:
        if source_kind == "sip":
            caller, _audio = await dial_queue(lab)
            call_id = caller.dialog_ids.call_id
        else:
            source = PhoneEndpoint(endpoint_id="browser-projection", name="Test", username="Test",
                device_id="browser-projection-device", kind=EndpointKind.BROWSER, availability="available")
            lab.runtime.endpoints.register(source)
            session, document = await originate_queue_browser(lab, source)
            call_id = session.call_id
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(prepared.wait(), 2)
        if source_kind == "browser":
            native_leg = find_document_participant(session, source.endpoint_id)
            port, owner = document_audio_port(native_leg), native_leg.media
            native_identity = (native_leg.driver, owner, port, port.document,
                session.controllers.document_grant_for(native_leg.leg_id))
            assert native_leg.dialog is None and native_leg.driver.answered
            assert port is document.media.frame_audio and owner.audio is port
            assert session.control.application.media.audio_leg is port
            assert not any(leg.dialog is not None for leg in session.legs.values())
            observed = []
            remove_pcm = port.observe_pcm(lambda pcm, *_: observed.append(pcm))
            try:
                capture = parse_audio_format_token(document.socket.contracts[-1]['tx_format'])
                pcm = struct.pack('<h', 1700) * (capture.nominal_frame_bytes // 2)
                for _ in range(3):
                    document.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                        data=audio_ws.encode_audio_frame(pcm)))
                await wait_until(lambda: any(frame and all(sample == 1700 for sample in
                    struct.unpack(f'<{len(frame)//2}h', frame)) for frame in observed))
            finally:
                remove_pcm()
            output = port.output_format
            assert port.send_pcm(struct.pack('<h', 2300) * (output.nominal_frame_bytes // 2), output) > 0
            async with asyncio.timeout(2):
                while True:
                    frame = audio_ws.decode_audio_frame(await document.socket.frames.get())
                    if frame and all(sample == 2300 for sample in struct.unpack(f'<{len(frame)//2}h', frame)):
                        break
        assert session.answer_committed and session.state == "in_call"
        assert "bedroom0" in session.endpoint_claims
        assert not any(leg.endpoint_id == "bedroom0" for leg in session.legs.values())
        assert not lab.phones[0].invites
        source_projection = phone_states(lab.hass)[session.metadata["source_endpoint_id"]]
        assert any(call["state"] == "confirmed" for call in source_projection["calls"])
        delivered = [phone_state_dto(update.phones["bedroom0"], peer_readable=lambda _identity: True)
            for update in updates if "bedroom0" in update.phones]
        assert delivered and not any(call["state"] == "confirmed" for phone in delivered for call in phone["calls"]), delivered
        projected = phone_state_dto(phone_states(lab.hass)["bedroom0"], peer_readable=lambda _identity: True)
        # This barrier holds only the reservation: no SIP leg or INVITE exists
        # yet. The answered queue source cannot turn that claim into a dialog.
        assert not projected["calls"], projected
        assert projected["state"] not in {"ringing", "in_call"}, projected
        release.set()
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        await wait_until(lambda: any(leg.endpoint_id == "bedroom0" and leg.state == "remote_ringing"
            for leg in session.legs.values()))
        projected = phone_state_dto(phone_states(lab.hass)["bedroom0"], peer_readable=lambda _identity: True)
        assert projected["state"] == "ringing" and projected["calls"][0]["state"] == "early"
        assert projected["calls"][0]["id"] == call_id
        assert projected["calls"][0]["leg_id"] and projected["calls"][0]["pickup_available"] is True
        leg = next(leg for leg in session.legs.values() if leg.endpoint_id == "bedroom0")
        assert leg.dialog.dialog is None and leg.dialog.last_sip_status_code == 180
        lab.phones[0].answer()
        await wait_for_bridge(lab, call_id)
        if native_leg is not None:
            assert find_document_participant(session, source.endpoint_id) is native_leg
            assert (native_leg.driver, native_leg.media, document_audio_port(native_leg),
                port.document, session.controllers.document_grant_for(native_leg.leg_id)) == native_identity
            assert not owner.closed and not port.closed and port.document.current
            relay = lab.calls.resource_for(call_id, 'relay')
            assert relay.left_media is port and relay.right_media is leg.media.audio
            await exchange_sip_pcm(lab, document.socket, leg.dialog, lab.phones[0])
        projected = phone_state_dto(phone_states(lab.hass)["bedroom0"], peer_readable=lambda _identity: True)
        assert projected["calls"][0]["state"] == "confirmed" and leg.dialog.dialog is not None
    finally:
        release.set()
        if session is not None and session.live:
            await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        if caller is not None:
            await caller.terminate()
        elif session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source.device_id, "call_id": session.call_id,
            }, blocking=True, context=lab.context)
        if session is not None:
            await asyncio.wait_for(session.terminated.wait(), 2)
        unsubscribe()
    assert not lab.calls.sessions and not lab.manager.waiting and not lab.manager.reservations
    if native_leg is not None:
        assert native_leg.closed and owner.closed and port.closed


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_ringall_commits_one_agent_media_and_wraps_only_after_hangup(queue_lab, caplog):
    import logging
    caplog.set_level(logging.INFO)
    lab = queue_lab
    lab.phones[1].auto_answer = False
    client, audio = await dial_queue(lab)
    session = await wait_for_bridge(lab, client.dialog_ids.call_id)
    assert session.answer_committed
    assert session.metadata["dest_endpoint_id"] == "bedroom0"
    assert not lab.manager.waiting and not lab.manager.reservations
    assert not lab.manager.wrap_until
    assert any('Queued:' in line and '"Reception"' in line for line in caplog.messages)
    assert not any('Outgoing:' in line for line in caplog.messages)
    assert any(request.method == "CANCEL" for request in lab.phones[1].requests)
    dialog = client.dialog
    sample_count = dialog.send_format.audio_format.nominal_frame_bytes // 2
    values = (1700,) * sample_count
    for index in range(5):
        raw = rtp.build_packet(rtp.RtpPacket(dialog.send_format.payload_type, index,
                                            index * dialog.send_format.rtp_timestamp_step, 991,
                                            struct.pack(f"!{sample_count}h", *values)))
        audio.sendto(raw, (dialog.remote_rtp_host, dialog.remote_rtp_port))
        await asyncio.sleep(float(dialog.send_format.frame_ms) / 1000)
    async with asyncio.timeout(2):
        while True:
            raw, _ = await lab.phones[0].audio.get()
            packet = rtp.parse_packet(raw)
            if any(packet.payload):
                assert set(struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)) == {1700}
                break
    await client.terminate()
    await wait_until(lambda: lab.calls.get_session(client.dialog_ids.call_id) is None)
    assert lab.manager.wrap_until["bedroom0"] > lab.manager.clock()
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_busy_agent_waits_then_first_waiting_call_gets_the_freed_agent(queue_lab):
    lab = queue_lab
    lab.manager.agent_states[lab.identity]["bedroom1"] = "paused"
    lab.calls.upsert("already-busy", state="in_call", owner="bridge")
    lab.calls.claim_endpoint("already-busy", "bedroom0", role="destination")
    client, _audio = await dial_queue(lab)
    assert not lab.phones[0].invites
    session = lab.calls.get_session(client.dialog_ids.call_id)
    assert session.owner == "queue" and len(lab.manager.waiting[lab.identity]) == 1
    await lab.calls.terminate_call_wait("already-busy", intent=legacy_intent_for(lab.calls.terminate_call_wait, "done"))
    lab.manager._changed()
    await wait_until(lambda: bool(lab.phones[0].invites))
    await wait_for_bridge(lab, client.dialog_ids.call_id)
    assert len(lab.phones[0].invites) == 1
    assert not lab.phones[1].invites
    await client.terminate()
    await wait_until(lambda: lab.calls.get_session(client.dialog_ids.call_id) is None)


async def _two_waiting_callers(lab):
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], wrap_up=0)
    lab.manager.agent_states[lab.identity]["bedroom1"] = "paused"
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="source2", name="Other", username="other", kind=EndpointKind.SIP_ACCOUNT,
                                                availability="available"))
    lab.roster.append(RosterEntry("other", address="127.0.0.3", metadata={"endpoint_id": "source2"}))
    lab.calls.upsert("already-busy", state="in_call", owner="bridge")
    lab.calls.claim_endpoint("already-busy", "bedroom0", role="destination")
    first, _audio = await dial_queue(lab)
    second, _other_audio = await lab.caller(name="Other", address="127.0.0.3")
    result = await second.invite(target="401", remote_host="127.0.0.1", remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await second.wait_for_final(timeout=3)
    assert result == "in_call"
    assert [ticket.call_id for ticket in lab.manager.waiting[lab.identity]] == [first.dialog_ids.call_id, second.dialog_ids.call_id]
    return first, second


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_exiting_caller_frees_a_place_and_the_next_turn_while_fallback_rings(queue_lab):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), max_wait=0,
                                                fallback_timeout="bedroom1", max_waiting=2)
    lab.phones[1].auto_answer = False
    first, second = await _two_waiting_callers(lab)
    head = lab.manager.waiting[lab.identity][0]
    head.deadline = lab.manager.clock()
    head.changed.set()
    await wait_until(lambda: bool(lab.phones[1].invites))
    assert lab.manager.get_state(lab.identity)["waiting"] == 1
    assert lab.manager.admission_rejection(lab.identity) is None
    await lab.calls.terminate_call_wait("already-busy", intent=legacy_intent_for(lab.calls.terminate_call_wait, "done"))
    lab.manager._changed()
    await wait_for_bridge(lab, second.dialog_ids.call_id)
    assert lab.calls.get_session(first.dialog_ids.call_id).live
    await first.terminate()
    await second.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_exiting_caller_hears_its_position_and_rings_an_operator_of_the_same_queue(queue_lab, monkeypatch):
    from custom_components.voip_stack.ha.automation.automation_services import AutomationServices

    lab, said = queue_lab, []

    async def silence():
        yield bytes(640)

    monkeypatch.setattr(AutomationServices, "speech", lambda self, message, *_, **__: said.append(message) or silence())
    lab.manager.policies[lab.identity] = replace(
        lab.manager.policy(lab.identity), max_wait=0, fallback_timeout="bedroom0", announcement_tts="tts.home",
        announcements=(QueuePrompt("timeout", "You were number {position}"),))
    for phone in lab.phones:
        phone.auto_answer = False
    first, second = await _two_waiting_callers(lab)
    await lab.calls.terminate_call_wait("already-busy", intent=legacy_intent_for(lab.calls.terminate_call_wait, "done"))
    lab.manager._changed()
    await wait_until(lambda: len(lab.phones[0].invites) == 1)
    head = lab.manager.waiting[lab.identity][0]
    head.deadline = lab.manager.clock()
    head.changed.set()
    await wait_until(lambda: len(lab.phones[0].invites) == 2)
    assert said == ["You were number 1"]
    assert lab.runtime.endpoints.get("bedroom0").active_call_id == first.dialog_ids.call_id
    assert lab.calls.get_session(first.dialog_ids.call_id).live
    await first.terminate()
    await second.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_two_real_waiting_callers_reach_the_same_agent_in_fifo_order(queue_lab):
    lab = queue_lab
    first, second = await _two_waiting_callers(lab)
    await lab.calls.terminate_call_wait("already-busy", intent=legacy_intent_for(lab.calls.terminate_call_wait, "done"))
    lab.manager._changed()
    await wait_for_bridge(lab, first.dialog_ids.call_id)
    assert lab.calls.get_session(second.dialog_ids.call_id).owner == "queue"
    assert len(lab.phones[0].invites) == 1
    await first.terminate()
    lab.manager._changed()
    await wait_for_bridge(lab, second.dialog_ids.call_id)
    assert len(lab.phones[0].invites) == 2
    assert not lab.manager.waiting and not lab.manager.reservations
    await second.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("change", ["removed", "disabled", "timeout", "no_agents"])
async def test_queue_changes_while_waiting_use_original_fallback_and_cleanup(queue_lab, change, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.voip_stack.ha.composition.queue.queue_services")
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], fallback="bedroom1",
        max_wait=1 if change == "timeout" else 5, no_agent_wait=0.1 if change == "no_agents" else 5)
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    client, _audio = await dial_queue(lab)
    await wait_until(lambda: bool(lab.manager.waiting))
    if change == "removed":
        lab.manager.definitions.pop(lab.identity)
        lab.manager.policies.pop(lab.identity)
    elif change == "disabled":
        lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], enabled=False)
    lab.manager._changed()
    await wait_until(lambda: bool(lab.phones[1].invites))
    await wait_for_bridge(lab, client.dialog_ids.call_id)
    assert not lab.phones[0].invites
    assert not lab.manager.waiting and not lab.manager.reservations
    exited = [event for event in lab.queue_events if event["event_type"] == "exited"]
    assert len(exited) == 1
    assert exited[0]["reason"] == f"queue_{change}"
    assert exited[0]["outcome"] == change
    assert exited[0]["disposition"] == "forwarded"
    assert exited[0]["destination"] == "bedroom1"
    decisions = [record for record in caplog.records
                 if record.name == "custom_components.voip_stack.ha.composition.queue.queue_services" and "selects fallback" in record.getMessage()]
    assert len(decisions) == 1
    assert "Queue Reception selects fallback bedroom1:" in decisions[0].getMessage()
    assert f"(reason=queue_{change})" in decisions[0].getMessage()
    assert decisions[0].getMessage().endswith(f"[call_id={client.dialog_ids.call_id}]")
    await client.terminate()
    await wait_until(lambda: lab.calls.get_session(client.dialog_ids.call_id) is None)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_failed_queue_fallback_retains_cause_without_claiming_a_committed_forward(queue_lab):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity],
        max_wait=1, no_agent_wait=5, fallback_timeout="bedroom1")
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.phones[1].final_status = 486
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    observer = asyncio.create_task(client.wait_for_dialog_termination(timeout=3))
    try:
        assert await observer == "remote_hangup"
        await asyncio.wait_for(session.terminated.wait(), 3)
    finally:
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)
    exited = [event for event in lab.queue_events if event["event_type"] == "exited"]
    assert len(exited) == 1
    assert exited[0]["reason"] == "queue_timeout" and exited[0]["outcome"] == "timeout"
    assert exited[0]["disposition"] == "ended" and exited[0]["destination"] == "bedroom1"
    assert not lab.manager.waiting and not lab.manager.reservations and not lab.calls.sessions


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_fallback_to_another_queue_preserves_original_exit_cause_at_commit(queue_lab):
    lab = queue_lab
    other = "478e08a5a14545e8ad795ec6a4332222"
    lab.manager.definitions[other] = QueueDefinition(other, "Support", ("bedroom1",), "402")
    lab.manager.policies[other] = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5, "ring_timeout": 1}))
    lab.manager.agent_states[other] = {"bedroom1": "available"}
    lab.roster.extend(entry for entry in lab.manager.roster_entries() if entry.id == f"queue:{other}")
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], max_wait=1,
        no_agent_wait=5, fallback_timeout="Support")
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    client, _audio = await dial_queue(lab)
    session = await wait_for_bridge(lab, client.dialog_ids.call_id)
    assert session.metadata["dest_endpoint_id"] == "bedroom1"
    exited = [event for event in lab.queue_events if event["event_type"] == "exited" and event["queue_id"] == lab.identity]
    assert len(exited) == 1
    assert exited[0]["reason"] == "queue_timeout" and exited[0]["outcome"] == "timeout"
    assert exited[0]["disposition"] == "forwarded" and exited[0]["destination"] == "Support"
    assert any(event["event_type"] == "answered" and event["queue_id"] == other for event in lab.queue_events)
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert not lab.manager.waiting and not lab.manager.reservations and not lab.calls.sessions


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("recipient_leaves", [False, True], ids=["caller-first", "recipient-first"])
async def test_live_sip_paging_group_sends_one_way_pcm_and_caller_bye_closes_every_leg(queue_lab, recipient_leaves, monkeypatch):
    from custom_components.voip_stack.ha.composition.paging_runtime import PagingRuntime
    lab = queue_lab
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs.clear()
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    identity = "780e47a5b85c4563a3390db63be9fd3f"
    data = {"paging_group_id": identity, "name": "Paging", "extension": "402",
            "members": ["bedroom0", "bedroom1"], "answer_timeout": 1, "timeout": 10}
    entry = SimpleNamespace(subentries={identity: SimpleNamespace(subentry_type="paging", subentry_id=identity, data=data)})
    owner = PagingRuntime(lab.hass, entry)
    _integration_services(lab.hass).adopt("paging", owner, closer=owner.close)
    from custom_components.voip_stack.ha.configuration.paging_config import paging_group_entries
    lab.roster.extend(paging_group_entries(entry))
    for phone in lab.phones:
        phone.direction = "recvonly"
    client, audio = await lab.caller()
    result = await client.invite(target="402", remote_host="127.0.0.1", remote_sip_port=lab.runtime.transport_config["sip_port"],
                                 timeout=3, audio_direction="sendonly")
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    assert client.dialog.local_audio_direction == "sendonly"
    assert len(owner.jobs) == 1
    job = next(iter(owner.jobs.values()))
    await wait_until(lambda: job.report()["state"] == "playing")
    from custom_components.voip_stack.pbx.call.session import CleanupStage
    source_session = lab.calls.get_session(client.dialog_ids.call_id)
    cleanup_entered, release_cleanup = asyncio.Event(), asyncio.Event()
    async def hold_source_cleanup(_reason):
        cleanup_entered.set()
        await release_cleanup.wait()
    source_session.add_resource("test:source-cleanup-gate", release_cleanup, hold_source_cleanup,
                                stage=CleanupStage.RESERVATION)
    async def send_samples(first_sequence, sample):
        fmt = client.dialog.send_format
        payload = struct.pack("!h", sample) * (fmt.audio_format.nominal_frame_bytes // 2)
        for sequence in range(first_sequence, first_sequence + 8):
            packet = rtp.RtpPacket(fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step, 444, payload)
            audio.sendto(rtp.build_packet(packet), (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)

    release_recipient_report = asyncio.Event()
    try:
        await send_samples(0, 2300)
        for phone in lab.phones:
            assert len(phone.invites) == 1
            assert phone.invites[0].header("Answer-Mode") == "Auto"
            assert b"a=sendonly\r\n" in phone.invites[0].body
            async with asyncio.timeout(2):
                while True:
                    raw, _ = await phone.audio.get()
                    packet = rtp.parse_packet(raw)
                    if any(packet.payload):
                        assert set(struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)) == {2300}
                        break
        if recipient_leaves:
            departed, remaining = lab.phones
            departed_id = departed.invites[0].header("Call-ID")
            from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver

            reported = asyncio.Event()
            report_termination = SipLegDriver.report_termination

            async def delay_recipient_report(driver, intent):
                if driver.leg.sip_call_id == departed_id:
                    reported.set()
                    await release_recipient_report.wait()
                return await report_termination(driver, intent)

            monkeypatch.setattr(SipLegDriver, "report_termination", delay_recipient_report)
            departed.remote_hangup()
            await wait_until(lambda: any(
                response.status_code == 200 and response.header("CSeq") == "2 BYE"
                and response.header("Call-ID") == departed_id for response in departed.requests
            ))
            await asyncio.wait_for(reported.wait(), 2)
            # Only the still-live caller can introduce these new samples after
            # the PBX acknowledges the recipient's BYE.
            await send_samples(8, -1700)
            async with asyncio.timeout(2):
                while True:
                    raw, _ = await remaining.audio.get()
                    payload = rtp.parse_packet(raw).payload
                    if payload and set(struct.unpack(f"!{len(payload) // 2}h", payload)) == {-1700}:
                        break
            while not departed.audio.empty():
                raw, _ = departed.audio.get_nowait()
                payload = rtp.parse_packet(raw).payload
                assert -1700 not in struct.unpack(f"!{len(payload) // 2}h", payload)
            assert not remaining.bye.is_set() and source_session.live
            release_recipient_report.set()
        await client.terminate()
        await asyncio.wait_for(cleanup_entered.wait(), 2)
        assert not owner.jobs
        # Child paging work has finished, but the source still owns its final
        # resource/leg cleanup. Its termination event is the complete barrier.
        assert lab.calls.get_session(source_session.call_id) is source_session
        assert not source_session.terminated.is_set()
    finally:
        release_recipient_report.set()
        release_cleanup.set()
        await client.terminate()
        await asyncio.wait_for(source_session.terminated.wait(), 2)
    assert not lab.calls.sessions
    still_connected = lab.phones[1:] if recipient_leaves else lab.phones
    assert all(phone.bye.is_set() for phone in still_connected)
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_bridge_owner_is_not_the_completion_barrier(queue_lab, monkeypatch):
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
    lab = queue_lab
    lab.manager.agent_states[lab.identity]["bedroom1"] = "paused"
    preparing, release = asyncio.Event(), asyncio.Event()
    original = SipRtpRelay.prepare
    async def start(relay, *args, **kwargs):
        preparing.set()
        await release.wait()
        return await original(relay, *args, **kwargs)
    monkeypatch.setattr(SipRtpRelay, "prepare", start)
    client, _audio = await dial_queue(lab)
    try:
        await asyncio.wait_for(preparing.wait(), 2)
        session = lab.calls.get_session(client.dialog_ids.call_id)
        assert session.owner == "queue" and session.control.application is not None
        original_application = session.control.application
        original_media = original_application.media
        assert original_media.audio_leg.attachment.current
        assert session.participants.dest_endpoint_id == ""
        assert lab.manager.waiting[lab.identity]
        task = lab.calls.task_for(session.call_id, "forward")
        assert task is not None and not task.done()
        release.set()
        await asyncio.wait_for(asyncio.shield(task), 3)
        assert session.metadata["dest_endpoint_id"] == "bedroom0"
        assert session.control.application is None
        assert lab.calls.resource_for(session.call_id, "relay").connected
        assert not lab.manager.waiting and not lab.manager.reservations
    finally:
        release.set()
        await client.terminate()
        await wait_until(lambda: lab.calls.get_session(client.dialog_ids.call_id) is None)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_runtime_shutdown_never_originates_the_waiting_call_fallback(queue_lab):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], fallback="bedroom1", no_agent_wait=5)
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    client, _audio = await dial_queue(lab)
    await lab.manager.close()
    await wait_until(lambda: lab.calls.get_session(client.dialog_ids.call_id) is None)
    assert not any(phone.invites for phone in lab.phones)
    assert not lab.manager.waiting and not lab.manager.reservations


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_to_distinct_queue_commits_one_ticket_and_preserves_source_until_commit(queue_lab):
    lab = queue_lab
    other = "761571623e9d4d28aa518eac0fcb9512"
    lab.manager.definitions[other] = QueueDefinition(other, "Support", ("bedroom0",))
    lab.manager.policies[other] = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5, "ring_timeout": 1}))
    lab.manager.agent_states[other] = {"bedroom0": "available"}
    lab.roster.append(RosterEntry(f"queue:{other}", name="Support", extension="405", ha_bridge=True,
        metadata={"virtual_endpoint": "queue", "queue_id": other, "endpoint_id": f"service:queue:{other}"}))
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], no_agent_wait=5)
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    old = lab.calls.resource_for(session.call_id, "queue")
    original_media = old.media
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Support", on_failure="resume")
    result = await asyncio.wait_for(asyncio.shield(task), 3)
    assert result.status == "connected", result
    assert old.detached and old.ticket.closed
    await wait_for_bridge(lab, session.call_id)
    assert session.metadata["dest_endpoint_id"] == "bedroom0"
    assert original_media.closed.is_set()
    assert len(lab.phones[0].invites) == 1
    assert not lab.manager.waiting and not lab.manager.reservations
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_transfer_publication_failure_restores_exact_ticket_media_and_receipt(queue_lab, monkeypatch):
    lab = queue_lab
    other = "761571623e9d4d28aa518eac0fcb9512"
    lab.manager.definitions[other] = QueueDefinition(other, "Support", ("bedroom0",))
    lab.manager.policies[other] = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5}))
    lab.manager.agent_states[other] = {"bedroom0": "paused"}
    lab.roster.extend(entry for entry in lab.manager.roster_entries() if entry.id == f"queue:{other}")
    lab.manager.agent_states[lab.identity] = {member: "paused"
        for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], no_agent_wait=5)
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    original = lab.calls.resource_for(session.call_id, "queue")
    media, ticket, receipt = original.media, original.ticket, original.commit_receipt
    control, claims = session.control, dict(session.endpoint_claims)
    await wait_until(lambda: any(event["event_type"] == "entered"
        and event["entry_id"] == ticket.entry_id for event in lab.queue_events))
    events = tuple(lab.queue_events)
    prepared = []
    prepare_state = lab.calls._prepare_state

    def reject_publication(candidate):
        application = candidate.control.application
        if (candidate is session and application is not None
                and application is not original and application.ref.identity == other and not prepared):
            assert application.commit_receipt is not None and application.commit_receipt.current
            prepared.append((application, application.commit_receipt))
            raise RuntimeError("Injected queue transfer publication failure")
        return prepare_state(candidate)

    monkeypatch.setattr(lab.calls, "_prepare_state", reject_publication)
    try:
        task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Support", on_failure="resume")
        result = await asyncio.wait_for(asyncio.shield(task), 2)
        assert result.status == "failed_resumed", result
        assert len(prepared) == 1
        rejected, rejected_receipt = prepared[0]
        assert not rejected_receipt.current and not rejected.policy.call.current
        assert session.live and session.control is control and control.application is original
        assert original.commit_receipt is receipt and receipt.current and original.policy.call.current
        assert lab.calls.resource_for(session.call_id, "queue") is original
        assert original.media is media and media.application is original and not media.closed.is_set()
        assert not original.detached and not ticket.closed
        assert tuple(lab.manager.waiting[lab.identity]) == (ticket,)
        assert not lab.manager.waiting.get(other) and not lab.manager.staged_admissions
        assert not lab.manager.reservations and dict(session.endpoint_claims) == claims
        assert not any(resource.name.startswith(("prepared_queue:", "retired_queue:"))
            for resource in session.resources)
        # Drain the bus notification order, not HA's active call lifetime.
        notified = asyncio.Event()
        unsubscribe = lab.hass.bus.async_listen_once("test_queue_transfer_barrier",
            callback(lambda _event: notified.set()))
        try:
            lab.hass.bus.async_fire("test_queue_transfer_barrier")
            await asyncio.wait_for(notified.wait(), 1)
        finally:
            unsubscribe()
        assert tuple(lab.queue_events) == events
        assert not any(phone.invites for phone in lab.phones)
    finally:
        monkeypatch.setattr(lab.calls, "_prepare_state", prepare_state)
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("blocked", ["disabled", "full"])
async def test_rejected_queue_transfer_leaves_original_ticket_media_and_claims_intact(queue_lab, blocked):
    lab = queue_lab
    other = "761571623e9d4d28aa518eac0fcb9512"
    lab.manager.definitions[other] = QueueDefinition(other, "Support", ("bedroom0",))
    lab.manager.policies[other] = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5, "max_waiting": 1, "enabled": blocked != "disabled"}))
    lab.manager.agent_states[other] = {"bedroom0": "paused"}
    lab.roster.append(RosterEntry(f"queue:{other}", name="Support", ha_bridge=True,
        metadata={"virtual_endpoint": "queue", "queue_id": other, "endpoint_id": f"service:queue:{other}"}))
    if blocked == "full":
        lab.manager.enqueue(other, "other-waiting-call", 1)
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], no_agent_wait=5)
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    original = lab.calls.resource_for(session.call_id, "queue")
    media, ticket, claims = original.media, original.ticket, dict(session.endpoint_claims)
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Support", on_failure="resume")
    result = await asyncio.wait_for(asyncio.shield(task), 2)
    assert result.status == "failed_resumed", result
    assert lab.calls.resource_for(session.call_id, "queue") is original
    assert original.media is media and not media.closed.is_set() and not original.detached
    assert not ticket.closed and tuple(lab.manager.waiting[lab.identity]) == (ticket,)
    assert not lab.manager.staged_admissions and dict(session.endpoint_claims) == claims
    assert not any(phone.invites for phone in lab.phones)
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("automatic", [False, True])
async def test_disabled_queue_forward_uses_its_fallback_before_retiring_source_queue(queue_lab, automatic):
    lab = queue_lab
    other = "1f37a89d29a9436c9ff348d94b1e7777"
    lab.manager.definitions[other] = QueueDefinition(other, "Closed queue", ("bedroom0",))
    lab.manager.policies[other] = QueuePolicy.from_data(initial_queue_policy({"enabled": False, "fallback_disabled": "bedroom1"}))
    lab.manager.agent_states[other] = {"bedroom0": "paused"}
    lab.roster.extend(entry for entry in lab.manager.roster_entries() if entry.id == f"queue:{other}")
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity],
        no_agent_wait=0.1 if automatic else 5, fallback_no_agents="Closed queue" if automatic else "")
    lab.phones[1].auto_answer = False
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    original = lab.calls.resource_for(session.call_id, "queue")
    media = original.media
    task = None
    try:
        if not automatic:
            task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Closed queue", on_failure="resume")
        await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
        task = task or lab.calls.task_for(session.call_id, "forward")
        assert not task.done()
        assert lab.calls.resource_for(session.call_id, "queue") is original
        assert original.media is media and not media.closed.is_set() and not original.detached
        assert other not in lab.manager.waiting and not lab.manager.staged_admissions
        assert not lab.phones[0].invites
        lab.phones[1].answer()
        assert (await asyncio.wait_for(asyncio.shield(task), 2)).status == "connected"
        assert session.metadata["dest_endpoint_id"] == "bedroom1"
        exited = [event for event in lab.queue_events if event["event_type"] == "exited"]
        source = [event for event in exited if event["queue_id"] == lab.identity]
        target = [event for event in exited if event["queue_id"] == other]
        assert len(source) == len(target) == 1
        assert source[0]["reason"] == ("queue_no_agents" if automatic else "transferred")
        assert source[0]["disposition"] == "forwarded" and source[0]["destination"] == "bedroom1"
        assert target[0]["reason"] == "queue_disabled" and target[0]["disposition"] == "rejected"
        assert not lab.manager.waiting and not lab.manager.reservations
    finally:
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_disabled_queue_fallback_cycle_rejects_before_retiring_original_application(queue_lab):
    lab = queue_lab
    for identity, name, fallback in (("closed-b", "Closed B", "Closed C"), ("closed-c", "Closed C", "Closed B")):
        lab.manager.definitions[identity] = QueueDefinition(identity, name, ("bedroom0",))
        lab.manager.policies[identity] = QueuePolicy.from_data(initial_queue_policy({"enabled": False, "fallback_disabled": fallback}))
        lab.manager.agent_states[identity] = {"bedroom0": "paused"}
        lab.roster.extend(entry for entry in lab.manager.roster_entries() if entry.id == f"queue:{identity}")
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], no_agent_wait=5)
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    original = lab.calls.resource_for(session.call_id, "queue")
    media, claims = original.media, dict(session.endpoint_claims)
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Closed B", on_failure="resume")
    outcome = await task
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    assert outcome.status == "failed_resumed", outcome
    assert outcome.cause is TerminalReason.ROUTE_FAILED
    assert outcome.detail == "route_hop_limit_exceeded"
    assert original.media is media and not media.closed.is_set() and not original.detached
    assert lab.calls.resource_for(session.call_id, "queue") is original
    assert dict(session.endpoint_claims) == claims
    assert set(lab.manager.waiting) == {lab.identity} and not lab.manager.staged_admissions
    assert not any(phone.invites for phone in lab.phones)
    rejected = [event for event in lab.queue_events if event["event_type"] == "exited"]
    assert {event["queue_id"] for event in rejected} == {"closed-b", "closed-c"} and len(rejected) == 2
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_disabled_after_staging_rolls_back_only_the_new_ticket(queue_lab, monkeypatch):
    from custom_components.voip_stack.ha.composition.queue.queue_application import QueueCall
    lab = queue_lab
    other = "761571623e9d4d28aa518eac0fcb9512"
    lab.manager.definitions[other] = QueueDefinition(other, "Support", ("bedroom0",))
    lab.manager.policies[other] = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5}))
    lab.manager.agent_states[other] = {"bedroom0": "paused"}
    lab.roster.append(RosterEntry(f"queue:{other}", name="Support", ha_bridge=True,
        metadata={"virtual_endpoint": "queue", "queue_id": other, "endpoint_id": f"service:queue:{other}"}))
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], no_agent_wait=5)
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    original = lab.calls.resource_for(session.call_id, "queue")
    media, ticket, claims = original.media, original.ticket, dict(session.endpoint_claims)
    staged, release = asyncio.Event(), asyncio.Event()
    original_stop_music = QueueCall.stop_music
    async def stop_music(application):
        await original_stop_music(application)
        if application is original and lab.manager.staged_admissions:
            staged.set()
            await release.wait()
    monkeypatch.setattr(QueueCall, "stop_music", stop_music)
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Support", on_failure="resume")
    try:
        await asyncio.wait_for(staged.wait(), 2)
        assert lab.calls.resource_for(session.call_id, "queue") is original
        assert not ticket.closed and tuple(lab.manager.waiting[lab.identity]) == (ticket,)
        assert not lab.manager.waiting.get(other)
        assert original.media is media and not media.closed.is_set()
        lab.manager.policies[other] = replace(lab.manager.policies[other], enabled=False)
    finally:
        release.set()
    result = await asyncio.wait_for(asyncio.shield(task), 2)
    assert result.status == "failed_resumed", result
    assert lab.calls.resource_for(session.call_id, "queue") is original
    assert original.media is media and not media.closed.is_set() and not original.detached
    assert not ticket.closed and tuple(lab.manager.waiting[lab.identity]) == (ticket,)
    assert not lab.manager.staged_admissions and not lab.manager.waiting.get(other)
    assert dict(session.endpoint_claims) == claims
    assert not any(resource.name.startswith("prepared_queue:") for resource in session.resources)
    assert not any(phone.invites for phone in lab.phones)
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_round_robin_rings_one_phone_then_pauses_only_the_real_missed_offer(queue_lab):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], strategy="round_robin", auto_pause_after=1)
    lab.phones[0].auto_answer = False
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
    assert not lab.phones[1].invites
    assert tuple(lab.manager.reservations) == ("bedroom0",)
    assert not lab.runtime.endpoints.get("bedroom1").active_call_id
    await wait_for_bridge(lab, session.call_id)
    assert session.metadata["dest_endpoint_id"] == "bedroom1"
    assert len(lab.phones[0].invites) == len(lab.phones[1].invites) == 1
    assert lab.manager.agent_states[lab.identity]["bedroom0"] == "paused"
    assert lab.manager.agent_stats[lab.identity]["bedroom0"]["consecutive_misses"] == 1
    assert lab.manager.agent_stats[lab.identity]["bedroom0"]["pause_reason"] == "no_answer"
    assert lab.manager.agent_stats[lab.identity]["bedroom1"]["consecutive_misses"] == 0
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_ordered_strategy_uses_saved_order_and_never_claims_unoffered_phone(queue_lab):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], strategy="ordered",
        agent_order=("bedroom1", "bedroom0"), auto_pause_after=1)
    client, _audio = await dial_queue(lab)
    session = await wait_for_bridge(lab, client.dialog_ids.call_id)
    assert session.metadata["dest_endpoint_id"] == "bedroom1"
    assert not lab.phones[0].invites and len(lab.phones[1].invites) == 1
    assert not lab.runtime.endpoints.get("bedroom0").active_call_id
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_caller_hangup_while_agent_rings_is_not_an_auto_pause_miss(queue_lab):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], strategy="round_robin", auto_pause_after=1)
    lab.phones[0].auto_answer = False
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert lab.manager.agent_states[lab.identity]["bedroom0"] == "available"
    assert lab.manager.agent_stats[lab.identity]["bedroom0"]["consecutive_misses"] == 0
    assert not lab.phones[1].invites


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("tcp_udp_fallback", [False, True])
async def test_dashboard_hangup_cancels_queue_sip_offers_and_releases_every_owner(queue_lab, monkeypatch, tcp_udp_fallback):
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    lab = queue_lab
    source = PhoneEndpoint(endpoint_id="browser-test", name="Test" + (" source" * 12 if tcp_udp_fallback else ""), username="Test",
        device_id="browser-test-device", kind=EndpointKind.BROWSER, availability="available")
    lab.runtime.endpoints.register(source)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    for phone in lab.phones:
        phone.auto_answer = False
        original_respond = phone.respond
        def observe_response(request, address, status, body=b"", *, phone=phone, original_respond=original_respond):
            if status == 180:
                print("Independent peer180:", {"call_id": request.header("Call-ID"),
                    "via": request.header("Via"), "udp_source": address})
            original_respond(request, address, status, body)
        monkeypatch.setattr(phone, "respond", observe_response)
    session = None
    try:
        session, document = await originate_queue_browser(lab, source)
        call_id = session.call_id
        assert session is not None
        await asyncio.wait_for(asyncio.gather(*(phone.invited.wait() for phone in lab.phones)), 2)
        invite_counts = [len(phone.invites) for phone in lab.phones]
        print("Offered clients:", [(leg.sip_call_id, leg.dialog.signaling_transport,
            leg.dialog._received_provisional) for leg in session.legs.values() if leg.dialog is not None])
        for phone in lab.phones:
            phone.invited.clear()
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": call_id,
        }, blocking=True, context=lab.context)
        print("Dashboard hangup observed:", {
            "session_live": session.live, "owner": session.owner,
            "source_claim": lab.runtime.endpoints.get(source.endpoint_id).active_call_id,
            "invites_before": invite_counts, "invites_after": [len(phone.invites) for phone in lab.phones],
            "cancels": [sum(request.method == "CANCEL" for request in phone.requests) for phone in lab.phones],
            "waiting": len(lab.manager.waiting), "reservations": len(lab.manager.reservations),
            "tasks": list(session.named_tasks),
        })
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert all(any(request.method == "CANCEL" for request in phone.requests) for phone in lab.phones)
        # Watch the independent peers for a complete former offer window after
        # the session barrier, so an accidentally resumed queue cannot redial.
        for invited in await asyncio.gather(*(asyncio.wait_for(phone.invited.wait(),
                lab.manager.policies[lab.identity].ring_timeout) for phone in lab.phones), return_exceptions=True):
            assert isinstance(invited, TimeoutError)
        assert [len(phone.invites) for phone in lab.phones] == invite_counts
        assert not lab.manager.waiting and not lab.manager.reservations
        assert not lab.calls.sessions and not session.tasks
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session is not None and session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        if session is not None:
            await asyncio.wait_for(session.terminated.wait(), 2)
            print("Explicit owner cleanup:", {"sessions": len(lab.calls.sessions),
                "waiting": len(lab.manager.waiting), "reservations": len(lab.manager.reservations),
                "tasks": len(session.tasks),
                "claims": [endpoint.endpoint_id for endpoint in lab.runtime.endpoints.endpoints if endpoint.active_call_id]})
            assert not lab.calls.sessions and not session.tasks
            assert not lab.manager.waiting and not lab.manager.reservations
            assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("operation", ["hangup", "decline"])
async def test_browser_queue_candidate_rejects_only_its_offer_and_sip_sibling_can_answer(queue_lab, monkeypatch, operation):
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    lab = queue_lab
    source = PhoneEndpoint(endpoint_id="browser-source", name="Test", username="Test",
        device_id="browser-source-device", kind=EndpointKind.BROWSER, availability="available")
    candidate = PhoneEndpoint(endpoint_id="browser-candidate", name="Candidate", username="Candidate",
        device_id="browser-candidate-device", kind=EndpointKind.BROWSER, availability="available")
    for endpoint in (source, candidate):
        lab.runtime.endpoints.register(endpoint)
    candidate_document = queue_document(lab, candidate)
    lab.roster.append(RosterEntry("Candidate", metadata={"local_ha": True,
        "endpoint_id": candidate.endpoint_id, "endpoint_kind": "browser"}))
    lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity],
        members=("bedroom0", candidate.endpoint_id))
    lab.manager.agent_states[lab.identity] = {identity: "available" for identity in lab.manager.definitions[lab.identity].members}
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    phone = lab.phones[0]
    phone.auto_answer = False
    session = None
    try:
        session, document = await originate_queue_browser(lab, source)
        call_id = session.call_id
        await asyncio.wait_for(phone.invited.wait(), 2)
        await wait_until(lambda: lab.runtime.browser_phone_states.get(candidate.endpoint_id, {}).get("state") == "ringing")
        dial = session.artifacts.dial_attempt
        assert dial is not None and dial.accepting
        offers = [offer for offer in dial.offers.pending.values()
            if offer.leg.endpoint_id == candidate.endpoint_id
            and offer.leg.media_client_id == candidate_document]
        assert len(offers) == 1
        request = {
            "device_id": candidate.device_id, "call_id": call_id,
            "expected_generation": session.generation,
        }
        if operation == 'decline':
            request.update(media_client_id=candidate_document,
                dial_id=dial.operation.operation_id)
        await lab.hass.services.async_call("voip_stack", operation, request,
            blocking=True, context=lab.context)
        await asyncio.wait_for(asyncio.shield(offers[0].completion), 2)
        assert offers[0].outcome is not None and not offers[0].outcome.answered
        assert dial.accepting
        assert not any(request.method == "CANCEL" for request in phone.requests)
        assert session.live and not session.terminated.is_set()
        assert lab.runtime.endpoints.get(source.endpoint_id).active_call_id == call_id
        assert not lab.runtime.endpoints.get(candidate.endpoint_id).active_call_id
        assert lab.manager.waiting
        assert not any(request.method == "CANCEL" for request in phone.requests)
        assert len(phone.invites) == 1
        phone.answer()
        session = await wait_for_bridge(lab, call_id)
        assert offers[0].closed
        assert session.metadata["dest_endpoint_id"] == "bedroom0"
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": call_id,
        }, blocking=True, context=lab.context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert phone.bye.is_set()
        assert not lab.calls.sessions and not session.tasks
        assert not lab.manager.waiting and not lab.manager.reservations
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
    finally:
        if session is not None and session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("remaining_contact", ["document", "last_document", "sip"])
async def test_queue_document_decline_preserves_other_contacts_of_its_account(queue_lab, remaining_contact):
    from custom_components.voip_stack.pbx.call.phases import LegPhase
    from .test_ha_bindings_ha import dashboard

    lab = queue_lab
    bindings = None
    if remaining_contact == "sip":
        candidate, bindings = await bind_shared_queue_account(lab)
        # Decline retires this dashboard document while the SIP contact keeps ringing.
        dashboard(lab.hass, {"views": [{"cards": [{
            "type": "custom:voip-stack-dashboard-card", "endpoint_id": candidate.endpoint_id,
        }]}]})
        await bindings.async_reload()
        await bindings.async_set_popup_binding(
            "test-user", "shared-queue-account-binding", candidate.endpoint_id, False)
        assert bindings.has_binding(candidate.endpoint_id)
        assert not bindings.has_popup_binding(candidate.endpoint_id)
        first_document = "queue-agent-client"
        lab.phones[0].final_status = 200
    else:
        candidate = PhoneEndpoint(endpoint_id="multi-document-agent", name="Multi document agent",
            username="multi-document-agent", device_id="multi-document-device",
            kind=EndpointKind.BROWSER, availability="available")
        lab.runtime.endpoints.register(candidate)
        lab.roster.append(RosterEntry(candidate.name, metadata={"local_ha": True,
            "endpoint_id": candidate.endpoint_id, "endpoint_kind": "browser"}))
        first_document = queue_document(lab, candidate, "first-document")
        queue_document(lab, candidate, "second-document")
    lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity],
        members=(candidate.endpoint_id, "bedroom1"))
    lab.manager.agent_states[lab.identity] = {identity: "available"
        for identity in lab.manager.definitions[lab.identity].members}
    for phone in lab.phones:
        phone.auto_answer = False
    client = session = None
    try:
        client, _audio = await dial_queue(lab)
        session = lab.calls.get_session(client.dialog_ids.call_id)
        await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
        await wait_until(lambda: lab.runtime.browser_phone_states.get(candidate.endpoint_id, {}).get("state") == "ringing")
        dial = session.artifacts.dial_attempt
        first = dial.offers.pending[f"browser:{candidate.endpoint_id}:{first_document}"]
        participant = first.participant
        assert participant is not None and session.legs[participant.leg_id] is participant

        async def decline(document_id):
            offer = dial.offers.pending[f"browser:{candidate.endpoint_id}:{document_id}"]
            await lab.hass.services.async_call("voip_stack", "decline", {
                "device_id": candidate.device_id, "call_id": session.call_id,
                "media_client_id": document_id, "dial_id": dial.operation.operation_id,
                "expected_generation": session.generation,
            }, blocking=True, context=lab.context)
            await asyncio.wait_for(asyncio.shield(offer.completion), 2)
            assert offer.closed and offer.outcome is not None and not offer.outcome.answered

        await decline(first_document)
        assert dial.accepting and session.live
        assert lab.runtime.endpoints.require(candidate.endpoint_id).active_call_id == session.call_id
        assert session.endpoint_claims[candidate.endpoint_id] == "group_candidate"
        assert not any(request.method == "CANCEL" for phone in lab.phones for request in phone.requests)
        if remaining_contact == "sip":
            await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
            assert participant.phase is LegPhase.CLOSED
            same_account = next(leg for leg in session.legs.values()
                if leg.endpoint_id == candidate.endpoint_id and leg.dialog is not None)
            assert same_account.phase is LegPhase.RINGING
            assert len(lab.phones[0].invites) == 1
            lab.phones[0].answer()
            winner = candidate.endpoint_id
        else:
            second = dial.offers.pending[f"browser:{candidate.endpoint_id}:second-document"]
            assert second.participant is participant and participant.phase is LegPhase.RINGING
            assert not second.response.done() and not second.closed
            if remaining_contact == "last_document":
                await decline("second-document")
                assert participant.phase is LegPhase.CLOSED
                assert not lab.runtime.endpoints.require(candidate.endpoint_id).active_call_id
                assert candidate.endpoint_id not in session.endpoint_claims
                assert dial.accepting
                assert not any(request.method == "CANCEL" for request in lab.phones[1].requests)
                lab.phones[1].answer()
                winner = "bedroom1"
            else:
                pending = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                    "device_id": candidate.device_id, "call_id": session.call_id,
                    "media_client_id": "second-document", "dial_id": dial.operation.operation_id,
                    "expected_generation": session.generation,
                }, blocking=True, context=lab.context))
                lab.document_tasks.append(pending)
                document = await ready_audio(lab, candidate.endpoint_id, "second-document",
                    lab.document_tasks, call_id=session.call_id, command=pending)
                await pending
                winner = candidate.endpoint_id
                assert document_audio_port(find_document_participant(session, candidate.endpoint_id)) is document.media.frame_audio
        assert await wait_for_bridge(lab, session.call_id) is session
        assert session.participants.dest_endpoint_id == winner
        assert lab.runtime.endpoints.require(winner).active_call_id == session.call_id
        assert len(lab.phones[1].invites) == 1
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert not lab.calls.sessions and not lab.manager.waiting and not lab.manager.reservations
        assert not lab.calls.endpoint_claims_snapshot() and not lab.runtime.media.owners_for("audio")
    finally:
        if client is not None:
            await client.terminate()
        if session is not None and session.live:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        if bindings is not None:
            await bindings.async_close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("blocked", ["full", "disabled"])
async def test_queue_rejection_fallback_does_not_answer_until_target_accepts(queue_lab, blocked):
    lab = queue_lab
    changes = {"max_waiting": 1, "fallback_full": "bedroom1", "fallback_disabled": "bedroom1"}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], **changes)
    if blocked == "full":
        lab.manager.enqueue(lab.identity, "another-waiter", 1)
    else:
        lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], enabled=False)
        lab.roster[:] = [entry for entry in lab.roster if entry.metadata.get("virtual_endpoint") != "queue"] + lab.manager.roster_entries()
    lab.phones[1].auto_answer = False
    client, _audio = await lab.caller()
    result = await client.invite(target="401", remote_host="127.0.0.1", remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    assert result == "ringing"
    await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
    assert client.dialog is None
    lab.phones[1].answer()
    assert await client.wait_for_final(timeout=2) == "in_call"
    session = await wait_for_bridge(lab, client.dialog_ids.call_id)
    assert session.metadata["dest_endpoint_id"] == "bedroom1"
    assert not lab.phones[0].invites
    rejected = [event for event in lab.queue_events
        if event["event_type"] == "exited" and event["call_id"] == client.dialog_ids.call_id]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == f"queue_{blocked}"
    assert rejected[0]["outcome"] == blocked
    assert rejected[0]["disposition"] == "rejected"
    assert rejected[0]["destination"] == "bedroom1"
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 2)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("blocked", ["full", "disabled"])
@pytest.mark.parametrize("fallback", ["missing-target", "Reception"])
async def test_queue_admission_preflight_failure_ends_unanswered_source(queue_lab, blocked, fallback):
    lab = queue_lab
    policy = replace(lab.manager.policies[lab.identity], max_waiting=1,
        fallback_full=fallback, fallback_disabled=fallback, enabled=blocked != "disabled")
    lab.manager.policies[lab.identity] = policy
    other = lab.manager.enqueue(lab.identity, "existing-waiter", 1) if blocked == "full" else None
    lab.roster[:] = [row for row in lab.roster if row.metadata.get("virtual_endpoint") != "queue"] + lab.manager.roster_entries()
    client, _audio = await lab.caller()
    session = None
    try:
        progress = await client.invite(target="401", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=2)
        session = lab.calls.get_session(client.dialog_ids.call_id)
        final = await client.wait_for_final(timeout=.5) if progress == "ringing" else progress
        assert final not in {"ringing", "timeout", "in_call"}
        assert client.last_sip_status_code >= 300 and client.dialog is None
        if session is not None:
            await asyncio.wait_for(session.terminated.wait(), 2)
            assert not session.answer_committed and not session.tasks
        assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()
        assert not lab.calls.relays_snapshot() and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session is not None and session.live:
            from custom_components.voip_stack.pbx.call.termination import TerminationIntent
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        if other is not None:
            lab.manager.finish(other)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("policy", ["resume", "terminate", "busy"])
async def test_forward_preflight_policy_retains_or_ends_confirmed_source(queue_lab, policy):
    lab = queue_lab
    lab.manager.agent_states[lab.identity] = {member: "paused" for member in lab.manager.definitions[lab.identity].members}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], no_agent_wait=5)
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    observer = asyncio.create_task(client.wait_for_dialog_termination(timeout=.7))
    try:
        task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="missing-target", on_failure=policy)
        outcome = await asyncio.shield(task)
        assert outcome.status == ("failed_resumed" if policy == "resume" else "ended")
        if policy == "resume":
            assert session.live and session.owner == "queue" and client.dialog is not None
            observer.cancel()
        else:
            assert await observer == "remote_hangup"
            await asyncio.wait_for(session.terminated.wait(), 2)
            assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()
    finally:
        observer.cancel()
        await asyncio.gather(observer, return_exceptions=True)
        await client.terminate()
        if session.live:
            from custom_components.voip_stack.pbx.call.termination import TerminationIntent
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_nonforwardable_source_with_bad_trunk_is_not_terminated(queue_lab):
    from homeassistant.exceptions import ServiceValidationError
    lab = queue_lab
    client, audio = await lab.caller()
    state = await client.invite(target="bedroom0", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=2)
    if state == "ringing":
        state = await client.wait_for_final(timeout=2)
    assert state == "in_call"
    session = lab.calls.get_session(client.dialog_ids.call_id)
    relay = lab.calls.resource_for(session.call_id, "relay")
    token = session.token
    try:
        with pytest.raises(ServiceValidationError):
            await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom1",
                trunk_id="missing-trunk", on_failure="terminate")
        assert session.owns(token) and client.dialog is not None
        assert lab.calls.resource_for(session.call_id, "relay") is relay
        assert not lab.phones[0].bye.is_set() and not lab.phones[1].invites
        packet = rtp.build_packet(rtp.RtpPacket(relay.right.inbound_rtp_format.payload_type, 1, 320, 0x1234,
            struct.pack("!320h", *([1234] * 320))))
        await lab.hass.loop.sock_sendto(lab.phones[0].rtp_socket, packet, ("127.0.0.1", relay.right_port))
        returned = rtp.parse_packet(await asyncio.wait_for(lab.hass.loop.sock_recv(audio, 4096), 1))
        assert struct.unpack("!320h", returned.payload) == (1234,) * 320
    finally:
        await client.terminate()


async def bind_shared_queue_account(lab, endpoint_id="bedroom0"):
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings

    endpoint = lab.runtime.endpoints.require(endpoint_id)
    lab.runtime.endpoints.update(endpoint.endpoint_id, device_id="shared-queue-account")
    endpoint = lab.runtime.endpoints.require(endpoint.endpoint_id)
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _ids: None)
    lab.runtime.ha_bindings = bindings
    await bindings.async_start()
    await bindings.async_set_popup_binding("test-user", "shared-queue-account-binding", endpoint.endpoint_id, True)
    lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity], members=(endpoint.endpoint_id,))
    lab.manager.agent_states[lab.identity] = {endpoint.endpoint_id: "available"}
    lab.phones[0].final_status = 486
    lab.phones[0].auto_answer = True
    queue_document(lab, endpoint, "queue-agent-client")
    return endpoint, bindings


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_external_call_does_not_claim_the_preferred_shared_account(queue_lab):
    lab = queue_lab
    endpoint, bindings = await bind_shared_queue_account(lab, "bedroom1")
    lab.runtime.preferred_phone_device_id = endpoint.device_id
    for phone in lab.phones:
        phone.auto_answer = False
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="source2", name="Other", username="other",
        kind=EndpointKind.SIP_ACCOUNT, availability="available"))
    source, _ = await lab.caller()
    other, _ = await lab.caller("Other", "127.0.0.3")
    try:
        assert await source.invite(target="12345", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=2) == "ringing"
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        session = lab.calls.get_session(source.dialog_ids.call_id)
        assert endpoint.endpoint_id not in session.endpoint_claims
        assert not lab.runtime.endpoints.require(endpoint.endpoint_id).active_call_id
        assert await other.invite(target=endpoint.name, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=2) == "ringing"
        await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
        assert lab.runtime.endpoints.require(endpoint.endpoint_id).active_call_id == other.dialog_ids.call_id
    finally:
        await asyncio.gather(source.terminate(), other.terminate())
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.01)
        await bindings.async_close()
        assert not lab.calls.endpoint_claims_snapshot()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("shared_transport", [False, True], ids=["separate-account", "same-account-sip-busy"])
async def test_browser_queue_winner_finishes_its_real_offer_only_after_media_commit(queue_lab, shared_transport):
    from custom_components.voip_stack.core.media import audio_ws

    lab = queue_lab
    bindings = None
    if shared_transport:
        endpoint, bindings = await bind_shared_queue_account(lab)
    else:
        endpoint = PhoneEndpoint(endpoint_id="browser-agent", name="Browser agent", username="browser-agent",
            device_id="browser-agent-device", kind=EndpointKind.BROWSER, availability="available")
        lab.runtime.endpoints.register(endpoint)
        lab.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True,
            "endpoint_id": endpoint.endpoint_id, "endpoint_kind": "browser"}))
        lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity],
            members=("bedroom0", endpoint.endpoint_id))
        lab.manager.agent_states[lab.identity] = {identity: "available" for identity in lab.manager.definitions[lab.identity].members}
        lab.phones[0].auto_answer = False
    from homeassistant.config_entries import ConfigSubentry

    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.presentation.phone_state import phone_state, phone_state_dto
    from .test_gnr_forward_ha import add_ringtone

    entry, = lab.hass.config_entries.async_entries("voip_stack")
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title="Reception", unique_id="group:" + lab.identity,
        data=normalize_group_data({"kind": "queue", "name": "Reception", "extension": "401",
            "members": list(lab.manager.definitions[lab.identity].members),
            "caller_label": "Desk", "ringtone_id": add_ringtone(lab, "desk")}, identity=lab.identity)))
    extension = "0101" if shared_transport else ""
    lab.runtime.endpoints.update("source", extension=extension)
    document_id = queue_document(lab, endpoint, "queue-agent-client")
    client, audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    worker = None
    try:
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        await wait_until(lambda: lab.runtime.browser_phone_states.get(endpoint.endpoint_id, {}).get("state") == "ringing")
        expected = {"incoming_display_name": "Desk - Source", "caller_number": extension or "source",
                    "ringtone_source": "media-source://media_source/local/desk.wav"}
        state = _account_state(lab.hass, endpoint.endpoint_id)
        assert expected.items() <= state.items()
        monitor = phone_state_dto(phone_state(lab.hass, endpoint.endpoint_id), peer_readable=lambda _: True)
        assert expected.items() <= monitor["calls"][0].items()
        assert "incoming_display_name" not in _account_state(lab.hass, "source")
        assert session.caller == "Source" and session.metadata["caller_number"] == "source"
        offer = lab.phones[0].invites[0]
        # These two fixture phones also serve as the configured SIP trunks.
        # Local hints must stay off a known provider socket.
        from custom_components.voip_stack.ha.sip.trunk_access import is_any_trunk_uri
        assert is_any_trunk_uri(lab.runtime, offer.uri)
        assert sip.name_addr_display_name(offer.header("From")) == "Source"
        assert sip.name_addr_uri(offer.header("From")).startswith("sip:source@")
        assert not offer.header("Alert-Info")
        forwarding = lab.calls.task_for(session.call_id, "forward")
        pending = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": endpoint.device_id, "call_id": session.call_id, "media_client_id": document_id,
        }, blocking=True, context=lab.context))
        lab.document_tasks.append(pending)
        document = await ready_audio(lab, endpoint.endpoint_id, document_id, lab.document_tasks,
            call_id=session.call_id, command=pending, ready=False)
        browser, worker = document.socket, document.worker
        assert not pending.done(), "A descriptor alone is not the document's READY"
        assert not any(event["event_type"] == "offer_ended" and event.get("endpoint_id") == endpoint.endpoint_id
                       for event in lab.queue_events)
        browser.send_ready()
        await asyncio.wait_for(pending, 2)
        assert (await asyncio.wait_for(asyncio.shield(forwarding), 2)).status == "connected"
        connected = _account_state(lab.hass, endpoint.endpoint_id)
        assert "incoming_display_name" not in connected and "ringtone_source" not in connected
        assert connected["peer_name"] == "Source"
        ended = [event for event in lab.queue_events if event["event_type"] == "offer_ended"]
        started = [event for event in lab.queue_events if event["event_type"] == "offer_started"]
        assert {event["endpoint_id"] for event in ended} == {endpoint.endpoint_id, "bedroom0"}
        assert sorted((e["attempt_id"], e["endpoint_id"]) for e in started) == sorted(
            (e["attempt_id"], e["endpoint_id"]) for e in ended)
        winning = [event for event in ended if event["endpoint_id"] == endpoint.endpoint_id]
        assert len(winning) == 1 and winning[0]["outcome"] == "in_call"
        assert all(event["outcome"] == "cancelled" for event in ended if event["endpoint_id"] != endpoint.endpoint_id)
        assert any(event["event_type"] == "answered" and event["endpoint_id"] == endpoint.endpoint_id for event in lab.queue_events)
        fmt = client.dialog.send_format
        samples = fmt.audio_format.nominal_frame_bytes // 2
        for index in range(8):
            packet = rtp.RtpPacket(fmt.payload_type, index, index * fmt.rtp_timestamp_step, 447,
                struct.pack(f"!{samples}h", *([2310] * samples)))
            audio.sendto(rtp.build_packet(packet), (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)
        async with asyncio.timeout(2):
            while True:
                voiced = audio_ws.decode_audio_frame(await browser.frames.get())
                if any(voiced):
                    break
        from custom_components.voip_stack.core.audio_format import parse_audio_format_token
        receive = parse_audio_format_token(browser.contracts[-1]["rx_format"])
        assert len(voiced) == receive.nominal_frame_bytes
        assert all(abs(value - 2310) <= 1 for value in struct.unpack(f"<{len(voiced)//2}h", voiced)[-64:])
        assert any(request.method == ("ACK" if shared_transport else "CANCEL") for request in lab.phones[0].requests)
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert not lab.calls.sessions and not lab.manager.waiting and not lab.manager.reservations
        assert not lab.runtime.media.owners_for("audio")
    finally:
        await client.terminate()
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        if bindings is not None:
            await bindings.async_close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_shared_queue_account_counts_noanswer_after_its_sip_branch_is_busy(queue_lab):
    lab = queue_lab
    endpoint, bindings = await bind_shared_queue_account(lab)
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity], auto_pause_after=1)
    client = None
    try:
        client, _audio = await dial_queue(lab)
        await wait_until(lambda: any(request.method == "ACK" for request in lab.phones[0].requests))
        async with asyncio.timeout(4):
            while lab.manager.agent_states[lab.identity][endpoint.endpoint_id] != "paused":
                await asyncio.sleep(.01)
        ended = [event for event in lab.queue_events if event["event_type"] == "offer_ended"]
        assert len(ended) == 1 and ended[0]["outcome"] == "timeout"
        stats = lab.manager.agent_stats[lab.identity][endpoint.endpoint_id]
        assert stats["consecutive_misses"] == 1 and stats["pause_reason"] == "no_answer"
    finally:
        if client is not None:
            identity = client.dialog_ids.call_id
            await client.terminate()
            if session := lab.calls.get_session(identity):
                await asyncio.wait_for(session.terminated.wait(), 2)
        await bindings.async_close()
        assert not lab.manager.reservations and not lab.calls.endpoint_claims_snapshot()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("caller_kind", ["browser", "sip"])
@pytest.mark.parametrize("other_agent", ["logged_out", "busy", "reserved"])
async def test_caller_member_does_not_mask_no_agents_but_other_busy_members_do(queue_lab, monkeypatch, caller_kind, other_agent):
    """Per-call absence excludes its caller, without treating other busy agents as absent."""
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

    lab = queue_lab
    source_id = "source"
    source = None
    if caller_kind == "browser":
        source = PhoneEndpoint(endpoint_id="browser-empty-caller", name="Browser caller", device_id="device-empty-caller",
            kind=EndpointKind.BROWSER, availability="available")
        source_id = source.endpoint_id
        lab.runtime.endpoints.register(source)
        lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    lab.manager.definitions[lab.identity] = replace(lab.manager.definitions[lab.identity], members=(source_id, "bedroom0"))
    lab.manager.agent_states[lab.identity] = {source_id: "available", "bedroom0": "logged_out" if other_agent == "logged_out" else "available"}
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity],
        max_wait=2, no_agent_wait=0.1, retry_delay=0.05, fallback_no_agents="bedroom1")
    other_session = other_ticket = None
    if other_agent in {"busy", "reserved"}:
        other_session = lab.calls.upsert("other-owned-call", state="in_call", owner="bridge")
        if other_agent == "busy":
            lab.calls.claim_endpoint(other_session.call_id, "bedroom0", role="destination")
        else:
            other_id = "eafcd6396efa4be7ad63e052992dce36"
            lab.manager.definitions[other_id] = QueueDefinition(other_id, "Other queue", ("bedroom0",))
            lab.manager.policies[other_id] = QueuePolicy.from_data(initial_queue_policy({"max_wait": 5}))
            lab.manager.agent_states[other_id] = {"bedroom0": "available"}
            other_ticket = lab.manager.enqueue(other_id, other_session.call_id, other_session.generation)
            assert lab.manager.claim_turn(other_ticket) == ("bedroom0",)
    session = client = None
    try:
        if source is not None:
            session, document = await originate_queue_browser(lab, source)
            call_id = session.call_id
        else:
            client, _audio = await dial_queue(lab)
            call_id = client.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        assert session.metadata["source_endpoint_id"] == source_id
        caller = next(row for row in lab.manager.get_state(lab.identity)["members"] if row["phone"] == source_id)
        assert caller["state"] == "available" and caller["online"] and caller["busy"]
        assert not lab.manager.eligible(lab.identity, call_id=call_id)
        if other_agent == "logged_out":
            await asyncio.wait_for(lab.phones[1].invited.wait(), 0.5)
            await wait_for_bridge(lab, call_id)
            exit_event, = [event for event in lab.queue_events if event["event_type"] == "exited" and event.get("call_id") == call_id]
            assert exit_event["reason"] == "queue_no_agents"
            assert exit_event["outcome"] == "no_agents"
            assert exit_event["disposition"] == "forwarded" and exit_event["destination"] == "bedroom1"
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(lab.phones[1].invited.wait(), 0.3)
            assert session.live and session.owner == "queue"
            assert not [event for event in lab.queue_events if event["event_type"] == "exited" and event.get("call_id") == call_id]
        assert not lab.phones[0].invites
    finally:
        if session is not None:
            if source is not None:
                await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": source.device_id, "call_id": session.call_id}, blocking=True, context=lab.context)
            else:
                await client.terminate()
            await asyncio.wait_for(session.terminated.wait(), 2)
        if other_ticket is not None:
            lab.manager.finish(other_ticket)
        if other_session is not None:
            await lab.calls.terminate_call_wait(other_session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        assert not lab.calls.sessions
        assert not lab.manager.waiting and not lab.manager.reservations
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("ring_timeout", [0, 0.1])
async def test_unlimited_queue_wait_preserves_offer_limit_and_caller_hangup(queue_lab, ring_timeout):
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity],
        max_wait=0, ring_timeout=ring_timeout)
    for phone in lab.phones:
        phone.auto_answer = False
    client, _audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    await wait_until(lambda: all(phone.invites for phone in lab.phones))
    application = lab.calls.resource_for(session.call_id, "queue")
    assert application.ticket.deadline is None
    if ring_timeout:
        await wait_until(lambda: all(len(phone.invites) >= 2 for phone in lab.phones))
    else:
        # No queue deadline may shorten an explicitly unlimited ringing offer.
        lab.manager.clock = lambda: application.ticket.enqueued + 4000
        await asyncio.sleep(0.15)
        assert all(len(phone.invites) == 1 for phone in lab.phones)
    assert session.live and not application.ticket.closed
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 3)
    assert not lab.manager.waiting and not lab.manager.reservations
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
