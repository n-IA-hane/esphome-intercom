"""A concurrent parking policy edit cannot strand the original browser call."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.local_call_media import LocalCallMedia
from custom_components.voip_stack.local_softphone_runtime import (
    async_setup_local_softphone_bridge,
    async_shutdown_local_softphone_bridge,
    start_local_softphone_call,
)
from custom_components.voip_stack.parking import get_parking_lot
from custom_components.voip_stack.store import config_entry

from .test_trunk_route_outcomes_ha import (
    initial_ha_account,
    lab as lab,
    route_outcome_runtime as route_outcome_runtime,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_local_parking_flush_failure_restores_queues_leases_and_policy(lab, monkeypatch, failure):
    from custom_components.voip_stack.media_leg import MediaConnection

    first = await initial_ha_account(lab, "parking-a")
    second = await initial_ha_account(lab, "parking-b")
    bridge = async_setup_local_softphone_bridge(lab.hass)
    call = start_local_softphone_call(lab.hass, first.endpoint_id, second.endpoint_id,
        caller_owner_id="owner-a")
    caller = bridge.acquire_media(call.call_id, first.endpoint_id, "owner-a")
    recipient = bridge.answer(call.call_id, second.endpoint_id, "owner-b").media_lease
    pcm = bytes([20, 0]) * 480
    bridge.send_audio(call.call_id, first.endpoint_id, caller.token, pcm)
    session = lab.calls.get_session(call.call_id)
    initial = (session.owner, session.state, dict(session.endpoint_claims),
        dict(session.legs), tuple(session.resources), set(lab.runtime.rtp_port_pool.get("used", ())))
    initial_metadata = dict(session.metadata)
    initial_phone_calls = {item.endpoint_id: lab.runtime.endpoints.require(item.endpoint_id).active_call_id
        for item in (first, second)}
    original_flush = MediaConnection.flush
    fault_seen = []

    def fail_flush(connection):
        if not any(isinstance(item.owner, LocalCallMedia) for item in connection.attachments):
            return original_flush(connection)
        fault_seen.append(True)
        assert bridge.get_call(call.call_id) is None
        if failure == "after_flush":
            original_flush(connection)
        raise RuntimeError("injected local detach flush failure")

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(MediaConnection, "flush", fail_flush)
            with pytest.raises(ServiceValidationError, match="injected local detach flush failure"):
                await lab.hass.services.async_call("voip_stack", "park",
                    {"device_id": first.device_id}, blocking=True)
        assert fault_seen == [True]
        assert bridge.get_call(call.call_id) is not None
        assert lab.calls.get_session(call.call_id) is session and session.live
        assert (session.owner, session.state, dict(session.endpoint_claims),
            dict(session.legs), tuple(session.resources), set(lab.runtime.rtp_port_pool.get("used", ()))) == initial
        assert dict(session.metadata) == initial_metadata
        assert {key: lab.runtime.endpoints.require(key).active_call_id
            for key in initial_phone_calls} == initial_phone_calls
        assert not get_parking_lot(lab.hass).calls
        assert bridge.validate_media_lease(call.call_id, first.endpoint_id, caller.token)
        assert bridge.validate_media_lease(call.call_id, second.endpoint_id, recipient.token)
        assert bridge.receive_audio_nowait(call.call_id, second.endpoint_id, recipient.token) == pcm
        response = bytes([31, 0]) * 480
        bridge.send_audio(call.call_id, second.endpoint_id, recipient.token, response)
        assert bridge.receive_audio_nowait(call.call_id, first.endpoint_id, caller.token) == response
        # The exact original route remains eligible for an immediate retry.
        await lab.hass.services.async_call("voip_stack", "park",
            {"device_id": first.device_id}, blocking=True)
        assert get_parking_lot(lab.hass).calls
    finally:
        await lab.calls.terminate_call_wait(call.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        async_shutdown_local_softphone_bridge(lab.hass)


@pytest.mark.parametrize("policy_edit,timeout", [
    pytest.param("missing", None, id="missing"),
    pytest.param("zero", 0, id="zero"),
    pytest.param("valid", 61, id="valid"),
    pytest.param("too_large", 3601, id="too-large"),
    pytest.param("boolean", True, id="boolean"),
    pytest.param("string", "61", id="string"),
])
@pytest.mark.parametrize("preexisting_adapters", [False, True], ids=["new-owners", "existing-owners"])
async def test_parking_rechecks_policy_before_committing_prepared_media(
    lab, monkeypatch, policy_edit, timeout, preexisting_adapters,
):
    first = await initial_ha_account(lab, "parking-a")
    second = await initial_ha_account(lab, "parking-b")
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={
        **entry.data, "parking": {**entry.data["parking"], "timeout": 47},
    })
    bridge = async_setup_local_softphone_bridge(lab.hass)
    call = start_local_softphone_call(
        lab.hass, first.endpoint_id, second.endpoint_id, caller_owner_id="owner-a",
    )
    bridge.answer(call.call_id, second.endpoint_id, "owner-b")
    session = lab.calls.get_session(call.call_id)
    if preexisting_adapters:
        from custom_components.voip_stack.local_softphone_runtime import PendingLocalSource
        from custom_components.voip_stack.media_connections import acquire_local_endpoint
        # A previous successful endpoint acquisition already owns both real
        # adapters; this policy attempt is not allowed to retire either one.
        previous_source = PendingLocalSource(lab.hass, bridge.get_call(call.call_id),
            "127.0.0.1", int(lab.runtime.transport_config["sip_port"]),
            retained_endpoint_id=second.endpoint_id)
        await acquire_local_endpoint(previous_source)
    original_media = lab.calls.resource_for(call.call_id, "softphone_media")
    original_descriptor = dict(original_media)
    original_legs = {key: (leg, leg.media) for key, leg in session.legs.items()}
    original_claims = dict(session.endpoint_claims)
    original_media_owners = dict(lab.calls.media_legs)
    original_pending_owners = dict(lab.calls._pending_media_legs)
    original_ports = set(lab.runtime.rtp_port_pool.get("used", ()))
    original_leases = dict(lab.runtime.rtp_port_pool.get("leases", {}))
    acquired = []
    original_owner = session.owner
    lot = get_parking_lot(lab.hass)
    entered, release = asyncio.Event(), asyncio.Event()
    original_start = LocalCallMedia.prepare
    armed = asyncio.Event()
    original_arm_return = lot.arm_return

    async def start(media):
        await original_start(media)
        owners = tuple(lab.calls.get_leg_media(call.call_id, f"{kind}:{second.endpoint_id}")
            for kind in ("local", "browser"))
        acquired.append(tuple((owner, owner.audio, owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket, owner.audio.stream.lease, owner.audio.attachment)
            for owner in owners))
        entered.set()
        await release.wait()

    def arm_return(*args):
        original_arm_return(*args)
        armed.set()

    monkeypatch.setattr(LocalCallMedia, "prepare", start)
    monkeypatch.setattr(lot, "arm_return", arm_return)
    task = asyncio.create_task(lab.hass.services.async_call(
        "voip_stack", "park", {"device_id": first.device_id}, blocking=True,
    ))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        settings = dict(entry.data["parking"])
        if policy_edit == "missing":
            settings.pop("timeout")
        else:
            settings["timeout"] = timeout
        lab.hass.config_entries.async_update_entry(entry, data={
            **entry.data, "parking": settings,
        })
        release.set()
        if policy_edit not in {"zero", "valid"}:
            with pytest.raises(ServiceValidationError):
                await task
            assert not lot.calls
            assert not armed.is_set()
            assert lab.runtime.rtp_port_pool["used"] == original_ports
            assert lab.runtime.rtp_port_pool.get("leases", {}) == original_leases
            assert lab.calls.media_legs == original_media_owners
            assert lab.calls._pending_media_legs == original_pending_owners
            assert {key: (leg, leg.media) for key, leg in session.legs.items()} == original_legs
            assert session.endpoint_claims == original_claims
            assert not session.video_intent_lock.locked()
            for owner, audio, rtp, rtcp, lease, attachment in acquired[0]:
                if preexisting_adapters:
                    assert owner.audio is audio and audio.attachment is attachment
                    assert not owner.closed and not audio.closed and not lease.released
                    assert rtp.fileno() >= 0 and rtcp.fileno() >= 0
                else:
                    assert owner.closed and audio.closed and lease.released
                    assert rtp.fileno() == rtcp.fileno() == -1
            assert lab.calls.resource_for(call.call_id, "relay") is None
            assert lab.calls.resource_for(call.call_id, "softphone_media") is original_media
            assert original_media == original_descriptor
            if not preexisting_adapters:
                assert original_media["local_bridge"]
            assert bridge.get_call(call.call_id) is not None
            assert session.live and session.owner == original_owner
            source = bridge.acquire_media(call.call_id, first.endpoint_id, "owner-a")
            target = bridge.acquire_media(call.call_id, second.endpoint_id, "owner-b")
            pcm = bytes([20, 0]) * 480
            bridge.send_audio(call.call_id, first.endpoint_id, source.token, pcm)
            assert bridge.receive_audio_nowait(call.call_id, second.endpoint_id, target.token) == pcm
            # A rejected publication leaves a usable route and no poisoned
            # acquisition state: the same public request succeeds after edit.
            lab.hass.config_entries.async_update_entry(entry, data={
                **entry.data, "parking": {**entry.data["parking"], "timeout": 61},
            })
            await lab.hass.services.async_call("voip_stack", "park",
                {"device_id": first.device_id}, blocking=True)
            application = lab.calls.resource_for(call.call_id, "parking")
            assert application is not None and application.settings["timeout"] == 61
            assert lot.calls == {application.parked.slot: application.parked}
            assert application.media.audio_leg is acquired[-1][0][1]
            for before, after in zip(acquired[0], acquired[-1], strict=True):
                if preexisting_adapters:
                    assert before[:5] == after[:5]
                else:
                    assert before[0] is not after[0] and before[1] is not after[1]
        else:
            await task
            application = lab.calls.resource_for(call.call_id, "parking")
            assert application is not None
            assert session.live and session.owner == "parking"
            assert application.settings["timeout"] == timeout
            # Observe the real policy application even when zero creates no timer.
            await asyncio.wait_for(armed.wait(), 2)
            assert lot.calls == {application.parked.slot: application.parked}
            if policy_edit == "zero":
                assert application.parked.timer is None
                assert application.parked.deadline is None
            else:
                assert application.parked.timer is not None
                assert not application.parked.timer.done()
                assert application.parked.deadline is not None
            deadline = application.parked.deadline
            lab.hass.config_entries.async_update_entry(entry, data={
                **entry.data, "parking": {**settings, "timeout": 89},
            })
            assert application.settings["timeout"] == timeout
            assert application.parked.deadline == deadline
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await lot.close()
        if session.live:
            await lab.calls.terminate_call_wait(call.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        async_shutdown_local_softphone_bridge(lab.hass)
        assert not lab.runtime.rtp_port_pool.get("used")
        assert not lab.runtime.rtp_port_pool.get("leases")
        for attempt in acquired:
            assert all(rtp.fileno() == rtcp.fileno() == -1 and lease.released
                for _owner, _audio, rtp, rtcp, lease, _attachment in attempt)
