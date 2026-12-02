"""Three actual Chromium documents use the common conference PCM participants."""

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack import invite_router
from custom_components.voip_stack.account_runtime import recompute_account_availability
from custom_components.voip_stack.conference import conference_manager
from custom_components.voip_stack.directory_runtime import compose_directory_entries
from custom_components.voip_stack.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.phone_config import endpoint_from_subentry
from custom_components.voip_stack.roster import dump_roster_json
from custom_components.voip_stack.store import config_entry
from tests.test_native_browser_authorization_chromium_ha import (
    lab as lab, native_local_accounts as native_local_accounts, media_stats, until,
)
from tests.test_browser_logical_availability_ha import resources
from tests.test_shared_account_codec_media_ha import measure_browser
from tests.support.native_authenticated_browser import NativeCard, native_browser_server

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


def measure_mix(stats, call_id, expected, excluded):
    """Independent FFT oracle on actual Chromium CDP PCM, without product codecs."""
    streams = [stream for stream in stats["streams"] if stream["direction"] == "rx"
        and stream["request_id"] in stats["active_media"]
        and stats["calls"][stream["request_id"]] == call_id]
    assert len(streams) == 1, streams
    stream = streams[0]
    fmt = stats["formats"][stream["request_id"]][1]
    assert fmt == "16000:s16le:1:20"
    samples = np.frombuffer(Path(stream["file"]).read_bytes(), dtype="<i2").astype(float)
    assert len(samples) >= 8000
    samples = samples[-8000:]
    samples -= samples.mean()
    rms = float(np.sqrt(np.mean(samples ** 2)))
    power = abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2
    bins = np.fft.rfftfreq(len(samples), 1 / 16000)
    audible = power[(bins >= 100) & (bins <= 3000)].sum()
    ratios = {frequency: float(power[abs(bins - frequency) <= 12].sum() / audible)
        for frequency in (*expected, excluded)}
    assert rms > 100, rms
    assert all(ratios[frequency] > .25 for frequency in expected), ratios
    assert ratios[excluded] < .03, ratios
    return {"pcm_format": fmt, "samples": len(samples), "rms": rms,
            "other_microphone_power_ratios": {hz: ratios[hz] for hz in expected},
            "own_microphone_power_ratio": ratios[excluded]}


async def test_three_chromium_conference_documents_mix_n_minus_one_and_reload_same_participant(
    native_local_accounts, monkeypatch, hass_client_no_auth, hass_admin_user, hass_access_token,
    tmp_path, caplog,
):
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    runtime = native_local_accounts
    entry = config_entry(runtime.hass)
    third = ConfigSubentry(subentry_type="phone", title="Lobby", unique_id="phone:Lobby", data={
        "kind": "sip_account", "name": "Lobby", "username": "Lobby", "username_source": "user",
        "password": "isolated-fixture-only", "enabled": True,
        "ha_bindings": [{"source": "migration", "enabled": True}],
    })
    runtime.hass.config_entries.async_add_subentry(entry, third)
    endpoint = endpoint_from_subentry(entry, third)
    runtime.runtime.endpoints.register(endpoint)
    device = async_ensure_endpoint_device(runtime.hass, entry, endpoint, runtime.runtime.endpoints)
    entity = er.async_get(runtime.hass).async_get_or_create("event", "voip_stack", "Lobby-call",
        config_entry=entry, device_id=device.id)
    runtime.runtime.endpoints.update("Lobby", entity_ids=(entity.entity_id,))
    runtime.runtime.ha_bindings.refresh_config()
    recompute_account_availability(runtime.hass)
    names = ("Reception", "Office", "Lobby")
    room_name = "Chromium conference"
    accounts = [runtime.runtime.endpoints.update(name, conference_group=room_name, conference_ring=True)
        for name in names]
    roster = list(compose_directory_entries(runtime.hass, [],
        runtime.calls.component("registrar").registered_roster_entries()))
    groups = [row for row in roster if row.metadata.get("group_type") == "conference" and row.name == room_name]
    assert len(groups) == 1 and set(groups[0].metadata["members"]) == set(names)
    assert set(groups[0].metadata["ring_members"]) == set(names)
    runtime.runtime.directory.replace(roster)
    runtime.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(roster)})
    monkeypatch.setattr("custom_components.voip_stack.endpoint_group_calls.roster_from_peers", lambda *_args: roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: roster)
    client = await native_browser_server(runtime, hass_client_no_auth)
    cards = [NativeCard() for _ in names]
    tones = (650, 950, 1250)
    evidence = {"participants": "three Chromium documents, three saved HA accounts",
        "control": "native HA /api/websocket", "media": "native signed audio WebSocket",
        "sip_in_browser": False, "physical_device": False, "ready_bypassed": False}
    baseline_ports = set(runtime.runtime.rtp_port_pool.get("used", ()))

    def audio_ready(index, state):
        evidence["last_" + names[index]] = state
        return (state["card"]["audioReady"] and state["card"]["stats"].get("received", 0) >= 60
            and state["card"]["stats"].get("sent", 0) >= 60)
    try:
        await asyncio.gather(*(card.start_native(client, tmp_path / name, hass_admin_user,
            hass_access_token, device_id=account.ha_device_id, microphone_hz=tone)
            for card, name, account, tone in zip(cards, names, accounts, tones, strict=True)))
        await cards[0].command("dial", destination=room_name)
        await asyncio.gather(*(card.command("wait-answer") for card in cards[1:]))
        await asyncio.gather(*(card.command("answer") for card in cards[1:]))
        states = await asyncio.gather(*(media_stats(card, lambda state, index=index: audio_ready(index, state))
            for index, card in enumerate(cards)))
        call_ids = [state["card"]["callId"] for state in states]
        assert len(set(call_ids)) == 3 and all(value.startswith("conference:") for value in call_ids)
        manager = conference_manager(runtime.hass, local_ip="127.0.0.1")
        room = manager.rooms[room_name]
        mixer = room._task
        assert set(room.legs) == set(call_ids)
        sessions = [runtime.calls.get_session(call_id) for call_id in call_ids]
        ports = [call.browser_participant(account.endpoint_id).frame_transport
            for call, account in zip(sessions, accounts, strict=True)]
        assert all(room.legs[call_id].media is port for call_id, port in zip(call_ids, ports, strict=True))
        assert set(runtime.runtime.rtp_port_pool.get("used", ())) == baseline_ports
        evidence["mixes"] = {name: measure_mix(state, call_id,
            tuple(hz for hz in tones if hz != own), own)
            for name, state, call_id, own in zip(names, states, call_ids, tones, strict=True)}
        evidence["microphones"] = {name: measure_browser(state, call_id, "tx", own)
            for name, state, call_id, own in zip(names, states, call_ids, tones, strict=True)}
        first_document = ports[0].document
        reloaded = await cards[0].command("reload")
        assert reloaded["before"] == reloaded["after"] and reloaded["navigation"] == "reload"
        after = await media_stats(cards[0], lambda state: state["card"]["callId"] == call_ids[0]
            and state["card"]["audioReady"] and state["card"]["stats"].get("received", 0) >= 60
            and state["card"]["stats"].get("sent", 0) >= 60)
        assert not first_document.current and first_document.released.is_set()
        assert ports[0].document is not first_document
        assert ports[0].document.owner.client_id == reloaded["before"]
        assert sessions[0].browser_participant(accounts[0].endpoint_id).frame_transport is ports[0]
        assert room._task is mixer and set(room.legs) == set(call_ids)
        evidence["reload"] = {**reloaded, "same_port": True, "same_membership": True,
            "same_mixer": True, "mix": measure_mix(after, call_ids[0], tones[1:], tones[0])}
        await asyncio.gather(*(card.command("hangup") for card in cards))
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)["call_scoped_quiescent"])
        assert all(port.closed and port.quiesced and port.document is None for port in ports)
        assert room._closed and not room.legs and mixer.done() and room._task is None
        assert not manager.rooms and not manager.ha_calls
        assert not any(phone.invites for phone in runtime.phones)
        evidence["cleanup"] = resources(runtime)
    finally:
        from custom_components.voip_stack.websocket_api import _ha_softphone_state
        evidence["backend"] = {account.endpoint_id: _ha_softphone_state(runtime.hass, account.endpoint_id)
            for account in accounts}
        await asyncio.gather(*(cards[index].close() for index in range(len(cards))))
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, reason=TerminalReason.CANCELLED)
        (tmp_path / "CHROMIUM_CONFERENCE_PCM.json").write_text(json.dumps(evidence, indent=2) + "\n")
