"""Concurrent public HA hangups release every browser conference account."""

import asyncio
import json
import socket
import struct
from unittest.mock import AsyncMock
from urllib.parse import urlencode

from aiohttp import WSMsgType, WSServerHandshakeError, web

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context, callback
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack import endpoint_runtime, invite_router, peer_snapshot, softphone_originate
from custom_components.voip_stack.audio_ws import decode_audio_frame, encode_audio_frame
from custom_components.voip_stack.audio_ws_view import VoipAudioWebSocketView
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.conference import conference_manager, CONFERENCE_FORMAT
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.ha_bindings import HaCardBindings
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.runtime_diagnostics import runtime_resource_snapshot
from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner
from custom_components.voip_stack.websocket_api import HA_SOFTPHONE_STATE_EVENT, _ha_softphone_state

from .test_automation_originate_ha import lab as lab, assert_call_resources_released

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("websocket_media", [False, True])
async def test_three_browser_accounts_finish_concurrent_conference_hangups_and_can_be_reused(
    lab, monkeypatch, unused_tcp_port_factory, aiohttp_client, hass_admin_user, websocket_media,
):
    """Host calls, two browser accounts answer, all hangup services finish twice."""
    @web.middleware
    async def signed_in(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[signed_in])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)
    service_context = Context(user_id=hass_admin_user.id)
    sockets = []

    async def connect_document(account, call_id, owner_id):
        ws = await http.ws_connect("/api/voip_stack/ws?" + urlencode({
            "endpoint_id": account.endpoint_id, "call_id": call_id, "client_id": owner_id}))
        sockets.append(ws)
        async with asyncio.timeout(2):
            while True:
                message = await ws.receive()
                assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                if message.type == WSMsgType.TEXT:
                    payload = json.loads(message.data)
                    if "rx_format" in payload:
                        assert payload["tx_format"] == payload["rx_format"] == CONFERENCE_FORMAT.wire_token()
                        assert payload["selected_tx_rtp_format"] == payload["selected_rx_rtp_format"] == ""
                        return ws

    await lab.calls.shutdown()
    lab.runtime.sip = lab.calls = SipEndpointRuntime(allow_dark_sessions=True)
    for _ in range(16):
        port = unused_tcp_port_factory()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", port))
        except OSError:
            continue
        break
    else:
        raise RuntimeError("No shared UDP/TCP port available")
    lab.runtime.transport_config.update(sip_port=port, sip_registrar_enabled=True)
    room_name = "Service conference"
    accounts = []
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    for role in ("host", "first", "second"):
        username = "conference-" + role
        entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", username + "-call")
        endpoint = PhoneEndpoint(endpoint_id="sip:" + username, username=username,
            name="Conference " + role, device_id=username + "-device", kind=EndpointKind.SIP_ACCOUNT,
            entity_ids={entity.entity_id},
            availability="available", capabilities=frozenset({"audio", "dtmf"}),
            conference_group=room_name, conference_ring=True)
        accounts.append(endpoint)
        lab.runtime.endpoints.register(endpoint)
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone",
            title=endpoint.name, unique_id="phone:" + endpoint.endpoint_id, data={
                "name": endpoint.name, "kind": endpoint.kind.value, "username": username,
                "conference_group": room_name, "conference_ring": True,
                "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:" + role}],
            }))
        lab.roster.append(RosterEntry(username, name=endpoint.name, metadata={
            "endpoint_id": endpoint.endpoint_id, "endpoint_kind": endpoint.kind.value, "local_ha": True}))
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    assert all(bindings.has_binding(account.endpoint_id) for account in accounts)
    members = [account.username for account in accounts]
    lab.roster.append(RosterEntry("service-conference", name=room_name, ha_bridge=True,
        metadata={"group_type": "conference", "members": members, "ring_members": members}))
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    monkeypatch.setattr(peer_snapshot, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.endpoint_group_calls.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    manager = conference_manager(lab.hass, local_ip="127.0.0.1")
    ringing = asyncio.Event()

    @callback
    def changed(_event):
        if all(_ha_softphone_state(lab.hass, account.endpoint_id)["state"] == "ringing" for account in accounts[1:]):
            ringing.set()

    unsubscribe = lab.hass.bus.async_listen(HA_SOFTPHONE_STATE_EVENT, changed)
    seen_call_ids = set()
    try:
        for cycle in range(2):
            ringing.clear()
            await lab.hass.services.async_call("voip_stack", "call", {
                "device_id": accounts[0].device_id, "destination": room_name,
                "media_client_id": "host-browser-owner",
            }, blocking=True, context=service_context)
            await asyncio.wait_for(ringing.wait(), 2)
            states = [_ha_softphone_state(lab.hass, account.endpoint_id) for account in accounts]
            assert states[0]["state"] == "in_call" and states[0]["direction"] == "outgoing"
            assert all(state["direction"] == "incoming" and state["can_answer"] for state in states[1:])
            call_ids = [state["call_id"] for state in states]
            assert len(set(call_ids)) == 3 and not seen_call_ids.intersection(call_ids)
            assert all(call_id.startswith("conference:") for call_id in call_ids)
            seen_call_ids.update(call_ids)
            await asyncio.gather(*(lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": account.device_id, "call_id": call_id,
                "media_client_id": account.username + "-browser-owner",
            }, blocking=True, context=service_context) for account, call_id in zip(accounts[1:], call_ids[1:], strict=True)))
            assert all(_ha_softphone_state(lab.hass, account.endpoint_id)["state"] == "in_call" for account in accounts)
            room = manager.rooms[room_name]
            mixer = room._task
            assert set(room.legs) == set(call_ids) and mixer is not None and not mixer.done()
            sessions = [lab.calls.get_session(call_id) for call_id in call_ids]

            # Use the permanent PCM ports and admitted document leases. The
            # independent N-1 oracle exercises the common live mixer clock.
            samples = [1000 + cycle, 2000 + cycle, 4000 + cycle]
            leases, live_sockets, document_owners = [], [], []
            for account, call in zip(accounts, sessions, strict=True):
                port = lab.calls.resource_for(call.call_id, "softphone_media")["frame_audio"]
                participant = call.browser_participant(account.endpoint_id)
                assert participant.frame_transport is port
                owner_id = ("host-browser-owner" if account is accounts[0]
                    else account.username + "-browser-owner")
                assert participant.media_client_id == owner_id
                token = call.token
                if websocket_media:
                    live_sockets.append(await connect_document(account, call.call_id, owner_id))
                    leases.append(port.document)
                    document_owners.append(lab.runtime.media.owners_for("audio")[account.endpoint_id + "|" + call.call_id])
                else:
                    leases.append(port.acquire_document(MediaWebSocketOwner(client_id=owner_id),
                        is_current=lambda call=call, token=token: call.owns(token)))
            assert not lab.runtime.rtp_port_pool.get("used")
            if websocket_media:
                async def microphone_frames():
                    for _ in range(40):
                        await asyncio.gather(*(ws.send_bytes(encode_audio_frame(
                            struct.pack("<h", sample) * CONFERENCE_FORMAT.nominal_frame_samples))
                            for ws, sample in zip(live_sockets, samples, strict=True)))
                        await asyncio.sleep(.02)

                async def expected_mix(ws, own):
                    expected = struct.pack("<h", sum(samples) - own) * CONFERENCE_FORMAT.nominal_frame_samples
                    async with asyncio.timeout(2):
                        while True:
                            message = await ws.receive()
                            assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                            if message.type == WSMsgType.BINARY and decode_audio_frame(message.data) == expected:
                                return

                sending = asyncio.create_task(microphone_frames())
                try:
                    await asyncio.gather(*(expected_mix(ws, own)
                        for ws, own in zip(live_sockets, samples, strict=True)))
                finally:
                    sending.cancel()
                    await asyncio.gather(sending, return_exceptions=True)
                # The shared document claim rejects an observing page and
                # reconnects the owning page without replacing its participant.
                first_port, first_lease = leases[0].port, leases[0]
                with pytest.raises(WSServerHandshakeError) as denied:
                    await connect_document(accounts[0], call_ids[0], "different-document")
                assert denied.value.status == 409
                live_sockets[0] = await connect_document(accounts[0], call_ids[0], "host-browser-owner")
                await document_owners[0].released.wait()
                leases[0] = first_port.document
                document_owners[0] = lab.runtime.media.owners_for("audio")[accounts[0].endpoint_id + "|" + call_ids[0]]
                assert leases[0] is not first_lease and not first_lease.current
                assert not first_lease.send(bytes(CONFERENCE_FORMAT.nominal_frame_bytes))
                assert room._task is mixer and set(room.legs) == set(call_ids)
                assert sessions[0].browser_participant(accounts[0].endpoint_id).frame_transport is first_port
            else:
                for lease, sample in zip(leases, samples, strict=True):
                    assert lease.send(struct.pack("<h", sample) * CONFERENCE_FORMAT.nominal_frame_samples)
                for lease, own in zip(leases, samples, strict=True):
                    async with asyncio.timeout(2):
                        while True:
                            frame = await lease.receive()
                            if any(frame):
                                assert frame == struct.pack("<h", sum(samples) - own) * CONFERENCE_FORMAT.nominal_frame_samples
                                break

            release = asyncio.Event()

            async def hangup(account, call_id):
                await release.wait()
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": account.device_id, "call_id": call_id,
                }, blocking=True, context=service_context)

            hangups = [asyncio.create_task(hangup(account, call_id))
                for account, call_id in zip(accounts, call_ids, strict=True)]
            release.set()
            async with asyncio.timeout(3):
                await asyncio.gather(*hangups)
                await asyncio.gather(*(session.terminated.wait() for session in sessions))
                await asyncio.gather(*(owner.released.wait() for owner in document_owners))
            await asyncio.gather(*(ws.close() for ws in live_sockets))
            assert all(task.done() and task.exception() is None for task in hangups)
            assert all(not lease.current and lease.released.is_set() and lease.port.closed for lease in leases)
            assert room._closed and not room.legs and mixer.done() and room._task is None
            assert room._close_task is not None and room._close_task.done()
            assert not manager.rooms and not manager.ha_calls
            assert_call_resources_released(lab)
            registry = lab.calls.snapshot()
            assert registry["sessions"] == registry["active_sessions"] == 0
            assert all(count == 0 for count in registry["resource_counts"].values()), registry
            assert not registry["call_ids"] and not registry["pending_call_ids"] and not registry["media_call_ids"]
            assert not registry["bridge_call_ids"] and not registry["endpoint_claims"]
            resources = runtime_resource_snapshot(lab.calls, detailed=True,
                rtp_port_pool=lab.runtime.rtp_port_pool, call_artifacts=lab.calls,
                browser_media=lab.runtime.media, runtime_tasks=lab.runtime.tasks)
            assert resources["call_scoped_quiescent"]
            assert all(count == 0 for count in resources["resource_counts"].values()), resources
            assert not resources["allocated_rtp_ports"]
            assert all(not identities for identities in resources["call_ids"].values()), resources
            assert all(_ha_softphone_state(lab.hass, account.endpoint_id)["state"] == "idle" for account in accounts)
            # Duplicate requests are harmless after completed cleanup, before
            # these same accounts originate and accept their next call.
            async with asyncio.timeout(2):
                await asyncio.gather(*(lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": account.device_id, "call_id": call_id,
                }, blocking=True, context=service_context) for account, call_id in zip(accounts, call_ids, strict=True)))
        assert len(seen_call_ids) == 6
        assert not any(phone.invites for phone in lab.phones)

        # The same host and participant can immediately make an ordinary
        # point-to-point call, with no conference owner or media left behind.
        from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_FORMATS
        from custom_components.voip_stack.local_softphone_runtime import async_setup_local_softphone_bridge
        bridge = async_setup_local_softphone_bridge(lab.hass)
        await lab.hass.services.async_call("voip_stack", "call", {
            "device_id": accounts[0].device_id, "destination": accounts[1].name,
            "media_client_id": "host-browser-owner",
        }, blocking=True, context=service_context)
        ordinary_id = _ha_softphone_state(lab.hass, accounts[0].endpoint_id)["call_id"]
        assert ordinary_id and not ordinary_id.startswith("conference:")
        await lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": accounts[1].device_id, "call_id": ordinary_id,
            "media_client_id": accounts[1].username + "-browser-owner",
        }, blocking=True, context=service_context)
        leases = [bridge.acquire_media(ordinary_id, account.endpoint_id, owner)
            for account, owner in zip(accounts[:2],
                ("host-browser-owner", accounts[1].username + "-browser-owner"), strict=True)]
        for source, destination, sample in ((0, 1, 4321), (1, 0, -2345)):
            pcm = struct.pack("<h", sample) * HA_SIP_PCM_FORMATS[0].nominal_frame_samples
            assert not bridge.send_audio(ordinary_id, accounts[source].endpoint_id, leases[source].token, pcm)
            async with asyncio.timeout(2):
                assert await bridge.receive_audio(ordinary_id, accounts[destination].endpoint_id,
                                                   leases[destination].token) == pcm
        ordinary_session = lab.calls.get_session(ordinary_id)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": accounts[0].device_id, "call_id": ordinary_id,
        }, blocking=True, context=service_context)
        async with asyncio.timeout(2):
            await ordinary_session.terminated.wait()
        assert not manager.rooms and not manager.ha_calls
        assert_call_resources_released(lab)
        assert all(_ha_softphone_state(lab.hass, account.endpoint_id)["state"] == "idle" for account in accounts)
    finally:
        unsubscribe()
        await asyncio.gather(*(ws.close() for ws in sockets))
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_done"))
        await bindings.async_close()
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
