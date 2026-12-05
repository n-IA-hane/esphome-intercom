"""Directed pickup retains the caller while a different real phone answers."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import math
import struct
import wave

import pytest
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase, SessionPhase
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, exchange_pcm,
    ready_audio, until,
)
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab
from .test_canonical_account_calls_ha import canonical_browser as canonical_browser
from .test_browser_logical_availability_ha import logical_browser as logical_browser

pytestmark = pytest.mark.ha


@pytest.fixture
async def live_documents(trunks, hass_ws_client, hass_admin_user):
    """Use native HA terminal subscriptions for each explicit browser contact."""
    from .test_browser_logical_availability_ha import open_browser_ws, ws_request

    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents

    runtime = trunks
    registry = bind_entry_documents(runtime.hass, runtime.runtime)
    connections = []

    class Documents:
        context = Context(user_id=hass_admin_user.id)

        def __init__(self):
            self.tasks = []

        async def connect(self, phone, document_id):
            """Associate an existing account through the real presence boundary."""
            entry = config_entry(runtime.hass)
            entity = er.async_get(runtime.hass).async_get_or_create(
                "event", "voip_stack", f"pickup-{phone.endpoint_id}", config_entry=entry)
            current = runtime.runtime.endpoints.require(phone.endpoint_id)
            runtime.runtime.endpoints.update(phone.endpoint_id,
                entity_ids=frozenset({*current.entity_ids, entity.entity_id}))
            connection = await open_browser_ws(runtime, hass_ws_client)
            connections.append((connection, phone.endpoint_id, document_id))
            await ws_request(connection, "voip_stack/subscribe_browser_terminal",
                endpoint_id=phone.endpoint_id, document_id=document_id, connection_epoch=1)
            contact, = [record for record in runtime.runtime.browser_documents.documents_for(phone.endpoint_id)
                if record.document_id == document_id]
            assert contact.user_id == hass_admin_user.id
            assert runtime.runtime.browser_documents.is_current(contact)
            return contact

    documents = Documents()
    try:
        yield documents
    finally:
        try:
            await drain_tasks(documents.tasks)
            for connection, endpoint_id, document_id in connections:
                await connection.close()
                await until(lambda: all(record.document_id != document_id
                    for record in runtime.runtime.browser_documents.documents_for(endpoint_id)))
        finally:
            registry.close()


@pytest.mark.parametrize("occupied", ["call", "resource", "leg"])
async def test_sip_pickup_cannot_retire_a_preliminary_with_owned_work(hass, occupied):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.sip.plan_execution import execute_sip_pickup
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    session = calls.create_session("picker", event_only=occupied != "call")
    closed = []

    async def close(reason):
        closed.append(reason)

    if occupied == "resource":
        session.add_resource("prepared-picker", object(), close)
    elif occupied == "leg":
        calls.add_leg(session.call_id, "admitted-picker", kind=LegKind.SIP, role="caller", state="ringing")
    from custom_components.voip_stack.pbx.plan.routing import ParkingDestination, ParkingMode, RouteAction, RouteDecision

    decision = RouteDecision(RouteAction.PARKING, parking=ParkingDestination(ParkingMode.DIRECTED_PICKUP, "desk"))
    resources, legs = tuple(session.resources), dict(session.legs)
    result = await execute_sip_pickup(SimpleNamespace(hass=hass),
        SimpleNamespace(call_id=session.call_id), decision, calls)
    assert result.status == 486
    assert calls.get_session(session.call_id) is session and session.live
    assert tuple(session.resources) == resources and session.legs == legs
    assert not closed and not session.termination_started.is_set()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 30}], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"audio_codecs": {"transfer_c": "opus/48000/2"}}], indirect=True)
@pytest.mark.parametrize("hangup_side", ["caller", "picker"])
async def test_jpeg_sip_caller_to_ha_account_can_be_picked_up_by_audio_only_phone(
    canonical_browser, registered_phones, tmp_path, caplog, hangup_side, hass_ws_client
):
    """P4-like JPEG caller, Casa HA account and Fanvil-like audio-only picker."""
    import socket

    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
    from custom_components.voip_stack.core import rtp, sdp
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from .test_browser_logical_availability_ha import open_browser_ws, resources, ws_request

    runtime = canonical_browser
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={
        **entry.data, "parking": {"enabled": True, "timeout": 180}, CONF_SIP_VIDEO: True,
    })
    runtime.runtime.transport_config[CONF_SIP_VIDEO] = True
    for endpoint in _integration_services(runtime.hass).get("udp_listener")._dialog_endpoints():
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
    browser = await open_browser_ws(runtime, hass_ws_client)

    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)

    try:
        # A configured account alone is offline. Keep a real document contact
        # alive so this scenario rings Casa before a different SIP phone picks up.
        await ws_request(
            browser,
            "voip_stack/subscribe_browser_terminal",
            endpoint_id=runtime.browser_endpoint_id,
            document_id="jpeg-caller-pickup",
            connection_epoch=1,
        )
        assert runtime.runtime.browser_documents.count(runtime.browser_endpoint_id) == 1
        assert runtime.runtime.endpoints.require(runtime.browser_endpoint_id).availability.value == "available"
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
        await browser.close()
        await wait_for(lambda: runtime.runtime.browser_documents.count(runtime.browser_endpoint_id) == 0)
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
    from custom_components.voip_stack.ha.runtime.entry import registration_data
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
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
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
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay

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
        from custom_components.voip_stack.pbx.plan.roster import RosterEntry
        runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_b"]}))
    await asyncio.to_thread(caller.command, "/dial PickupGroup" if group else "/dial transfer_b")
    await wait_for(lambda: any(session.phase is SessionPhase.RINGING
        for session in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
    previous_phase, previous_state = session.phase, session.state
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
        from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager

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
            assert session.live and (session.phase, session.state) == (previous_phase, previous_state)
            assert any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b"))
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
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release.set()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_browser_picks_up_local_phone_using_original_session(trunks, live_documents):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    phones = []
    documents = ["pickup-document-local-a", "pickup-document-local-b", "pickup-document-local-c"]
    for name, document_id in zip(("local-a", "local-b", "local-c"), documents, strict=True):
        phone = PhoneEndpoint(
            endpoint_id=name, username=name, name=name, device_id="device-" + name,
            kind=EndpointKind.BROWSER, capabilities=frozenset({"audio", "dtmf"}),
        )
        phones.append(phone)
        runtime.runtime.endpoints.register(phone)
        runtime.roster.append(RosterEntry(name, metadata={"local_ha": True, "endpoint_id": name}))
        await live_documents.connect(phone, document_id)
    runtime.runtime.directory.replace(runtime.roster)
    tasks = live_documents.tasks
    try:
        session, caller, originate = await begin_call(runtime, phones[0], phones[1].name,
            documents[0], live_documents.context, tasks, receive_video=False)
        await originate
        await until(lambda: runtime.runtime.softphones.get("local-b", {}).get("state") == "ringing")
        caller_leg = find_document_participant(session, "local-a")
        original_identity = (caller_leg, caller_leg.driver, document_audio_port(caller_leg), caller_leg.media)
        pickup = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "call", {
            "device_id": phones[2].device_id, "destination": "pickup.local-b",
            "media_client_id": documents[2], "receive_video": False,
        }, blocking=True, context=live_documents.context))
        tasks.append(pickup)
        picker = await ready_audio(runtime, "local-c", documents[2], tasks,
            call_id=session.call_id, command=pickup, ready=False)
        assert not pickup.done(), "Pickup must publish the descriptor before waiting for actual READY"
        picker.socket.send_ready()
        await pickup
        assert runtime.calls.get_session(session.call_id) is session
        assert session.phase is SessionPhase.ESTABLISHED
        assert not runtime.runtime.endpoints.get("local-b").active_call_id
        assert runtime.runtime.endpoints.get("local-c").active_call_id == session.call_id
        assert (find_document_participant(session, "local-a"), caller_leg.driver,
            document_audio_port(caller_leg), caller_leg.media) == original_identity
        assert not document_audio_port(caller_leg).closed
        await exchange_pcm(caller.socket, picker.socket, 7000)
        await exchange_pcm(picker.socket, caller.socket, 9000)
        await runtime.hass.services.async_call("voip_stack", "hangup", {
            "device_id": phones[2].device_id, "call_id": session.call_id,
            "expected_generation": session.generation,
        }, blocking=True, context=live_documents.context)
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: not runtime.runtime.media.owners_for("audio"))
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_sip_phone_picks_up_local_browser_call(
    trunks, registered_phones, live_documents, tmp_path
):
    from aiohttp import WSMsgType
    from types import SimpleNamespace
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(
        entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}}
    )
    phones = []
    documents = ["pickup-document-local-a", "pickup-document-local-b"]
    for name, document_id in zip(("local-a", "local-b"), documents, strict=True):
        phone = PhoneEndpoint(
            endpoint_id=name, username=name, name=name, device_id="device-" + name,
            kind=EndpointKind.BROWSER, capabilities=frozenset({"audio", "dtmf"}),
        )
        phones.append(phone)
        runtime.runtime.endpoints.register(phone)
        runtime.roster.append(RosterEntry(name, metadata={"local_ha": True, "endpoint_id": name}))
        await live_documents.connect(phone, document_id)
    runtime.runtime.directory.replace(runtime.roster)
    tasks = live_documents.tasks
    try:
        session, browser, originate = await begin_call(runtime, phones[0], phones[1].name,
            documents[0], live_documents.context, tasks, receive_video=False)
        await originate
        await until(lambda: runtime.runtime.softphones.get("local-b", {}).get("state") == "ringing")
        caller_leg = find_document_participant(session, "local-a")
        original_identity = (caller_leg, caller_leg.driver, document_audio_port(caller_leg), caller_leg.media)
        await asyncio.to_thread(registered_phones[2].dial, "pickup.local-b")
        assert session.state == "in_call"
        assert not runtime.runtime.endpoints.get("local-b").active_call_id
        media = audio_ws_view._active_softphone_media_session(runtime.hass, "local-a",
            document_id=documents[0], call_id=session.call_id)
        assert media is not None and media.frame_audio is document_audio_port(caller_leg)
        assert (find_document_participant(session, "local-a"), caller_leg.driver,
            document_audio_port(caller_leg), caller_leg.media) == original_identity
        capture = parse_audio_format_token(browser.socket.contracts[-1]["tx_format"])
        frame = struct.pack("<h", 7000) * (capture.nominal_frame_bytes // 2)
        for _ in range(20):
            browser.socket.messages.put_nowait(SimpleNamespace(
                type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame)))
            await asyncio.sleep(capture.frame_ms / 1000)
        async with asyncio.timeout(3):
            while not any(audio_ws.decode_audio_frame(await browser.socket.frames.get())):
                pass
        relay = runtime.calls.resource_for(session.call_id, "relay")
        destination_id = runtime.calls.bridge_link_for(session.call_id)
        audio = runtime.calls.get_leg_media(session.call_id, destination_id).audio
        assert relay.audio_leg is audio
        assert caller_leg.driver.current() and caller_leg.driver.leg is caller_leg
        assert audio.counters["rtp_tx"] > 0 and audio.counters["rtp_rx"] > 0
        await asyncio.to_thread(registered_phones[2].hangup)
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: not runtime.runtime.media.owners_for("audio"))
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        await asyncio.to_thread(registered_phones[2].close)
        decoded_capture = False
        for path in (tmp_path / "transfer_c").glob("*-dec.wav"):
            with wave.open(str(path), "rb") as recorded:
                assert recorded.getsampwidth() == 2
                samples = struct.unpack(f"<{recorded.getnframes() * recorded.getnchannels()}h",
                    recorded.readframes(recorded.getnframes()))
            decoded_capture |= any(all(6000 < value < 8000 for value in samples[start:start + 80])
                for start in range(0, max(0, len(samples) - 80), 80))
        assert decoded_capture, "The real SIP picker must decode the document's newly captured PCM"
    finally:
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"l16": ("transfer_c",)}], indirect=True)
@pytest.mark.parametrize("picker_codec,expected_route", [
    ("PCMA", "direct"), ("L16", "ha_transcoding"),
])
async def test_sip_pickup_uses_committed_relay_without_private_device_commands(
    trunks, registered_phones, monkeypatch, picker_codec, expected_route, live_documents
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.diagnostics import pbx_media_diagnostics
    from custom_components.voip_stack.ha.directory import device_resolver
    from custom_components.voip_stack.ha.device import esphome_actions
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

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
    await live_documents.connect(runtime.runtime.endpoints.require("browser-target"),
        "relay-pickup-target-document")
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
    publish = pbx_media_diagnostics.publish_media_processing

    def observe(hass, data, session):
        route = session.metadata.get("committed_media_route")
        if route in {"direct", "ha_transcoding"} and (
            not projected_routes or projected_routes[-1] != route
        ):
            projected_routes.append(route)
        publish(hass, data, session)

    monkeypatch.setattr(pbx_media_diagnostics, "publish_media_processing", observe)
    caller, _other, picker = registered_phones

    async def wait_for(predicate):
        async with asyncio.timeout(4):
            while not predicate():
                await asyncio.sleep(0.01)

    try:
        await asyncio.to_thread(caller.command, "/dial browser-target")
        await wait_for(lambda: any(
            session.phase is SessionPhase.RINGING
            and find_document_participant(session, "browser-target") is not None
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
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("pickup_path", ["sip_request", "sip_service", "browser_service"])
async def test_sip_pickup_after_forward_to_browser_retains_original_caller(
    trunks, registered_phones, pickup_path, live_documents
):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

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
    await live_documents.connect(runtime.runtime.endpoints.require("browser-target"),
        "forward-target-document")
    tasks = live_documents.tasks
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
    await runtime.runtime.forwarding.forward(
        call_id=session.call_id, destination="browser-target", on_failure="terminate"
    )
    await wait_for(
        lambda: session.phase is SessionPhase.RINGING
        and find_document_participant(session, "browser-target") is not None
    )
    # A physical ESP caller publishes its own outgoing projection while the
    # receiving browser session retains its internal ringing state.
    before_external_event = (session.phase, session.state)
    from custom_components.voip_stack.ha.presentation.call_events import fire_call_event as _fire_call_event
    _fire_call_event(runtime.hass, {
        "call_id": session.call_id, "state": "remote_ringing",
        "direction": "outgoing", "endpoint_id": "transfer_a",
    }, "esp")
    assert (session.phase, session.state) == before_external_event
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
            await live_documents.connect(runtime.runtime.endpoints.require("browser-picker"),
                "forward-picker-document")
            pickup = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "picker-device", "target_device_id": "browser-device",
                "media_client_id": "forward-picker-document",
            }, blocking=True, return_response=True, context=live_documents.context))
            tasks.append(pickup)
            document = await ready_audio(runtime, "browser-picker", "forward-picker-document", tasks,
                call_id=session.call_id, command=pickup, ready=False)
            assert not pickup.done()
            document.socket.send_ready()
            result = await pickup
            assert result["call_id"] == session.call_id
        else:
            runtime.runtime.endpoints.update("transfer_c", device_id="picker-device")
            await runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "picker-device", "target_device_id": "browser-device",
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
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    await drain_tasks(tasks)
    assert not runtime.runtime.media.owners_for("audio")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("picker_kind", ["sip", "browser"])
async def test_directed_pickup_of_parking_return_keeps_answered_caller(
    trunks, registered_phones, monkeypatch, picker_kind, live_documents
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
        lambda: session.artifacts.dial_attempt is not None
        and session.artifacts.dial_attempt.accepting
        and any(leg.endpoint_id == "transfer_b" and leg.phase is LegPhase.RINGING
            for leg in session.legs.values())
    )
    assert runtime.runtime.endpoints.get("transfer_b").active_call_id == session.call_id
    token = session.token
    tasks = live_documents.tasks
    document = None
    try:
        if picker_kind == "browser":
            from unittest.mock import AsyncMock
            from custom_components.voip_stack.pbx.account.phone_endpoint import (
                PhoneEndpoint,
                EndpointKind,
            )
            from custom_components.voip_stack.pbx.plan.roster import RosterEntry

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
            await live_documents.connect(runtime.runtime.endpoints.require("browser-picker"),
                "parking-picker-document")
            from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt

            gate = session.artifacts.dial_attempt
            assert isinstance(gate, DialAttempt) and gate.accepting
            route = session.artifacts.pending_route
            returning = runtime.calls.task_for(session.call_id, "forward")
            assert returning is not None and not returning.done()
            from types import SimpleNamespace
            forward = AsyncMock(wraps=runtime.runtime.forwarding.forward)
            monkeypatch.setattr(runtime.runtime, "forwarding", SimpleNamespace(forward=forward))
            pickup_task = asyncio.create_task(runtime.hass.services.async_call(
                "voip_stack", "call", {
                    "device_id": "browser-picker-device", "destination": "pickup.transfer_b",
                    "media_client_id": "parking-picker-document"}, blocking=True,
                context=live_documents.context))
            tasks.append(pickup_task)
            document = await ready_audio(runtime, "browser-picker", "parking-picker-document", tasks,
                call_id=session.call_id, command=pickup_task, ready=False)
            assert not pickup_task.done()
            document.socket.send_ready()
            await asyncio.wait_for(pickup_task, 4)
            result = await asyncio.wait_for(asyncio.shield(returning), 4)
            assert result.committed_for(session)
            forward.assert_not_called()  # The account's existing fork owns pickup.
            assert route.future.cancelled(), "The consumed route-command window must be retired"
            assert gate.closed and not gate.accepting
            assert session.artifacts.dial_attempt is gate
            adoption = gate.adoption.result()
            assert adoption.current and adoption.leg.endpoint_id == "browser-picker"
            assert len(gate.adoptions) == 1
            assert runtime.calls.get_session(token.call_id, generation=token.generation) is session
            assert set(session.endpoint_claims) == {"transfer_a", "browser-picker"}
            assert runtime.runtime.endpoints.get("browser-picker").active_call_id == session.call_id
            assert runtime.calls.resource_for(session.call_id, "pickup") is None
            relay = runtime.calls.resource_for(session.call_id, "relay")
            assert relay.left_media is source_audio
            assert relay.left_media.transport is source_transport
            assert relay.right_media is document.media.frame_audio
            from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
            async with asyncio.timeout(4):
                while not any(decode_audio_frame(await document.socket.frames.get())):
                    pass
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
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        if document is not None:
            await asyncio.wait_for(document.worker, 4)
            assert document.owner.released.is_set()
            assert not runtime.runtime.media.owners_for("audio")
    finally:
        for active in tuple(runtime.calls.sessions.values()):
            if active.live:
                from custom_components.voip_stack.pbx.call.termination import TerminationIntent
                await runtime.calls.request_termination(active.call_id, legacy_intent_from(TerminationIntent, "test_cleanup"))
        await drain_tasks(tasks)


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
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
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
        await wait_for(lambda: session.artifacts.dial_attempt is not None
            and session.artifacts.dial_attempt.accepting and any(
            leg.endpoint_id == "transfer_b" and leg.phase is LegPhase.RINGING
            for leg in session.legs.values()))
        pending = runtime.calls.resource_for(session.call_id, "preanswered")
        assert pending is not None and pending["final_response_sent"]
        assert caller.read().count("Call established") == 1
    previous_control = session.control
    recipient = picker
    if failure:
        from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
        from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection

        preceding_relay = runtime.calls.resource_for(session.call_id, "relay")
        preceding_link = runtime.calls.bridge_link_for(session.call_id)
        preceding_wire, preceding_leg = next((identity, leg) for identity, leg in session.legs.items()
            if leg.endpoint_id == "transfer_b" and leg.phase is LegPhase.RINGING)
        preceding_client = sip_calls.sip_client_for(runtime.calls, preceding_wire)
        preceding_forward = runtime.calls.task_for(session.call_id, "forward")
        preceding_policy = (session.owner, session.state, dict(session.metadata))
        preceding_legs = dict(session.legs)
        preceding_ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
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
            # The backend has returned, but the pickup owner still joins the
            # exact staged Leg's close before releasing its claim. Observe
            # completion of that whole rollback, not only its media substep.
            await wait_for(lambda: runtime.calls.resource_for(session.call_id, "pickup") is None)
            await wait_for(lambda: not runtime.runtime.endpoints.get("transfer_c").active_call_id)
        assert runtime.calls.get_session(session.call_id) is session and session.live
        assert (session.owner, session.state, dict(session.metadata)) == preceding_policy
        assert session.control is previous_control
        assert session.legs == preceding_legs and session.legs[preceding_wire] is preceding_leg
        assert sip_calls.sip_client_for(runtime.calls, preceding_wire) is preceding_client
        assert preceding_client.dialog is None
        assert runtime.calls.bridge_link_for(session.call_id) == preceding_link
        assert runtime.calls.task_for(session.call_id, "forward") is preceding_forward
        assert runtime.calls.resource_for(session.call_id, "relay") is preceding_relay
        assert runtime.calls.resource_for(session.call_id, "pickup") is None
        assert runtime.runtime.rtp_port_pool.snapshot().used_ports == preceding_ports
        assert runtime.runtime.endpoints.get("transfer_b").active_call_id == session.call_id
        assert caller.read().count("Call established") == 1
        # The original ringing peer can still answer the very same return
        # attempt after the failed pickup; media below must resume both ways.
        recipient = ringing
        await asyncio.to_thread(ringing.command, "/accept")
    else:
        await asyncio.to_thread(picker.dial, "pickup.transfer_b")
    await wait_for(lambda: session.state == "in_call"
        and getattr(runtime.calls.resource_for(session.call_id, "relay"), "video_relay", None) is not None)
    assert session.control is not previous_control and session.control.application is None
    session.control.require_current()
    assert session.participants.dest_endpoint_id == ("transfer_b" if failure else "transfer_c")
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
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("mixed", [False, True, "browser_only"])
@pytest.mark.parametrize("via_service", [False, True])
async def test_sip_pickup_wins_a_ringing_group_without_redialing_caller(
    registered_phones, trunks, mixed, via_service, live_documents
):
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    members = [] if mixed == "browser_only" else ["transfer_b"]
    if mixed:
        runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id="group-browser", username="group-browser", name="Group browser",
            device_id="group-browser-device", kind=EndpointKind.BROWSER, availability="available"))
        runtime.roster.append(RosterEntry("group-browser", metadata={"local_ha": True, "endpoint_id": "group-browser"}))
        await live_documents.connect(runtime.runtime.endpoints.require("group-browser"),
            "ring-group-target-document")
        members.append("group-browser")
    runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": members}))
    caller, ringing, picker = registered_phones
    async def wait_for(predicate):
        async with asyncio.timeout(6):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial PickupGroup")
    await wait_for(lambda: any(isinstance(s.artifacts.dial_attempt, DialAttempt)
                              and s.artifacts.dial_attempt.accepting
                              for s in runtime.calls.sessions.values()))
    session = next(iter(runtime.calls.sessions.values()))
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "group-browser" if mixed == "browser_only" else "transfer_b")))
    pickup_target = "group-browser" if mixed == "browser_only" else "transfer_b"
    if mixed == "browser_only":
        assert session.artifacts.dial_attempt.attempts == []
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
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
@pytest.mark.parametrize("early_only", [False, True])
@pytest.mark.parametrize("browser_source", [False, True])
async def test_early_replaces_matches_all_tags_before_picking_up(
    registered_phones, trunks, early_only, browser_source, live_documents
):
    import time
    from .test_refer_correlation import Peer
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount, SipRegistration
    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    caller, _old, _unused = registered_phones
    tasks = live_documents.tasks
    if browser_source:
        from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint

        source = PhoneEndpoint(endpoint_id="browser-replaces", username="browser-replaces", name="Browser replaces",
            device_id="browser-replaces-device", kind="browser", availability="available")
        runtime.runtime.endpoints.register(source)
        runtime.runtime.directory.replace(runtime.roster)
        await live_documents.connect(source, "replaces-source-document")
        session, _document, command = await begin_call(runtime, source, "transfer_b",
            "replaces-source-document", live_documents.context, tasks, receive_video=False)
        await command
    else:
        await asyncio.to_thread(caller.command, "/dial transfer_b")
    async with asyncio.timeout(4):
        while not any(s.state == "remote_ringing" for s in runtime.calls.sessions.values()):
            await asyncio.sleep(.01)
    session = next(iter(runtime.calls.sessions.values()))
    destination, = [leg for leg in session.legs.values()
        if leg.endpoint_id == "transfer_b" and leg.phase is LegPhase.RINGING]
    client = sip_calls.sip_client_for(runtime.calls, destination.leg_id)
    assert client is not None and len(client.early_dialogs) == 1
    remote_tag = next(iter(client.early_dialogs))
    from xml.etree import ElementTree
    from custom_components.voip_stack.drivers.sip.dialog_info import document
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot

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
    registrar = _integration_services(runtime.hass).get("registrar")
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("pickup-test", "Pickup test", "test-only")])
    registrar.registrations["pickup-test"] = SipRegistration(username="pickup-test", contact_uri=f"sip:pickup-test@127.0.0.1:{port}",
        source_host="127.0.0.1", source_port=port, transport="UDP", expires_at=time.time() + 60)
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    runtime.runtime.endpoints.register(PhoneEndpoint(endpoint_id="pickup-test", name="Pickup test", username="pickup-test", kind="sip_account"))
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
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
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        transport.close()
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("ending", ["cancel", "timeout"])
async def test_group_callback_failure_keeps_original_phone_ringing(trunks, registered_phones, ending):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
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
    original_phase, original_state = session.phase, session.state
    assert original_phase is SessionPhase.RINGING
    task = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "pickup-device", "target_device_id": "transfer_b", "answer_timeout": 1,
    }, blocking=True, return_response=True))
    try:
        await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_c")))
        if ending == "cancel":
            task.cancel()
        result = (await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 3))[0]
        assert isinstance(result, (asyncio.CancelledError, TimeoutError))
        assert session.live and (session.phase, session.state) == (original_phase, original_state)
        assert not runtime.runtime.endpoints.get("transfer_c").active_call_id
        assert any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b"))
        await asyncio.to_thread(original.command, "/accept")
        await wait_for(lambda: session.state == "in_call")
        relay = runtime.calls.resource_for(session.call_id, "relay")
        await wait_for(lambda: relay.left_tx_packets > 5 and relay.right_tx_packets > 5)
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("via_service", [False, True])
async def test_pickup_of_forwarded_group_uses_the_same_fork_owner(trunks, registered_phones, via_service):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    runtime = trunks
    caller, picker, ringing = registered_phones
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    runtime.roster.append(RosterEntry("PickupGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["transfer_c"]}))
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    store_manual_roster_entries(runtime.hass, [runtime.roster[-1]])
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)
    await asyncio.to_thread(caller.command, "/dial transfer_b")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_b")))
    session = next(iter(runtime.calls.sessions.values()))
    await runtime.runtime.forwarding.forward(call_id=session.call_id, destination="PickupGroup", on_failure="resume")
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
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": ("transfer_b", "transfer_c")}], indirect=True)
@pytest.mark.parametrize("forwarded", [False, True])
async def test_browser_service_can_join_an_existing_sip_group(trunks, registered_phones, forwarded, live_documents):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    runtime = trunks
    caller, _old, ringing = registered_phones
    browser = PhoneEndpoint(endpoint_id="pickup-browser", username="pickup-browser", device_id="pickup-browser-device", name="Pickup browser",
                            kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
    runtime.runtime.endpoints.register(browser)
    await live_documents.connect(browser, "group-picker-document")
    tasks = live_documents.tasks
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
        await runtime.runtime.forwarding.forward(call_id=session.call_id, destination="PickupGroup", on_failure="resume")
    await wait_for(lambda: any(item.state == "early" for item in snapshot(runtime.runtime, "transfer_c")))
    pickup = asyncio.create_task(runtime.hass.services.async_call("voip_stack", "pickup", {
        "device_id": browser.device_id, "target_device_id": "transfer_c", "answer_timeout": 3,
        "media_client_id": "group-picker-document",
    }, blocking=True, return_response=True, context=live_documents.context))
    tasks.append(pickup)
    document = await ready_audio(runtime, browser.endpoint_id, "group-picker-document", tasks,
        call_id=session.call_id, command=pickup, ready=False)
    assert not pickup.done()
    document.socket.send_ready()
    result = await pickup
    assert result["call_id"] == session.call_id
    await wait_for(lambda: "Call established" in caller.read())
    assert session.state == "in_call" and runtime.runtime.endpoints.get(browser.endpoint_id).active_call_id == session.call_id
    assert "Call established" not in ringing.read()
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
    async with asyncio.timeout(3):
        while not any(decode_audio_frame(await document.socket.frames.get())):
            pass
    await runtime.hass.services.async_call("voip_stack", "hangup", {
        "device_id": browser.device_id, "call_id": session.call_id,
        "expected_generation": session.generation,
    }, blocking=True, context=live_documents.context)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    await drain_tasks(tasks)
    assert not runtime.runtime.media.owners_for("audio")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_cancelling_callback_waiter_cannot_close_the_selected_fork_leg(trunks, registered_phones, monkeypatch):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    from custom_components.voip_stack.pbx.dial.answer_gate import ForkAnswerGate
    runtime = trunks
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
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
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        detach()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_pickup_rollback_survives_repeated_cancellation(trunks, registered_phones, monkeypatch):
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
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
    ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)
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
        assert runtime.runtime.rtp_port_pool.snapshot().used_ports == ports
        assert runtime.calls.resource_for(session.call_id, "pickup") is None
        assert not runtime.runtime.endpoints.get('transfer_c').active_call_id
        assert session.live
        await asyncio.to_thread(original.command, '/accept')
        await wait_for(lambda: session.state == 'in_call')
        relay = runtime.calls.resource_for(session.call_id, 'relay')
        await wait_for(lambda: relay.left_tx_packets > 10 and relay.right_tx_packets > 10)
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        release.set()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_declined_browser_pickup_preserves_real_group_and_next_call(trunks, registered_phones, live_documents):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.phone_state import phone_states
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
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
        await live_documents.connect(endpoint, name + "-pickup-document")
    runtime.roster.append(RosterEntry("BrowserGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": [e.name for e in browsers]}))
    a, b = browsers
    tasks = live_documents.tasks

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
    }, blocking=True, context=live_documents.context)
    await wait_for(lambda: phone_states(runtime.hass)[a.endpoint_id]["state"] == "idle")
    declined, = [leg for leg in session.legs.values()
        if leg.endpoint_id == a.endpoint_id and leg.phase is LegPhase.CLOSED]
    members = route.ring_group_endpoint_ids
    for _ in range(3):
        with pytest.raises(ServiceValidationError):
            await runtime.hass.services.async_call("voip_stack", "pickup", {
                "device_id": a.device_id, "target_device_id": b.device_id,
                "call_id": session.call_id, "media_client_id": "group-a-pickup-document", "answer_timeout": 1,
            }, blocking=True, return_response=True, context=live_documents.context)
        assert phone_states(runtime.hass)[a.endpoint_id]["state"] == "idle"
        assert phone_states(runtime.hass)[b.endpoint_id]["state"] == "ringing"
        assert route.ring_group_endpoint_ids == members
        assert a.endpoint_id not in session.endpoint_claims
        assert session.legs.get(declined.leg_id) is declined
        assert declined.phase is LegPhase.CLOSED
        assert not route.future.done()
    await answer_call(runtime, session, b, "group-b-pickup-document",
        live_documents.context, tasks, accept_video=False)
    await wait_for(lambda: session.state == "in_call" and "Call established" in caller.read())
    await runtime.hass.services.async_call("voip_stack", "hangup", {
        "device_id": b.device_id, "call_id": session.call_id,
        "expected_generation": session.generation,
    }, blocking=True, context=live_documents.context)
    await wait_for(lambda: not runtime.calls.sessions)
    await asyncio.to_thread(caller.command, "/dial " + a.name)
    await wait_for(lambda: phone_states(runtime.hass)[a.endpoint_id]["state"] == "ringing")
    successor, = runtime.calls.sessions.values()
    assert successor is not session
    await answer_call(runtime, successor, a, "group-a-pickup-document",
        live_documents.context, tasks, accept_video=False)
    await wait_for(lambda: caller.read().count("Call established") == 2)
    await runtime.hass.services.async_call("voip_stack", "hangup", {
        "device_id": a.device_id, "call_id": successor.call_id,
        "expected_generation": successor.generation,
    }, blocking=True, context=live_documents.context)
    await wait_for(lambda: not runtime.calls.sessions)
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
    await drain_tasks(tasks)
    assert not runtime.runtime.media.owners_for("audio")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_b"}], indirect=True)
async def test_route_forward_invalidates_real_sip_pickup_before_ordinary_answer_commit(
    trunks, registered_phones, monkeypatch, live_documents
):
    from custom_components.voip_stack.pbx.dial.answer_gate import ForkAnswerGate
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    runtime = trunks
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": {**entry.data["parking"], "enabled": True}})
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    for index in range(2):
        update_phone_subentry(runtime.hass, entry, f"bedroom{index}", {"audio_codecs": ["L16"]})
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
    await live_documents.connect(browser, "route-control-document")
    runtime.roster.append(RosterEntry(browser.username, name=browser.name, metadata={"local_ha": True, "endpoint_id": browser.endpoint_id}))
    runtime.roster.append(RosterEntry("RouteGroup", metadata={"step_timeout": 15, "group_type": "ring", "members": ["bedroom0", browser.name]}))
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    store_manual_roster_entries(runtime.hass, runtime.roster)
    events = []
    records = []
    detach_records = runtime.calls.subscribe_committed(records.append)
    accepted_position = None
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
            decision = route.future

            def answer_after_decision(resolved):
                nonlocal accepted_position
                if route_requested.done():
                    return
                if resolved.cancelled():
                    route_requested.set_exception(AssertionError("The ringing route was cancelled"))
                    return
                try:
                    choice = resolved.result()
                except Exception as error:
                    route_requested.set_exception(error)
                    return
                if choice.action != "forward":
                    route_requested.set_exception(AssertionError(f"Unexpected route decision {choice.action}"))
                    return
                accepted_position = len(records)
                events.append("forward_accepted")
                ordinary.answer()
                events.append("ordinary_answer_sent")
                route_requested.set_result(True)

            def service_returned(command):
                if route_requested.done() or decision.done():
                    return
                if command.cancelled():
                    route_requested.cancel()
                else:
                    error = command.exception()
                    route_requested.set_exception(error or AssertionError("Forward returned without a route decision"))

            decision.add_done_callback(answer_after_decision)
            command = runtime.hass.async_create_task(runtime.hass.services.async_call(
                "voip_stack", "forward", {"device_id": browser.device_id,
                    "call_id": session.call_id, "destination": "bedroom1"},
                blocking=True, context=live_documents.context))
            commands.append(command)
            command.add_done_callback(service_returned)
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
        await wait_for(lambda: session.artifacts.dial_attempt is not None
            and session.artifacts.dial_attempt.accepting)
        original_dial = session.artifacts.dial_attempt
        # The peer's INVITE event only confirms that it sent 180. Wait until
        # the PBX has consumed that progress and published this leg as ringing;
        # otherwise the pickup can legitimately fail before testing arbitration.
        await wait_for(lambda: any(
            leg.endpoint_id == "bedroom0" and leg.phase is LegPhase.RINGING
            for leg in session.legs.values()
        ))
        await asyncio.to_thread(picker.command, "/dial pickup.bedroom0")
        assert await asyncio.wait_for(route_requested, 5), "real forward must be accepted while confirmation is pending"
        await wait_for(lambda: commands[0].done() or session.state == "in_call")
        assert session.participants.dest_endpoint_id != "bedroom0", (
            "the old SIP answer must not commit after an accepted forward"
        )
        await asyncio.wait_for(commands[0], 6)
        await wait_for(lambda: alternate.invited.is_set() and session.state == "in_call")
        assert session.participants.dest_endpoint_id == "bedroom1"
        assert not tickets[0].accepted
        assert runtime.calls.resource_for(session.call_id, "pickup") is None
        assert original_dial.closed and not original_dial.accepting
        assert session.artifacts.dial_attempt is not original_dial
        assert events.index("forward_accepted") < events.index("ordinary_answer_sent")
        assert accepted_position is not None
        established = [record.snapshot for record in records[accepted_position:]
            if record.call_id == session.call_id and record.snapshot.phase is SessionPhase.ESTABLISHED]
        assert established
        assert all(dict(snapshot.topology)["dest_endpoint_id"] == "bedroom1"
            for snapshot in established), "No committed Call may adopt the superseded answer"
        assert ordinary.bye.is_set() and len(alternate.invites) == 1
        assert caller.read().count("Call established") == 1
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        # Immediate next call uses the same caller and destination normally.
        await asyncio.to_thread(caller.command, "/dial bedroom1")
        await wait_for(lambda: len(alternate.invites) == 2 and caller.read().count("Call established") == 2)
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not runtime.calls.sessions)
        assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
        await wait_for(lambda: not session.tasks and not session.cleanup_tasks)
        assert original_dial.closed and not original_dial.operation.current
    finally:
        detach_records()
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
async def test_browser_pickup_authorization_requires_exact_call_token_and_phone(
    trunks, live_documents, call_id, generation, endpoint_id, terminal, expected
):
    from homeassistant.core import ServiceCall
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    from custom_components.voip_stack.pbx.call.session import CallToken, CallSession
    from custom_components.voip_stack.ha.services.pickup_receiver import pickup_receiver
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint

    picker = PhoneEndpoint(endpoint_id="picker", name="Picker", username="picker",
        kind="browser", device_id="picker-device")
    trunks.runtime.endpoints.register(picker)
    document_id = "pickup-authorization-document"
    await live_documents.connect(picker, document_id)
    call = ServiceCall(trunks.hass, "voip_stack", "pickup", {"media_client_id": document_id},
        context=live_documents.context)
    session = CallSession(call_id, generation,
        phase=SessionPhase.TERMINATING if terminal else SessionPhase.RINGING)
    receiver = pickup_receiver(call, picker)
    claim = PickupAdmission(
        "picker", token=CallToken("selected-call", 7),
        browser_endpoint_id=receiver.endpoint_id,
        browser_choice=receiver.document_choice,
        browser_user_id=receiver.document_user_id,
    )
    assert claim.browser_user_id == live_documents.context.user_id
    assert claim.browser_choice.media_client_id == document_id
    assert claim.authorizes_browser_answer(session, endpoint_id) is expected


@pytest.mark.parametrize("endpoint_id", ["picker", ""])
def test_sip_pickup_claim_grants_no_browser_answer_authority(endpoint_id):
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    from custom_components.voip_stack.pbx.call.session import CallSession
    from custom_components.voip_stack.pbx.call.phases import SessionPhase

    session = CallSession("native-pickup", 9, phase=SessionPhase.RINGING)
    claim = PickupAdmission("picker", token=session.token)
    assert not claim.authorizes_browser_answer(session, endpoint_id)
    assert not claim.authorizes_browser_answer(None, endpoint_id)
