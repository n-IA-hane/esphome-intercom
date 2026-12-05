"""Parking uses the real Call journal, reservation owner and application core."""

from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.apps.parking import Parking, ParkingSettings
from custom_components.voip_stack.core.transactions import preserve
from custom_components.voip_stack.pbx.call.activity import CallActivityKind
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.park import (
    ParkConfiguration, ParkingError, ParkingLot, commit_parking,
)
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
from tests.support.reference_applications import (
    ApplicationDriver, ReferenceApplicationHost,
)
from tests.support.virtual_clock import VirtualClock


def call_fixture():
    """Only clock and transport are controlled; admission/publication are real."""
    clock = VirtualClock()
    registry = CallRegistry(allow_dark_sessions=True, clock=clock)
    session = registry.upsert("park-source", state="ringing", caller="Caller")
    leg = registry.add_leg(session.call_id, "source", kind=LegKind.SIP, role="caller", state="ringing")
    driver = leg.bind_driver(ApplicationDriver(registry, session, leg))
    registry.attach_leg_media(session.call_id, leg.leg_id, "audio", driver.port)
    return registry, session, driver, clock, ParkingLot(("701", "702"), clock=clock)


class MemoryContent:
    """Parking policy collaborators provide content; they make no PBX decisions."""

    def __init__(self, lot, host):
        self.lot, self.host = lot, host

    @property
    def slot(self):
        return self.host.parked.slot

    async def audio(self, _reference):
        yield b"owned playback"

    def arm_return(self, timeout):
        self.lot.arm_return(self.host.parked, timeout, self.expired)

    async def expired(self, claim):
        assert claim.current
        await self.host.call.terminate(TerminationIntent(TerminalReason.TIMEOUT))

    def return_target(self):
        return "", None

    def release(self):
        self.lot.release(self.host.parked)


class MemoryParkingHost(ReferenceApplicationHost):
    """Compose the production ApplicationCall and parking content policy."""

    def __init__(self, parked, driver, lot, *, previous=None):
        super().__init__(parked.session, driver, kind="parking", events=(CallActivityKind.PARKED,))
        if previous is not None:
            self.media, self.answered = previous.media, previous.answered
            preserve(self.media, "application")
            self.media.bind_application(self)
            self.commit_receipt = ApplicationCommitReceipt.capture(
                self.session, self, media=self.media
            )
        self.parked = parked
        self.policy = Parking(self.call, MemoryContent(lot, self), ParkingSettings(0))

    @property
    def display_name(self):
        return "Parking " + self.parked.slot

    @property
    def media_ready(self):
        return self.answered and self.media is not None

    async def run(self):
        await self.policy.run()

    async def answer(self):
        if self.answered and self.media is not None:
            return
        await super().answer()


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_park_commit_keeps_permanent_driver_and_publishes_one_slot_attachment():
    registry, session, driver, _clock, lot = call_fixture()
    before_leg, before_port = driver.leg, driver.port
    records = []
    registry.subscribe_committed(records.append)
    try:
        def attach(parked, _selection, _binding):
            return MemoryParkingHost(parked, driver, lot)

        host = commit_parking(session, ParkConfiguration(lot, attach), parker="operator")
        assert len(records) == 1
        assert records[0].snapshot.parking is host.parked.facts
        assert records[0].snapshot.owner == "parking"
        assert session.control.application is host and host.commit_receipt.current
        assert lot.calls["701"] is host.parked
        startup = tuple(session.tasks)
        assert len(startup) == 1
        await asyncio.gather(*startup)
        assert host.answered
        assert driver.leg is before_leg and driver.port is before_port
        driver.port.dispatch(b"real native frame", None)
        assert host.media.received == [b"real native frame"]
        assert sum(activity.kind is CallActivityKind.PARKED
                   for record in records for activity in record.activities) == 1
        assert records[-1].snapshot.answer_committed
    finally:
        await registry.shutdown()
    assert not lot.calls and driver.port.closes == 1
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["reserve", "attachment", "projection"])
async def test_failed_park_publication_restores_exact_slot_call_and_media(monkeypatch, point):
    registry, session, driver, _clock, lot = call_fixture()
    before = (session.control, session.committed_state, session.revision,
              tuple(session.resources), session.legs.copy())
    records = []
    registry.subscribe_committed(records.append)
    fault = RuntimeError("parking publication rejected")

    def attach(parked, _selection, _binding):
        if point == "reserve":
            raise fault
        host = MemoryParkingHost(parked, driver, lot)
        if point == "attachment":
            raise fault
        return host

    if point == "projection":
        def capture(_session):
            raise fault
        monkeypatch.setattr(registry, "capture_projection_facts", capture)
    try:
        with pytest.raises(RuntimeError) as raised:
            commit_parking(session, ParkConfiguration(lot, attach))
        assert raised.value is fault
        assert (session.control, session.committed_state, session.revision,
                tuple(session.resources), session.legs) == before
        assert session.parking is None and not lot.calls and not records
        assert not driver.port.closed and driver.port.attachment is None
    finally:
        monkeypatch.undo()
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["claim", "release"])
async def test_park_slot_mutation_rollback_preserves_exact_receipt(operation):
    registry, session, _driver, _clock, lot = call_fixture()
    parked = lot.reserve(session, slot="701")
    baseline = (session.parking, session.committed_state, tuple(session.resources))
    records = []
    registry.subscribe_committed(records.append)
    try:
        with pytest.raises(ValueError, match="outer publication"):
            with SessionHandoff(registry, session):
                if operation == "claim":
                    claim = lot.claim("701", "picker")
                    assert claim.current
                else:
                    lot.release(parked)
                    assert "701" not in lot.calls
                raise ValueError("outer publication rejected")
        assert lot.calls["701"] is parked and parked.claim is None
        assert (session.parking, session.committed_state, tuple(session.resources)) == baseline
        assert session.parking is parked.facts and not records
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_old_park_claim_and_cleanup_cannot_release_next_occupant():
    registry, session, _driver, _clock, lot = call_fixture()
    old = lot.reserve(session, slot="701")
    claim = lot.claim("701", "picker")
    original_resource = next(resource for resource in session.resources if resource.value is old)
    lot.release(old)
    successor_session = registry.upsert("successor", state="ringing")
    successor = lot.reserve(successor_session, slot="701")
    successor_change = successor.changed
    try:
        state = successor_session.committed_state
        with pytest.raises(ParkingError, match="call changed"):
            lot.claim("701", "picker", expected_call_id=session.call_id)
        with pytest.raises(ParkingError, match="generation changed"):
            lot.claim("701", "picker", expected_generation=successor_session.generation + 1)
        assert successor.claim is None and successor_session.committed_state is state
        next_claim = lot.claim(
            "701", "picker", expected_call_id=successor_session.call_id,
            expected_generation=successor_session.generation,
        )
        claim.rollback()
        lot.release(old)
        await original_resource.close("old_cleanup")
        with pytest.raises(ParkingError):
            claim.commit()
        assert lot.calls["701"] is successor
        assert next_claim.current and successor_session.parking is successor.facts
        assert successor_session.live and successor.changed is successor_change
    finally:
        await registry.shutdown()
    assert not lot.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_fails", [False, True])
async def test_repeated_deposit_owns_a_new_reservation_and_old_cleanup_is_harmless(
    publication_fails, caplog,
):
    registry, session, driver, _clock, lot = call_fixture()
    previous = None

    def attach(parked, _selection, _binding):
        return MemoryParkingHost(parked, driver, lot, previous=previous)

    try:
        previous = commit_parking(session, ParkConfiguration(lot, attach))
        await asyncio.gather(*tuple(session.tasks))
        previous_parked = previous.parked
        previous_claim = lot.claim(previous_parked.slot, "captured-return")
        before = (session.control, session.committed_state, tuple(session.resources))
        records = []
        registry.subscribe_committed(records.append)
        try:
            with SessionHandoff(registry, session):
                successor = commit_parking(
                    session, ParkConfiguration(lot, attach, previous=previous)
                )
                assert successor.parked is not previous_parked
                assert successor.parked.slot == previous_parked.slot
                if publication_fails:
                    raise ValueError("repark publication rejected")
        except ValueError:
            if not publication_fails:
                raise
        if publication_fails:
            assert (session.control, session.committed_state, tuple(session.resources)) == before
            assert lot.calls[previous_parked.slot] is previous_parked
            assert previous_claim.current and previous.commit_receipt.current
            assert previous.close_calls == 0 and not session.cleanup_tasks
            assert not records
        else:
            assert len(records) == 1
            assert lot.calls[successor.parked.slot] is successor.parked
            assert not previous_claim.current and successor.commit_receipt.current
            await asyncio.gather(*tuple(session.cleanup_tasks))
            assert previous.close_calls == 1 and not session.task_failures
            previous_claim.rollback()
            await previous.close("superseded")
            await asyncio.gather(*tuple(session.tasks))
            assert lot.calls[successor.parked.slot] is successor.parked
            assert session.parking is successor.parked.facts
            assert successor.commit_receipt.current and session.live
            assert not driver.port.closed
            driver.port.dispatch(b"frame after repeated deposit", None)
            assert successor.media.received[-1] == b"frame after repeated deposit"
    finally:
        await registry.shutdown()
    assert not lot.calls and driver.port.closes == 1
    assert not session.task_failures
    assert not [record for record in caplog.records
        if record.name == "custom_components.voip_stack.core.transactions"
        and record.levelname == "ERROR"]


@pytest.mark.asyncio
@pytest.mark.parametrize("pickup_wins", [False, True])
async def test_slot_timeout_waits_for_exact_pickup_resolution(pickup_wins):
    registry, session, _driver, clock, lot = call_fixture()
    parked = lot.reserve(session, slot="701")
    picker = lot.claim("701", "picker")
    returned = []

    async def on_return(claim):
        returned.append(claim)
        assert claim.current
        claim.commit()

    try:
        lot.arm_return(parked, 0.05, on_return)
        await until(lambda: bool(clock.pending))
        assert {timer.when for timer in clock.pending} == {0.05}
        clock.advance(0.05)
        await asyncio.sleep(0)
        assert not returned and picker.current
        if pickup_wins:
            picker.commit()
        else:
            picker.rollback()
        await asyncio.gather(parked.timer, return_exceptions=True)
        assert len(returned) == (0 if pickup_wins else 1)
        assert not lot.calls and not clock.pending
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_park_zero_timeout_keeps_no_timer_and_rejects_mutable_inventory():
    registry, session, _driver, clock, lot = call_fixture()
    parked = lot.reserve(session)

    async def unexpected(_claim):
        pytest.fail("Zero is unlimited")

    try:
        lot.arm_return(parked, 0, unexpected)
        assert parked.timer is None and parked.deadline is None and not clock.pending
        with pytest.raises(TypeError):
            lot.calls["702"] = parked
        with pytest.raises(ParkingError, match="occupied"):
            lot.configure_slots(("702",))
        assert lot.calls["701"] is parked
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_park_journal_delivers_reentrant_claim_in_order_despite_observer_failure():
    registry, session, _driver, _clock, lot = call_fixture()
    delivered = []

    def failing(_record):
        raise RuntimeError("observer failure")

    def reentrant(record):
        if record.snapshot.parking is not None and not record.snapshot.parking.claim_id:
            lot.claim("701", "reentrant")

    registry.subscribe_committed(failing)
    registry.subscribe_committed(reentrant)
    registry.subscribe_committed(delivered.append)
    try:
        parked = lot.reserve(session)
        assert [record.snapshot.parking.claim_id for record in delivered] == ["", "reentrant"]
        assert delivered[0].sequence < delivered[1].sequence
        assert parked.claim.current and session.parking is delivered[-1].snapshot.parking
    finally:
        await registry.shutdown()


def test_park_owner_imports_ordinarily_without_home_assistant():
    result = subprocess.run([sys.executable, "-c", """
import importlib.abc, sys
class RejectHA(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'homeassistant' or fullname.startswith('homeassistant.') or fullname.startswith('custom_components.voip_stack.ha.'):
            raise AssertionError(fullname)
sys.meta_path.insert(0, RejectHA())
from custom_components.voip_stack.pbx.park import ParkingLot, commit_parking, park_call
from custom_components.voip_stack.apps.parking import Parking
assert ParkingLot(('701',)).slots == ('701',)
"""], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("completion", ["refused", "cancelled", "superseded"])
async def test_unadopted_return_withdraws_only_its_claim(completion):
    registry, session, _driver, clock, lot = call_fixture()
    parked = lot.reserve(session, slot="701")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def on_return(claim):
        assert claim.current
        entered.set()
        await release.wait()
        if completion == "superseded":
            raise RuntimeError("old route failed")

    try:
        lot.arm_return(parked, 0.1, on_return)
        await until(lambda: bool(clock.pending))
        clock.advance(0.1)
        await asyncio.wait_for(entered.wait(), 1)
        if completion == "cancelled":
            parked.timer.cancel()
        if completion == "superseded":
            session.install_conversation_control()
        release.set()
        if completion == "superseded":
            with pytest.raises(RuntimeError, match="old route failed"):
                await parked.timer
        elif completion == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await parked.timer
        else:
            await parked.timer
        assert session.live
        assert lot.calls["701"] is parked and parked.claim is None
        assert lot.claim("701", "next-picker").current
    finally:
        release.set()
        await registry.shutdown()
