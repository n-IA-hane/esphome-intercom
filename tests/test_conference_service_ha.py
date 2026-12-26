"""Concurrent public HA hangups release native browser conference accounts."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import json
import struct
from types import SimpleNamespace
from urllib.parse import urlencode

from aiohttp import WSMsgType, WSServerHandshakeError, web
import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.apps.conference import room as mixer_room
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
from custom_components.voip_stack.ha.web.audio_ws_view import VoipAudioWebSocketView
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.ha.composition.conference import conference_manager
from custom_components.voip_stack.ha.diagnostics import registry_snapshot
from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, ready_audio, register_documents, until,
)
from .test_automation_originate_ha import lab as lab, assert_call_resources_released

pytestmark = pytest.mark.ha


async def test_inviter_hangup_cancels_pending_offer_and_preserves_committed_native_members(
    lab, monkeypatch, hass_admin_user,
):
    phones = tuple(PhoneEndpoint("conference-" + role, "Conference " + role,
        kind=EndpointKind.BROWSER, device_id="conference-" + role + "-device",
        availability="available", capabilities=frozenset({"audio"}))
        for role in ("inviter", "first", "second", "pending"))
    document_ids = tuple(phone.endpoint_id + "-document" for phone in phones)
    context = await register_documents(lab, phones, hass_admin_user, document_ids)
    group = RosterEntry("Independent conference", ha_bridge=True, metadata={
        "group_type": "conference", "members": [phone.endpoint_id for phone in phones],
        "ring_members": [phone.endpoint_id for phone in phones[1:]],
    })
    lab.roster.append(group)
    lab.runtime.directory.replace(lab.roster)
    manager = conference_manager(lab.hass, local_ip="127.0.0.1")
    tasks, sending, two_member_quanta = [], [], []
    native_mix = mixer_room.mix_frames

    def checked_mix(frames):
        outputs = native_mix(frames)
        if len(frames) == 2:
            assert outputs == list(reversed(frames)), "The actual N-1 mixer must preserve the other input"
            if all(any(frame) for frame in frames):
                two_member_quanta.append(True)
        return outputs

    monkeypatch.setattr(mixer_room, "mix_frames", checked_mix)
    try:
        inviter, _source, command = await begin_call(lab, phones[0], group.display_name,
            document_ids[0], context, tasks, receive_video=False)
        await asyncio.wait_for(command, 2)
        await until(lambda: all(lab.runtime.endpoints.require(phone.endpoint_id).active_call_id
            for phone in phones[1:]), timeout=2)
        children = tuple(lab.calls.get_session(lab.runtime.endpoints.require(phone.endpoint_id).active_call_id)
            for phone in phones[1:])
        assert len({inviter.call_id, *(child.call_id for child in children)}) == 4
        channels = tuple(await asyncio.gather(*(answer_call(lab, session, phone, document_id,
            context, tasks, accept_video=False) for session, phone, document_id in
            zip(children[:2], phones[1:3], document_ids[1:3], strict=True))))
        room = manager.rooms[group.display_name]
        invitation = lab.calls.task_for(inviter.call_id, "conference_ringing")
        assert invitation is not None and not invitation.done()
        assert children[2].state == "ringing"
        assert set(room.legs) == {inviter.call_id, children[0].call_id, children[1].call_id}
        from custom_components.voip_stack.ha.presentation.phone_state import phone_state, phone_state_dto

        def participants(readable):
            state = phone_state(lab.hass, phones[1].endpoint_id)
            return phone_state_dto(state, peer_readable=readable, hass=lab.hass)["calls"][0]

        assert participants(lambda identity: False)["conference_count"] == 3
        assert participants(lambda identity: False)["conference_peers"] == []
        assert participants(lambda identity: identity == phones[2].endpoint_id)["conference_peers"] == [phones[2].name]
        members = tuple(room.legs[session.call_id] for session in children[:2])
        receipts = tuple(session.control.application.commit_receipt for session in children[:2])
        ports = tuple(channel.media.frame_audio for channel in channels)
        attachments = tuple(port.attachment for port in ports)
        leases = tuple(port.document for port in ports)
        mixer = room._task
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": phones[0].device_id, "call_id": inviter.call_id,
        }, blocking=True, context=context)
        async with asyncio.timeout(2):
            await asyncio.gather(inviter.terminated.wait(), children[2].terminated.wait())
            await asyncio.gather(invitation, return_exceptions=True)
        assert room._task is mixer and not mixer.done() and not room._closed
        assert set(room.legs) == {session.call_id for session in children[:2]}
        assert participants(lambda identity: True)["conference_count"] == 2
        assert all(session.live and room.legs[session.call_id] is member
            and member.call.current and session.control.application.commit_receipt is receipt and receipt.current
            for session, member, receipt in zip(children[:2], members, receipts, strict=True))
        assert all(port.attachment is attachment and attachment.current
            and port.document is lease and lease.current and not port.closed
            for port, attachment, lease in zip(ports, attachments, leases, strict=True))
        assert all(lab.runtime.endpoints.require(phone.endpoint_id).active_call_id == session.call_id
            for phone, session in zip(phones[1:3], children[:2], strict=True))
        assert all(not lab.runtime.endpoints.require(phone.endpoint_id).active_call_id
            for phone in (phones[0], phones[3]))
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports

        async def microphone(channel, sample):
            format = channel.media.frame_audio.input_format
            frame = encode_audio_frame(struct.pack("<h", sample) * format.nominal_frame_samples)
            while True:
                channel.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
                await asyncio.sleep(format.frame_ms / 1000)

        async def speaker(channel, expected):
            # One other microphone's 48→16 conversion and the speaker's 16→48
            # conversion each contribute at most one integer LSB at DC. The
            # actual 16kHz mixer above remains byte-exact, so the bound is 2.
            async with asyncio.timeout(2):
                while True:
                    pcm = decode_audio_frame(await channel.socket.frames.get())
                    assert len(pcm) == channel.media.frame_audio.output_format.nominal_frame_bytes
                    values = struct.unpack(f"<{len(pcm)//2}h", pcm)
                    if max(abs(value - expected) for value in values) <= 2:
                        return

        sending = [asyncio.create_task(microphone(channel, sample))
            for channel, sample in zip(channels, (1700, -2900), strict=True)]
        await asyncio.gather(speaker(channels[0], -2900), speaker(channels[1], 1700))
        assert two_member_quanta and not any(phone.invites for phone in lab.phones)
        for task in sending:
            task.cancel()
        await asyncio.gather(*sending, return_exceptions=True)
        async with asyncio.timeout(3):
            await asyncio.gather(*(lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phone.device_id, "call_id": session.call_id,
            }, blocking=True, context=context)
                for phone, session in zip(phones[1:3], children[:2], strict=True)))
            await asyncio.gather(*(session.terminated.wait() for session in children[:2]))
        assert not manager.rooms and room._closed and mixer.done()
        assert all(port.closed and not lease.current for port, lease in zip(ports, leases, strict=True))
        assert_call_resources_released(lab)
    finally:
        for task in sending:
            task.cancel()
        await asyncio.gather(*sending, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_done"))
        await drain_tasks(tasks)


@pytest.mark.parametrize("websocket_media", [False, True])
async def test_three_browser_accounts_finish_concurrent_conference_hangups_and_can_be_reused(
    lab, monkeypatch, aiohttp_client, hass_admin_user, websocket_media,
):
    """Real READY, an independent N-1 oracle, simultaneous hangups and reuse."""
    @web.middleware
    async def signed_in(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[signed_in])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", VoipAudioWebSocketView().get)
    http = await aiohttp_client(app)
    tasks, sockets = [], []
    room_name = "Service conference"
    document_ids = ("host-browser-owner", "first-browser-owner", "second-browser-owner")
    accounts = []
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    for role in ("host", "first", "second"):
        username = "conference-" + role
        endpoint = PhoneEndpoint(endpoint_id="sip:" + username, username=username,
            name="Conference " + role, device_id=username + "-device", kind=EndpointKind.SIP_ACCOUNT,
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
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    context = await register_documents(lab, accounts, hass_admin_user, document_ids)
    assert all(bindings.has_binding(account.endpoint_id) for account in accounts)
    group, = (row for row in lab.roster if row.metadata.get("group_type") == "conference"
        and row.display_name == room_name)
    assert set(group.metadata["members"]) == {account.username for account in accounts}
    manager = conference_manager(lab.hass, local_ip="127.0.0.1")
    native_mix = mixer_room.mix_frames
    mixed_quanta = []

    def checked_mix(frames):
        outputs = native_mix(frames)
        if len(frames) == 3 and all(len(frame) == mixer_room.CONFERENCE_FRAME_BYTES for frame in frames):
            inputs = [struct.unpack("<320h", frame) for frame in frames]
            for index, output in enumerate(outputs):
                # This independent integer oracle observes the actual input
                # quantum after each microphone converter, before the speaker
                # converter. Our amplitudes stay below the mixer's limiter.
                expected = [sum(row[sample] for other, row in enumerate(inputs) if other != index)
                    for sample in range(320)]
                assert output == struct.pack("<320h", *expected)
            if all(any(frame) for frame in frames):
                mixed_quanta.append(True)
        return outputs

    monkeypatch.setattr(mixer_room, "mix_frames", checked_mix)

    async def open_document(account, document_id, *, call_id="", command=None):
        if websocket_media:
            await until(lambda: audio_ws_view._active_softphone_media_session(lab.hass,
                account.endpoint_id, document_id=document_id, call_id=call_id) is not None,
                command=command, timeout=2)
            media = audio_ws_view._active_softphone_media_session(lab.hass,
                account.endpoint_id, document_id=document_id, call_id=call_id)
            socket = await http.ws_connect("/api/voip_stack/ws?" + urlencode({
                "endpoint_id": account.endpoint_id, "call_id": media.call_id, "client_id": document_id}))
            sockets.append(socket)
            async with asyncio.timeout(2):
                while True:
                    message = await socket.receive()
                    assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                    if message.type == WSMsgType.TEXT and "rx_format" in (contract := json.loads(message.data)):
                        break
            await socket.send_json({"type": "audio_ready"})
        else:
            document = await ready_audio(lab, account.endpoint_id, document_id, tasks,
                call_id=call_id, command=command)
            media, socket, contract = document.media, document.socket, document.socket.contracts[-1]
        port = media.frame_audio
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert contract["selected_tx_rtp_format"] == contract["selected_rx_rtp_format"] == ""
        assert port.document is not None and port.document.current
        assert contract["tx_format"] == port.input_format.wire_token()
        assert contract["rx_format"] == port.output_format.wire_token()
        return SimpleNamespace(media=media, socket=socket, port=port,
            lease=port.document, owner=port.document.owner,
            tx=parse_audio_format_token(contract["tx_format"]),
            rx=parse_audio_format_token(contract["rx_format"]))

    async def command(service, account, document_id, **values):
        pending = asyncio.create_task(lab.hass.services.async_call("voip_stack", service, {
            "device_id": account.device_id, "media_client_id": document_id,
            "send_video": False, **values}, blocking=True, context=context))
        tasks.append(pending)
        channel = await open_document(account, document_id, call_id=values.get("call_id", ""), command=pending)
        await asyncio.wait_for(asyncio.shield(pending), 2)
        return channel

    async def exchange(channels, samples, *, mixed=True):
        async def microphone(channel, sample):
            pcm = encode_audio_frame(struct.pack("<h", sample) * channel.tx.nominal_frame_samples)
            while True:
                if websocket_media:
                    await channel.socket.send_bytes(pcm)
                else:
                    channel.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=pcm))
                await asyncio.sleep(channel.tx.frame_ms / 1000)

        async def expected_mix(channel, own):
            expected = sum(samples) - own
            # Each integer 48→16kHz microphone conversion can truncate by one
            # LSB. Their N-1 sum is exact at the checked mixer boundary above.
            # The 16→48kHz polyphase DC loss is <0.421 LSB even at full scale,
            # so that final integer conversion adds at most one LSB. With two
            # other microphones the steady speaker bound is exactly 3 LSB.
            # Same-rate point-to-point audio and zero self-signal stay exact.
            bound = len(channels) if mixed and expected else 0
            observed = []
            try:
                async with asyncio.timeout(2):
                    while True:
                        if websocket_media:
                            message = await channel.socket.receive()
                            assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                            if message.type != WSMsgType.BINARY:
                                continue
                            raw = message.data
                        else:
                            raw = await channel.socket.frames.get()
                        pcm = decode_audio_frame(raw)
                        assert len(pcm) == channel.rx.nominal_frame_bytes
                        values = struct.unpack(f"<{len(pcm)//2}h", pcm)
                        if max(abs(value - expected) for value in values) <= bound:
                            return
                        if len(observed) < 12:
                            observed.append((len(values), min(values), max(values)))
            except TimeoutError:
                raise AssertionError(("No bounded N-1 speaker quantum", own, bound, channel.tx, channel.rx,
                    dict(channel.port.counters), observed)) from None

        sending = [asyncio.create_task(microphone(channel, sample))
            for channel, sample in zip(channels, samples, strict=True)]
        try:
            await asyncio.gather(*(expected_mix(channel, own)
                for channel, own in zip(channels, samples, strict=True)))
        finally:
            for task in sending:
                task.cancel()
            await asyncio.gather(*sending, return_exceptions=True)

    seen_call_ids = set()
    try:
        for cycle in range(2):
            host = await command("call", accounts[0], document_ids[0], destination=room_name)
            await until(lambda: all(_account_state(lab.hass, account.endpoint_id)["state"] == "ringing"
                for account in accounts[1:]), timeout=2)
            states = [_account_state(lab.hass, account.endpoint_id) for account in accounts]
            assert states[0]["state"] == "in_call" and states[0]["direction"] == "outgoing"
            assert all(state["direction"] == "incoming" and state["can_answer"] for state in states[1:])
            call_ids = [state["call_id"] for state in states]
            assert len(set(call_ids)) == 3 and not seen_call_ids.intersection(call_ids)
            seen_call_ids.update(call_ids)
            channels = [host, *await asyncio.gather(*(command("answer", account, document_id, call_id=call_id)
                for account, document_id, call_id in zip(accounts[1:], document_ids[1:], call_ids[1:], strict=True)))]
            assert all(_account_state(lab.hass, account.endpoint_id)["state"] == "in_call" for account in accounts)
            room = manager.rooms[room_name]
            mixer = room._task
            assert set(room.legs) == set(call_ids) and mixer is not None and not mixer.done()
            sessions = [lab.calls.get_session(call_id) for call_id in call_ids]
            for account, session, channel, document_id in zip(accounts, sessions, channels, document_ids, strict=True):
                participant = find_document_participant(session, account.endpoint_id)
                assert document_audio_port(participant) is channel.port
                assert participant.media_client_id == document_id
                assert session.controllers.document_grant_for(participant.leg_id) is not None
                assert room.legs[session.call_id].call.current
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
            before_mix = len(mixed_quanta)
            await exchange(channels, (1000 + cycle, 2000 + cycle, 4000 + cycle))
            assert len(mixed_quanta) > before_mix
            await exchange(channels, (1000 + cycle, 0, 0))

            if websocket_media:
                # Observing pages cannot acquire a document's committed grant.
                first = channels[0]
                with pytest.raises(WSServerHandshakeError) as denied:
                    await http.ws_connect("/api/voip_stack/ws?" + urlencode({
                        "endpoint_id": accounts[0].endpoint_id, "call_id": call_ids[0],
                        "client_id": "different-document"}))
                assert denied.value.status == 409
                channels[0] = await open_document(accounts[0], document_ids[0], call_id=call_ids[0])
                await asyncio.wait_for(first.owner.released.wait(), 2)
                assert channels[0].port is first.port and channels[0].lease is not first.lease
                assert not first.lease.current and not first.lease.send(bytes(first.tx.nominal_frame_bytes))
                assert room._task is mixer and set(room.legs) == set(call_ids)
                assert document_audio_port(find_document_participant(sessions[0], accounts[0].endpoint_id)) is first.port
                await exchange(channels, (1111 + cycle, 2222 + cycle, 4444 + cycle))

            release = asyncio.Event()
            async def hangup(account, call_id):
                await release.wait()
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": account.device_id, "call_id": call_id,
                }, blocking=True, context=context)
            hangups = [asyncio.create_task(hangup(account, call_id))
                for account, call_id in zip(accounts, call_ids, strict=True)]
            release.set()
            async with asyncio.timeout(3):
                await asyncio.gather(*hangups)
                await asyncio.gather(*(session.terminated.wait() for session in sessions))
                await asyncio.gather(*(channel.owner.released.wait() for channel in channels))
            assert all(task.done() and task.exception() is None for task in hangups)
            assert all(not channel.lease.current and channel.lease.released.is_set()
                and channel.port.closed for channel in channels)
            assert room._closed and not room.legs and mixer.done() and room._task is None
            assert room._close_task is not None and room._close_task.done()
            assert not manager.rooms
            assert_call_resources_released(lab)
            registry = registry_snapshot.snapshot(lab.calls)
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
            assert all(_account_state(lab.hass, account.endpoint_id)["state"] == "idle" for account in accounts)
            async with asyncio.timeout(2):
                await asyncio.gather(*(lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": account.device_id, "call_id": call_id,
                }, blocking=True, context=context) for account, call_id in zip(accounts, call_ids, strict=True)))
        assert len(seen_call_ids) == 6 and not any(phone.invites for phone in lab.phones)

        host = await command("call", accounts[0], document_ids[0], destination=accounts[1].name)
        ordinary_session = lab.calls.get_session(host.media.call_id)
        assert ordinary_session is not None and ordinary_session.call_id not in seen_call_ids
        await until(lambda: _account_state(lab.hass, accounts[1].endpoint_id)["state"] == "ringing", timeout=2)
        peer = await command("answer", accounts[1], document_ids[1], call_id=ordinary_session.call_id)
        await exchange((host, peer), (4321, -2345), mixed=False)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": accounts[0].device_id, "call_id": ordinary_session.call_id,
        }, blocking=True, context=context)
        async with asyncio.timeout(2):
            await ordinary_session.terminated.wait()
        assert not manager.rooms
        assert_call_resources_released(lab)
        assert all(_account_state(lab.hass, account.endpoint_id)["state"] == "idle" for account in accounts)
    finally:
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_done"))
        await asyncio.gather(*(socket.close() for socket in sockets))
        await drain_tasks(tasks)
        await bindings.async_close()
        lab.runtime.ha_bindings = None
