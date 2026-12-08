"""Permanent document ports survive holding, pickup and an audio reconnect.

The deleted browser/RTP/local backend change no longer exists. These real HTTP
WebSockets retain its PCM/video, exact owner, cleanup and reusable-account
invariants on the native permanent-port path.
"""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import hashlib
import json
import struct

from aiohttp import web, WSMsgType
import pytest
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view
from custom_components.voip_stack.ha.configuration.const import (
    CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING, CALL_EVENT,
)
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.trigger import VoipCallTrigger
from custom_components.voip_stack.ha.automation.automation_routing import automation_event_type
from tests.terminal_test_inputs import legacy_intent_from
from .native_document_test_inputs import register_documents, drain_tasks, until
from .test_browser_logical_availability_ha import resources
from .test_local_video_parking_ha import assert_color
from .test_parking_card_video_pickup_ha import vp8_picture
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("video", [True, False], ids=["retained-video", "audio-only"])
async def test_retained_live_document_socket_survives_park_pickup_and_audio_reconnect(
    trunks, tmp_path, aiohttp_client, hass_admin_user, video,
):
    lab = trunks
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True, CONF_VIDEO_TRANSCODING: True,
        "parking": {**entry.data["parking"], "enabled": True}})
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True,
        CONF_VIDEO_CAMERA_SEND: True, CONF_VIDEO_TRANSCODING: True})
    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, username=name,
        device_id="device-" + name, kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "video", "dtmf"})) for name in ("local-a", "local-b"))
    clients = {"local-a": "audio-owner-local-a", "local-b": "audio-owner-local-b"}
    context = await register_documents(lab, phones, hass_admin_user, tuple(clients.values()))
    record = {"video": video, "boundaries": [], "PCM": [], "video_frames": []}
    events, sockets, tasks = [], [], []
    remove_events = lab.hass.bus.async_listen(CALL_EVENT,
        lambda event: events.append(dict(event.data)))

    async def route(payload, _description, _context):
        if payload["call"].get("callee") == "701":
            record["preliminary_call_id"] = payload["call"]["call_id"]
            record["preliminary_generation"] = payload["call"]["generation"]

    trigger = VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.route_requested", options={}))
    detach = await trigger.async_attach_runner(route)

    @web.middleware
    async def authenticated(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[authenticated])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    app.router.add_get("/api/voip_stack/video_ws", video_ws_view.VoipVideoWebSocketView().get)
    http = await aiohttp_client(app)
    capture_task = None

    def save():
        (tmp_path / "live-audio-backend-witness.json").write_text(json.dumps(record, indent=2) + "\n")

    async def service(name, data):
        return await lab.hass.services.async_call("voip_stack", name, data, blocking=True,
            return_response=name in {"park", "get_phone_state"}, context=context)

    def command(name, data):
        task = asyncio.create_task(service(name, data))
        tasks.append(task)
        return task

    async def open_channel(endpoint, channel, call_id, *, pending=None):
        active = (audio_ws_view._active_softphone_media_session if channel == "audio"
            else video_ws_view._active_video_session)
        await until(lambda: active(lab.hass, endpoint, document_id=clients[endpoint],
            call_id=call_id) is not None, command=pending)
        path = "/api/voip_stack/" + ("ws" if channel == "audio" else "video_ws")
        ws = await http.ws_connect(path + "?endpoint_id=" + endpoint + "&call_id=" + call_id
            + "&client_id=" + clients[endpoint])
        sockets.append(ws)
        async with asyncio.timeout(3):
            while True:
                message = await ws.receive()
                assert message.type == WSMsgType.TEXT, message
                hello = message.json()
                if (channel == "audio" and "tx_format" in hello) or (channel == "video" and "encoding" in hello):
                    break
        if channel == "audio":
            await ws.send_json({"type": "audio_ready"})
        record["boundaries"].append({"endpoint": endpoint, "channel": channel,
            "socket_id": id(ws), "HELLO": hello})
        return ws, hello

    async def connect_pair(*, with_video):
        originate = command("call", {"device_id": "device-local-a", "destination": "local-b",
            "media_client_id": clients["local-a"], "receive_video": with_video, "send_video": with_video})
        await until(lambda: lab.runtime.endpoints.require("local-a").active_call_id,
            command=originate)
        call_id = lab.runtime.endpoints.require("local-a").active_call_id
        first = {"local-a": await open_channel("local-a", "audio", call_id, pending=originate)}
        await until(lambda: lab.runtime.browser_phone_states.get("local-b", {}).get("state") == "ringing",
            command=originate)
        answer = command("answer", {"device_id": "device-local-b", "call_id": call_id,
            "media_client_id": clients["local-b"], "accept_video": with_video, "send_video": with_video})
        first["local-b"] = await open_channel("local-b", "audio", call_id, pending=answer)
        await answer
        await originate
        await until(lambda: lab.calls.get_session(call_id).state == "in_call")
        return lab.calls.get_session(call_id), first

    async def receive_pcm(ws, expected):
        async with asyncio.timeout(2):
            while True:
                message = await ws.receive()
                assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                if message.type != WSMsgType.BINARY:
                    continue
                pcm = audio_ws.decode_audio_frame(message.data)
                values = struct.unpack("<" + str(len(pcm) // 2) + "h", pcm)
                if values and all(abs(value - expected) <= 1 for value in values):
                    return len(pcm)

    async def duplex(boundaries, label, values):
        for sender, receiver, level in (("local-a", "local-b", values[0]), ("local-b", "local-a", values[1])):
            ws, hello = boundaries[sender]
            fmt = parse_audio_format_token(hello["tx_format"])
            pcm = struct.pack("<h", level) * (fmt.nominal_frame_bytes // 2)
            async def capture():
                while True:
                    await ws.send_bytes(audio_ws.encode_audio_frame(pcm))
                    await asyncio.sleep(fmt.frame_ms / 1000)
            sending = asyncio.create_task(capture())
            try:
                size = await receive_pcm(boundaries[receiver][0], level)
            finally:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
            assert size == parse_audio_format_token(boundaries[receiver][1]["rx_format"]).nominal_frame_bytes
            record["PCM"].append({"phase": label, "sender": sender,
                "receiver": receiver, "s16": level, "bytes": size})

    async def send_pictures(boundaries, picture, timestamp, label):
        for sender, receiver in (("local-a", "local-b"), ("local-b", "local-a")):
            packet = struct.pack("!BBI", 1, 1, timestamp) + picture
            await boundaries[sender][0].send_bytes(packet)
            async with asyncio.timeout(2):
                while True:
                    message = await boundaries[receiver][0].receive()
                    assert message.type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}, message
                    if message.type == WSMsgType.BINARY:
                        break
            assert message.data == packet
            record["video_frames"].append({"phase": label, "sender": sender,
                "timestamp": timestamp, "sha256": hashlib.sha256(picture).hexdigest()})

    try:
        session, first = await connect_pair(with_video=video)
        call_id, generation = session.call_id, session.generation
        assert all(hello["media_transport"] == "websocket" for _, hello in first.values())
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        retained = find_document_participant(session, "local-b")
        identity = (retained, retained.driver, document_audio_port(retained))
        retained_ws, retained_hello = first["local-b"]
        owner_key = "local-b|" + call_id
        old_owner = lab.runtime.media.owners_for("audio")[owner_key]
        grant = session.controllers.document_grant_for(retained.leg_id)
        document_lease = document_audio_port(retained).document
        assert grant is not None and document_lease.current
        await duplex(first, "original", (6000, 9000))
        if video:
            first_video = {name: await open_channel(name, "video", call_id) for name in clients}
            video_owner = lab.runtime.media.owners_for("video")[owner_key]
            video_port = document_video_port(retained)
            before, _header = await vp8_picture("red")
            await send_pictures(first_video, before, 1000000, "original")
        parked = await service("park", {"device_id": "device-local-a", "call_id": call_id})
        assert parked["slot"] == "701"
        assert not old_owner.handoff_requested.is_set() and not old_owner.released.is_set()
        assert not retained_ws.closed
        assert session.controllers.document_grant_for(retained.leg_id) is grant
        assert document_audio_port(retained).document is document_lease and document_lease.current
        capture_started = asyncio.Event()
        record["retained_microphone_frames"] = 0
        capture_format = parse_audio_format_token(retained_hello["tx_format"])

        async def retained_microphone():
            frame = audio_ws.encode_audio_frame(struct.pack("<h", 3210) * (capture_format.nominal_frame_bytes // 2))
            while not retained_ws.closed:
                await retained_ws.send_bytes(frame)
                record["retained_microphone_frames"] += 1
                if record["retained_microphone_frames"] >= 4:
                    capture_started.set()
                await asyncio.sleep(capture_format.frame_ms / 1000)

        capture_task = asyncio.create_task(retained_microphone())
        await asyncio.wait_for(capture_started.wait(), 2)
        clients["local-a"] = "audio-owner-local-a-next"
        await register_documents(lab, (phones[0],), hass_admin_user, (clients["local-a"],))
        pickup = command("call", {"device_id": "device-local-a", "destination": "701",
            "media_client_id": clients["local-a"], "receive_video": video, "send_video": video})
        picked = {"local-a": await open_channel("local-a", "audio", call_id, pending=pickup),
            "local-b": first["local-b"]}
        await pickup
        assert lab.calls.get_session(call_id) is session and session.generation == generation
        assert (find_document_participant(session, "local-b"), retained.driver,
            document_audio_port(retained)) == identity
        assert session.controllers.document_grant_for(retained.leg_id) is grant
        assert document_audio_port(retained).document is document_lease and document_lease.current
        assert document_audio_port(retained).attachment.current
        assert lab.runtime.media.owners_for("audio")[owner_key] is old_owner
        assert not old_owner.handoff_requested.is_set() and not old_owner.released.is_set()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        capture_task.cancel()
        await asyncio.gather(capture_task, return_exceptions=True)
        record["permanent_port_survived_holding_and_pickup"] = True
        await duplex(picked, "resumed-same-socket", (-1230, 2310))
        if video:
            assert document_video_port(retained) is video_port
            picked_video = {"local-a": await open_channel("local-a", "video", call_id),
                "local-b": first_video["local-b"]}
            blue, header = await vp8_picture("blue")
            assert blue != before
            await send_pictures(picked_video, blue, 2000000, "before-audio-reconnect")
            assert lab.runtime.media.owners_for("video")[owner_key] is video_owner
        # An authorized reconnect changes only this audio socket owner. The
        # surviving leg, permanent frame port/grant and video socket stay put.
        picked["local-b"] = await open_channel("local-b", "audio", call_id)
        await asyncio.wait_for(old_owner.released.wait(), 1)
        assert old_owner.handoff_requested.is_set()
        async with asyncio.timeout(1):
            while (await retained_ws.receive()).type not in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                pass
        assert lab.runtime.media.owners_for("audio")[owner_key] is not old_owner
        assert session.live and session.generation == generation
        assert session.controllers.document_grant_for(retained.leg_id) is grant
        assert document_lease.released.is_set()
        assert document_audio_port(retained).document is not document_lease
        assert document_audio_port(retained).document.current
        await duplex(picked, "reconnected-audio", (-4560, 5670))
        if video:
            assert lab.runtime.media.owners_for("video")[owner_key] is video_owner
            assert not video_owner.released.is_set() and not picked_video["local-b"][0].closed
            await send_pictures(picked_video, blue, 3000000, "after-audio-reconnect")
            await assert_color(blue, header, channel=2)
        old = record["preliminary_call_id"]
        assert any(event.get("call_id") == old
            and event.get("generation") == record["preliminary_generation"]
            and automation_event_type(event) in {"ended", "missed", "failed"} for event in events)
        await service("hangup", {"device_id": "device-local-a", "call_id": call_id})
        await until(lambda: not lab.calls.sessions)
        await until(lambda: not any(resources(lab)["resource_counts"].values()))
        record["cleanup"] = resources(lab)
        successor, _next_audio = await connect_pair(with_video=False)
        assert successor.call_id != call_id
        await service("hangup", {"device_id": "device-local-b", "call_id": successor.call_id})
        await until(lambda: not lab.calls.sessions)
        record["subsequent_call_connected_and_cleaned"] = True
        save()
    except BaseException as error:
        record["error"] = type(error).__name__ + ": " + str(error)
        save()
        raise
    finally:
        if capture_task is not None:
            capture_task.cancel()
            await asyncio.gather(capture_task, return_exceptions=True)
        for ws in sockets:
            await ws.close()
        for session in tuple(lab.calls.sessions.values()):
            if session.live:
                await lab.calls.request_termination(session.call_id,
                    legacy_intent_from(TerminationIntent, "test_cleanup"))
        await drain_tasks(tasks)
        detach()
        remove_events()
        await http.close()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports


async def test_legacy_public_endpoint_keeps_canonical_media_lifetime(hass, phones):
    from homeassistant.core import Context
    from custom_components.voip_stack.ha.web import media_call_lifetime
    from custom_components.voip_stack.ha.presentation.call_events import fire_with_call_context

    entry = config_entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            "legacy_phone_references": {"browser:office": "office"},
        },
    )
    phones.runtime.browser_phone_states["office"] = {
        "call_id": "canonical-media-call",
        "state": "in_call",
    }
    session = phones.calls.upsert("canonical-media-call", state="in_call", owner='browser_phone',
        endpoint_id="office")
    phones.calls.claim_endpoint(session.call_id, "office", role="destination")
    phones.calls.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
        state="in_call", endpoint_id="office")
    ended, remove = media_call_lifetime.listen_for_media_call_end(
        hass, "canonical-media-call", "office"
    )
    observed = []
    detach = hass.bus.async_listen(
        CALL_EVENT, lambda event: observed.append(dict(event.data))
    )
    try:
        fire_with_call_context(
            hass,
            CALL_EVENT,
            {
                "call_id": "canonical-media-call",
                "endpoint_id": "office",
                "state": "idle",
            },
            Context(),
        )
        await hass.async_block_till_done()
        assert not ended.is_set(), "A legacy public alias cannot terminate the actual leg"
        assert observed[-1]["endpoint_id"] == "browser:office"
        assert observed[-1]["account_username"] == "office"
        phones.calls.release_endpoint_claim(session.call_id, "office")
        await asyncio.wait_for(ended.wait(), 1)
    finally:
        remove()
        detach()
