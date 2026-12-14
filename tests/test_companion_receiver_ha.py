"""One real PBX Dial with in-process Companion phone transport and SIP peers."""

import asyncio
from dataclasses import dataclass, field
import struct

import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings

from .native_document_test_inputs import until
from .test_browser_logical_availability_ha import end_call, public_phone, resources
from .test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)

pytestmark = [
    pytest.mark.ha,
    pytest.mark.parametrize("trunks", [True], indirect=True),
    pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 8}], indirect=True),
]


@dataclass
class Invitation:
    handler: object
    caller: str
    timeout: float
    outcomes: list = field(default_factory=list)

    async def cancel(self):
        self.outcomes.append("cancel")

    async def end(self):
        self.outcomes.append("end")


class Companion:
    """Only the external component is replaced at the provider boundary."""

    def __init__(self, user):
        self.user = user
        self.online = {"one", "two"}
        self.invites = {}
        self.provider = None

    def register_provider(self, domain, provider):
        assert domain == "voip_stack" and self.provider is None
        self.provider = provider
        return lambda: setattr(self, "provider", None)

    def available(self, device_id):
        return device_id in self.online

    def devices(self):
        return {"one": "Kitchen Android", "two": "Hall Android"}

    def user_id(self, device_id):
        return self.user.id

    async def ring_device(self, device_id, caller, timeout, handler):
        assert device_id not in self.invites
        self.invites[device_id] = handle = Invitation(handler, caller, timeout)
        return handle


@pytest.fixture
async def mobile(canonical_browser, hass_admin_user):
    lab = canonical_browser
    manager = Companion(hass_admin_user)
    lab.hass.data["companion_phone"] = manager
    lab.hass.bus.async_fire("companion_phone_ready")
    await lab.hass.async_block_till_done()
    assert manager.provider is not None
    assert {"account_id": lab.browser_endpoint_id, "name": "Casa"} in await manager.provider.accounts(hass_admin_user.id)
    await manager.provider.async_bind("one", hass_admin_user.id, lab.browser_endpoint_id)
    try:
        yield manager
    finally:
        if manager.provider is not None:
            for device in ("one", "two"):
                await manager.provider.async_unbind(device)
        lab.hass.data.pop("companion_phone")


async def test_opt_in_persists_without_a_browser(canonical_browser, mobile):
    lab = canonical_browser
    identity = lab.browser_endpoint_id
    assert not lab.runtime.browser_documents.counts
    assert (await public_phone(lab))["availability"] == "available"
    assert not lab.runtime.ha_bindings.has_popup_binding(identity)
    await lab.runtime.ha_bindings.async_close()
    assert mobile.provider is None
    bindings = HaCardBindings(lab.hass, config_entry(lab.hass), lab.runtime,
        lambda ids: recompute_account_availability(lab.hass, ids))
    lab.runtime.ha_bindings = bindings
    try:
        await bindings.async_start()
        assert mobile.provider.binding("one") == [identity]
        mobile.online.clear()
        lab.hass.bus.async_fire("companion_phone_availability", {"device_id": "one", "available": False})
        await lab.hass.async_block_till_done()
        assert (await public_phone(lab))["availability"] == "offline"
        await mobile.provider.async_unbind("one")
        assert mobile.provider.binding("one") == []
    finally:
        await bindings.async_close()


@pytest.mark.parametrize("outcome", ["answer", "cancel", "decline_sibling"])
async def test_two_receivers_share_one_account(canonical_browser, registered_phones, mobile, outcome):
    lab = canonical_browser
    caller, *_ = registered_phones
    await mobile.provider.async_bind("two", mobile.user.id, lab.browser_endpoint_id)
    try:
        await asyncio.to_thread(caller.command, f'/dial sip:221@127.0.0.1:{lab.runtime.transport_config["sip_port"]}')
        await until(lambda: len(mobile.invites) == 2)
        first, second = mobile.invites["one"], mobile.invites["two"]
        assert first.timeout == second.timeout == 8
        assert (await public_phone(lab))["state"] == "ringing"
        assert not lab.runtime.browser_documents.counts
        if outcome == "cancel":
            await end_call(lab, caller)
            await until(lambda: first.outcomes and second.outcomes)
            assert first.outcomes == second.outcomes == ["cancel"]
            with pytest.raises(ConnectionError):
                await first.handler.async_answer()
            return
        if outcome == "decline_sibling":
            await second.handler.async_decline()
            await until(lambda: second.outcomes)
            assert (await public_phone(lab))["state"] == "ringing"
        await asyncio.wait_for(first.handler.async_answer(), 2)
        assert "Call established" not in caller.read()
        await asyncio.wait_for(first.handler.async_ready(), 3)
        await asyncio.to_thread(caller.wait_for, "Call established", 3)
        await until(lambda: second.outcomes)
        assert second.outcomes == ["cancel"]
        with pytest.raises(ConnectionError):
            await second.handler.async_answer()
        await second.handler.async_hangup()
        assert (await public_phone(lab))["state"] == "in_call"
        await first.handler.async_hangup()
        await until(lambda: first.outcomes)
        assert first.outcomes == ["end"]
    finally:
        await end_call(lab, caller)
        assert resources(lab)["call_scoped_quiescent"]


async def test_manual_callback_gates_destination_and_exchanges_audio(canonical_browser, mobile):
    lab = canonical_browser
    peer = lab.phones[0]
    peer.auto_answer = True
    result = await lab.hass.services.async_call("voip_stack", "call", {
        "device_id": "browser-casa", "destination": "bedroom0",
    }, blocking=True, return_response=True)
    session = lab.calls.get_session(result["call"]["call_id"])
    try:
        await until(lambda: mobile.invites)
        handler = mobile.invites["one"].handler
        assert not peer.invites
        await asyncio.wait_for(handler.async_answer(), 2)
        assert not peer.invites
        await asyncio.wait_for(handler.async_ready(), 3)
        await until(lambda: session.answer_committed)
        assert len(peer.invites) == 1
        client = session.legs[peer.invites[0].header("Call-ID")].driver.client
        assert client.dialog.recv_format.encoding == client.dialog.send_format.encoding == "L16"
        audio_in = client.dialog.recv_format
        samples = audio_in.audio_format.nominal_frame_samples
        target = (client.local_ip, client.local_rtp_port)
        async def send():
            sequence = 1
            while True:
                handler.receive_pcm(struct.pack("<h", 7100) * 960)
                packet = rtp.RtpPacket(payload_type=audio_in.payload_type, sequence=sequence,
                    timestamp=sequence * samples, ssrc=9287, marker=False,
                    payload=struct.pack(">h", 5300) * samples)
                await lab.hass.loop.sock_sendto(peer.rtp_socket, rtp.build_packet(packet), target)
                sequence += 1
                await asyncio.sleep(.02)

        async def at_phone():
            while True:
                audio = await handler.send_pcm()
                assert len(audio) == 1920
                if all(abs(sample - 5300) <= 2 for sample, in struct.iter_unpack("<h", audio)):
                    return

        async def at_peer():
            while True:
                raw, _time = await peer.audio.get()
                packet = rtp.parse_packet(raw)
                if (packet.payload_type == client.dialog.send_format.payload_type and packet.payload
                        and all(abs(sample - 7100) <= 2 for sample, in struct.iter_unpack(">h", packet.payload))):
                    return

        async with asyncio.timeout(4), asyncio.TaskGroup() as group:
            sending = group.create_task(send())
            await asyncio.gather(group.create_task(at_phone()), group.create_task(at_peer()))
            sending.cancel()
        await handler.async_hangup()
        await asyncio.wait_for(peer.bye.wait(), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        await until(lambda: mobile.invites["one"].outcomes)
        assert mobile.invites["one"].outcomes == ["end"]
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        if session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": session.call_id}, blocking=True)


async def test_account_editor_and_provider_share_opt_in(canonical_browser, mobile):
    from custom_components.voip_stack.ha.configuration.phone_flow import PhoneSubentryFlowHandler
    from homeassistant.exceptions import Unauthorized

    lab = canonical_browser
    entry = config_entry(lab.hass)
    sub_id = lab.browser_subentry.subentry_id
    flow = PhoneSubentryFlowHandler()
    flow.hass = lab.hass
    flow._get_entry = lambda: entry
    flow._get_reconfigure_subentry = lambda: entry.subentries[sub_id]
    result = await flow.async_step_reconfigure()
    schema = result["data_schema"]
    field = next(key for key in schema.schema if key.schema == "companion_receivers")
    assert field.default() == ["one"]
    assert schema.schema[field].config["multiple"]
    assert schema.schema[field].config["options"] == [
        {"value": "one", "label": "Kitchen Android"}, {"value": "two", "label": "Hall Android"}]
    data = schema({"companion_receivers": ["one", "two"]})
    stored = await flow.async_step_sip_account(data)
    assert stored["type"] == "abort" and stored["reason"] == "reconfigure_successful"
    assert mobile.provider.binding("two") == [lab.browser_endpoint_id]
    assert mobile.provider.binding("one") == [lab.browser_endpoint_id]
    with pytest.raises(Unauthorized):
        await mobile.provider.async_bind("one", "other-owner", lab.browser_endpoint_id)
    await mobile.provider.async_unbind("one", lab.browser_endpoint_id)
    assert mobile.provider.binding("two") == [lab.browser_endpoint_id]
    assert mobile.provider.binding("one") == []


@pytest.mark.parametrize("phase", ["ringing", "preparing", "connected"])
async def test_revoking_the_only_receiver_ends_its_invitation(canonical_browser, mobile, phase):
    lab = canonical_browser
    peer = lab.phones[0]
    result = await lab.hass.services.async_call("voip_stack", "call", {
        "device_id": "browser-casa", "destination": "bedroom0",
    }, blocking=True, return_response=True)
    session = lab.calls.get_session(result["call"]["call_id"])
    try:
        await until(lambda: mobile.invites)
        handler = mobile.invites["one"].handler
        if phase != "ringing":
            await asyncio.wait_for(handler.async_answer(), 2)
        if phase == "connected":
            await asyncio.wait_for(handler.async_ready(), 3)
            await until(lambda: session.answer_committed)
        await mobile.provider.async_unbind("one")
        await asyncio.wait_for(session.terminated.wait(), 2)
        await until(lambda: mobile.invites["one"].outcomes)
        assert mobile.invites["one"].outcomes == (["end"] if phase == "connected" else ["cancel"])
        if phase != "connected":
            assert not peer.invites
        with pytest.raises(ConnectionError):
            await handler.async_ready()
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        if session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": session.call_id}, blocking=True)


@pytest.mark.parametrize("route", ["callback", "incoming", "callback_early_ready"])
async def test_webrtc_companion_duplex_sip(
    canonical_browser, hass_admin_user, hass_client, hass_ws_client, hass_read_only_access_token,
    monkeypatch, route, record_property,
):
    """Use the production invitation and WebRTC drivers, with loopback ICE and SIP."""
    from fractions import Fraction
    import numpy as np
    from uuid import uuid4
    import aiortc as rtc
    from av import AudioFrame, AudioResampler
    from custom_components.voip_stack.ha import companion
    from homeassistant.components.mobile_app import websocket_api as mobile_ws
    from homeassistant.helpers import device_registry as dr
    from homeassistant.setup import async_setup_component
    from pytest_homeassistant.common import MockConfigEntry

    lab = canonical_browser
    user = hass_admin_user
    monkeypatch.setattr("aioice.ice.get_host_addresses", lambda **_kwargs: ["127.0.0.1"])
    # Keep the loopback call independent of public STUN and verify a local-only provider.
    monkeypatch.setattr("homeassistant.components.web_rtc.async_get_ice_servers", lambda _hass: [])
    webhook = uuid4().hex
    mobile = MockConfigEntry(domain="mobile_app", title="Companion", data={
        "device_id": "handset", "webhook_id": webhook, "user_id": user.id, "app_data": {"native_calls": 2}})
    mobile.add_to_hass(lab.hass)
    phone = dr.async_get(lab.hass).async_get_or_create(config_entry_id=mobile.entry_id,
        identifiers={("mobile_app", "handset")}, name="Companion")
    lab.hass.data["mobile_app"] = {"config_entries": {webhook: mobile}, "push_channel": {}}
    assert await async_setup_component(lab.hass, "websocket_api", {})
    mobile_ws.async_setup_commands(lab.hass)
    push = await hass_ws_client(lab.hass)
    await push.send_json({"id": 1, "type": "mobile_app/push_notification_channel",
                          "webhook_id": webhook, "support_confirm": True})
    assert (await push.receive_json())["success"]

    async def notification(expected, request_id):
        message = await asyncio.wait_for(push.receive_json(), 3)
        assert message["type"] == "event" and message["id"] == 1
        event = message["event"]
        assert event["message"] == "command_call" and event["data"]["call_action"] == expected
        await push.send_json({"id": request_id, "type": "mobile_app/push_notification_confirm",
                              "webhook_id": webhook, "confirm_id": event["hass_confirm_id"]})
        assert (await push.receive_json())["success"]
        return event["data"]

    companion.setup(lab.hass)
    manager = lab.hass.data["companion_phone"]
    http = await hass_client()
    lab.hass.bus.async_fire("companion_phone_ready")
    await lab.hass.async_block_till_done()
    provider = manager.providers["voip_stack"]
    await provider.async_bind(phone.id, user.id, lab.browser_endpoint_id)
    peer = lab.phones[0]
    peer.auto_answer = True

    def tone(freq, rate, count, offset):
        index = np.arange(count) + offset
        return (9000 * np.sin(2 * np.pi * freq * index / rate)).astype("int16")

    def frequency(pcm, rate):
        samples = np.asarray(pcm, dtype=float)
        spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
        assert np.mean(samples ** 2) > 250 * 250
        return int(round(np.argmax(spectrum) * rate / len(samples)))

    class Microphone(rtc.AudioStreamTrack):
        sample = 0

        async def recv(self):
            await asyncio.sleep(.02)
            frame = AudioFrame(format="s16", layout="mono", samples=960)
            frame.planes[0].update(tone(650, 48000, 960, self.sample).tobytes())
            frame.sample_rate = 48000
            frame.time_base = Fraction(1, 48000)
            frame.pts = self.sample
            self.sample += 960
            return frame

    connection = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
    connection.addTrack(Microphone())
    session = incoming = watcher = None
    try:
        if route in {"callback", "callback_early_ready"}:
            result = await lab.hass.services.async_call("voip_stack", "call", {
                "device_id": "browser-casa", "destination": "bedroom0",
            }, blocking=True, return_response=True)
            session = lab.calls.get_session(result["call"]["call_id"])
        else:
            from custom_components.voip_stack.core.audio_format import AudioFormat
            from custom_components.voip_stack.core.codec_policy import CodecPolicy
            from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
            from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
            from .test_automation_originate_ha import PHONE_CAPABILITIES, register_client_capabilities
            from .test_trunk_calls_ha import sip_test_account

            account = sip_test_account(lab, "bedroom0")
            incoming = SipCallClient(local_ip="127.0.0.1", local_name="Studio", local_uri_user=account.username,
                username=account.username, password=account.password, local_sip_port=0,
                local_rtp_port=peer.rtp_socket.getsockname()[1],
                supported_formats=[AudioFormat(16000, frame_ms=20)], codec_policy=CodecPolicy(audio=("L16",)))
            incoming.transport, incoming.protocol = await lab.hass.loop.create_datagram_endpoint(
                lambda: SipDatagramQueueProtocol(incoming.queue), local_addr=("127.0.0.1", 0))
            incoming.local_sip_port = incoming.transport.get_extra_info("sockname")[1]
            await register_client_capabilities(lab, 0, incoming, PHONE_CAPABILITIES)
            assert await incoming.invite(target="221", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3) == "ringing"
            session = lab.calls.get_session(incoming.dialog_ids.call_id)
        notify = await notification("ring", 2)
        path = notify["call_path"]
        invitation = manager.calls[notify["call_id"]]

        async def update(action, **data):
            response = await http.post(path, json={"action": action, **data})
            assert response.status == 200
            return await response.json()

        other = {"Authorization": f"Bearer {hass_read_only_access_token}"}
        assert (await http.get(path, headers=other)).status == 404
        assert (await http.post(path, json={"action": "answer"}, headers=other)).status == 404
        assert (await (await http.get(path)).json())["state"] == "ringing"
        assert (await update("answer"))["state"] == "connecting"
        await connection.setLocalDescription(await connection.createOffer())
        answer = await update("offer", sdp=connection.localDescription.sdp)
        async with asyncio.timeout(6), asyncio.TaskGroup() as group:
            ready = None
            if route == "callback_early_ready":
                # Hold the far side of the ICE handshake until the HTTP command
                # is actually waiting. The account is still only ringing here.
                ready = group.create_task(update("ready"))
                await until(lambda: invitation.lock.locked())
                assert not ready.done() and not invitation.peer.connected.is_set()
            assert not peer.invites and not session.answer_committed
            await connection.setRemoteDescription(rtc.RTCSessionDescription(**answer))
            await until(lambda: connection.connectionState == "connected" and
                        invitation.peer.pc.connectionState == "connected", timeout=5)
            if ready is None:
                assert not peer.invites and not session.answer_committed
                ready = group.create_task(update("ready"))
            assert (await ready)["state"] == "active"
        if incoming is not None:
            assert await incoming.wait_for_final(timeout=3) == "in_call"
            watcher = asyncio.create_task(incoming.wait_for_dialog_termination())
            audio_in, audio_out = incoming.dialog.send_format, incoming.dialog.recv_format
            target = (incoming.dialog.remote_rtp_host, incoming.dialog.remote_rtp_port)
        else:
            await until(lambda: session.answer_committed)
            assert len(peer.invites) == 1
            client = session.legs[peer.invites[0].header("Call-ID")].driver.client
            audio_in, audio_out = client.dialog.recv_format, client.dialog.send_format
            target = (client.local_ip, client.local_rtp_port)
        assert audio_in.encoding == audio_out.encoding == "L16"
        samples = audio_in.audio_format.nominal_frame_samples

        async def sip_microphone():
            sequence = 1
            while True:
                wave = tone(950, audio_in.audio_format.sample_rate, samples, sequence * samples)
                packet = rtp.RtpPacket(payload_type=audio_in.payload_type, sequence=sequence,
                    timestamp=sequence * samples, ssrc=9287, marker=False, payload=wave.astype(">i2").tobytes())
                await lab.hass.loop.sock_sendto(peer.rtp_socket, rtp.build_packet(packet), target)
                sequence += 1
                await asyncio.sleep(audio_in.audio_format.frame_ms / 1000)

        async def sip_speaker():
            rate = audio_out.audio_format.sample_rate
            pcm = bytearray()
            while len(pcm) < rate * 2:
                packet = rtp.parse_packet((await peer.audio.get())[0])
                if packet.payload_type == audio_out.payload_type:
                    pcm.extend(packet.payload)
            return frequency(np.frombuffer(pcm, dtype=">i2")[-rate // 2:], rate)

        async def rtc_speaker():
            track = connection.getReceivers()[0].track
            resample = AudioResampler(format="s16", layout="mono", rate=48000)
            pcm = bytearray()
            while len(pcm) < 96000:
                for frame in resample.resample(await track.recv()):
                    pcm.extend(bytes(frame.planes[0])[:frame.samples * 2])
            return frequency(np.frombuffer(pcm, dtype="<i2")[-24000:], 48000)

        async with asyncio.timeout(7), asyncio.TaskGroup() as group:
            sending = group.create_task(sip_microphone())
            at_sip, at_rtc = await asyncio.gather(group.create_task(sip_speaker()), group.create_task(rtc_speaker()))
            sending.cancel()
        record_property("webrtc_to_sip_hz", at_sip)
        record_property("sip_to_webrtc_hz", at_rtc)
        assert abs(at_sip - 650) <= 5 and abs(at_rtc - 950) <= 5, (at_sip, at_rtc)
        if incoming is not None:
            await incoming.terminate()
            await asyncio.wait_for(watcher, 3)
        else:
            assert (await update("hangup"))["state"] == "ended"
            await asyncio.wait_for(peer.bye.wait(), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert (await notification("cancel", 3))["call_id"] == notify["call_id"]
        assert not manager.calls and not provider.active and not lab.runtime.browser_documents.counts
        assert (await http.post(path, json={"action": "answer"})).status == 404
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": session.call_id}, blocking=True)
        if incoming is not None:
            await incoming.close()
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        await connection.close()
        await provider.async_unbind(phone.id)
        await companion.shutdown(lab.hass)
        await push.close()


@pytest.mark.parametrize("winner", ["sip", "browser", "companion"])
async def test_shared_account_companion_browser_and_sip_race(canonical_browser, mobile, hass_ws_client, winner):
    """The same account can ring over all three transports with one committed source."""
    from .document_media_test_inputs import connected_document
    from .test_account_callback_races_ha import _answer, _documents
    from .test_phone_callback_ha import _hangup, _start

    lab = canonical_browser
    clients = await _documents(lab, hass_ws_client)
    source, target = lab.phones
    source.auto_answer = False
    target.auto_answer = True
    session = command = None
    try:
        await mobile.provider.async_bind("one", mobile.user.id, "bedroom0")
        assert set(mobile.provider.binding("one")) == {lab.browser_endpoint_id, "bedroom0"}
        result = await _start(lab)
        session = lab.calls.get_session(result["call"]["call_id"])
        await until(lambda: mobile.invites and source.invited.is_set())
        dial = session.artifacts.dial_attempt
        invitation = mobile.invites["one"]
        assert len(dial.offers.pending) == 3
        assert not target.invites
        if winner == "browser":
            command = asyncio.create_task(_answer(lab, session, "callback-race-one"))
            async with connected_document(lab, "bedroom0", "callback-race-one", command=command,
                                          call_id=session.call_id):
                await asyncio.wait_for(command, 3)
                await until(lambda: session.answer_committed)
        else:
            await asyncio.wait_for(invitation.handler.async_answer(), 2)
            if winner == "sip":
                source.answer()
            else:
                await asyncio.wait_for(invitation.handler.async_ready(), 3)
            await until(lambda: session.answer_committed)
        assert len(dial.adoptions) == len(target.invites) == 1
        if winner != "sip":
            await until(lambda: any(message.method == "CANCEL" for message in source.requests))
        if winner == "companion":
            assert not invitation.outcomes
            await invitation.handler.async_hangup()
        else:
            await until(lambda: invitation.outcomes)
            assert invitation.outcomes == ["cancel"]
            with pytest.raises(ConnectionError):
                await invitation.handler.async_ready()
            await invitation.handler.async_hangup()
            assert session.live
            await _hangup(lab, session)
        await asyncio.wait_for(target.bye.wait(), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        if session is not None and session.live:
            await _hangup(lab, session)
        if command is not None:
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)
        for client in clients:
            await client.close()


async def test_account_binding_through_native_http_editor(canonical_browser, mobile, hass_client,
                                                           enable_custom_integrations):
    """The actual HA form exposes labels and retains the other receiver on save."""
    from homeassistant.components.config.config_entries import (
        SubentryManagerFlowIndexView, SubentryManagerFlowResourceView,
    )
    from homeassistant.setup import async_setup_component
    from .support.ha_frontend import prepare_frontend_dependency

    lab = canonical_browser
    entry = config_entry(lab.hass)
    assert await async_setup_component(lab.hass, "http", {})
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "lovelace", "media_source", "network", "web_rtc"})
    prepare_frontend_dependency(lab.hass)
    for view in (SubentryManagerFlowIndexView, SubentryManagerFlowResourceView):
        lab.hass.http.register_view(view(lab.hass.config_entries.subentries))
    http = await hass_client()
    path = "/api/config/config_entries/subentries/flow"
    request = {"handler": [entry.entry_id, "phone"], "subentry_id": lab.browser_subentry.subentry_id}
    editor = await (await http.post(path, json=request)).json()
    assert editor["step_id"] == "sip_account"
    field = next(item for item in editor["data_schema"] if item["name"] == "companion_receivers")
    assert field["default"] == ["one"]
    assert field["selector"]["select"]["options"][1] == {"value": "two", "label": "Hall Android"}
    reply = await (await http.post(path + "/" + editor["flow_id"],
                                    json={"companion_receivers": ["one", "two"]})).json()
    assert reply["type"] == "abort" and reply["reason"] == "reconfigure_successful"
    assert mobile.provider.binding("one") == mobile.provider.binding("two") == [lab.browser_endpoint_id]


@pytest.mark.parametrize("reason", ["read_only", "reassigned", "disconnected"])
async def test_live_receiver_authorization(canonical_browser, hass_admin_user, hass_read_only_user, monkeypatch, reason):
    from dataclasses import replace
    from types import SimpleNamespace
    from homeassistant.auth.const import GROUP_ID_READ_ONLY
    from custom_components.voip_stack.ha import companion
    from custom_components.voip_stack.ha.companion.mobile import Phone

    lab = canonical_browser
    messages = []
    channel = SimpleNamespace(async_send_notification=lambda message, failed: messages.append(message))
    phone = Phone("handset", "registration", hass_admin_user.id, "Companion", channel)
    phones = {phone.device_id: phone}
    monkeypatch.setattr(companion, "phones", lambda _hass: dict(phones))
    manager = lab.hass.data["companion_phone"] = companion.PhoneManager(lab.hass)
    manager.start()
    await lab.hass.async_block_till_done()
    provider = manager.providers["voip_stack"]
    await provider.async_bind(phone.device_id, phone.user_id, lab.browser_endpoint_id)
    session = None
    try:
        result = await lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "browser-casa", "destination": "bedroom0",
        }, blocking=True, return_response=True)
        session = lab.calls.get_session(result["call"]["call_id"])
        await until(lambda: messages)
        invitation = manager.calls[messages[0]["data"]["call_id"]]
        await invitation.update(hass_admin_user, {"action": "answer"})
        await invitation.handler.async_ready()
        await until(lambda: session.answer_committed)
        if reason == "read_only":
            await lab.hass.auth.async_update_user(hass_admin_user, group_ids=[GROUP_ID_READ_ONLY])
        else:
            phones[phone.device_id] = (replace(phone, user_id=hass_read_only_user.id)
                                       if reason == "reassigned" else replace(phone, channel=None))
            manager.refresh()
        await lab.hass.async_block_till_done()
        if reason == "disconnected":
            assert session.live
            assert provider.binding(phone.device_id) == [lab.browser_endpoint_id]
            await invitation.handler.async_hangup()
        if reason == "reassigned":
            assert not provider.binding(phone.device_id)
        await asyncio.wait_for(session.terminated.wait(), 3)
        await until(lambda: not manager.calls)
        assert not provider.active and resources(lab)["call_scoped_quiescent"]
        with pytest.raises(ConnectionError):
            invitation.handler.receive_pcm(bytes(960))
    finally:
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "browser-casa", "call_id": session.call_id}, blocking=True)
        await provider.async_unbind(phone.device_id)
        await companion.shutdown(lab.hass)


@pytest.mark.parametrize("language, phrase", [("en", "official Home Assistant app"), ("it", "ufficiale di Home Assistant")])
async def test_companion_help_without_a_dead_picker(canonical_browser, mobile, monkeypatch, language, phrase):
    from homeassistant.helpers.translation import async_get_translations
    from custom_components.voip_stack.ha.configuration.phone_flow import PhoneSubentryFlowHandler

    lab = canonical_browser
    entry = config_entry(lab.hass)
    sub_id = lab.browser_subentry.subentry_id

    async def editor():
        flow = PhoneSubentryFlowHandler()
        flow.hass = lab.hass
        flow._get_entry = lambda: entry
        flow._get_reconfigure_subentry = lambda: entry.subentries[sub_id]
        schema = (await flow.async_step_reconfigure())["data_schema"]
        field = next(key for key in schema.schema if key.schema == "companion_receivers")
        return flow, schema, schema.schema[field].config

    translations = await async_get_translations(lab.hass, language, "config_subentries", ["voip_stack"])
    text = translations["component.voip_stack.config_subentries.phone.step.sip_account.data_description.companion_receivers"]
    assert phrase in text and "Companion Phone" in text and "Incoming calls" in text
    with monkeypatch.context() as patch:
        patch.setattr(mobile, "devices", lambda: {})
        flow, schema, field = await editor()
        assert field["mode"] == "list" and field["multiple"] and not field["options"]
        result = await flow.async_step_sip_account(schema({"companion_receivers": []}))
        assert result["reason"] == "reconfigure_successful"
        # Editing the account while no devices are offered must preserve saved receivers.
        assert mobile.provider.binding("one") == [lab.browser_endpoint_id]
    _, _, field = await editor()
    assert field["mode"] == "dropdown" and len(field["options"]) == 2
