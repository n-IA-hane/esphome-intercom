"""A phone stays callable while the TCP connection it registered on is open."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from .support.sip_policy import configured_registrar_policy
from .test_registrar_admission_policy import owner, request
from .test_registrar_hardening_wire import RegistrarPeer
from .test_registrar_hardening_wire import registrar as wire_registrar
from .voip_phase1_support import sip_registrar

ADDRESS = ("192.0.2.10", 5100)


@pytest.fixture
def clock(monkeypatch):
    now = [time.time()]
    monkeypatch.setattr(sip_registrar, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic))
    return now


async def register(registrar, sequence, *, expires=600, transport="TCP", addr=ADDRESS, contacts=None, **kwargs):
    message = request(registrar, sequence, expires=expires,
                      contacts=contacts if contacts is not None else ["<sip:phone@10.0.0.3>"],
                      challenge=registrar._challenge(f"{transport}:{addr[0]}")[1])
    result = await registrar.handle_register(message, addr, transport, remote=True, **kwargs)
    assert result.status == 200
    return dict(result.headers).get("Contact", "")


async def test_late_renewal_on_an_open_connection_never_takes_the_phone_offline(clock):
    changes = []
    registrar = owner(on_registration_change=lambda user, online: changes.append(online))
    assert ";expires=120" in await register(registrar, 1, connected=True)
    clock[0] += 126
    assert not registrar.expire()
    binding, = registrar.registered_contacts("phone")
    assert ";expires=120" in await register(registrar, 2, connected=True)
    clock[0] += 544
    assert registrar.registered_contacts("phone")
    assert ";expires=120" in await register(registrar, 3, connected=True)
    assert changes == [True]
    assert registrar.registered_contacts("phone")[0].flow_key == binding.flow_key


async def test_open_connection_does_not_keep_a_silent_phone_forever(clock):
    registrar = owner()
    await register(registrar, 1, expires=600, connected=True)
    deadline = registrar.next_expiration_at()
    assert deadline == pytest.approx(clock[0] + 660)
    clock[0] = deadline - 1
    assert registrar.registered_contacts("phone")
    clock[0] = deadline + 1
    assert not registrar.registered_contacts("phone")
    assert registrar.next_expiration_at() is None


async def test_a_contact_replaced_on_the_same_connection_ends_with_its_lease(clock):
    registrar = owner()
    await register(registrar, 1, connected=True, contacts=["<sip:phone@10.0.0.3:5060>"])
    clock[0] += 60
    await register(registrar, 2, connected=True, contacts=["<sip:phone@10.0.0.4:5070>"])
    assert len(registrar.registered_contacts("phone")) == 2
    # Removing the old contact separately leaves the new one as it is.
    await register(registrar, 3, connected=True, expires=0, contacts=["<sip:nobody@10.0.0.9>"])
    clock[0] += 125
    binding, = registrar.registered_contacts("phone")
    assert "10.0.0.4" in binding.advertised_contact_uri


async def test_retention_never_exceeds_the_configured_maximum_plus_the_margin(clock):
    registrar = owner(configured_registrar_policy(min_expires=60, max_expires=300))
    await register(registrar, 1, expires=86400, connected=True)
    assert registrar.next_expiration_at() == pytest.approx(clock[0] + 360)


@pytest.mark.parametrize(("transport", "connected"), [("UDP", False), ("TCP", False), ("TLS", False)])
async def test_without_an_owned_connection_the_granted_lease_still_decides(clock, transport, connected):
    registrar = owner()
    await register(registrar, 1, transport=transport, connected=connected)
    clock[0] += 121
    assert not registrar.registered_contacts("phone")


async def test_closing_the_connection_removes_a_retained_contact_at_once(clock):
    changes = []
    registrar = owner(on_registration_change=lambda user, online: changes.append(online))
    await register(registrar, 1, connected=True)
    clock[0] += 200
    assert registrar.registered_contacts("phone")
    assert registrar.remove_flow(*ADDRESS, "TCP")
    assert not registrar.registered_contacts("phone")
    assert changes == [True, False]


async def test_a_lapsed_lease_is_not_reported_as_granted(clock):
    registrar = owner()
    await register(registrar, 1, connected=True)
    clock[0] += 200
    # A query without Contact lists only current leases, so the phone renews.
    assert await register(registrar, 2, contacts=[], connected=True) == ""
    assert registrar.registered_contacts("phone")


async def test_unregister_removes_a_retained_contact(clock):
    registrar = owner()
    await register(registrar, 1, connected=True)
    clock[0] += 200
    await register(registrar, 2, expires=0, connected=True)
    assert not registrar.registered_contacts("phone")


async def test_register_handled_after_its_connection_closed_leaves_no_contact():
    owner_ = wire_registrar()
    peer = await RegistrarPeer("TCP", owner_).start()
    server = peer.manager.tcp_server
    closed = []

    def on_closed(host, port, transport):
        closed.append(owner_.remove_flow(host, port, transport))

    server.on_flow_closed = on_closed
    release = asyncio.Event()
    entered = asyncio.Event()
    handle = owner_.handle_register

    async def delayed(message, addr, transport):
        if message.header("Authorization"):
            entered.set()
            await release.wait()
        return await handle(message, addr, transport)

    server.on_register = delayed
    try:
        _, headers, _ = await peer.exchange()
        exchange = asyncio.create_task(peer.exchange(password="wire-only-password", challenge=headers["www-authenticate"]))
        await asyncio.wait_for(entered.wait(), 3)
        address = (peer.writer.get_extra_info("sockname")[0], peer.source_port)
        assert peer.manager.owns_tcp_flow(address)
        peer.writer.close()
        async with asyncio.timeout(3):
            while peer.manager.owns_tcp_flow(address):
                await asyncio.sleep(0.01)
        release.set()
        await asyncio.gather(exchange, return_exceptions=True)
        async with asyncio.timeout(3):
            while closed != [False, True]:
                await asyncio.sleep(0.01)
        assert not owner_.registrations
    finally:
        release.set()
        await peer.close()
