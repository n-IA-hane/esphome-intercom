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
    assert not restored._block_observers


async def test_restart_preserves_block_expiry_without_a_second_alert(hass):
    from .test_registrar_admission_policy import owner, request

    notifications = []
    policy = configured_registrar_policy(auth_failure_threshold=1, auth_block_duration=21600)
    addr = ("192.0.2.10", 5060)

    async def start():
        registrar = owner(policy, on_source_block=lambda *args: notifications.append(args))
        store = RegistrarLeaseStore(hass, registrar, "restart")
        await store.async_restore()
        return registrar, store

    original, prior = await start()
    assert (await original.handle_register(request(original, 1, "wrong"), addr, "UDP")).status == 403
    await prior.async_close()
    assert notifications == [(addr[0], 21600)]
    saved = await prior.store.async_load()
    assert list(saved["source_blocks"]) == [addr[0]]
    # Five hours passed, including downtime. The original hour left must not restart.
    saved["source_blocks"][addr[0]] -= 18000
    await prior.store.async_save(saved)
    current, store = await start()
    try:
        for transport in ("UDP", "TCP"):
            result = await current.handle_register(request(current, 2), addr, transport)
            assert result.status == 403
            assert 3595 <= int(dict(result.headers)["Retry-After"]) <= 3600
        assert notifications == [(addr[0], 21600)]
        block, = current.active_source_blocks()
        assert current.revoke_source_block(block)
    finally:
        await store.async_close()
    fresh, store = await start()
    try:
        assert not fresh.active_source_blocks()
        assert (await fresh.handle_register(request(fresh, 3, "wrong"), addr, "UDP")).status == 403
        assert notifications == [(addr[0], 21600)] * 2
    finally:
        await store.async_close()


async def test_restart_remembers_a_repeated_source_and_rejects_invalid_records(hass):
    from .test_registrar_source_blocks import INTERNET, guess, owner

    blocks = []
    first = owner(blocks, auth_failure_threshold=1)
    store = RegistrarLeaseStore(hass, first, "repeat")
    await store.async_restore()
    await guess(first, 1)
    await store.async_close()
    saved = await store.store.async_load()
    repeats, until = saved["repeated_sources"][INTERNET[0]]
    assert repeats == 1 and until > saved["source_blocks"][INTERNET[0]] + 6 * 86400
    # The block ended while Home Assistant was off. Its history did not.
    saved["source_blocks"][INTERNET[0]] = time.time() - 1
    saved["repeated_sources"].update({"bad ip": [2, until], "198.51.100.40": [2], "198.51.100.41": [2, 1.0],
                                      "198.51.100.42": [0, until], "198.51.100.43": None})
    await store.store.async_save(saved)
    second = owner(blocks, auth_failure_threshold=1)
    store = RegistrarLeaseStore(hass, second, "repeat")
    await store.async_restore()
    try:
        assert list(second.repeated_sources()) == [INTERNET[0]]
        assert not second.active_source_blocks()
        assert await guess(second, 2) == 0
        assert blocks == [(INTERNET[0], 300), (INTERNET[0], 600)]
    finally:
        await store.async_close()


@pytest.mark.parametrize("enabled", [True, False])
async def test_only_live_valid_addresses_return_after_restart(hass, enabled):
    current = registrar()
    current.configure_policy(configured_registrar_policy(auth_block_duration=300 if enabled else 0))
    state = RegistrarLeaseStore(hass, current, "expiry")
    now = time.time()
    await state.store.async_save({"source_blocks": {
        "192.0.2.10": now - 1, "2001:db8::8": now + 100, "bad ip": now + 100, "192.0.2.11": None,
    }})
    await state.async_restore()
    try:
        assert [x.address for x in current.active_source_blocks()] == (["2001:db8::8"] if enabled else [])
    finally:
        await state.async_close()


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
