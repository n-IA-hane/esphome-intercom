"""A card dialing a parked local video call keeps its public video intent."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port, document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_from

from .browser_document_test_inputs import connect_browser
import asyncio
import hashlib
import json
from copy import deepcopy
import struct
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.web import audio_ws_view, video_ws_view
from custom_components.voip_stack.ha.configuration.const import (
    CONF_SIP_VIDEO,
    CONF_VIDEO_CAMERA_SEND,
    CONF_VIDEO_TRANSCODING,
)
from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_FORMATS
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
from .test_local_video_parking_ha import Browser, until, assert_color
from .native_document_test_inputs import (register_documents, connect_pair, connect_video,
    ready_audio, exchange_pcm, drain_tasks)
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


async def vp8_picture(color):
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color={color}:size=160x120,noise=alls=16:allf=t:all_seed=7",
        "-frames:v",
        "1",
        "-c:v",
        "libvpx",
        "-b:v",
        "1M",
        "-crf",
        "10",
        "-threads",
        "1",
        "-f",
        "ivf",
        "pipe:1",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    ivf, error = await asyncio.wait_for(process.communicate(), 5)
    assert process.returncode == 0, error.decode()
    return ivf[44:], ivf[:32]


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_failed_park_publication_restores_exact_document_owners(trunks, hass_admin_user, monkeypatch):
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot

    lab = trunks
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    phones = tuple(PhoneEndpoint(endpoint_id=name, username=name, name=name, device_id="device-" + name,
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "video", "dtmf"}))
        for name in ("publication-a", "publication-b"))
    documents = ("publication-owner-a", "publication-owner-b")
    context = await register_documents(lab, phones, hass_admin_user, documents)
    tasks, session = [], None
    try:
        session, audio = await connect_pair(lab, phones, documents, context, tasks,
            caller_send=True, callee_send=True)
        videos = [await connect_video(lab, session, phone.endpoint_id, document, tasks)
            for phone, document in zip(phones, documents, strict=True)]
        relay = lab.calls.resource_for(session.call_id, "relay")
        control, grants = session.control, session.controllers.document_grants
        legs = tuple(find_document_participant(session, phone.endpoint_id) for phone in phones)
        attachments = tuple((document_audio_port(leg).attachment, document_video_port(leg).attachment) for leg in legs)
        owners = tuple((index, key, owner) for channel in ("audio", "video")
            for index in (lab.runtime.media.owners_for(channel),) for key, owner in tuple(index.items()))
        original_flush = MediaConnection.flush
        observed = []

        def fail_after_retirement(connection):
            original_flush(connection)
            if not any(isinstance(item.owner, LocalCallMedia) for item in connection.prepared):
                return
            assert session.control.application.owner == "parking"
            for index, key, owner in owners:
                if owner.client_id == documents[0]:
                    assert key not in index
                else:
                    assert index.get(key) is owner
                assert not owner.handoff_requested.is_set() and not owner.released.is_set()
            observed.append(connection)
            raise RuntimeError("injected failure after document retirement publication")

        with monkeypatch.context() as fault:
            fault.setattr(MediaConnection, "flush", fail_after_retirement)
            with pytest.raises(ServiceValidationError, match="after document retirement"):
                await lab.hass.services.async_call("voip_stack", "park", {
                    "device_id": phones[0].device_id, "call_id": session.call_id},
                    blocking=True, return_response=True, context=context)
        assert len(observed) == 1
        assert session.control is control and session.controllers.document_grants == grants
        assert lab.calls.resource_for(session.call_id, "relay") is relay and relay.connected
        assert tuple((document_audio_port(leg).attachment, document_video_port(leg).attachment) for leg in legs) == attachments
        assert all(index.get(key) is owner and not owner.handoff_requested.is_set()
            and not owner.released.is_set() for index, key, owner in owners)
        assert not get_parking_lot(lab.hass).calls
        await exchange_pcm(audio[phones[0].endpoint_id].socket, audio[phones[1].endpoint_id].socket, 3456)
        picture, _header = await vp8_picture("green")
        frame = struct.pack("!BBI", 1, 1, 1000000) + picture
        videos[0][1].messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
        assert await asyncio.wait_for(videos[1][1].frames.get(), 2) == frame
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session is not None and session.live:
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("endpoint_kind", ["sip_account", "browser"])
@pytest.mark.parametrize("route_window", [False, True])
async def test_public_card_dial_parking_slot_preserves_new_video_and_PCM(
    trunks,
    monkeypatch,
    tmp_path,
    endpoint_kind,
    route_window,
    hass_admin_user,
    pickup_intent=None,
    expected_directions=None,
):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.services import softphone_originate
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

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
                "kind": endpoint_kind,
                "name": name,
                "username": name,
                "password": "isolated-test-only",
                "video_enabled": True,
                "send_video": True,
                "ha_bindings": [
                    {"source": "migration", "reference": "legacy_ha_phone:" + name}
                ],
            },
        )
        lab.hass.config_entries.async_add_subentry(entry, row)
        lab.runtime.endpoints.register(
            PhoneEndpoint(
                endpoint_id=name,
                username=name,
                name=name,
                device_id="device-" + name,
                kind=EndpointKind(endpoint_kind),
                availability="available",
                capabilities=frozenset({"audio", "video", "dtmf"}),
            )
        )
        lab.runtime.endpoints.subentry_ids[name] = row.subentry_id
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings

    bindings = lab.runtime.ha_bindings = HaCardBindings(
        lab.hass, entry, lab.runtime, lambda _: None
    )
    await bindings.async_start()
    bindings.refresh_config()
    lab.roster[:] = await async_refresh_directory(lab.hass)
    lab.runtime.directory.replace(lab.roster)
    phones = tuple(lab.runtime.endpoints.require(name) for name in ("local-a", "local-b"))
    context = await register_documents(lab, phones, hass_admin_user, ("owner-a", "owner-b"))
    audio_documents = {}
    tasks, browsers = [], []
    receipt = {"endpoint_kind": endpoint_kind, "route_window": route_window}
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, HA_SOFTPHONE_STATE_EVENT
    from custom_components.voip_stack.ha.automation.automation_routing import automation_event_type
    from .test_browser_logical_availability_ha import resources

    call_events, phone_events = [], []

    def on_call(event):
        call_events.append(
            {"data": deepcopy(event.data), "context_id": event.context.id}
        )

    remove_calls = lab.hass.bus.async_listen(CALL_EVENT, on_call)
    remove_phones = lab.hass.bus.async_listen(
        HA_SOFTPHONE_STATE_EVENT,
        lambda event: phone_events.append(deepcopy(event.data)),
    )
    detach = None
    if route_window:
        from homeassistant.helpers.trigger import TriggerConfig
        from custom_components.voip_stack.trigger import VoipCallTrigger

        async def observe_route(payload, _description, _context):
            receipt["route_window_call_id"] = payload["call"]["call_id"]
            receipt["route_window_context_id"] = _context.id
            receipt["route_window_generation"] = payload["call"]["generation"]

        trigger = VoipCallTrigger(
            lab.hass,
            TriggerConfig("voip_stack.route_requested", options={"destination": "701"}),
        )
        detach = await trigger.async_attach_runner(observe_route)

    def save():
        (tmp_path / "card-slot-video-witness.json").write_text(
            json.dumps(receipt, indent=2) + "\n"
        )

    if expected_directions is None:
        expected_directions = {"local-a": "sendrecv", "local-b": "sendrecv"}
    video_senders = {
        name
        for name, direction in expected_directions.items()
        if direction in {"sendonly", "sendrecv"}
    }

    async def attach(call_id, owners, video_allowed=True):
        session = lab.calls.get_session(call_id)
        peers = {}
        for endpoint, owner in owners:
            audio = audio_documents.get((endpoint, owner))
            if audio is None or audio.socket.closed:
                audio = await ready_audio(lab, endpoint, owner, tasks, call_id=call_id)
                audio_documents[(endpoint, owner)] = audio
            video = None
            if video_allowed:
                _media, video = await connect_video(lab, session, endpoint, owner, tasks)
            peers[endpoint] = (audio.socket, video)
            browsers.extend(browser for browser in peers[endpoint] if browser is not None)
        return peers

    async def exchange(peers, picture, timestamp, senders=None):
        senders = {"local-a", "local-b"} if senders is None else senders
        observations = []
        for sender, receiver, level in (
            ("local-a", "local-b", -1230),
            ("local-b", "local-a", 2310),
        ):
            audio_in, video_in = peers[sender]
            audio_out, video_out = peers[receiver]
            received = await exchange_pcm(audio_in, audio_out, level)
            row = {
                "sender": sender,
                "receiver": receiver,
                "PCM_s16": level,
                "PCM_bytes": len(received),
            }
            if sender in senders:
                packet = struct.pack("!BBI", 1, 1, timestamp) + picture
                video_in.messages.put_nowait(
                    SimpleNamespace(type=WSMsgType.BINARY, data=packet)
                )
                got = await asyncio.wait_for(video_out.frames.get(), 2)
                assert got == packet
                row.update(
                    timestamp=timestamp,
                    video_sha256=hashlib.sha256(got[6:]).hexdigest(),
                )
            observations.append(row)
        return observations

    try:
        session, connected_audio = await connect_pair(lab, phones, ("owner-a", "owner-b"),
            context, tasks, caller_send=True, callee_send=True)
        call_id = session.call_id
        audio_documents.update({(name, owner): connected_audio[name]
            for name, owner in (("local-a", "owner-a"), ("local-b", "owner-b"))})
        await until(lambda: all(document_video_port(find_document_participant(session, name)) is not None
            for name in ("local-a", "local-b")))
        assert all(document_video_port(find_document_participant(session, name)).direction == "sendrecv"
            for name in ("local-a", "local-b"))
        retained = find_document_participant(session, "local-b")
        retained_identity = (retained, retained.driver, document_audio_port(retained), document_video_port(retained))
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        peers = await attach(call_id, (("local-a", "owner-a"), ("local-b", "owner-b")))
        before, before_header = await vp8_picture("red")
        receipt["before_video_PCM"] = await exchange(peers, before, 1000000)
        response = await lab.hass.services.async_call(
            "voip_stack",
            "park",
            {"device_id": "device-local-a"},
            blocking=True, context=context,
            return_response=True,
        )
        assert response["call_id"] == call_id and response["slot"] == "701"
        receipt["public_call_payload"] = {
            "device_id": "device-local-a",
            "destination": "701",
            "media_client_id": "owner-a-new",
            **(
                {"receive_video": True, "send_video": True}
                if pickup_intent is None
                else pickup_intent
            ),
        }
        await register_documents(lab, (phones[0],), hass_admin_user, ("owner-a-new",))
        command = asyncio.create_task(lab.hass.services.async_call(
            "voip_stack", "call", receipt["public_call_payload"], blocking=True, context=context))
        tasks.append(command)
        audio_documents[("local-a", "owner-a-new")] = await ready_audio(lab, "local-a", "owner-a-new",
            tasks, call_id=call_id, command=command)
        await command
        await until(lambda: all(_ha_softphone_state(lab.hass, name)["video_direction"] == direction
            for name, direction in expected_directions.items()))
        receipt["call_events"] = call_events
        receipt["phone_events"] = phone_events
        receipt["after_native"] = {
            name: _ha_softphone_state(lab.hass, name) for name in ("local-a", "local-b")
        }
        assert lab.calls.get_session(call_id) is session
        assert (find_document_participant(session, "local-b"), retained.driver,
            document_audio_port(retained), document_video_port(retained)) == retained_identity
        receipt["after_participants"] = [{"leg_id": leg.leg_id, "endpoint_id": leg.endpoint_id,
            "document_id": leg.media_client_id} for leg in session.legs.values() if not leg.closed]
        receipt["same_call_id"] = (
            lab.runtime.endpoints.require("local-a").active_call_id == call_id
        )
        save()
        for browser in browsers:
            browser.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        peers = await attach(
            call_id,
            (("local-a", "owner-a-new"), ("local-b", "owner-b")),
            video_allowed=bool(video_senders),
        )
        picture, header = await vp8_picture("blue") if video_senders else (None, None)
        if picture is not None:
            assert picture != before
        receipt["after_video_PCM"] = await exchange(
            peers, picture, 2000000, senders=video_senders
        )
        if picture is not None:
            await assert_color(picture, header, channel=2)
        save()
        assert receipt["same_call_id"]
        assert any(document_video_port(find_document_participant(session, name)).direction != "inactive"
            for name in ("local-a", "local-b")) == bool(video_senders)
        assert all(
            receipt["after_native"][name]["video_active"]
            == (expected_directions[name] != "inactive")
            for name in ("local-a", "local-b")
        )
        assert all(
            receipt["after_native"][name]["video_direction"]
            == expected_directions[name]
            for name in ("local-a", "local-b")
        )
        latest = {
            event["endpoint_id"]: event
            for event in phone_events
            if event.get("endpoint_id") in {"local-a", "local-b"}
        }
        assert all(
            latest[name]["video_active"] == (expected_directions[name] != "inactive")
            and latest[name]["video_direction"] == expected_directions[name]
            for name in ("local-a", "local-b")
        )
        if route_window:
            old_id = receipt["route_window_call_id"]
            ended = [
                event
                for event in call_events
                if event["data"].get("call_id") == old_id
                and automation_event_type(event["data"])
                in {"ended", "missed", "failed"}
            ]
            receipt["preliminary_terminal_events"] = ended
            save()
            assert ended and all(
                event["data"]["generation"] == receipt["route_window_generation"]
                for event in ended
            )
            assert all(
                event["data"]["scope"] == "sip_bridge" and event["context_id"]
                for event in ended
            )
        current_generation = lab.calls.get_session(call_id).generation
        current_end_boundary = len(call_events)
        await lab.hass.services.async_call(
            "voip_stack",
            "hangup",
            {"device_id": "device-local-a", "call_id": call_id},
            blocking=True, context=context,
        )
        await until(lambda: not lab.calls.sessions)
        assert all(
            _ha_softphone_state(lab.hass, name)["state"] == "idle"
            and not _ha_softphone_state(lab.hass, name)["video_active"]
            for name in ("local-a", "local-b")
        )
        terminal = [
            event
            for event in call_events[current_end_boundary:]
            if event["data"].get("call_id") == call_id
            and automation_event_type(event["data"]) in {"ended", "missed", "failed"}
        ]
        assert terminal and all(
            event["data"]["generation"] == current_generation and event["context_id"]
            for event in terminal
        )
        assert resources(lab)["call_scoped_quiescent"]
        receipt["current_terminal_events"] = terminal
        receipt["cleanup_resources"] = resources(lab)
        await register_documents(lab, phones, hass_admin_user, ("next-owner-a", "next-owner-b"))
        subsequent, _audio = await connect_pair(lab, phones, ("next-owner-a", "next-owner-b"),
            context, tasks, caller_send=True, callee_send=True)
        next_id = subsequent.call_id
        assert next_id != call_id
        await until(lambda: all(document_video_port(find_document_participant(subsequent, name)) is not None
            for name in ("local-a", "local-b")))
        assert all(document_video_port(find_document_participant(subsequent, name)).direction == "sendrecv"
            for name in ("local-a", "local-b"))
        await lab.hass.services.async_call(
            "voip_stack",
            "hangup",
            {"device_id": "device-local-b", "call_id": next_id},
            blocking=True, context=context,
        )
        await until(lambda: not lab.calls.sessions)
        receipt["subsequent_call_connected_and_cleaned"] = True
        save()
    except BaseException as error:
        receipt["error"] = type(error).__name__ + ": " + str(error)
        save()
        raise
    finally:
        for session in tuple(lab.calls.sessions.values()):
            if session.live:
                await lab.calls.request_termination(
                    session.call_id, legacy_intent_from(TerminationIntent, "test_cleanup")
                )
        for browser in browsers:
            browser.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        remove_calls()
        remove_phones()
        if detach:
            detach()
        await bindings.async_close()
        lab.runtime.ha_bindings = None
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(
    "intent,directions",
    [
        (
            {"receive_video": False, "send_video": False},
            {"local-a": "recvonly", "local-b": "sendonly"},
        ),
        ({}, {"local-a": "recvonly", "local-b": "sendonly"}),
    ],
    ids=["false-keeps-peer-video-local-camera-off", "omitted-keeps-remote-reception"],
)
@pytest.mark.parametrize("route_window", [False, True])
async def test_public_slot_dial_preserves_video_opt_out_and_omitted_defaults(
    trunks, monkeypatch, tmp_path, intent, directions, route_window, hass_admin_user
):
    await test_public_card_dial_parking_slot_preserves_new_video_and_PCM(
        trunks,
        monkeypatch,
        tmp_path,
        endpoint_kind="sip_account",
        route_window=route_window,
        hass_admin_user=hass_admin_user,
        pickup_intent=intent,
        expected_directions=directions,
    )
