"""Blocked Internet sources get silence, longer blocks and no collateral damage."""
from __future__ import annotations

from dataclasses import replace
import asyncio
import hashlib
import time
from types import SimpleNamespace

import pytest

from .support.sip_policy import configured_registrar_policy, logged_blocks
from .test_registrar_admission_policy import request
from .test_registrar_hardening_wire import RegistrarPeer
from .voip_phase1_support import sip, sip_registrar

INTERNET = ("198.51.100.20", 5060)
LOCAL = ("192.0.2.10", 5060)


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(sip_registrar, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0]))
    return now


def owner(**policy):
    return sip_registrar.SipRegistrar(enabled=True, local_ip="127.0.0.1", local_sip_port=5060,
        accounts=[sip_registrar.SipAccount(name, name.title(), "test-password") for name in ("phone", "other")],
        policy=configured_registrar_policy(**{"auth_failure_threshold": 3, "auth_failure_window": 600,
                                              "auth_block_duration": 300, **policy}),
        is_remote=lambda host: host.startswith("198.51.100."))


def invite(registrar, sequence, *, user="phone", password=None, addr=INTERNET, transport="UDP", issued_to=None):
    uri = "sip:100@127.0.0.1"
    headers = [("Via", f"SIP/2.0/{transport} {addr[0]}:{addr[1]};branch=z9hG4bK-call-{sequence}"),
               ("From", f"<sip:{user}@127.0.0.1>;tag=a"), ("To", "<sip:100@127.0.0.1>"),
               ("Call-ID", f"call-{sequence}"), ("CSeq", "1 INVITE")]
    if password is not None:
        nonce = registrar._challenge(f"{transport}:{issued_to or addr[0]}", force_new=True)[0]
        first = hashlib.md5(f"{user}:{sip_registrar.REALM}:{password}".encode()).hexdigest()
        second = hashlib.md5(f"INVITE:{uri}".encode()).hexdigest()
        digest = hashlib.md5(f"{first}:{nonce}:00000001:abc:auth:{second}".encode()).hexdigest()
        headers.append(("Authorization", f'Digest username="{user}", realm="{sip_registrar.REALM}", nonce="{nonce}", '
                        f'uri="{uri}", response="{digest}", algorithm=MD5, cnonce="abc", qop=auth, nc=00000001'))
    return sip.parse_message(sip.build_request("INVITE", uri, headers))


async def register(registrar, sequence, addr=INTERNET, transport="UDP", password="test-password", **kwargs):
    message = request(registrar, sequence, password, source=addr[0])
    return (await registrar.handle_register(message, addr, transport, **kwargs)).status


async def guess(registrar, sequence, addr=INTERNET):
    return await register(registrar, sequence, addr, password="incorrect")


async def test_blocked_internet_source_gets_no_answer_while_a_local_one_is_told(clock):
    registrar = owner()
    assert [await guess(registrar, n) for n in (1, 2, 3, 4)] == [401, 401, 0, 0]
    assert [await guess(registrar, n, LOCAL) for n in (5, 6, 7, 8)] == [401, 401, 403, 403]
    # Even the right password does not reveal itself during the block.
    assert await register(registrar, 9) == 0
    account, challenge, _ = registrar.authorize_invite(invite(registrar, 10, password="test-password"), INTERNET, "UDP")
    assert account is None and not challenge


async def test_each_return_to_guessing_waits_twice_as_long_up_to_a_day(clock, caplog):
    registrar = owner()
    sequence = 0
    for _ in range(12):
        for _ in range(3):
            sequence += 1
            await guess(registrar, sequence)
        clock[0] += logged_blocks(caplog)[-1][1] + 1
    durations = [duration for _, duration in logged_blocks(caplog)]
    assert durations == [300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 76800, 86400, 86400, 86400]
    # A quiet week starts from the configured duration again.
    clock[0] += sip_registrar.REPEATED_BLOCK_MEMORY
    for _ in range(3):
        sequence += 1
        await guess(registrar, sequence)
    assert logged_blocks(caplog)[-1][1] == 300


async def test_local_mistakes_and_long_configured_blocks_keep_their_duration(clock, caplog):
    registrar = owner()
    for sequence in range(1, 7):
        await guess(registrar, sequence, LOCAL)
        if sequence == 3:
            clock[0] += 301
    assert logged_blocks(caplog) == [(LOCAL[0], 300)] * 2
    caplog.clear()
    registrar = owner(auth_block_duration=604800)
    for sequence in range(1, 7):
        await guess(registrar, sequence)
        if sequence == 3:
            clock[0] += 604801
    assert logged_blocks(caplog) == [(INTERNET[0], 604800)] * 2


async def test_unban_also_forgets_the_previous_blocks(clock, caplog):
    registrar = owner()
    for sequence in range(1, 4):
        await guess(registrar, sequence)
    block, = registrar.active_source_blocks()
    assert registrar.revoke_source_block(block)
    for sequence in range(4, 7):
        await guess(registrar, sequence)
    assert [duration for _, duration in logged_blocks(caplog)] == [300, 300]


async def test_registered_account_keeps_working_but_cannot_guess_another_one(clock):
    registrar = owner()
    phone = (INTERNET[0], 41000)
    assert await register(registrar, 1, phone, "TCP", remote=True, connected=True) == 200
    for sequence in range(2, 5):
        await guess(registrar, sequence)
    assert registrar.source_block_remaining(INTERNET[0])
    assert await register(registrar, 5, phone, "TCP", remote=True, connected=True) == 200
    account, _, _ = registrar.authorize_invite(
        invite(registrar, 6, password="test-password", addr=phone, transport="TCP"), phone, "TCP")
    assert account.username == "phone"
    # The same connection stays blocked for every other account and any other connection.
    other = sip.parse_message(sip.build_request("REGISTER", "sip:127.0.0.1", [
        ("Via", "SIP/2.0/TCP 198.51.100.20;branch=z9hG4bK-other"), ("From", "<sip:other@127.0.0.1>;tag=b"),
        ("To", "<sip:other@127.0.0.1>"), ("Call-ID", "other"), ("CSeq", "1 REGISTER")]))
    assert (await registrar.handle_register(other, phone, "TCP", remote=True)).status == 0
    account, challenge, _ = registrar.authorize_invite(
        invite(registrar, 7, user="other", password="test-password", addr=phone, transport="TCP"), phone, "TCP")
    assert account is None and not challenge
    assert await register(registrar, 8, (INTERNET[0], 41001), "TCP", remote=True) == 0


async def test_registered_phone_can_still_place_a_call_from_a_blocked_address(clock):
    registrar = owner()
    phone = (INTERNET[0], 41000)
    assert await register(registrar, 1, phone, "TCP", remote=True, connected=True) == 200
    for sequence in range(2, 5):
        await guess(registrar, sequence)
    # Every call starts without credentials and waits for the challenge.
    first = invite(registrar, 5, addr=phone, transport="TCP")
    assert registrar.authorize_invite(first, phone, "TCP")[1]
    assert registrar.authorize_invite(invite(registrar, 6, password="test-password", addr=phone, transport="TCP"), phone, "TCP")[0]
    # A peer PBX puts the outside caller in From. Its account follows in the answer.
    assert registrar.authorize_invite(invite(registrar, 7, user="0205550100", addr=phone, transport="TCP"), phone, "TCP")[1]
    # Guessing on that connection, or calling from another one, gets nothing.
    assert not registrar.authorize_invite(invite(registrar, 9, addr=INTERNET), INTERNET, "UDP")[1]
    assert not registrar.authorize_invite(invite(registrar, 8, password="wrong", addr=phone, transport="TCP"), phone, "TCP")[1]


async def test_forged_addresses_cannot_block_somebody_else(clock):
    """A datagram can name any sender, so only an answered challenge proves it."""
    registrar = owner()
    victim, attacker = ("198.51.100.99", 5060), INTERNET[0]
    own = registrar._challenge(f"UDP:{attacker}")[1]
    unproven = [own, own.replace(sip_registrar.REALM, "other"), 'Digest realm="voip_stack", nonce="", algorithm=MD5, qop="auth"']
    for sequence in range(1, 31):
        for password in ("incorrect", "test-password"):
            forged = request(registrar, sequence, password, challenge=unproven[sequence % 3])
            assert (await registrar.handle_register(forged, victim, "UDP")).status == 401
        forged = invite(registrar, sequence, user="nobody", password="wrong", addr=victim, issued_to=attacker)
        assert registrar.authorize_invite(forged, victim, "UDP")[1]
    assert not registrar.active_source_blocks() and not registrar.authentication_failures
    assert (await registrar.handle_register(request(registrar, 90, source=victim[0]), victim, "UDP")).status == 200


@pytest.mark.parametrize("still_blocked", [False, True])
async def test_past_offenders_cannot_switch_off_the_protection(clock, still_blocked):
    registrar = owner(auth_block_duration=86400 if still_blocked else 300)
    limit = sip_registrar.MAX_AUTH_FAILURE_SOURCES
    for source in range(limit + 10):
        for sequence in range(3):
            await guess(registrar, 3 * source + sequence, (f"198.51.100.{source}", 5060))
    clock[0] += 301
    assert len(registrar.repeated_sources()) == limit
    # Two addresses taking turns cannot reset each other's counter.
    answered = sum([await guess(registrar, 5000 + sequence, (f"198.51.100.x{sequence % 2}", 5060)) != 0
                    for sequence in range(40)])
    assert answered == 4
    assert len(registrar.authentication_failures) <= limit


@pytest.mark.parametrize("transport", ["UDP", "TCP"])
async def test_wire_silence_closes_tcp_and_sends_nothing(transport):
    registrar = owner(auth_failure_threshold=1)
    registrar.is_remote = lambda _host: True
    peer = await RegistrarPeer(transport, registrar).start()
    try:
        status, headers, _ = await peer.exchange()
        assert status == 401
        task = asyncio.create_task(peer.exchange(password="incorrect", challenge=headers["www-authenticate"]))
        done, _ = await asyncio.wait({task}, timeout=0.5)
        if transport == "TCP":
            assert done and task.exception() is not None
            async with asyncio.timeout(3):
                while peer.manager.tcp_server._writers:
                    await asyncio.sleep(0.01)
        else:
            assert not done
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert registrar.active_source_blocks()
    finally:
        await peer.close()


async def test_answers_never_reveal_which_accounts_exist(clock):
    registrar = owner()
    for user in ("phone", "nobody"):
        auth = f'Digest username="{user}", realm="{sip_registrar.REALM}", nonce="invented", uri="sip:x", response="0"'
        call = sip.parse_message(sip.build_request("INVITE", "sip:100@127.0.0.1", [
            ("Via", "SIP/2.0/UDP 198.51.100.20:5060;branch=z9hG4bK-probe"), ("From", f"<sip:{user}@127.0.0.1>;tag=a"),
            ("To", "<sip:100@127.0.0.1>"), ("Call-ID", "probe"), ("CSeq", "1 INVITE"), ("Authorization", auth)]))
        account, challenge, _ = registrar.authorize_invite(call, INTERNET, "UDP")
        assert account is None and "stale=true" in challenge, user
        call = replace(call, headers=(*call.headers, ("Authorization", auth)))
        assert "stale=true" in registrar.authorize_invite(call, INTERNET, "UDP")[1], user
    # A first call without credentials is an ordinary challenge for everybody.
    first = sip.parse_message(sip.build_request("INVITE", "sip:100@127.0.0.1", [
        ("Via", "SIP/2.0/UDP 198.51.100.20:5060;branch=z9hG4bK-first"), ("From", "<sip:nobody@127.0.0.1>;tag=a"),
        ("To", "<sip:100@127.0.0.1>"), ("Call-ID", "first"), ("CSeq", "1 INVITE")]))
    assert "stale" not in registrar.authorize_invite(first, INTERNET, "UDP")[1]
