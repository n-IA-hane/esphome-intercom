"""Directed pickup retains the caller while a different real phone answers."""

import asyncio
import math
import struct
import wave

import pytest
from custom_components.voip_stack.store import config_entry
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_canonical_account_calls_ha import canonical_browser as canonical_browser
from .test_browser_logical_availability_ha import logical_browser as logical_browser

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 30}], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"audio_codecs": {"transfer_c": "opus/48000/2"}}], indirect=True)
@pytest.mark.parametrize("hangup_side", ["caller", "picker"])
async def test_jpeg_sip_caller_to_ha_account_can_be_picked_up_by_audio_only_phone(
    canonical_browser, registered_phones, tmp_path, caplog, hangup_side
):
    """P4-like JPEG caller, Casa HA account and Fanvil-like audio-only picker."""
    import socket

    from custom_components.voip_stack.const import CONF_SIP_VIDEO
    from custom_components.voip_stack.core import rtp, sdp
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.sip_client import SipCallClient
    from .test_browser_logical_availability_ha import resources

    runtime = canonical_browser
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={
        **entry.data, "parking": {"enabled": True, "timeout": 180}, CONF_SIP_VIDEO: True,
    })
    runtime.runtime.transport_config[CONF_SIP_VIDEO] = True
    for endpoint in runtime.calls.component("udp_listener")._dialog_endpoints():
        endpoint.enable_video = True
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    video = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video.bind(("127.0.0.2", 0))
    video.setblocking(False)
    caller = SipCallClient(
        local_ip="127.0.0.2", local_name="transfer_a", username="transfer_a",
        password="isolated-test-only", local_sip_port=0,
        local_rtp_port=audio.getsockname()[1], supported_formats=[AudioFormat(16000, frame_ms=20)],
        local_video_rtp_port=video.getsockname()[1],
        video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=10),),
    )
    caller.audio_rtp_socket = audio
    picker = registered_phones[2]
    sending = None

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    try:
        result = await caller.invite(target="Casa", remote_host="127.0.0.1",
            remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=5)
        assert result == "ringing", (result, caplog.text)
        session, = runtime.calls.sessions.values()
        assert session.artifacts.pending_invite is not None
        assert session.artifacts.pending_invite.video_format.encoding == "JPEG"
        original_id = session.call_id
        await asyncio.to_thread(picker.dial, "pickup.Casa")
        assert await caller.wait_for_final(timeout=4) == "in_call", caplog.text
        await wait_for(lambda: session.state == "in_call" and "Call established" in picker.read())
        assert len(runtime.calls.sessions) == 1 and session.call_id == original_id
        assert caller.dialog.video_format is None
        relay = runtime.calls.resource_for(original_id, "relay")
        assert relay.video_relay is None
        assert relay.right.inbound_rtp_format.encoding == "OPUS"

        async def source_audio():
            for sequence in range(50):
                samples = [int(12000 * math.sin(2 * math.pi * 450 * (sequence * 320 + i) / 16000))
                           for i in range(320)]
                payload = struct.pack(">320h", *samples)
                raw = rtp.build_packet(rtp.RtpPacket(caller.dialog.send_format.payload_type,
                    sequence, sequence * 320, 0x4A504547, payload))
                await runtime.hass.loop.sock_sendto(audio, raw,
                    (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port))
                await asyncio.sleep(.02)

        sending = asyncio.create_task(source_audio())
        received = []
        async with asyncio.timeout(3):
            while len(received) < 3200:
                raw, _address = await runtime.hass.loop.sock_recvfrom(audio, 65535)
                packet = rtp.parse_packet(raw)
                if packet.payload_type == caller.dialog.recv_format.payload_type:
                    received.extend(struct.unpack(f">{len(packet.payload) // 2}h", packet.payload))
        def power(hz):
            return abs(sum(value * complex(
                math.cos(2 * math.pi * hz * i / 16000), math.sin(2 * math.pi * hz * i / 16000))
                for i, value in enumerate(received)))
        assert power(650) > max(power(450), power(1000)) * 5
        await sending
        await wait_for(lambda: relay.left_tx_packets >= 20 and relay.right_tx_packets >= 20)
        if hangup_side == "picker":
            await asyncio.to_thread(picker.hangup)
        else:
            await caller.terminate()
        await wait_for(lambda: not runtime.calls.sessions)
    finally:
        if sending is not None:
            sending.cancel()
            await asyncio.gather(sending, return_exceptions=True)
        await caller.terminate()
        await caller.close()
        video.close()
        await asyncio.to_thread(picker.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert resources(runtime)["call_scoped_quiescent"]
        await asyncio.to_thread(picker.close)
    decoded_tone = False
    for path in (tmp_path / "transfer_c").glob("*-dec.wav"):
        with wave.open(str(path), "rb") as recorded:
            assert recorded.getsampwidth() == 2
            rate, channels = recorded.getframerate(), recorded.getnchannels()
            samples = struct.unpack(f"<{recorded.getnframes() * channels}h",
                                    recorded.readframes(recorded.getnframes()))[::channels][-1600:]
        if len(samples) < 800:
            continue
        powers = {hz: abs(sum(value * complex(
            math.cos(2 * math.pi * hz * i / rate), math.sin(2 * math.pi * hz * i / rate))
            for i, value in enumerate(samples))) for hz in (450, 650, 1000)}
        decoded_tone |= powers[450] > max(powers[650], powers[1000]) * 5 and powers[450] > 10000
    assert decoded_tone, "The audio-only picker must decode the JPEG caller's microphone"


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("target", ["pickup.transfer_b", "*8101", "service", "native_route"])
@pytest.mark.parametrize("hangup_side", [0, 2])
async def test_directed_sip_pickup_has_duplex_audio_and_one_caller(
    trunks, registered_phones, tmp_path, target, hangup_side
):
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    runtime.runtime.endpoints.update("transfer_b", extension="101")
    caller, old_phone, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    await asyncio.to_thread(caller.command, "/dial transfer_b")
    await wait_for(
        lambda: any(
            s.state == "remote_ringing" for s in runtime.calls.sessions.values()
        )
    )
    original = next(iter(runtime.calls.sessions.values()))
    from custom_components.voip_stack.runtime_data import registration_data
    route_filters = registration_data(runtime.hass).route_trigger_filters
    route_key = object()
    if target == "native_route":
        target = "pickup.transfer_b"
        route_filters[route_key] = {"destination": target}
    if target == "service":
        runtime.runtime.endpoints.update("transfer_c", device_id="pickup-device", name="Reception@Hotel")
        result = await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "Reception@Hotel", "target_device_id": "101", "answer_timeout": 3,
        }, blocking=True, return_response=True)
        assert result["call_id"] == original.call_id
    else:
        await asyncio.to_thread(picker.dial, target)
    await wait_for(
        lambda: original.state == "in_call" and "Call established" in caller.read()
    )
    route_filters.pop(route_key, None)
    assert len(runtime.calls.sessions) == 1
    assert caller.read().count("Call established") == 1
    assert "Call established" not in old_phone.read()
    assert (
        runtime.runtime.endpoints.get("transfer_c").active_call_id == original.call_id
    )
    await wait_for(
        lambda: not runtime.runtime.endpoints.get("transfer_b").active_call_id
    )
    relay = runtime.calls.resource_for(original.call_id, "relay")
    await wait_for(lambda: relay.left_tx_packets >= 50 and relay.right_tx_packets >= 50)
    await asyncio.to_thread(registered_phones[hangup_side].hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.get("used")
    for peer in registered_phones:
        await asyncio.to_thread(peer.close)
    for name, tone in (("transfer_a", 650), ("transfer_c", 450)):
        found = False
        for path in (tmp_path / name).glob("*-dec.wav"):
            with wave.open(str(path), "rb") as wav:
                rate = wav.getframerate()
                samples = struct.unpack(
                    f"<{wav.getnframes()}h", wav.readframes(wav.getnframes())
                )[-1600:]
            if len(samples) < 800:
                continue
            power = {
                f: abs(
                    sum(
                        value
                        * complex(
                            math.cos(2 * math.pi * f * i / rate),
                            math.sin(2 * math.pi * f * i / rate),
                        )
                        for i, value in enumerate(samples)
                    )
                )
                for f in (450, 650)
            }
            found |= power[tone] > power[1100 - tone] * 5 and power[tone] > 10000
        assert found, f"{name} did not receive the opposite microphone"


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize(
    "winner", ["original_answer", "caller_hangup", "picker_cancel"]
)
@pytest.mark.parametrize("group", [False, True])
async def test_pickup_preparation_cannot_steal_answered_or_cancelled_call(
    trunks, registered_phones, monkeypatch, winner, group
):
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    caller, original, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    if group:
        from custom_components.voip_stack.roster import RosterEntry
        runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_b"]}))
    await asyncio.to_thread(caller.command, "/dial PickupGroup" if group else "/dial transfer_b")
    await wait_for(
        lambda: any(
            s.state == ("ringing" if group else "remote_ringing") for s in runtime.calls.sessions.values()
        )
    )
    session = next(iter(runtime.calls.sessions.values()))
    if group:
        from custom_components.voip_stack.dialog_info import snapshot
        await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = SipRtpRelay.prepare
    first = True

    async def gated(relay, **updates):
        nonlocal first
        if first:
            first = False
            entered.set()
            await release.wait()
        return await prepare(relay, **updates)

    monkeypatch.setattr(SipRtpRelay, "prepare", gated)
    try:
        await asyncio.to_thread(picker.command, "/dial pickup.transfer_b")
        await asyncio.wait_for(entered.wait(), 3)
        from custom_components.voip_stack.runtime_data import sip_endpoint_manager

        endpoint = sip_endpoint_manager(runtime.hass).udp_server.endpoint
        picker_id = next(key for key in endpoint.pending_invites if key != session.call_id)
        picker_transaction = endpoint.pending_invites[picker_id]
        source_owner = runtime.calls.get_leg_media(session.call_id, session.call_id)
        assert source_owner is not None and source_owner.audio is not None
        source_audio = source_owner.audio
        source_lease = source_audio.stream.lease
        source_port = source_audio.local_port
        source_fds = None
        if winner == "original_answer":
            await asyncio.to_thread(original.command, "/accept")
            await wait_for(lambda: session.state == "in_call")
            assert runtime.calls.get_leg_media(session.call_id, session.call_id) is source_owner
            assert source_owner.audio is source_audio
            source_fds = (source_audio.stream.rtp_socket.fileno(),
                          source_audio.stream.rtcp_socket.fileno())
            assert all(fd >= 0 for fd in source_fds)
        elif winner == "caller_hangup":
            await asyncio.to_thread(caller.hangup)
            # Writing the peer's PTY does not mean CANCEL reached the PBX.
            # Hold media preparation until the authoritative owner accepted
            # termination; full cleanup can depend on releasing this gate.
            await wait_for(session.termination_started.is_set)
            assert not session.live
        else:
            await asyncio.to_thread(picker.hangup)
            await wait_for(lambda: picker_id not in endpoint.pending_invites)
        release.set()
        # The final-response cache is retired on ACK. Keep the transaction
        # identity; local cancellation and remote rejection close differently.
        if winner == "picker_cancel":
            await wait_for(lambda: picker_transaction.final_task is None)
        else:
            await wait_for(lambda: "session closed" in picker.read().lower())
        assert picker_transaction.status >= 300
        await wait_for(
            lambda: not runtime.runtime.endpoints.get("transfer_c").active_call_id
        )
        assert "Call established" not in picker.read()
        if winner == "picker_cancel":
            assert session.live and session.state == ("ringing" if group else "remote_ringing")
            await asyncio.to_thread(original.command, "/accept")
            await wait_for(lambda: session.state == "in_call")
        if winner != "caller_hangup":
            assert session.live
            assert runtime.calls.get_leg_media(session.call_id, session.call_id) is source_owner
            assert source_owner.audio is source_audio
            assert source_audio.stream.lease is source_lease
            assert not source_lease.released
            assert source_audio.local_port == source_port
            if source_fds is not None:
                assert (source_audio.stream.rtp_socket.fileno(),
                        source_audio.stream.rtcp_socket.fileno()) == source_fds
                relay = runtime.calls.resource_for(session.call_id, "relay")
                assert relay.left_media is source_audio
                await wait_for(lambda: relay.left_tx_packets >= 5 and relay.right_tx_packets >= 5)
            await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.get("used")
    finally:
        release.set()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_browser_picks_up_local_phone_using_original_session(trunks, monkeypatch):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack import softphone_originate
    from custom_components.voip_stack.local_softphone_runtime import (
        async_setup_local_softphone_bridge,
        start_local_softphone_call,
    )
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    for name in ("local-a", "local-b", "local-c"):
        runtime.runtime.endpoints.register(
            PhoneEndpoint(
                endpoint_id=name, username=name,
                name=name,
                device_id="device-" + name,
                kind=EndpointKind.BROWSER,
                availability="available",
                capabilities=frozenset({"audio", "dtmf"}),
            )
        )
        runtime.roster.append(
            RosterEntry(name, metadata={"local_ha": True, "endpoint_id": name})
        )
    runtime.runtime.directory.replace(runtime.roster)
    monkeypatch.setattr(
        softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1")
    )
    monkeypatch.setattr(
        softphone_originate, "_resolve_target_device", AsyncMock(return_value=None)
    )
    bridge = async_setup_local_softphone_bridge(runtime.hass)
    call = start_local_softphone_call(
        runtime.hass, "local-a", "local-b", caller_owner_id="owner-a"
    )
    session = runtime.calls.get_session(call.call_id)
    await runtime.hass.services.async_call(
        "voip_stack",
        "call",
        {
            "device_id": "device-local-c",
            "destination": "pickup.local-b",
            "media_client_id": "owner-c",
        },
        blocking=True,
    )
    assert runtime.calls.get_session(call.call_id) is session
    assert not runtime.runtime.endpoints.get("local-b").active_call_id
    assert runtime.runtime.endpoints.get("local-c").active_call_id == call.call_id
    caller = bridge.acquire_media(call.call_id, "local-a", "owner-a")
    picker = bridge.acquire_media(call.call_id, "local-c", "owner-c")
    for source, lease, dest, other, sample in [
        ("local-a", caller, "local-c", picker, 7000),
        ("local-c", picker, "local-a", caller, 9000),
    ]:
        pcm = struct.pack("<480h", *([sample] * 480))
        bridge.send_audio(call.call_id, source, lease.token, pcm)
        assert bridge.receive_audio_nowait(call.call_id, dest, other.token) == pcm
    await runtime.hass.services.async_call(
        "voip_stack", "hangup", {"device_id": "device-local-c"}, blocking=True
    )
    async with asyncio.timeout(3):
        while runtime.calls.sessions:
            await asyncio.sleep(0.01)
    assert not runtime.runtime.rtp_port_pool.get("used")


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_sip_phone_picks_up_local_browser_call(
    trunks, registered_phones, monkeypatch
):
    from aiohttp import WSMsgType
    from types import SimpleNamespace
    from custom_components.voip_stack import audio_ws, audio_ws_view
    from custom_components.voip_stack.local_softphone_runtime import (
        async_setup_local_softphone_bridge,
        start_local_softphone_call,
    )
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    for name in ("local-a", "local-b"):
        runtime.runtime.endpoints.register(
            PhoneEndpoint(
                endpoint_id=name, username=name,
                name=name,
                device_id="device-" + name,
                kind=EndpointKind.BROWSER,
                availability="available",
                capabilities=frozenset({"audio", "dtmf"}),
            )
        )
    async_setup_local_softphone_bridge(runtime.hass)
    call = start_local_softphone_call(
        runtime.hass, "local-a", "local-b", caller_owner_id="owner-a"
    )
    await asyncio.to_thread(registered_phones[2].dial, "pickup.local-b")
    session = runtime.calls.get_session(call.call_id)
    assert session.state == "in_call"
    assert not runtime.runtime.endpoints.get("local-b").active_call_id
    media = audio_ws_view._active_softphone_media_session(runtime.hass, "local-a")
    assert media is not None

    class Browser:
        def __init__(self):
            self.messages = asyncio.Queue()
            self.audio = asyncio.Queue()
            self.ready = asyncio.Event()

        def force_close(self):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            return await self.messages.get()

        async def send_json(self, value):
            self.ready.set()

        async def send_bytes(self, value):
            await self.audio.put(value)

    browser = Browser()
    worker = asyncio.create_task(
        audio_ws_view._run_audio_session(
            runtime.hass, browser, media, endpoint_id="local-a"
        )
    )
    try:
        await asyncio.wait_for(browser.ready.wait(), 2)
        frame = (
            struct.pack("<h", 7000)
            * media.send_format.audio_format.nominal_frame_samples
        )
        for _ in range(20):
            await browser.messages.put(
                SimpleNamespace(
                    type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame)
                )
            )
            await asyncio.sleep(0.02)
        pcm = audio_ws.decode_audio_frame(
            await asyncio.wait_for(browser.audio.get(), 3)
        )
        assert any(pcm)
        relay = runtime.calls.resource_for(call.call_id, "relay")
        destination_id = runtime.calls.bridge_link_for(call.call_id)
        audio = runtime.calls.get_leg_media(call.call_id, destination_id).audio
        assert relay.audio_leg is media.audio_leg is audio
        assert audio.counters["rtp_tx"] > 0 and audio.counters["rtp_rx"] > 0
        await asyncio.to_thread(registered_phones[2].hangup)
        async with asyncio.timeout(3):
            while runtime.calls.sessions:
                await asyncio.sleep(0.01)
        assert not runtime.runtime.rtp_port_pool.get("used")
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"l16": ("transfer_c",)}], indirect=True)
@pytest.mark.parametrize("picker_codec,expected_route", [
    ("PCMA", "direct"), ("L16", "ha_transcoding"),
])
async def test_sip_pickup_uses_committed_relay_without_private_device_commands(
    trunks, registered_phones, monkeypatch, picker_codec, expected_route
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.voip_stack import call_projection, device_resolver, esphome_actions
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={
        **entry.data,
        "parking": {**entry.data["parking"], "enabled": True},
        "audio_codecs": ["PCMA"],
        "video_codecs": [],
    })
    picker_account = next(row for row in entry.subentries.values()
                          if row.subentry_type == "phone" and row.data.get("username") == "transfer_c")
    runtime.hass.config_entries.async_update_subentry(entry, picker_account, title="Picker",
        data={**picker_account.data, "name": "Picker", "audio_codecs": [picker_codec]})
    runtime.runtime.endpoints.register(PhoneEndpoint(
        endpoint_id="browser-target", username="browser-target", name="browser-target", device_id="browser-device",
        kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}),
    ))
    runtime.roster.append(RosterEntry(
        "browser-target", metadata={"local_ha": True, "endpoint_id": "browser-target"},
    ))
    for endpoint_id in ("transfer_a", "transfer_c"):
        runtime.runtime.endpoints.update(endpoint_id, device_id="device-" + endpoint_id)
    devices = [{"device_id": "device-" + endpoint_id}
               for endpoint_id in ("transfer_a", "transfer_c")]
    devices.append({"device_id": "browser-device"})
    monkeypatch.setattr(device_resolver, "get_resolver", lambda _hass: SimpleNamespace(
        list_devices=AsyncMock(return_value=devices)))
    sink = AsyncMock()
    monkeypatch.setattr(esphome_actions, "async_call_action", sink)
    monkeypatch.setattr(esphome_actions, "has_action", lambda *_args: True)
    projected_routes = []
    publish = call_projection.publish_media_route

    def observe(hass, call_id, route):
        projected_routes.append(route)
        publish(hass, call_id, route)

    monkeypatch.setattr(call_projection, "publish_media_route", observe)
    caller, _other, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    try:
        await asyncio.to_thread(caller.command, "/dial browser-target")
        await wait_for(lambda: any(
            session.owner == "ha_softphone" and session.state == "ringing"
            for session in runtime.calls.sessions.values()
        ))
        session, = runtime.calls.sessions.values()
        await asyncio.to_thread(picker.dial, "pickup.browser-target")
        await wait_for(lambda: session.state == "in_call")
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20)
        assert relay.left.inbound_rtp_format.encoding == "PCMA"
        assert relay.right.inbound_rtp_format.encoding == picker_codec
        assert projected_routes[0] == "ha_transcoding"
        assert relay.media_route == expected_route
        assert session.metadata.get("committed_media_route") == expected_route
        assert projected_routes == (["ha_transcoding", "direct"]
                                    if expected_route == "direct" else ["ha_transcoding"])
        sink.assert_not_awaited()
        assert any(leg.endpoint_id == "transfer_c" and leg.sip_call_id
                   for leg in session.legs.values())
        assert not runtime.runtime.endpoints.get("browser-target").active_call_id
    finally:
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.get("used")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("pickup_path", ["sip_request", "sip_service", "browser_service"])
async def test_sip_pickup_after_forward_to_browser_retains_original_caller(
    trunks, registered_phones, pickup_path
):
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    runtime.runtime.endpoints.register(
        PhoneEndpoint(
            endpoint_id="browser-target", username="browser-target",
            name="browser-target",
            device_id="browser-device",
            kind=EndpointKind.BROWSER,
            availability="available",
            capabilities=frozenset({"audio", "dtmf"}),
        )
    )
    runtime.roster.append(
        RosterEntry(
            "browser-target",
            metadata={"local_ha": True, "endpoint_id": "browser-target"},
        )
    )
    runtime.runtime.directory.replace(runtime.roster)
    caller, original, picker = registered_phones
    runtime.runtime.endpoints.update("transfer_a", device_id="pickup-source-device")

    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    await asyncio.to_thread(caller.command, "/dial transfer_b")
    await wait_for(
        lambda: any(
            s.state == "remote_ringing" for s in runtime.calls.sessions.values()
        )
    )
    session = next(iter(runtime.calls.sessions.values()))
    await runtime.calls.forward_call(
        call_id=session.call_id, destination="browser-target", on_failure="terminate"
    )
    await wait_for(
        lambda: session.owner == "ha_softphone" and session.state == "ringing"
    )
    # A physical ESP caller publishes its own outgoing projection while the
    # receiving browser session retains its internal ringing state.
    from custom_components.voip_stack.websocket_api import _fire_call_event
    _fire_call_event(runtime.hass, {
        "call_id": session.call_id, "state": "remote_ringing",
        "direction": "outgoing", "endpoint_id": "transfer_a",
    }, "esp")
    assert session.state == "ringing"
    if pickup_path == "sip_request":
        await asyncio.to_thread(picker.dial, "pickup.browser-target")
    else:
        if pickup_path == "browser_service":
            runtime.runtime.endpoints.register(PhoneEndpoint(
                endpoint_id="browser-picker", username="browser-picker", name="browser-picker", device_id="picker-device",
                kind=EndpointKind.BROWSER, availability="available",
                capabilities=frozenset({"audio", "dtmf"}),
            ))
            runtime.roster.append(RosterEntry(
                "browser-picker", metadata={"local_ha": True, "endpoint_id": "browser-picker"},
            ))
        else:
            runtime.runtime.endpoints.update("transfer_c", device_id="picker-device")
        await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "picker-device", "target_device_id": "browser-device",
            **({"media_client_id": "test-browser-picker"} if pickup_path == "browser_service" else {}),
        }, blocking=True, return_response=True)
    assert (
        runtime.calls.get_session(session.call_id) is session
        and session.state == "in_call"
    )
    if pickup_path != "browser_service":
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20)
    await wait_for(lambda: "Call established" in caller.read())
    assert caller.read().count("Call established") == 1
    caller_state = await runtime.hass.services.async_call("voip_stack", "get_phone_state", {
        "device_id": "pickup-source-device",
    }, blocking=True, return_response=True)
    assert caller_state["state"] == "in_call", caller_state
    assert len(caller_state["calls"]) == 1
    assert caller_state["calls"][0]["call_id"] == session.call_id
    assert caller_state["calls"][0]["state"] == "confirmed"
    await asyncio.to_thread(caller.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.get("used")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("picker_kind", ["sip", "browser"])
async def test_directed_pickup_of_parking_return_keeps_answered_caller(
    trunks, registered_phones, monkeypatch, picker_kind
):
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "parking": {
                "enabled": True,
                "timeout": 1,
                "return_timeout": 10,
                "return_destination": "transfer_b",
            },
        },
    )
    caller, original, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    await asyncio.to_thread(caller.dial, "700")
    session = next(iter(runtime.calls.sessions.values()))
    source_audio = runtime.calls.resource_for(session.call_id, "relay").audio_leg
    source_transport = source_audio.transport
    source_identity = (source_audio.receiver, source_audio.encoder, source_audio.sender,
        source_audio.stream.rtcp_transport, source_audio.stream.rtp_socket.fileno(),
        source_audio.stream.rtcp_socket.fileno())
    await wait_for(
        lambda: session.owner == "router"
        and any(
            leg.endpoint_id == "transfer_b" and leg.state == "remote_ringing"
            for leg in session.legs.values()
        )
    )
    assert runtime.runtime.endpoints.get("transfer_b").active_call_id == session.call_id
    token = session.token
    browser_task = pickup_task = None
    browser = None
    try:
        if picker_kind == "browser":
            from unittest.mock import AsyncMock
            from custom_components.voip_stack import softphone_originate
            from custom_components.voip_stack.phone_endpoint import (
                PhoneEndpoint,
                EndpointKind,
            )
            from custom_components.voip_stack.roster import RosterEntry

            runtime.runtime.endpoints.register(
                PhoneEndpoint(
                    endpoint_id="browser-picker", username="browser-picker",
                    name="browser-picker",
                    device_id="browser-picker-device",
                    kind=EndpointKind.BROWSER,
                    availability="available",
                    capabilities=frozenset({"audio", "dtmf"}),
                )
            )
            runtime.roster.append(
                RosterEntry(
                    "browser-picker",
                    metadata={"local_ha": True, "endpoint_id": "browser-picker"},
                )
            )
            runtime.runtime.directory.replace(runtime.roster)
            monkeypatch.setattr(
                softphone_originate,
                "_ha_advertise_host",
                AsyncMock(return_value="127.0.0.1"),
            )
            monkeypatch.setattr(
                softphone_originate, "_resolve_target_device", AsyncMock(return_value=None)
            )
            from custom_components.voip_stack import audio_ws_view
            from custom_components.voip_stack.dial_fork import ForkAnswerGate
            from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner, async_release_media_owner
            from .test_browser_paging_ha import Browser

            gate = runtime.calls.resource_for(session.call_id, "fork_answer")
            assert isinstance(gate, ForkAnswerGate) and not gate.closed
            route = session.artifacts.pending_route
            returning = runtime.calls.task_for(session.call_id, "forward")
            assert returning is not None and not returning.done()
            forward = AsyncMock(wraps=runtime.calls.forward_call)
            monkeypatch.setattr(runtime.calls, "forward_call", forward)
            pickup_task = asyncio.create_task(runtime.hass.services.async_call(
                "voip_stack", "call", {
                    "device_id": "browser-picker-device", "destination": "pickup.transfer_b",
                    "media_client_id": "picker-owner"}, blocking=True))
            await wait_for(lambda: runtime.calls.resource_for(session.call_id,
                "softphone_media_endpoint:browser-picker") is not None)
            connection = audio_ws_view._active_softphone_media_session(runtime.hass, "browser-picker")
            assert connection is not None
            browser = Browser()
            owner_key = f"browser-picker|{session.call_id}"
            owner = MediaWebSocketOwner(websocket=browser, client_id="picker-owner")
            runtime.runtime.media.owners_for("audio")[owner_key] = owner
            playback = runtime.calls.resource_for(session.call_id, "browser_playback")
            playback.attach(browser)

            async def run_browser():
                try:
                    await audio_ws_view._run_audio_session(runtime.hass, browser, connection,
                        endpoint_id="browser-picker", playback=playback,
                        handoff_requested=owner.handoff_requested)
                finally:
                    playback.detach(browser)
                    await async_release_media_owner(runtime.runtime.media.owners_for("audio"),
                        runtime.runtime.media.owner_lock_for("audio"), owner_key, owner)

            browser_task = asyncio.create_task(run_browser())
            await wait_for(lambda: bool(browser.contracts))
            browser.ready()
            await asyncio.wait_for(pickup_task, 4)
            result = await asyncio.wait_for(asyncio.shield(returning), 4)
            assert result.committed_for(session)
            forward.assert_not_called()  # The account's existing fork owns pickup.
            assert route["future"].result().endpoint_id == "browser-picker"
            assert gate.closed and runtime.calls.resource_for(session.call_id, "fork_answer") is None
            assert runtime.calls.get_session(token.call_id, generation=token.generation) is session
            assert set(session.endpoint_claims) == {"transfer_a", "browser-picker"}
            assert runtime.runtime.endpoints.get("browser-picker").active_call_id == session.call_id
            assert runtime.calls.resource_for(session.call_id, "pickup") is None
            relay = runtime.calls.resource_for(session.call_id, "relay")
            assert relay.audio_leg is source_audio
            assert relay.audio_leg.transport is source_transport
            await wait_for(lambda: any(any(frame) for frame in browser.frames))
        else:
            await asyncio.to_thread(picker.dial, "pickup.transfer_b")
        await wait_for(lambda: session.state == "in_call")
        assert (source_audio.receiver, source_audio.encoder, source_audio.sender,
            source_audio.stream.rtcp_transport, source_audio.stream.rtp_socket.fileno(),
            source_audio.stream.rtcp_socket.fileno()) == source_identity
        if picker_kind == "sip":
            relay = runtime.calls.resource_for(session.call_id, "relay")
            assert relay.left_media is source_audio
            assert relay.left_transport is source_transport
            await wait_for(
                lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20
            )
        assert caller.read().count("Call established") == 1
        assert "Call established" not in original.read()
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.get("used")
        if browser_task is not None:
            await asyncio.wait_for(browser_task, 4)
            assert owner.released.is_set()
    finally:
        if pickup_task is not None and not pickup_task.done():
            pickup_task.cancel()
            await asyncio.gather(pickup_task, return_exceptions=True)
        for active in tuple(runtime.calls.sessions.values()):
            if active.live:
                from custom_components.voip_stack.endpoint_session import TerminationIntent
                await runtime.calls.request_termination(active.call_id, TerminationIntent.from_external("test_cleanup"))
        if browser_task is not None and not browser_task.done():
            browser.force_close()
            browser_task.cancel()
            await asyncio.gather(browser_task, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(
    ("registered_phones", "source_answered", "failure"),
    [
        ({"manual": "transfer_b", "video": ("transfer_a", "transfer_c")}, False, ""),
        ({"manual": "transfer_b", "video": ("transfer_a", "transfer_b", "transfer_c")}, True, ""),
        ({"manual": "transfer_b", "video": ("transfer_a", "transfer_b", "transfer_c")}, True, "flush"),
    ],
    indirect=["registered_phones"],
    ids=["ringing", "answered-parking-return", "answered-pickup-flush-rollback"],
)
async def test_sip_pickup_negotiates_video_and_forwards_decodable_frames(
    registered_phones, trunks, monkeypatch, tmp_path, source_answered, failure
):
    from collections import defaultdict
    from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay
    from .test_sip_phone_transfers_ha import assert_h264_color_bars

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {
        **entry.data["parking"], "enabled": True, "timeout": 1,
        "return_timeout": 10, "return_destination": "transfer_b"}})
    captured = defaultdict(list)
    original_prepare = SipVideoRtpRelay.prepare
    class Capture:
        def __init__(self, transport, key):
            self.transport, self.key = transport, key
        def sendto(self, raw, address):
            if len(captured[self.key]) < 512:
                captured[self.key].append(bytes(raw))
            self.transport.sendto(raw, address)
        def __getattr__(self, name):
            return getattr(self.transport, name)
    async def prepare(relay):
        result = await original_prepare(relay)
        for key, transport in tuple(relay._transports.items()):
            if not key[1] and not isinstance(transport, Capture):
                relay._transports[key] = Capture(transport, (id(relay), key[0]))
        return result
    monkeypatch.setattr(SipVideoRtpRelay, "prepare", prepare)
    caller, ringing, picker = registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(7):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial transfer_b")
    await wait_for(lambda: any(s.state == "remote_ringing" for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    owner = source_identity = video_identity = None
    if source_answered:
        # A real answered H264 dialog, retained through REFER parking and its
        # return route, is the source. Initial dial-to-parking only accepts audio.
        await asyncio.to_thread(ringing.command, "/accept")
        await wait_for(lambda: session.state == "in_call")
        original_relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: original_relay.video_relay is not None
            and all(len(captured[(id(original_relay.video_relay), side)]) >= 5
                for side in ("left", "right")))
        owner = runtime.calls.get_leg_media(session.call_id, session.call_id)
        assert owner is not None and owner.video is not None and owner.audio is not None
        audio, video_stream = owner.audio, owner.video
        video_identity = (video_stream, video_stream.lease,
            video_stream.rtp_socket.fileno(), video_stream.rtcp_socket.fileno())
        source_identity = (audio, audio.sender, audio.stream.lease,
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
        await asyncio.to_thread(ringing.command,
            f'/transfer sip:700@127.0.0.1:{runtime.runtime.transport_config["sip_port"]}')
        await wait_for(lambda: session.owner == "router" and any(
            leg.endpoint_id == "transfer_b" and leg.state == "remote_ringing"
            for leg in session.legs.values()))
        pending = runtime.calls.resource_for(session.call_id, "preanswered")
        assert pending is not None and pending["final_response_sent"]
        assert caller.read().count("Call established") == 1
    recipient = picker
    if failure:
        from custom_components.voip_stack.media_connections import PreparedMediaConnection
        from custom_components.voip_stack.media_leg import MediaConnection

        preceding_relay = runtime.calls.resource_for(session.call_id, "relay")
        preceding_link = runtime.calls.bridge_link_for(session.call_id)
        preceding_wire, preceding_leg = next((identity, leg) for identity, leg in session.legs.items()
            if leg.endpoint_id == "transfer_b" and leg.state == "remote_ringing")
        preceding_client = runtime.calls.sip_client_for(preceding_wire)
        preceding_forward = runtime.calls.task_for(session.call_id, "forward")
        preceding_policy = (session.owner, session.state, dict(session.metadata))
        preceding_legs = dict(session.legs)
        preceding_ports = set(runtime.runtime.rtp_port_pool["used"])
        failed, rolled_back = asyncio.Event(), asyncio.Event()
        staged = []
        actual_commit = PreparedMediaConnection.commit
        actual_flush = MediaConnection.flush
        actual_rollback = PreparedMediaConnection.rollback

        def capture_commit(prepared, **kwargs):
            if prepared.session_call_id == session.call_id:
                staged.append(prepared)
            return actual_commit(prepared, **kwargs)

        def fail_after_publication(connection):
            if staged and connection is staged[0].connection:
                assert session.state == "in_call" and session.owner == "bridge"
                assert runtime.calls.resource_for(session.call_id, "relay") is staged[0].relay
                assert runtime.calls.resource_for(session.call_id, "pickup").claimed
                assert staged[0].destination_leg_id in session.legs
                assert not preceding_leg.closed
                failed.set()
                raise RuntimeError("injected pickup flush failure")
            return actual_flush(connection)

        async def observe_rollback(prepared):
            try:
                return await actual_rollback(prepared)
            finally:
                if staged and prepared is staged[0]:
                    rolled_back.set()

        with monkeypatch.context() as fault:
            fault.setattr(PreparedMediaConnection, "commit", capture_commit)
            fault.setattr(MediaConnection, "flush", fail_after_publication)
            fault.setattr(PreparedMediaConnection, "rollback", observe_rollback)
            await asyncio.to_thread(picker.command, "/dial pickup.transfer_b")
            await asyncio.wait_for(failed.wait(), 7)
            await asyncio.wait_for(rolled_back.wait(), 7)
            await wait_for(lambda: not runtime.runtime.endpoints.get("transfer_c").active_call_id)
        assert runtime.calls.get_session(session.call_id) is session and session.live
        assert (session.owner, session.state, dict(session.metadata)) == preceding_policy
        assert session.legs == preceding_legs and session.legs[preceding_wire] is preceding_leg
        assert runtime.calls.sip_client_for(preceding_wire) is preceding_client
        assert preceding_client.dialog is None
        assert runtime.calls.bridge_link_for(session.call_id) == preceding_link
        assert runtime.calls.task_for(session.call_id, "forward") is preceding_forward
        assert runtime.calls.resource_for(session.call_id, "relay") is preceding_relay
        assert runtime.calls.resource_for(session.call_id, "pickup") is None
        assert runtime.runtime.rtp_port_pool["used"] == preceding_ports
        assert runtime.runtime.endpoints.get("transfer_b").active_call_id == session.call_id
        assert caller.read().count("Call established") == 1
        # The original ringing peer can still answer the very same return
        # attempt after the failed pickup; media below must resume both ways.
        recipient = ringing
        await asyncio.to_thread(ringing.command, "/accept")
    else:
        await asyncio.to_thread(picker.dial, "pickup.transfer_b")
    await wait_for(lambda: session.state == "in_call" and session.owner == "bridge"
        and getattr(runtime.calls.resource_for(session.call_id, "relay"), "video_relay", None) is not None)
    relay = runtime.calls.resource_for(session.call_id, "relay")
    assert relay.video_relay is not None
    video = relay.video_relay
    await wait_for(lambda: all(len(captured[(id(video), side)]) >= 35 for side in ("left", "right")))
    for side in ("left", "right"):
        assert_h264_color_bars(captured[(id(video), side)], tmp_path / f"pickup-{side}.h264")
    assert relay.left_tx_packets > 0 and relay.right_tx_packets > 0
    if source_identity is not None:
        assert runtime.calls.get_leg_media(session.call_id, session.call_id) is owner
        assert (owner.video, owner.video.lease, owner.video.rtp_socket.fileno(), owner.video.rtcp_socket.fileno()) == video_identity
        assert (owner.audio, owner.audio.sender, owner.audio.stream.lease,
            owner.audio.stream.rtp_socket.fileno(), owner.audio.stream.rtcp_socket.fileno()) == source_identity
    assert caller.read().count("Call established") == 1
    await asyncio.to_thread(recipient.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("mixed", [False, True, "browser_only"])
@pytest.mark.parametrize("via_service", [False, True])
async def test_sip_pickup_wins_a_ringing_group_without_redialing_caller(registered_phones, trunks, mixed, via_service):
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    members = [] if mixed == "browser_only" else ["transfer_b"]
    if mixed:
        runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id="group-browser", username="group-browser", name="Group browser",
            device_id="group-browser-device", kind=EndpointKind.BROWSER, availability="available"))
        runtime.roster.append(RosterEntry("group-browser", metadata={"local_ha": True, "endpoint_id": "group-browser"}))
        members.append("group-browser")
    runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": members}))
    caller, ringing, picker = registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(6):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial PickupGroup")
    await wait_for(lambda: any(runtime.calls.resource_for(s.call_id, "fork_answer") is not None for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    from custom_components.voip_stack.dialog_info import snapshot
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "group-browser" if mixed == "browser_only" else "transfer_b")))
    pickup_target = "group-browser" if mixed == "browser_only" else "transfer_b"
    if mixed == "browser_only":
        assert runtime.calls.resource_for(session.call_id, "fork_answer").attempts == []
    if via_service:
        runtime.runtime.endpoints.update("transfer_c", device_id="pickup-device")
        result = await runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "pickup-device", "target_device_id": pickup_target, "answer_timeout": 3,
        }, blocking=True, return_response=True)
        assert result["call_id"] == session.call_id
    else:
        await asyncio.to_thread(picker.dial, "pickup." + pickup_target)
    await wait_for(lambda: session.state == "in_call")
    # PBX publication precedes the peer receiving and processing its 200 OK.
    await wait_for(lambda: "Call established" in caller.read())
    assert caller.read().count("Call established") == 1
    assert "Call established" not in ringing.read()
    relay = runtime.calls.resource_for(session.call_id, "relay")
    await wait_for(lambda: relay.left_tx_packets >= 50 and relay.right_tx_packets >= 50)
    assert runtime.runtime.endpoints.get("transfer_b").active_call_id == ""
    await asyncio.to_thread(picker.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("early_only", [False, True])
@pytest.mark.parametrize("browser_source", [False, True])
async def test_early_replaces_matches_all_tags_before_picking_up(
    registered_phones, trunks, early_only, browser_source, monkeypatch
):
    import time
    from .test_refer_correlation import Peer
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.sip_registrar import SipAccount, SipRegistration
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    caller, _old, _unused = registered_phones
    if browser_source:
        from unittest.mock import AsyncMock
        from custom_components.voip_stack import softphone_originate
        from custom_components.voip_stack.phone_endpoint import PhoneEndpoint

        source = PhoneEndpoint(endpoint_id="browser-replaces", username="browser-replaces", name="Browser replaces",
            device_id="browser-replaces-device", kind="browser", availability="available")
        runtime.runtime.endpoints.register(source)
        runtime.runtime.directory.replace(runtime.roster)
        monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
        monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
        await runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": source.device_id, "destination": "transfer_b",
        }, blocking=True)
    else:
        await asyncio.to_thread(caller.command, "/dial transfer_b")
    async with asyncio.timeout(4):
        while not any(s.state == "remote_ringing" for s in runtime.calls.sessions.values()):
            await asyncio.sleep(.01)
    session = next(iter(runtime.calls.sessions.values()))
    client = runtime.calls.sip_client_for(runtime.calls.bridge_link_for(session.call_id) or session.call_id)
    assert len(client.early_dialogs) == 1
    remote_tag = next(iter(client.early_dialogs))
    from xml.etree import ElementTree
    from custom_components.voip_stack.dialog_info import document, snapshot

    ns = {"d": "urn:ietf:params:xml:ns:dialog-info"}
    notification = ElementTree.fromstring(document(
        "sip:transfer_b@127.0.0.1", 0, snapshot(runtime.runtime, "transfer_b")))
    watched = notification.find("d:dialog", ns)
    assert watched.attrib["call-id"] == client.dialog_ids.call_id
    assert watched.attrib["local-tag"] == remote_tag
    assert watched.attrib["remote-tag"] == client.dialog_ids.local_tag
    pickup_uri = watched.find("d:remote/d:target", ns).attrib["uri"]
    pickup_identity = watched.find("d:remote/d:identity", ns).text
    transport, peer = await runtime.hass.loop.create_datagram_endpoint(Peer, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    registrar = runtime.calls.component("registrar")
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("pickup-test", "Pickup test", "test-only")])
    registrar.registrations["pickup-test"] = SipRegistration(username="pickup-test", contact_uri=f"sip:pickup-test@127.0.0.1:{port}",
        source_host="127.0.0.1", source_port=port, transport="UDP", expires_at=time.time() + 60)
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id="pickup-test", name="Pickup test", username="pickup-test", kind="sip_account"))
    from custom_components.voip_stack.roster import RosterEntry
    runtime.roster.append(RosterEntry("pickup-test", sip_uri=f"sip:pickup-test@127.0.0.1:{port}",
        metadata={"endpoint_id": "pickup-test", "registered": True, "endpoint_kind": "sip_account"}))
    target = ("127.0.0.1", runtime.runtime.transport_config["sip_port"])
    try:
        for index, tag in enumerate(("wrong-tag", client.dialog_ids.local_tag)):
            identity = f"early-pickup-{index}"
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bKpick{index}"),
                ("From", "<sip:pickup-test@127.0.0.1>;tag=picker"), ("To", f"<{pickup_identity}>"),
                ("Call-ID", identity), ("CSeq", "1 INVITE"), ("Contact", f"<sip:pickup-test@127.0.0.1:{port}>"),
                ("Content-Type", "application/sdp"), ("Require", "replaces"),
                ("Replaces", f"{client.dialog_ids.call_id};to-tag={tag};from-tag={remote_tag}"
                 + (";early-only" if early_only else ""))]
            body = b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=test\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 45000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=sendrecv\r\n"
            from .support.sip_invite_auth import send_authenticated_invite
            signed = await send_authenticated_invite(transport, target, sip.build_request("INVITE", pickup_uri, headers, body),
                                                     peer.receive, "pickup-test", "test-only")
            headers = signed.headers
            while True:
                response, address = await peer.receive()
                if response.header("Call-ID") == identity and response.is_response and response.status_code >= 200:
                    break
            assert response.status_code == (481 if index == 0 else 200)
            ack = [(key, "2 ACK" if key == "CSeq" else response.header("To") if key == "To" else value)
                   for key, value in headers if key not in {"Content-Type", "Content-Length", "Require", "Replaces", "Authorization"}]
            transport.sendto(sip.build_request("ACK", "sip:HA@127.0.0.1", ack), address)
            if index == 0:
                assert session.live and client.dialog is None
        async with asyncio.timeout(4):
            while session.state != "in_call":
                assert session.live
                await asyncio.sleep(.01)
        assert runtime.calls.resolve_session_id("early-pickup-1") == session.call_id
        bye = [(key, "3 BYE" if key == "CSeq" else value) for key, value in ack]
        transport.sendto(sip.build_request("BYE", "sip:HA@127.0.0.1", bye), target)
        async with asyncio.timeout(4):
            while runtime.calls.sessions:
                await asyncio.sleep(.01)
        assert not runtime.runtime.rtp_port_pool["used"]
    finally:
        transport.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("ending", ["cancel", "timeout"])
async def test_group_callback_failure_keeps_original_phone_ringing(trunks, registered_phones, ending):
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.dialog_info import snapshot
    runtime = trunks
    caller, original, _picker = registered_phones
    runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_b"]}))
    runtime.runtime.endpoints.update("transfer_c", device_id="pickup-device")
    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial PickupGroup")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
    session = next(iter(runtime.calls.sessions.values()))
    task = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "pickup-device", "target_device_id": "transfer_b", "answer_timeout": 1,
    }, blocking=True, return_response=True))
    try:
        await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_c")))
        if ending == "cancel":
            task.cancel()
        result = (await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3))[0]
        assert isinstance(result, (asyncio.CancelledError, TimeoutError))
        assert session.live and session.state == "ringing"
        assert not runtime.runtime.endpoints.get("transfer_c").active_call_id
        assert any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b"))
        await asyncio.to_thread(original.command, "/accept")
        await wait_for(lambda: session.state == "in_call")
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets > 5 and relay.right_tx_packets > 5)
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool["used"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("via_service", [False, True])
async def test_pickup_of_forwarded_group_uses_the_same_fork_owner(trunks, registered_phones, via_service):
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.dialog_info import snapshot
    runtime = trunks
    caller, picker, ringing = registered_phones
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_c"]}))
    from custom_components.voip_stack.store import store_manual_roster_entries
    store_manual_roster_entries(runtime.hass, [runtime.roster[-1]])
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial transfer_b")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
    session = next(iter(runtime.calls.sessions.values()))
    await runtime.calls.forward_call(call_id=session.call_id, destination="PickupGroup", on_failure="resume")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_c")))
    await wait_for(lambda: not runtime.runtime.endpoints.get("transfer_b").active_call_id)
    if via_service:
        runtime.runtime.endpoints.update("transfer_b", device_id="pickup-device")
        pickup_task = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "pickup-device", "target_device_id": "transfer_c", "answer_timeout": 3,
        }, blocking=True, return_response=True))
        try:
            await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
            await asyncio.to_thread(picker.command, "/accept")
            result = await pickup_task
        finally:
            pickup_task.cancel()
            await asyncio.gather(pickup_task, return_exceptions=True)
        assert result["call_id"] == session.call_id
    else:
        await asyncio.to_thread(picker.dial, "pickup.transfer_c")
    await wait_for(lambda: session.state == "in_call")
    assert caller.read().count("Call established") == 1
    assert "Call established" not in ringing.read()
    relay = runtime.calls.resource_for(session.call_id, "relay")
    await wait_for(lambda: relay.left_tx_packets >= 20 and relay.right_tx_packets >= 20)
    await asyncio.to_thread(picker.hangup)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("forwarded", [False, True])
async def test_browser_service_can_join_an_existing_sip_group(trunks, registered_phones, forwarded):
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.dialog_info import snapshot
    from custom_components.voip_stack.store import store_manual_roster_entries
    runtime = trunks
    caller, _old, ringing = registered_phones
    browser = PhoneEndpoint(endpoint_id="pickup-browser", username="pickup-browser", device_id="pickup-browser-device", name="Pickup browser",
                            kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(browser)
    group = RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_c"]})
    runtime.roster.append(group)
    store_manual_roster_entries(runtime.hass, [group])
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial transfer_b" if forwarded else "/dial PickupGroup")
    await wait_for(lambda: bool(runtime.calls.sessions))
    session = next(iter(runtime.calls.sessions.values()))
    if forwarded:
        await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
        await runtime.calls.forward_call(call_id=session.call_id, destination="PickupGroup", on_failure="resume")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_c")))
    result = await runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": browser.device_id, "target_device_id": "transfer_c", "answer_timeout": 3,
        "media_client_id": "browser-pickup-owner",
    }, blocking=True, return_response=True)
    assert result["call_id"] == session.call_id
    await wait_for(lambda: "Call established" in caller.read())
    assert session.state == "in_call" and runtime.runtime.endpoints.get(browser.endpoint_id).active_call_id == session.call_id
    assert "Call established" not in ringing.read()
    await runtime.hass.services.async_call("voip_stack", "hangup", {"device_id": browser.device_id}, blocking=True)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_cancelling_callback_waiter_cannot_close_the_selected_fork_leg(trunks, registered_phones, monkeypatch):
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.dialog_info import snapshot
    from custom_components.voip_stack.dial_fork import ForkAnswerGate
    runtime = trunks
    from custom_components.voip_stack.websocket_api import CALL_EVENT
    events = []
    detach = runtime.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(event.data))
    caller, _original, picker = registered_phones
    runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_b"]}))
    runtime.runtime.endpoints.update("transfer_c", device_id="pickup-device")
    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(.01)
    original_confirm = ForkAnswerGate.confirm
    async def confirm(gate):
        result = await original_confirm(gate)
        task.cancel()
        return result
    monkeypatch.setattr(ForkAnswerGate, "confirm", confirm)
    await asyncio.to_thread(caller.command, "/dial PickupGroup")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
    session = next(iter(runtime.calls.sessions.values()))
    task = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "pickup-device", "target_device_id": "transfer_b", "answer_timeout": 3,
    }, blocking=True, return_response=True))
    try:
        result = (await asyncio.gather(task, return_exceptions=True))[0]
        assert isinstance(result, asyncio.CancelledError)
        await wait_for(lambda: session.state == "in_call")
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets > 20 and relay.right_tx_packets > 20)
        assert caller.read().count("Call established") == 1
        assert sum(event.get("event_type") == "picked_up" for event in events) == 1
        await asyncio.to_thread(picker.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool["used"]
    finally:
        detach()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_pickup_rollback_survives_repeated_cancellation(trunks, registered_phones, monkeypatch):
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay
    runtime = trunks
    caller, original, picker = registered_phones
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial transfer_b")
    await wait_for(lambda: any(s.state == "remote_ringing" for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    ports = set(runtime.runtime.rtp_port_pool['used'])
    entered, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    preparation = relay_owner = None
    original_prepare, original_stop = SipRtpRelay.prepare, SipRtpRelay.stop
    async def prepare(relay, **updates):
        nonlocal preparation, relay_owner
        await original_prepare(relay, **updates)
        if relay_owner is None:
            relay_owner = relay
            preparation = asyncio.current_task()
            entered.set()
            await asyncio.Event().wait()
    async def stop(relay):
        if relay is relay_owner:
            stopping.set()
            await release.wait()
        await original_stop(relay)
    monkeypatch.setattr(SipRtpRelay, "prepare", prepare)
    monkeypatch.setattr(SipRtpRelay, "stop", stop)
    try:
        await asyncio.to_thread(picker.command, "/dial pickup.transfer_b")
        await asyncio.wait_for(entered.wait(), 3)
        preparation.cancel()
        await asyncio.wait_for(stopping.wait(), 3)
        preparation.cancel()
        release.set()
        await asyncio.wait_for(asyncio.gather(preparation, return_exceptions=True), 3)
        assert runtime.runtime.rtp_port_pool['used'] == ports
        assert runtime.calls.resource_for(session.call_id, "pickup") is None
        assert not runtime.runtime.endpoints.get('transfer_c').active_call_id
        assert session.live
        await asyncio.to_thread(original.command, '/accept')
        await wait_for(lambda: session.state == 'in_call')
        relay = runtime.calls.resource_for(session.call_id, 'relay')
        await wait_for(lambda: relay.left_tx_packets > 10 and relay.right_tx_packets > 10)
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool['used']
    finally:
        release.set()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_declined_browser_pickup_preserves_real_group_and_next_call(trunks, registered_phones):
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.phone_state import phone_states
    from custom_components.voip_stack.roster import RosterEntry
    from homeassistant.exceptions import ServiceValidationError

    runtime = trunks
    caller = registered_phones[0]
    browsers = []
    for name in ("group-a", "group-b"):
        endpoint = PhoneEndpoint(endpoint_id=name, username=name, name=name, device_id=name + "-device",
                                 kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
        runtime.runtime.endpoints.register(endpoint)
        runtime.roster.append(RosterEntry(name, metadata={"local_ha": True, "endpoint_id": name}))
        browsers.append(endpoint)
    runtime.roster.append(RosterEntry("BrowserGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": [e.name for e in browsers]}))
    a, b = browsers

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    await asyncio.to_thread(caller.command, "/dial BrowserGroup")
    await wait_for(lambda: all(phone_states(runtime.hass)[e.endpoint_id]["state"] == "ringing" for e in browsers))
    session = next(iter(runtime.calls.sessions.values()))
    route = session.artifacts.pending_route
    await runtime.hass.services.async_call("voip_stack", "decline", {
        "device_id": a.device_id, "call_id": session.call_id,
    }, blocking=True)
    await wait_for(lambda: phone_states(runtime.hass)[a.endpoint_id]["state"] == "idle")
    members = route["ring_group_endpoint_ids"]
    for _ in range(3):
        with pytest.raises(ServiceValidationError):
            await runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": a.device_id, "target_device_id": b.device_id,
                "call_id": session.call_id, "media_client_id": "test-a", "answer_timeout": 1,
            }, blocking=True, return_response=True)
        assert phone_states(runtime.hass)[a.endpoint_id]["state"] == "idle"
        assert phone_states(runtime.hass)[b.endpoint_id]["state"] == "ringing"
        assert route["ring_group_endpoint_ids"] == members
        assert a.endpoint_id not in session.endpoint_claims
        assert not route["future"].done()
    await runtime.hass.services.async_call("voip_stack", "answer", {
        "device_id": b.device_id, "call_id": session.call_id, "media_client_id": "test-b",
    }, blocking=True)
    await wait_for(lambda: session.state == "in_call" and "Call established" in caller.read())
    await runtime.hass.services.async_call("voip_stack", "hangup", {"device_id": b.device_id}, blocking=True)
    await wait_for(lambda: not runtime.calls.sessions)
    await asyncio.to_thread(caller.command, "/dial " + a.name)
    await wait_for(lambda: phone_states(runtime.hass)[a.endpoint_id]["state"] == "ringing")
    await runtime.hass.services.async_call("voip_stack", "answer", {
        "device_id": a.device_id, "media_client_id": "test-a",
    }, blocking=True)
    await wait_for(lambda: caller.read().count("Call established") == 2)
    await runtime.hass.services.async_call("voip_stack", "hangup", {"device_id": a.device_id}, blocking=True)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.get("used")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_route_forward_invalidates_real_sip_pickup_before_ordinary_answer_commit(
    trunks, registered_phones, monkeypatch
):
    from custom_components.voip_stack.dial_fork import ForkAnswerGate
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    caller, _, picker = registered_phones
    ordinary, alternate = runtime.phones
    ordinary.auto_answer = False
    for index, phone in enumerate(runtime.phones):
        name = f"bedroom{index}"
        runtime.runtime.endpoints.update(name, availability="available")
        destination_index = next(position for position, row in enumerate(runtime.roster)
                                 if row.metadata.get("endpoint_id") == name)
        runtime.roster[destination_index] = RosterEntry(name,
            sip_uri=f"sip:{name}@127.0.0.1:{phone.transport.get_extra_info('sockname')[1]}",
            metadata={"endpoint_id": name, "endpoint_kind": "sip_account", "registered": True})
    browser = PhoneEndpoint(endpoint_id="route-browser", username="route-browser", name="Route browser", device_id="route-browser-device",
                            kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(browser)
    runtime.roster.append(RosterEntry(browser.username, name=browser.name, metadata={"local_ha": True, "endpoint_id": browser.endpoint_id}))
    runtime.roster.append(RosterEntry("RouteGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["bedroom0", browser.name]}))
    from custom_components.voip_stack.store import store_manual_roster_entries
    store_manual_roster_entries(runtime.hass, runtime.roster)
    events = []
    commands = []
    tickets = []
    original_submit = ForkAnswerGate.submit
    route_requested = runtime.hass.loop.create_future()
    session = None
    route = None

    def submit(gate, endpoint_id):
        ticket = original_submit(gate, endpoint_id)
        tickets.append(ticket)
        def selected(done):
            if done.cancelled() or not done.result():
                return
            # HA starts jobs eagerly by default. This callback only issues the
            # public command and the peer's real UDP answer; it does not delay
            # the controller or replace prepare_sip_pickup/validate/rollback.
            commands.append(runtime.hass.async_create_task(runtime.hass.services.async_call(
                "voip_stack", "forward", {"device_id": browser.device_id,
                    "call_id": session.call_id, "destination": "bedroom1"}, blocking=True)))
            route_requested.set_result(route["future"].done())
            ordinary.answer()
        ticket.selected.add_done_callback(selected)
        return ticket

    monkeypatch.setattr(ForkAnswerGate, "submit", submit)
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.001)
    try:
        await asyncio.to_thread(caller.command, "/dial RouteGroup")
        await asyncio.wait_for(ordinary.invited.wait(), 5)
        session = next(iter(runtime.calls.sessions.values()))
        route = session.artifacts.pending_route
        await wait_for(lambda: runtime.calls.resource_for(session.call_id, "fork_answer") is not None)
        # The peer's INVITE event only confirms that it sent 180. Wait until
        # the PBX has consumed that progress and published this leg as ringing;
        # otherwise the pickup can legitimately fail before testing arbitration.
        await wait_for(lambda: any(
            leg.endpoint_id == "bedroom0" and leg.state == "remote_ringing"
            for leg in session.legs.values()
        ))
        controls = [t for t in asyncio.all_tasks() if t.get_name() == "voip-dial-fork-control-browser:route-control"]
        branches = [t for t in asyncio.all_tasks() if t.get_name() == "voip-dial-fork-branches"]
        assert len(controls) == len(branches) == 1
        controls[0].add_done_callback(lambda _: events.append("route_read"))
        branches[0].add_done_callback(lambda t: events.append("ordinary_answered" if not t.cancelled() and t.result().winner else "ordinary_closed"))
        await asyncio.to_thread(picker.command, "/dial pickup.bedroom0")
        assert await asyncio.wait_for(route_requested, 5), "real forward must be accepted while confirmation is pending"
        await wait_for(lambda: commands[0].done() or session.state == "in_call")
        assert session.metadata.get("dest_endpoint_id") != "bedroom0", (
            "the old SIP answer must not commit after an accepted forward"
        )
        await asyncio.wait_for(commands[0], 6)
        await wait_for(lambda: alternate.invited.is_set() and session.state == "in_call")
        assert session.metadata["dest_endpoint_id"] == "bedroom1"
        assert not tickets[0].accepted
        assert runtime.calls.resource_for(session.call_id, "pickup") is None
        assert runtime.calls.resource_for(session.call_id, "fork_answer") is None
        assert events.index("route_read") < events.index("ordinary_answered")
        assert ordinary.bye.is_set() and len(alternate.invites) == 1
        assert caller.read().count("Call established") == 1
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.get("used")
        # Immediate next call uses the same caller and destination normally.
        await asyncio.to_thread(caller.command, "/dial bedroom1")
        await wait_for(lambda: len(alternate.invites) == 2 and caller.read().count("Call established") == 2)
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.get("used")
        assert not any(
            task.get_name().startswith(("voip-dial-fork", "voip-fork-confirm"))
            for task in asyncio.all_tasks() if not task.done()
        )
    finally:
        for command in commands:
            if not command.done():
                command.cancel()
        await asyncio.gather(*commands, return_exceptions=True)
        for peer in registered_phones:
            await asyncio.to_thread(peer.command, "/hangupall")


@pytest.mark.parametrize("call_id,generation,endpoint_id,terminal,expected", [
    ("selected-call", 7, "picker", False, True),
    ("other-call", 7, "picker", False, False),
    ("selected-call", 8, "picker", False, False),
    ("selected-call", 7, "other-picker", False, False),
    ("selected-call", 7, "picker", True, False),
])
def test_browser_pickup_authorization_requires_exact_call_token_and_phone(call_id, generation, endpoint_id, terminal, expected):
    from types import SimpleNamespace
    from custom_components.voip_stack.call_pickup import PickupClaim
    from custom_components.voip_stack.endpoint_session import CallToken, EndpointCallSession, SessionPhase
    from custom_components.voip_stack.pickup_destination import BrowserPickupDestination
    session = EndpointCallSession(call_id, generation,
        phase=SessionPhase.TERMINATING if terminal else SessionPhase.RINGING)
    claim = PickupClaim("picker", token=CallToken("selected-call", 7))
    BrowserPickupDestination(None, SimpleNamespace(endpoint_id="picker")).authorize_claim(claim)
    assert claim.authorizes_browser_answer(session, endpoint_id) is expected


@pytest.mark.parametrize("endpoint_id", ["picker", ""])
def test_sip_pickup_claim_grants_no_browser_answer_authority(endpoint_id):
    from types import SimpleNamespace
    from custom_components.voip_stack.call_pickup import PickupClaim
    from custom_components.voip_stack.endpoint_session import EndpointCallSession, SessionPhase
    from custom_components.voip_stack.pickup_destination import PickupDestination

    session = EndpointCallSession("native-pickup", 9, phase=SessionPhase.RINGING)
    claim = PickupClaim("picker", token=session.token)
    PickupDestination(None, SimpleNamespace(endpoint_id="picker")).authorize_claim(claim)
    assert not claim.authorizes_browser_answer(session, endpoint_id)
    assert not claim.authorizes_browser_answer(None, endpoint_id)
