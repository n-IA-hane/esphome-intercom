"""Authenticated contact changes during an active Dial, without network I/O."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from importlib import import_module
from pathlib import Path
import secrets
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock


# Use a private package so the tests can run without loading Home Assistant.
PACKAGE = "live_contacts_test_stack"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack")]
sys.modules[PACKAGE] = package
sip = import_module(f"{PACKAGE}.core.sip")
auth = import_module(f"{PACKAGE}.core.sip_auth")
registrar = import_module(f"{PACKAGE}.drivers.sip.sip_registrar")
policy = import_module(f"{PACKAGE}.drivers.sip.sip_registration_policy")
offers = import_module(f"{PACKAGE}.pbx.dial.offers")
LiveContacts = import_module(f"{PACKAGE}.ha.composition.routing.live_contacts").LiveContacts

HOST = "192.0.2.17"
INSTANCE = "urn:uuid:11111111-1111-4111-8111-111111111111"


def candidate(key, endpoint="a"):
    return offers.DialCandidate(key, AsyncMock(), AsyncMock(), endpoint_id=endpoint)


class LiveContactsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.password = secrets.token_hex(16)
        self.registrar = registrar.SipRegistrar(
            enabled=True, local_ip="192.0.2.1", local_sip_port=5060,
            accounts=[registrar.SipAccount(name, name, self.password) for name in ("Alice", "Bob")],
            policy=policy.RegistrarPolicy.from_mapping(policy.registrar_policy_defaults()),
        )
        self.prepared = []
        self.current = True
        self.seq = 0

    async def register(self, port, *, advertised=None, username="Alice", call_id="phone",
                       reg_id=0, instance=INSTANCE, expires=300):
        self.seq += 1
        uri = "sip:192.0.2.1"
        contact = f"<sip:{username}@{HOST}:{advertised or port}>"
        if reg_id:
            contact += f';reg-id={reg_id};+sip.instance="<{instance}>"'
        authorization = auth.build_digest_authorization(
            challenge_header=self.registrar._challenge()[1], username=username,
            password=self.password, method="REGISTER", uri=uri,
        )
        message = sip.parse_message(sip.build_request("REGISTER", uri, [
            ("Via", f"SIP/2.0/UDP {HOST}:{port};branch=z9hG4bK{self.seq};rport"),
            ("From", f"<sip:{username}@192.0.2.1>;tag=phone"),
            ("To", f"<sip:{username}@192.0.2.1>"),
            ("Call-ID", call_id), ("CSeq", f"{self.seq} REGISTER"),
            ("Contact", contact), ("Expires", str(expires)), ("Supported", "outbound"),
            ("Authorization", authorization), ("User-Agent", "Mobile"),
        ], b""))
        result = await self.registrar.handle_register(message, (HOST, port), "UDP")
        self.assertEqual(result.status, 200)
        return message

    async def prepare(self, endpoint, binding, active):
        leg = candidate(f"new-{len(self.prepared)}", endpoint)
        self.prepared.append((leg, binding.source_port))
        return leg

    def observer(self, *legs, prepare=None, probes=None):
        usernames = {"a": "Alice", "b": "Bob"}
        initial = [types.SimpleNamespace(endpoint_id=item.endpoint_id, candidate_id=item.candidate_id,
                   uri=sip.parse_sip_uri(f"sip:{usernames[item.endpoint_id]}@{HOST}:{port}")) for item, port in legs]
        return LiveContacts(self.registrar, usernames, initial,
                            prepare or self.prepare, lambda _: self.current, probes=probes)

    async def test_late_contact_uses_only_its_current_probe_and_rechecks_registration(self):
        await self.register(6002)
        binding, = self.registrar.registered_contacts("Alice")
        probe = asyncio.create_task(asyncio.Event().wait())
        key = ("alice", binding.capability_generation)
        source = self.observer(probes={key: probe})
        refresh = asyncio.create_task(source.refresh((candidate("browser"),)))
        try:
            await asyncio.sleep(0)
            self.assertFalse(refresh.done())
            self.assertFalse(self.prepared)
            await self.register(6002, expires=0)
            probe.cancel()
            self.assertEqual(await refresh, [])
            self.assertFalse(self.prepared)
        finally:
            refresh.cancel()
            probe.cancel()
            await asyncio.gather(refresh, probe, return_exceptions=True)

    async def test_silent_options_does_not_block_dial_or_lose_the_registrar_task(self):
        await self.register(6002)
        binding, = self.registrar.registered_contacts("Alice")
        probe = asyncio.create_task(asyncio.Event().wait())
        source = self.observer(probes={("alice", binding.capability_generation): probe})
        try:
            async with asyncio.timeout(1):
                addition, = await source.refresh((candidate("browser"),))
            self.assertTrue(addition.admit())
            self.assertFalse(probe.done())
        finally:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)

    async def test_refresh_retransmission_removal_and_ordinary_new_contact(self):
        await self.register(6001)
        old = candidate("initial")
        source = self.observer((old, 6001))
        wake = Mock()
        stop = source.subscribe(wake)
        try:
            self.registrar._contacts_changed({"unrelated"})
            wake.assert_not_called()
            await self.register(6001, call_id="another")
            self.assertEqual(await source.refresh((old,)), [])
            wake.reset_mock()
            message = await self.register(6002)
            self.assertEqual(self.prepared, [])
            self.assertTrue(wake.called)
            changes = await source.refresh((old,))
            self.assertEqual([port for _, port in self.prepared], [6002])
            self.assertEqual(changes[0].supersedes, ())
            self.assertTrue(changes[0].admit())
            await self.registrar.handle_register(message, (HOST, 6002), "UDP")
            self.assertEqual(await source.refresh((old,)), [])
            await self.register(6002, expires=0)
            self.assertEqual(await source.refresh((old,)), [])
        finally:
            stop()
        wake.reset_mock()
        await self.register(6003)
        wake.assert_not_called()

    async def test_source_port_change_keeps_ambiguous_leg_and_coalesces_refresh(self):
        await self.register(6001)
        old = candidate("initial")
        preparing = asyncio.Event()
        release = asyncio.Event()

        async def prepare(endpoint, binding, active):
            preparing.set()
            await release.wait()
            return await self.prepare(endpoint, binding, active)

        source = self.observer((old, 6001), prepare=prepare)
        await self.register(6002, advertised=6001)
        self.assertEqual(len(self.registrar.registered_contacts("Alice")), 1)
        async with asyncio.timeout(2):
            refreshes = asyncio.gather(*(source.refresh((old,)) for _ in range(4)))
            await preparing.wait()
            release.set()
            results = await refreshes
        self.assertEqual(sum(map(len, results)), 1)
        self.assertEqual(results[0][0].supersedes, ())
        self.assertTrue(results[0][0].admit())
        self.assertEqual([port for _, port in self.prepared], [6002])

    async def test_only_matching_outbound_identity_retires_and_can_move_back(self):
        await self.register(6001, reg_id=1)
        old = candidate("initial")
        source = self.observer((old, 6001))
        await self.register(6002, reg_id=2)
        await self.register(6003, reg_id=1, instance=INSTANCE[:-1] + "2")
        others = await source.refresh((old,))
        self.assertEqual([row.supersedes for row in others], [(), ()])
        self.assertTrue(all(row.admit() for row in others))
        await self.register(6004, reg_id=1)
        active = (old, *(row.candidate for row in others))
        moved, = await source.refresh(active)
        self.assertEqual(moved.supersedes, ("initial",))
        self.assertTrue(moved.admit())
        await self.register(6001, reg_id=1)
        back, = await source.refresh((moved.candidate, *active[1:]))
        self.assertEqual(back.supersedes, (moved.candidate.candidate_id,))
        self.assertTrue(back.admit())

    async def test_step_isolation_account_scope_and_browser_only_receiver(self):
        source = self.observer()
        await self.register(6001)
        await self.register(6001, username="Bob")
        a, b = candidate("browser"), candidate("bob", "b")
        self.assertEqual(await source.refresh(()), [])
        first, = await source.refresh((a,))
        self.assertEqual(first.candidate.endpoint_id, "a")
        self.assertTrue(first.admit())
        await self.register(6002)
        second, = await source.refresh((b,))
        self.assertEqual(second.candidate.endpoint_id, "b")
        self.assertTrue(second.admit())
        self.current = False
        self.assertEqual(await source.refresh((a,)), [])
        self.assertEqual([port for _, port in self.prepared], [6001, 6001])

    async def test_later_tier_is_reserved_and_preflight_does_not_authorize_contacts(self):
        await self.register(6001)
        await self.register(6002)
        old = candidate("initial")
        source = self.observer((old, 6001), (candidate("later"), 6002))
        self.assertEqual(await source.refresh((old,)), [])
        await self.register(6003)
        self.assertEqual(await source.refresh((replace(old, candidate_id="preflight:blocked"),)), [])

    async def test_registration_revoked_during_preparation_drains_candidate(self):
        await self.register(6001)

        async def revoke(*args):
            leg = await self.prepare(*args)
            await self.register(6001, expires=0)
            return leg

        source = self.observer(prepare=revoke)
        self.assertEqual(await source.refresh((candidate("browser"),)), [])
        self.prepared[0][0].close.assert_awaited_once_with(offers.LegCloseMode.CANCEL_OR_BYE)

    async def test_cancellation_drains_prepared_siblings(self):
        await self.register(6001)
        await self.register(6002)

        async def cancel_second(*args):
            if self.prepared:
                raise asyncio.CancelledError
            return await self.prepare(*args)

        source = self.observer(prepare=cancel_second)
        with self.assertRaises(asyncio.CancelledError):
            await source.refresh((candidate("browser"),))
        self.prepared[0][0].close.assert_awaited_once_with(offers.LegCloseMode.CANCEL_OR_BYE)

    async def test_failed_replacement_preserves_authenticated_identity(self):
        await self.register(6001, reg_id=1)
        old = candidate("initial")

        async def reject_port(endpoint, binding, active):
            if binding.source_port == 6002:
                return None
            return await self.prepare(endpoint, binding, active)

        source = self.observer((old, 6001), prepare=reject_port)
        await self.register(6002, reg_id=1)
        self.assertEqual(await source.refresh((old,)), [])
        old.close.assert_not_awaited()
        await self.register(6003, reg_id=1)
        replacement, = await source.refresh((old,))
        self.assertEqual(replacement.supersedes, ("initial",))
        self.assertTrue(replacement.admit())

    async def test_claim_revoked_during_batch_preparation_discards_all_results(self):
        await self.register(6001)
        await self.register(6002)

        async def revoke(*args):
            leg = await self.prepare(*args)
            if len(self.prepared) == 2:
                self.current = False
            return leg

        source = self.observer(prepare=revoke)
        self.assertEqual(await source.refresh((candidate("browser"),)), [])
        self.assertEqual(len(self.prepared), 2)
        for leg, _ in self.prepared:
            leg.close.assert_awaited_once_with(offers.LegCloseMode.CANCEL_OR_BYE)

    async def test_unadmitted_move_does_not_replace_original_identity(self):
        await self.register(6001, reg_id=1)
        old = candidate("initial")
        source = self.observer((old, 6001))
        await self.register(6002, reg_id=1)
        pending, = await source.refresh((old,))
        await self.register(6003, reg_id=1)
        self.assertFalse(pending.admit())
        latest, = await source.refresh((old,))
        self.assertEqual(latest.supersedes, ("initial",))
        self.assertTrue(latest.admit())
        self.assertFalse(latest.admit())

    async def test_changed_registration_call_id_retries_only_unadmitted_destination(self):
        source = self.observer()
        browser = candidate("browser")
        await self.register(6001)
        pending, = await source.refresh((browser,))
        await self.register(6001, call_id="restart")
        self.assertFalse(pending.admit())
        replacement, = await source.refresh((browser,))
        self.assertTrue(replacement.admit())
        await self.register(6001, call_id="again")
        self.assertEqual(await source.refresh((browser, replacement.candidate)), [])

    async def test_prior_step_releases_unconsumed_reservations(self):
        source = self.observer()
        await self.register(6001)
        stop = source.subscribe(Mock())
        browser = candidate("browser")
        pending, = await source.refresh((browser,))
        stop()
        self.assertFalse(pending.admit())
        retry, = await source.refresh((browser,))
        self.current = False
        self.assertFalse(retry.admit())

    async def test_binding_changed_before_observer_construction(self):
        old_uri = f"sip:Alice@{HOST}:6001"
        await self.register(6002)
        initial = types.SimpleNamespace(endpoint_id="a", candidate_id="old",
                                        uri=sip.parse_sip_uri(old_uri))
        live = LiveContacts(self.registrar, {"a": "Alice"}, [initial], self.prepare,
                            lambda _: True, registered=frozenset({("alice", old_uri)}))
        old = candidate("old")
        self.assertTrue(live.stale(old))
        replacement, = await live.refresh((old,))
        self.assertTrue(replacement.admit())
        self.assertEqual(self.prepared[0][1], 6002)

    async def test_next_member_rebind_while_first_member_is_ringing(self):
        await self.register(6001)
        await self.register(6002, username="Bob", reg_id=1)
        a, b = candidate("first"), candidate("later", "b")
        source = self.observer((a, 6001), (b, 6002), (candidate("static"), 6004))
        await self.register(6002, username="Bob", reg_id=1, call_id="refresh")
        self.assertFalse(source.stale(b))
        await self.register(6003, username="Bob", reg_id=1)
        self.assertEqual(await source.refresh((a,)), [])
        self.assertFalse(source.stale(a))
        self.assertFalse(source.stale(candidate("browser")))
        self.assertFalse(source.stale(candidate("static")))
        self.assertTrue(source.stale(b))
        replacement, = await source.refresh((b,))
        self.assertEqual(replacement.supersedes, ("later",))
        self.assertTrue(replacement.admit())
        self.assertEqual([port for _, port in self.prepared], [6003])

    async def test_unstarted_outbound_slot_releases_the_same_address_for_a_new_device(self):
        await self.register(6002, username="Bob", reg_id=1)
        first, later = candidate("first"), candidate("later", "b")
        source = self.observer((later, 6002))
        await self.register(6002, username="Bob", reg_id=1, expires=0)
        await self.register(6002, username="Bob", reg_id=1, instance=INSTANCE[:-1] + "2")
        self.assertEqual(await source.refresh((first,)), [])
        self.assertTrue(source.stale(later))
        addition, = await source.refresh((later,))
        self.assertEqual(addition.supersedes, ())
        self.assertTrue(addition.admit())
        self.assertEqual(await source.refresh((addition.candidate,)), [])
        self.assertEqual([port for _, port in self.prepared], [6002])
