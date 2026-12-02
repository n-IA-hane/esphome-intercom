"""Real browser controls retrieve a parked SIP peer without a media-start bypass."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import json
from pathlib import Path
import struct
import wave

import pytest

from custom_components.voip_stack.browser_playback import BrowserPlayback
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.store import config_entry
from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser, logical_browser as logical_browser,
    registered_phones as registered_phones, trunks as trunks, lab as lab,
)
from tests.test_browser_logical_availability_ha import resources
from tests.support.shared_codec_browser import Card
from tests.support.shared_codec_peer import measure_tone
from tests.test_shared_account_codec_media_ha import measure_browser


pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


async def until(predicate, seconds=5):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(.01)


async def media_stats(card, predicate, seconds=6):
    async with asyncio.timeout(seconds):
        while True:
            stats = await card.command("stats")
            if predicate(stats):
                return stats
            await asyncio.sleep(.02)


def only_new_streams(stats, old_requests):
    """The retained Call-ID can have two successive, independent browser sockets."""
    selected = {identity: call for identity, call in stats["calls"].items()
                if identity not in old_requests}
    return {**stats, "calls": selected,
            "streams": [stream for stream in stats["streams"]
                        if stream["request_id"] in selected]}


def appended_recording_tone(path, previous_bytes):
    """Measure only independent peer samples written after the parking boundary."""
    raw = path.read_bytes()
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    with wave.open(str(path), "rb") as reader:
        rate, width, channels = reader.getframerate(), reader.getsampwidth(), reader.getnchannels()
    assert width == 2 and channels == 1
    offset = 12
    while offset + 8 <= len(raw):
        kind, size = raw[offset:offset + 4], struct.unpack_from("<I", raw, offset + 4)[0]
        start = offset + 8
        if kind == b"data":
            first = start + max(0, (previous_bytes - start + width - 1) // width) * width
            return measure_tone(raw[first:start + size], rate, 650)
        offset = start + size + size % 2
    raise AssertionError("Independent Baresip recording has no data chunk")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 8}], indirect=True)
@pytest.mark.parametrize(("surface", "registered_phones"), [
    pytest.param("card", {"audio_codecs": {"transfer_a": "PCMU/8000/1"}}, id="card-audio"),
    pytest.param("dashboard", {"audio_codecs": {"transfer_a": "PCMU/8000/1"}}, id="dashboard-audio"),
    pytest.param("card", {"audio_codecs": {"transfer_a": "PCMU/8000/1"},
                 "video": ("transfer_a",), "video_keyframe_interval": 1}, id="card-video-camera-off"),
], indirect=["registered_phones"])
async def test_real_browser_call_to_parked_sip_peer_activates_audio_before_service_result(
    canonical_browser, registered_phones, hass_ws_client, hass_admin_user, tmp_path, monkeypatch, surface,
):
    runtime = canonical_browser
    entry = config_entry(runtime.hass)
    runtime.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    receive_video = bool(runtime.runtime.transport_config.get("experimental_sip_video"))
    monkeypatch.setenv("VOIP_PICKUP_SURFACE", surface)
    if surface == "dashboard":
        # Test-only speed-dial presentation is read through native get_states.
        # Keep it separate from backend route mappings: a route alias literally
        # named 701 would intentionally conflict with the parking namespace.
        # Commands, phone state, SIP routing and media authorization stay native.
        from homeassistant.helpers import entity_registry as er
        from custom_components.voip_stack.roster import RosterEntry, dump_roster_json

        directory = [RosterEntry("peer-shortcut", name="External SIP peer", number="transfer_a"),
                     RosterEntry("parking-shortcut", name="Retrieve parked call", number="701")]
        sensor = er.async_get(runtime.hass).async_get_entity_id("sensor", "voip_stack", "voip_stack_phonebook")
        assert sensor
        runtime.hass.states.async_set(sensor, str(len(directory)), {"roster_json": dump_roster_json(directory)})
    card, peer = Card(), registered_phones[0]
    entered, readiness = asyncio.Event(), []
    evidence = {"route": f"real Chromium {surface} -> registered Baresip -> park -> same {surface} calls 701",
                "manual_media_activation": False, "physical_device": False, "receive_video": receive_video,
                "directory_scope": "Two UI-only fixture shortcuts, not validation of the user's home catalog"
                    if surface == "dashboard" else "Native registered peer dialed by account name"}
    playback = None
    native_wait = BrowserPlayback.wait_ready
    baseline_recordings = {}

    async def observe_ready(owner, *, fail_on_detach=False):
        nonlocal playback
        playback = owner
        readiness.append({"event": "wait_ready_enter", "slot_present": "701" in lot.calls,
                          "ready": owner._ready, "attached": owner._connection is not None})
        entered.set()
        try:
            result = await native_wait(owner, fail_on_detach=fail_on_detach)
            readiness.append({"event": "wait_ready_completed", "ready": owner._ready,
                              "slot_present": "701" in lot.calls})
            return result
        except BaseException as error:
            readiness.append({"event": "wait_ready_failed", "error": type(error).__name__})
            raise

    try:
        await card.start(runtime, hass_ws_client, tmp_path / "chromium", hass_admin_user,
                         driver_path=Path(__file__).parent / "support/browser_pickup_chromium.py")
        await card.command("dial", destination="transfer_a")
        await asyncio.to_thread(peer.wait_for, "Call established", 5)
        before = await media_stats(card, lambda s: s["card"]["stats"].get("received", 0) >= 40
                                   and s["card"]["stats"].get("sent", 0) >= 40)
        call_id = before["card"]["callId"]
        assert call_id and before["card"]["ownedCallId"] == call_id
        evidence["initial"] = {"call_id": call_id,
            "browser_rx": measure_browser(before, call_id, "rx", 450),
            "browser_tx": measure_browser(before, call_id, "tx", 650)}
        if receive_video:
            before = await media_stats(card, lambda s: s["card"].get("video", {}).get("rendered", 0) > 0)
            assert before["card"]["videoActive"] and before["card"]["video"].get("sent", 0) == 0
            evidence["initial"]["receive_video_camera_off"] = before["card"]["video"]
        else:
            assert not before["card"]["videoActive"]
        lot = get_parking_lot(runtime.hass)
        await card.command("park")
        await until(lambda: "701" in lot.calls)
        parked = lot.calls["701"]
        assert parked.session.call_id == call_id and parked.session.live
        after_park = await media_stats(card, lambda s: s["card"]["state"] == "idle"
                                      and not s["card"]["callId"]
                                      and not s["progress"]["attachPending"]
                                      and not s["progress"]["pending"])
        evidence["parked"] = after_park
        old_requests = {event["request_id"] for event in after_park["wire_events"]
                        if event["event"] == "audio_ws_created"}
        baseline_recordings = {path.name: path.stat().st_size
                               for path in (tmp_path / "transfer_a").glob("*-dec.wav")}
        monkeypatch.setattr(BrowserPlayback, "wait_ready", observe_ready)
        await card.command("dial", destination="701")
        await asyncio.wait_for(entered.wait(), 4)
        await card.command("prepared-barrier")
        prepared = await card.command("stats")
        evidence["prepared"] = prepared
        pending_call = any(row["pending"] and row.get("service") == "call"
                           and row.get("destination") == "701" for row in prepared["requests"])
        no_new_socket = not (set(prepared["calls"]) - old_requests)
        blocked = bool(pending_call and no_new_socket and not prepared["progress"]["attachPending"]
                   and not playback._ready and playback._connection is None
                   and (prepared["progress"]["starting"] or prepared["progress"].get("intent")))
        # This is an observed dependency cycle, not a 15-second inactivity guess:
        # HA is awaiting READY, the real prepared event was handled by the card,
        # control requests have drained, and no browser media attach can progress.
        assert not blocked, {
            "cycle": "call_service reply waits for browser READY while card waits for the reply",
            "backend": readiness, "browser": prepared["progress"],
            "prepared_snapshots": prepared["audio_path_observations"],
            "wire_events": prepared["wire_events"],
        }
        after = await media_stats(card, lambda s: bool(set(s["calls"]) - old_requests)
                                  and s["card"]["callId"] == call_id
                                  and s["card"]["stats"].get("received", 0) >= 60
                                  and s["card"]["stats"].get("sent", 0) >= 60)
        await until(lambda: not lot.calls)
        assert readiness[0]["slot_present"] and readiness[-1]["event"] == "wait_ready_completed"
        assert readiness[-1]["ready"] and readiness[-1]["slot_present"]
        request = next(event for event in after["wire_events"]
                       if event["event"] == "service_request" and event.get("destination") == "701")
        result = next(event for event in after["wire_events"]
                      if event["event"] == "service_result" and event["id"] == request["id"])
        ready = [event for event in after["wire_events"] if event["event"] == "audio_ready"
                 and event["request_id"] not in old_requests]
        assert ready and result["success"] and request["timestamp"] < ready[0]["timestamp"] < result["timestamp"]
        latest = only_new_streams(after, old_requests)
        evidence["retrieved"] = {"browser_rx": measure_browser(latest, call_id, "rx", 450),
                                 "browser_tx": measure_browser(latest, call_id, "tx", 650),
                                 "stats": after}
        if receive_video:
            after = await media_stats(card, lambda s: s["card"].get("video", {}).get("rendered", 0) > 0)
            assert after["card"]["videoActive"] and after["card"]["video"].get("sent", 0) == 0
            evidence["retrieved"]["receive_video_camera_off"] = after["card"]["video"]
        call_request = next(row for row in after["requests"]
                            if row.get("service") == "call" and row.get("destination") == "701")
        assert call_request["send_video"] is False
        assert peer.read().count("Call established") == 1
        assert runtime.calls.get_session(call_id) is parked.session and parked.session.live
        await card.command("hangup")
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)["call_scoped_quiescent"])
        await asyncio.to_thread(peer.close)
        received = []
        for path in (tmp_path / "transfer_a").glob("*-dec.wav"):
            try:
                received.append(appended_recording_tone(path, baseline_recordings.get(path.name, 0)))
            except AssertionError:
                continue
        assert received, "The SIP peer must decode new browser microphone PCM after pickup"
        evidence["independent_peer_rx_after_park"] = received
        evidence["cleanup"] = resources(runtime)
    finally:
        evidence["readiness"] = readiness
        if card.process is not None and card.process.returncode is None:
            try:
                evidence["last_browser"] = await card.command("stats")
            except (TimeoutError, RuntimeError, BrokenPipeError) as error:
                evidence["driver_error"] = str(error)
        (tmp_path / "BROWSER_PARKING_CALL.json").write_text(json.dumps(evidence, indent=2) + "\n")
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        await card.close()
