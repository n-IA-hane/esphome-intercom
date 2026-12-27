"""Authenticated Chromium audio survives an HA interpreter stall."""

import asyncio
import ctypes
import os
import re
import signal
import time

import pytest

from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port
from custom_components.voip_stack.drivers.ws.participants import find_document_participant
from custom_components.voip_stack.ha.composition.integration import _audio_failed
from tests.sip_peer_sockets import bind_media_pair
from tests.support.native_authenticated_browser import NativeCard, native_browser_server
from tests.support.unprivileged_sipp import sipp_peer, trace_receipt
from tests.terminal_test_inputs import legacy_intent_for
from tests.test_browser_logical_availability_ha import resources
from tests.test_native_browser_authorization_chromium_ha import (
    lab as lab, media_stats, native_local_accounts as native_local_accounts, until,
)

pytestmark = [pytest.mark.ha, pytest.mark.browser_real, pytest.mark.timeout(60)]


def _check_tone(frames):
    assert len(frames) >= 5
    poor = [(index, round(frame["start"], 3), round(frame["rms"], 1), round(frame["tone_ratio"], 3))
            for index, frame in enumerate(frames) if frame["rms"] <= 500 or frame["tone_ratio"] <= .8]
    assert not poor, poor


async def _check_playback(card, seconds):
    start = (await card.command("tap-stats"))["contextTime"]
    report = await card.command("tap-stats", through=start + seconds)
    _check_tone(report["frames"][-5:])


async def _hear_during_stall(tones, record_property):
    """Measure each actual playback worklet on the browser's own clock."""
    for card, frequency in tones.items():
        assert (await card.command("tap-playback", frequency_hz=frequency))["actualPlaybackNode"]
    await asyncio.gather(*(_check_playback(card, .25) for card in tones))
    await asyncio.gather(*(card.command("reset-audio") for card in tones))

    # PyDLL keeps this interpreter's GIL throughout. Bound the audio interval
    # conservatively by both round-trip command times on the host.
    before = time.monotonic()
    left = await asyncio.gather(*(card.command("tap-stats") for card in tones))
    blocked = time.monotonic()
    assert ctypes.PyDLL(None).usleep(600_000) == 0
    resumed = time.monotonic()
    right = await asyncio.gather(*(card.command("tap-stats") for card in tones))
    after = time.monotonic()
    record_property("ha_gil_stall_ms", round((resumed - blocked) * 1000, 1))
    assert resumed - blocked >= .59
    for card, first, last in zip(tones, left, right, strict=True):
        report = await card.command("tap-stats", through=last["contextTime"] + .08)
        measured = [frame for frame in report["frames"]
                    if frame["start"] >= first["contextTime"] + (blocked - before)
                    and frame["end"] <= last["contextTime"] - (after - resumed)]
        record_property(f"echoed_20ms_frames_at_{tones[card]}Hz", len(measured))
        record_property(f"min_tone_ratio_{tones[card]}Hz", round(min(f["tone_ratio"] for f in measured), 3))
        record_property(f"min_rms_{tones[card]}Hz", round(min(f["rms"] for f in measured), 1))
        assert len(measured) >= 20 and not report["overflow"]
        assert all(abs(nxt["start"] - prev["end"]) < .0001 for prev, nxt in zip(measured, measured[1:]))
        # The authenticated socket stays open for signaling and DTMF only.
        state = await card.command("stats")
        for key in ("underruns", "tx_dropped", "frames_drop", "inserted_ms", "removed_ms"):
            record_property(f"{key}_{tones[card]}Hz", state["card"]["stats"].get(key, 0))
        _check_tone(measured)
        assert len(state["active_media"]) == 1 and not state["errors"]
        assert not any(stream["bytes"] for stream in state["streams"])


@pytest.fixture
async def isolated_audio(native_local_accounts, hass_client_no_auth, caplog, monkeypatch):
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    monkeypatch.setattr("homeassistant.components.web_rtc.async_get_ice_servers", lambda _hass: [])
    lab = native_local_accounts
    client = await native_browser_server(lab, hass_client_no_auth)
    engine = lab.runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(lab.runtime, legs))
    try:
        await engine.start()
        process = engine.process
        assert process.running and process.pid != os.getpid()
        yield lab, client, engine
    finally:
        await engine.close()
        lab.runtime.media_streams.engine = None
    assert process.pid is None


async def _wait_audio(card):
    state = await media_stats(card, lambda view: view["card"]["audioReady"]
        and view["card"]["stats"].get("received", 0) >= 60
        and view["card"]["stats"].get("sent", 0) >= 60)
    assert state["native_auth"] == ["auth_required", "auth_ok"]
    assert not state["errors"] and len(state["active_media"]) == 1
    return state["card"]["callId"]


async def _end_remaining(lab):
    for live in list(lab.calls.sessions.values()):
        await lab.calls.terminate_call_wait(live.call_id,
            intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))


@pytest.mark.parametrize("codec", ["pcm", "opus"])
async def test_real_chromium_audio_sipp_echo_during_ha_stall(
    isolated_audio, hass_admin_user, hass_access_token, unused_udp_port_factory, tmp_path, record_property,
    codec,
):
    """The same child owns the browser transport and the SIP RTP leg."""
    lab, client, engine = isolated_audio
    process = engine.process
    source = lab.runtime.endpoints.require("Reception")
    sip_port = unused_udp_port_factory()
    rtp, rtcp = bind_media_pair()
    media_port = rtp.getsockname()[1]
    rtp.close()
    rtcp.close()
    card = NativeCard()
    try:
        await card.start_native(client, tmp_path / "chromium", hass_admin_user, hass_access_token,
                                device_id=source.ha_device_id, microphone_hz=450, unprocessed_microphone=True,
                                microphone_seconds=10)
        assert await card.command("audio-codec", value=codec) == {
            "previous": "pcm", "value": codec, "options": ["PCM 48 kHz", "Opus 48 kHz"]}
        async with sipp_peer(tmp_path / "sipp", sip_port, media_port=media_port) as peer:
            try:
                await card.command("dial", destination=f"sip:echo@127.0.0.1:{sip_port}")
                await until(lambda: any(doc.active for doc in engine.documents.values()), seconds=10)
                document, = engine.documents.values()
                assert document.process is process and document.current()
                call_id = await _wait_audio(card)
                session = lab.calls.get_session(call_id)
                browser = find_document_participant(session, source.endpoint_id)
                assert document.lease is document_audio_port(browser).document
                remote, = [leg for leg in session.legs.values() if leg.sip_call_id and leg.dialog
                           and leg.dialog.dialog and leg.dialog.dialog.remote_sip_port == sip_port]
                dialog = remote.dialog.dialog
                assert dialog.send_format.encoding == dialog.recv_format.encoding == "PCMU"
                audio = remote.media.audio
                assert audio.control.process is process
                await until(lambda: audio.tx_packets >= 40 and audio.rx_packets >= 40)

                first = await card.command("rtc-stats")
                assert first["active"] and first["mode"] == codec, first
                if codec == "opus":
                    assert first["sections"] == ["m=audio"]
                    assert first["txCodec"].lower() == first["rxCodec"].lower() == "audio/opus"
                else:
                    assert first["sections"] == ["m=application"] and first["channel"] == "voip-pcm-v1"
                await _hear_during_stall({card: 450}, record_property)
                assert document.active and document.current() and engine.process is process
                last = await card.command("rtc-stats")
                for direction in ("sent", "received"):
                    kbps = (last[direction] - first[direction]) * 8 / (last["time"] - first["time"])
                    record_property(direction + "_kbps", round(kbps, 1))
                    if codec == "opus":
                        assert 0 < kbps < 240
                    else:
                        assert kbps > 600

                if codec == "opus":
                    await document.receiver.fallback()
                else:
                    # A stalled browser main thread cannot service the channel.
                    # Fall back over the already authorized socket.
                    await card.command("block-main", milliseconds=200)
                await until(lambda: not engine.documents)
                await _check_playback(card, .6)
                recovered = await card.command("stats")
                assert recovered["card"]["callId"] == call_id and not recovered["errors"]
                assert recovered["media_connections"] == 1
                assert {stream["direction"] for stream in recovered["streams"] if stream["bytes"]} == {"rx", "tx"}
                assert document.lease.current and lab.calls.get_session(call_id) is session
                peer.send_signal(signal.SIGUSR2)
                await card.command("hangup")
                peer.send_signal(signal.SIGUSR1)
                assert await asyncio.wait_for(peer.wait(), 6) == 0
                screen = (tmp_path / "sipp/sip-screen.log").read_text()
                echoed = [int(value) for value in re.findall(r"(\d+) Total echo RTP pckts 1st stream", screen)]
                assert echoed and max(echoed) >= 40
                trace, _ = trace_receipt(tmp_path / "sipp")
                assert all(item in trace for item in ("INVITE sip:", "SIP/2.0 200 OK", "ACK sip:", "BYE sip:"))
                await until(lambda: not lab.calls.sessions and resources(lab)["call_scoped_quiescent"]
                            and not engine.documents and not engine.ports)
            finally:
                await _end_remaining(lab)
    finally:
        await card.close()


@pytest.mark.parametrize(("caller_codec", "callee_codec"), [
    ("pcm", "pcm"), ("opus", "opus"), ("opus", "pcm"),
])
async def test_two_native_chromium_calls_keep_their_own_audio_during_ha_stall(
    isolated_audio, hass_admin_user, hass_access_token, tmp_path, record_property,
    caller_codec, callee_codec,
):
    """Two distinct browser tones remain audible with HA blocked and after one fallback."""
    lab, client, engine = isolated_audio
    caller, callee = NativeCard(), NativeCard()
    process = engine.process
    try:
        await asyncio.gather(*(card.start_native(client, tmp_path / account, hass_admin_user,
            hass_access_token, device_id=lab.runtime.endpoints.require(account).ha_device_id,
            microphone_hz=frequency, unprocessed_microphone=True, microphone_seconds=10)
            for card, account, frequency in ((caller, "Reception", 450), (callee, "Office", 750))))
        await until(lambda: all(lab.runtime.browser_documents.count(name) == 1 for name in ("Reception", "Office")))
        for card, codec in ((caller, caller_codec), (callee, callee_codec)):
            if codec == "opus":
                assert (await card.command("audio-codec", value=codec))["value"] == codec
        await caller.command("dial", destination="Office")
        await callee.command("wait-answer")
        await callee.command("answer")
        await until(lambda: len(engine.documents) == 2 and all(doc.active for doc in engine.documents.values()),
                    seconds=10)
        first, second = await asyncio.gather(_wait_audio(caller), _wait_audio(callee))
        assert first and first == second
        assert (await caller.command("rtc-stats"))["mode"] == caller_codec
        assert (await callee.command("rtc-stats"))["mode"] == callee_codec
        session = lab.calls.get_session(first)
        documents = {}
        for name in ("Reception", "Office"):
            participant = find_document_participant(session, name)
            document = document_audio_port(participant).document.direct
            assert document.process is process and document.current() and document.active
            documents[name] = document
        await _hear_during_stall({caller: 750, callee: 450}, record_property)
        assert engine.process is process and all(doc.active for doc in documents.values())

        # Drop only the caller's data channel. The other browser stays on RTC.
        await documents["Reception"].receiver.fallback()
        await until(lambda: len(engine.documents) == 1)
        await asyncio.gather(_check_playback(caller, .6), _check_playback(callee, .6))
        local, remote = await asyncio.gather(caller.command("stats"), callee.command("stats"))
        assert {stream["direction"] for stream in local["streams"] if stream["bytes"]} == {"tx", "rx"}
        assert not any(stream["bytes"] for stream in remote["streams"])
        assert documents["Office"].active and documents["Office"].current()
        for state in (local, remote):
            assert state["card"]["callId"] == first and not state["errors"] and state["media_connections"] == 1
        await callee.command("hangup")
        await until(lambda: not lab.calls.sessions and resources(lab)["call_scoped_quiescent"]
                    and not engine.documents and not engine.ports)
    finally:
        await _end_remaining(lab)
        await asyncio.gather(caller.close(), callee.close())
