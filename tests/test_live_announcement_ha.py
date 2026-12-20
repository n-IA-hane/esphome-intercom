"""Call a Home Assistant player through the SIP, RTP and signed HTTP interfaces."""

import asyncio
import io
import math
import struct
from urllib.parse import urlsplit

import av
import pytest
from homeassistant.components.media_player import MediaPlayerEntityFeature as Feature
from homeassistant.setup import async_setup_component

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data
from custom_components.voip_stack.ha.media.live_announcement import async_register_live_announcement_view

from .test_automation_originate_ha import assert_call_resources_released
from .test_paging_authorization_ha import prepare_paging
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_sip_capabilities_ha import wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]
PLAYER = "media_player.kitchen"
MP3_FRAME_BYTES = 128_000 * 24 // 1000 // 8  # 24 ms at 128 kbit/s


async def _dial(lab, target, *, authenticated=True, wait_for_answer=True):
    client, audio = await lab.caller(authenticate=authenticated)
    result = await client.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3, audio_direction="sendonly")
    if wait_for_answer and result == "ringing":
        result = await client.wait_for_final(timeout=3)
    return client, audio, result


def _level(data):
    with av.open(io.BytesIO(data), format="mp3") as media:
        frames = list(media.decode(audio=0))
        assert media.streams.audio[0].bit_rate == 128_000
        assert frames and all(frame.sample_rate == 48_000 and frame.layout.name == "mono" for frame in frames)
        return max(abs(value) for frame in frames for value, in
                   struct.iter_unpack("f", bytes(frame.planes[0])[:frame.samples * 4]))


@pytest.mark.parametrize("target,announce", [("media.kitchen", True), ("613", False)])
async def test_live_call_reaches_one_signed_mp3_stream(queue_lab, hass_client_no_auth, target, announce):
    lab = queue_lab
    await prepare_paging(lab)
    if target == "613":
        lab.roster.append(contact_from_data({"name": "Kitchen", "type": "media",
            "media_player": PLAYER, "extension": target}))
        lab.runtime.directory.replace(lab.roster)
    hass = lab.hass
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "auth", {})
    async_register_live_announcement_view(hass)
    http = await hass_client_no_auth()
    hass.config.internal_url = str(http.make_url("/")).rstrip("/")
    flags = Feature.PLAY_MEDIA | (Feature.MEDIA_ANNOUNCE if announce else 0)
    hass.states.async_set(PLAYER, "playing" if announce else "idle", {"supported_features": flags})
    calls, readers = [], []

    async def play(call):
        calls.append(call.data)
        url = urlsplit(call.data["media_content_id"])
        path = url.path + "?" + url.query
        assert (await http.get(url.path)).status == 401
        assert (await http.head(path)).status == 200
        reader = await http.get(path)
        readers.append((reader, path))

    hass.services.async_register("media_player", "play_media", play)
    client, audio, result = await _dial(lab, target)
    try:
        assert result == "in_call", (result, client.last_sip_status_code, len(calls))
        assert len(calls) == 1
        assert calls[0]["announce"] is announce and calls[0]["entity_id"] == PLAYER
        reader, path = readers[0]
        assert reader.status == 200 and reader.content_type == "audio/mpeg"
        assert (await http.get(path)).status == 409
        fmt = client.dialog.send_format
        samples = fmt.audio_format.nominal_frame_bytes // 2
        for seq in range(25):
            pcm = b"".join(struct.pack("!h", round(8000 * math.sin(2 * math.pi * 500 * i / fmt.audio_format.sample_rate)))
                           for i in range(samples))
            audio.sendto(rtp.build_packet(rtp.RtpPacket(fmt.payload_type, seq, seq * fmt.rtp_timestamp_step,
                444, pcm)), (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)
        data = await asyncio.wait_for(reader.content.readexactly(MP3_FRAME_BYTES * 15), 3)
        assert await hass.async_add_executor_job(_level, data) > 0.1
    finally:
        await client.terminate()
        for reader, _ in readers:
            async with asyncio.timeout(2):
                await reader.read()
            assert reader.content.at_eof()
            reader.close()
    await wait_until(lambda: not lab.calls.sessions and not lab.runtime.media_pages)
    assert (await http.get(path)).status == 404
    assert_call_resources_released(lab)


@pytest.mark.parametrize("state,expected", [("playing", 486), ("paused", 486), ("idle", 401)])
async def test_busy_or_unidentified_caller_never_starts_playback(queue_lab, state, expected):
    lab = queue_lab
    await prepare_paging(lab)
    lab.hass.states.async_set(PLAYER, state, {"supported_features": Feature.PLAY_MEDIA})
    client, _, result = await _dial(lab, "media.kitchen", authenticated=expected != 401)
    assert result != "in_call" and client.last_sip_status_code == expected
    await client.terminate()
    await wait_until(lambda: not lab.calls.sessions and not lab.runtime.media_pages)


@pytest.mark.parametrize("state,expected", [("playing", 486), ("paused", 486), ("unavailable", 480)])
async def test_player_changes_before_play_media_dispatch(queue_lab, hass_client_no_auth, monkeypatch, state, expected):
    from custom_components.voip_stack.ha.media import live_announcement

    lab = queue_lab
    await prepare_paging(lab)
    hass = lab.hass
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "auth", {})
    async_register_live_announcement_view(hass)
    http = await hass_client_no_auth()
    hass.config.internal_url = str(http.make_url("/")).rstrip("/")
    features = {"supported_features": Feature.PLAY_MEDIA}
    hass.states.async_set(PLAYER, "idle", features)
    calls = []

    async def play(call):
        calls.append(hass.states.get(PLAYER).state)
        raise RuntimeError("The announcement reached a player that is no longer idle")

    hass.services.async_register("media_player", "play_media", play)
    sign = live_announcement.async_process_play_media_url

    def sign_and_queue_state_change(*args, **kwargs):
        url = sign(*args, **kwargs)
        # A player update already queued when the call schedules its service task.
        asyncio.get_running_loop().call_soon(hass.states.async_set, PLAYER, state, features)
        return url

    monkeypatch.setattr(live_announcement, "async_process_play_media_url", sign_and_queue_state_change)
    caller, _, result = await _dial(lab, "media.kitchen")
    try:
        await wait_until(lambda: not lab.calls.sessions and not lab.runtime.media_pages)
        assert hass.states.get(PLAYER).state == state and not calls
        assert result != "in_call" and caller.last_sip_status_code == expected
        assert_call_resources_released(lab)
    finally:
        await caller.terminate()


@pytest.mark.parametrize("target", ["media.kitchen", "Dining room"])
async def test_browser_can_dial_player_and_end_the_call(queue_lab, hass_client_no_auth, hass_admin_user, target):
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from homeassistant.config_entries import ConfigSubentry

    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from .native_document_test_inputs import DocumentBoundary, begin_call, drain_tasks, register_documents

    lab = queue_lab
    await prepare_paging(lab)
    hass = lab.hass
    caller = PhoneEndpoint(endpoint_id="sip:announcer", name="Room", username="announcer",
        device_id="room-device", kind=EndpointKind.SIP_ACCOUNT, availability="available",
        capabilities=frozenset({"audio", "dtmf"}))
    lab.runtime.endpoints.register(caller)
    entry = hass.config_entries.async_entries("voip_stack")[0]
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone", title=caller.name,
        unique_id="phone:" + caller.endpoint_id, data={"name": caller.name, "kind": caller.kind.value,
        "username": caller.username, "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:room"}]}))
    bindings = lab.runtime.ha_bindings = HaCardBindings(hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    tasks, readers = [], []
    try:
        if target != "media.kitchen":
            row = contact_from_data({"name": target, "type": "media", "media_player": PLAYER})
            store_manual_roster_entries(hass, [row])
            lab.roster.append(row)
            lab.runtime.directory.replace(lab.roster)
        context = await register_documents(lab, (caller,), hass_admin_user, ("room-browser",))
        assert await async_setup_component(hass, "http", {})
        assert await async_setup_component(hass, "auth", {})
        async_register_live_announcement_view(hass)
        http = await hass_client_no_auth()
        hass.config.internal_url = str(http.make_url("/")).rstrip("/")
        hass.states.async_set(PLAYER, "idle", {"supported_features": Feature.PLAY_MEDIA})

        async def play(call):
            url = urlsplit(call.data["media_content_id"])
            readers.append(await http.get(url.path + "?" + url.query))

        hass.services.async_register("media_player", "play_media", play)
        source = DocumentBoundary()
        session, _, command = await begin_call(lab, caller, target, "room-browser", context, tasks, boundary=source)
        await command
        await wait_until(lambda: readers and session.state == "in_call")
        fmt = parse_audio_format_token(source.contracts[-1]["tx_format"])
        pcm = b"".join(struct.pack("<h", round(8500 * math.sin(2 * math.pi * 500 * i / fmt.sample_rate)))
                       for i in range(fmt.nominal_frame_bytes // 2))
        for _ in range(round(500 / fmt.frame_ms)):
            source.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(pcm)))
            await asyncio.sleep(fmt.frame_ms / 1000)
        data = await asyncio.wait_for(readers[0].content.readexactly(MP3_FRAME_BYTES * 15), 3)
        assert await hass.async_add_executor_job(_level, data) > 0.1
        await hass.services.async_call("voip_stack", "hangup", {
            "device_id": caller.device_id, "call_id": session.call_id}, blocking=True, context=context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert not lab.runtime.media_pages
        assert_call_resources_released(lab)
    finally:
        for reader in readers:
            reader.close()
        await bindings.async_close()
        await drain_tasks(tasks)


@pytest.mark.parametrize("failure", ["cancel", "service", "timeout", "disconnect"])
async def test_player_failure_frees_destination_and_does_not_stop_unrelated_music(
        queue_lab, hass_client_no_auth, monkeypatch, failure):
    from custom_components.voip_stack.ha.media import live_announcement

    lab = queue_lab
    await prepare_paging(lab)
    hass = lab.hass
    assert await async_setup_component(hass, "http", {})
    assert await async_setup_component(hass, "auth", {})
    async_register_live_announcement_view(hass)
    http = await hass_client_no_auth()
    hass.config.internal_url = str(http.make_url("/")).rstrip("/")
    hass.states.async_set(PLAYER, "idle", {"supported_features": Feature.PLAY_MEDIA})
    requests, stops = [], []
    reader = None

    async def play(call):
        url = urlsplit(call.data["media_content_id"])
        requests.append(url.path + "?" + url.query)
        hass.states.async_set(PLAYER, "playing", {"supported_features": Feature.PLAY_MEDIA,
            "media_content_id": "already_replaced.mp3"})
        if failure == "service":
            raise RuntimeError("no speaker")

    async def stop(call):
        stops.append(call.data)

    hass.services.async_register("media_player", "play_media", play)
    hass.services.async_register("media_player", "media_stop", stop)
    if failure == "timeout":
        monkeypatch.setattr(live_announcement, "_START_TIMEOUT", 0.25)
    caller, _, result = await _dial(lab, "media.kitchen", wait_for_answer=False)
    try:
        # A speaker that never reads the stream must not answer the call.
        if failure in ("cancel", "disconnect"):
            assert result == "ringing"
        await wait_until(lambda: bool(requests))
        if failure == "disconnect":
            reader = await http.get(requests[0])
            assert await caller.wait_for_final(timeout=3) == "in_call"
            reader.close()
        if failure == "cancel":
            await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions and not lab.runtime.media_pages)
        assert not stops
        assert (await http.get(requests[0])).status == 404
        assert_call_resources_released(lab)
    finally:
        if reader is not None:
            reader.close()
        await caller.terminate()


async def test_incoming_trunk_cannot_broadcast_an_announcement(queue_lab):
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client

    lab = queue_lab
    await prepare_paging(lab)
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "media.kitchen"
    lab.hass.states.async_set(PLAYER, "idle", {"supported_features": Feature.PLAY_MEDIA})
    client = peer_client("UDP")
    try:
        result = await client.invite(target="650", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            await client.wait_for_final(timeout=3)
        assert client.last_sip_status_code == 403
        assert not lab.runtime.media_pages
    finally:
        await client.terminate()
        await client.close()
