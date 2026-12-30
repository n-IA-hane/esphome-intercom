"""Native document retirement settles only after the common connection flush."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio

import pytest

from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from . import test_browser_phone_policy_ha as browser_policy_inputs
from .test_browser_phone_policy_ha import lab as lab
from .test_local_source_runtime import document_call, microphone
from .test_forwarded_local_redirect_ha import _add_group

pytestmark = pytest.mark.ha
native_lab = browser_policy_inputs.browser_lab


@pytest.mark.parametrize("route", ["application", "assist", "sip", "group"])
@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_local_route_flush_failure_preserves_exact_source_and_retry(
    native_lab, monkeypatch, route, failure,
):
    from .support.answered_ringback import check_document_progress
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor

    lab = native_lab
    lab.hass.config.country = "IT"
    session, source, caller, recipient = await document_call(lab, answered=True)
    original_call = lab.calls.resource_for(session.call_id, "relay")
    legs = tuple(session.legs.values())
    ports = tuple(document_audio_port(leg) for leg in legs)
    attachments = tuple(port.attachment for port in ports)
    leases = tuple(port.document for port in ports)
    grants = session.controllers.document_grants
    original_state = session.control, session.state, dict(session.endpoint_claims)
    descriptors = tuple(browser_media_descriptor(lab.calls, session.call_id,
        leg.endpoint_id, document_id=leg.media_client_id) for leg in legs)
    initial_ports = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    assert not initial_ports, "Native document conversations allocate no loopback RTP"

    async def consume(_conversation, _conversation_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(AssistConversation, "_run_audio_turn", consume)
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", extension="403",
        metadata={"virtual_endpoint": "assist_pipeline"}))
    if route == "group":
        _add_group(lab, ["bedroom0"])
    lab.runtime.directory.replace(lab.roster)
    target = {"application": "Wakeup-Caller", "assist": "Assistant",
        "sip": "bedroom0", "group": "Redirect team"}[route]
    payload = b"\x3c\x00" * 960
    packets = source.audio_leg.counters["rx_packets"]
    microphone(caller, payload)
    async with asyncio.timeout(2):
        while source.audio_leg.counters["rx_packets"] != packets + 2:
            await asyncio.sleep(0)
    original_flush = MediaConnection.flush
    seen = []

    def fail_flush(connection):
        expected = LocalCallMedia if route in {"application", "assist"} else PcmDuplexConnection
        if not any(isinstance(item.owner, expected) for item in connection.attachments):
            return original_flush(connection)
        seen.append(True)
        assert legs[1] not in session.legs.values()
        assert all(not leg.closed and not port.closed for leg, port in zip(legs, ports, strict=True))
        assert all(not lease.released.is_set() for lease in leases)
        if failure == "after_flush":
            original_flush(connection)
        raise RuntimeError("injected local route flush failure")

    async def attempt():
        task = await lab.runtime.forwarding.forward(call_id=session.call_id,
            destination=target, control_endpoint_id="kitchen", on_failure="resume")
        return await task

    with monkeypatch.context() as scoped:
        scoped.setattr(MediaConnection, "flush", fail_flush)
        result = await attempt()
        assert result.status == "failed_resumed", result
        assert result.cause is TerminalReason.PROTOCOL_ERROR
        assert result.detail == "injected local route flush failure"
    assert seen == [True]
    assert lab.calls.get_session(session.call_id) is session and session.live
    assert (session.control, session.state, dict(session.endpoint_claims)) == original_state
    assert tuple(session.legs.values()) == legs
    assert lab.calls.resource_for(session.call_id, "relay") is original_call and original_call.connected
    assert tuple(port.attachment for port in ports) == attachments
    assert tuple(port.document for port in ports) == leases and all(lease.current for lease in leases)
    assert session.controllers.document_grants == grants
    assert tuple(browser_media_descriptor(lab.calls, session.call_id,
        leg.endpoint_id, document_id=leg.media_client_id) for leg in legs) == descriptors
    assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == initial_ports
    assert await recipient.receive_signal() == payload
    if route in {"sip", "group"}:
        check_document_progress(caller)
    response = b"\x65\x00" * 960
    microphone(recipient, response)
    assert await caller.receive_signal() == response
    result = await attempt()
    assert result.status == "connected" and result.committed_for(session)
    assert session.live and session.state == "in_call"
    assert not original_call.connected
    async with asyncio.timeout(2):
        while not legs[1].closed:
            await asyncio.sleep(0)
    assert find_document_participant(session, "browser") is source.leg
    assert source.audio_leg is ports[0] and source.audio_leg.document is leases[0] and leases[0].current
    assert legs[1].closed and ports[1].closed and leases[1].released.is_set()
    assert lab.runtime.endpoints.require("kitchen").active_call_id == ""


@pytest.mark.parametrize("finish_after_failure", [False, True], ids=["ringing", "resumed"])
async def test_half_spoken_frame_survives_transfer_and_rollback(native_lab, monkeypatch, finish_after_failure):
    """The two independent 10 ms microphone blocks must reach one 20 ms speaker frame."""
    from .support.answered_ringback import assert_italian_ringback, check_document_progress

    lab = native_lab
    lab.hass.config.country = "IT"
    session, source, caller, recipient = await document_call(lab, answered=True)
    original = lab.calls.resource_for(session.call_id, "relay")
    first, second = b"\x62\x00" * 480, b"\x75\x00" * 480
    microphone(recipient, first)
    async with asyncio.timeout(1):
        while source.audio_leg._output_converter is None or source.audio_leg._output_converter.pending_samples != 480:
            await asyncio.sleep(.001)
    flush = MediaConnection.flush

    def reject(connection):
        flush(connection)
        if any(isinstance(item.owner, PcmDuplexConnection) for item in connection.attachments):
            raise RuntimeError("injected local route flush failure")

    monkeypatch.setattr(MediaConnection, "flush", reject)
    target = lab.phones[0]
    target.auto_answer = False
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom0",
        control_endpoint_id="kitchen", on_failure="resume")
    await asyncio.wait_for(target.invited.wait(), 2)
    assert_italian_ringback(await caller.receive_signal())
    if not finish_after_failure:
        microphone(recipient, second)
    target.answer()
    result = await task
    assert result.status == "failed_resumed" and result.detail == "injected local route flush failure"
    assert lab.calls.resource_for(session.call_id, "relay") is original and original.connected
    if finish_after_failure:
        check_document_progress(caller)
        microphone(recipient, second)
    assert await caller.receive_signal() == first + second


async def test_failed_first_answer_keeps_ringing_for_remaining_offer(native_lab, monkeypatch):
    from .support.answered_ringback import assert_italian_ringback, check_document_progress

    lab = native_lab
    lab.hass.config.country = "IT"
    session, _, caller, _ = await document_call(lab, answered=True)
    original = lab.calls.resource_for(session.call_id, "relay")
    first, second = lab.phones
    first.auto_answer = second.auto_answer = False
    _add_group(lab, ["bedroom0", "bedroom1"])
    flush = MediaConnection.flush
    failed = asyncio.Event()

    def reject_first(connection):
        flush(connection)
        if not failed.is_set() and any(isinstance(item.owner, PcmDuplexConnection) for item in connection.attachments):
            failed.set()
            raise RuntimeError("injected first candidate flush failure")

    monkeypatch.setattr(MediaConnection, "flush", reject_first)
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Redirect team",
        control_endpoint_id="kitchen", on_failure="resume")
    await asyncio.wait_for(asyncio.gather(first.invited.wait(), second.invited.wait()), 2)
    assert_italian_ringback(await caller.receive_signal())
    first.answer()
    await asyncio.wait_for(failed.wait(), 2)
    await asyncio.wait_for(first.bye.wait(), 2)
    assert not task.done() and lab.calls.resource_for(session.call_id, "relay") is original
    check_document_progress(caller)
    assert_italian_ringback(await caller.receive_signal())
    second.answer()
    result = await task
    assert result.status == "connected" and result.committed_for(session)
    assert lab.calls.resource_for(session.call_id, "relay") is not original


async def test_continuous_speech_wins_before_the_first_ringback_frame(native_lab):
    lab = native_lab
    session, _, caller, recipient = await document_call(lab, answered=True)
    target = lab.phones[0]
    target.auto_answer = False

    def block(index):
        return (index + 421).to_bytes(2, "little") * 480

    async def stream():
        for index in range(38):
            microphone(recipient, block(index))
            await asyncio.sleep(.01)

    async def check(start, stop):
        for index in range(start, stop, 2):
            assert await caller.receive_signal() == block(index) + block(index + 1)

    speech = asyncio.create_task(stream())
    route = None
    try:
        await check(0, 8)
        route = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom0",
            control_endpoint_id="kitchen", on_failure="resume")
        await asyncio.wait_for(target.invited.wait(), 2)
        await check(8, 28)
        target.final_status = 486
        target.answer()
        result = await route
        assert result.status == "failed_resumed"
        await check(28, 38)
    finally:
        speech.cancel()
        if route is not None:
            route.cancel()
        await asyncio.gather(speech, *([route] if route is not None else ()), return_exceptions=True)
