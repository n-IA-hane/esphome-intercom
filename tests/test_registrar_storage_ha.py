"""Restart restores valid datagram leases without reviving stream ownership."""

from .support.sip_policy import configured_registrar_policy

from dataclasses import replace
import time
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.sip.registrar_storage import RegistrarLeaseStore
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount, SipRegistrar, SipRegistration

pytestmark = pytest.mark.ha


def registrar(password="test-only-password"):
    return SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[SipAccount("Desk", "Desk", password)],
                        local_ip="127.0.0.1", local_sip_port=5060)


@pytest.mark.parametrize("password,expected", [("test-only-password", 1), ("rotated-password", 0)])
async def test_restart_keeps_only_unexpired_udp_leases_for_the_same_credentials(hass, password, expected):
    original = registrar()
    lease = SipRegistration("Desk", "sip:Desk@127.0.0.2:5062", "127.0.0.2", 5062,
                            "UDP", time.time() + 120, call_id="registered-before-restart")
    original.registrations.update({
        "Desk": lease,
        "Desk#2": replace(lease, transport="TCP", source_port=5063),
        "Desk#3": replace(lease, expires_at=time.time() - 1),
    })
    prior = RegistrarLeaseStore(hass, original, "prior")
    data = prior.snapshot()
    assert len(data["bindings"]) == 1
    row = data["bindings"][0]["binding"]
    assert not any(key.startswith("capabilit") for key in row)
    # Older snapshots persisted process-relative timers without their SDP.
    row.update(capability_probe_due=False, capability_valid_until=time.monotonic() + 300,
               capability_refresh_at=time.monotonic() + 200, capability_observation_id="expired-owner")
    restored = registrar(password)
    state = RegistrarLeaseStore(hass, restored, "new")
    state.store.async_load = AsyncMock(return_value=data)
    state.store.async_save = AsyncMock()
    await state.async_restore()
    try:
        contacts = restored.registered_contacts("Desk")
        assert len(contacts) == expected
        if contacts:
            assert contacts[0].contact_uri == lease.contact_uri
            assert contacts[0].source_port == lease.source_port
            assert contacts[0].capability_generation != lease.capability_generation
            assert contacts[0].capability_probe_due
            assert not contacts[0].capability_valid_until and not contacts[0].capability_refresh_at
            assert not contacts[0].capability_observation_id
        assert not restored.nonces
    finally:
        await state.async_close()
    assert not restored._contact_observers
    assert not restored._account_observers


@pytest.mark.parametrize("bindings", [None, "invalid", [None, {}, {"binding": {"username": "Desk"}}]])
async def test_invalid_stored_data_does_not_prevent_a_fresh_registration(hass, bindings):
    current = registrar()
    state = RegistrarLeaseStore(hass, current, "invalid")
    state.store.async_load = AsyncMock(return_value={"bindings": bindings})
    state.store.async_save = AsyncMock()
    await state.async_restore()
    assert not current.registrations
    await state.async_close()


def test_registrar_scheduler_replaces_old_deadlines_and_retires_expired_contacts(hass, monkeypatch):
    from custom_components.voip_stack.ha.composition import endpoint_runtime

    active = {}

    def schedule(_hass, delay, callback):
        handle = object()
        active[handle] = (delay, callback)

        def cancel():
            del active[handle]

        return cancel

    monkeypatch.setattr(endpoint_runtime, "async_call_later", schedule)
    probes = []
    monkeypatch.setattr("custom_components.voip_stack.ha.sip.capabilities.schedule_capability_probe",
        lambda actual_hass, username: probes.append((actual_hass, username)))
    accounts = registrar()
    lease = SipRegistration("Desk", "sip:Desk@127.0.0.2:5062", "127.0.0.2", 5062,
                            "UDP", time.time() + 100, call_id="original-contact")
    accounts.registrations["desk"] = lease
    timer = endpoint_runtime._RegistrarExpiryScheduler(hass, accounts)
    timer.reschedule()
    (first, _), = active.values()
    assert 95 < first <= 100
    accounts.registrations["desk"] = replace(lease, expires_at=time.time() + 30)
    timer.reschedule()
    (renewed, _), = active.values()
    assert 25 < renewed <= 30
    accounts.registrations["desk"] = replace(lease, expires_at=time.time() - 1)
    accounts.registrations["desk#other"] = replace(lease, source_port=5063)
    (_, callback), = active.values()
    active.clear()
    callback(None)
    assert probes == [(hass, "Desk")]
    assert list(accounts.registrations) == ["desk#other"]
    (remaining, _), = active.values()
    assert remaining > renewed
    timer.close()
    assert not active
