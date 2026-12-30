"""The dashboard transfer action with independent SIP phones and RTP."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import math
import struct
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.services import browser_originate
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from

from .native_document_test_inputs import (
    answer_call,
    begin_call,
    connect_pair,
    connect_video,
    drain_tasks,
    exchange_pcm,
    register_documents,
)
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_queue_call_ha import queue_lab as queue_lab
from .test_voicemail_ha import configured_tts_provider as configured_tts_provider

pytestmark = pytest.mark.ha


async def wait_for(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


def document_resources(session, endpoint_id):
    """Capture exact production objects, without creating ownership in the fixture."""
    leg = find_document_participant(session, endpoint_id)
    assert leg is not None
    port = document_audio_port(leg)
    grant = session.controllers.document_grant_for(leg.leg_id)
    assert leg.driver is not None and port is not None and grant is not None
    assert port.document is not None
    return leg, leg.driver, port, grant, port.document


def assert_same_document(session, endpoint_id, expected):
    """A surviving document keeps each original participant and media object."""
    for current, original in zip(document_resources(session, endpoint_id), expected, strict=True):
        assert current is original


async def assert_document_drained(document, resources):
    """Observe production cleanup before the fixture may cancel its workers."""
    await asyncio.wait_for(asyncio.shield(document.worker), 3)
    assert document.owner.released.is_set()
    assert resources[4].released.is_set()
    assert resources[2].closed


async def verify_baresip_duplex(document, peer, recording_directory):
    """Move real PCM both ways, then close the dialog and inspect its real WAV."""
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token

    browser = document.socket
    while not browser.frames.empty():
        browser.frames.get_nowait()
    fmt = parse_audio_format_token(browser.contracts[-1]["tx_format"])
    for index in range(round(600 / fmt.frame_ms)):
        samples = [
            int(7000 * math.sin(
                2 * math.pi * 733 * (index * fmt.nominal_frame_samples + offset)
                / fmt.sample_rate
            ))
            for offset in range(fmt.nominal_frame_samples)
        ]
        browser.messages.put_nowait(SimpleNamespace(
            type=WSMsgType.BINARY,
            data=audio_ws.encode_audio_frame(struct.pack(f"<{len(samples)}h", *samples)),
        ))
        await asyncio.sleep(fmt.frame_ms / 1000)
    incoming = []
    while not browser.frames.empty():
        frame = audio_ws.decode_audio_frame(browser.frames.get_nowait())
        incoming.extend(struct.unpack(f"<{len(frame) // 2}h", frame))
    assert len(incoming) >= 800 and max(abs(x) for x in incoming) > 1000
    playback = parse_audio_format_token(browser.contracts[-1]["rx_format"])
    incoming_powers = {
        frequency: abs(sum(
            value * complex(
                math.cos(2 * math.pi * frequency * index / playback.sample_rate),
                math.sin(2 * math.pi * frequency * index / playback.sample_rate),
            )
            for index, value in enumerate(incoming)
        ))
        for frequency in (450, 650, 733)
    }
    assert max(incoming_powers, key=incoming_powers.get) == 650
    await asyncio.to_thread(peer.hangup)
    await asyncio.wait_for(asyncio.shield(document.worker), 3)
    await asyncio.to_thread(peer.close)
    received = []
    for path in recording_directory.glob("*-dec.wav"):
        with wave.open(str(path), "rb") as audio:
            rate = audio.getframerate()
            received.extend(struct.unpack(
                f"<{audio.getnframes()}h", audio.readframes(audio.getnframes())
            ))
    assert len(received) > 800
    powers = {
        frequency: abs(sum(
            value * complex(
                math.cos(2 * math.pi * frequency * index / rate),
                math.sin(2 * math.pi * frequency * index / rate),
            )
            for index, value in enumerate(received)
        ))
        for frequency in (450, 650, 733)
    }
    assert max(powers, key=powers.get) == 733


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_card_transfers_retained_sip_peer_to_mailbox_when_peer_rejects_refer(
    queue_lab, monkeypatch, tmp_path, hass_admin_user,
):
    """UI transfer owns local mailbox adoption even when the peer returns 405."""
    from homeassistant.core import callback
    from custom_components.voip_stack.core import rtp, sip
    from custom_components.voip_stack.ha.directory.directory_runtime import routing_snapshot
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.configuration.const import EVENT_VOICEMAIL_RECEIVED
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentries
    from custom_components.voip_stack.pbx.plan.roster import find_entry
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    from .test_browser_logical_availability_ha import resources

    lab = queue_lab
    entry = config_entry(lab.hass)
    lab.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "voicemail": {"enabled": True, "tts_entity_id": "tts.test", "language": "en"}})
    mailbox = next(row for row in phone_subentries(entry) if row.data.get("username") == "bedroom1")
    lab.hass.config_entries.async_update_subentry(entry, mailbox, data={**mailbox.data,
        "voicemail": {"enabled": True, "max_seconds": 5}})
    card = PhoneEndpoint(endpoint_id="mailbox-transfer-card", name="Mailbox card",
        username="mailbox-transfer-card", device_id="mailbox-transfer-device", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    context = await register_documents(
        lab, (card, card), hass_admin_user,
        ("mailbox-transfer-owner", "mailbox-next-owner"),
    )
    tasks = []
    assert find_entry(routing_snapshot(lab.runtime), "voicemail.bedroom1") is None
    recording, saved, references = asyncio.Event(), asyncio.Queue(), []

    @callback
    def state(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def deposited(event):
        saved.put_nowait(event.data)

    remove_state = lab.hass.bus.async_listen(CALL_EVENT, state)
    remove_saved = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, deposited)
    caller, audio = await lab.caller()
    native_receive = caller.protocol.datagram_received

    def receive(raw, address):
        try:
            message = sip.parse_message(raw)
        except sip.SipError:
            native_receive(raw, address)
            return
        if message.method == "REFER":
            references.append(message)
            caller.transport.sendto(sip.build_uas_response(message, 405, "Method Not Allowed"), address)
        else:
            native_receive(raw, address)

    monkeypatch.setattr(caller.protocol, "datagram_received", receive)
    archive = await get_archive(lab.hass)
    try:
        assert await caller.invite(target=card.username, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        document = await answer_call(
            lab, session, card, "mailbox-transfer-owner", context, tasks
        )
        first_resources = document_resources(session, card.endpoint_id)
        assert await caller.wait_for_final(timeout=3) == "in_call"
        result = await lab.hass.services.async_call("voip_stack", "transfer", {
            "device_id": card.device_id, "call_id": call_id,
            "destination": "voicemail.bedroom1"}, blocking=True, return_response=True,
            context=context)
        assert result["success"], result
        await asyncio.wait_for(recording.wait(), 4)
        assert caller.dialog is not None and caller.dialog.call_id == call_id
        assert references == []  # The PBX owns its local mailbox route without delegating REFER.
        await assert_document_drained(document, first_resources)
        position = 0
        for sequence in range(20):
            fmt = caller.dialog.send_format
            assert fmt.encoding == "L16" and fmt.sample_rate == 16000
            count = fmt.audio_format.nominal_frame_samples
            values = [round(10000 * math.sin(2 * math.pi * 650 * (position + index) / 16000))
                      for index in range(count)]
            packet = rtp.build_packet(rtp.RtpPacket(fmt.payload_type, sequence, position, 0x425242,
                struct.pack(f"!{count}h", *values)))
            await lab.hass.loop.sock_sendto(audio, packet,
                (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port))
            position += count
            await asyncio.sleep(fmt.frame_ms / 1000)
        await caller.terminate()
        deposited_message = await asyncio.wait_for(saved.get(), 4)
        assert deposited_message["mailbox_id"] == "bedroom1"
        rate = 48000
        recorded = b"".join([frame async for frame in archive.pcm_frames(deposited_message["message_id"], "bedroom1")])
        samples = struct.unpack(f"<{len(recorded) // 2}h", recorded)
        assert len(samples) >= 9600
        def power(frequency):
            return abs(sum(value * complex(math.cos(2 * math.pi * frequency * index / rate),
                math.sin(2 * math.pi * frequency * index / rate)) for index, value in enumerate(samples)))
        assert power(650) > 10 * max(power(450), power(900))
        await wait_for(lambda: not lab.calls.sessions)
        assert resources(lab)["call_scoped_quiescent"] and not lab.runtime.rtp_port_pool.snapshot().used_ports
        next_caller, _audio = await lab.caller()
        assert await next_caller.invite(target=card.username, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
        assert next_caller.dialog_ids.call_id != call_id
        next_session = lab.calls.get_session(next_caller.dialog_ids.call_id)
        next_document = await answer_call(
            lab, next_session, card, "mailbox-next-owner", context, tasks
        )
        next_resources = document_resources(next_session, card.endpoint_id)
        assert await next_caller.wait_for_final(timeout=3) == "in_call"
        await next_caller.terminate()
        await wait_for(lambda: not lab.calls.sessions)
        assert resources(lab)["call_scoped_quiescent"] and not lab.runtime.rtp_port_pool.snapshot().used_ports
        await assert_document_drained(next_document, next_resources)
    finally:
        remove_state()
        remove_saved()
        for session in tuple(lab.calls.sessions.values()):
            if session.live:
                await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        await caller.close()
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_a"}], indirect=True)
@pytest.mark.parametrize("reject", [False, True])
@pytest.mark.parametrize("incoming", [False, True])
async def test_browser_transfer_service_moves_peer_to_registered_phone(
    registered_phones, trunks, monkeypatch, tmp_path, reject, incoming,
    hass_admin_user, sensor_absent=False,
):
    """The public transfer preserves the exact SIP peer and its duplex media."""
    runtime = trunks
    endpoint = PhoneEndpoint(
        endpoint_id="transfer-browser",
        name="Operator",
        device_id="transfer-browser-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    )
    context = await register_documents(
        runtime, (endpoint,), hass_admin_user, ("transfer-browser-media",)
    )
    if sensor_absent:
        runtime.hass.states.async_remove("sensor.voip_phonebook")
        assert runtime.hass.states.get("sensor.voip_phonebook") is None
    monkeypatch.setattr(
        browser_originate, "_resolve_target_device", AsyncMock(return_value=None)
    )
    tasks = []
    session = None
    try:
        if incoming:
            await asyncio.to_thread(registered_phones[0].command, "/dial Operator")
            await wait_for(
                lambda: runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
            )
            call_id = runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
            session = runtime.calls.get_session(call_id)
            operator_audio = await answer_call(
                runtime, session, endpoint, "transfer-browser-media", context, tasks
            )
        else:
            session, operator_audio, command = await begin_call(
                runtime, endpoint, "transfer_a", "transfer-browser-media", context, tasks
            )
            call_id = session.call_id
            await command
            # The call action may return on 180. The actual peer is manual.
            with pytest.raises(ServiceValidationError, match="established call"):
                await runtime.hass.services.async_call(
                    "voip_stack", "transfer",
                    {"device_id": endpoint.device_id, "call_id": call_id,
                     "destination": "transfer_b"},
                    blocking=True, return_response=True, context=context,
                )
            await asyncio.to_thread(registered_phones[0].wait_for, "Incoming call", 3)
            await asyncio.to_thread(registered_phones[0].command, "/accept")
        await wait_for(
            lambda: runtime.calls.get_session(call_id) is session
            and session.live and session.state == "in_call"
        )
        operator_resources = document_resources(session, endpoint.endpoint_id)
        from custom_components.voip_stack.ha.presentation.dialog_info import snapshot

        dialogs = snapshot(runtime.runtime, endpoint.endpoint_id)
        assert len(dialogs) == 1
        assert dialogs[0].peer_endpoint_id == "transfer_a"
        assert dialogs[0].peer_user == "transfer_a"
        original_session = runtime.calls.get_session(call_id)
        original_sip_leg, = [
            leg for leg in original_session.legs.values()
            if leg.endpoint_id == "transfer_a"
        ]
        original_driver = original_sip_leg.driver
        original_audio = original_sip_leg.media.audio
        wire_id = original_sip_leg.sip_call_id
        original_client = sip_calls.sip_client_for(runtime.calls, wire_id)
        original_dialog = original_client.dialog if original_client is not None else None
        from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager

        manager = sip_endpoint_manager(runtime.hass)
        original_key = manager.dialog_key(wire_id) if incoming else None
        if incoming:
            assert original_key is not None
        else:
            assert original_client is not None and original_dialog is not None
        foreign_phone = runtime.runtime.endpoints.require("transfer_c")
        foreign_entity = er.async_get(runtime.hass).async_get_or_create(
            "event", "voip_stack", "transfer-c-call",
            config_entry=config_entry(runtime.hass),
            suggested_object_id="transfer_c_call",
        )
        runtime.runtime.endpoints.update(
            "transfer_c", device_id="other-phone",
            entity_ids=(*foreign_phone.entity_ids, foreign_entity.entity_id),
        )
        with pytest.raises(ServiceValidationError, match="does not own"):
            await runtime.hass.services.async_call(
                "voip_stack", "transfer",
                {"device_id": "other-phone", "call_id": call_id,
                 "destination": "transfer_b"},
                blocking=True, return_response=True, context=context,
            )
        if reject:
            runtime.runtime.endpoints.update("transfer_b", dnd=True)
        response = await runtime.hass.services.async_call(
            "voip_stack", "transfer",
            {"device_id": endpoint.device_id, "call_id": call_id,
             "destination": "transfer_b"},
            blocking=True, return_response=True, context=context,
        )
        if sensor_absent:
            assert runtime.hass.states.get("sensor.voip_phonebook") is None
        if reject:
            assert not response["success"] and response["status"] == 486, response
            assert runtime.calls.get_session(call_id).live
            assert original_session.legs.get(original_sip_leg.leg_id) is original_sip_leg
            assert original_sip_leg.driver is original_driver
            assert original_sip_leg.media.audio is original_audio
            assert_same_document(session, endpoint.endpoint_id, operator_resources)
            if incoming:
                assert _integration_services(runtime.hass).get("udp_listener").remote_uri_for_call(wire_id)
                assert manager.dialog_key(wire_id) == original_key
            else:
                assert sip_calls.sip_client_for(runtime.calls, wire_id) is original_client
                assert original_client.dialog is original_dialog
            await runtime.hass.services.async_call(
                "voip_stack", "hangup", {"device_id": endpoint.device_id},
                blocking=True, context=context,
            )
            await wait_for(lambda: not runtime.calls.sessions)
            assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
            await assert_document_drained(operator_audio, operator_resources)
            return
        assert response["success"], str(response)
        await wait_for(lambda: runtime.calls.get_session(call_id) is original_session
            and original_session.state == "in_call"
            and set(original_session.endpoint_claims) == {"transfer_a", "transfer_b"})
        assert not runtime.runtime.endpoints.get(endpoint.endpoint_id).active_call_id
        assert original_session.legs.get(original_sip_leg.leg_id) is original_sip_leg
        assert original_sip_leg.driver is original_driver
        assert original_sip_leg.media.audio is original_audio
        if incoming:
            assert manager.dialog_key(wire_id) == original_key
        else:
            assert sip_calls.source_sip_client_for(runtime.calls, call_id) is original_client
            assert original_client.dialog is original_dialog
        await assert_document_drained(operator_audio, operator_resources)
        for peer in registered_phones[:2]:
            await asyncio.to_thread(peer.read)
            assert peer.output.count("Call established") == 1, peer.output
        remaining = original_session
        relay = runtime.calls.resource_for(remaining.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets >= 30 and relay.right_tx_packets >= 30)
        await asyncio.to_thread(registered_phones[0].hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports

        for peer in registered_phones:
            await asyncio.to_thread(peer.close)
        for name, expected in (("transfer_a", 550), ("transfer_b", 450)):
            found = False
            for path in (tmp_path / name).glob("*-dec.wav"):
                with wave.open(str(path), "rb") as audio:
                    rate = audio.getframerate()
                    samples = struct.unpack(
                        f"<{audio.getnframes()}h", audio.readframes(audio.getnframes())
                    )[-1600:]
                if len(samples) < 800:
                    continue
                powers = {
                    frequency: abs(
                        sum(
                            value
                            * complex(
                                math.cos(2 * math.pi * frequency * index / rate),
                                math.sin(2 * math.pi * frequency * index / rate),
                            )
                            for index, value in enumerate(samples)
                        )
                    )
                    for frequency in (450, 550, 650)
                }
                found |= (
                    max(powers, key=powers.get) == expected and powers[expected] > 10000
                )
            assert found, f"{name} did not receive the transferred peer's audio"

    finally:
        if session is not None and session.live:
            await runtime.calls.terminate_call_wait(
                session.call_id,
                intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_complete"),
            )
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("operator", ["local-a", "local-b"])
@pytest.mark.parametrize("reject", [False, True, "prepare"])
async def test_local_pair_transfer_to_sip_keeps_the_retained_phone(
    trunks, registered_phones, operator, reject, tmp_path, monkeypatch, hass_admin_user,
):
    """Both original roles retain their exact document through common transfer."""
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.ha.automation.automation_routing import automation_event_type
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state

    runtime = trunks
    phones = tuple(
        PhoneEndpoint(
            endpoint_id=identity,
            device_id="device-" + identity,
            name=identity,
            kind=EndpointKind.BROWSER,
            availability="available",
            capabilities=frozenset({"audio", "dtmf", "video"}),
        )
        for identity in ("local-a", "local-b")
    )
    document_ids = ("owner-a", "owner-b")
    context = await register_documents(runtime, phones, hass_admin_user, document_ids)
    tasks = []
    session = None
    detach = None
    try:
        session, documents = await connect_pair(runtime, phones, document_ids, context, tasks)
        call_id = session.call_id
        original_control = session.control
        original_connection = runtime.calls.resource_for(call_id, "relay")
        original = {phone.endpoint_id: document_resources(session, phone.endpoint_id)
                    for phone in phones}
        events = []
        detach = runtime.hass.bus.async_listen(
            CALL_EVENT, lambda event: events.append(automation_event_type(event.data))
        )
        retained = "local-b" if operator == "local-a" else "local-a"
        failed_invites = []
        if reject is True:
            runtime.runtime.endpoints.update("transfer_c", dnd=True)
        elif reject == "prepare":
            from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

            async def fail(client, **_kwargs):
                failed_invites.append(client)
                raise OSError("injected destination INVITE failure")

            monkeypatch.setattr(SipCallClient, "invite", fail)
        result = await runtime.hass.services.async_call(
            "voip_stack", "transfer",
            {"device_id": "device-" + operator, "destination": "transfer_c",
             "call_id": call_id},
            blocking=True, return_response=True, context=context,
        )
        if reject:
            assert not result["success"] and result["status"] == (
                503 if reject == "prepare" else 486
            )
            if reject == "prepare":
                assert result["state"] == "protocol_error"
                assert len(failed_invites) == 1
            assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
            assert session.live and session.state == "in_call"
            assert not {"answered", "connected"}.intersection(events)
            assert session.control is original_control
            assert runtime.calls.resource_for(call_id, "relay") is original_connection
            assert find_document_participant(session, "local-b").state == "in_call"
            for identity, resources in original.items():
                assert_same_document(session, identity, resources)
            await exchange_pcm(documents[operator].socket, documents[retained].socket, 7000)
            await runtime.hass.services.async_call(
                "voip_stack", "hangup", {"device_id": "device-" + operator},
                blocking=True, context=context,
            )
        else:
            assert result["success"], result
            assert runtime.calls.get_session(call_id) is session and session.state == "in_call"
            assert runtime.calls.resource_for(call_id, "relay") is not original_connection
            assert find_document_participant(session, operator) is None
            assert session.controllers.document_grant_for(original[operator][0].leg_id) is None
            assert not runtime.runtime.endpoints.get(operator).active_call_id
            assert runtime.runtime.endpoints.get(retained).active_call_id == call_id
            assert_same_document(session, retained, original[retained])
            await assert_document_drained(documents[operator], original[operator])
            try:
                await runtime.hass.services.async_call(
                    "voip_stack", "hangup",
                    {"device_id": "device-" + operator, "call_id": call_id},
                    blocking=True, context=context,
                )
            except ServiceValidationError:
                pass
            assert session.live, "A retired phone must not hang up the retained conversation"
            state = await runtime.hass.services.async_call(
                "voip_stack", "get_phone_state", {"device_id": "device-" + retained},
                blocking=True, return_response=True, context=context,
            )
            assert len(state["calls"]) == 1, "Media and signaling legs must not appear as two calls"
            assert _account_state(runtime.hass, retained)["target_device_id"] == runtime.runtime.endpoints.get("transfer_c").device_id
            retained_document = documents[retained]
            media = audio_ws_view._active_softphone_media_session(
                runtime.hass, retained, document_id=original[retained][3].document_id,
                call_id=call_id,
            )
            assert media is not None
            assert media.frame_audio is original[retained][2]
            browser = retained_document.socket
            assert not browser.closed and not retained_document.worker.done()
            await verify_baresip_duplex(retained_document, registered_phones[2], tmp_path / "transfer_c")
            await assert_document_drained(retained_document, original[retained])
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        for identity, document in documents.items():
            await assert_document_drained(document, original[identity])
    finally:
        if detach is not None:
            detach()
        if session is not None and session.live:
            await runtime.calls.terminate_call_wait(
                session.call_id,
                intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_complete"),
            )
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_c"}], indirect=True)
@pytest.mark.parametrize("operator", ["local-a", "local-b"])
@pytest.mark.parametrize("outcome", ["cancel", "video_change"])
async def test_cancel_local_transfer_resumes_the_original_conversation(
    trunks, registered_phones, operator, outcome, hass_admin_user, tmp_path,
):
    """Cancel preserves the old pair; optional camera changes preserve valid audio."""
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.ha.services.browser_video_intent import async_apply_send_video_intent
    from custom_components.voip_stack.drivers.ws.video_ws_frames import _VIDEO_ACCESS_UNIT, _VIDEO_HEADER

    runtime = trunks
    if outcome == "video_change":
        runtime.runtime.transport_config.update({
            CONF_SIP_VIDEO: True,
            CONF_VIDEO_CAMERA_SEND: True,
        })
    phones = tuple(
        PhoneEndpoint(
            endpoint_id=name,
            device_id="device-" + name,
            name=name,
            kind=EndpointKind.BROWSER,
            availability="available",
            capabilities=frozenset({"audio", "dtmf", "video"}),
        )
        for name in ("local-a", "local-b")
    )
    document_ids = ("owner-a", "owner-b")
    context = await register_documents(runtime, phones, hass_admin_user, document_ids)
    tasks = []
    session = None
    transfer = None
    try:
        session, documents = await connect_pair(runtime, phones, document_ids, context, tasks)
        call_id = session.call_id
        original_token = session.token
        original_control = session.control
        original_connection = runtime.calls.resource_for(call_id, "relay")
        original = {phone.endpoint_id: document_resources(session, phone.endpoint_id)
                    for phone in phones}
        retained = "local-b" if operator == "local-a" else "local-a"
        previous_video = None
        if outcome == "video_change":
            await wait_for(lambda: browser_media_descriptor(
                runtime.calls, call_id, retained
            ).get("native_video") is not None)
            previous_video = browser_media_descriptor(runtime.calls, call_id, retained)["native_video"]
            assert previous_video.current
        transfer = asyncio.create_task(runtime.hass.services.async_call(
            "voip_stack", "transfer",
            {"device_id": "device-" + operator, "call_id": call_id,
             "destination": "transfer_c"},
            blocking=True, return_response=True, context=context,
        ))
        await wait_for(lambda: any(
            leg.endpoint_id == "transfer_c" and leg.state == "remote_ringing"
            for leg in session.legs.values()
        ))
        from custom_components.voip_stack.core.media import audio_ws
        ringing = documents[retained].socket.frames
        async with asyncio.timeout(1):
            while True:
                frame = audio_ws.decode_audio_frame(await ringing.get())
                samples = struct.unpack(f"<{len(frame) // 2}h", frame)
                if max(samples) > 1600 and min(samples) < -1600:
                    break
        assert documents[operator].socket.frames.empty()
        if outcome == "cancel":
            transfer.cancel()
        else:
            # Camera intent does not revoke the established audio membership.
            assert await async_apply_send_video_intent(runtime.hass, retained, True)
            assert previous_video.current
            assert browser_media_descriptor(runtime.calls, call_id, retained)["video_active"]
            for identity, resources in original.items():
                assert_same_document(session, identity, resources)
            video_media, sender = await connect_video(
                runtime, session, retained, original[retained][3].document_id, tasks
            )
            _receiver_media, receiver = await connect_video(
                runtime, session, operator, original[operator][3].document_id, tasks
            )
            # Opaque encoded units exercise the real frame socket/consumer path.
            # Pixel decoding remains covered by the native browser video lanes.
            frame = _VIDEO_HEADER.pack(_VIDEO_ACCESS_UNIT, 1, 18000) + b"camera-before-transfer"
            sender.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
            assert await asyncio.wait_for(receiver.frames.get(), 1) == frame
            assert video_media.port is document_video_port(original[retained][0])
            await exchange_pcm(documents["local-a"].socket, documents["local-b"].socket, 7000)
            await exchange_pcm(documents["local-b"].socket, documents["local-a"].socket, 9000)
            await asyncio.to_thread(registered_phones[2].command, "/accept")
        response, = await asyncio.wait_for(asyncio.gather(transfer, return_exceptions=True), 4)
        if outcome != "cancel" and isinstance(response, BaseException):
            raise response
        if outcome == "cancel":
            assert isinstance(response, asyncio.CancelledError)
            assert session.live and session.state == "in_call"
            assert session.control is original_control
            assert runtime.calls.resource_for(call_id, "relay") is original_connection
            assert not runtime.runtime.endpoints.get("transfer_c").active_call_id
            assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
            for identity, resources in original.items():
                assert_same_document(session, identity, resources)
            await exchange_pcm(documents["local-a"].socket, documents["local-b"].socket, 7000)
            await exchange_pcm(documents["local-b"].socket, documents["local-a"].socket, 9000)
            await runtime.hass.services.async_call(
                "voip_stack", "hangup", {"device_id": "device-" + operator, "call_id": call_id},
                blocking=True, context=context,
            )
        else:
            # The removed bridge rejected a late video toggle because its
            # detach had not prepared video. Common membership admits the
            # valid audio and retires that exact optional video separately.
            assert response["success"], response
            assert runtime.calls.get_session(call_id) is session
            assert session.token == original_token and session.state == "in_call"
            current_connection = runtime.calls.resource_for(call_id, "relay")
            assert current_connection is not original_connection
            assert_same_document(session, retained, original[retained])
            assert find_document_participant(session, operator) is None
            assert not runtime.runtime.endpoints.require(operator).active_call_id
            assert runtime.runtime.endpoints.require("transfer_c").active_call_id == call_id
            await assert_document_drained(documents[operator], original[operator])
            assert not previous_video.current
            assert document_video_port(original[retained][0]) is video_media.port
            assert not video_media.port.closed
            await previous_video.component.stop()
            await original_connection.stop()
            assert runtime.calls.resource_for(call_id, "relay") is current_connection
            assert_same_document(session, retained, original[retained])
            assert not previous_video.current
            assert not documents[retained].socket.closed
            await wait_for(lambda: browser_media_descriptor(
                runtime.calls, call_id, retained
            ).get("native_video") is not previous_video)
            assert not browser_media_descriptor(runtime.calls, call_id, retained)["video_active"]
            await verify_baresip_duplex(
                documents[retained], registered_phones[2], tmp_path / "transfer_c"
            )
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        for identity, document in documents.items():
            await assert_document_drained(document, original[identity])
        assert not runtime.runtime.media.owners_for("audio")
        assert not runtime.runtime.media.owners_for("video")
    finally:
        if transfer is not None and not transfer.done():
            transfer.cancel()
            await asyncio.gather(transfer, return_exceptions=True)
        if session is not None and session.live:
            await runtime.calls.terminate_call_wait(
                session.call_id,
                intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_complete"),
            )
        await drain_tasks(tasks)
    assert not runtime.calls.sessions


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("operator", ["local-a", "local-b"])
@pytest.mark.parametrize("blocked", ["", "local-a", "local-b"])
async def test_local_pair_transfer_to_trunk_preserves_participant_access(
    trunks, operator, blocked, hass_admin_user,
):
    """Both original accounts constrain the Plan admitted for the retained peer."""
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries

    runtime = trunks
    phones = tuple(
        PhoneEndpoint(
            endpoint_id=name,
            device_id="device-" + name,
            name=name,
            kind=EndpointKind.BROWSER,
            availability="available",
            capabilities=frozenset({"audio", "dtmf"}),
        )
        for name in ("local-a", "local-b")
    )
    store_manual_roster_entries(runtime.hass, [RosterEntry("Outside", number="12345")])
    document_ids = ("owner-a", "owner-b")
    context = await register_documents(runtime, phones, hass_admin_user, document_ids)
    tasks = []
    session = None
    try:
        session, documents = await connect_pair(runtime, phones, document_ids, context, tasks)
        call_id = session.call_id
        original_control = session.control
        original_connection = runtime.calls.resource_for(call_id, "relay")
        original = {phone.endpoint_id: document_resources(session, phone.endpoint_id)
                    for phone in phones}
        if blocked:
            await runtime.hass.services.async_call(
                "voip_stack", "set_external_call_access",
                {"device_id": "device-" + blocked, "allowed": False},
                blocking=True, context=context,
            )
            result = await runtime.hass.services.async_call(
                "voip_stack", "transfer",
                {"device_id": "device-" + operator, "call_id": call_id,
                 "destination": "Outside"},
                blocking=True, return_response=True, context=context,
            )
            assert result == {
                "schema_version": 1,
                "success": False,
                "call_id": call_id,
                "destination": "Outside",
                "replaces_call_id": "",
                "status": 403,
                "state": "external_calls_disabled",
            }
            assert session.live and session.state == "in_call"
            assert session.control is original_control
            assert runtime.calls.resource_for(call_id, "relay") is original_connection
            assert not any(phone.invites for phone in runtime.phones)
            assert find_document_participant(session, "local-b").state == "in_call"
            for identity, resources in original.items():
                assert_same_document(session, identity, resources)
            await exchange_pcm(documents["local-a"].socket, documents["local-b"].socket, 7000)
            await exchange_pcm(documents["local-b"].socket, documents["local-a"].socket, 9000)
            await runtime.hass.services.async_call(
                "voip_stack", "hangup", {"device_id": "device-" + operator, "call_id": call_id},
                blocking=True, context=context,
            )
        else:
            result = await runtime.hass.services.async_call(
                "voip_stack", "transfer",
                {"device_id": "device-" + operator, "call_id": call_id,
                 "destination": "Outside"},
                blocking=True, return_response=True, context=context,
            )
            assert result["success"], result
            assert len(runtime.phones[0].invites) == 1 and not runtime.phones[1].invites
            assert runtime.phones[0].last_request.uri.startswith("sip:12345@")
            assert session.policy.outbound_trunk_id == "home"
            retained = "local-b" if operator == "local-a" else "local-a"
            assert_same_document(session, retained, original[retained])
            assert find_document_participant(session, operator) is None
            await assert_document_drained(documents[operator], original[operator])
            runtime.phones[0].remote_hangup()
            await wait_for(lambda: not runtime.calls.sessions)
            assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
            from custom_components.voip_stack.ha.runtime.entry import sip_trunks

            assert sip_trunks(runtime.hass)["home"].ready
            assert not sip_trunks(runtime.hass)["home"]._outbound_dialogs
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        for identity, document in documents.items():
            await assert_document_drained(document, original[identity])
    finally:
        if session is not None and session.live:
            await runtime.calls.terminate_call_wait(
                session.call_id,
                intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_complete"),
            )
        await drain_tasks(tasks)
