"""Pickup ownership with real Call/Dial/media owners and deterministic gates."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.session import CallLeg
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.bridge.pickup_connection import (
    IncomingPickupParticipant,
    PreparedIncomingPickup,
)
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError, ringing_target
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from tests.support.reference_driver import BackendFactory, Gate, PortDriver


def pickup_fixture(*, preliminary=False):
    """Provide only native ports; production owners perform every PBX mutation."""
    registry = CallRegistry(allow_dark_sessions=True)
    endpoints = EndpointRegistry()
    for endpoint_id in ("source", "picker", "target"):
        endpoints.register(
            PhoneEndpoint(endpoint_id, endpoint_id, kind=EndpointKind.BROWSER)
        )
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("C1", state="ringing")

    def driver_factory(owner, leg):
        driver = PortDriver(registry, owner, leg)
        registry.attach_leg_media(owner.call_id, leg.leg_id, "audio", driver.port)
        return driver

    registry.leg_driver_factory = driver_factory
    registry.connection_factory = BackendFactory()
    source = registry.add_leg(
        session.call_id,
        "source-leg",
        kind=LegKind.SIP, role="caller",
        endpoint_id="source",
        state="ringing",
    )
    source_driver = source.driver
    assert isinstance(source_driver, PortDriver)
    assert registry.claim_endpoint(session.call_id, "source", role="source")
    session.update_participants(source_endpoint_id="source", endpoint_id="source")
    prior = registry.upsert("C2", state="ringing") if preliminary else None
    if prior is not None:
        picker = registry.add_leg(
            prior.call_id,
            "picker-leg",
            kind=LegKind.SIP, role="candidate",
            endpoint_id="picker",
            state="ringing",
        )
        picker_driver = picker.driver
    else:
        picker = CallLeg(
            "picker-leg", LegKind.CONFERENCE, endpoint_id="picker", role="candidate"
        )
        picker_driver = None

    async def close(_reason):
        if picker.media is not None:
            await picker.media.close()

    incoming = IncomingPickupParticipant(
        picker, "Picker", lambda: None, close, prior, picker_driver
    )
    return registry, session, prior, source_driver, incoming


async def drain(registry):
    for session in tuple(registry.sessions.values()):
        if session.live:
            await session.terminate(TerminationIntent(TerminalReason.CANCELLED))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preliminary", [False, True], ids=["new", "retained-preliminary"]
)
async def test_pickup_owner_adopts_permanent_participants_and_delivers_frames(
    preliminary,
):
    registry, session, prior, source, incoming = pickup_fixture(preliminary=preliminary)
    original = (
        (incoming.leg, incoming.leg.driver, incoming.leg.media) if prior else None
    )
    records = []
    registry.subscribe_committed(records.append)
    operation = PreparedIncomingPickup(session, incoming)
    try:
        await operation.prepare()
        driver = incoming.leg.driver
        port = driver.port
        await operation.commit()
        receipt = operation.prepared.receipt
        assert receipt.current and receipt.session is session
        assert receipt.participants == (source.leg, incoming.leg)
        assert incoming.leg.driver is driver and driver.port is port
        assert driver.session is session
        assert registry.leg_index[incoming.leg.leg_id] == session.call_id
        assert session.participants.source_endpoint_id == "source"
        assert session.participants.dest_endpoint_id == "picker"
        assert registry.resource_for(session.call_id, "pickup") is None
        if prior is not None:
            assert (incoming.leg, incoming.leg.driver, incoming.leg.media) == original
            assert prior.absorbed_into_call_id == session.call_id
            assert not prior.live
            assert registry.control_session(prior.call_id) is None
        source.port.dispatch(b"source PCM", None)
        port.dispatch(b"picker PCM", None)
        assert operation.prepared.relay.received == [b"source PCM", b"picker PCM"]
        occurrences = [activity for record in records for activity in record.activities]
        assert sum(activity.kind.value == "picked_up" for activity in occurrences) == 1
        await operation.rollback()
        assert receipt.current and not port.closed
    finally:
        await drain(registry)
    assert source.port.closes == 1 and port.closes == 1
    assert not session.endpoint_claims and not session.tasks


@pytest.mark.asyncio
async def test_pickup_publication_failure_restores_exact_preliminary_and_claims(
    monkeypatch,
):
    registry, session, prior, source, incoming = pickup_fixture(preliminary=True)
    picker = incoming.leg
    captured = (picker, picker.driver, picker.media, picker.driver.port, prior.control)
    operation = PreparedIncomingPickup(session, incoming)
    records = []
    registry.subscribe_committed(records.append)
    try:
        await operation.prepare()
        admitted_claim = registry.endpoint_claim_receipt(session.call_id, "picker")
        assert admitted_claim is operation.endpoint_claim and admitted_claim.current
        before = (
            session.control,
            session.participants,
            session.controllers,
            session.revision,
        )
        records.clear()
        failure = RuntimeError("pickup publication rejected")

        def reject(owner):
            if owner is session and operation.admission.claimed:
                raise failure
            return (), ()

        with monkeypatch.context() as fault:
            fault.setattr(registry, "capture_view_facts", reject)
            with pytest.raises(RuntimeError) as caught:
                await operation.commit()
        assert caught.value is failure
        assert not operation.committed and not operation.prepared.committed
        assert (
            session.control,
            session.participants,
            session.controllers,
            session.revision,
        ) == before
        assert prior.legs[picker.leg_id] is picker
        assert (
            picker,
            picker.driver,
            picker.media,
            picker.driver.port,
            prior.control,
        ) == captured
        assert picker.driver.session is prior
        assert registry.leg_index[picker.leg_id] == prior.call_id
        assert not prior.absorbed_into_call_id and prior.live
        assert not prior.endpoint_claims
        assert (
            registry.endpoint_claim_receipt(session.call_id, "picker") is admitted_claim
        )
        assert records == []
        await operation.rollback()
        await operation.rollback()
        assert "picker" not in session.endpoint_claims
        assert not admitted_claim.retained and not picker.driver.port.closed
        assert source.port.attachment is None
        assert not any(record.activities for record in records)
    finally:
        await drain(registry)


@pytest.mark.asyncio
async def test_pickup_cannot_transfer_a_preliminary_calls_existing_account_claim():
    registry, session, prior, source, incoming = pickup_fixture(preliminary=True)
    assert registry.claim_endpoint(prior.call_id, "picker", role="source")
    claim = registry.endpoint_claim_receipt(prior.call_id, "picker")
    captured = (incoming.leg, incoming.leg.driver, incoming.leg.media, prior.control)
    operation = PreparedIncomingPickup(session, incoming)
    try:
        from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointBusyError

        with pytest.raises(EndpointBusyError):
            await operation.prepare()
        assert registry.endpoint_claim_receipt(prior.call_id, "picker") is claim
        assert claim.current
        assert (
            incoming.leg,
            incoming.leg.driver,
            incoming.leg.media,
            prior.control,
        ) == captured
        assert incoming.leg.driver.session is prior
        assert registry.leg_index[incoming.leg.leg_id] == prior.call_id
        assert not prior.absorbed_into_call_id and prior.live
        assert not source.port.closed and source.port.attachment is None
        assert "picker" not in session.endpoint_claims
        assert registry.resource_for(session.call_id, "pickup") is None
    finally:
        await drain(registry)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "successor", [False, True], ids=["unclaimed", "successor-before-leg"]
)
async def test_cancelled_preparation_withdraws_only_its_exact_claim(successor):
    registry, session, _prior, source, incoming = pickup_fixture()
    gate = source.acquire_gate = Gate()
    operation = PreparedIncomingPickup(session, incoming)
    task = asyncio.create_task(operation.prepare())
    try:
        await asyncio.wait_for(gate.entered.wait(), 1)
        captured = operation.endpoint_claim
        port = incoming.leg.driver.port
        if successor:
            assert registry.claim_endpoint(
                session.call_id, "picker", role="group_candidate"
            )
            replacement = registry.endpoint_claim_receipt(session.call_id, "picker")
            assert replacement is not captured and replacement.current
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert incoming.leg.leg_id not in session.legs
        assert port.closed and port.closes == 1
        assert not source.port.closed and not source.port.closes
        assert registry.resource_for(session.call_id, "pickup") is None
        if successor:
            assert replacement.current
            assert (
                registry.endpoint_claim_receipt(session.call_id, "picker")
                is replacement
            )
        else:
            assert "picker" not in session.endpoint_claims
        await operation.rollback()
        assert port.closes == 1
    finally:
        gate.release.set()
        await asyncio.gather(task, return_exceptions=True)
        await drain(registry)


@pytest.mark.asyncio
async def test_cancelled_commit_waiter_does_not_undo_accepted_pickup():
    registry, session, _prior, source, incoming = pickup_fixture()
    operation = PreparedIncomingPickup(session, incoming)
    gate = source.answer_gate = Gate()
    records = []
    registry.subscribe_committed(records.append)
    task = None
    try:
        await operation.prepare()
        task = asyncio.create_task(operation.commit())
        await asyncio.wait_for(gate.entered.wait(), 1)
        assert operation.committed
        receipt = operation.prepared.receipt
        port = incoming.leg.driver.port
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await operation.rollback()
        assert receipt.current and not port.closed
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        async with asyncio.timeout(1):
            while registry.resource_for(session.call_id, "pickup") is not None:
                await asyncio.sleep(0)
        assert receipt.current
        source.port.dispatch(b"still accepted", None)
        assert operation.prepared.relay.received == [b"still accepted"]
        assert (
            sum(
                activity.kind.value == "picked_up"
                for record in records
                for activity in record.activities
            )
            == 1
        )
    finally:
        gate.release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await drain(registry)


def test_ringing_selection_never_follows_an_absorbed_call_alias():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("C1", state="ringing")
    consultation = registry.upsert("C2", state="ringing")
    registry.observe_leg(
        session.call_id,
        "target-leg",
        kind=LegKind.SIP, role="callee",
        endpoint_id="target",
        state="ringing",
    )
    session.absorb_consultation(consultation)
    assert ringing_target(registry, "target", call_id="C1") is session
    with pytest.raises(PickupError, match="no ringing call"):
        ringing_target(registry, "target", call_id="C2")
    assert consultation.absorbed_into_call_id == session.call_id


def test_pickup_owner_imports_ordinarily_without_home_assistant():
    source = """
import importlib.abc
import sys
class NoHomeAssistant(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "homeassistant" or fullname.startswith("homeassistant."):
            raise AssertionError("PBX pickup attempted to import " + fullname)
sys.meta_path.insert(0, NoHomeAssistant())
from custom_components.voip_stack.pbx.pickup import run_pickup
from custom_components.voip_stack.pbx.bridge.pickup_connection import PreparedIncomingPickup
assert callable(run_pickup)
assert PreparedIncomingPickup.__module__ == "custom_components.voip_stack.pbx.bridge.pickup_connection"
assert not any(name.startswith("homeassistant") for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", source], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
async def test_cancelled_pickup_waits_for_admission_and_drains_the_exact_route():
    from custom_components.voip_stack.pbx.dial.pickup_offers import PickupReceiver
    from custom_components.voip_stack.pbx.pickup import run_pickup
    from custom_components.voip_stack.pbx.call.route_receipt import ForwardAdmissionReceipt

    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("parked", state="in_call")
    admitted = Gate()
    route_started = asyncio.Event()
    route_drained = asyncio.Event()

    async def route_worker():
        route_started.set()
        try:
            await asyncio.Future()
        finally:
            route_drained.set()

    async def routing(request):
        assert request.session is session
        async def submit():
            worker = session.create_task(route_worker(), name="selected-pickup")
            await route_started.wait()
            await admitted.wait()
            return ForwardAdmissionReceipt(session, worker, None)

        return await request.run_admission(submit())

    async def unexpected_offer(_preparation):
        pytest.fail("A retained application must route through Plan")

    receiver = PickupReceiver("picker", "picker", False, True, None, unexpected_offer)
    command = asyncio.create_task(run_pickup(session, receiver, routing=routing))
    try:
        async with asyncio.timeout(2):
            await admitted.entered.wait()
            command.cancel()
            await asyncio.sleep(0)
            assert not command.done()
            assert registry.resource_for(session.call_id, "pickup") is not None
            admitted.release.set()
            with pytest.raises(asyncio.CancelledError):
                await command
        assert route_drained.is_set()
        assert registry.resource_for(session.call_id, "pickup") is None
        assert session.live
    finally:
        admitted.release.set()
        await registry.shutdown()
