"""A retained browser audio WebSocket retires when its RTP backend becomes local."""

import asyncio
import hashlib
import json
import struct
from unittest.mock import AsyncMock

from aiohttp import web, WSMsgType
import pytest
from homeassistant.core import Context
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack import (
    audio_ws,
    audio_ws_view,
    video_ws_view,
    endpoint_runtime,
    softphone_originate,
)
from custom_components.voip_stack.const import (
    CONF_SIP_VIDEO,
    CONF_VIDEO_CAMERA_SEND,
    CONF_VIDEO_TRANSCODING,
    CALL_EVENT,
)
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.directory_runtime import async_refresh_directory
from custom_components.voip_stack.ha_bindings import HaCardBindings
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.local_softphone_runtime import (
    async_setup_local_softphone_bridge,
    async_shutdown_local_softphone_bridge,
)
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.store import config_entry
from custom_components.voip_stack.trigger import VoipCallTrigger
from custom_components.voip_stack.automation_routing import automation_event_type
from .test_browser_logical_availability_ha import resources
from .test_local_video_parking_ha import until, assert_color
from .test_parking_card_video_pickup_ha import vp8_picture
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("video", [True, False], ids=["retained-video", "audio-only"])
async def test_retained_live_RTP_audio_socket_returns_to_local_backend(
    trunks, monkeypatch, tmp_path, aiohttp_client, hass_admin_user, video
):
    lab = trunks
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_SIP_VIDEO: True,
            CONF_VIDEO_CAMERA_SEND: True,
            CONF_VIDEO_TRANSCODING: True,
            "parking": {**entry.data["parking"], "enabled": True},
            "legacy_phone_references": {
                "browser:local-a": "local-a",
                "browser:local-b": "local-b",
            },
        },
    )
    lab.runtime.transport_config.update(
        {
            CONF_SIP_VIDEO: True,
            CONF_VIDEO_CAMERA_SEND: True,
            CONF_VIDEO_TRANSCODING: True,
        }
    )
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    for name in ("local-a", "local-b"):
        row = ConfigSubentry(
            subentry_type="phone",
            title=name,
            unique_id="phone:" + name,
            data={
                "endpoint_id": name,
                "kind": "sip_account",
                "name": name,
                "username": name,
                "password": "isolated-test-only",
                "video_enabled": True,
                "send_video": video,
                "ha_bindings": [
                    {"source": "migration", "reference": "legacy_ha_phone:" + name}
                ],
            },
        )
        lab.hass.config_entries.async_add_subentry(entry, row)
        lab.runtime.endpoints.register(
            PhoneEndpoint(
                endpoint_id=name,
                name=name,
                username=name,
                device_id="device-" + name,
                kind=EndpointKind.SIP_ACCOUNT,
                availability="available",
                capabilities=frozenset({"audio", "video", "dtmf"}),
            )
        )
        from homeassistant.helpers import entity_registry as er

        entity = er.async_get(lab.hass).async_get_or_create(
            "event",
            "voip_stack",
            "live-audio-" + name,
            config_entry=entry,
            suggested_object_id="live_audio_" + name.replace("-", "_"),
        )
        lab.runtime.endpoints.update(name, entity_ids=(entity.entity_id,))
        lab.runtime.endpoints.subentry_ids[name] = row.subentry_id
    bindings = lab.runtime.ha_bindings = HaCardBindings(
        lab.hass, entry, lab.runtime, lambda _: None
    )
    await bindings.async_start()
    lab.roster[:] = await async_refresh_directory(lab.hass)
    lab.runtime.directory.replace(lab.roster)
    monkeypatch.setattr(
        softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1")
    )
    monkeypatch.setattr(
        softphone_originate, "_resolve_target_device", AsyncMock(return_value=None)
    )
    bridge = async_setup_local_softphone_bridge(lab.hass)
    context = Context(user_id=hass_admin_user.id)
    record = {"video": video, "boundaries": [], "PCM": [], "video_frames": []}
    events = []
    remove_events = lab.hass.bus.async_listen(
        CALL_EVENT, lambda event: events.append(dict(event.data))
    )

    async def route(payload, _description, _context):
        record.setdefault("route_windows", []).append(
            {
                "call_id": payload["call"]["call_id"],
                "callee": payload["call"].get("callee"),
            }
        )
        if payload["call"].get("callee") == "701":
            record["preliminary_call_id"] = payload["call"]["call_id"]
            record["preliminary_generation"] = payload["call"]["generation"]

    trigger = VoipCallTrigger(
        lab.hass, TriggerConfig("voip_stack.route_requested", options={})
    )
    detach = await trigger.async_attach_runner(route)

    @web.middleware
    async def authenticated(request, handler):
        request["hass_user"] = hass_admin_user
        return await handler(request)

    app = web.Application(middlewares=[authenticated])
    app["hass"] = lab.hass
    app.router.add_get("/api/voip_stack/ws", audio_ws_view.VoipAudioWebSocketView().get)
    app.router.add_get(
        "/api/voip_stack/video_ws", video_ws_view.VoipVideoWebSocketView().get
    )
    http = await aiohttp_client(app)
    sockets = []
    capture_task = None
    clients = {"local-a": "audio-owner-local-a", "local-b": "audio-owner-local-b"}

    def save():
        (tmp_path / "live-audio-backend-witness.json").write_text(
            json.dumps(record, indent=2) + "\n"
        )

    async def service(name, data):
        return await lab.hass.services.async_call(
            "voip_stack",
            name,
            data,
            blocking=True,
            return_response=name in {"park", "get_phone_state"},
            context=context,
        )

    async def open_channel(endpoint, channel, call_id):
        path = "/api/voip_stack/" + ("ws" if channel == "audio" else "video_ws")
        ws = await http.ws_connect(
            path
            + "?endpoint_id="
            + endpoint
            + "&call_id="
            + call_id
            + "&client_id="
            + clients[endpoint]
        )
        sockets.append(ws)
        async with asyncio.timeout(3):
            while True:
                message = await ws.receive()
                assert message.type == WSMsgType.TEXT, message
                hello = message.json()
                if (channel == "audio" and "tx_format" in hello) or (
                    channel == "video" and "encoding" in hello
                ):
                    break
        if channel == "audio":
            await ws.send_json({"type": "audio_ready"})
        record["boundaries"].append(
            {
                "endpoint": endpoint,
                "channel": channel,
                "socket_id": id(ws),
                "HELLO": hello,
            }
        )
        return ws, hello

    async def receive_pcm(ws, expected):
        async with asyncio.timeout(2):
            while True:
                message = await ws.receive()
                assert message.type not in {
                    WSMsgType.CLOSE,
                    WSMsgType.CLOSED,
                    WSMsgType.ERROR,
                }, message
                if message.type != WSMsgType.BINARY:
                    continue
                pcm = audio_ws.decode_audio_frame(message.data)
                values = struct.unpack("<" + str(len(pcm) // 2) + "h", pcm)
                if values and all(abs(value - expected) <= 1 for value in values):
                    return len(pcm)

    async def duplex(boundaries, label, values):
        for sender, receiver, level in (
            ("local-a", "local-b", values[0]),
            ("local-b", "local-a", values[1]),
        ):
            ws, hello = boundaries[sender]
            fmt = parse_audio_format_token(hello["tx_format"])
            pcm = struct.pack("<h", level) * (fmt.nominal_frame_bytes // 2)
            await ws.send_bytes(audio_ws.encode_audio_frame(pcm))
            size = await receive_pcm(boundaries[receiver][0], level)
            assert (
                size
                == parse_audio_format_token(
                    boundaries[receiver][1]["rx_format"]
                ).nominal_frame_bytes
            )
            record["PCM"].append(
                {
                    "phase": label,
                    "sender": sender,
                    "receiver": receiver,
                    "s16": level,
                    "bytes": size,
                }
            )

    async def send_pictures(boundaries, picture, timestamp, label):
        for sender, receiver in (("local-a", "local-b"), ("local-b", "local-a")):
            packet = struct.pack("!BBI", 1, 1, timestamp) + picture
            await boundaries[sender][0].send_bytes(packet)
            async with asyncio.timeout(2):
                while True:
                    message = await boundaries[receiver][0].receive()
                    assert message.type not in {
                        WSMsgType.CLOSE,
                        WSMsgType.CLOSED,
                        WSMsgType.ERROR,
                    }, message
                    if message.type == WSMsgType.BINARY:
                        break
            assert message.data == packet
            record["video_frames"].append(
                {
                    "phase": label,
                    "sender": sender,
                    "timestamp": timestamp,
                    "sha256": hashlib.sha256(picture).hexdigest(),
                }
            )

    try:
        await service(
            "call",
            {
                "device_id": "device-local-a",
                "destination": "local-b",
                "media_client_id": clients["local-a"],
                "receive_video": video,
                "send_video": video,
            },
        )
        call_id = lab.runtime.endpoints.require("local-a").active_call_id
        await service(
            "answer",
            {
                "device_id": "device-local-b",
                "call_id": call_id,
                "media_client_id": clients["local-b"],
                "accept_video": video,
                "send_video": video,
            },
        )
        session = lab.calls.get_session(call_id)
        generation = session.generation
        first = {name: await open_channel(name, "audio", call_id) for name in clients}
        assert all(
            hello["media_transport"] == "local_websocket" for _, hello in first.values()
        )
        await duplex(first, "original", (6000, 9000))
        if video:
            first_video = {
                name: await open_channel(name, "video", call_id) for name in clients
            }
            before, _header = await vp8_picture("red")
            await send_pictures(first_video, before, 1000000, "original")
        parked = await service(
            "park", {"device_id": "device-local-a", "call_id": call_id}
        )
        assert parked["slot"] == "701"
        retained = await open_channel("local-b", "audio", call_id)
        retained_ws, retained_hello = retained
        old_owner = lab.runtime.media.owners_for("audio")["local-b|" + call_id]
        await until(
            lambda: (call_id, "local-b") in lab.runtime.media.sessions_for("audio")
        )
        old_session = lab.runtime.media.sessions_for("audio")[(call_id, "local-b")]
        from custom_components.voip_stack.core.media.bridge import plan_browser_audio
        plan = plan_browser_audio(old_session.audio_leg.contract.send_format,
            old_session.audio_leg.contract.recv_format)
        assert (
            retained_hello["tx_format"]
            == plan.microphone.wire_token()
        )
        assert (
            retained_hello["rx_format"]
            == old_session.audio_leg.attachment.pcm_format.wire_token()
        )
        assert old_session.audio_leg.attachment.pcm_format == plan.speaker
        assert not old_owner.released.is_set() and not retained_ws.closed
        capture_started = asyncio.Event()
        record["retained_microphone_frames"] = 0
        capture_format = parse_audio_format_token(retained_hello["tx_format"])

        async def retained_microphone():
            frame = audio_ws.encode_audio_frame(
                struct.pack("<h", 3210) * (capture_format.nominal_frame_bytes // 2)
            )
            while not retained_ws.closed:
                await retained_ws.send_bytes(frame)
                record["retained_microphone_frames"] += 1
                if record["retained_microphone_frames"] >= 4:
                    capture_started.set()
                await asyncio.sleep(capture_format.frame_ms / 1000)

        capture_task = asyncio.create_task(retained_microphone())
        await asyncio.wait_for(capture_started.wait(), 2)
        record["retained_RTP_before_pickup"] = {
            "socket_id": id(retained_ws),
            "HELLO": retained_hello,
            "backend_RTP_port": old_session.local_rtp_port,
            "backend_remote_port": old_session.remote_rtp_port,
            "owner_token": id(old_owner.token),
            "session_token": {
                "call_id": old_session.call_token.call_id,
                "generation": old_session.call_token.generation,
            },
        }
        save()
        await service(
            "call",
            {
                "device_id": "device-local-a",
                "destination": "701",
                "media_client_id": clients["local-a"],
                "receive_video": video,
                "send_video": video,
            },
        )
        assert (
            lab.calls.get_session(call_id) is session
            and session.generation == generation
            and bridge.require_call(call_id)
        )
        assert old_owner.handoff_requested.is_set()
        record["explicit_audio_retirement_requested"] = True
        picked = {"local-a": await open_channel("local-a", "audio", call_id)}
        if video:
            picked_video = {
                name: await open_channel(name, "video", call_id) for name in clients
            }
            blue, header = await vp8_picture("blue")
            assert blue != before
            await send_pictures(picked_video, blue, 2000000, "before-audio-reconnect")
            video_owner = lab.runtime.media.owners_for("video")["local-b|" + call_id]
            record["video_owner_before_audio_reconnect"] = {
                "token": id(video_owner.token),
                "websocket": id(video_owner.websocket),
                "generation": picked_video["local-b"][1]["media_generation"],
            }
        record["after_pickup_before_retirement"] = {
            "old_audio_released": old_owner.released.is_set(),
            "old_RTP_backend_still_registered": lab.runtime.media.sessions_for(
                "audio"
            ).get((call_id, "local-b"))
            is old_session,
            "new_A_HELLO": picked["local-a"][1],
            "call_owner": session.owner,
            "call_generation": session.generation,
        }
        save()
        # The retained socket is never closed by this test before this barrier.
        await asyncio.wait_for(old_owner.released.wait(), 1)
        async with asyncio.timeout(1):
            while True:
                message = await retained_ws.receive()
                if message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                    break
        capture_task.cancel()
        await asyncio.gather(capture_task, return_exceptions=True)
        assert session.live and session.generation == generation
        picked["local-b"] = await open_channel("local-b", "audio", call_id)
        assert all(
            hello["media_transport"] == "local_websocket"
            for _, hello in picked.values()
        )
        assert not lab.runtime.media.sessions_for("audio")
        assert picked["local-b"][1]["tx_format"] == picked["local-a"][1]["tx_format"]
        await duplex(picked, "returned-local", (-1230, 2310))
        await duplex(picked, "continued-local", (-4560, 5670))
        if video:
            assert (
                lab.runtime.media.owners_for("video")["local-b|" + call_id]
                is video_owner
                and not video_owner.released.is_set()
            )
            record["video_owner_after_audio_reconnect"] = {
                "token": id(video_owner.token),
                "websocket": id(video_owner.websocket),
                "generation": picked_video["local-b"][1]["media_generation"],
            }
            assert (
                record["video_owner_before_audio_reconnect"]
                == record["video_owner_after_audio_reconnect"]
            )
            await send_pictures(picked_video, blue, 3000000, "after-audio-reconnect")
            await assert_color(blue, header, channel=2)
        old = record["preliminary_call_id"]
        assert any(
            event.get("call_id") == old
            and event.get("generation") == record["preliminary_generation"]
            and automation_event_type(event) in {"ended", "missed", "failed"}
            for event in events
        )
        await service("hangup", {"device_id": "device-local-a", "call_id": call_id})
        await until(lambda: not lab.calls.sessions)
        await until(lambda: not any(resources(lab)["resource_counts"].values()))
        record["cleanup"] = resources(lab)
        await service(
            "call",
            {
                "device_id": "device-local-a",
                "destination": "local-b",
                "media_client_id": clients["local-a"],
                "send_video": False,
            },
        )
        next_id = lab.runtime.endpoints.require("local-a").active_call_id
        assert next_id != call_id
        await service(
            "answer",
            {
                "device_id": "device-local-b",
                "call_id": next_id,
                "media_client_id": clients["local-b"],
                "send_video": False,
            },
        )
        await service("hangup", {"device_id": "device-local-b", "call_id": next_id})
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
                await lab.calls.request_termination(
                    session.call_id, TerminationIntent.from_external("test_cleanup")
                )
        detach()
        remove_events()
        await http.close()
        await bindings.async_close()
        lab.runtime.ha_bindings = None
        async_shutdown_local_softphone_bridge(lab.hass)
        assert not lab.runtime.rtp_port_pool.get("used")


async def test_legacy_public_endpoint_keeps_canonical_media_lifetime(hass, phones):
    from homeassistant.core import Context
    from custom_components.voip_stack import media_call_lifetime
    from custom_components.voip_stack.call_events import fire_with_call_context

    entry = config_entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            "legacy_phone_references": {"browser:office": "office"},
        },
    )
    phones.runtime.softphones["office"] = {
        "call_id": "canonical-media-call",
        "state": "in_call",
    }
    session = phones.calls.upsert("canonical-media-call", state="in_call", owner="ha_softphone",
        endpoint_id="office")
    phones.calls.claim_endpoint(session.call_id, "office", role="destination")
    phones.calls.observe_leg(session.call_id, "browser:office", role="ha_softphone",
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
