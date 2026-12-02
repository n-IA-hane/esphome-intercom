"""Public agent login wakes an already waiting caller and retains duplex audio."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from dataclasses import replace
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components import voip_stack
from custom_components.voip_stack import audio_ws_view, services
from custom_components.voip_stack.audio_ws import encode_audio_frame
from custom_components.voip_stack.call_queues import async_set_queue_agent_state
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.store import config_entry
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner, async_release_media_owner

from .test_automation_originate_ha import assert_call_resources_released
from .test_browser_paging_ha import Browser
from .test_queue_call_ha import (
    queue_lab as queue_lab, lab as lab, trunks as trunks,
    dial_queue, wait_for_bridge, wait_until,
)

pytestmark = pytest.mark.ha


class QueueBrowser(Browser):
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
    if agent_kind == "browser":
        endpoint = PhoneEndpoint(endpoint_id="joining-browser", name="Joining browser", username="joining-browser",
            device_id="joining-browser-device", kind=EndpointKind.BROWSER, availability="available")
        lab.runtime.endpoints.register(endpoint)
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
    assert not lab.manager.has_online_agents(lab.identity)
    client, audio = await dial_queue(lab)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    application = lab.calls.resource_for(session.call_id, "queue")
    worker = None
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
        assert lab.runtime.softphones.get(endpoint.endpoint_id, {}).get("state") != "ringing"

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
                await wait_until(lambda: lab.runtime.softphones.get(endpoint.endpoint_id, {}).get("state") == "ringing")
            forwarding = lab.calls.task_for(session.call_id, "forward")
            await lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": endpoint.device_id, "call_id": session.call_id, "media_client_id": "joining-agent",
            }, blocking=True, context=context)
            await wait_until(lambda: lab.calls.resource_for(session.call_id,
                f"softphone_media_endpoint:{endpoint.endpoint_id}") is not None)
            live = audio_ws_view._active_softphone_media_session(lab.hass, endpoint.endpoint_id)
            playback = lab.calls.resource_for(session.call_id, "browser_playback")
            browser = QueueBrowser()
            owner_key = f"{endpoint.endpoint_id}|{session.call_id}"
            owner = MediaWebSocketOwner(websocket=browser, client_id="joining-agent")
            lab.runtime.media.owners_for("audio")[owner_key] = owner
            playback.attach(browser)

            async def run_browser():
                try:
                    await audio_ws_view._run_audio_session(lab.hass, browser, live,
                        endpoint_id=endpoint.endpoint_id, playback=playback,
                        handoff_requested=owner.handoff_requested)
                finally:
                    playback.detach(browser)
                    await async_release_media_owner(lab.runtime.media.owners_for("audio"),
                        lab.runtime.media.owner_lock_for("audio"), owner_key, owner)

            worker = asyncio.create_task(run_browser())
            await wait_until(lambda: bool(browser.contracts))
            browser.ready()
            assert (await asyncio.wait_for(asyncio.shield(forwarding), 2)).status == "connected"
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
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
