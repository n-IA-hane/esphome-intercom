"""Public agent login wakes an already waiting caller and retains duplex audio."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import replace
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.services import services
from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame
from custom_components.voip_stack.ha.services.queue import async_set_queue_agent_state
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.ha.configuration.store import config_entry

from .browser_document_test_inputs import connect_browser
from .native_document_test_inputs import ready_audio
from .test_automation_originate_ha import assert_call_resources_released
from .test_browser_paging_ha import Browser
from .test_queue_call_ha import (
    queue_lab as queue_lab, lab as lab, trunks as trunks,
    dial_queue, wait_for_bridge, wait_until,
)

pytestmark = pytest.mark.ha


class QueueBrowser(Browser):
    send_ready = Browser.ready

    async def close(self, **_kwargs):
        self.force_close()


async def caller_audio(lab, client, audio, marker):
    fmt = client.dialog.send_format
    assert fmt.encoding == "L16"
    samples = fmt.audio_format.nominal_frame_bytes // 2
    for sequence in range(8):
        packet = rtp.RtpPacket(fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step, 0x4132,
            struct.pack(f"!{samples}h", *([marker] * samples)))
        await lab.hass.loop.sock_sendto(audio, rtp.build_packet(packet),
            (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
        await asyncio.sleep(float(fmt.frame_ms) / 1000)


async def expect_caller_audio(lab, client, audio, marker):
    assert client.dialog.recv_format.encoding == "L16"
    async with asyncio.timeout(2):
        while True:
            packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
            if packet.payload_type != client.dialog.recv_format.payload_type or not packet.payload:
                continue
            values = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
            if all(abs(value - marker) <= 1 for value in values[-64:]):
                return


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("agent_kind,initial_state", [
    ("sip", "logged_out"), ("sip", "paused"), ("browser", "logged_out"),
], ids=["sip-login", "sip-unpause", "browser-login"])
async def test_public_agent_join_wakes_waiting_call_before_retry_and_preserves_duplex(
    queue_lab, hass_admin_user, agent_kind, initial_state,
):
    lab = queue_lab
    # A periodic retry is deliberately later than the wake-up assertion. This
    # proves the public action signals the existing ticket, not just polling.
    lab.manager.policies[lab.identity] = replace(lab.manager.policies[lab.identity],
        retry_delay=20, no_agent_wait=30, max_wait=30, ring_timeout=10)
    for peer in lab.phones:
        peer.auto_answer = False
    endpoint = lab.runtime.endpoints.require("bedroom0")
    contact = None
    if agent_kind == "browser":
        endpoint = PhoneEndpoint(endpoint_id="joining-browser", name="Joining browser", username="joining-browser",
            device_id="joining-browser-device", kind=EndpointKind.BROWSER, availability="available")
        lab.runtime.endpoints.register(endpoint)
        contact = connect_browser(lab.runtime, endpoint.endpoint_id, document_id="joining-agent",
            user_id=hass_admin_user.id)
        lab.roster.append(RosterEntry(endpoint.name, metadata={"local_ha": True,
            "endpoint_id": endpoint.endpoint_id, "endpoint_kind": "browser"}))
        lab.runtime.directory.replace(lab.roster)
        definition = lab.manager.definitions[lab.identity]
        lab.manager.definitions[lab.identity] = replace(definition,
            members=(*definition.members, endpoint.endpoint_id))
        lab.manager.agent_states[lab.identity][endpoint.endpoint_id] = "available"

    await services.async_register_services(lab.hass, {
        "set_queue_agent_state": async_set_queue_agent_state,
        "answer": voip_stack._handle_sip_answer_service,
        "hangup": voip_stack._handle_sip_hangup_service,
    })
    context = Context(user_id=hass_admin_user.id)
    # The socket fixture normally uses automation context. Real user actions
    # also require each logical phone's HA entity permission boundary.
    for identity in lab.manager.definitions[lab.identity].members:
        entity = er.async_get(lab.hass).async_get_or_create("sensor", "voip_stack",
            f"queue-join-agent-{identity}", config_entry=config_entry(lab.hass))
        lab.hass.states.async_set(entity.entity_id, "idle")
        lab.runtime.endpoints.update(identity, entity_ids=frozenset({entity.entity_id}))
    endpoint = lab.runtime.endpoints.require(endpoint.endpoint_id)

    async def agent_state(identity, state):
        await lab.hass.services.async_call("voip_stack", "set_queue_agent_state", {
            "queue": lab.identity, "phone": identity, "state": state,
        }, blocking=True, context=context)

    for identity in lab.manager.definitions[lab.identity].members:
        await agent_state(identity, initial_state if identity == endpoint.endpoint_id else "logged_out")
    assert not lab.manager.has_matching_agents(lab.identity, "online", ())
    client, audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    application = lab.calls.resource_for(session.call_id, "queue")
    worker = None
    tasks = []
    try:
        await wait_until(lambda: application.answered and not application.ticket.changed.is_set())
        assert session.owner == "queue" and session.live
        assert [ticket.call_id for ticket in lab.manager.waiting[lab.identity]] == [session.call_id]
        assert not lab.manager.reservations
        # Observe a real interval after admission with no offer to any agent.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(lab.phones[0].invited.wait(), .05)
        assert all(not peer.invites for peer in lab.phones)
        assert not any(event["event_type"] == "offer_started" for event in lab.queue_events)
        assert lab.runtime.browser_phone_states.get(endpoint.endpoint_id, {}).get("state") != "ringing"

        await agent_state(endpoint.endpoint_id, "available")
        assert any(event["event_type"] == "agent_state_changed"
            and event["endpoint_id"] == endpoint.endpoint_id
            and event["previous_state"] == initial_state and event["state"] == "available"
            for event in lab.queue_events)
        if agent_kind == "sip":
            peer = lab.phones[0]
            await asyncio.wait_for(peer.invited.wait(), 2)
            assert len(peer.invites) == 1 and not peer.answered.is_set()
            assert not lab.phones[1].invites
            peer.answer()
            await wait_for_bridge(lab, session.call_id)
            relay = lab.calls.resource_for(session.call_id, "relay")
            await caller_audio(lab, client, audio, 2310)
            async with asyncio.timeout(2):
                while True:
                    packet = rtp.parse_packet((await peer.audio.get())[0])
                    if packet.payload and set(struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)) == {2310}:
                        break
            fmt = relay.right.inbound_rtp_format
            samples = fmt.audio_format.nominal_frame_bytes // 2
            for sequence in range(8):
                packet = rtp.RtpPacket(fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step, 0x7132,
                    struct.pack(f"!{samples}h", *([3210] * samples)))
                await lab.hass.loop.sock_sendto(peer.rtp_socket, rtp.build_packet(packet),
                    ("127.0.0.1", relay.right_port))
                await asyncio.sleep(float(fmt.frame_ms) / 1000)
            await expect_caller_audio(lab, client, audio, 3210)
        else:
            async with asyncio.timeout(2):
                await wait_until(lambda: lab.runtime.browser_phone_states.get(endpoint.endpoint_id, {}).get("state") == "ringing")
            assert application.waiter is not None
            queue_owner = application.waiter
            answer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": endpoint.device_id, "call_id": session.call_id, "media_client_id": "joining-agent",
            }, blocking=True, context=context))
            tasks.append(answer)
            browser = QueueBrowser()
            document = await ready_audio(lab, endpoint.endpoint_id, "joining-agent", tasks,
                call_id=session.call_id, command=answer, boundary=browser)
            worker = document.worker
            await asyncio.wait_for(answer, 2)
            await asyncio.wait_for(asyncio.shield(queue_owner), 2)
            relay = lab.calls.resource_for(session.call_id, "relay")
            assert session.answer_committed and relay.connected
            assert document.media.frame_audio is document_audio_port(find_document_participant(session, endpoint.endpoint_id,
                media_client_id="joining-agent"))
            assert document.media.frame_audio.document.owner is document.owner
            ticket = application.ticket
            assert ticket.connected_at is not None
            assert lab.calls.resource_for(session.call_id,
                f"queue_conversation:{ticket.queue_id}:{ticket.entry_id}") == endpoint.endpoint_id
            await caller_audio(lab, client, audio, 2310)
            await wait_until(lambda: any(any(frame) for frame in browser.frames))
            received = next(frame for frame in browser.frames if any(frame))
            assert all(abs(value - 2310) <= 1 for value in struct.unpack(f"<{len(received) // 2}h", received)[-64:])
            fmt = parse_audio_format_token(browser.contracts[-1]["tx_format"])
            samples = fmt.nominal_frame_bytes // 2
            for _ in range(8):
                browser.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=encode_audio_frame(struct.pack(f"<{samples}h", *([3210] * samples)))))
                await asyncio.sleep(float(fmt.frame_ms) / 1000)
            await expect_caller_audio(lab, client, audio, 3210)
            assert all(not peer.invites for peer in lab.phones)

        assert session.answer_committed and session.metadata["dest_endpoint_id"] == endpoint.endpoint_id
        assert not lab.manager.waiting and not lab.manager.reservations
        assert any(event["event_type"] == "answered" and event["endpoint_id"] == endpoint.endpoint_id
            for event in lab.queue_events)
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)
        if worker is not None:
            await asyncio.wait_for(worker, 2)
        assert not lab.manager.waiting and not lab.manager.reservations
        assert_call_resources_released(lab)
    finally:
        await client.terminate()
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if contact is not None:
            lab.runtime.browser_documents.withdraw(contact)
