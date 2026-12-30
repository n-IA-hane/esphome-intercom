"""Parking state is composed explicitly and published only by committed facts."""

from __future__ import annotations

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.presentation.dialog_info import activity_snapshot, snapshot_all
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.configuration.const import PARKING_CHANGED
from custom_components.voip_stack.ha.configuration.parking_config import resolve_parking_route
from custom_components.voip_stack.ha.composition.parking import (
    compose_parking,
    get_parking_lot,
)
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.park import ParkingError
from custom_components.voip_stack.pbx.plan.routing import ParkingDestination, ParkingMode
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime


pytestmark = pytest.mark.ha


@pytest.fixture
async def configured(hass):
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    runtime = VoipStackRuntime({}, {}, {}, EndpointRegistry(), None, sip=calls)
    entry = MockConfigEntry(domain="voip_stack", data={
        "parking": {"access": "700", "slots": ["701", "702"], "timeout": 0,
                    "return_timeout": None, "return_destination": "", "hold_media": ""},
    })
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    try:
        yield runtime
    finally:
        await runtime.services.shutdown(calls)


async def test_parking_lookup_never_constructs_runtime_or_projection(hass, configured):
    calls = configured.sip
    with pytest.raises(ParkingError):
        get_parking_lot(hass)
    assert configured.sip is calls
    assert configured.services.get("parking") is None
    assert configured.services.get("parking_projection") is None
    compose_parking(hass, configured)
    lot, projection = get_parking_lot(hass), configured.services.get("parking_projection")
    assert not lot.calls and projection.snapshots == ()
    compose_parking(hass, configured)
    assert get_parking_lot(hass) is lot
    assert configured.services.get("parking_projection") is projection
    assert not calls.sessions and not configured.rtp_port_pool.snapshot().used_ports


async def test_parking_projection_has_no_record_or_event_for_rolled_back_slot(
    hass, configured,
):
    compose_parking(hass, configured)
    lot = get_parking_lot(hass)
    session = configured.sip.upsert("parking-rollback", state="in_call")
    events, records = [], []
    unsubscribe = hass.bus.async_listen(PARKING_CHANGED, events.append)
    configured.sip.subscribe_committed(records.append)
    try:
        with pytest.raises(ValueError, match="external publication"):
            with SessionHandoff(configured.sip, session):
                lot.reserve(session, slot="701")
                assert lot.calls["701"].session is session
                assert activity_snapshot(configured)["parked"] == []
                raise ValueError("external publication rejected")
        await hass.async_block_till_done()
        assert not records and not events and not lot.calls
        assert session.parking is None and activity_snapshot(configured)["parked"] == []
    finally:
        unsubscribe()


async def test_parking_projection_orders_reentrant_changes_and_ignores_failed_observer(
    hass, configured,
):
    calls = configured.sip
    events, records = [], []
    lot_box = []

    def failure(_record):
        raise RuntimeError("observer failed after commit")

    def claim_from_observer(record):
        if record.snapshot.parking is not None and not record.snapshot.parking.claim_id:
            lot_box[0].claim("701", "exact-picker")

    calls.subscribe_committed(failure)
    calls.subscribe_committed(claim_from_observer)
    compose_parking(hass, configured)
    lot = get_parking_lot(hass)
    lot_box.append(lot)
    calls.subscribe_committed(records.append)
    session = calls.upsert("parking-reentrant", state="ringing", caller="Retained caller")
    records.clear()
    unsubscribe = hass.bus.async_listen(PARKING_CHANGED, events.append)
    try:
        parked = lot.reserve(session, slot="701")
        await hass.async_block_till_done()
        assert [record.snapshot.parking.claim_id for record in records] == ["", "exact-picker"]
        assert records[0].sequence < records[1].sequence
        projection = configured.services.get("parking_projection")
        assert projection.snapshots == (records[-1].snapshot,)
        assert [event.data for event in events] == [{"occupied": ["701"]}, {"occupied": ["701"]}]
        dialog = snapshot_all(configured)["parking:701"][0]
        assert dialog.state == "early" and dialog.generation == session.generation
        assert dialog.session_id == session.call_id and dialog.peer_name == "Retained caller"
        assert parked.claim.current
        assert session.claim_answer(session.token, lambda: True)
        calls.transition(session.call_id, state="in_call")
        assert snapshot_all(configured)["parking:701"][0].state == "confirmed"
        await calls.terminate_call_wait(session.call_id, intent=TerminationIntent(TerminalReason.CANCELLED))
        await hass.async_block_till_done()
        assert events[-1].data == {"occupied": []}
        assert not lot.calls and projection.snapshots == ()
        assert activity_snapshot(configured)["parked"] == []
    finally:
        unsubscribe()


@pytest.mark.parametrize("address,mode,slot", [
    ("700", ParkingMode.DEPOSIT, ""),
    ("park.701", ParkingMode.DEPOSIT, "701"),
    ("701", ParkingMode.PICKUP, "701"),
    ("pickup.701", ParkingMode.PICKUP, "701"),
    ("*8account", ParkingMode.DIRECTED_PICKUP, "account"),
])
async def test_parking_route_translates_address_to_typed_plan_input(
    hass, configured, address, mode, slot,
):
    route = resolve_parking_route(hass, address)
    assert route.parking == ParkingDestination(mode, slot)
    assert "parking_mode" not in route.entry.metadata
    assert "parking_slot" not in route.entry.metadata
    assert configured.services.get("parking") is None and not configured.sip.sessions
