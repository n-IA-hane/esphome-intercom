"""Concurrent parking policy edits preserve the native conversation on refusal."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.configuration.store import config_entry

from . import test_browser_phone_policy_ha as browser_policy_inputs
from .test_browser_phone_policy_ha import lab as lab
from .test_local_source_runtime import document_call, microphone

pytestmark = pytest.mark.ha
native_lab = browser_policy_inputs.browser_lab


async def settled_conversation(lab):
    result = await document_call(lab, answered=True)
    session = result[0]
    connection = lab.calls.resource_for(session.call_id, "relay")
    # Optional capability publication belongs to the original connection.
    # Capture the parking baseline after that initial publication has settled.
    async with asyncio.timeout(2):
        while connection.video_upgrade.task is None:
            await asyncio.sleep(0)
        await asyncio.shield(connection.video_upgrade.task)
    return result


def conversation_snapshot(lab, session):
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor

    legs = tuple(session.legs.values())
    return (session.control, session.state, dict(session.endpoint_claims),
        tuple((leg, leg.media, document_audio_port(leg), document_audio_port(leg).attachment,
            document_audio_port(leg).document) for leg in legs), session.controllers.document_grants,
        tuple((browser_media_descriptor(lab.calls, session.call_id, leg.endpoint_id,
            document_id=leg.media_client_id), dict(browser_media_descriptor(lab.calls,
                session.call_id, leg.endpoint_id, document_id=leg.media_client_id))) for leg in legs),
        lab.calls.resource_for(session.call_id, "relay"), dict(lab.calls.media_legs),
        dict(lab.calls._pending_media_legs), dict(session.metadata),
        tuple((leg.endpoint_id, lab.runtime.endpoints.require(leg.endpoint_id).active_call_id) for leg in legs),
        set(lab.runtime.rtp_port_pool.snapshot().used_ports), dict(lab.runtime.rtp_port_pool.snapshot().lease_counts))


async def park(lab):
    return await lab.hass.services.async_call("voip_stack", "park",
        {"device_id": "device-browser"}, blocking=True, context=lab.context)


@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_local_parking_flush_failure_restores_queues_leases_and_policy(native_lab, monkeypatch, failure):
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection

    lab = native_lab
    session, source, caller, recipient = await settled_conversation(lab)
    ports = tuple(document_audio_port(leg) for leg in session.legs.values())
    leases = tuple(port.document for port in ports)
    original = conversation_snapshot(lab, session)
    pcm = bytes([20, 0]) * 960
    packets = source.audio_leg.counters["rx_packets"]
    microphone(caller, pcm)
    async with asyncio.timeout(2):
        while source.audio_leg.counters["rx_packets"] != packets + 2:
            await asyncio.sleep(0)
    original_flush = MediaConnection.flush
    fault_seen = []

    def fail_flush(connection):
        if not any(isinstance(item.owner, LocalCallMedia) for item in connection.attachments):
            return original_flush(connection)
        fault_seen.append(True)
        assert source.leg not in session.legs.values()
        assert all(not port.closed for port in ports)
        assert all(not lease.released.is_set() for lease in leases)
        if failure == "after_flush":
            original_flush(connection)
        raise RuntimeError("injected local detach flush failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(MediaConnection, "flush", fail_flush)
        with pytest.raises(ServiceValidationError, match="injected local detach flush failure"):
            await park(lab)
    assert fault_seen == [True]
    assert session.live and conversation_snapshot(lab, session) == original
    assert all(lease.current for lease in leases)
    assert not get_parking_lot(lab.hass).calls
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports, "Document parking cannot allocate a SIP loopback"
    assert await recipient.receive_signal() == pcm
    response = bytes([31, 0]) * 960
    microphone(recipient, response)
    assert await caller.receive_signal() == response
    await park(lab)
    assert get_parking_lot(lab.hass).calls
    application = lab.calls.resource_for(session.call_id, "parking")
    assert application.media.audio_leg is ports[1] and leases[1].current
    async with asyncio.timeout(2):
        while not ports[0].closed:
            await asyncio.sleep(0)
    assert ports[0].closed and leases[0].released.is_set()


@pytest.mark.parametrize("policy_edit,timeout", [
    pytest.param("missing", None, id="missing"),
    pytest.param("zero", 0, id="zero"),
    pytest.param("valid", 61, id="valid"),
    pytest.param("too_large", 3601, id="too-large"),
    pytest.param("boolean", True, id="boolean"),
    pytest.param("string", "61", id="string"),
])
@pytest.mark.parametrize("preselected_source", [False, True], ids=["new-selection", "existing-selection"])
async def test_parking_rechecks_policy_before_committing_prepared_media(
    native_lab, monkeypatch, policy_edit, timeout, preselected_source,
):
    lab = native_lab
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={
        **entry.data, "parking": {**entry.data["parking"], "timeout": 47},
    })
    session, _source, caller, recipient = await settled_conversation(lab)
    retained = find_document_participant(session, "kitchen")
    previous_source = await retained.driver.acquire_source() if preselected_source else None
    # Both variants already have their permanent frame ports. Selection of a
    # source capability must not create protocol adapters on either attempt.
    original = conversation_snapshot(lab, session)
    original_ports = tuple(document_audio_port(leg) for leg in session.legs.values())
    retained_port, retained_lease = document_audio_port(retained), document_audio_port(retained).document
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    acquired = []
    lot = get_parking_lot(lab.hass)
    entered, release, armed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_prepare = LocalCallMedia.prepare
    original_arm_return = lot.arm_return

    async def prepare(media):
        await original_prepare(media)
        acquired.append((media, media.audio_leg, media.audio_leg.attachment, media.audio_leg.document))
        assert media.audio_leg is retained_port
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        entered.set()
        await release.wait()

    def arm_return(*args):
        original_arm_return(*args)
        armed.set()

    monkeypatch.setattr(LocalCallMedia, "prepare", prepare)
    monkeypatch.setattr(lot, "arm_return", arm_return)
    task = asyncio.create_task(park(lab))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        settings = dict(entry.data["parking"])
        if policy_edit == "missing":
            settings.pop("timeout")
        else:
            settings["timeout"] = timeout
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "parking": settings})
        release.set()
        if policy_edit not in {"zero", "valid"}:
            with pytest.raises(ServiceValidationError):
                await task
            assert not lot.calls and not armed.is_set()
            assert conversation_snapshot(lab, session) == original
            assert not session.video_intent_lock.locked()
            media, audio, attachment, lease = acquired[0]
            assert media.closed.is_set()
            assert audio is retained_port and audio.attachment is attachment
            assert audio.document is lease is retained_lease and lease.current and not audio.closed
            assert all(not port.closed for port in original_ports)
            pcm = bytes([20, 0]) * 960
            microphone(caller, pcm)
            assert await recipient.receive_signal() == pcm
            lab.hass.config_entries.async_update_entry(entry, data={
                **entry.data, "parking": {**entry.data["parking"], "timeout": 61},
            })
            await park(lab)
            application = lab.calls.resource_for(session.call_id, "parking")
            assert application is not None and application.settings.timeout == 61
            assert lot.calls == {application.parked.slot: application.parked}
            assert application.media is acquired[-1][0]
            assert application.media.audio_leg is retained_port
            assert acquired[0][1] is acquired[-1][1] and retained_lease.current
        else:
            await task
            application = lab.calls.resource_for(session.call_id, "parking")
            assert application is not None and session.live and session.owner == "parking"
            assert application.settings.timeout == timeout
            await asyncio.wait_for(armed.wait(), 2)
            assert lot.calls == {application.parked.slot: application.parked}
            if policy_edit == "zero":
                assert application.parked.timer is None and application.parked.deadline is None
            else:
                assert application.parked.timer is not None and not application.parked.timer.done()
                assert application.parked.deadline is not None
            deadline = application.parked.deadline
            lab.hass.config_entries.async_update_entry(entry, data={
                **entry.data, "parking": {**settings, "timeout": 89},
            })
            assert application.settings.timeout == timeout and application.parked.deadline == deadline
        if previous_source is not None:
            assert application.local_source is previous_source
        assert application.media.audio_leg is retained_port and retained_lease.current
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await lot.close()
        if session.live:
            await lab.calls.terminate_call_wait(session.call_id, intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports and not lab.runtime.rtp_port_pool.snapshot().lease_counts
        assert all(port.closed for port in original_ports) and retained_lease.released.is_set()
