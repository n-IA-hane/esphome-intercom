"""Three actual Chromium documents use the common conference PCM participants."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
import json
from pathlib import Path

import numpy as np
import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.composition.conference import conference_manager
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.test_native_browser_authorization_chromium_ha import (
    lab as lab, native_local_accounts as native_local_accounts, media_stats, until,
)
from tests.test_browser_logical_availability_ha import assert_no_browser_media_owner, resources
from tests.test_shared_account_codec_media_ha import measure_browser
from tests.support.native_authenticated_browser import NativeCard, native_browser_server

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


def receive_stream(stats, call_id):
    streams = [stream for stream in stats["streams"] if stream["direction"] == "rx"
        and stream["request_id"] in stats["active_media"]
        and stats["calls"][stream["request_id"]] == call_id]
    assert len(streams) == 1, streams
    return streams[0]


async def capture_mix_windows(cards, call_ids):
    """Export a new, fixed interval after all microphones are contributing."""
    starts = await asyncio.gather(*(card.command("stats") for card in cards))
    requests = []
    offsets = []
    for card, state, call_id in zip(cards, starts, call_ids, strict=True):
        stream = receive_stream(state, call_id)
        identity = stream["request_id"]
        offset = stream["bytes"]
        assert offset % 2 == 0
        # A half second of negotiated mono s16 is exactly rate bytes.
        rate = int(state["formats"][identity][1].split(":")[0])

        def exported(state, call_id=call_id, identity=identity, end=offset + rate):
            current = receive_stream(state, call_id)
            assert current["request_id"] == identity
            return current["bytes"] >= end

        requests.append(media_stats(card, exported))
        offsets.append(offset)
    return await asyncio.gather(*requests), offsets


def measure_mix(stats, call_id, expected, excluded, output_format, offset):
    """Independent FFT on exactly the marked half-second of actual received CDP PCM."""
    stream = receive_stream(stats, call_id)
    fmt = stats["formats"][stream["request_id"]][1]
    assert fmt == output_format
    rate, pcm_format, channels, frame_ms = fmt.split(":")
    assert (pcm_format, channels, frame_ms) == ("s16le", "1", "20")
    rate = int(rate)
    window_samples = rate // 2
    with Path(stream["file"]).open("rb") as pcm:
        pcm.seek(offset)
        samples = np.frombuffer(pcm.read(window_samples * 2), dtype="<i2").astype(float)
    assert len(samples) == window_samples
    samples -= samples.mean()
    rms = float(np.sqrt(np.mean(samples ** 2)))
    power = abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2
    bins = np.fft.rfftfreq(len(samples), 1 / rate)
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
        _integration_services(runtime.hass).get("registrar").registered_roster_entries()))
    groups = [row for row in roster if row.metadata.get("group_type") == "conference" and row.name == room_name]
    assert len(groups) == 1 and set(groups[0].metadata["members"]) == set(names)
    assert set(groups[0].metadata["ring_members"]) == set(names)
    runtime.runtime.directory.replace(roster)
    runtime.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(roster)})
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: roster)
    client = await native_browser_server(runtime, hass_client_no_auth)
    cards = [NativeCard() for _ in names]
    tones = (650, 950, 1250)
    evidence = {"participants": "three Chromium documents, three saved HA accounts",
        "control": "native HA /api/websocket", "media": "native signed audio WebSocket",
        "sip_in_browser": False, "physical_device": False, "ready_bypassed": False}
    baseline_ports = set(runtime.runtime.rtp_port_pool.snapshot().used_ports)

    def audio_ready(index, state):
        evidence["last_" + names[index]] = state
        return (state["card"]["audioReady"] and state["card"]["stats"].get("received", 0) >= 60
            and state["card"]["stats"].get("sent", 0) >= 60)
    try:
        await asyncio.gather(*(card.start_native(client, tmp_path / name, hass_admin_user,
            hass_access_token, device_id=account.ha_device_id, microphone_hz=tone, unprocessed_microphone=True)
            for card, name, account, tone in zip(cards, names, accounts, tones, strict=True)))
        await cards[0].command("dial", destination=room_name)
        await asyncio.gather(*(card.command("wait-answer") for card in cards[1:]))
        admitted = await asyncio.gather(*(card.command("snapshot") for card in cards))
        admitted_ids = [state["call_id"] for state in admitted]
        assert all(admitted_ids) and len(set(admitted_ids)) == 3
        sessions = [runtime.calls.get_session(call_id) for call_id in admitted_ids]
        assert all(session is not None and session.live for session in sessions)
        assert len({id(session) for session in sessions}) == 3
        generations = [session.generation for session in sessions]
        source_participant = find_document_participant(sessions[0], accounts[0].endpoint_id)
        assert source_participant is not None
        source_driver = source_participant.driver
        source_port = document_audio_port(source_participant)
        await asyncio.gather(*(card.command("answer") for card in cards[1:]))
        states = await asyncio.gather(*(media_stats(card, lambda state, index=index: audio_ready(index, state))
            for index, card in enumerate(cards)))
        call_ids = [state["card"]["callId"] for state in states]
        assert call_ids == admitted_ids
        assert len(set(call_ids)) == 3
        manager = conference_manager(runtime.hass, local_ip="127.0.0.1")
        room = manager.rooms[room_name]
        mixer = room._task
        assert mixer is not None and not mixer.done()
        assert set(room.legs) == set(call_ids)
        assert all(runtime.calls.get_session(call_id, generation=generation) is session
            for call_id, generation, session in zip(call_ids, generations, sessions, strict=True))
        participants = [find_document_participant(call, account.endpoint_id)
            for call, account in zip(sessions, accounts, strict=True)]
        assert participants[0] is source_participant
        assert participants[0].driver is source_driver
        ports = [document_audio_port(participant) for participant in participants]
        assert ports[0] is source_port
        memberships = [room.legs[call_id] for call_id in call_ids]
        for session, account, membership in zip(sessions, accounts, memberships, strict=True):
            assert membership.session is session
            assert membership.endpoint_id == account.endpoint_id
            assert membership.call.current
            assert membership.call.facts.call_id == session.call_id
            assert membership.call.facts.generation == session.generation
            assert membership.attachment.pcm_format.wire_token() == "16000:s16le:1:20"
        assert all(port.input_format.wire_token() == "48000:s16le:1:10" for port in ports)
        assert all(port.output_format.wire_token() == "48000:s16le:1:20" for port in ports)
        assert all(room.legs[call_id].media is port for call_id, port in zip(call_ids, ports, strict=True))
        assert set(runtime.runtime.rtp_port_pool.snapshot().used_ports) == baseline_ports
        evidence["identities"] = [
            {"endpoint_id": account.endpoint_id, "call_id": call_id,
             "generation": generation, "same_admitted_call": True}
            for account, call_id, generation in zip(accounts, call_ids, generations, strict=True)
        ]
        states, offsets = await capture_mix_windows(cards, call_ids)
        evidence["mix_windows"] = {
            name: {"receive_offset_bytes": offset, "formats": state["formats"], "streams": state["streams"]}
            for name, state, offset in zip(names, states, offsets, strict=True)
        }
        evidence["microphones"] = {name: measure_browser(state, call_id, "tx", own)
            for name, state, call_id, own in zip(names, states, call_ids, tones, strict=True)}
        evidence["mixes"] = {
            name: measure_mix(state, call_id, tuple(hz for hz in tones if hz != own), own,
                              port.output_format.wire_token(), offset)
            for name, state, call_id, own, port, offset in zip(names, states, call_ids, tones, ports, offsets, strict=True)
        }
        first_document = ports[0].document
        reloaded = await cards[0].command("reload")
        assert reloaded["before"] == reloaded["after"] and reloaded["navigation"] == "reload"
        after = await media_stats(cards[0], lambda state: state["card"]["callId"] == call_ids[0]
            and state["card"]["audioReady"] and state["card"]["stats"].get("received", 0) >= 60
            and state["card"]["stats"].get("sent", 0) >= 60)
        assert not first_document.current and first_document.released.is_set()
        assert ports[0].document is not first_document
        assert ports[0].document.owner.client_id == reloaded["before"]
        assert document_audio_port(find_document_participant(sessions[0], accounts[0].endpoint_id)) is ports[0]
        assert room._task is mixer and set(room.legs) == set(call_ids)
        for call_id, generation, session, account, participant, port, membership in zip(
            call_ids, generations, sessions, accounts, participants, ports, memberships, strict=True,
        ):
            assert runtime.calls.get_session(call_id, generation=generation) is session
            assert find_document_participant(session, account.endpoint_id) is participant
            assert document_audio_port(participant) is port
            assert room.legs[call_id] is membership
        assert source_participant.driver is source_driver
        (after,), (reload_offset,) = await capture_mix_windows(cards[:1], call_ids[:1])
        evidence["reload_window"] = {"receive_offset_bytes": reload_offset,
            "formats": after["formats"], "streams": after["streams"]}
        evidence["reload"] = {**reloaded, "same_port": True, "same_membership": True,
            "same_mixer": True, "mix": measure_mix(after, call_ids[0], tones[1:], tones[0],
                ports[0].output_format.wire_token(), reload_offset)}
        await asyncio.gather(*(card.command("hangup") for card in cards))
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)["call_scoped_quiescent"])
        assert all(port.closed and port.quiesced and port.document is None for port in ports)
        assert room._closed and not room.legs and mixer.done() and room._task is None
        assert not manager.rooms
        assert_no_browser_media_owner(runtime)
        assert not any(phone.invites for phone in runtime.phones)
        evidence["cleanup"] = resources(runtime)
    finally:
        from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
        evidence["backend"] = {account.endpoint_id: _ha_softphone_state(runtime.hass, account.endpoint_id)
            for account in accounts}
        await asyncio.gather(*(cards[index].close() for index in range(len(cards))))
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, reason=TerminalReason.CANCELLED)
        (tmp_path / "CHROMIUM_CONFERENCE_PCM.json").write_text(json.dumps(evidence, indent=2) + "\n")
